"""simq's files, all under ~/.cache/simq, and who may touch them.

  leader            flock held by the one process that decides (simq_lead); its mtime is the time of the last pass on
                    machine.clock, since a full disk still takes that
  leader.json       {pid, start}: that process
  line.json         what it decided: the order, why each job waits, how busy the machine is
  locks/ID          flock held for a job's whole life by the simq that runs it. Held is alive, free is dead
  jobs/ID.json      the job. The simq that queues it writes it once; from then on only the leader does
  runs/ID.json      {pgid, start}: the process group the job's command runs in, written by its simq
  requests/*.json   what people ask of a job: {id, set: {...}} or {id, rm: true}. The leader applies and deletes them
  ended/ID.json     {started, ended, pgid, code}: kept until the simulators of its time are down
  events.jsonl      a line for each moment a job was queued, started or ended, only ever added to (see `record`); the board copies
                    them into its record of work
  learned.json      the most memory each of the last runs of a kind of command used, GB
  learned_cores.json  the cores each of them used, its mean over the run"""
import contextlib
import fcntl
import json
import os
import subprocess
import sys
import time
import uuid
from pathlib import Path

import simq_machine as machine

HOME = Path.home()
DIR = Path(os.environ.get("SIMQ_DIR") or HOME / ".cache/simq").expanduser()
LOCKS, JOBS, RUNS, REQUESTS, ENDED = (DIR / n for n in ("locks", "jobs", "runs", "requests", "ended"))
LEADER, LEADER_INFO, LINE = DIR / "leader", DIR / "leader.json", DIR / "line.json"
LEARNED, LEARNED_CORES = DIR / "learned.json", DIR / "learned_cores.json"
EVENTS = DIR / "events.jsonl"
SCRIPT = Path(__file__).resolve().parent.parent / "bin/simq"
BEAT_STALE_SEC = machine.forced().get("beat_stale_sec", 30.0)
BEAT_FRESH_SEC = 3.0
SPAWN_SEC = 5.0
leaderless_since = None


def make_dirs():
    for d in (LOCKS, JOBS, RUNS, REQUESTS, ENDED):
        d.mkdir(parents=True, exist_ok=True)


def read_json(path, empty=None):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return empty


def write_json(path, value):
    """Whole or not at all, so nobody ever reads half a file."""
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(value))
    tmp.replace(path)


def record(job, event, at=None, **more):
    """Adds EVENT of JOB to events.jsonl: 'queued' (again, when it goes back in line or to another computer's), 'started', and
    once 'ended'. A computer that ran it for another says 'done', as its files still have to go back."""
    if "uid" not in job:   # queued by a simq from before the record
        return
    if event == "ended" and job.get("guest"):
        event = "done"
    at = time.time() if at is None else at
    stamp = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(at)) + f".{int(at % 1 * 1000):03d}Z"
    line = {"at": stamp, "job": job["uid"], "event": event, "id": job["id"], "host": machine.HOST, "worker": job.get("worker") or "", **more}
    f = os.open(EVENTS, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
    try:
        os.write(f, (json.dumps(line) + "\n").encode())   # one write: lines of two processes never mix
    finally:
        os.close(f)


def try_lock(f, how):
    try:
        fcntl.flock(f, how | fcntl.LOCK_NB)
        return True
    except BlockingIOError:
        return False


def locked_elsewhere(path):
    """Whether some process holds the lock at PATH; None if there is no such file."""
    try:
        with open(path) as f:
            return not try_lock(f, fcntl.LOCK_SH)
    except FileNotFoundError:
        return None


def job_path(job_id):
    return JOBS / f"{job_id}.json"


def job_ids(folder=JOBS):
    return sorted(int(p.stem) for p in folder.glob("*.json") if p.stem.isdigit())


def read_jobs():
    return [j for j in (read_json(job_path(i)) for i in job_ids()) if j]


def claim():
    """(id, its lock, held). The file appears with the lock already taken, so nobody sees a new job as a dead one."""
    make_dirs()
    tmp = LOCKS / f".{uuid.uuid4().hex}"
    lock = open(tmp, "w")
    fcntl.flock(lock, fcntl.LOCK_EX)
    try:
        n = 1 + max([0, *job_ids(), *(int(p.name) for p in LOCKS.iterdir() if p.name.isdigit())])
        while True:
            try:
                os.link(tmp, LOCKS / str(n))
                return n, lock
            except FileExistsError:
                n += 1
    finally:
        tmp.unlink()


def alive(job):
    return bool(locked_elsewhere(LOCKS / str(job["id"])))


def beat_age():
    """Seconds since the leader's last pass, or None before its first; below 0 is from before a restart."""
    try:
        return machine.clock() - LEADER.stat().st_mtime
    except FileNotFoundError:
        return None


def ask(requests, wait=5.0):
    """Leaves REQUESTS for the leader; whether it took them all up within WAIT seconds."""
    make_dirs()
    files = []
    for i, r in enumerate(requests):
        files.append(REQUESTS / f"{time.time_ns()}-{i:04d}-{uuid.uuid4().hex[:8]}.json")
        write_json(files[-1], r)
    until = time.monotonic() + wait
    while any(f.exists() for f in files):
        if time.monotonic() > until:
            return False
        ensure_leader()
        time.sleep(0.05)
    return True


def leader_script():
    """The simq the leader runs. The machine's own queue is led by the installed one: a leader started from a worktree
    kept that worktree's code for hours after the worktree was deleted, and no update reached the queue."""
    installed = HOME / "bin/simq"
    return installed.resolve() if DIR == HOME / ".cache/simq" and installed.exists() else SCRIPT


def ensure_leader():
    """Starts the leader if there is none, and replaces one that has stopped working: a frozen process keeps its lock."""
    global leaderless_since
    age = beat_age()
    if age is not None and 0 <= age < BEAT_FRESH_SEC or locked_elsewhere(LEADER):
        if age is not None and age > BEAT_STALE_SEC and (info := read_json(LEADER_INFO)) \
                and machine.same_start(machine.started(info["pid"]), info["start"]):
            with contextlib.suppress(ProcessLookupError):
                os.kill(info["pid"], 9)
        leaderless_since = None
        return
    leaderless_since = leaderless_since or time.monotonic()
    with open(DIR / "spawn", "a") as turn:
        # One at a time, but a simq somebody stopped with ctrl-Z in here does not keep the queue without a leader.
        if not try_lock(turn, fcntl.LOCK_EX) and time.monotonic() - leaderless_since < 2 * SPAWN_SEC:
            return
        # Its own few variables: a CI runner kills whatever carries its RUNNER_TRACKING_ID when the CI job ends.
        env = {k: v for k, v in os.environ.items()
               if k in ("HOME", "PATH", "USER", "LANG", "TMPDIR") or k.startswith("SIMQ_") and k != "SIMQ_JOB"}
        with open(DIR / "leader.log", "a") as log:
            subprocess.run([sys.executable, str(leader_script()), "lead"], stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                           env=env, cwd="/", start_new_session=True)
        until = time.monotonic() + SPAWN_SEC
        while not locked_elsewhere(LEADER) and time.monotonic() < until:
            time.sleep(0.05)
