"""The one queue of orders, for every kind of work: whose turn it is.

`queued` is the only code that decides the order of the queue. Starting an agent, the hourly check, `board order ls` and
the Jobs page all ask it, so they cannot disagree. Nothing stores a place: it follows from the tier and from how long an
order has been free to start (`turn`), and Ben's own moves are laid over that (`move`).

An order that others wait for goes by the highest tier among them and itself (`goes_by`), or a low one would hold up a higher.

An order is ahead of its turn only when Ben's own words ranked it, or one that waits for it, first (priority `urgent`, which
the board gives for nothing else), or when it repairs something live that is broken (`orders.live_fault` says what).
"""
from __future__ import annotations

import bisect
import json
import sqlite3
import time
from typing import Any, Callable, Iterable, Mapping

import order_waits
import work_record

PRIORITY_RANK = {"urgent": 0, "multiplier": 1, "normal": 2, "low": 3}
QUEUED = ("open", "waiting", "blocked")
# A normal order that has been free to start this long takes its turn among the multipliers, so new ones cannot pass it for ever.
# 12 h is the middle of 8 to 14 h, where a replay of 27 Dec to 1 Jan gave the same gain; `board order replay` tests it on later weeks.
AGED_MS = 12 * 3600 * 1000
# An open order whose note says so cannot start either.
_HELD_NOTES = ("blocked", "[blocked]", "waiting on ben", "paused")


def rank(order: Any) -> int:
    return PRIORITY_RANK.get(str(order["priority"] or "normal").strip().lower(), PRIORITY_RANK["normal"])


def goes_by(own: Mapping[int, int], waits: Mapping[int, Iterable[int | str]]) -> dict[int, int]:
    """{order id: the id of the order whose tier it goes by}: itself, or the highest-ranked one that waits for it, directly or
    through others. OWN has the tier of every order that is not over, WAITS what each waits for. What counts is the tier an
    order was given, not the one it ages into."""
    out: dict[int, int] = {}
    for source in sorted(own, key=lambda i: (own[i], i)):
        reach = [source]
        while reach:
            oid = reach.pop()
            if oid in own and oid not in out:   # each order once, so a circle ends
                out[oid] = source
                reach += waits.get(oid, ())
    return out


def sources(conn: sqlite3.Connection) -> dict[int, sqlite3.Row]:
    """{id of each order that is not over: the order whose tier it goes by}."""
    rows = {int(r["id"]): r for r in conn.execute(
        f"SELECT * FROM orders WHERE status IN ({','.join('?' * len(order_waits.ACTIVE))})", order_waits.ACTIVE)}
    return {i: rows[s] for i, s in goes_by({i: rank(r) for i, r in rows.items()}, {i: order_waits.ids_of(r) for i, r in rows.items()}).items()}


def turn(tier: int, free_since: int, now: int, order_id: int) -> tuple[int, int, int]:
    """Sorts orders by the rule: by the tier it goes by, and in a tier the one that has been free to start longest first."""
    if tier == PRIORITY_RANK["normal"] and now - free_since >= AGED_MS:
        tier = PRIORITY_RANK["multiplier"]
    return tier, free_since, order_id


def queued(conn: sqlite3.Connection, now: int | None = None) -> list[sqlite3.Row]:
    """Every order that is not running and not over, the next one first. NOW is in Unix milliseconds."""
    now = int(time.time() * 1000) if now is None else now
    rows = conn.execute(f"SELECT * FROM orders WHERE status IN ({','.join('?' * len(QUEUED))})", QUEUED).fetchall()
    since = work_record.free_since(conn, rows, now)
    source = sources(conn)
    tier = {r["uid"]: rank(source[int(r["id"])]) for r in rows}
    by_rule = {r["uid"]: turn(tier[r["uid"]], since[r["uid"]], now, int(r["id"])) for r in rows}
    moves = {}
    for r in rows:
        if (m := _moved(r)) and (passed := {u for u, t in m["passed"].items() if tier.get(u) == t}):
            moves[r["uid"]] = {**m, "passed": passed}
    line = sorted((r for r in rows if r["uid"] not in moves), key=lambda r: by_rule[r["uid"]])
    for r in sorted((r for r in rows if r["uid"] in moves), key=lambda r: moves[r["uid"]]["at"]):
        passed = [i for i, o in enumerate(line) if o["uid"] in moves[r["uid"]]["passed"]]
        if passed:
            at = passed[0] if moves[r["uid"]]["up"] else passed[-1] + 1
        else:   # all it passed were moved after it
            at = next((i for i, o in enumerate(line) if o["uid"] not in moves and by_rule[o["uid"]] > by_rule[r["uid"]]), len(line))
        line.insert(at, r)
    return line


def places(conn: sqlite3.Connection) -> dict[int, int]:
    """{order id: its place in the queue, from 0}."""
    return {int(r["id"]): i for i, r in enumerate(queued(conn))}


# ---- Ben's own moves
# `orders.ben_moved` is written by `move` alone, and only for the order he moved: '' on every other. It holds the orders his
# move took it past, with the tier each went by. While one of them is queued in that tier it stays just ahead of the first of them
# (moved up) or just behind the last (moved down); after that it goes by the rule again. The column `sort_order` of older databases held the board's own
# numbers and an agent's or Ben's alike, with nothing to tell them apart, so it is not read.

def _moved(order: Any) -> dict:
    return json.loads(order["ben_moved"] or "{}")


def _stay(line: list[int], wanted: list[int]) -> set[int]:
    """The most ids of LINE that stand in the order WANTED gives them already: a longest increasing run. The rest were moved."""
    at = {oid: i for i, oid in enumerate(wanted)}
    ends: list[int] = []
    runs: list[list[int]] = []
    for oid in line:
        i = bisect.bisect_left(ends, at[oid])
        run = [*(runs[i - 1] if i else []), oid]
        ends[i:i + 1], runs[i:i + 1] = [at[oid]], [run]
    return set(runs[-1]) if runs else set()


def move(conn: sqlite3.Connection, wanted: list[int], stamp: Callable[[str], str], moved: int | None = None) -> None:
    """Ben wants the queue to be WANTED, which holds the id of every queued order; MOVED is the one he took, if it was one.

    STAMP turns the `updated_at` of an order into the next one.
    """
    now = int(time.time() * 1000)
    rows = queued(conn, now)
    uid = {int(r["id"]): r["uid"] for r in rows}
    tier = {i: rank(source) for i, source in sources(conn).items()}
    updated = {int(r["id"]): str(r["updated_at"] or "") for r in rows}
    last = max((m["at"] for r in rows if (m := _moved(r))), default=0)
    line = [int(r["id"]) for r in rows]
    if moved is not None:   # his page may be older than the queue: the others stay as they are now
        after = next((i for i in wanted[wanted.index(moved) + 1:]), None)
        others = [i for i in line if i != moved]
        others.insert(others.index(after) if after is not None else len(others), moved)
        wanted = others
    # One round moves what he moved. Another is needed only when that took the ground from under an earlier move of his.
    for _ in range(len(line)):
        line = [int(r["id"]) for r in queued(conn, now)]
        if line == wanted:
            return
        stay = {i for i in line if i != moved} if moved is not None else _stay(line, wanted)
        moved = None
        for oid in reversed([i for i in wanted if i not in stay]):
            old, rest = line.index(oid), [i for i in line if i != oid]
            nxt = wanted.index(oid) + 1
            new = rest.index(wanted[nxt]) if nxt < len(wanted) else len(rest)
            if new == old:
                continue
            last = max(last + 1, time.time_ns() // 1000)
            passed = rest[new:old] if new < old else rest[old:new]
            updated[oid] = stamp(updated[oid])
            conn.execute("UPDATE orders SET ben_moved = ?, updated_at = ? WHERE id = ?",
                         (json.dumps({"at": last, "up": new < old, "passed": {uid[i]: tier[i] for i in passed}}), updated[oid], oid))
            line = [*rest[:new], oid, *rest[new:]]


def can_start(order: Any) -> bool:
    """Open, without an agent, and waiting for nothing."""
    return (str(order["status"] or "") == "open" and not str(order["worker"] or "").strip() and not order["after_ids"]
            and not str(order["note"] or "").strip().lower().startswith(_HELD_NOTES))


def _starting_elsewhere(conn: sqlite3.Connection) -> set[str]:
    """The uids of orders whose agent another computer was told to start and has not started yet."""
    rows = conn.execute("SELECT payload_json FROM remote_actions WHERE kind = 'worker_spawn' AND done_at IS NULL").fetchall()
    return {str(json.loads(r["payload_json"]).get("order_uid") or "") for r in rows} - {""}


def refuse_jump(conn: sqlite3.Connection, order_id: int) -> None:
    """Raise ValueError when an order ahead of ORDER_ID could start and has no agent. An order that ran before had its turn."""
    mine = conn.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
    if not mine or mine["started_at"] or mine["status"] == "running" or mine["live_fault"]:
        return
    source = sources(conn).get(int(order_id))
    if source and rank(source) == 0:
        return
    starting = _starting_elsewhere(conn)
    for o in queued(conn):
        if int(o["id"]) == int(order_id):
            return
        if can_start(o) and o["uid"] not in starting:
            raise ValueError(
                f"order #{order_id} waits its turn: order #{o['id']} ({o['title']}) is ahead of it in the queue, can start and has no agent. "
                f"Start #{o['id']} first. If #{o['id']} cannot start now, say why: `board order wait {o['id']} \"<why>\"`. "
                f"Only Ben's own words ranking #{order_id} first (`board order priority {order_id} urgent --from-post <post> --words \"<sentence>\"`) "
                "or something live that is broken (`--live-fault \"<what is broken>\"`) lets it pass")
