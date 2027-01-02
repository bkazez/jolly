"""The health of the whole system in four numbers, each with its limit and, past it, the one thing to act on.

`health` takes plain jobs, so any queue can supply them; `of_orders` is how the board's orders do.
"""
from __future__ import annotations

import math
import sqlite3
from collections import defaultdict
from datetime import datetime
from typing import NamedTuple

import order_waits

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

    def number(key, label, value, text, limit, unit, says, among, questions=False) -> dict:
        over = value is None or value > limit
        return {"key": key, "label": label, "value": value and round(value, 1), "text": text, "limit": limit, "unit": unit, "over": over, "says": says,
                **(blocker(among, questions) if over else {})}

    growth = came - done
    return [
        number("clear", "To clear", clear, _hours(clear), CLEAR_LIMIT_H, "h",
               f"{len(unstarted)} jobs not started, {done} delivered in the last 24 h; limit {CLEAR_LIMIT_H} h", unstarted),
        number("growth", "Growth", growth, f"{growth:+d}".replace("-", "−") if growth else "0", GROWTH_LIMIT, "jobs",
               f"{came} jobs submitted and {done} delivered in the last 24 h; limit {GROWTH_LIMIT}", [j for j in live if now - j.submitted < DAY]),
        number("p95", "p95", p95, _hours(p95), P95_LIMIT_H, "h",
               f"95% of jobs took no longer than this from submitted to delivered, over 7 days, unfinished ones at their age so far; limit {P95_LIMIT_H} h",
               [j for j, t in took.items() if t > P95_LIMIT_H * HOUR]),
        number("asks", "Need you", len(asks), str(len(asks)), ASKS_LIMIT, "jobs",
               f"{len(asks)} unfinished jobs wait for an answer to a question; limit {ASKS_LIMIT}", live, questions=True),
    ]


def _ts(stamp: str) -> float | None:
    return datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp() if stamp else None


def of_orders(conn: sqlite3.Connection, now: float) -> list[dict]:
    jobs = []
    for oid, title, status, created, started, delivered, updated, after in conn.execute(
            "SELECT id, title, status, created_at, started_at, delivered_at, updated_at, after_ids FROM orders"):
        ended = {"delivered": delivered or updated, "cancelled": updated}.get(status, "")
        jobs.append(Job(oid, title, _ts(created), _ts(started), _ts(ended), status == "delivered", tuple(order_waits.ids_of({"after_ids": after}))))
    return health(jobs, now)


def lines(numbers: list[dict]) -> list[str]:
    """A line for each number, for an agent to read."""
    return [f"{'PAST LIMIT' if n['over'] else 'ok'} {n['label']} {n['text']} ({n['says']})" + (f": {n['action']}" if n.get("action") else "") for n in numbers]
