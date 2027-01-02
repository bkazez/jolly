"""Orders that wait for other orders, or for a word from Ben.

`orders.after_ids` holds what an order still waits for, as "371,372" or "371,ben:9849", where 9849 is the
post that asks Ben. A delivered order leaves every such list in the same transaction that marks it delivered
(`settle`), so a list that is not empty always means: do not start this order. No delivery takes Ben off: his
vote or his press of an answer button on that post does, and after an answer in his own words, which may be a
no, the worker that hears a yes runs `board order wait ID --after none`.
"""
from __future__ import annotations

import re
import sqlite3
from typing import Any, Callable, Collection

import work_record

BEN = "ben"
ACTIVE = ("open", "running", "waiting", "blocked")


def parse_ids(spec: str) -> list[int | str]:
    """'371,#372,ben' -> [371, 372, 'ben']; 'none' -> []."""
    words = [w for w in re.split(r"[\s,]+", (spec or "").strip().lower()) if w]
    if words == ["none"]:
        return []
    bad = next((w for w in words if not re.fullmatch(r"#?\d+|@?ben(:#?\d+)?", w)), None)
    if bad is not None or not words:
        raise ValueError(f"--after takes order ids like 371,372, ben:POST for Ben's answer to that post, or none; got {bad or spec!r}")
    return list(dict.fromkeys(_item(re.sub("[#@]", "", w)) for w in words))


def _item(word: str) -> int | str:
    return int(word) if word.isdigit() else word


def is_ben(item: int | str) -> bool:
    return str(item).split(":")[0] == BEN


def name(item: int | str) -> str:
    if not is_ben(item):
        return f"#{item}"
    post = str(item).partition(":")[2]
    return f"Ben (#{post})" if post else "Ben"


def ids_of(order: Any) -> list[int | str]:
    return [_item(x) for x in str(order["after_ids"] or "").split(",") if x]


def waits_for_ben(order: Any) -> bool:
    return any(is_ben(i) for i in ids_of(order))


def question_of(order: Any) -> int | None:
    """The post that asks Ben what ORDER waits for."""
    return next((int(str(i).partition(":")[2]) for i in ids_of(order) if is_ben(i) and ":" in str(i)), None)


def _join(ids: list[int | str]) -> str:
    return ",".join(str(i) for i in ids)


def label(order: Any) -> str:
    """'waits for #371, #372', 'waits for Ben', or '' for an order that waits for none."""
    ids = ids_of(order)
    return "waits for " + ", ".join(name(i) for i in ids) if ids else ""


def reason(order: Any) -> str:
    """What a waiting order waits for, in one line: the orders, then its note."""
    return ": ".join(x for x in (label(order), str(order["note"] or "").strip()) if x)


def refuse_start(conn: sqlite3.Connection, order_id: int | None) -> None:
    row = conn.execute("SELECT id, after_ids FROM orders WHERE id = ?", (order_id,)).fetchone()
    if row and (waits := label(row)):
        opens = "It starts only after Ben's yes" if waits_for_ben(row) else "It starts by itself when they are delivered"
        raise ValueError(f"order #{order_id} {waits}. {opens}; `board order wait {order_id} --after none` drops the wait")


def check(conn: sqlite3.Connection, ids: list[int | str], order_id: int | None = None) -> list[int | str]:
    """The IDS that are not delivered yet, Ben among them. Refuses an unknown or cancelled id, and a circle through ORDER_ID."""
    left = []
    for oid in ids:
        if is_ben(oid):
            left.append(oid)
            continue
        row = conn.execute("SELECT status FROM orders WHERE id = ?", (oid,)).fetchone()
        if not row:
            raise ValueError(f"--after: order #{oid} not found")
        if row["status"] == "cancelled":
            raise ValueError(f"--after: order #{oid} is cancelled and will never be delivered")
        if row["status"] != "delivered":
            left.append(oid)
    if order_id is not None:
        if order_id in ids:
            raise ValueError(f"--after: order #{order_id} cannot wait for itself")
        waits = {int(r["id"]): ids_of(r) for r in conn.execute("SELECT id, after_ids FROM orders WHERE after_ids != ''")}
        paths, seen = [[i] for i in left], set()
        while paths:
            path = paths.pop()
            for nxt in waits.get(path[-1], []):
                if nxt == order_id:
                    raise ValueError("--after: a circle, " + " waits for ".join(f"#{i}" for i in [order_id, *path, order_id]))
                if nxt not in seen:
                    seen.add(nxt)
                    paths.append([*path, nxt])
    return left


def settle(conn: sqlite3.Connection, stamp: Callable[[str], str], answered: Collection[int] = ()) -> list[dict]:
    """Take delivered orders off every waiting list, and Ben off the lists of the orders in ANSWERED, and free
    the orders whose list is now empty.

    Call it inside the transaction that changed an order: a copy of the board sent to another computer
    in between would free the order there a second time. STAMP turns an order's last `updated_at` into
    the next one. Returns the freed orders, for the caller to wake their workers after the commit.
    """
    freed = []
    delivered = {int(r["id"]) for r in conn.execute("SELECT id FROM orders WHERE status = 'delivered'")}
    rows = conn.execute(f"SELECT * FROM orders WHERE after_ids != '' AND status IN ({','.join('?' * len(ACTIVE))})", ACTIVE).fetchall()
    for r in rows:
        ids = ids_of(r)
        left = [i for i in ids if i not in delivered and not (is_ben(i) and r["id"] in answered)]
        status = r["status"]
        if left and status == "open":
            status = "waiting"
        elif not left and status == "waiting":
            status = "running" if r["worker"] else "open"
        if left == ids and status == r["status"]:
            continue
        ts = stamp(r["updated_at"] or "")
        gone = [i for i in ids if i not in left]
        with work_record.because(conn, ", ".join("Ben answered" if is_ben(i) else f"#{i} delivered" for i in gone)):
            conn.execute(
                "UPDATE orders SET after_ids = ?, status = ?, updated_at = ?, "
                "started_at = CASE WHEN ? = 'running' AND status != 'running' THEN ? ELSE started_at END WHERE id = ?",
                (_join(left), status, ts, status, ts, r["id"]),
            )
        if not left and status != r["status"]:
            freed.append({"id": int(r["id"]), "title": r["title"], "worker": r["worker"], "was": ids})
    return freed


def waiting_for(conn: sqlite3.Connection, order_id: int) -> list[sqlite3.Row]:
    """The unfinished orders that wait for ORDER_ID."""
    return [r for r in conn.execute(f"SELECT id, title, after_ids FROM orders WHERE after_ids != '' AND status IN ({','.join('?' * len(ACTIVE))})", ACTIVE)
            if order_id in ids_of(r)]
