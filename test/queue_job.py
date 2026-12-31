"""Jobs in a queue folder of a test's own, alive the way simq knows it: something holds each one's lock.

  test/queue_job.py DIR < jobs.json    puts the jobs of a JSON list there and prints the process ids to kill at the end"""
import atexit
import contextlib
import fcntl
import json
import os
import signal
import subprocess
import sys
from pathlib import Path

LIB = Path(__file__).resolve().parent.parent / "lib"
fake_job_pids = {}


def end_fake_job(key):
    with contextlib.suppress(KeyError, ProcessLookupError):
        os.kill(fake_job_pids.pop(key), signal.SIGKILL)


def end_with_me():
    atexit.register(lambda: [end_fake_job(key) for key in list(fake_job_pids)])


def queue_job(simq_dir, job):
    """A job as simq leaves it, on a `sleep` of its own that holds the job's lock, so the lock goes when the job does.
    A running one fills the machine: the leader leaves the waiting ones queued after it waiting."""
    for d in ("jobs", "locks", "runs"):
        (simq_dir / d).mkdir(parents=True, exist_ok=True)
    key = (str(simq_dir), job["id"])
    end_fake_job(key)
    with open(simq_dir / "locks" / str(job["id"]), "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        # Its parent ends at once: a killed child of this test would stay in the process table until it is waited for.
        pid = int(subprocess.check_output(
            [sys.executable, "-c", "import subprocess; print(subprocess.Popen(['sleep', '900'], start_new_session=True, close_fds=False, "
             "stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).pid)"],
            pass_fds=(lock.fileno(),), text=True))
    fake_job_pids[key] = pid
    job = {"req_cores": 64 if job["state"] == "running" else 1, "req_ram_gb": 1, **job, "pid": pid}
    order, start = json.loads(subprocess.check_output(
        [sys.executable, "-c", "import json, sys, simq_lead, simq_machine; job = json.loads(sys.argv[1]); "
         "print(json.dumps([simq_lead.order_number(job), simq_machine.started(job['pid'])]))", json.dumps(job)],
        cwd=LIB, text=True))
    if job["state"] == "running":
        (simq_dir / "runs" / f"{job['id']}.json").write_text(json.dumps({"pgid": pid, "start": start}))
    (simq_dir / "jobs" / f"{job['id']}.json").write_text(json.dumps({**job, "at": order, "pid_start": start}))


if __name__ == "__main__":
    for j in json.load(sys.stdin):
        queue_job(Path(sys.argv[1]), j)
    print(*fake_job_pids.values())
