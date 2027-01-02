"""The health of the whole system in four numbers, each with its limit and, past it, the one thing to act on.

`health` takes plain jobs, so any queue can supply them; `of_orders` is how the board's orders do.
The p95 number is the time of one job that occurred, so its split into kinds of time is that job's own and adds up to it.
"""
from __future__ import annotations

import math
import sqlite3
from collections import defaultdict
from datetime import datetime, timezone
from typing import Iterable, NamedTuple

import order_waits
import work_record

HOUR = 3600
DAY = 24 * HOUR
WEEK = 7 * DAY
CLEAR_LIMIT_H = 24
GROWTH_LIMIT = 0
P95_LIMIT_H = 24
ASKS_LIMIT = 3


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


def health(jobs: list[Job], now: float) -> list[dict]:
    """The four numbers in the order they are shown. `value` is None where nothing was delivered to measure a rate by."""
    live = [j for j in jobs if j.ended is None]
    behind = _behind(live)
    by_id = {j.id: j for j in live}
    delivered = [j for j in jobs if j.delivered and j.ended is not None]
    done = sum(now - j.ended < DAY for j in delivered)
    came = sum(now - j.submitted < DAY for j in jobs)
    unstarted = [j for j in live if j.started is None]
    took = {j: (j.ended or now) - j.submitted for j in live + [j for j in delivered if now - j.ended < WEEK]}
    ranked = sorted(took.values())
    p95 = ranked[math.ceil(0.95 * len(ranked)) - 1] / HOUR if ranked else 0.0
    split = next((j.spent for j, t in took.items() if t / HOUR == p95 and j.spent), ())
    asks = [j for j in live if any(map(order_waits.is_ben, j.waits_on))]
    clear = 0.0 if not unstarted else len(unstarted) / done * 24 if done else None

    def blocker(among: list[Job], questions: bool = False) -> dict:
        """What most of AMONG wait behind, or the one that has taken longest when none of them waits."""
        ids = {j.id for j in among}
        held = {item: len(jobs_behind & ids) for item, jobs_behind in behind.items()
                if (order_waits.is_ben(item) and ":" in str(item) if questions else item in by_id)}
        top = max(held, key=lambda item: (held[item], str(item)), default=None)
        if top is not None and held[top]:
            verb = "waits" if held[top] == 1 else "wait"
            if questions:
                post = int(str(top).partition(":")[2])
                return {"question": post, "action": f"{held[top]} {'job' if held[top] == 1 else 'jobs'} {verb} for an answer to #{post}"}
            return {"order": top, "action": f"{held[top]} of {len(among)} {verb} for #{top} {by_id[top].title}"}
        if questions or not among:
            return {}
        oldest = min(among, key=lambda j: (j.ended is not None, j.submitted))
        return {"order": oldest.id, "action": f"the oldest is #{oldest.id} {oldest.title}"}

    def number(key, label, value, text, limit, unit, says, among, questions=False, **more) -> dict:
        over = value is None or value > limit
        return {"key": key, "label": label, "value": value and round(value, 1), "text": text, "limit": limit, "unit": unit, "over": over, "says": says,
                **(blocker(among, questions) if over else {}), **more}

    growth = came - done
    return [
        number("clear", "To clear", clear, _hours(clear), CLEAR_LIMIT_H, "h",
               f"{len(unstarted)} jobs not started, {done} delivered in the last 24 h; limit {CLEAR_LIMIT_H} h", unstarted),
        number("growth", "Growth", growth, f"{growth:+d}".replace("-", "−") if growth else "0", GROWTH_LIMIT, "jobs",
               f"{came} jobs submitted and {done} delivered in the last 24 h; limit {GROWTH_LIMIT}", [j for j in live if now - j.submitted < DAY]),
        number("p95", "p95", p95, _hours(p95), P95_LIMIT_H, "h",
               f"95% of jobs took no longer than this from submitted to delivered, over 7 days, unfinished ones at their age so far; limit {P95_LIMIT_H} h" + ("; of it " + ", ".join(f"{kind} {_hours(sec / HOUR)}" for kind, sec in split if sec) if split else ""),
               [j for j, t in took.items() if t > P95_LIMIT_H * HOUR], split=dict(split)),
        number("asks", "Need you", len(asks), str(len(asks)), ASKS_LIMIT, "jobs",
               f"{len(asks)} unfinished jobs wait for an answer to a question; limit {ASKS_LIMIT}", live, questions=True),
    ]


def _ts(stamp: str) -> float | None:
    return datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp() if stamp else None


def _stamp(t: float) -> str:
    return datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def of_orders(conn: sqlite3.Connection, now: float) -> list[dict]:
    """An order on the exact record is started when an agent first worked on it; an older one, when it was assigned."""
    lives = work_record.read(conn, _stamp(now - WEEK))
    jobs = []
    for uid, oid, title, status, created, started, delivered, updated, after in conn.execute(
            "SELECT uid, id, title, status, created_at, started_at, delivered_at, updated_at, after_ids FROM orders"):
        ended = {"delivered": delivered or updated, "cancelled": updated}.get(status, "")
        life = lives.get(uid)
        first = life.picked_up and life.picked_up / 1000 if life else _ts(started)
        jobs.append(Job(oid, title, _ts(created), first, _ts(ended), status == "delivered", tuple(order_waits.ids_of({"after_ids": after})),
                        tuple((k, life.ms(int(now * 1000), k) / 1000) for k in work_record.KINDS) if life else ()))
    return health(jobs, now)


PACES = (("hold", "On hold", "time an order waited for another order, for an answer or for a stated reason"),
         ("pickup", "First pickup", "time an order was free to start until an agent first worked on it, holds left out"),
         ("run", "Running", "time its agent worked, or a job or command of it computed"),
         ("line", "In line", "time its agent waited for a job in the queue"),
         ("idle", "Idle", "time its agent did nothing and nobody said why"))


def spread(values: list[int]) -> tuple[int, int] | None:
    """(median, p95), each a value that occurred."""
    ranked = sorted(values)
    return (ranked[math.ceil(0.5 * len(ranked)) - 1], ranked[math.ceil(0.95 * len(ranked)) - 1]) if ranked else None


def _counted(lives: Iterable[work_record.Life], now: int) -> list[work_record.Life]:
    """The orders the times are taken from: unfinished, or delivered in the last 7 days. A cancelled one is not among them."""
    return [x for x in lives if x.ended is None or x.delivered and now - x.ended < WEEK * 1000]


def pace(lives: Iterable[work_record.Life], now: int) -> list[dict]:
    """Median and p95 of each kind of time over 7 days, in seconds. Hold and first pickup count an unfinished order at its time
    so far, or the stuck ones would look quick; the others are known only once an order is delivered."""
    recent = _counted(lives, now)
    done = [x for x in recent if x.delivered]
    pickups = [(x.ms(now, work_record.READY, until=x.picked_up), x) for x in recent]
    values = {"hold": [x.ms(now, work_record.HOLD) for x in recent],
              "pickup": [ms for ms, x in pickups if ms or x.picked_up],   # one on hold since it came could not be picked up
              **{k: [x.ms(now, k) for x in done] for k in ("run", "line", "idle")}}
    out = []
    for key, label, says in PACES:
        both = spread(values[key])
        median, p95 = (round(ms / 1000, 3) for ms in both) if both else (None, None)
        out.append({"key": key, "label": label, "median": median, "p95": p95, "orders": len(values[key]), "says": says})
    return out


def _span(sec: float | None) -> str:
    return "none yet" if sec is None else f"{round(sec)} s" if sec < 60 else _hours(sec / HOUR)


def pace_of_orders(conn: sqlite3.Connection, now: float) -> dict:
    lives, ms = work_record.read(conn, _stamp(now - WEEK)).values(), int(now * 1000)
    return {"since": work_record.began(conn), "orders": len(_counted(lives, ms)), "times": pace(lives, ms)}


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
    began, n = work_record.began(conn), len(_counted(lives.values(), ms))
    start = _ts(began) if began else now   # no order yet
    covers = "7 days" if now - start >= WEEK else f"since {datetime.fromtimestamp(start).strftime('%-d %b')}"
    compact = lambda sec: _span(sec).replace(" ", "")
    return {"covers": f"{covers}, {n} job{'' if n == 1 else 's'}",
            "times": [{"label": t["label"], "says": t["says"], "text": "—" if t["median"] is None else f"{compact(t['median'])} / {compact(t['p95'])}"}
                      for t in pace(lives.values(), ms) if t["key"] != "idle"]}


def pace_lines(p: dict) -> list[str]:
    since = datetime.fromtimestamp(_ts(p["since"])).astimezone().strftime("%-d %b %H:%M %Z") if p["since"] else "its first order"
    return [f"Exact times since {since}, {p['orders']} orders; orders from before are left out"] + [
        f"{t['label']}: median {_span(t['median'])}, p95 {_span(t['p95'])} ({t['orders']} orders; {t['says']})" for t in p["times"]]


def report(conn: sqlite3.Connection, now: float) -> dict:
    """All an agent is told of the system's health, in `board health`, the hourly check and its post alike."""
    return {"numbers": of_orders(conn, now), "pace": pace_of_orders(conn, now)}


def report_lines(r: dict) -> list[str]:
    return [*lines(r["numbers"]), *pace_lines(r["pace"])]


def lines(numbers: list[dict]) -> list[str]:
    """A line for each number, for an agent to read."""
    return [f"{'PAST LIMIT' if n['over'] else 'ok'} {n['label']} {n['text']} ({n['says']})" + (f": {n['action']}" if n.get("action") else "") for n in numbers]
