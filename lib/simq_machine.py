"""What simq knows about this machine: its size, its battery, its memory, its processes."""
import contextlib
import ctypes
import functools
import json
import os
import re
import resource
import shutil
import struct
import subprocess
import sys
import time
from pathlib import Path

HOST = os.uname().nodename.split(".")[0]
LINUX = sys.platform.startswith("linux")
RAM_SHARE = 0.70
DISK_FLOOR_GB = 10 if LINUX else 20
LOW_BATTERY_PCT = 20
IN_USE_SEC = 300
PROCESS_SHARE = 0.5        # of the processes one user may have: past it nothing starts, for at the limit nothing on the machine can
KINFO, ZOMBIE = 648, 5   # the size of the Mac's struct kinfo_proc, and SZOMB
CRITICAL = 3   # kern.memorystatus_vm_pressure_level is 1, 2 or 4; homebase sits at 2 for hours with 44% free


def clock():
    """Seconds since boot, awake, the same for every process: time.monotonic counts from its own start in macOS's Python 3.9."""
    return time.clock_gettime(time.CLOCK_MONOTONIC if LINUX else time.CLOCK_UPTIME_RAW)


def output(*argv, timeout=5):
    try:
        done = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, env={**os.environ, "LC_ALL": "C"})
    except (OSError, subprocess.SubprocessError):
        return ""
    return done.stdout if done.returncode == 0 else ""


def number(pattern, text, default=None):
    found = re.search(pattern, text)
    return int(found[1]) if found else default


def meminfo():
    text = Path("/proc/meminfo").read_text()
    return {k: number(rf"{k}:\s+(\d+)", text, 0) / 1024 ** 2 for k in ("MemTotal", "MemAvailable")}


def sysctl_number(name):
    """A number the Mac's kernel keeps, asked of the kernel itself: `sysctl` as a new process each time is a start of its own, and the leader asks every second."""
    try:
        size, value = ctypes.c_size_t(8), ctypes.c_uint64(0)
        if ctypes.CDLL("/usr/lib/libSystem.B.dylib").sysctlbyname(name.encode(), ctypes.byref(value), ctypes.byref(size), None, ctypes.c_size_t(0)) == 0:
            return value.value
    except (OSError, AttributeError):
        pass
    return None


def memory_pressure():
    if LINUX:
        m = meminfo()
        free = m["MemAvailable"] / (m["MemTotal"] or 1)
        return 4 if free < 0.05 else 3 if free < 0.10 else 2 if free < 0.20 else 1
    level = sysctl_number("kern.memorystatus_vm_pressure_level")
    return level if level else number(r"(\d+)", output("sysctl", "-n", "kern.memorystatus_vm_pressure_level"), 1)


def forced():
    """SIMQ_TEST_MACHINE (JSON): fields of `read`, and waiting times, that a test sets."""
    return json.loads(os.environ.get("SIMQ_TEST_MACHINE") or "{}")


@functools.cache
def ram_gb():
    if LINUX:
        return meminfo()["MemTotal"]
    size = sysctl_number("hw.memsize") or number(r"(\d+)", output("sysctl", "-n", "hw.memsize"), 16 * 1024 ** 3)
    return size / 1024 ** 3


def laptop_power():
    """On a laptop somebody carries: battery, and whether they are using it."""
    text = output("pmset", "-g", "batt")
    amps = number(r'"InstantAmperage"\s*=\s*(\d+)', output("ioreg", "-r", "-c", "AppleSmartBattery", "-d", "1"), 0)
    amps -= 1 << 64 if amps >= 1 << 63 else 0
    idle = [int(n) / 1e9 for n in re.findall(r'"HIDIdleTime"\s*=\s*(\d+)', output("ioreg", "-c", "IOHIDSystem", "-d", "4"))]
    on_battery = "'Battery Power'" in text
    return {"has_battery": "InternalBattery" in text, "on_battery": on_battery,
            "battery_pct": number(r"(\d{1,3})%", text), "not_charging": not on_battery and amps <= -50,
            "hid_idle_sec": min(idle, default=None)}


def process_count():
    """(processes alive, how many one user may have)"""
    if LINUX:
        most = resource.getrlimit(resource.RLIMIT_NPROC)[0]
        pids = int(Path("/proc/sys/kernel/pid_max").read_text())
        count, most = sum(n.isdigit() for n in os.listdir("/proc")), pids if most < 0 else min(most, pids)
    else:
        size, limit = ctypes.c_size_t(4), ctypes.c_int(0)
        ctypes.CDLL("/usr/lib/libSystem.B.dylib").sysctlbyname(b"kern.maxprocperuid", ctypes.byref(limit), ctypes.byref(size), None, ctypes.c_size_t(0))
        count, most = ctypes.CDLL("/usr/lib/libproc.dylib").proc_listallpids(None, 0), limit.value
    return forced().get("processes", count), forced().get("process_limit", most)


def read():
    """The machine now."""
    m = {"cpus": os.cpu_count() or 4, "ram_gb": round(ram_gb(), 2), "memory_pressure": memory_pressure(),
         "disk_free_gb": round(shutil.disk_usage(Path.home()).free / 1024 ** 3, 1), "load_1m": round(os.getloadavg()[0], 2),
         "os": sys.platform, "is_homebase": HOST.lower().startswith("homebase"), "has_battery": False,
         "on_battery": False, "battery_pct": None, "not_charging": False, "hid_idle_sec": None}
    if not LINUX and not m["is_homebase"] and not forced():
        m.update(laptop_power())
    m.update(forced())
    m["user_active"] = m["has_battery"] and m["hid_idle_sec"] is not None and m["hid_idle_sec"] < IN_USE_SEC
    return m


def full_budget(m):
    return float(max(2, m["cpus"] - 2)), m["ram_gb"] * RAM_SHARE


def cores_to_fill(m):
    """How many cores may be busy before nothing more starts beside what runs: one more than is booked out, for a booking
    is an estimate and a busy core is a fact."""
    return min(float(m["cpus"]), full_budget(m)[0] + 1)


def policy(m):
    """What the machine allows now: mode and reason for people, the budget, the lowest priority that may start, and
    a reason to start nothing beside what already runs."""
    share, floor, mode, reason, stop = 1.0, "low", "full", "", ""
    if m["has_battery"]:
        draining = m["on_battery"] or m["not_charging"]
        if draining and m["battery_pct"] is not None and m["battery_pct"] <= LOW_BATTERY_PCT:
            share, floor, mode, reason = 0.25, "urgent", "low_battery", f"low battery {m['battery_pct']}%"
        elif draining:
            share, floor, mode, reason = 0.25, "normal", "battery", "on battery" if m["on_battery"] else "not charging"
        elif m["user_active"]:
            share, mode, reason = 0.5, "quiet", "user active"
    if m["memory_pressure"] >= CRITICAL:
        mode, reason = "throttled", "memory critical"
        stop = "the machine is out of memory"
    elif m["disk_free_gb"] < DISK_FLOOR_GB:
        stop = f"disk has {m['disk_free_gb']:g} GB free, under {DISK_FLOOR_GB} GB"
    elif m.get("process_limit") and m["processes"] > PROCESS_SHARE * m["process_limit"]:
        stop = f"{m['processes']} processes run, of the {m['process_limit']} allowed"
    cores, ram = full_budget(m)
    return {"mode": mode, "reason": reason, "budget": (max(1.0, cores * share), ram * share), "floor": floor, "stop": stop}


def cpu_ticks():
    """(busy, all) CPU ticks since boot, or None."""
    try:
        if LINUX:
            v = [int(x) for x in Path("/proc/stat").read_text().split("\n", 1)[0].split()[1:9]]
            idle = v[3] + v[4]
            return sum(v) - idle, sum(v)
        lib = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
        ticks, count = (ctypes.c_uint * 4)(), ctypes.c_uint(4)
        if lib.host_statistics(lib.mach_host_self(), 3, ticks, ctypes.byref(count)):
            return None
        return ticks[0] + ticks[1] + ticks[3], sum(ticks)
    except (OSError, ValueError, IndexError):
        return None


def busy_pct(before, after):
    """The CPU's busy share between two readings; the Mac's counters are 32 bits wide and wrap, which reads as None."""
    if "cpu_busy_pct" in forced():
        return forced()["cpu_busy_pct"]
    if not before or not after or after[1] <= before[1] or after[0] < before[0]:
        return None
    return round(100.0 * (after[0] - before[0]) / (after[1] - before[1]), 1)


def proc_table():
    """processes() read from /proc, in this process: the leader looks every second while a job runs, and a `ps` each time is a process start."""
    table = {}
    boot = next(int(l.split()[1]) for l in Path("/proc/stat").read_text().splitlines() if l.startswith("btime"))
    tick, page = os.sysconf("SC_CLK_TCK"), os.sysconf("SC_PAGE_SIZE")
    for name in os.listdir("/proc"):
        if not name.isdigit():
            continue
        try:
            f = Path(f"/proc/{name}/stat").read_text().rsplit(")", 1)[1].split()
        except (OSError, IndexError):
            continue   # it ended while we looked
        if f[0] == "Z":
            continue
        table[int(name)] = {"ppid": int(f[1]), "pgid": int(f[2]), "rss_gb": int(f[21]) * page / 1024 ** 3,
                            "start": boot + int(f[19]) / tick}
    return table or None


def mac_processes(what=0, which=0):
    """processes() asked of the Mac's kernel itself, as `ps` does; WHAT=1 asks for the process WHICH alone. Memory is not in it:
    see footprint_gb."""
    libc = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
    mib, size = (ctypes.c_int * 4)(1, 14, what, which), ctypes.c_size_t(0)   # CTL_KERN, KERN_PROC, KERN_PROC_ALL or KERN_PROC_PID
    for _ in range(5):   # the list may outgrow the room between the two calls
        if libc.sysctl(mib, 4 if what else 3, None, ctypes.byref(size), None, ctypes.c_size_t(0)):
            return None
        size.value += size.value // 4 + KINFO
        room = ctypes.create_string_buffer(size.value)
        if libc.sysctl(mib, 4 if what else 3, room, ctypes.byref(size), None, ctypes.c_size_t(0)) == 0:
            break
    else:
        return None
    table, raw = {}, room.raw
    for at in range(0, size.value - KINFO + 1, KINFO):   # struct kinfo_proc
        sec, usec = struct.unpack_from("=qi", raw, at)
        (stat,), (pid,), (ppid, pgid) = (struct.unpack_from(f, raw, at + off) for f, off in (("=b", 36), ("=i", 40), ("=ii", 560)))
        if stat != ZOMBIE:
            table[pid] = {"ppid": ppid, "pgid": pgid, "rss_gb": 0.0, "start": sec + usec / 1e6}
    return table


def processes():
    """{pid: {ppid, pgid, rss_gb, start}} of everything alive, or None when the system says nothing: no news is not death."""
    if LINUX:
        with contextlib.suppress(OSError, ValueError, StopIteration):
            return proc_table()
        return None
    return mac_processes() or None


def gone(pid, start):
    """Whether the process PID that started at START has ended; no answer does not make it so."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    except PermissionError:
        pass
    now = started(pid)
    return bool(now and start) and not same_start(now, start)


def started(pid):
    """When PID started, in seconds since 1970, or 0.0 if it is gone. Never as text in local time: a session may have a time
    zone of its own (TZ), the leader does not, and then no process was the one it knew and it could stop none."""
    if LINUX:
        try:
            boot = next(int(l.split()[1]) for l in Path("/proc/stat").read_text().splitlines() if l.startswith("btime"))
            ticks = int(Path(f"/proc/{int(pid)}/stat").read_text().rsplit(")", 1)[1].split()[19])
            return boot + ticks / os.sysconf("SC_CLK_TCK")
        except (OSError, ValueError, IndexError, StopIteration):
            return 0.0
    return (mac_processes(1, int(pid)) or {}).get(int(pid), {}).get("start", 0.0)


def same_start(a, b):
    """Whether two start times are one process's; Linux works them out from uptime and drifts a second."""
    try:   # a job queued by an older simq has its start as text
        a, b = (time.mktime(time.strptime(t, "%a %b %d %H:%M:%S %Y")) if isinstance(t, str) else t for t in (a, b))
    except ValueError:
        return False
    return bool(a and b) and abs(a - b) <= 2


def ancestors(pid, table):
    while pid in table and table[pid]["ppid"] > 1:
        pid = table[pid]["ppid"]
        yield pid


def family(root, start, table):
    """The pids of job ROOT: its process group and every descendant. Empty once the number belongs to another process."""
    if root in table and start and not same_start(table[root]["start"], start):
        return set()
    kids = {}
    for pid, p in table.items():
        kids.setdefault(p["ppid"], []).append(pid)
    todo = [pid for pid, p in table.items() if p["pgid"] == root or pid == root]
    found = set()
    while todo:
        pid = todo.pop()
        if pid not in found:
            found.add(pid)
            todo += kids.get(pid, [])
    return found


def footprint_gb(pid, table):
    """Memory PID really costs. On a Mac that is its footprint: RSS leaves out what is compressed or swapped, and showed
    14 GB for a mix that held 26."""
    if not LINUX:
        usage = (ctypes.c_uint64 * 12)()   # rusage_info_v0: a 16-byte uuid, then ten counters
        if ctypes.CDLL("/usr/lib/libproc.dylib").proc_pid_rusage(pid, 0, ctypes.byref(usage)) == 0:
            return usage[2 + 7] / 1024 ** 3
    return table[pid]["rss_gb"]


@functools.cache
def second_ticks():
    """How many units of the kernel's process times make a second."""
    if LINUX:
        return float(os.sysconf("SC_CLK_TCK"))
    base = (ctypes.c_uint32 * 2)()
    ctypes.CDLL("/usr/lib/libSystem.B.dylib").mach_timebase_info(ctypes.byref(base))
    return 1e9 * base[1] / base[0]


def cpu_seconds(pid):
    """(CPU seconds PID has used, those of its children that ended and were waited for), or None once it is gone."""
    if LINUX:
        try:
            f = Path(f"/proc/{pid}/stat").read_text().rpartition(")")[2].split()
        except (OSError, ValueError):
            return None
        own, kids = int(f[11]) + int(f[12]), int(f[13]) + int(f[14])
    else:
        usage = (ctypes.c_uint64 * 18)()   # rusage_info_v1: v0, then the same counters of ended children
        if ctypes.CDLL("/usr/lib/libproc.dylib").proc_pid_rusage(pid, 1, ctypes.byref(usage)):
            return None
        own, kids = usage[2] + usage[3], usage[12] + usage[13]
    return own / second_ticks(), kids / second_ticks()


class CpuMeter:
    """The CPU seconds of a job, with the processes too short-lived for any pass to see: those arrive in their parent's
    count of ended children, less what was already counted while they were seen alive."""
    def __init__(self):
        self.seen = {}      # pid -> (ppid, own, kids)
        self.counted = {}   # pid -> seconds of its vanished children that are in the total already
        self.total = 0.0

    def read(self, pids, table):
        now = {p: (table[p]["ppid"], *t) for p in pids if (t := cpu_seconds(p))}
        for pid in self.seen.keys() - now.keys():
            ppid, own, kids = self.seen[pid]
            while ppid in self.seen and ppid not in now:   # its parent went too: whoever is left above waits for both
                ppid = self.seen[ppid][0]
            self.counted[ppid] = self.counted.get(ppid, 0.0) + own + kids + self.counted.pop(pid, 0.0)
        for pid, (_, own, kids) in now.items():
            _, own_before, kids_before = self.seen.get(pid, (0, 0.0, 0.0))
            if own < own_before or kids < kids_before:   # the number belongs to another process now
                own_before = kids_before = 0.0
            new = kids - kids_before
            known = min(new, self.counted.get(pid, 0.0))
            if known:
                self.counted[pid] -= known
            self.total += own - own_before + new - known
        self.seen = now
        return self.total
