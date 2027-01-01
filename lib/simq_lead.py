"""The leader: the one process that starts, limits and clears jobs. It owns no job, so killing it at any moment loses
nothing: every simq checks once a second that there is one, and the next one reads the same files."""
import collections
import contextlib
import fcntl
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import deadlines
import simq_log
import simq_machine as machine
import simq_sched as sched
import simq_store as store

PASS_SEC = 1.0
MAX_GAP_SEC = 5.0          # one pass never counts more run time than this, so a sleeping laptop times nothing out
SAVE_RAN_SEC = 10.0
KILL_AFTER_SEC = machine.forced().get("kill_after_sec", 30.0)
UNLAUNCHED_SEC = machine.forced().get("unlaunched_sec", 120.0)
EMPTY_SEC = machine.forced().get("empty_sec", 60.0)
READ_MACHINE_SEC = 15.0
TIDY_SEC = 600.0
KEEP_LOCKS = 200
KEEP_PEAKS = 50
BUSIEST_SEC = machine.forced().get("busiest_sec", 180.0)   # a job books what it used over its busiest stretch this long
TAUGHT_SEC = machine.forced().get("taught_sec", 10.0)      # a run shorter than this says nothing about its kind
LEAST_CORES = 0.5
MINUTE = 60.0
RUNAWAY_SHARE = 0.75       # of the processes one user may have
RANK = ("low", "normal", "high", "urgent")
SOURCES = [store.SCRIPT, *sorted(Path(__file__).resolve().parent.glob("simq_*.py"))]


def signature():
    return [(p.stat().st_mtime_ns, p.stat().st_size) if p.exists() else None for p in SOURCES]


LOADED = signature()   # taken before anything can change under a leader that has just started


def order_number(job):
    due = deadlines.parse_iso_ts(job["due_at"]) if job.get("due_at") else None
    return sched.order_number(job["enqueued"], job["priority"], due or None, float(job.get("est_sec") or 0))


def ceiling_gb(job):
    """The memory at which a job is stopped, whatever the rest of the machine is doing; never less than it reserved."""
    if job.get("max_ram_gb"):
        return float(job["max_ram_gb"])
    return max(job["req_ram_gb"], min(max(2.5 * job["req_ram_gb"], 8.0), machine.ram_gb() * machine.RAM_SHARE * 0.9))


def note(text):
    with contextlib.suppress(OSError):   # a full disk
        print(f"{time.strftime('%F %T %Z')} {text}", file=sys.stderr, flush=True)


def signal_all(pids, sig):
    for pid in pids:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.kill(pid, sig)


class Leader:
    def __init__(self):
        self.clocks = {}      # (id, what) -> seconds counted
        self.peaks = {}       # id -> most memory seen, GB
        self.meters = {}      # id -> the CPU seconds it has used
        self.used = {}        # id -> [(seconds run, CPU seconds used)] over the last BUSIEST_SEC
        self.busiest = {}     # id -> the cores it used over its busiest stretch
        self.unsaved = {}     # id -> a job the full disk would not take
        self.last = time.monotonic()
        self.gap = 0.0
        self.machine, self.machine_at = None, -READ_MACHINE_SEC
        self.ticks = None
        self.minute = collections.deque()   # (time, CPU ticks) over the last minute
        self.busy = None
        self.tidied = -TIDY_SEC
        self.table = None

    def tick(self, job, what):
        """Seconds WHAT has been true of JOB since a pass first saw it."""
        key = (job["id"], what)
        self.clocks[key] = self.clocks[key] + self.gap if key in self.clocks else 0.0
        return self.clocks[key]

    def save(self, job):
        """On a full disk the job is kept here instead: the job that filled it still has to be stopped."""
        try:
            store.write_json(store.job_path(job["id"]), job)
            self.unsaved.pop(job["id"], None)
        except OSError as e:
            self.unsaved[job["id"]] = job
            note(f"#{job['id']} not saved: {e}")

    def drop(self, job):
        """JOB is over: its room is free."""
        jid = job["id"]
        with contextlib.suppress(OSError):   # a full disk must not keep its room taken
            if job.get("started") and not (store.ENDED / f"{jid}.json").exists():
                store.write_json(store.ENDED / f"{jid}.json", {"id": jid, "started": job["started"], "ended": time.time(),
                                                              "pgid": job.get("pgid")})
            self.learn(job)
        store.job_path(jid).unlink(missing_ok=True)
        (store.RUNS / f"{jid}.json").unlink(missing_ok=True)
        self.clocks = {k: v for k, v in self.clocks.items() if k[0] != jid}
        for kept in (self.peaks, self.meters, self.used, self.busiest):
            kept.pop(jid, None)
        self.unsaved.pop(jid, None)

    def learn(self, job):
        if not job.get("sig"):
            return
        cores, used = self.busiest.get(job["id"], job.get("busiest_cores")), self.used.get(job["id"])
        if cores is None and used and used[-1][0] >= TAUGHT_SEC:
            cores = used[-1][1] / used[-1][0]
        peak = max(self.peaks.get(job["id"], 0.0), float(job.get("peak_gb") or 0.0))
        for path, seen in ((store.LEARNED, peak or None), (store.LEARNED_CORES, cores)):
            if seen is not None:
                learned = store.read_json(path, {})
                learned[job["sig"]] = [*learned.get(job["sig"], []), round(seen, 2)][-KEEP_PEAKS:]
                store.write_json(path, learned)

    def book(self, job, ran, pids, table):
        """Once JOB has run for BUSIEST_SEC it books the cores it used over its busiest stretch, never less than its kind
        is known to use nor more than it was given. Until then it may only be starting, and keeps what it booked."""
        used = self.used.setdefault(job["id"], collections.deque())
        used.append((ran, self.meters.setdefault(job["id"], machine.CpuMeter()).read(pids, table)))
        while len(used) > 1 and ran - used[1][0] >= BUSIEST_SEC:
            used.popleft()
        sec = ran - used[0][0]
        busiest = self.busiest.get(job["id"], job.get("busiest_cores"))
        if sec >= BUSIEST_SEC:
            busiest = max(round((used[-1][1] - used[0][1]) / sec, 2), busiest or 0.0)
        if busiest is not None and job.get("cores"):
            self.busiest[job["id"]] = job["busiest_cores"] = busiest
            job["req_cores"] = min(job["cores"], max(busiest, job.get("known_cores") or 0.0, LEAST_CORES))

    def stop(self, job, why, text):
        """Marks JOB to be stopped. The mark is on disk before any signal, so its simq always knows why it ended."""
        if not job.get("stop"):
            job["stop"] = {"why": why, "text": text}
            self.save(job)

    def press(self, job, pids):
        """Ends a job marked to stop: asked once, killed 30 s later."""
        if not job["stop"].get("asked"):
            job["stop"]["asked"] = True
            self.save(job)
            signal_all(pids, signal.SIGTERM)
        elif self.tick(job, "stopping") > KILL_AFTER_SEC:
            signal_all(pids, signal.SIGKILL)

    def tend(self, job):
        """One running job: counts its time and memory, stops it past its limits, clears it once nothing of it is left."""
        living = store.alive(job)
        if not living:
            self.table = machine.processes()   # older than its last breath, the table may miss what it just started
        table = self.table
        if table is None:
            return
        run = store.read_json(store.RUNS / f"{job['id']}.json", {})
        if run and not job.get("pgid"):
            job.update(pgid=run["pgid"], pgid_start=run["start"])
            self.save(job)
        pids = machine.family(job["pgid"], job.get("pgid_start"), table) if job.get("pgid") else set()
        if not living:
            if not pids:
                self.drop(job)
                return
            self.stop(job, "orphan", "what it left running was stopped")
        elif job.get("held"):
            return
        elif not run:
            if self.tick(job, "unlaunched") > UNLAUNCHED_SEC + (float(job.get("calm_minutes") or 0) * 60 if job.get("calm") else 0):
                self.kill_runner(job)
            return
        else:
            self.limit(job, pids, table)
        if job.get("stop") and pids:
            self.press(job, pids)

    def limit(self, job, pids, table):
        if not pids:
            if self.tick(job, "empty") > EMPTY_SEC:
                self.kill_runner(job)
            return
        self.clocks.pop((job["id"], "empty"), None)
        ran = float(job.get("ran") or 0.0) + self.tick(job, "unsaved")
        gb = sum(machine.footprint_gb(p, table) for p in pids)
        self.book(job, ran, pids, table)
        self.peaks[job["id"]] = max(gb, self.peaks.get(job["id"], float(job.get("peak_gb") or 0.0)))
        if ran > sched.limit_sec(job):
            self.stop(job, "timeout", f"ran past {job['timeout_min']:g} minutes; stopping it")
        elif gb > ceiling_gb(job):
            self.stop(job, "memory", f"stopped: {gb:.1f} GB of memory exceeds its hard ceiling {ceiling_gb(job):.1f} GB")
        if self.clocks[(job["id"], "unsaved")] >= SAVE_RAN_SEC:
            job.update(ran=round(ran, 1), peak_gb=round(self.peaks[job["id"]], 2))
            self.save(job)
            self.clocks[(job["id"], "unsaved")] = 0.0
        job["ran"], job["now_gb"], job["now_processes"] = ran, gb, len(pids)

    def kill_runner(self, job):
        """JOB's simq holds its lock but does nothing: with it gone the job clears like any other."""
        pid = job.get("holder") or job["pid"]
        if machine.same_start(self.table.get(pid, {}).get("start"), job.get("pid_start")):
            note(f"#{job['id']}: its simq {pid} holds the lock but does nothing; killing it "
                 f"({ {k[1]: round(t, 1) for k, t in self.clocks.items() if k[0] == job['id']} })")
            signal_all([pid], signal.SIGKILL)

    def relieve(self, running):
        """Only when the machine is out of memory, or nearly out of processes: stops the job furthest over what it
        reserved, or the one that holds most of the processes."""
        if any(j.get("stop") for j in running):
            return
        count, limit = self.machine["processes"], self.machine["process_limit"]
        most = max(running, key=lambda j: j.get("now_processes", 0), default=None)
        if limit and count > RUNAWAY_SHARE * limit and most and most.get("now_processes", 0) > count / 2:
            self.stop(most, "processes", f"stopped: it held {most['now_processes']} of the {limit} processes this machine allows")
            return
        if self.machine["memory_pressure"] <= machine.CRITICAL:
            return
        over = max(running, key=lambda j: j.get("now_gb", 0) - j["req_ram_gb"], default=None)
        if over and over.get("now_gb", 0) > over["req_ram_gb"]:
            self.stop(over, "pressure", f"stopped: the machine ran out of memory and it held {over['now_gb']:.1f} GB "
                                        f"after reserving {over['req_ram_gb']:.1f}")

    def heed(self, jobs):
        """Applies what people asked for."""
        for f in sorted(store.REQUESTS.glob("*.json")):
            r = store.read_json(f, {})
            job = jobs.get(r.get("id"))
            if job and r.get("rm"):
                if job["state"] == "waiting":
                    store.job_path(job["id"]).unlink(missing_ok=True)
                    del jobs[job["id"]]
                elif job.get("held"):
                    signal_all([job["holder"]] if job.get("holder") else [], signal.SIGTERM)
                else:
                    self.stop(job, "removed", "stopped: somebody took it out of the queue")
            elif job:
                changes = r.get("set", {})
                job.update(changes)
                for k in [k for k, v in changes.items() if v is None]:
                    del job[k]
                if "at" not in changes:
                    job["at"] = order_number(job)
                self.save(job)
            f.unlink(missing_ok=True)

    def one_pass(self):
        now = time.monotonic()
        self.gap, self.last = min(max(0.0, now - self.last), MAX_GAP_SEC), now
        os.utime(store.LEADER, (machine.clock(),) * 2)
        if now - self.machine_at >= READ_MACHINE_SEC:
            self.machine, self.machine_at = machine.read(), now
        else:
            self.machine["memory_pressure"] = machine.forced().get("memory_pressure") or machine.memory_pressure()
        ticks = machine.cpu_ticks()
        self.busy, self.ticks = machine.busy_pct(self.ticks, ticks) or self.busy, ticks
        self.minute.append((now, ticks))
        while len(self.minute) > 1 and now - self.minute[1][0] >= MINUTE:
            self.minute.popleft()
        whole = now - self.minute[0][0] >= MINUTE or "cpu_busy_pct" in machine.forced()
        self.machine["busy_minute_pct"] = machine.busy_pct(self.minute[0][1], ticks) if whole else None
        self.machine["processes"], self.machine["process_limit"] = machine.process_count()

        jobs = {j["id"]: self.unsaved.get(j["id"], j) for j in store.read_jobs()}
        unread = [i for i in store.job_ids() if i not in jobs]
        for i in unread:   # a power cut leaves empty files, and one nobody holds would keep the queue shut for ever
            if not store.locked_elsewhere(store.LOCKS / str(i)) and store.read_json(store.job_path(i)) is None:
                store.job_path(i).unlink(missing_ok=True)
        for j in jobs.values():
            time_held(j)
        self.heed(jobs)
        waiting = []
        running = [j for j in jobs.values() if j["state"] == "running"]
        self.table = machine.processes() if running else {}
        for j in running:
            self.tend(j)
        self.relieve(running)
        for j in jobs.values():
            if j["state"] != "waiting":
                continue
            if store.alive(j):
                waiting.append(j)
            else:
                self.drop(j)
        running = [j for j in running if store.job_path(j["id"]).exists()]
        rules = machine.policy(self.machine)
        barred = {j["id"]: rules["reason"] for j in waiting if RANK.index(j["priority"]) < RANK.index(rules["floor"])}
        start, why = sched.plan(waiting, running, rules["budget"], time.time(), barred, rules["stop"])
        if not unread:
            for j in start:
                j.update(state="running", started=time.time())
                store.write_json(store.job_path(j["id"]), j)   # on a full disk nothing starts: its simq could not know
        if now - self.tidied >= TIDY_SEC:
            self.tidied = now
            tidy()
        cores, ram = sched.used(running + start)
        store.write_json(store.LINE, {"beat": machine.clock(), "order": [j["id"] for j in sched.in_line(waiting) if j not in start], "why": why,
                                      "running": [j["id"] for j in running + start],
                                      "cpu_busy_pct": self.busy, "machine": self.machine, "mode": rules["mode"],
                                      "reason": rules["reason"], "stop": rules["stop"], "budget": rules["budget"], "used": [cores, ram]})
        return bool(jobs)

    def lead(self, turn):
        """Works until there are no jobs, until the lock TURN is no longer the queue's (somebody deleted its folder), or
        until simq itself has been updated and the new one checks out."""
        with contextlib.suppress(OSError):
            store.write_json(store.LEADER_INFO, {"pid": os.getpid(), "start": machine.started(os.getpid())})
        mine, refused = LOADED, None
        while True:
            busy = True
            try:
                busy = self.one_pass()
            except Exception as e:   # a full disk passes; a queue without its leader does not
                note(f"pass failed: {e!r}")
            if not holds(turn):
                return
            if not busy and not store.job_ids() and not any(store.REQUESTS.glob("*.json")):
                store.LEADER_INFO.unlink(missing_ok=True)
                return
            found = signature()
            if found not in (mine, refused):
                time.sleep(PASS_SEC)   # git is still writing the other files
                if found == signature():
                    if subprocess.run([sys.executable, str(store.SCRIPT), "lead", "--check"], stdin=subprocess.DEVNULL,
                                      timeout=60).returncode == 0:
                        os.execv(sys.executable, [sys.executable, str(store.SCRIPT), "lead", "--serve"])
                    note("the new simq fails its own check; the old one stays")
                    refused = found
            time.sleep(PASS_SEC)


def holds(turn):
    """Whether the open file TURN is still the leader's lock file."""
    try:
        return os.path.samestat(os.fstat(turn.fileno()), store.LEADER.stat())
    except FileNotFoundError:
        return False


def time_held(job):
    """Nothing counts the time of room somebody holds, so it is all of the time since."""
    if job.get("held") and job.get("started"):
        job["ran"] = time.time() - job["started"]


def tidy():
    ids = set(store.job_ids())
    locks = sorted((int(p.name) for p in store.LOCKS.iterdir() if p.name.isdigit()), reverse=True)
    for i in locks[KEEP_LOCKS:]:   # the newest stay: they are what keeps ids from being used twice
        if i not in ids:
            (store.LOCKS / str(i)).unlink(missing_ok=True)
    for p in store.RUNS.glob("*.json"):
        if int(p.stem) not in ids:
            p.unlink(missing_ok=True)
    simq_log.prune_logs(ids)
    log = store.DIR / "leader.log"
    if log.exists() and log.stat().st_size > 1024 ** 2:
        os.truncate(log, 0)


def main(args):
    store.make_dirs()
    if args == ["--check"]:
        jobs = store.read_jobs()
        m = machine.read()
        sched.plan([j for j in jobs if j["state"] == "waiting"], [j for j in jobs if j["state"] == "running"],
                   machine.policy(m)["budget"], time.time())
        return
    if args != ["--serve"]:
        if os.fork():
            os._exit(0)   # the simq that started it goes on; the leader belongs to nobody
        os.setsid()
    with open(store.LEADER, "a") as turn:
        until = time.monotonic() + 2
        while not store.try_lock(turn, fcntl.LOCK_EX):   # a simq looking whether there is a leader holds it for a moment
            if time.monotonic() > until:
                return
            time.sleep(0.02)
        Leader().lead(turn)
