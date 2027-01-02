"""The leader: the one process that starts, limits and clears jobs. It owns no job, so killing it at any moment loses
nothing: every simq checks once a second that there is one, and the next one reads the same files."""
import collections
import contextlib
import fcntl
import math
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
KEEP_RUNS = 50
SETTLED_SEC = machine.forced().get("settled_sec", 180.0)   # a job that has run this long books what it uses
TAUGHT_SEC = machine.forced().get("taught_sec", 10.0)      # a run shorter than this says nothing about its kind
LEAST_CORES = 0.5
IDLE_SEC = machine.forced().get("idle_sec", 20.0)   # a job that used no CPU this long only waits
IDLE_CORES = 0.05                                   # what one that only waits still uses: its polling
BUSY_SEC = 30.0            # how long a stretch the busy CPU is measured over
YOUNG_SEC = 60.0           # a job younger than this may be about to use what it booked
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


def idle(used, ran):
    """JOB's processes used next to no CPU over the last IDLE_SEC: it waits for a lock, a shared build or another job, and
    books only the memory it holds until it goes on. The known cores of its kind would keep others behind one that waits."""
    window = min(IDLE_SEC, SETTLED_SEC)
    at, cpu = next(((at, cpu) for at, cpu in reversed(used) if at <= ran - window), (None, None))
    return at is not None and (used[-1][1] - cpu) / (ran - at) < IDLE_CORES


class Leader:
    def __init__(self):
        self.clocks = {}      # (id, what) -> seconds counted
        self.peaks = {}       # id -> most memory seen, GB
        self.meters = {}      # id -> the CPU seconds it has used
        self.used = {}        # id -> [(seconds run, CPU seconds used)] over the last SETTLED_SEC
        self.unsaved = {}     # id -> a job the full disk would not take
        self.last = time.monotonic()
        self.gap = 0.0
        self.machine, self.machine_at = None, -READ_MACHINE_SEC
        self.ticks = None
        self.stretch = collections.deque()   # (time, CPU ticks) over the last BUSY_SEC
        self.busy = None
        self.tidied = -TIDY_SEC
        self.table = None
        self.why = {}         # id -> why it still waited at the last pass

    def record(self, job, event, *args, **more):
        try:
            store.record(job, event, *args, **more)
        except OSError as e:
            note(f"#{job['id']} {event}, not recorded: {e}")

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
        end = store.read_json(store.ENDED / f"{jid}.json") or store.read_json(store.RUNS / f"{jid}.json", {})
        _, cpu_sec, peak = self.usage(job)
        self.record(job, "ended", end.get("ended"), exit=end.get("code"), cpu_sec=round(cpu_sec, 1), peak_gb=round(peak, 2),
                    why=(job.get("stop") or {}).get("why") or ("" if "code" in end else "killed"),
                    **{k: end[k] for k in ("image", "image_id") if end.get(k)})
        with contextlib.suppress(OSError):   # a full disk must not keep its room taken
            if job.get("started") and not (store.ENDED / f"{jid}.json").exists():
                store.write_json(store.ENDED / f"{jid}.json", {"id": jid, "started": job["started"], "ended": time.time(),
                                                              "pgid": job.get("pgid")})
            self.learn(job)
        store.job_path(jid).unlink(missing_ok=True)
        (store.RUNS / f"{jid}.json").unlink(missing_ok=True)
        self.clocks = {k: v for k, v in self.clocks.items() if k[0] != jid}
        for kept in (self.peaks, self.meters, self.used):
            kept.pop(jid, None)
        self.unsaved.pop(jid, None)

    def usage(self, job):
        """(seconds JOB ran, CPU seconds it used, the most memory it held in GB), as far as it was watched."""
        ran, cpu_sec = self.used.get(job["id"], [(job.get("ran") or 0.0, job.get("cpu_sec") or 0.0)])[-1]
        return ran, cpu_sec, max(self.peaks.get(job["id"], 0.0), float(job.get("peak_gb") or 0.0))

    def learn(self, job):
        if not job.get("sig"):
            return
        ran, cpu_sec, peak = self.usage(job)
        cores = cpu_sec / ran if ran >= TAUGHT_SEC else None
        for path, seen in ((store.LEARNED, peak or None), (store.LEARNED_CORES, cores)):
            if seen is not None:
                learned = store.read_json(path, {})
                learned[job["sig"]] = [*learned.get(job["sig"], []), round(seen, 2)][-KEEP_RUNS:]
                store.write_json(path, learned)

    def book(self, job, ran, pids, table):
        """Once JOB has been watched for SETTLED_SEC it books the cores it uses: the most of its mean, its mean of late and
        what its kind is known to use, within what it was given. Until then it may only be starting, and keeps its booking."""
        meter = self.meters.get(job["id"])
        if meter is None:
            meter = self.meters[job["id"]] = machine.CpuMeter()
            meter.read(pids, table)
            meter.total = max(meter.total, job.get("cpu_sec") or 0.0)   # a leader before this one saw children now gone
        used = self.used.setdefault(job["id"], collections.deque())
        used.append((ran, meter.read(pids, table)))
        while len(used) > 1 and ran - used[1][0] >= SETTLED_SEC:
            used.popleft()
        (since, before), (_, total) = used[0], used[-1]
        job["cpu_sec"] = round(total, 1)
        if idle(used, ran):
            job["idle"] = True
            if len(used) > 1:
                job["idle_sec"] = round((job.get("idle_sec") or 0.0) + ran - used[-2][0], 1)
        else:
            job.pop("idle", None)
        if ran - since >= SETTLED_SEC:
            uses = max(total / ran, (total - before) / (ran - since), job.get("known_cores") or 0.0, LEAST_CORES)
            job["req_cores"] = round(min(job.setdefault("cores", job["req_cores"]), uses), 2)

    def coming(self, job, sec):
        """The cores JOB has booked and the CPU reading over the last SEC seconds does not show yet: it has only started."""
        ran = float(job.get("ran") or 0.0)
        if ran >= YOUNG_SEC or job.get("idle"):
            return 0.0
        used = self.used.get(job["id"], [(0.0, 0.0)])
        before = next((cpu for at, cpu in reversed(used) if at <= ran - sec), 0.0)
        return max(0.0, job["req_cores"] - (used[-1][1] - before) / max(sec, PASS_SEC))

    def idle_cores(self, running):
        """How many more cores may be put to work, by what the machine does and what it was just given to do."""
        sec = self.stretch[-1][0] - self.stretch[0][0]
        busy = machine.busy_pct(self.stretch[0][1], self.stretch[-1][1])
        if busy is None:
            return math.inf
        self.machine["cores_busy"] = round(busy / 100 * self.machine["cpus"], 1)
        return machine.cores_to_fill(self.machine) - self.machine["cores_busy"] - sum(self.coming(j, sec) for j in running)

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
            self.measure_held(job, table)
            return
        elif not run:
            if self.tick(job, "unlaunched") > UNLAUNCHED_SEC + (float(job.get("calm_minutes") or 0) * 60 if job.get("calm") else 0):
                self.kill_runner(job)
            return
        else:
            self.limit(job, pids, table)
        if job.get("stop") and pids:
            self.press(job, pids)

    def measure_held(self, job, table):
        """Room somebody holds books what its process and everything under that use. Nothing here may stop them."""
        self.book(job, job["ran"], machine.family(job["pid"], None, table), table)   # its simq sees to it that PID is still the same
        if self.tick(job, "unsaved") >= SAVE_RAN_SEC:
            self.save(job)
            self.clocks[(job["id"], "unsaved")] = 0.0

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
            if job and r.get("place"):   # its own simq found room elsewhere: only a job still waiting may go
                if job["state"] == "waiting":
                    job.update(state="placed", placed={**r["place"], "since": time.time()})
                    self.save(job)
                    self.record(job, "started" if r.get("starts") else "queued", host=r["place"]["host"])
            elif job and r.get("note"):   # what its simq says of it (where it may run): never a change of its place in line
                job.update(r["note"])
                self.save(job)
            elif job and r.get("unplace"):   # that computer went away: back in line, in the same place
                if job["state"] == "placed":
                    job.update(state="waiting")
                    job.pop("placed", None)
                    job.update(r.get("set") or {})
                    self.save(job)
                    self.record(job, "queued", why=job.get("placement") or "")
            elif job and r.get("rm"):
                if job["state"] == "placed":
                    signal_all([job["pid"]], signal.SIGTERM)   # its simq stops the command there, then is over
                elif job["state"] == "waiting":
                    store.job_path(job["id"]).unlink(missing_ok=True)
                    self.record(job, "ended", why="removed")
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
                if changes.keys() & {"priority", "due_at"}:   # any other field, such as a note, keeps the place somebody dragged it to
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
        self.stretch.append((now, ticks))
        while len(self.stretch) > 1 and now - self.stretch[1][0] >= BUSY_SEC:
            self.stretch.popleft()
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
        for j in jobs.values():
            if j["state"] == "placed" and not store.alive(j):
                self.drop(j)   # the simq that sent it is gone, and with it the command there
        running = [j for j in running if store.job_path(j["id"]).exists()]
        rules = machine.policy(self.machine)
        barred = {j["id"]: rules["reason"] for j in waiting if RANK.index(j["priority"]) < RANK.index(rules["floor"])}
        barred.update({j["id"]: j["readying"] for j in waiting if j.get("readying")})   # what its simq gets ready first, such as cno
        start, why = sched.plan(waiting, running, rules["budget"], time.time(), barred, rules["stop"],
                                self.idle_cores(running))
        if not unread:
            for j in start:
                j.update(state="running", started=time.time())
                store.write_json(store.job_path(j["id"]), j)   # on a full disk nothing starts: its simq could not know
                self.record(j, "started", j["started"], why=self.why.get(j["id"], ""))
        self.why = why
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
