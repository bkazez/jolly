"""The one queue of orders, for every kind of work: where a new order goes, and whose turn it is.

Everything that starts an agent on an order asks `refuse_jump` first, and everything that adds an
order calls `place_last`. An order is ahead of its turn only when Ben's own words ranked it first
(priority `urgent`, which the board gives for nothing else), or when it repairs something live that
is broken (`orders.live_fault` says what).
"""
from __future__ import annotations

import json
import sqlite3
from typing import Any, Callable

PRIORITY_RANK = {"urgent": 0, "multiplier": 1, "normal": 2, "low": 3}
QUEUED = ("open", "waiting", "blocked")
_STATUS_RANK = {"waiting": 0, "open": 1, "blocked": 2}
# An open order whose note says so cannot start either.
_HELD_NOTES = ("blocked", "[blocked]", "waiting on ben", "paused")


def rank(order: Any) -> int:
    return PRIORITY_RANK.get(str(order["priority"] or "normal").strip().lower(), PRIORITY_RANK["normal"])


def key(order: Any) -> tuple:
    """Sorts orders into the queue. One without a place (`sort_order` 0, from before every order got one) comes after all that have one."""
    place, oid = int(order["sort_order"] or 0), int(order["id"])
    return (place <= 0, place, _STATUS_RANK.get(str(order["status"] or ""), 3), rank(order), oid if place > 0 else -oid)


def queued(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return sorted(conn.execute(f"SELECT * FROM orders WHERE status IN ({','.join('?' * len(QUEUED))})", QUEUED).fetchall(), key=key)


def place_last(conn: sqlite3.Connection, order_id: int, stamp: Callable[[str], str]) -> None:
    """Put ORDER_ID behind every queued order of its tier or a higher one; the others keep their order.

    Behind the LAST of them, wherever it stands: a `low` order that somebody moved up must not open a
    gap in the middle of the queue for new `normal` ones. STAMP turns the `updated_at` of one pushed back into the next one.
    """
    rows = queued(conn)
    mine = next(r for r in rows if int(r["id"]) == int(order_id))
    others = [r for r in rows if r is not mine]
    at = max((i for i, r in enumerate(others, 1) if rank(r) <= rank(mine)), default=0)
    place = 0
    for r in [*others[:at], mine, *others[at:]]:
        # Only the order that moves and those it pushes back are written, so few rows travel to the other computers.
        place = place + 1 if r is mine else max(place + 1, int(r["sort_order"] or 0))
        if int(r["sort_order"] or 0) != place:
            # The caller stamped ORDER_ID in this transaction. A second stamp lies a second ahead of the clock, and the start
            # of its agent on another computer within that second was then taken for old news.
            when = mine["updated_at"] if r is mine else stamp(str(r["updated_at"] or ""))
            conn.execute("UPDATE orders SET sort_order = ?, updated_at = ? WHERE id = ?", (place, when, r["id"]))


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
    if not mine or mine["started_at"] or mine["status"] == "running" or rank(mine) == 0 or mine["live_fault"]:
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
