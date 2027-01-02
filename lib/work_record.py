"""The exact record of what every order, agent and queued job did and when, and the times computed from it alone.

`work_events` is append-only (the database refuses an UPDATE or DELETE). Three things write to it:
  order  triggers on `orders`, so in the same transaction as the change and for every statement, now and later
  agent  the hooks of a worker's session: 'working' when it starts a turn or a tool, 'background' when its turn ends and a
         command it started goes on, 'idle' when its turn ends and nothing does
  job    the queue's own record, events.jsonl (go/internal/store, Record), copied line by line: 'queued', 'started', 'ended', and
         'done' where a computer ran it for another
An event belongs to the computer that wrote it (`origin`) and has the next number there (`seq`), so a sync sends just the
numbers the other side lacks, and no event can arrive twice or leave a gap.

Every millisecond between submitted and delivered is exactly one KIND (see `_kind`).
"""
from __future__ import annotations

import contextlib
import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, Iterator, NamedTuple

HOLD, READY, RUN, LINE, IDLE = KINDS = ("hold", "ready", "run", "line", "idle")
OVER = ("delivered", "cancelled")
HELD = ("waiting", "blocked")
SNAPSHOT = "?"   # `old` of an order that was there before the record: its earlier times are not known

_NOW = "strftime('%Y-%m-%dT%H:%M:%fZ', 'now')"
_SEQ = "(SELECT COALESCE(MAX(seq), 0) + 1 FROM work_events WHERE origin = w.host)"
_COLUMNS = "origin, seq, at, what, subject, old, new, worker, after_ids, cause, detail"


def _trigger(name: str, when: str, old: str) -> str:
    return f"""
DROP TRIGGER IF EXISTS {name};
CREATE TRIGGER {name} {when} BEGIN
    INSERT INTO work_events ({_COLUMNS})
    SELECT w.host, {_SEQ}, {_NOW}, 'order', COALESCE(NULLIF(new.uid, ''), w.host || '-' || new.id), {old}, new.status, new.worker, new.after_ids,
           COALESCE(NULLIF(w.cause, ''), CASE WHEN new.status IN ('waiting', 'blocked') THEN new.note ELSE '' END), ''
    FROM work_writer w WHERE NOT w.copying;
END;
"""


SCHEMA_SQL = f"""
-- One row: who writes here, why the change under way is made, and whether it is a copy of another computer's change.
CREATE TABLE IF NOT EXISTS work_writer (
    id      INTEGER PRIMARY KEY CHECK (id = 1),
    host    TEXT NOT NULL DEFAULT '',
    cause   TEXT NOT NULL DEFAULT '',
    copying INTEGER NOT NULL DEFAULT 0
);
INSERT OR IGNORE INTO work_writer (id) VALUES (1);

CREATE TABLE IF NOT EXISTS work_events (
    origin    TEXT NOT NULL,
    seq       INTEGER NOT NULL,
    at        TEXT NOT NULL,
    what      TEXT NOT NULL,
    subject   TEXT NOT NULL,
    old       TEXT NOT NULL DEFAULT '',
    new       TEXT NOT NULL,
    worker    TEXT NOT NULL DEFAULT '',
    after_ids TEXT NOT NULL DEFAULT '',
    cause     TEXT NOT NULL DEFAULT '',
    detail    TEXT NOT NULL DEFAULT '',   -- JSON, for a job: computer, cores, CPU seconds, label and what else the queue says
    PRIMARY KEY (origin, seq)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS idx_work_events_subject ON work_events(what, subject, at);
CREATE INDEX IF NOT EXISTS idx_work_events_worker ON work_events(worker, what, at);

-- How many bytes of the queue's record on this computer are copied.
CREATE TABLE IF NOT EXISTS work_queue (
    id     INTEGER PRIMARY KEY CHECK (id = 1),
    copied INTEGER NOT NULL DEFAULT 0
);
INSERT OR IGNORE INTO work_queue (id) VALUES (1);

-- What each computer we sync with already has, as it last told us: {{origin: seq}}.
CREATE TABLE IF NOT EXISTS work_peers (
    peer TEXT PRIMARY KEY,
    have TEXT NOT NULL
);

CREATE TRIGGER IF NOT EXISTS work_events_keep BEFORE UPDATE ON work_events BEGIN
    SELECT RAISE(ABORT, 'work_events is append-only');
END;
CREATE TRIGGER IF NOT EXISTS work_events_stay BEFORE DELETE ON work_events BEGIN
    SELECT RAISE(ABORT, 'work_events is append-only');
END;
{_trigger("work_order_added", "AFTER INSERT ON orders", "''")}
{_trigger("work_order_changed", "AFTER UPDATE OF status, worker, after_ids ON orders WHEN old.status != new.status OR old.worker != new.worker OR old.after_ids != new.after_ids", "old.status")}
"""
TABLES = {"work_writer", "work_events", "work_peers", "work_queue"}


def write_as(conn: sqlite3.Connection, host: str) -> None:
    """Name this computer as the writer. The triggers read it from a table: a function registered on the connection
    would make every other program's write to `orders` fail."""
    if conn.execute("SELECT host FROM work_writer").fetchone()[0] != host:
        with conn:
            conn.execute("UPDATE work_writer SET host = ?", (host,))


def begin(conn: sqlite3.Connection, host: str) -> None:
    """Note the state of the orders that were there before the record, once."""
    write_as(conn, host)
    if not conn.execute("SELECT 1 FROM work_events LIMIT 1").fetchone():
        for uid, status, worker, after in conn.execute("SELECT uid, status, worker, after_ids FROM orders ORDER BY id").fetchall():
            _add(conn, "order", uid, SNAPSHOT, status, worker, after, "the record starts here")


def _add(conn: sqlite3.Connection, what: str, subject: str, old: str, new: str, worker: str, after: str = "", cause: str = "",
         at: str | None = None, detail: str = "") -> None:
    conn.execute(f"INSERT INTO work_events ({_COLUMNS}) SELECT w.host, {_SEQ}, COALESCE(?, {_NOW}), ?, ?, ?, ?, ?, ?, ?, ? FROM work_writer w",
                 (at, what, subject, old, new, worker, after, cause, detail))


@contextlib.contextmanager
def _writer(conn: sqlite3.Connection, column: str, value: object, rest: object) -> Iterator[None]:
    conn.execute(f"UPDATE work_writer SET {column} = ?", (value,))
    try:
        yield
    finally:
        conn.execute(f"UPDATE work_writer SET {column} = ?", (rest,))


def because(conn: sqlite3.Connection, cause: str) -> contextlib.AbstractContextManager[None]:
    """Record CAUSE with the changes made inside. Use it within the transaction that makes them."""
    return _writer(conn, "cause", cause, "")


def copying(conn: sqlite3.Connection) -> contextlib.AbstractContextManager[None]:
    """Changes made inside were made on another computer, whose own events come along: they are not events here."""
    return _writer(conn, "copying", 1, 0)


def agent(conn: sqlite3.Connection, worker: str, session: str, new: str, cause: str = "", at: str | None = None) -> bool:
    """Record that WORKER's session is now 'working', 'background' or 'idle', unless the record says so already. A working agent is
    recorded again after one of its orders changed: that is its first work on the order it has now."""
    last = conn.execute("SELECT new, at FROM work_events WHERE what = 'agent' AND subject = ? ORDER BY at DESC, seq DESC LIMIT 1", (session,)).fetchone()
    if last and last[0] == new and (new != "working" or not conn.execute(
            "SELECT 1 FROM work_events WHERE worker = ? AND what = 'order' AND at >= ? LIMIT 1", (worker, last[1])).fetchone()):
        return False
    if last is None and new != "working":
        return False
    with conn:
        _add(conn, "agent", session, last[0] if last else "", new, worker, cause=cause, at=max(at, last[1]) if at and last else at)
    return True


def worker_of(conn: sqlite3.Connection, session: str) -> str:
    """Whose session it is, as its newest event says."""
    row = conn.execute("SELECT worker FROM work_events WHERE what = 'agent' AND subject = ? ORDER BY at DESC, seq DESC LIMIT 1", (session,)).fetchone()
    return row[0] if row else ""


def copy_queue(conn: sqlite3.Connection, path: Path) -> int:
    """Copy the lines the queue added to PATH since the last time; how many."""
    added = 0
    with contextlib.suppress(FileNotFoundError), open(path, "rb") as f, conn:
        conn.execute("UPDATE work_queue SET copied = copied")   # the write lock, before reading: two processes copy no line twice
        copied = conn.execute("SELECT copied FROM work_queue").fetchone()[0]
        f.seek(copied if copied <= f.seek(0, 2) else 0)   # shorter than that: somebody deleted it, and it began again
        start = f.tell()
        for line in f.read().splitlines(keepends=True):
            if not line.endswith(b"\n"):
                break
            start += len(line)
            with contextlib.suppress(ValueError, KeyError):   # a line the full disk cut off
                e = json.loads(line)
                _add(conn, "job", e.pop("job"), "", e.pop("event"), e.pop("worker", ""), cause=e.pop("why", ""), at=e.pop("at"), detail=json.dumps(e))
                added += 1
        conn.execute("UPDATE work_queue SET copied = ?", (start,))
    return added


def busy_sessions(conn: sqlite3.Connection) -> list[tuple[str, str, str]]:
    """(worker, session, state) of each worker here whose session is not idle. Its session is the one that began to work last,
    as in `lives`: the one it took over from may end later."""
    rows = conn.execute("""WITH mine AS (SELECT * FROM work_events WHERE what = 'agent' AND origin = (SELECT host FROM work_writer)),
                                its AS (SELECT worker, subject, MAX(seq) FROM mine WHERE new = 'working' GROUP BY worker)
                           SELECT worker, subject, (SELECT new FROM mine WHERE mine.subject = its.subject ORDER BY seq DESC LIMIT 1) FROM its""")
    return [(w, s, new) for w, s, new in rows if new != "idle"]


# ---- Between computers

def have(conn: sqlite3.Connection) -> dict[str, int]:
    return {o: n for o, n in conn.execute("SELECT origin, MAX(seq) FROM work_events GROUP BY origin")}


def peer_has(conn: sqlite3.Connection, peer: str) -> dict[str, int] | None:
    """None: it never said, as an older board does not."""
    row = conn.execute("SELECT have FROM work_peers WHERE peer = ?", (peer,)).fetchone()
    return json.loads(row[0]) if row else None


def note_peer(conn: sqlite3.Connection, peer: str, theirs: dict[str, int]) -> None:
    with conn:
        conn.execute("INSERT OR REPLACE INTO work_peers (peer, have) VALUES (?, ?)", (peer, json.dumps(theirs)))


def missing_from(conn: sqlite3.Connection, theirs: dict[str, int]) -> Iterator[dict]:
    """The events a computer that has THEIRS lacks, each origin's in order."""
    names = _COLUMNS.split(", ")
    for origin in have(conn):
        for row in conn.execute(f"SELECT {_COLUMNS} FROM work_events WHERE origin = ? AND seq > ? ORDER BY seq", (origin, theirs.get(origin, 0))):
            yield dict(zip(names, row))


def take(conn: sqlite3.Connection, events: Iterable[dict]) -> int:
    """Add another computer's events. One that would leave a gap is left out, and `have` then asks for what is missing."""
    mine, added = have(conn), 0
    for e in events:
        if int(e["seq"]) == mine.get(e["origin"], 0) + 1:
            conn.execute(f"INSERT INTO work_events ({_COLUMNS}) VALUES ({','.join('?' * 11)})", [e[c] for c in _COLUMNS.split(", ")])
            mine[e["origin"]] = int(e["seq"])
            added += 1
    return added


# ---- The times

class Span(NamedTuple):
    """One stretch of an order's life, in Unix milliseconds. `end` is None while it lasts."""
    kind: str
    start: int
    end: int | None
    why: str = ""


class Life(NamedTuple):
    uid: str
    submitted: int
    picked_up: int | None   # an agent's first work on it
    ended: int | None
    delivered: bool
    spans: tuple[Span, ...]
    sound: bool             # every change follows from the one before it
    jobs: tuple[str, ...]   # what its agent queued while it worked on it

    def ms(self, now: int, *kinds: str, until: int | None = None) -> int:
        """How long it was of KINDS, up to UNTIL."""
        stop = now if until is None else until
        return sum(max(0, min(now if s.end is None else s.end, stop) - s.start) for s in self.spans if s.kind in kinds)

    def at(self, t: int) -> Life:
        """The life as it stood at T."""
        if self.ended is not None and self.ended <= t:
            return self
        return self._replace(picked_up=self.picked_up if self.picked_up and self.picked_up <= t else None, ended=None, delivered=False,
                             spans=tuple(s if s.end is not None and s.end <= t else s._replace(end=None) for s in self.spans if s.start < t))


def faults(life: Life, now: int) -> list[str]:
    """What is wrong with the spans of LIFE: each millisecond from submitted to ended must be in exactly one."""
    out, at = [], life.submitted
    for s in life.spans:
        if s.kind not in KINDS:
            out.append(f"unknown kind {s.kind}")
        if s.start != at:
            out.append(f"{'gap' if s.start > at else 'overlap'} of {abs(s.start - at)} ms at {at}")
        at = now if s.end is None else s.end
    end = now if life.ended is None else life.ended
    if at != end:
        out.append(f"{'gap' if at < end else 'overlap'} of {abs(end - at)} ms at the end")
    return out


def ms_of(stamp: str) -> int:
    d = datetime.fromisoformat(stamp.replace("Z", "+00:00")) - datetime(1970, 1, 1, tzinfo=timezone.utc)
    return (d.days * 86400 + d.seconds) * 1000 + d.microseconds // 1000


class _Order:
    def __init__(self, uid: str, at: int, known: bool):
        self.uid, self.submitted, self.known = uid, at, known
        self.status = self.worker = self.after = self.cause = ""
        self.picked = False          # its agent has worked since the order last came to it
        self.picked_up: int | None = None
        self.ended: int | None = None
        self.sound = True
        self.spans: list[Span] = []
        self.jobs: list[str] = []

    def put(self, at: int, kind: str, why: str) -> None:
        """From AT on it is KIND; '' ends its life."""
        last = self.spans[-1] if self.spans else None
        if last and last.end is None:
            if (last.kind, last.why) == (kind, why):
                return
            self.spans[-1] = last._replace(end=at)
            if last.start == at:
                self.spans.pop()
        if kind:
            self.spans.append(Span(kind, at, None, why))


class _Worker:
    def __init__(self) -> None:
        self.session, self.state = "", "idle"
        self.orders: list[_Order] = []      # those that are its to run, the one it got first in front: it works on that one
        self.jobs: dict[str, str] = {}


def _kind(o: _Order, w: _Worker | None) -> tuple[str, str]:
    """hold: it may not go on. ready: it may, and no agent works on it. run: its agent works, or a job or command of its agent computes.
    line: its agent waits for a job that waits in the queue. idle: its agent does nothing, and nobody said why."""
    if o.status in OVER:
        return "", ""
    if o.status in HELD or o.after:
        return HOLD, ("Ben" if "ben" in o.after else "orders" if o.after else o.cause)
    if w is None or o not in w.orders or w.orders[0] is not o or not o.picked:
        return READY, ""
    if w.state == "working" or "started" in w.jobs.values():
        return RUN, ""
    if "queued" in w.jobs.values():   # before the command: that is often the one that waits for this job
        return LINE, ""
    return (RUN if w.state == "background" else IDLE), ""


def lives(events: Iterable[tuple]) -> dict[str, Life]:
    """Each order's life, from events as (at, what, subject, old, new, worker, after_ids, cause), oldest first.
    An order from before the record has no Life: its earlier times are not known."""
    orders: dict[str, _Order] = {}
    workers: dict[str, _Worker] = {}
    for stamp, what, subject, old, new, worker, after, cause in events:
        at = ms_of(stamp)
        w = workers.setdefault(worker, _Worker()) if worker else None
        touched = [w] if w else []
        if what == "order":
            o = orders.get(subject)
            if old == SNAPSHOT and o and o.known:
                continue
            if o is None:
                o = orders[subject] = _Order(subject, at, known=old == "")
            elif old != SNAPSHOT and old != o.status:
                o.sound = False
            before = workers.get(o.worker)
            runs = new == "running" and not after and w is not None
            if before and o in before.orders and (before is not w or not runs):
                first = before.orders[0]
                before.orders.remove(o)
                touched.append(before)
                if first is o and before.orders:
                    before.orders[0].picked = False
            if runs and o not in w.orders:
                w.orders.append(o)
                o.picked = False
            o.status, o.worker, o.after, o.cause = new, worker, after, cause
            o.ended = at if new in OVER else None
            o.put(at, *_kind(o, w))
        elif what == "agent" and w:
            if new == "working":
                w.session, w.state = subject, new
                if w.orders:
                    w.orders[0].picked = True
                    w.orders[0].picked_up = w.orders[0].picked_up or at
            elif subject == w.session:   # the session it took over from may say so late
                w.state = new
        elif what == "job" and w:
            if new == "ended":
                w.jobs.pop(subject, None)
            elif new != "done":   # its files are still on their way back
                w.jobs[subject] = new
                if w.orders and not any(subject in o.jobs for o in w.orders):
                    w.orders[0].jobs.append(subject)
        for t in touched:
            for o in t.orders:
                o.put(at, *_kind(o, t))
    return {o.uid: Life(o.uid, o.submitted, o.picked_up, o.ended, o.status == "delivered", tuple(o.spans), o.sound, tuple(o.jobs))
            for o in orders.values() if o.known}


def read(conn: sqlite3.Connection, since: str = "") -> dict[str, Life]:
    """The life of each order that is not over, or that changed after SINCE. Only what bears on those is read: their agents'
    events, and every order those agents ever had, so the time it takes does not grow with the record."""
    marks = lambda items: ",".join("?" * len(items))
    wanted = [u for u, in conn.execute(f"SELECT uid FROM orders WHERE status NOT IN ({marks(OVER)}) OR updated_at >= ?", (*OVER, since))]
    workers = [w for w, in conn.execute(f"SELECT DISTINCT worker FROM work_events WHERE what = 'order' AND worker != '' AND subject IN ({marks(wanted)})", wanted)]
    rows = conn.execute(
        f"""SELECT at, what, subject, old, new, worker, after_ids, cause FROM work_events
            WHERE what = 'order' AND (subject IN ({marks(wanted)}) OR subject IN (SELECT subject FROM work_events WHERE what = 'order' AND worker IN ({marks(workers)})))
               OR what IN ('agent', 'job') AND worker IN ({marks(workers)}) ORDER BY at, origin, seq""", [*wanted, *workers, *workers])
    found = lives(rows)
    return {u: found[u] for u in wanted if u in found}


def free_since(conn: sqlite3.Connection, orders: Iterable[sqlite3.Row], now: int) -> dict[str, int]:
    """Since when each of ORDERS, by uid, has been free to start: open, without an agent and waiting for nothing. In Unix
    milliseconds, and moved on by every stretch in which it was not, so time on hold does not count.

    What an order was before the record is not known: it counts as having been, ever since it was submitted, what the record
    found it as. So does one from another computer whose events are not here yet, with what its row says."""
    orders = list(orders)
    told: dict[str, list[tuple]] = {}
    for uid, *event in conn.execute(
            f"""SELECT subject, at, old, new, worker, after_ids FROM work_events WHERE what = 'order' AND subject IN ({','.join('?' * len(orders))})
                ORDER BY at, origin, seq""", [o["uid"] for o in orders]):
        told.setdefault(uid, []).append(event)
    out = {}
    for o in orders:
        free, start, had = False, 0, 0
        for i, (at, old, new, worker, after) in enumerate(told.get(o["uid"]) or [(o["created_at"], SNAPSHOT, o["status"], o["worker"], o["after_ids"])]):
            if old == SNAPSHOT and i:   # another computer's first look at an order that is known here
                continue
            then = ms_of(o["created_at"] if old == SNAPSHOT else at)
            had += then - start if free else 0
            free, start = new == "open" and not worker and not after, then
        out[o["uid"]] = (start if free else now) - had
    return out


def began(conn: sqlite3.Connection) -> str | None:
    """When the record starts: an order submitted before that has no times."""
    return conn.execute("SELECT MIN(at) FROM work_events WHERE what = 'order'").fetchone()[0]


class Queued(NamedTuple):
    """One job of the queue, in milliseconds; `waited` and `ran` are so far for one that is not over."""
    uid: str
    label: str
    host: str
    waited: int
    ran: int
    waited_for: str
    cpu_sec: float | None
    exit: int | None
    over: bool


def queued(conn: sqlite3.Connection, uids: Iterable[str], now: int) -> list[Queued]:
    out = []
    for uid in uids:
        spent, state, since, label, host, why, end = {"queued": 0, "started": 0}, "", 0, "", "", "", {}
        for stamp, new, cause, detail in conn.execute("SELECT at, new, cause, detail FROM work_events WHERE what = 'job' AND subject = ? ORDER BY at, origin, seq", (uid,)):
            at, d = ms_of(stamp), json.loads(detail or "{}")
            label, host = label or d.get("label", ""), d.get("host", host) if new in spent else host
            if new == "done":
                end = d
                continue
            if state in spent:
                spent[state] += max(0, at - since)
            if new == "started":
                why = cause or why
            elif new == "ended":
                end = {**d, **{k: end[k] for k in ("cpu_sec", "peak_gb") if k in end}}   # what it used is known where it ran
            state, since = new, at
        if state in spent:
            spent[state] += max(0, now - since)
        out.append(Queued(uid, label, host, spent["queued"], spent["started"], why, end.get("cpu_sec"), end.get("exit"), state == "ended"))
    return out
