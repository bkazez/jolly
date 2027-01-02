"""Replays the recorded orders through the rule of the queue and through the one before it, to see which finishes them sooner.

Only which order starts next differs. When an order was submitted, its holds before it started, what its agent did from then on
and how many agents worked at each moment are taken from the exact record (`work_record`). What is not recorded, and so not
replayed: a change of tier (each order was given the tier it has now) and Ben's own moves. An order that waited for another
is taken to have waited as long as it really did, so what it gains when that one is done sooner does not show.

The control: picking in the order in which things really started must give the real times back. It found two faults that gave
false results, an order on hold that kept its slot and one that never started and so could never finish. `report` refuses when it fails.
"""
from __future__ import annotations

import bisect
import heapq
import multiprocessing
import random
import sqlite3
import statistics
from collections import defaultdict
from typing import Callable, Iterable, NamedTuple

import health
import order_queue
import order_waits
import work_record

TIERS = tuple(order_queue.PRIORITY_RANK)
MINUTE = 60 * 1000
# Work shorter than this on an order that is not over says nothing of how long it takes: somebody took it and it went on hold.
TOUCHED_MS = 10 * MINUTE
# The spread of the factor by which an agent's time differs in a replay with shaken times: two in three lie between 0.67 and 1.5.
SHAKE = 0.4
Spans = tuple[tuple[int, int], ...]


class Job(NamedTuple):
    """Times are Unix milliseconds."""
    id: int
    tier: int
    passes: bool          # it repairs something live that is broken
    submitted: int
    ended: int | None
    delivered: bool
    held: Spans           # before it started
    busy: Spans           # when it had an agent at work; empty: nobody knows how long its work takes
    goes: tuple[tuple[int, int], ...] = ()   # (from when, the tier it goes by), for one that others waited for

    @property
    def start(self) -> int | None:
        return self.busy[0][0] if self.busy else None

    def tier_at(self, t: int) -> int:
        """As `order_queue.goes_by` gives it at T."""
        i = bisect.bisect_right(self.goes, t, key=lambda g: g[0])
        return self.goes[i - 1][1] if i else self.tier

    def free_since(self, t: int) -> int:
        """As `work_record.free_since` gives it at T."""
        return self.submitted + sum(min(b, t) - a for a, b in self.held if a < t)


def job(life: work_record.Life, oid: int, tier: int, passes: bool, now: int) -> Job:
    spans = [(s.kind, s.start, now if s.end is None else s.end) for s in life.spans]
    busy: list[tuple[int, int]] = []
    for kind, a, b in spans:
        if kind in (work_record.RUN, work_record.LINE, work_record.IDLE) and b > a:
            if busy and busy[-1][1] == a:
                a = busy.pop()[0]
            busy.append((a, b))
    if life.ended is None and sum(b - a for a, b in busy) < TOUCHED_MS:
        busy = []
    held = tuple((a, b) for kind, a, b in spans if kind == work_record.HOLD and b > a and (not busy or a < busy[0][0]))
    return Job(oid, tier, passes, life.submitted, life.ended, life.delivered, held, tuple(busy))


# ---- The rules. Each is told what joins and leaves the queue, and picks one of those that may start.

def _passing(ready: list[Job]) -> list[Job]:
    """Under every rule, one that repairs something live goes before all others."""
    return [j for j in ready if j.passes] or ready


class Now:
    """The rule of the queue, by the function that the queue itself uses."""
    def add(self, j: Job) -> None: ...
    def gone(self, j: Job) -> None: ...

    def pick(self, ready: list[Job], t: int) -> Job:
        return min(_passing(ready), key=lambda j: order_queue.turn(j.tier_at(t), j.free_since(t), t, j.id))


class Before(Now):
    """The rule of 1 January 2027, by each order's own tier: a new order goes behind the last one of its tier or a higher one and keeps that place, held or not."""
    def __init__(self) -> None:
        self.line: list[Job] = []

    def add(self, j: Job) -> None:
        self.line.insert(max((i for i, o in enumerate(self.line, 1) if o.tier <= j.tier), default=0), j)

    def gone(self, j: Job) -> None:
        self.line.remove(j)

    def pick(self, ready: list[Job], t: int) -> Job:
        may = {j.id for j in _passing(ready)}
        return next(j for j in self.line if j.id in may)


class Real(Now):
    """The control: the order in which they really started."""
    def pick(self, ready: list[Job], t: int) -> Job:
        return min(ready, key=lambda j: (j.start is None, j.start or 0, j.id))


def replay(jobs: list[Job], rule: Now, now: int, length: dict[int, int], pace: dict[int, float]) -> tuple[dict[int, int], dict[int, int]]:
    """When each job starts and is delivered under RULE. As many agents may work at every moment as really did. LENGTH is the time
    for the work of a job that nobody knows the length of, PACE the factor on the agent's time of any other."""
    slots: dict[int, int] = defaultdict(int)
    events: dict[int, list[tuple[int, str, Job]]] = defaultdict(list)
    FREE, ADD, HOLD, DROP = range(4)
    for j in jobs:
        for a, b in j.busy:
            slots[a] += 1
            slots[b] -= 1
        if j.delivered and not j.busy:   # no agent ever worked on it, so no rule changes when it was done
            continue
        events[j.submitted].append((ADD, j))
        for a, b in j.held:
            events[a].append((HOLD, j))
            events[b].append((FREE, j))
        if j.ended is not None and not j.busy:
            events[j.ended].append((DROP, j))
    times = list({*slots, *events})
    heapq.heapify(times)
    waiting: dict[int, Job] = {}
    held: set[int] = set()
    change: dict[int, int] = defaultdict(int)   # in how many agents work, from what the replay started
    start, end = {}, {j.id: j.ended for j in jobs if j.delivered and not j.busy}
    working = room = 0
    while times:
        t = heapq.heappop(times)
        while times and times[0] == t:
            heapq.heappop(times)
        if t >= now:
            break
        for what, j in sorted(events.pop(t, ()), key=lambda e: e[0]):
            if what == FREE:
                held.discard(j.id)
            elif what == ADD:
                rule.add(j)
                waiting[j.id] = j
            elif what == HOLD:
                held.add(j.id)
            elif j.id in waiting:
                rule.gone(waiting.pop(j.id))
        working += change.pop(t, 0)
        room += slots.get(t, 0)
        while working < room:
            ready = [j for j in waiting.values() if j.id not in held]
            if not ready:
                break
            j = rule.pick(ready, t)
            rule.gone(waiting.pop(j.id))
            start[j.id] = t
            working += 1
            # Its own pattern of work and holds, moved to the new start. What it takes up again after a hold needs no turn.
            at = lambda x: t + round((x - j.start) * pace[j.id])
            work = [(at(a), at(b)) for a, b in j.busy] or [(t, t + length[j.id])]
            for i, (a, b) in enumerate(work):
                if i:
                    change[a] += 1
                    heapq.heappush(times, a)
                change[b] -= 1
                heapq.heappush(times, b)
            if not j.busy:
                end[j.id] = work[0][1]
            elif j.ended is not None:
                end[j.id] = at(j.ended)
    return start, end


def _tiers(jobs: list[Job]) -> dict[str, list[Job]]:
    counted = [j for j in jobs if j.delivered or j.ended is None]
    return {"all": counted, **{name: some for i, name in enumerate(TIERS) if (some := [j for j in counted if j.tier == i])}}


def took(jobs: list[Job], end: dict[int, int], now: int) -> dict[str, tuple[int, int]]:
    """{tier: (median, p95)} from submitted to delivered, an unfinished one at its age so far. A cancelled one is left out."""
    return {name: health.spread([min(end.get(j.id, now), now) - j.submitted for j in some]) for name, some in _tiers(jobs).items() if some}


def control(jobs: list[Job], now: int) -> None:
    start, end = replay(jobs, Real(), now, {j.id: now for j in jobs}, {j.id: 1.0 for j in jobs})
    off = [j.id for j in jobs if start.get(j.id) != j.start or j.delivered and end.get(j.id) != j.ended]
    if off:
        raise ValueError(f"the control fails, so no result of the replay can be trusted: picking in the real order starts or ends {len(off)} of {len(jobs)} orders "
                         "at another time than really, first " + ", ".join(f"#{i}" for i in off[:5]))


def _draw(args: tuple[list[Job], int, int, float]) -> dict[str, dict[str, tuple[int, int]]]:
    jobs, now, seed, shake = args
    rnd = random.Random(seed)
    known: dict[int, list[int]] = defaultdict(list)
    for j in jobs:
        if j.delivered and j.busy:
            known[j.tier].append(sum(b - a for a, b in j.busy))
    every = [ms for some in known.values() for ms in some]
    # The same draw for every rule, or chance would look like a difference between them.
    length = {j.id: rnd.choice(known.get(j.tier) or every) for j in jobs}
    pace = {j.id: rnd.lognormvariate(0, shake) if shake else 1.0 for j in jobs}
    return {name: took(jobs, replay(jobs, rule(), now, length, pace)[1], now) for name, rule in (("before", Before), ("now", Now))}


def compare(jobs: list[Job], now: int, draws: int) -> dict:
    if not any(j.delivered and j.busy for j in jobs):
        raise ValueError("no agent delivered an order in that time, so there is nothing to replay")
    control(jobs, now)
    hours = lambda ms: round(ms / health.HOUR / 1000, 2)
    real = took(jobs, {j.id: j.ended for j in jobs if j.delivered}, now)
    out = {"orders": {name: len(some) for name, some in _tiers(jobs).items() if some}, "draws": draws,
           "real": {t: dict(zip(("median", "p95"), map(hours, v))) for t, v in real.items()}}
    with multiprocessing.get_context("fork").Pool(4) as pool:
        for case, shake in (("recorded", 0.0), ("shaken", SHAKE)):
            got = pool.map(_draw, [(jobs, now, seed, shake) for seed in range(draws)], max(1, draws // 16))
            out[case] = {t: {what: {
                "before": hours(statistics.median(x["before"][t][i] for x in got)),
                "now": hours(statistics.median(x["now"][t][i] for x in got)),
                "difference": hours(statistics.median(x["now"][t][i] - x["before"][t][i] for x in got)),
                "falls": round(sum(x["now"][t][i] < x["before"][t][i] for x in got) / draws, 3),
            } for i, what in enumerate(("median", "p95"))} for t in real}
    return out


def inherited(events: Iterable[tuple[int, int, str, str]], own: dict[int, int]) -> dict[int, tuple[tuple[int, int], ...]]:
    """`Job.goes` of each order that others waited for, from EVENTS as (at, order id, status, after_ids), oldest first. What an
    order went by when it was delivered stays: under another rule it may still be in the queue then, with the others waiting."""
    going: dict[int, int] = {}
    waits: dict[int, list[int | str]] = {}
    goes: dict[int, list[tuple[int, int]]] = defaultdict(list)
    for at, oid, status, after in events:
        before = oid in going, waits.get(oid, [])
        if status in work_record.OVER:
            going.pop(oid, None)
            waits[oid] = []
        else:
            going[oid] = own[oid]
            waits[oid] = order_waits.ids_of({"after_ids": after})
        if before == (oid in going, waits[oid]):
            continue
        for i, source in order_queue.goes_by(going, waits).items():
            if own[source] != (goes[i][-1][1] if goes[i] else own[i]):
                goes[i].append((at, own[source]))
    return {i: tuple(steps) for i, steps in goes.items() if steps}


def read(conn: sqlite3.Connection, now: int, days: float) -> list[Job]:
    """The orders submitted in the last DAYS. One from before the record has no times and is left out, with the agent it had."""
    first = now - round(days * health.DAY * 1000)
    lives = work_record.read(conn, health._stamp(first / 1000))
    orders = conn.execute("SELECT id, uid, priority, live_fault FROM orders ORDER BY id").fetchall()
    goes = inherited(((work_record.ms_of(at), oid, status, after) for at, oid, status, after in conn.execute(
        "SELECT e.at, o.id, e.new, e.after_ids FROM work_events e JOIN orders o ON o.uid = e.subject WHERE e.what = 'order' ORDER BY e.at, e.origin, e.seq")),
        {int(r["id"]): order_queue.rank(r) for r in orders})
    return [job(lives[r["uid"]], int(r["id"]), order_queue.rank(r), bool(r["live_fault"]), now)._replace(goes=goes.get(int(r["id"]), ()))
            for r in orders if r["uid"] in lives and lives[r["uid"]].submitted >= first]


def report(conn: sqlite3.Connection, now: int, *, days: float, draws: int) -> dict:
    jobs = read(conn, now, days)
    began = work_record.began(conn)
    since = max(now - round(days * health.DAY * 1000), work_record.ms_of(began) if began else now)
    return {"since": health._stamp(since / 1000), "hours": round((now - since) / health.HOUR / 1000, 1), **compare(jobs, now, draws)}


def lines(r: dict) -> list[str]:
    out = [f"{r['orders']['all']} orders submitted since {r['since']} ({r['hours']} h of the exact record), {r['draws']} draws. Replayed, not measured.",
           "Hours from submitted to delivered, medians of the draws. The control holds: the real order of starts gives the real times back."]
    for case, says in (("recorded", "Agent times as recorded"), ("shaken", "Agent times shaken, as another week would have others")):
        out += ["", says, f"{'':12}{'orders':>7}{'':9}{'really':>8}{'before':>8}{'now':>8}{'change':>8}  falls in"]
        for t, n in r["orders"].items():
            for what in ("median", "p95"):
                v = r[case][t][what]
                out.append(f"{t if what == 'median' else '':12}{n if what == 'median' else '':>7}  {what:7}{r['real'][t][what]:8.1f}{v['before']:8.1f}{v['now']:8.1f}{v['difference']:+8.1f}  {v['falls']:.0%}")
    return out
