"""Shutting down the simulators a job leaves running."""
import fcntl
import os
import plistlib
import re
import subprocess
import sys
import time
from pathlib import Path

import simq_machine as machine
import simq_store as store

HOME = Path.home()
SEEN = store.DIR / "idle-since.json"
IDLE_MINUTES = 10
# All of them together stay under simq_lead.UNLAUNCHED_SEC: a simulator job reaps before it starts.
TURN_SEC, PS_SEC, SHUTDOWN_SEC = machine.forced().get("reap_turn_sec", 15), 10, 45


def host_commands():
    """Command lines of every process on this Mac that may be using a simulator; none when ps says nothing. Not the
    simulators' own, and not one shutting a simulator down: another queue's reap would count as a user of it."""
    lines = machine.output("ps", "-axo", "command=", timeout=PS_SEC).splitlines()
    return [l for l in lines if "/CoreSimulator/Devices/" not in l and "launchd_sim" not in l
            and "simq" not in l and "simctl shutdown" not in l]


def booted():
    """{udid: when it booted} for every running simulator, from its launchd_sim process:
    `simctl list` can take minutes on a loaded Mac. None when ps says nothing."""
    if machine.LINUX:
        return {}
    lines = machine.output("ps", "-axo", "lstart=,command=", timeout=PS_SEC).splitlines()
    if not lines:
        return None
    found = (re.match(r"(\w+ +\w+ +\d+ [\d:]+ \d+) +launchd_sim .*/CoreSimulator/Devices/([0-9A-F-]{36})/", l) for l in lines)
    return {m[2]: time.mktime(time.strptime(m[1], "%a %b %d %H:%M:%S %Y")) for m in found if m}


def device_name(udid):
    try:
        return plistlib.loads((HOME / "Library/Developer/CoreSimulator/Devices" / udid / "device.plist").read_bytes())["name"]
    except (OSError, ValueError, KeyError):
        return udid


def in_time_of(job, boot):
    """Whether a simulator booted at BOOT did so while JOB ran; ps gives whole seconds."""
    return int(job["started"]) <= boot <= job.get("ended", float("inf"))


def finished_with(sims, named, running, over, idle_since, now):
    """Which of SIMS ({udid: boot time}) to shut down. Never one a process has NAMED, nor
    one that booted while a RUNNING job ran, which may be that job's. Of the rest, one that
    booted while a job now OVER ran goes at once; any other after IDLE_MINUTES, and not while
    a simulator job runs: a job that launches an app and then only watches its files names
    no simulator for minutes at a time, and the Wavelength film was shut down at frame 72
    that way. A heavy job uses no simulator it did not boot."""
    out = []
    for u, boot in sims.items():
        if u in named or any(in_time_of(j, boot) for j in running):
            continue
        left = any(in_time_of(j, boot) for j in over)
        if left or (now - idle_since.get(u, now) >= IDLE_MINUTES * 60
                    and all(j.get("kind") == "heavy" for j in running)):
            out.append(u)
    return out


def reap(_=None):
    """Shuts down every simulator `finished_with` picks."""
    store.make_dirs()
    if store.job_ids():
        store.ensure_leader()
    with open(store.DIR / "reap", "a") as turn:
        until = time.monotonic() + TURN_SEC
        while not store.try_lock(turn, fcntl.LOCK_EX):
            if time.monotonic() > until:
                return   # the record of this job stays, for the next reap
            time.sleep(0.2)
        sims, now = booted(), time.time()
        over = {i: r for i in store.job_ids(store.ENDED) if (r := store.read_json(store.ENDED / f"{i}.json"))}
        done = []
        if sims is None:
            return
        if sims:
            running = [j for j in store.read_jobs() if j["state"] == "running" and j["id"] not in over]
            host = host_commands()
            if not host:
                return
            names = {u: device_name(u) for u in sims}
            named = {u for u, name in names.items() if any(u in l or f"name={name}" in l for l in host)}
            seen = store.read_json(SEEN, {})
            seen = {u: seen.get(u, now) for u in sims if u not in named}
            if any(j.get("kind") != "heavy" for j in running):
                seen = {}
            done = finished_with(sims, named, running, over.values(), seen, now)
            store.write_json(SEEN, {u: t for u, t in seen.items() if u not in done})
    # All at once: one at a time took two minutes each under load.
    stopping = {u: subprocess.Popen(["xcrun", "simctl", "shutdown", u], stdout=subprocess.DEVNULL,
                                    stderr=subprocess.DEVNULL) for u in done}
    until = time.monotonic() + SHUTDOWN_SEC
    for u, p in stopping.items():
        try:
            code = p.wait(max(0.0, until - time.monotonic()))
        except subprocess.TimeoutExpired:
            p.kill()
            code = p.wait()
        print(f"simq: shut down {names[u]} ({u}), nobody is using it" if code == 0
              else f"simq: could not shut down {names[u]} ({u}); the next reap tries again", file=sys.stderr)
    # A record stays until every simulator of its time is down, so a failed shutdown is tried again.
    sims = booted() if done else sims
    if sims is None:
        return
    clearing = store.job_ids()   # the leader has yet to clear these, and would write the record again
    for i, record in over.items():
        if i not in clearing and not any(in_time_of(record, boot) for boot in sims.values()):
            (store.ENDED / f"{i}.json").unlink(missing_ok=True)
