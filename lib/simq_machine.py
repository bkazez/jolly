"""What simq knows about this machine: its size, its battery, its memory, its processes."""
import ctypes
import json
import os
import re
import shutil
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


def memory_pressure():
    if LINUX:
        m = meminfo()
        free = m["MemAvailable"] / (m["MemTotal"] or 1)
        return 4 if free < 0.05 else 3 if free < 0.10 else 2 if free < 0.20 else 1
    return number(r"(\d+)", output("sysctl", "-n", "kern.memorystatus_vm_pressure_level"), 1)


def forced():
    """SIMQ_TEST_MACHINE (JSON): fields of `read`, and waiting times, that a test sets."""
    return json.loads(os.environ.get("SIMQ_TEST_MACHINE") or "{}")


def ram_gb():
    if LINUX:
        return meminfo()["MemTotal"]
    return number(r"(\d+)", output("sysctl", "-n", "hw.memsize"), 16 * 1024 ** 3) / 1024 ** 3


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


def processes():
    """{pid: {ppid, pgid, rss_gb, start}} of everything alive, or None when ps says nothing: no news is not death."""
    table = {}
    for line in output("ps", "-axo", "pid=,ppid=,pgid=,stat=,rss=,lstart=", timeout=20).splitlines():
        f = line.split(None, 5)
        if len(f) == 6 and not f[3].startswith("Z"):
            table[int(f[0])] = {"ppid": int(f[1]), "pgid": int(f[2]), "rss_gb": int(f[4]) / 1024 ** 2, "start": f[5].strip()}
    return table or None


def gone(pid, start):
    """Whether the process PID that started at START has ended; a ps that says nothing does not make it so."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    except PermissionError:
        pass
    now = started(pid)
    # The simq from before 2027 wrote Linux's clock ticks, a number, which says nothing here.
    return bool(now) and isinstance(start, str) and bool(start) and not same_start(now, start)


def started(pid):
    """When PID started, as ps words it, or '' if it is gone."""
    return output("ps", "-o", "lstart=", "-p", str(pid)).strip()


def same_start(a, b):
    """Whether two ps start times are one process's; Linux works them out from uptime and drifts a second."""
    try:
        a, b = (time.mktime(time.strptime(t, "%a %b %d %H:%M:%S %Y")) for t in (a, b))
    except (TypeError, ValueError):
        return False
    return abs(a - b) <= 2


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
