"""The health of the whole system over the last 24 hours: each number with its change against the 24 hours before, and what holds it up.

There is no limit at which a number is good enough: lower is better for all of them.

`health` takes plain jobs, so any queue can supply them; `of_orders` is how the board's orders do.
The p95 number is the time of one job that occurred, so its split into kinds of time is that job's own and adds up to it.
"""
from __future__ import annotations

import math
import sqlite3
from collections import defaultdict
from datetime import datetime, timezone
from typing import Callable, Iterable, Mapping, NamedTuple

import order_waits
import work_record

HOUR = 3600
DAY = 24 * HOUR
WEEK = 7 * DAY
NO_TREND = "no earlier day on record"


class Job(NamedTuple):
    """Times are Unix seconds, None for what has not happened. `waits_on` holds job ids, and 'ben:POST' for a question."""
    id: int
    title: str
    submitted: float
    started: float | None = None
    ended: float | None = None
    delivered: bool = False
    waits_on: tuple[int | str, ...] = ()
    spent: tuple[tuple[str, float], ...] = ()   # (kind, seconds) of its whole life, for one on the exact record

    def at(self, t: float, waits_on: tuple[int | str, ...] = ()) -> Job:
        """The job as it stood at T, when it waited on WAITS_ON."""
        ended = self.ended if self.ended is not None and self.ended <= t else None
        return self._replace(started=self.started if self.started is not None and self.started <= t else None, ended=ended,
                             delivered=self.delivered and ended is not None, waits_on=waits_on)


def _hours(h: float | None) -> str:
    if h is None:
        return "∞"
    if 0 < h < 1:
        return f"{max(1, round(h * 60))} m"
    return f"{round(h)} h" if h < 100 else f"{round(h / 24)} d"


def _behind(jobs: list[Job]) -> dict[int | str, set[int]]:
    """For each job or question that is waited for, the unfinished jobs behind it, directly or through others."""
    direct: dict[int | str, set[int]] = defaultdict(set)
    for j in jobs:
        for item in j.waits_on:
            direct[item].add(j.id)
    out = {}
    for item in direct:
        seen: set[int] = set()
        todo: list[int | str] = [item]
        while todo:
            fresh = direct.get(todo.pop(), set()) - seen
            seen |= fresh
            todo += fresh
        out[item] = seen
    return out


def _change(value: float | None, before: float | None, show: Callable[[float], str]) -> str:
    """How VALUE changed from BEFORE. None is a number without end."""
    if value is None or before is None:
        return "same" if value is before else "was ∞" if before is None else f"was {show(before)}"
    by = show(abs(value - before))
    return "same" if by == show(0) else f"{'down' if value < before else 'up'} {by}"


class _State(NamedTuple):
    came: int
    done: int
    unstarted: list[Job]
    took: dict[Job, float]
    asks: int
    clear: float | None   # in hours; None where nothing was delivered to measure a rate by
    p95: float


def _state(jobs: list[Job], now: float) -> _State:
    live = [j for j in jobs if j.ended is None]
    done = [j for j in jobs if j.delivered and j.ended is not None and now - j.ended < DAY]
    unstarted = [j for j in live if j.started is None]
    took = {j: (now if j.ended is None else j.ended) - j.submitted for j in live + done}
    ranked = sorted(took.values())
    return _State(sum(now - j.submitted < DAY for j in jobs), len(done), unstarted, took, sum(any(map(order_waits.is_ben, j.waits_on)) for j in live),
                  0.0 if not unstarted else len(unstarted) / len(done) * 24 if done else None,
                  ranked[math.ceil(0.95 * len(ranked)) - 1] / HOUR if ranked else 0.0)


def health(jobs: list[Job], now: float, waited: Mapping[int, tuple[int | str, ...]] | None = None) -> list[dict]:
    """The four numbers in the order they are shown, each with what holds it up. WAITED has what each job waited on a day ago;
    None: not known."""
    live = [j for j in jobs if j.ended is None]
    behind = _behind(live)
    by_id = {j.id: j for j in live}
    s = _state(jobs, now)
    old = _state([j.at(now - DAY, (waited or {}).get(j.id, ())) for j in jobs if j.submitted <= now - DAY], now - DAY)
    split = next((j.spent for j, t in s.took.items() if t / HOUR == s.p95 and j.spent), ())

    def blocker(among: list[Job], questions: bool = False) -> dict:
        """What most of AMONG wait behind, or the oldest of them when none waits."""
        ids = {j.id for j in among}
        held = {item: len(jobs_behind & ids) for item, jobs_behind in behind.items()
                if (order_waits.is_ben(item) and ":" in str(item) if questions else item in by_id)}
        top = max(held, key=lambda item: (held[item], str(item)), default=None)
        if top is not None and held[top]:
            verb = "waits" if held[top] == 1 else "wait"
            if questions:
                post = int(str(top).partition(":")[2])
                return {"question": post, "action": f"{held[top]} {'job' if held[top] == 1 else 'jobs'} {verb} for an answer to #{post}, directly or behind another job"}
            return {"order": top, "action": f"{held[top]} of {len(among)} {verb} for #{top} {by_id[top].title}"}
        if questions or not among:
            return {}
        oldest = min(among, key=lambda j: j.submitted)
        return {"order": oldest.id, "action": f"the oldest is #{oldest.id} {oldest.title}"}

    def number(key, label, value, text, unit, change, says, held_up, **more) -> dict:
        return {"key": key, "label": label, "value": value and round(value, 1), "text": text, "unit": unit, "change": change, "says": says, **held_up, **more}

    hours, count = lambda h: _span(h * HOUR), lambda n: str(round(n))
    growth = s.came - s.done
    return [
        number("clear", "To clear", s.clear, _hours(s.clear), "h", _change(s.clear, old.clear, hours),
               f"{len(s.unstarted)} jobs not started, {s.done} delivered", blocker(s.unstarted)),
        number("growth", "Growth", growth, f"{growth:+d}".replace("-", "−") if growth else "0", "jobs", _change(growth, old.came - old.done, count),
               f"{s.came} jobs submitted, {s.done} delivered", blocker([j for j in live if now - j.submitted < DAY])),
        number("p95", "p95", s.p95, _hours(s.p95), "h", _change(s.p95, old.p95, hours),
               "95% of jobs took no longer from submitted to delivered, unfinished ones at their age so far"
               + ("; of it " + ", ".join(f"{kind} {_hours(sec / HOUR)}" for kind, sec in split if sec) if split else ""),
               blocker([j for j, t in s.took.items() if j.ended is None and t / HOUR >= s.p95]), split=dict(split)),
        number("asks", "Need you", s.asks, str(s.asks), "jobs", NO_TREND if waited is None else _change(s.asks, old.asks, count),
               "unfinished jobs wait for an answer to a question", blocker(live, questions=True)),
    ]


def _ts(stamp: str) -> float | None:
    return datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp() if stamp else None


def _stamp(t: float) -> str:
    return datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def of_orders(conn: sqlite3.Connection, now: float) -> list[dict]:
    """An order on the exact record is started when an agent first worked on it; an older one, when it was assigned."""
    lives = work_record.read(conn, _stamp(now - 2 * DAY))
    jobs, ids = [], {}
    for uid, oid, title, status, created, started, delivered, updated, after in conn.execute(
            "SELECT uid, id, title, status, created_at, started_at, delivered_at, updated_at, after_ids FROM orders"):
        ended = {"delivered": delivered or updated, "cancelled": updated}.get(status, "")
        life = lives.get(uid)
        first = life.picked_up and life.picked_up / 1000 if life else _ts(started)
        ids[uid] = oid
        jobs.append(Job(oid, title, _ts(created), first, _ts(ended), status == "delivered", tuple(order_waits.ids_of({"after_ids": after})),
                        tuple((k, life.ms(int(now * 1000), k) / 1000) for k in work_record.KINDS) if life else ()))
    return health(jobs, now, _waited(conn, now - DAY, ids))


def _waited(conn: sqlite3.Connection, t: float, ids: dict[str, int]) -> dict[int, tuple[int | str, ...]] | None:
    """What each order, by id, waited on at T. None when the record starts later."""
    began = work_record.began(conn)
    if not began or _ts(began) > t:
        return None
    return {ids[uid]: tuple(order_waits.ids_of({"after_ids": after})) for uid, after in conn.execute(
        "SELECT subject, after_ids FROM work_events WHERE what = 'order' AND at <= ? ORDER BY at, origin, seq", (_stamp(t),)) if uid in ids}


PACES = (("hold", "On hold", "time an order waited for another order, for an answer or for a stated reason"),
         ("pickup", "First pickup", "time an order was free to start until an agent first worked on it, holds left out"),
         ("run", "Running", "time its agent worked, or a job or command of it computed"),
         ("line", "In line", "time its agent waited for a job in the queue"),
         ("idle", "Idle", "time its agent did nothing and nobody said why"))


def spread(values: list[int]) -> tuple[int, int] | None:
    """(median, p95), each a value that occurred."""
    ranked = sorted(values)
    return (ranked[math.ceil(0.5 * len(ranked)) - 1], ranked[math.ceil(0.95 * len(ranked)) - 1]) if ranked else None


def _counted(lives: Iterable[work_record.Life], now: int, window: int) -> list[work_record.Life]:
    """The orders the times are taken from: unfinished, or delivered in the last WINDOW seconds. A cancelled one is not among them."""
    return [x for x in lives if x.ended is None or x.delivered and now - x.ended < window * 1000]


def _stage_ms(x: work_record.Life, key: str, now: int) -> int:
    return x.ms(now, work_record.READY, until=min(now, x.picked_up or now)) if key == "pickup" else x.ms(now, key, until=now)


def pace(lives: Iterable[work_record.Life], now: int, window: int = WEEK) -> list[dict]:
    """Median and p95 of each kind of time over WINDOW, in seconds. Hold and first pickup count an unfinished order at its time
    so far, or the stuck ones would look quick; the others are known only once an order is delivered."""
    recent = _counted(lives, now, window)
    out = []
    for key, label, says in PACES:
        values = [_stage_ms(x, key, now) for x in recent if key == "hold" or x.delivered
                  or key == "pickup" and (x.picked_up or _stage_ms(x, key, now))]   # one on hold since it came could not be picked up
        both = spread(values)
        median, p95 = (round(ms / 1000, 3) for ms in both) if both else (None, None)
        out.append({"key": key, "label": label, "median": median, "p95": p95, "orders": len(values), "says": says})
    return out


def _stage_now(x: work_record.Life) -> str:
    """The kind of time an unfinished order has now; '' for READY after its first pickup, which is none of them."""
    kind = x.spans[-1].kind if x.ended is None and x.spans else ""
    return kind if kind != work_record.READY else "" if x.picked_up else "pickup"


def _span(sec: float | None) -> str:
    return "none yet" if sec is None else f"{round(sec)} s" if sec < 60 else _hours(sec / HOUR)


def pace_of_orders(conn: sqlite3.Connection, now: float) -> dict:
    """Each kind of time over the last 24 hours: its change, its part of all the time orders had, and who has it longest now."""
    lives, ms, began = work_record.read(conn, _stamp(now - 2 * DAY)), int(now * 1000), work_record.began(conn)
    yesterday = ms - DAY * 1000
    trend_from = _ts(began) + 2 * DAY if began else None   # an order from before the record has no times, so a day it began in looks quick
    old = [x.at(yesterday) for x in lives.values() if x.submitted < yesterday] if trend_from and trend_from <= now else None
    recent = _counted(lives.values(), ms, DAY)
    had = {key: sum(_stage_ms(x, key, ms) - _stage_ms(x, key, yesterday) for x in recent) for key, _, _ in PACES}
    total = sum(x.ms(ms, *work_record.KINDS) - x.ms(ms, *work_record.KINDS, until=yesterday) for x in recent)
    names = {uid: (oid, title) for uid, oid, title in conn.execute("SELECT uid, id, title FROM orders WHERE status NOT IN ('delivered', 'cancelled')")}
    times = pace(lives.values(), ms, DAY)
    for t, before in zip(times, pace(old, yesterday, DAY) if old is not None else times):
        known = old is not None and before["orders"] and t["orders"]
        t["change"] = {k: _change(t[k], before[k], _span) for k in ("median", "p95")} if known else None
        t["share"] = round(100 * had[t["key"]] / total) if total else 0
        going = {uid: _stage_ms(x, t["key"], ms) for uid, x in lives.items() if _stage_now(x) == t["key"] and uid in names}
        if going:
            uid = max(going, key=lambda u: (going[u], u))
            t.update(now=len(going), order=names[uid][0], action=f"{len(going)} now, longest #{names[uid][0]} {_span(going[uid] / 1000)} {names[uid][1]}")
    return {"since": began, "trend_from": _stamp(trend_from) if trend_from else "", "orders": len(recent), "times": times}


_ORDER_TIMES = (("hold", "On hold"), ("pickup", "First pickup"), ("ready", "Ready"), ("run", "Running"), ("line", "In line"), ("idle", "Idle"))


def order_times(life: work_record.Life) -> list[dict]:
    """Each kind of time ORDER has had, for a page to show: `ms` of one that is over, and for the one that goes on `since`,
    when it would have begun had it never been interrupted. So nothing here changes while only the clock runs."""
    had: dict[str, int] = defaultdict(int)
    for s in life.spans:
        first = life.picked_up is None or s.start < life.picked_up
        key = s.kind if s.kind != work_record.READY else "pickup" if first else "ready"
        if s.end is None:
            going, start = key, s.start
        else:
            had[key] += s.end - s.start
    out = []
    for key, label in _ORDER_TIMES:
        if life.ended is None and key == going:
            out.append({"label": label, "since": _stamp((start - had[key]) / 1000)})
        elif had[key] >= 1000:
            out.append({"label": label, "ms": had[key]})
    return out


def for_page(conn: sqlite3.Connection, orders: list[dict], now: float) -> dict:
    """Give each of ORDERS that is on the exact record its `times`, and return the row at the top of the Jobs page."""
    lives, ms = work_record.read(conn, _stamp(now - WEEK)), int(now * 1000)
    for o in orders:
        if life := lives.get(o.get("uid")):
            o["times"] = order_times(life)
    began, n = work_record.began(conn), len(_counted(lives.values(), ms, WEEK))
    start = _ts(began) if began else now   # no order yet
    covers = "7 days" if now - start >= WEEK else f"since {datetime.fromtimestamp(start).strftime('%-d %b')}"
    compact = lambda sec: _span(sec).replace(" ", "")
    return {"covers": f"{covers}, {n} job{'' if n == 1 else 's'}",
            "times": [{"label": t["label"], "says": t["says"], "text": "—" if t["median"] is None else f"{compact(t['median'])} / {compact(t['p95'])}"}
                      for t in pace(lives.values(), ms) if t["key"] != "idle"]}


def _local(stamp: str) -> str:
    return datetime.fromtimestamp(_ts(stamp)).astimezone().strftime("%-d %b %H:%M %Z")


def pace_lines(p: dict) -> list[str]:
    def both(t: dict) -> str:
        return ", ".join(f"{k} {_span(t[k])}" + (f" ({t['change'][k]})" if t["change"] else "") for k in ("median", "p95"))
    top = max(p["times"], key=lambda t: t["share"])
    note = "" if any(t["change"] for t in p["times"]) or not p["trend_from"] else f"; no trend yet: the exact record began {_local(p['since'])}, two whole days are there {_local(p['trend_from'])}"
    return [f"Stages of {p['orders']} orders" + (f"; most of their time went to {top['label']}" if top["share"] else "") + note] + [
        f"{t['label']} {t['share']}% of the time, {both(t)}" + (f": {t['action']}" if t.get("action") else "") for t in p["times"]]


def report(conn: sqlite3.Connection, now: float) -> dict:
    """All an agent is told of the system's health, in `board health`, the hourly check and its post alike."""
    return {"numbers": of_orders(conn, now), "pace": pace_of_orders(conn, now)}


def report_lines(r: dict) -> list[str]:
    return ["Last 24 h, and the change against the 24 h before; lower is better", *lines(r["numbers"]), *pace_lines(r["pace"])]


def lines(numbers: list[dict]) -> list[str]:
    """A line for each number, for an agent to read."""
    return [f"{n['label']} {n['text']}, {n['change']} ({n['says']})" + (f": {n['action']}" if n.get("action") else "") for n in numbers]
