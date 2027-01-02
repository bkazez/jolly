"""Jobs in a queue folder of a test's own, alive the way stile knows it: something holds each one's lock.

  test/queue_job.py DIR < jobs.json    puts the jobs of a JSON list there and prints the process ids to kill at the end"""
import atexit
import contextlib
import fcntl
import json
import os
import re
import signal
import subprocess
import sys
import time
from pathlib import Path

SCHED = Path(__file__).resolve().parent.parent / "go/internal/sched/sched.go"
fake_job_pids = {}


def head_start():
    """{priority: seconds a job of it goes ahead}, as the queue's scheduler has it."""
    body = re.search(r"var HeadStart = map\[string\]float64\{(.*?)\}", SCHED.read_text()).group(1)
    return {k: eval(v, {"Hour": 3600.0}) for k, v in re.findall(r'"(\w+)":\s*([^,]+)', body)}


def stile_bin():
    """STILE_BIN, or a build of go/cmd/stile made once for this test run."""
    if not os.environ.get("STILE_BIN"):
        import tempfile
        out = Path(tempfile.mkdtemp(prefix="stile-go-")) / "stile"
        subprocess.run(["go", "build", "-o", str(out), "./cmd/stile"], cwd=SCHED.parents[2], check=True)
        os.environ["STILE_BIN"] = str(out)
    return os.environ["STILE_BIN"]


def started(pid):
    """When PID started, in seconds since 1970, or 0.0 if it is gone."""
    if sys.platform.startswith("linux"):
        try:
            boot = next(int(l.split()[1]) for l in Path("/proc/stat").read_text().splitlines() if l.startswith("btime"))
            ticks = int(Path(f"/proc/{int(pid)}/stat").read_text().rsplit(")", 1)[1].split()[19])
            return boot + ticks / os.sysconf("SC_CLK_TCK")
        except (OSError, ValueError, IndexError, StopIteration):
            return 0.0
    text = subprocess.run(["ps", "-o", "lstart=", "-p", str(pid)], capture_output=True, text=True, env={**os.environ, "LC_ALL": "C"}).stdout.strip()
    return time.mktime(time.strptime(text, "%a %b %d %H:%M:%S %Y")) if text else 0.0


def end_fake_job(key):
    with contextlib.suppress(KeyError, ProcessLookupError):
        os.kill(fake_job_pids.pop(key), signal.SIGKILL)


def end_with_me():
    atexit.register(lambda: [end_fake_job(key) for key in list(fake_job_pids)])


def queue_job(simq_dir, job):
    """A job as stile leaves it, on a `sleep` of its own that holds the job's lock, so the lock goes when the job does.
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
    order, start = job["enqueued"] - head_start().get(job["priority"], 0.0), started(pid)
    if job["state"] == "running":
        (simq_dir / "runs" / f"{job['id']}.json").write_text(json.dumps({"pgid": pid, "start": start}))
    (simq_dir / "jobs" / f"{job['id']}.json").write_text(json.dumps({**job, "at": order, "pid_start": start}))


if __name__ == "__main__":
    for j in json.load(sys.stdin):
        queue_job(Path(sys.argv[1]), j)
    print(*fake_job_pids.values())
