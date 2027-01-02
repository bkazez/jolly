"""Which waiting jobs start now. Pure: no clock, files or processes, so the tests can run years of queue in seconds.

A job is a dict: id, at, enqueued, req_cores, req_ram_gb, now_gb (once it runs), timeout_min (absent for a held slot), ran,
calm, cwd, reads_only.
A budget is (cores, ram_gb)."""
import math

HOUR = 3600.0
HEAD_START = {"urgent": 7 * 24 * HOUR, "high": 6 * HOUR, "normal": 0.0, "low": -6 * HOUR}
DEADLINE_MARGIN = 12 * HOUR
LONG_SEC = HOUR
SAME_CHECKOUT = "another job is running in this checkout"
PATIENCE_SEC = 600.0      # a job waits this long for idle CPU, then starts without: a full CPU only slows work
SHORT_LANE = (4.0, 8.0)   # cores and GB that long jobs together leave to short ones


def order_number(enqueued, priority, due=None, est_sec=0.0):
    """The place in line, fixed when the job is queued: two jobs never swap places by waiting, so nothing starves."""
    at = enqueued - HEAD_START.get(priority, 0.0)
    return at if due is None else min(at, due - est_sec - DEADLINE_MARGIN)


def in_line(waiting):
    return sorted(waiting, key=lambda j: (j["at"], j["id"]))


def move(waiting, ids, after=None):
    """{id: new order number} that puts the jobs IDS, in that order, right behind the job AFTER, or first in line.
    Only they get a new number, but where two numbers would otherwise tie."""
    line = in_line(waiting)
    moved = [next(j for j in line if j["id"] == i) for i in ids]
    rest = [j for j in line if j["id"] not in ids]
    cut = next((n + 1 for n, j in enumerate(rest) if j["id"] == after), 0)
    before, behind = rest[:cut], rest[cut:]
    low = before[-1]["at"] if before else (behind or moved)[0]["at"] - len(moved) - 1
    high = behind[0]["at"] if behind else low + len(moved) + 1
    step = (high - low) / (len(moved) + 1)
    new = [(j, low + step * n) for n, j in enumerate(moved, 1)] + [(j, j["at"]) for j in behind]
    changed, last = {}, low if before else -math.inf
    for job, at in new:
        at = max(at, last + 0.001)
        if at != job["at"]:
            changed[job["id"]] = at
        last = at
    return changed


def limit_sec(job):
    """How long JOB may run. A held slot, such as a CI job's, has no limit and is planned as an hour."""
    return float(job["timeout_min"]) * 60 if job.get("timeout_min") else HOUR


def ends(job, now):
    """The latest JOB can end. One already past its limit is being stopped; a held slot past its hour may go on, so it is
    given another: planned as over, it would keep every other job from starting."""
    left = limit_sec(job) - float(job.get("ran") or 0.0)
    return now + (left if left > 0 else 0.0 if job.get("timeout_min") else HOUR)


def used(jobs):
    """Cores and memory booked. A job that only waits books none of the cores and only the memory it holds."""
    busy = [j for j in jobs if not j.get("idle")]
    return (sum(j["req_cores"] for j in busy),
            sum(max(j["req_ram_gb"], j.get("now_gb") or 0.0) for j in busy) + sum(j.get("now_gb") or 0.0 for j in jobs if j.get("idle")))


def clash(a, b):
    """Whether A and B work in one checkout and one of them may write there: two builds write the same build folder."""
    return bool(a.get("cwd")) and a["cwd"] == b.get("cwd") and not (a.get("reads_only") and b.get("reads_only"))


def misfit(jobs, budget):
    """Why JOBS may not all run together, or ''. A job alone always may, so a job bigger than the machine still runs."""
    if len(jobs) < 2:
        return ""
    if any(j.get("calm") for j in jobs):
        return "a calm job runs alone"
    cores, ram = used(jobs)
    if cores > budget[0] + 1e-9:
        return f"cores {round(cores, 1):g} of {budget[0]:g}"
    if ram > budget[1] + 1e-9:
        return f"memory {ram:.1f} of {budget[1]:.1f} GB"
    long = [j for j in jobs if limit_sec(j) > LONG_SEC]
    if len(long) > 1:
        cores, ram = used(long)
        if cores > budget[0] - SHORT_LANE[0] + 1e-9 or ram > budget[1] - SHORT_LANE[1] + 1e-9:
            return f"long jobs leave {SHORT_LANE[0]:g} cores and {SHORT_LANE[1]:g} GB for short ones"
    return ""


def opening(job, running, budget, now):
    """(when JOB is sure to have room, which of RUNNING are still going then)."""
    left = sorted(running, key=lambda j: ends(j, now))
    when = now
    while left and misfit([*left, job], budget):
        when = ends(left.pop(0), now)
    return when, left


def plan(waiting, running, budget, now, barred=None, stop="", free=math.inf):
    """(jobs to start now, {id: why it waits}). BARRED gives a job's own reason to wait, such as a low battery; STOP
    is a reason to start nothing beside what runs. The first job short of room gets a reservation, the time it is sure
    to fit; a later one may start only if it cannot delay that.
    FREE is how many cores the machine has idle, whatever is booked. When they will be idle nobody can know, so a job short
    of them reserves nothing, and others that the idle cores hold pass it. Once it has waited PATIENCE_SEC its booking alone
    decides: kept for it instead, the idle cores stood unused behind a job that needed more of them than ever came. But that
    passes nobody: behind a job still short of idle cores, it would fill the very ones that job waits for."""
    barred = barred or {}
    going, start, why = list(running), [], {}
    first = when = short = None
    beside = []
    for job in in_line(waiting):
        reason = barred.get(job["id"], "")
        if not reason and stop and going:
            reason = stop
        if not reason and any(clash(job, j) for j in going):
            reason = SAME_CHECKOUT
        if reason:
            why[job["id"]] = reason
            continue
        reason = misfit([*going, job], budget)
        if first is None and reason:
            first = job
            when, beside = opening(job, going, budget, now)
        elif first is not None and not reason:
            in_time = ends(job, now) <= when < math.inf
            clear = not misfit([*beside, first, job], budget) and not clash(job, first)
            if not in_time and not clear:
                reason = f"it would delay #{first['id']}, ahead of it"
        if not reason and going and job["req_cores"] > free:
            if now - job.get("enqueued", now) < PATIENCE_SEC:
                reason = f"CPU has {max(0.0, free):.1f} cores idle, it books {job['req_cores']:.2g}"
                short = short or job
            elif short:
                reason = f"#{short['id']}, ahead of it, waits for idle CPU"
        if reason:
            why[job["id"]] = reason
            continue
        if first is not None and ends(job, now) > when:
            beside.append(job)
        free -= job["req_cores"]
        going.append(job)
        start.append(job)
    return start, why
