"""Canonical attention_items state machine for Jolly (`board`).

Unifies every ask waiting on Ben — board chat questions/plans/reviews,
continuo.fm audio reviews & Mix CI sentinels, Tournee travel decisions/due items,
venture manager `for-ben` items, and GitHub asks — into one typed SQLite table
with:

  - Auto-supersede on `subject_key` (new ask on the same subject closes prior
    open asks by the same owner/source automatically).
  - Global READ ("on Ben's plate") so every agent (Tournee, venture managers,
    overlord, workers) sees everything currently waiting on Ben in one call.
  - Owner-scoped WRITE guard so no agent can silently withdraw or overwrite
    another agent's live ask (only Ben, the item's owner, or its source adapter
    can mutate/withdraw it).
  - Bidirectional signed event pub-sub + pull sync with `continuo.fm`.
"""
from __future__ import annotations

import contextlib
import hashlib
import hmac
import json
import os
import re
import sqlite3
import subprocess
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import order_waits
from jolly_identity import USER, NAME

from cli_defaults import VALID_KINDS
VALID_STATUSES = ("open", "answered", "superseded", "withdrawn", "expired")
from cli_defaults import VALID_PRIORITIES
VALID_SOURCES = ("jolly", "continuo.fm", "tournee", "manager", "github")
PRIORITY_RANK = {"urgent": 0, "normal": 1, "low": 2}
AUDIO_EXTS = {".wav", ".flac", ".mp3", ".m4a", ".aif", ".aiff", ".aac", ".ogg", ".opus"}
_BOARD_POST_REF_RE = re.compile(r"^(?:board:)?post:(\d+)$", re.I)


def linked_post_id(item_or_row: sqlite3.Row | dict | None) -> int:
    """Return the board post ID linked to an attention item (jolly or continuo.fm), or 0."""
    if not item_or_row:
        return 0
    payload = item_or_row["payload"] if isinstance(item_or_row, dict) and isinstance(item_or_row.get("payload"), dict) else None
    if payload is None:
        raw_pj = item_or_row["payload_json"] if "payload_json" in item_or_row.keys() else ""
        payload = _parse_json_obj(raw_pj)
    for raw in (
        payload.get("post_id"),
        (payload.get("reply_context") or {}).get("post_id") if isinstance(payload.get("reply_context"), dict) else None,
    ):
        if raw is not None and not isinstance(raw, bool):
            with contextlib.suppress(TypeError, ValueError):
                pid = int(raw)
                if pid > 0:
                    return pid
    for candidate in (
        item_or_row["source_ref"] if "source_ref" in item_or_row.keys() else "",
        item_or_row["subject_key"] if "subject_key" in item_or_row.keys() else "",
        payload.get("source_id") or "",
    ):
        m = _BOARD_POST_REF_RE.match(str(candidate or "").strip())
        if m:
            return int(m.group(1))
    return 0


def _is_audio_filename(text: str) -> bool:
    s = str(text or "").strip()
    return bool(s) and Path(s).suffix.lower() in AUDIO_EXTS


def _humanize_audio_name(text: str) -> str:
    stem = Path(str(text or "").strip()).stem
    stem = re.sub(r"^\d+[a-z]?[\s._-]+", "", stem, flags=re.I)
    stem = re.sub(r"[_]+", " ", stem)
    stem = re.sub(r"(?<=[A-Za-z0-9])-(?=[A-Za-z])", " ", stem)
    stem = re.sub(r"(?<=[A-Za-z])-(?=\d)", " ", stem)
    stem = re.sub(r"\s+", " ", stem).strip()
    return stem[:1].upper() + stem[1:] if stem else str(text or "").strip()


def _enrich_linked_post_payload(conn: sqlite3.Connection, payload: dict, post_id: int) -> dict:
    """Attach board post_id/thread_id/channel (and blind metadata if present) to a linked item's payload."""
    out = dict(payload or {})
    if post_id <= 0:
        return out
    out.setdefault("post_id", int(post_id))
    with contextlib.suppress(sqlite3.OperationalError):
        prow = conn.execute("SELECT id, thread_id, channel FROM posts WHERE id = ?", (int(post_id),)).fetchone()
        if prow:
            out.setdefault("thread_id", int(prow["thread_id"] or prow["id"]))
            if prow["channel"] and not out.get("channel"):
                out["channel"] = str(prow["channel"])
        att_rows = conn.execute("SELECT files_json FROM attachments WHERE post_id = ? ORDER BY id ASC", (int(post_id),)).fetchall()
        blind_key: dict[str, str] = {}
        for ar in att_rows:
            files = []
            with contextlib.suppress(ValueError, TypeError):
                files = json.loads(ar["files_json"] or "[]")
            for f in files or []:
                if not isinstance(f, dict):
                    continue
                if f.get("blind"):
                    out["blind"] = True
                    out["ab"] = True
                if f.get("ab"):
                    out.setdefault("ab", True)
                slot = str(f.get("ab_slot") or "").strip().upper()
                if f.get("blind") and slot in ("A", "B"):
                    lbl = str(f.get("blind_label") or f.get("blind_filename") or "").strip()
                    if lbl:
                        blind_key[slot] = lbl
        if blind_key and not out.get("blind_key"):
            out["blind_key"] = blind_key
    return out


def consolidate_linked_post_duplicates(
    conn: sqlite3.Connection,
    post_id: int,
    canonical_uid: str,
    *,
    actor: str = "continuo.fm",
    ts: str = "",
) -> list[str]:
    """Supersede any open raw `jolly` attention duplicate for `post_id` once a canonical
    `continuo.fm` audio review item exists for the same board post (#7422).
    """
    if post_id <= 0 or not canonical_uid:
        return []
    stamp = ts or now_utc()
    rows = conn.execute(
        "SELECT * FROM attention_items WHERE status = 'open' AND source_system = 'jolly' AND uid != ?",
        (canonical_uid,),
    ).fetchall()
    superseded: list[str] = []
    with conn:
        for r in rows:
            if linked_post_id(r) != int(post_id):
                continue
            res = {"reason": "consolidated with continuo.fm audio review", "superseded_by": canonical_uid}
            conn.execute(
                """UPDATE attention_items
                   SET status = 'superseded', superseded_by = ?, resolution_json = ?,
                       resolved_by = ?, resolved_at = ?, updated_at = ?
                   WHERE uid = ?""",
                (canonical_uid, json.dumps(res, ensure_ascii=False), actor, stamp, stamp, r["uid"]),
            )
            superseded.append(str(r["uid"]))
    return superseded

ATTENTION_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS attention_items (
    uid             TEXT PRIMARY KEY,
    kind            TEXT NOT NULL DEFAULT 'question',
    subject_key     TEXT NOT NULL DEFAULT '',
    status          TEXT NOT NULL DEFAULT 'open',
    owner           TEXT NOT NULL DEFAULT '',
    source_system   TEXT NOT NULL DEFAULT 'jolly',
    source_ref      TEXT NOT NULL DEFAULT '',
    priority        TEXT NOT NULL DEFAULT 'normal',
    due_at          TEXT NOT NULL DEFAULT '',
    title           TEXT NOT NULL DEFAULT '',
    summary         TEXT NOT NULL DEFAULT '',
    payload_json    TEXT NOT NULL DEFAULT '{}',
    resolution_json TEXT NOT NULL DEFAULT '{}',
    resolved_by     TEXT NOT NULL DEFAULT '',
    superseded_by   TEXT NOT NULL DEFAULT '',
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL,
    resolved_at     TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_attention_status
    ON attention_items(status, priority, updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_attention_subject
    ON attention_items(subject_key, status);
CREATE INDEX IF NOT EXISTS idx_attention_source
    ON attention_items(source_system, source_ref);
CREATE INDEX IF NOT EXISTS idx_attention_owner
    ON attention_items(owner, status);

CREATE TABLE IF NOT EXISTS read_watermarks (
    scope        TEXT PRIMARY KEY,
    last_read_id INTEGER NOT NULL DEFAULT 0,
    updated_at   TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS read_items (
    item_key TEXT PRIMARY KEY,
    read_at  TEXT NOT NULL,
    source   TEXT NOT NULL DEFAULT ''
);
"""


def now_utc() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def ensure_attention_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(ATTENTION_SCHEMA_SQL)
    cols = {r[1] for r in conn.execute("PRAGMA table_info(attention_items)")}
    for col, ddl in (
        ("superseded_by", "ALTER TABLE attention_items ADD COLUMN superseded_by TEXT NOT NULL DEFAULT ''"),
        ("due_at", "ALTER TABLE attention_items ADD COLUMN due_at TEXT NOT NULL DEFAULT ''"),
        ("priority", "ALTER TABLE attention_items ADD COLUMN priority TEXT NOT NULL DEFAULT 'normal'"),
        ("resolved_by", "ALTER TABLE attention_items ADD COLUMN resolved_by TEXT NOT NULL DEFAULT ''"),
        ("resolved_at", "ALTER TABLE attention_items ADD COLUMN resolved_at TEXT NOT NULL DEFAULT ''"),
    ):
        if col not in cols:
            conn.execute(ddl)


def _norm_actor(raw: str | None) -> str:
    return str(raw or "").strip().lstrip("@")


def _norm_kind(raw: str | None) -> str:
    val = str(raw or "question").strip().lower()
    if val not in VALID_KINDS:
        raise ValueError(f"invalid attention kind {val!r}; expected one of {', '.join(VALID_KINDS)}")
    return val


def _norm_status(raw: str | None) -> str:
    val = str(raw or "open").strip().lower()
    if val not in VALID_STATUSES:
        raise ValueError(f"invalid attention status {val!r}; expected one of {', '.join(VALID_STATUSES)}")
    return val


def _norm_priority(raw: str | None) -> str:
    val = str(raw or "normal").strip().lower()
    if val not in VALID_PRIORITIES:
        raise ValueError(f"invalid attention priority {val!r}; expected one of {', '.join(VALID_PRIORITIES)}")
    return val


def _norm_source(raw: str | None) -> str:
    val = str(raw or "jolly").strip().lower()
    if not val:
        return "jolly"
    if val in ("continuo", "continuo-web", "continuo.fm"):
        return "continuo.fm"
    if not re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,40}", val):
        raise ValueError(f"invalid source_system {val!r}")
    return val


def _norm_json_obj(raw) -> str:
    if raw is None or raw == "":
        return "{}"
    if isinstance(raw, str):
        parsed = json.loads(raw)
        if not isinstance(parsed, dict):
            raise ValueError("JSON payload must be an object")
        return json.dumps(parsed, ensure_ascii=False)
    if isinstance(raw, dict):
        return json.dumps(raw, ensure_ascii=False)
    raise ValueError("JSON payload must be an object")


def _parse_json_obj(raw: str | None) -> dict:
    if not raw:
        return {}
    try:
        obj = json.loads(raw)
        return obj if isinstance(obj, dict) else {}
    except (ValueError, TypeError):
        return {}


def decode_row(row: sqlite3.Row | dict) -> dict:
    d = dict(row)
    d["payload"] = _parse_json_obj(d.get("payload_json"))
    d["resolution"] = _parse_json_obj(d.get("resolution_json"))
    d["choices"] = answers_offered(d)
    return d


def answers_offered(item: dict) -> list[str]:
    """What Ben can press: the answers the item names, else a yes to a post that asks, else that an errand is done."""
    own = item["payload"].get("choices")
    named = [c for c in (str(c or "").strip() for c in (own if isinstance(own, list) else [])) if c]
    return named or ([YES] if linked_post_id(item) else ["Done"])


def is_human_actor(actor: str | None) -> bool:
    return _norm_actor(actor).lower() == USER


def can_mutate(
    item: sqlite3.Row | dict,
    *,
    actor: str | None = None,
    actor_source: str | None = None,
    allow_same_source: bool = False,
) -> bool:
    """Owner-scoped write guard (per #6592).

    - Ben can mutate, resolve, withdraw, or dismiss any item.
    - The item's owner can mutate/withdraw/supersede their own item.
    - A source adapter (`allow_same_source=True`) can mutate items belonging to
      that exact `source_system`, and can NEVER touch another source's items.
    """
    act = _norm_actor(actor).lower()
    if act == USER:
        return True
    item_owner = _norm_actor(item["owner"]).lower()
    if act and item_owner and act == item_owner:
        return True
    if allow_same_source and actor_source:
        if _norm_source(actor_source) == _norm_source(item["source_system"]):
            return True
    return False


def _assert_can_mutate(
    item: sqlite3.Row | dict,
    *,
    actor: str | None = None,
    actor_source: str | None = None,
    allow_same_source: bool = False,
    action: str = "modify",
) -> None:
    if not can_mutate(item, actor=actor, actor_source=actor_source, allow_same_source=allow_same_source):
        who = _norm_actor(actor) or "(unknown)"
        raise PermissionError(
            f"ownership guard: '{who}' cannot {action} attention item {item['uid']} "
            f"(owned by '{item['owner']}', source '{item['source_system']}')"
        )


def new_uid(prefix: str = "att") -> str:
    return f"{prefix}-{uuid.uuid4().hex[:12]}"


def get_item(conn: sqlite3.Connection, uid: str) -> dict | None:
    row = conn.execute("SELECT * FROM attention_items WHERE uid = ?", (str(uid).strip(),)).fetchone()
    return decode_row(row) if row else None


def find_by_source_ref(conn: sqlite3.Connection, source_system: str, source_ref: str) -> dict | None:
    src = _norm_source(source_system)
    ref = str(source_ref or "").strip()
    if not ref:
        return None
    row = conn.execute(
        "SELECT * FROM attention_items WHERE source_system = ? AND source_ref = ? ORDER BY created_at DESC LIMIT 1",
        (src, ref),
    ).fetchone()
    return decode_row(row) if row else None


def open_item(
    conn: sqlite3.Connection,
    *,
    title: str,
    kind: str = "question",
    subject_key: str = "",
    owner: str = "",
    source_system: str = "jolly",
    source_ref: str = "",
    priority: str = "normal",
    due_at: str = "",
    summary: str = "",
    payload: dict | str | None = None,
    uid: str = "",
    actor: str = "",
    allow_same_source_supersede: bool = False,
    upsert_same_ref: bool = True,
    created_at: str = "",
) -> dict:
    """Open a new attention item, auto-superseding prior open items with the
    same `subject_key` (subject to ownership guard).
    """
    clean_title = str(title or "").strip()[:240]
    if not clean_title:
        raise ValueError("title is required")
    clean_kind = _norm_kind(kind)
    clean_priority = _norm_priority(priority)
    clean_source = _norm_source(source_system)
    clean_owner = _norm_actor(owner) or clean_source
    clean_actor = _norm_actor(actor) or clean_owner
    clean_subject = str(subject_key or "").strip()[:200]
    clean_ref = str(source_ref or "").strip()[:400]
    clean_due = str(due_at or "").strip()[:40]
    clean_summary = str(summary or "").strip()[:8000]
    payload_str = _norm_json_obj(payload)
    ts = now_utc()
    c_at = str(created_at or "").strip() or ts

    # Idempotent upsert when exact uid or (source_system, source_ref) already exists.
    existing = None
    if uid:
        existing = conn.execute("SELECT * FROM attention_items WHERE uid = ?", (uid.strip(),)).fetchone()
    elif upsert_same_ref and clean_ref:
        existing = conn.execute(
            "SELECT * FROM attention_items WHERE source_system = ? AND source_ref = ? AND status = 'open' ORDER BY created_at DESC LIMIT 1",
            (clean_source, clean_ref),
        ).fetchone()

    if existing is not None:
        _assert_can_mutate(
            existing,
            actor=clean_actor,
            actor_source=clean_source,
            allow_same_source=True,
            action="update",
        )
        with conn:
            conn.execute(
                """UPDATE attention_items
                   SET kind = ?, subject_key = ?, priority = ?, due_at = ?, title = ?,
                       summary = ?, payload_json = ?, updated_at = ?
                   WHERE uid = ?""",
                (
                    clean_kind,
                    clean_subject or existing["subject_key"],
                    clean_priority,
                    clean_due,
                    clean_title,
                    clean_summary,
                    payload_str,
                    ts,
                    existing["uid"],
                ),
            )
            # Also auto-supersede any other open items sharing this subject_key.
            eff_subject = clean_subject or existing["subject_key"]
            superseded_uids = _supersede_open_by_subject(
                conn,
                eff_subject,
                new_uid=existing["uid"],
                actor=clean_actor,
                actor_source=clean_source,
                allow_same_source=allow_same_source_supersede or (clean_source != "jolly"),
                ts=ts,
            )
        out = get_item(conn, existing["uid"])
        out["created"] = False
        out["superseded"] = superseded_uids
        return out

    item_uid = str(uid or "").strip() or new_uid("att")
    with conn:
        superseded_uids = _supersede_open_by_subject(
            conn,
            clean_subject,
            new_uid=item_uid,
            actor=clean_actor,
            actor_source=clean_source,
            allow_same_source=allow_same_source_supersede or (clean_source != "jolly"),
            ts=ts,
        )
        conn.execute(
            """INSERT INTO attention_items (
                uid, kind, subject_key, status, owner, source_system, source_ref,
                priority, due_at, title, summary, payload_json, resolution_json,
                resolved_by, superseded_by, created_at, updated_at, resolved_at
            ) VALUES (?, ?, ?, 'open', ?, ?, ?, ?, ?, ?, ?, ?, '{}', '', '', ?, ?, '')""",
            (
                item_uid,
                clean_kind,
                clean_subject,
                clean_owner,
                clean_source,
                clean_ref,
                clean_priority,
                clean_due,
                clean_title,
                clean_summary,
                payload_str,
                c_at,
                ts,
            ),
        )
    out = get_item(conn, item_uid)
    out["created"] = True
    out["superseded"] = superseded_uids
    _maybe_notify_evaluation_push(conn, out)
    return out


def _maybe_notify_evaluation_push(conn: sqlite3.Connection, item: dict | None) -> None:
    if not item or not item.get("created"):
        return
    with contextlib.suppress(Exception):
        import apns
        if apns.is_evaluation_item(item):
            apns.notify_evaluation_item(conn, item)


def _supersede_open_by_subject(
    conn: sqlite3.Connection,
    subject_key: str,
    *,
    new_uid: str,
    actor: str,
    actor_source: str,
    allow_same_source: bool,
    ts: str,
) -> list[str]:
    if not subject_key:
        return []
    priors = conn.execute(
        "SELECT * FROM attention_items WHERE subject_key = ? AND status = 'open' AND uid != ?",
        (subject_key, new_uid),
    ).fetchall()
    if not priors:
        return []
    for p in priors:
        _assert_can_mutate(
            p,
            actor=actor,
            actor_source=actor_source,
            allow_same_source=allow_same_source,
            action="supersede",
        )
    superseded: list[str] = []
    for p in priors:
        res = {"reason": "superseded", "superseded_by": new_uid}
        conn.execute(
            """UPDATE attention_items
               SET status = 'superseded', superseded_by = ?, resolution_json = ?,
                   resolved_by = ?, resolved_at = ?, updated_at = ?
               WHERE uid = ?""",
            (new_uid, json.dumps(res), actor, ts, ts, p["uid"]),
        )
        superseded.append(str(p["uid"]))
    return superseded


def update_item(
    conn: sqlite3.Connection,
    uid: str,
    *,
    actor: str,
    actor_source: str | None = None,
    allow_same_source: bool = False,
    title: str | None = None,
    summary: str | None = None,
    priority: str | None = None,
    due_at: str | None = None,
    kind: str | None = None,
    payload: dict | str | None = None,
) -> dict:
    row = conn.execute("SELECT * FROM attention_items WHERE uid = ?", (str(uid).strip(),)).fetchone()
    if not row:
        raise KeyError(f"attention item {uid!r} not found")
    _assert_can_mutate(
        row,
        actor=actor,
        actor_source=actor_source,
        allow_same_source=allow_same_source,
        action="update",
    )
    next_title = str(title).strip()[:240] if title is not None else row["title"]
    if not next_title:
        raise ValueError("title cannot be empty")
    next_summary = str(summary).strip()[:8000] if summary is not None else row["summary"]
    next_priority = _norm_priority(priority) if priority is not None else row["priority"]
    next_due = str(due_at).strip()[:40] if due_at is not None else row["due_at"]
    next_kind = _norm_kind(kind) if kind is not None else row["kind"]
    next_payload = _norm_json_obj(payload) if payload is not None else row["payload_json"]
    ts = now_utc()
    with conn:
        conn.execute(
            """UPDATE attention_items
               SET kind = ?, priority = ?, due_at = ?, title = ?, summary = ?,
                   payload_json = ?, updated_at = ?
               WHERE uid = ?""",
            (next_kind, next_priority, next_due, next_title, next_summary, next_payload, ts, row["uid"]),
        )
    return get_item(conn, row["uid"])


def withdraw_item(
    conn: sqlite3.Connection,
    uid: str,
    *,
    actor: str,
    reason: str = "",
    actor_source: str | None = None,
    allow_same_source: bool = False,
) -> dict:
    row = conn.execute("SELECT * FROM attention_items WHERE uid = ?", (str(uid).strip(),)).fetchone()
    if not row:
        raise KeyError(f"attention item {uid!r} not found")
    _assert_can_mutate(
        row,
        actor=actor,
        actor_source=actor_source,
        allow_same_source=allow_same_source,
        action="withdraw",
    )
    if (is_human_actor(actor) or actor == "continuo.fm") and linked_post_id(row) in waited_on(conn):
        mark_item_read(conn, decode_row(row), source="board")  # Driving Mode does not read it out again
        return get_item(conn, row["uid"])
    ts = now_utc()
    res = {"reason": str(reason or "withdrawn").strip()[:500]}
    with conn:
        conn.execute(
            """UPDATE attention_items
               SET status = 'withdrawn', resolution_json = ?, resolved_by = ?,
                   resolved_at = ?, updated_at = ?
               WHERE uid = ?""",
            (json.dumps(res, ensure_ascii=False), _norm_actor(actor) or row["owner"], ts, ts, row["uid"]),
        )
    out = get_item(conn, row["uid"])
    if is_human_actor(actor):
        mark_item_read(conn, out, source="board")
    return out


def resolve_item(
    conn: sqlite3.Connection,
    uid: str,
    *,
    actor: str = USER,
    answer: str = "",
    choice: str = "",
    resolution: dict | None = None,
    status: str = "answered",
    actor_source: str | None = None,
    allow_same_source: bool = False,
) -> dict:
    row = conn.execute("SELECT * FROM attention_items WHERE uid = ?", (str(uid).strip(),)).fetchone()
    if not row:
        raise KeyError(f"attention item {uid!r} not found")
    clean_status = _norm_status(status)
    if clean_status == "open":
        raise ValueError("resolve_item cannot set status to 'open'")
    _assert_can_mutate(
        row,
        actor=actor,
        actor_source=actor_source,
        allow_same_source=allow_same_source,
        action="resolve",
    )
    res_obj = dict(resolution) if isinstance(resolution, dict) else {}
    if answer:
        res_obj.setdefault("answer", str(answer).strip()[:4000])
    if choice:
        res_obj.setdefault("choice", str(choice).strip()[:200])
    ts = now_utc()
    with conn:
        conn.execute(
            """UPDATE attention_items
               SET status = ?, resolution_json = ?, resolved_by = ?,
                   resolved_at = ?, updated_at = ?
               WHERE uid = ?""",
            (
                clean_status,
                json.dumps(res_obj, ensure_ascii=False),
                _norm_actor(actor) or USER,
                ts,
                ts,
                row["uid"],
            ),
        )
    out = get_item(conn, row["uid"])
    if is_human_actor(actor):
        mark_item_read(conn, out, source="board")
    return out


def list_items(
    conn: sqlite3.Connection,
    *,
    status: str | None = "open",
    kind: str | None = None,
    source_system: str | None = None,
    owner: str | None = None,
    subject_key: str | None = None,
    limit: int = 200,
    include_fyi: bool = False,
    exclude_read: bool = False,
) -> list[dict]:
    settled = settle_questions(conn) if not status or status == "open" else set()
    clauses: list[str] = []
    params: list = []
    if status and status != "all":
        clauses.append("status = ?")
        params.append(_norm_status(status))
    if kind:
        clauses.append("kind = ?")
        params.append(_norm_kind(kind))
    if source_system:
        clauses.append("source_system = ?")
        params.append(_norm_source(source_system))
    if owner:
        clauses.append("LOWER(owner) = LOWER(?)")
        params.append(_norm_actor(owner))
    if subject_key:
        clauses.append("subject_key = ?")
        params.append(str(subject_key).strip())
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    sql = f"""
        SELECT * FROM attention_items
        {where}
        ORDER BY
            CASE status WHEN 'open' THEN 0 ELSE 1 END ASC,
            CASE priority WHEN 'urgent' THEN 0 WHEN 'normal' THEN 1 ELSE 2 END ASC,
            CASE WHEN due_at != '' THEN 0 ELSE 1 END ASC,
            due_at ASC,
            updated_at DESC
        LIMIT ?
    """
    params.append(max(1, min(int(limit), 1000)))
    items = [decode_row(r) for r in conn.execute(sql, params).fetchall()]
    if status == "open" and not source_system:
        continuo_by_post: dict[int, dict] = {}
        for it in items:
            if it.get("source_system") == "continuo.fm":
                pid = linked_post_id(it)
                if pid > 0 and pid not in continuo_by_post:
                    continuo_by_post[pid] = it
        if continuo_by_post:
            jolly_by_post: dict[int, dict] = {}
            for it in items:
                if it.get("source_system") == "jolly":
                    pid = linked_post_id(it)
                    if pid in continuo_by_post and pid not in jolly_by_post:
                        jolly_by_post[pid] = it
            deduped: list[dict] = []
            for it in items:
                if it.get("source_system") == "jolly":
                    pid = linked_post_id(it)
                    if pid in continuo_by_post:
                        continue
                elif it.get("source_system") == "continuo.fm":
                    pid = linked_post_id(it)
                    if pid > 0:
                        pl = dict(it.get("payload") or {})
                        pl.setdefault("post_id", pid)
                        j_it = jolly_by_post.get(pid)
                        if j_it and isinstance(j_it.get("payload"), dict):
                            for k in ("thread_id", "channel", "blind", "ab", "blind_key"):
                                if j_it["payload"].get(k) and not pl.get(k):
                                    pl[k] = j_it["payload"][k]
                        it["payload"] = pl
                deduped.append(it)
            items = deduped
    # Enrich jolly post summaries with full post body (older rows were capped at 400 chars, #7798).
    _enrich_jolly_full_bodies(conn, items)
    if not status or status == "open":
        items = _filter_superseded_mix_sentinels(conn, items)
        items = [it for it in items if it["uid"] not in settled]
        if exclude_read:
            items = _filter_read_jolly_items(conn, items)
    if include_fyi and (not status or status == "open") and (not source_system or _norm_source(source_system) == "jolly") and not kind and not subject_key:
        fyi_items = _list_unread_fyi_replies(conn, existing_items=items, owner=owner, limit=50)
        if fyi_items:
            items = items + fyi_items
    return items


# ---- Shared server-side read state (board.html <-> Driving Mode, Order #302)

FOR_YOU_SCOPE = "For you"


def get_read_state(conn: sqlite3.Connection) -> dict:
    """Return Ben's canonical server-side read watermarks and individually read item keys."""
    watermarks: dict[str, int] = {}
    with contextlib.suppress(sqlite3.OperationalError):
        for r in conn.execute("SELECT scope, last_read_id FROM read_watermarks"):
            watermarks[str(r["scope"])] = int(r["last_read_id"] or 0)
    items: list[str] = []
    with contextlib.suppress(sqlite3.OperationalError):
        for r in conn.execute("SELECT item_key FROM read_items ORDER BY read_at DESC LIMIT 2000"):
            items.append(str(r["item_key"]))
    return {"watermarks": watermarks, "items": items}


def update_read_state(
    conn: sqlite3.Connection,
    *,
    watermarks: dict[str, int] | None = None,
    item_keys: list[str] | None = None,
    source: str = "web",
) -> dict:
    """Monotonically advance Ben's read watermarks and/or record individually read items."""
    ensure_attention_schema(conn)
    ts = now_utc()
    clean_src = str(source or "web").strip()[:40]
    with conn:
        if isinstance(watermarks, dict):
            for raw_scope, raw_id in watermarks.items():
                scope = str(raw_scope or "").strip()[:120]
                if not scope or isinstance(raw_id, bool):
                    continue
                try:
                    val = int(raw_id)
                except (TypeError, ValueError):
                    continue
                if val <= 0:
                    continue
                conn.execute(
                    """INSERT INTO read_watermarks (scope, last_read_id, updated_at)
                       VALUES (?, ?, ?)
                       ON CONFLICT(scope) DO UPDATE SET
                           last_read_id = MAX(read_watermarks.last_read_id, excluded.last_read_id),
                           updated_at = CASE WHEN excluded.last_read_id > read_watermarks.last_read_id
                                             THEN excluded.updated_at ELSE read_watermarks.updated_at END""",
                    (scope, val, ts),
                )
                if scope == FOR_YOU_SCOPE:
                    with contextlib.suppress(sqlite3.OperationalError):
                        conn.execute(
                            """INSERT INTO read_cursors (handle, last_seen_id, updated_at)
                               VALUES (?, ?, ?)
                               ON CONFLICT(handle) DO UPDATE SET
                                   last_seen_id = MAX(read_cursors.last_seen_id, excluded.last_seen_id),
                                   updated_at = excluded.updated_at""",
                            (USER, val, ts),
                        )
        if item_keys:
            for raw_key in item_keys:
                key = str(raw_key or "").strip()[:200]
                if not key:
                    continue
                conn.execute(
                    "INSERT OR IGNORE INTO read_items (item_key, read_at, source) VALUES (?, ?, ?)",
                    (key, ts, clean_src),
                )
                m_post = re.fullmatch(r"(?:fyi-post-|post:)(\d+)", key)
                if m_post:
                    pid = int(m_post.group(1))
                    conn.execute(
                        "INSERT OR IGNORE INTO read_items (item_key, read_at, source) VALUES (?, ?, ?)",
                        (f"post:{pid}", ts, clean_src),
                    )
                    conn.execute(
                        "INSERT OR IGNORE INTO read_items (item_key, read_at, source) VALUES (?, ?, ?)",
                        (f"fyi-post-{pid}", ts, clean_src),
                    )
    return get_read_state(conn)


def mark_item_read(conn: sqlite3.Connection, item_or_uid: dict | str | None, *, source: str = "continuo") -> None:
    if not item_or_uid:
        return
    keys: list[str] = []
    if isinstance(item_or_uid, str):
        keys.append(item_or_uid.strip())
    elif isinstance(item_or_uid, dict):
        uid = str(item_or_uid.get("uid") or "").strip()
        if uid:
            keys.append(uid)
        pid = linked_post_id(item_or_uid)
        if pid > 0:
            keys.append(f"post:{pid}")
            keys.append(f"fyi-post-{pid}")
    if keys:
        with contextlib.suppress(sqlite3.OperationalError):
            update_read_state(conn, item_keys=keys, source=source)


def _load_read_filter(conn: sqlite3.Connection) -> tuple[dict[str, int], set[str]]:
    watermarks: dict[str, int] = {}
    read_keys: set[str] = set()
    with contextlib.suppress(sqlite3.OperationalError):
        for r in conn.execute("SELECT scope, last_read_id FROM read_watermarks"):
            watermarks[str(r["scope"])] = int(r["last_read_id"] or 0)
    with contextlib.suppress(sqlite3.OperationalError):
        for r in conn.execute("SELECT item_key FROM read_items"):
            read_keys.add(str(r["item_key"]))
    return watermarks, read_keys


def _is_post_marked_read(
    pid: int,
    arrived: int,
    channel: str,
    uid: str,
    watermarks: dict[str, int],
    read_keys: set[str],
) -> bool:
    if uid and uid in read_keys:
        return True
    if pid > 0 and (f"post:{pid}" in read_keys or f"fyi-post-{pid}" in read_keys):
        return True
    pos = arrived if arrived > 0 else pid
    if pos <= 0:
        return False
    seen = max(watermarks.get(FOR_YOU_SCOPE, 0), watermarks.get(channel, 0))
    return seen > 0 and pos <= seen


def _filter_read_jolly_items(conn: sqlite3.Connection, items: list[dict]) -> list[dict]:
    """Suppress non-audio `jolly` items that Ben has already read on `board.html` or
    heard in Driving Mode so upgrading/reinstalling never replays old read messages (#302)."""
    watermarks, read_keys = _load_read_filter(conn)
    if not watermarks and not read_keys:
        return items
    jolly_pids = [linked_post_id(it) for it in items if it.get("source_system") == "jolly" and linked_post_id(it) > 0]
    post_meta: dict[int, tuple[int, str]] = {}
    if jolly_pids:
        with contextlib.suppress(sqlite3.OperationalError):
            ph = ",".join("?" for _ in jolly_pids)
            for r in conn.execute(
                f"SELECT id, COALESCE(NULLIF(arrived, 0), id) AS pos, channel FROM posts WHERE id IN ({ph})",
                jolly_pids,
            ).fetchall():
                post_meta[int(r["id"])] = (int(r["pos"]), str(r["channel"] or ""))
    kept: list[dict] = []
    for it in items:
        if it.get("source_system") != "jolly":
            kept.append(it)
            continue
        # Audio/mix reviews stay open until explicitly evaluated or dismissed.
        if it.get("kind") in ("audio_review", "share_review", "mix_sentinel") or bool((it.get("payload") or {}).get("has_audio")):
            kept.append(it)
            continue
        uid = str(it.get("uid") or "")
        pid = linked_post_id(it)
        arrived, channel = post_meta.get(pid, (pid, str((it.get("payload") or {}).get("channel") or "")))
        if _is_post_marked_read(pid, arrived, channel, uid, watermarks, read_keys):
            continue
        kept.append(it)
    return kept


def export_read_state_rows(conn: sqlite3.Connection) -> list[dict]:
    out: list[dict] = []
    with contextlib.suppress(sqlite3.OperationalError):
        for r in conn.execute("SELECT scope, last_read_id, updated_at FROM read_watermarks"):
            out.append({
                "kind": "read_watermark",
                "scope": str(r["scope"]),
                "last_read_id": int(r["last_read_id"] or 0),
                "updated_at": str(r["updated_at"] or ""),
            })
        for r in conn.execute("SELECT item_key, read_at, source FROM read_items ORDER BY read_at DESC LIMIT 2000"):
            out.append({
                "kind": "read_item",
                "item_key": str(r["item_key"]),
                "read_at": str(r["read_at"] or ""),
                "source": str(r["source"] or ""),
            })
    return out


def import_read_state_rows(conn: sqlite3.Connection, watermarks_in: list[dict], items_in: list[dict]) -> None:
    ensure_attention_schema(conn)
    for rec in watermarks_in:
        scope = str(rec.get("scope") or "").strip()[:120]
        val = int(rec.get("last_read_id") or 0)
        ts = str(rec.get("updated_at") or now_utc())
        if scope and val > 0:
            conn.execute(
                """INSERT INTO read_watermarks (scope, last_read_id, updated_at) VALUES (?, ?, ?)
                   ON CONFLICT(scope) DO UPDATE SET
                       last_read_id = MAX(read_watermarks.last_read_id, excluded.last_read_id),
                       updated_at = CASE WHEN excluded.last_read_id > read_watermarks.last_read_id
                                         THEN excluded.updated_at ELSE read_watermarks.updated_at END""",
                (scope, val, ts),
            )
    for rec in items_in:
        key = str(rec.get("item_key") or "").strip()[:200]
        ts = str(rec.get("read_at") or now_utc())
        src = str(rec.get("source") or "")[:40]
        if key:
            conn.execute(
                "INSERT OR IGNORE INTO read_items (item_key, read_at, source) VALUES (?, ?, ?)",
                (key, ts, src),
            )


def _sentinel_key_from_item(it: dict) -> tuple[str, str]:
    """Extract canonical (project_slug, mix_key) from a mix_sentinel attention item."""
    subj = str(it.get("subject_key") or "").strip()
    if subj.startswith("sentinel:"):
        parts = subj.split(":", 2)
        if len(parts) == 3 and parts[1] and parts[2]:
            return (parts[1].strip().lower(), parts[2].strip().lower())
    pl = it.get("payload") if isinstance(it.get("payload"), dict) else {}
    slug = str(pl.get("project_slug") or pl.get("project") or "").strip().lower()
    mkey = str(pl.get("mix_key") or "").strip().lower()
    if slug and mkey:
        return (slug, mkey)
    if subj.startswith("mix-ci:"):
        slug = subj.split(":", 1)[1].strip().lower()
        if slug:
            return (slug, "")
    return ("", "")


def reconcile_superseded_sentinels(
    conn: sqlite3.Connection,
    *,
    project_slug: str | None = None,
    persist: bool = True,
) -> dict[str, str]:
    """Auto-dismiss open `mix_sentinel` attention items that are already approved,
    failed/pruned, superseded by a newer Mix CI run, or duplicated for the same
    `(project_slug, mix_key)` (#8440). Returns `{uid: new_status}` for dismissed items."""
    dismissed: dict[str, str] = {}
    try:
        rows = conn.execute(
            """SELECT * FROM attention_items
               WHERE status = 'open'
                 AND (kind = 'mix_sentinel' OR subject_key LIKE 'sentinel:%' OR subject_key LIKE 'mix-ci:%')
               ORDER BY updated_at DESC, created_at DESC, uid DESC"""
        ).fetchall()
    except sqlite3.OperationalError:
        return dismissed
    if not rows:
        return dismissed

    sentinels_by_key: dict[tuple[str, str], dict] = {}
    sentinels_by_slug: dict[str, list[dict]] = {}
    try:
        for sr in conn.execute(
            "SELECT project_slug, mix_key, status, approved_at, run_uid, audio_sha256, updated_at FROM ci_mix_sentinels"
        ).fetchall():
            sd = dict(sr)
            sk = (str(sd.get("project_slug") or "").strip().lower(), str(sd.get("mix_key") or "").strip().lower())
            sentinels_by_key[sk] = sd
            sentinels_by_slug.setdefault(sk[0], []).append(sd)
    except sqlite3.OperationalError:
        pass

    target_slug = str(project_slug or "").strip().lower()
    ts = now_utc()
    seen_canonical: dict[tuple[str, str], str] = {}
    updates: list[tuple[str, str, str, str, str]] = []

    for r in rows:
        it = decode_row(r)
        uid = str(it.get("uid") or "")
        slug, mkey = _sentinel_key_from_item(it)
        if not slug:
            continue
        if target_slug and slug != target_slug:
            continue
        pl = it.get("payload") if isinstance(it.get("payload"), dict) else {}
        item_run = str(pl.get("run_uid") or "").strip()
        item_sha = str(pl.get("audio_sha256") or "").strip()

        new_status = ""
        sup_by = ""
        reason = ""

        # 1. Deduplicate multiple open items for the exact same sentinel key (keep newest).
        canon = (slug, mkey)
        if canon in seen_canonical:
            new_status = "superseded"
            sup_by = seen_canonical[canon]
            reason = f"superseded by newer sentinel item {sup_by}"
        else:
            srow = sentinels_by_key.get(canon) if mkey else None
            if srow is None and not mkey:
                slist = sentinels_by_slug.get(slug) or []
                if len(slist) == 1:
                    srow = slist[0]
            if srow is not None:
                s_status = str(srow.get("status") or "").strip().lower()
                s_approved = str(srow.get("approved_at") or "").strip()
                s_run = str(srow.get("run_uid") or "").strip()
                s_sha = str(srow.get("audio_sha256") or "").strip()
                if s_approved:
                    new_status = "answered"
                    reason = "sentinel approved"
                elif s_status in ("fail", "pruned"):
                    new_status = "superseded"
                    reason = f"sentinel {s_status}"
                elif item_run and s_run and item_run != s_run:
                    new_status = "superseded"
                    reason = f"superseded by Mix CI run {s_run}"
                elif item_sha and s_sha and item_sha != s_sha:
                    new_status = "superseded"
                    reason = "superseded by newer sentinel render"
            if not new_status:
                seen_canonical[canon] = uid

        if new_status:
            dismissed[uid] = new_status
            updates.append((
                new_status,
                sup_by,
                json.dumps({"reason": reason, **({"superseded_by": sup_by} if sup_by else {})}, ensure_ascii=False),
                ts,
                uid,
            ))

    if updates and persist:
        with contextlib.suppress(sqlite3.OperationalError):
            with conn:
                for st, sup_by, res_json, now_s, uid in updates:
                    conn.execute(
                        """UPDATE attention_items
                           SET status = ?, superseded_by = ?, resolution_json = ?,
                               resolved_by = 'mix-ci', resolved_at = ?, updated_at = ?
                           WHERE uid = ? AND status = 'open'""",
                        (st, sup_by, res_json, now_s, now_s, uid),
                    )
    return dismissed


def _filter_superseded_mix_sentinels(conn: sqlite3.Connection, items: list[dict]) -> list[dict]:
    """Ensure superseded/approved/failed Mix CI sentinels never linger in open lists (#8440)."""
    has_sentinel = any(
        it.get("kind") == "mix_sentinel"
        or str(it.get("subject_key") or "").startswith(("sentinel:", "mix-ci:"))
        for it in items
    )
    if not has_sentinel:
        return items
    dismissed = reconcile_superseded_sentinels(conn, persist=True)
    if not dismissed:
        return items
    return [it for it in items if str(it.get("uid") or "") not in dismissed]


_LISTENING_KINDS = ("audio_review", "share_review", "mix_sentinel")


def _is_listening(item: dict) -> bool:
    """Something to hear or look at. Several often share one thread, so a later post never replaces one."""
    return item.get("kind") in _LISTENING_KINDS or bool((item.get("payload") or {}).get("has_audio"))


def waited_on(conn: sqlite3.Connection) -> set[int]:
    """The posts that ask Ben what an unfinished order waits for. Only his answer or a newer ask closes one."""
    with contextlib.suppress(sqlite3.OperationalError):
        rows = conn.execute(f"SELECT after_ids FROM orders WHERE after_ids LIKE '%ben:%' AND status IN ({','.join('?' * len(order_waits.ACTIVE))})", order_waits.ACTIVE)
        return {int(str(i).partition(":")[2]) for r in rows for i in order_waits.ids_of(r) if order_waits.is_ben(i) and ":" in str(i)}
    return set()


_MONTH = r"(?:jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*"
_DAY = r"(?:mon|tue|tues|wed|thu|thur|thurs|fri|sat|sun)(?:day|nesday|rsday|urday|sday)?"
# What changes in a reminder that is sent again: when, how long, how much.
_SUBJECT_NOISE_RE = re.compile(
    rf"""\([^)]*\)?
    | \b{_MONTH}\s+\d{{1,2}}\b | \b\d{{1,2}}\s+{_MONTH}\b | \b{_DAY}\b | \b{_MONTH}\b
    | \b\d+\s*-?\s*(?:days?|hours?|h|min|minutes?|weeks?)\b | \b(?:today|tomorrow|yesterday|tonight)\b
    | [+-]?(?:\b(?:usd|eur|gbp)|[$\u20ac\u00a3])\s*[\d.,]*\d""",
    re.I | re.X,
)
_SUBJECT_STOP = frozenset("the and are was were for from with that this your you our due left now not has have had will can its into out per".split())


def _subject_of(title: str) -> tuple[frozenset[str], tuple[str, ...]]:
    """The words and the numbers that say what a question is about."""
    text = _SUBJECT_NOISE_RE.sub(" ", str(title or "").lower())
    words = frozenset(w for w in re.findall(r"[^\W\d_]+", text) if len(w) > 2 and w not in _SUBJECT_STOP)
    return words, tuple(sorted(re.findall(r"\d+", text)))


def same_subject(a: str, b: str) -> bool:
    """Do two titles ask the same thing? Other numbers make another question: track 3 is not track 4."""
    (wa, na), (wb, nb) = _subject_of(a), _subject_of(b)
    return min(len(wa), len(wb)) >= 3 and na == nb and len(wa & wb) >= 0.75 * len(wa | wb)


def settle_questions(conn: sqlite3.Connection) -> set[str]:
    """Close for good every board question that is over, and return the uids that are not to be shown.

    Over means: Ben answered it, its author wrote again in the thread (#8014, #8016) or asked the same again
    elsewhere, or it asked nothing and is a day old. A younger one that asks nothing is only hidden: its
    attachments may not be on this computer yet."""
    try:
        rows = conn.execute("SELECT * FROM attention_items WHERE status = 'open' AND source_system = 'jolly'").fetchall()
        items = {pid: it for it in map(decode_row, rows) if (pid := linked_post_id(it)) > 0}
        if not items:
            return set()
        marks = ",".join("?" * len(items))
        posts = {int(r["id"]): r for r in conn.execute(f"SELECT *, COALESCE(thread_id, id) AS tid FROM posts WHERE id IN ({marks})", list(items))}
        later: dict[int, list[sqlite3.Row]] = {}
        for r in conn.execute(
            f"""SELECT *, COALESCE(thread_id, id) AS tid FROM posts
                WHERE COALESCE(thread_id, id) IN (SELECT COALESCE(thread_id, id) FROM posts WHERE id IN ({marks}))
                  AND status != 'archived' AND ',' || COALESCE(tags, '') || ',' NOT LIKE '%,withdrawn,%' ORDER BY id""", list(items)):
            later.setdefault(int(r["tid"]), []).append(r)
        held = waited_on(conn)
        day_old = (datetime.now(timezone.utc) - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
        over: dict[str, tuple[str, str, str]] = {}
        hidden: set[str] = set()
        for pid, it in items.items():
            post, uid = posts.get(pid), str(it["uid"])
            if post is None:
                continue
            after = [r for r in later.get(int(post["tid"]), []) if int(r["id"]) > pid]
            his = [r for r in after if r["author"].lower() == USER]
            own = [r for r in after if r["author"].lower() == post["author"].lower()]
            firm = pid in held
            if firm or (it["payload"] or {}).get("blind"):
                answer = next((r for r in his if (q := question_answered_by(conn, r)) and int(q["id"]) == pid), None)
                if answer:
                    over[uid] = ("answered", "", f"{NAME} answered in #{answer['id']}")
                    continue
                own = [r for r in own if _post_asks_ben(conn, r)]
            elif his and not _is_listening(it):
                over[uid] = ("answered", "", f"{NAME} wrote in the thread in #{his[-1]['id']}")
                continue
            if _is_listening(it):
                newer = None
            elif own:
                newer = own[-1]["id"]
            else:
                newer = max((n for n, other in items.items() if n > pid and other["owner"].lower() == it["owner"].lower()
                             and not _is_listening(other) and same_subject(it["title"], other["title"])), default=None)
            if newer:
                by = items[newer]["uid"] if newer in items else f"fyi-post-{newer}"
                over[uid] = ("superseded", by, f"#{newer} replaces it")
            elif not firm and not (it["payload"] or {}).get("has_audio") and str(it["source_ref"]).startswith("post:") and not post_needs_answer(conn, post):
                if str(it["created_at"]) < day_old:
                    over[uid] = ("expired", "", "asks nothing")
                else:
                    hidden.add(uid)
    except sqlite3.OperationalError:
        return set()
    if over:
        _close(conn, over)
    return hidden | set(over)


def _close(conn: sqlite3.Connection, over: dict[str, tuple[str, str, str]]) -> None:
    """Write {uid: (status, superseded_by, reason)}. A read-only connection leaves the writing to the next caller."""
    ts = now_utc()
    with contextlib.suppress(sqlite3.OperationalError), conn:
        conn.executemany(
            """UPDATE attention_items SET status = ?, superseded_by = ?, resolution_json = ?, resolved_by = 'board', resolved_at = ?, updated_at = ?
               WHERE uid = ? AND status = 'open'""",
            [(status, by, json.dumps({"reason": why, **({"superseded_by": by} if by else {})}, ensure_ascii=False), ts, ts, uid)
             for uid, (status, by, why) in over.items()],
        )


def close_for_order(conn: sqlite3.Connection, order: sqlite3.Row | dict) -> None:
    """ORDER, as it was while it ran, is delivered or cancelled: the questions asked for it are over."""
    worker, sid = str(order["worker"] or "").strip(), str(order["worker_session_id"] or "").strip()
    busy = worker and conn.execute(f"SELECT 1 FROM orders WHERE worker = ? AND id != ? AND status IN ({','.join('?' * len(order_waits.ACTIVE))})",
                                   (worker, order["id"], *order_waits.ACTIVE)).fetchone()
    mine = {int(str(i).partition(":")[2]) for i in order_waits.ids_of(order) if order_waits.is_ben(i) and ":" in str(i)}
    began = str(order["started_at"] or order["created_at"] or "")
    held, over = waited_on(conn), {}
    for it in map(decode_row, conn.execute("SELECT * FROM attention_items WHERE status = 'open' AND source_system = 'jolly'").fetchall()):
        pid = linked_post_id(it)
        post = conn.execute("SELECT author, session_id, created_at FROM posts WHERE id = ?", (pid,)).fetchone() if pid else None
        if not post or pid in held:
            continue
        asked_for_it = (worker and not busy and not _is_listening(it) and post["created_at"] >= began
                        and (post["author"] == worker or (sid and post["session_id"] == sid)))
        if pid in mine or asked_for_it:
            over[str(it["uid"])] = ("expired", "", f"order #{order['id']} is finished")
    if over:
        _close(conn, over)


def _enrich_jolly_full_bodies(conn: sqlite3.Connection, items: list[dict]) -> None:
    pids: list[int] = []
    for it in items:
        if it.get("source_system") == "jolly":
            pid = linked_post_id(it)
            if pid > 0:
                pids.append(pid)
    if not pids:
        return
    try:
        placeholders = ",".join("?" for _ in pids)
        rows = conn.execute(f"SELECT id, body FROM posts WHERE id IN ({placeholders})", pids).fetchall()
    except sqlite3.OperationalError:
        return
    body_by_id = {int(r["id"]): _clean_post_summary(r) for r in rows}
    for it in items:
        if it.get("source_system") != "jolly":
            continue
        pid = linked_post_id(it)
        full = body_by_id.get(pid)
        if full and len(full) > len(str(it.get("summary") or "")):
            it["summary"] = full


def _list_unread_fyi_replies(
    conn: sqlite3.Connection,
    *,
    existing_items: list[dict],
    owner: str | None = None,
    limit: int = 50,
    lookback_hours: int = 24,
) -> list[dict]:
    """Return recent non-Ben replies addressed to Ben or posted in Ben's threads
    that did not enter `attention_items` (e.g. `--no-reply` / `fyi` replies, #7788)."""
    from datetime import timedelta

    cutoff = (datetime.now(timezone.utc) - timedelta(hours=lookback_hours)).strftime("%Y-%m-%dT%H:%M:%SZ")
    try:
        ben_threads = {
            int(r[0])
            for r in conn.execute(
                "SELECT DISTINCT COALESCE(thread_id, id) FROM posts WHERE LOWER(author) = ?",
                (USER,),
            ).fetchall()
            if r[0] is not None
        }
        tracked_refs = {
            str(r[0])
            for r in conn.execute(
                "SELECT source_ref FROM attention_items WHERE source_ref LIKE 'post:%'"
            ).fetchall()
            if r[0]
        }
        tracked_uids = {
            str(r[0])
            for r in conn.execute(
                "SELECT uid FROM attention_items WHERE uid LIKE 'fyi-post-%'"
            ).fetchall()
            if r[0]
        }
        rows = conn.execute(
            """SELECT * FROM posts
               WHERE status = 'open'
                 AND LOWER(author) != ?
                 AND created_at >= ?
               ORDER BY id ASC""",
            (USER, cutoff),
        ).fetchall()
    except sqlite3.OperationalError:
        return []

    seen_pids = {linked_post_id(it) for it in existing_items if linked_post_id(it) > 0}
    owner_filter = _norm_actor(owner).lower() if owner else ""

    # Preload Ben's latest post id per thread so replies Ben already answered aren't re-read.
    latest_ben_by_thread: dict[int, int] = {}
    with contextlib.suppress(sqlite3.OperationalError):
        for r in conn.execute(
            "SELECT COALESCE(thread_id, id) AS tid, MAX(id) AS max_id FROM posts WHERE LOWER(author) = ? GROUP BY COALESCE(thread_id, id)",
            (USER,),
        ).fetchall():
            if r["tid"] is not None and r["max_id"] is not None:
                latest_ben_by_thread[int(r["tid"])] = int(r["max_id"])

    watermarks, read_keys = _load_read_filter(conn)

    out: list[dict] = []
    for r in rows:
        pid = int(r["id"])
        tid = int(r["thread_id"] or pid)
        uid = f"fyi-post-{pid}"
        if pid in seen_pids or f"post:{pid}" in tracked_refs or uid in tracked_uids:
            continue
        if latest_ben_by_thread.get(tid, 0) > pid:
            continue
        arrived = int(r["arrived"] or 0) if "arrived" in r.keys() else pid
        channel = str(r["channel"] or "")
        if _is_post_marked_read(pid, arrived, channel, uid, watermarks, read_keys):
            continue
        author = str(r["author"] or "").strip()
        if owner_filter and author.lower() != owner_filter:
            continue
        tags = {t.strip().lower() for t in str(r["tags"] or "").split(",") if t.strip()}
        if tags & {"withdrawn", "chat", "forward"}:
            continue
        to_set = {x.strip().lower() for x in str(r["to_agent"] or "").split(",") if x.strip()}
        addresses_ben = (USER in to_set) or (not to_set and tid in ben_threads)
        if not addresses_ben:
            continue
        has_att = conn.execute(
            "SELECT 1 FROM attachments WHERE post_id = ? LIMIT 1",
            (pid,),
        ).fetchone() is not None
        if has_att:
            # Skip audio attachments already managed by continuo.fm review items.
            att_rows = conn.execute("SELECT files_json FROM attachments WHERE post_id = ?", (pid,)).fetchall()
            has_audio = False
            for ar in att_rows:
                for f in (json.loads(ar["files_json"] or "[]") if ar["files_json"] else []):
                    name = str(f.get("name") or "").lower()
                    if f.get("kind") == "audio" or Path(name).suffix in AUDIO_EXTS:
                        has_audio = True
                        break
            if has_audio:
                continue
        summary = _clean_post_summary(r)
        if not summary:
            continue
        payload = {
            "post_id": pid,
            "thread_id": tid,
            "channel": str(r["channel"] or ""),
            "tags": sorted(tags),
            "has_audio": False,
            "fyi": True,
        }
        out.append({
            "uid": uid,
            "kind": "question",
            "subject_key": f"fyi:post:{pid}",
            "status": "open",
            "owner": author,
            "source_system": "jolly",
            "source_ref": f"post:{pid}",
            "priority": "normal",
            "due_at": "",
            "title": _clean_post_title(r, conn=conn),
            "summary": summary,
            "payload_json": json.dumps(payload, ensure_ascii=False),
            "payload": payload,
            "resolution_json": "{}",
            "resolution": {},
            "resolved_by": "",
            "superseded_by": "",
            "created_at": str(r["created_at"] or ""),
            "updated_at": str(r["updated_at"] or r["created_at"] or ""),
            "resolved_at": "",
        })
        if len(out) >= limit * 2:
            break
    # Keep only the latest unread FYI reply per (thread_id, author) so older thread activity
    # never replays behind a newer update (#8014, #8016).
    latest_by_thread_author: dict[tuple[int, str], dict] = {}
    for item in out:
        pl = item.get("payload") or {}
        key = (int(pl.get("thread_id") or 0), str(item.get("owner") or "").lower())
        latest_by_thread_author[key] = item
    return list(latest_by_thread_author.values())[:limit]


def materialize_fyi_item(conn: sqlite3.Connection, uid: str) -> dict | None:
    """Materialize a synthetic `fyi-post-<id>` item into `attention_items` so
    `/resolve` and `/dismiss` persist cleanly and never replay the same FYI post."""
    m = re.fullmatch(r"fyi-post-(\d+)", str(uid or "").strip())
    if not m:
        return None
    existing = get_item(conn, uid)
    if existing:
        return existing
    pid = int(m.group(1))
    row = conn.execute("SELECT * FROM posts WHERE id = ?", (pid,)).fetchone()
    if not row:
        return None
    tid = int(row["thread_id"] or pid)
    tags = {t.strip().lower() for t in str(row["tags"] or "").split(",") if t.strip()}
    payload = {
        "post_id": pid,
        "thread_id": tid,
        "channel": str(row["channel"] or ""),
        "tags": sorted(tags),
        "has_audio": False,
        "fyi": True,
    }
    return open_item(
        conn,
        uid=uid,
        title=_clean_post_title(row, conn=conn),
        kind="question",
        subject_key=f"fyi:post:{pid}",
        owner=str(row["author"] or "jolly"),
        source_system="jolly",
        source_ref=f"post:{pid}",
        priority="normal",
        summary=_clean_post_summary(row),
        payload=payload,
        actor=USER,
        upsert_same_ref=False,
        created_at=str(row["created_at"] or ""),
    )


def _age_label(iso_ts: str) -> str:
    if not iso_ts:
        return ""
    try:
        dt = datetime.fromisoformat(iso_ts.replace("Z", "+00:00"))
        delta = max(0, int((datetime.now(timezone.utc) - dt).total_seconds()))
    except ValueError:
        return ""
    if delta < 60:
        return "just now"
    if delta < 3600:
        return f"{delta // 60}m"
    if delta < 86400:
        return f"{delta // 3600}h"
    return f"{delta // 86400}d"


def format_plate(conn: sqlite3.Connection, *, compact: bool = False, limit: int = 30) -> str:
    items = list_items(conn, status="open")[:limit]
    if not items:
        return f"On {NAME}'s plate: nothing open right now."
    by_src: dict[str, int] = {}
    for it in items:
        by_src[it["source_system"]] = by_src.get(it["source_system"], 0) + 1
    src_summary = ", ".join(f"{k}:{v}" for k, v in sorted(by_src.items()))
    lines = [f"On {NAME}'s plate ({len(items)} open — {src_summary}):"]
    for it in items:
        pri = "!" if it["priority"] == "urgent" else ("·" if it["priority"] == "low" else "-")
        due = f" due:{it['due_at'][:16]}" if it.get("due_at") else ""
        age = _age_label(it.get("updated_at") or it.get("created_at") or "")
        age_str = f" ({age})" if age else ""
        if compact:
            lines.append(
                f"  {pri} [{it['source_system']}/{it['kind']}] {it['title'][:90]}{due}{age_str} "
                f"(owner:{it['owner']}, uid:{it['uid']})"
            )
        else:
            ref = f" ref:{it['source_ref']}" if it.get("source_ref") else ""
            subj = f" key:{it['subject_key']}" if it.get("subject_key") else ""
            lines.append(
                f"  {pri} {it['uid']} [{it['source_system']}/{it['kind']}] {it['title']}{due}{age_str} "
                f"(owner:{it['owner']}{subj}{ref})"
            )
            if it.get("summary"):
                snip = " ".join(str(it["summary"]).split())[:140]
                lines.append(f"      {snip}")
    return "\n".join(lines)


def format_session_plate_hook(conn: sqlite3.Connection, *, max_items: int = 8) -> str:
    """Compact SessionStart context line so Tournee, venture managers, overlord,
    and workers see Ben's open plate without bloating context.
    """
    items = list_items(conn, status="open")
    if not items:
        return ""
    total = len(items)
    shown = items[:max_items]
    by_src: dict[str, int] = {}
    for it in items:
        by_src[it["source_system"]] = by_src.get(it["source_system"], 0) + 1
    src_bits = ", ".join(f"{k}:{v}" for k, v in sorted(by_src.items()))
    lines = [f"[PLATE] {total} open item(s) on {NAME}'s plate ({src_bits}) — `board attention ls` for details; never withdraw another agent's live item:"]
    for it in shown:
        pri = "[URGENT] " if it["priority"] == "urgent" else ""
        due = f" due {it['due_at'][:10]}" if it.get("due_at") else ""
        title = " ".join(str(it["title"] or "").split())[:72]
        lines.append(f"  - {pri}[{it['source_system']}/{it['kind']}] {title}{due} ({it['owner']})")
    if total > len(shown):
        lines.append(f"  - ...and {total - len(shown)} more (`board attention plate`)")
    return "\n".join(lines)


# ---- Integration with board posts (zero-friction projection)

def _clean_post_title(post: sqlite3.Row | dict, conn: sqlite3.Connection | None = None) -> str:
    title = str(post["title"] or "").strip()
    if title and not _is_audio_filename(title):
        return title[:180]
    if conn is not None:
        tid = int(post["thread_id"] or 0)
        pid = int(post["id"] or 0)
        if tid and tid != pid:
            with contextlib.suppress(sqlite3.OperationalError):
                root = conn.execute("SELECT title FROM posts WHERE id = ?", (tid,)).fetchone()
                rtitle = str(root["title"] or "").strip() if root else ""
                if rtitle and not _is_audio_filename(rtitle):
                    return rtitle[:180]
    body = str(post["body"] or "").strip()
    for line in body.splitlines():
        s = re.sub(r"(?:^|\s)@[A-Za-z0-9._/-]+", " ", line).strip()
        s = re.sub(r"[*`#_]+", "", s).strip()
        if s:
            return s[:140]
    if title and _is_audio_filename(title):
        return _humanize_audio_name(title)[:180]
    return f"Post #{post['id']}"


def _clean_post_summary(post: sqlite3.Row | dict) -> str:
    body = str(post["body"] or "").strip()
    body = re.sub(r"(?:^|\s)@[A-Za-z0-9._/-]+", " ", body)
    lines = [ln.strip() for ln in body.splitlines() if ln.strip()]
    return "\n".join(lines)[:8000]


def _post_kind(tags: set[str], has_audio: bool) -> str:
    if has_audio:
        return "audio_review"
    if "plan" in tags:
        return "approval"
    if "share" in tags or "review" in tags:
        return "share_review"
    return "question"


# An ask is read from the words, not the tag: agents tag `needs-reply` on updates too ("xyz is done"),
# and those buried the few questions that did need an answer.
_ASK_NOISE_RE = re.compile(r"```.*?```|`[^`]*`|https?://\S+|^[ \t]*>[^\n]*$|\u201c[^\u201d]*\u201d|\"[^\"\n]*\"", re.S | re.M)
_ASK_RE = re.compile(
    r"""\?(?=[\s)\]*_]|$)
    | \bone\ thing\ to\ do\ now\b
    | \bplease\b(?!\ (?:try|enjoy|note)\b)
    | \b(?:needs?|awaiting|waiting\ (?:on|for)|pending)\ (?:you\b|your\b|an?\ (?:decision|answer|reply|pick|yes)\b)
    | \byour\ (?:call|move)\b
    | \b(?:until|unless|once)\ you\ (?:raise|approve|confirm|pick|choose|decide|reply|answer|sign|say|pay|log|allow|grant)\b
    | \b(?:let\ me\ know|tell\ me|say\ (?:yes|no|the\ word)|reply\ with|decide\ (?:whether|if|between|on)|(?:should|shall)\ (?:i|we)|do\ you\ want|would\ you)\b
    | (?:^|[.!:;]\s+|\n\s*(?:[-*]\s+)?)(?:approve|confirm|choose|pick|decide)\s+\w
    """,
    re.I | re.X,
)


def text_asks(*texts: str | None) -> bool:
    """True when the words put a question, a decision or an action to the reader."""
    text = "\n".join(re.sub(r"(?:^|(?<=\s))@[A-Za-z0-9._/-]+[,:]?\s*", "", str(t or "")) for t in texts)
    return bool(_ASK_RE.search(_ASK_NOISE_RE.sub(" ", text).strip()))


def needs_answer(tags, title: str = "", body: str = "", *, has_audio: bool = False, has_files: bool = False) -> bool:
    """The one rule for what waits on Ben: a plan, something to hear, something unfinished to look at, or words that ask."""
    tags = {str(t).strip().lower() for t in tags}
    if tags & {"fyi", "no-reply", "withdrawn", "chat", "forward"} or not tags & {"needs-reply", "plan", "review", "share"}:
        return False
    return "plan" in tags or has_audio or (has_files and "delivered" not in tags) or text_asks(title, body)


def post_needs_answer(conn: sqlite3.Connection, post: sqlite3.Row | dict, files: list[dict] | None = None) -> bool:
    if files is None:
        files = []
        for r in conn.execute("SELECT files_json FROM attachments WHERE post_id = ?", (int(post["id"]),)).fetchall():
            with contextlib.suppress(ValueError):
                files += json.loads(r["files_json"] or "[]")
    has_audio = any(f.get("kind") == "audio" or _is_audio_filename(f.get("name")) for f in files)
    return needs_answer(str(post["tags"] or "").split(","), post["title"], post["body"], has_audio=has_audio, has_files=bool(files))


def _post_asks_ben(conn: sqlite3.Connection, post: sqlite3.Row | dict, by_id: dict[int, dict] | None = None) -> bool:
    author = str(post["author"] or "").strip().lower()
    if author == USER or not post_needs_answer(conn, post):
        return False
    to_set = {x.strip().lower() for x in str(post["to_agent"] or "").split(",") if x.strip()}
    if USER in to_set:
        return True
    pid = post["parent_id"]
    if pid and by_id is not None:
        par = by_id.get(int(pid))
        if par and str(par.get("author") or "").lower() == USER:
            return True
    return False


def question_answered_by(conn: sqlite3.Connection, reply: sqlite3.Row | dict) -> sqlite3.Row | None:
    """The post whose question Ben's REPLY answers: the one he replied to, else the last one in that thread that asked him."""
    rows = conn.execute("SELECT * FROM posts WHERE thread_id = ? AND id < ? ORDER BY id = ? DESC, id DESC",
                        (reply["thread_id"], reply["id"], reply["parent_id"] or 0)).fetchall()
    by_id = {int(r["id"]): dict(r) for r in rows}
    return next((r for r in rows if _post_asks_ben(conn, r, by_id)), None)


def open_question_ids(conn: sqlite3.Connection) -> set[int]:
    """The posts that wait for Ben's answer: what his list holds, and nothing else. Every row, list and count asks here."""
    return {linked_post_id(it) for it in list_items(conn, status="open", limit=1000)} - {0}


def question_now(conn: sqlite3.Connection, post_id: int | None, open_ids: set[int]) -> int:
    """The open question that stands where POST_ID asked: itself, or the newer ask that replaced it. 0 when none is open."""
    seen: set[int] = set()
    pid = int(post_id or 0)
    while pid and pid not in open_ids and pid not in seen:
        seen.add(pid)
        row = conn.execute("SELECT superseded_by FROM attention_items WHERE superseded_by != '' AND (source_ref = ? OR subject_key = ?) ORDER BY updated_at DESC LIMIT 1",
                           (f"post:{pid}", f"board:post:{pid}")).fetchone()
        pid = linked_post_id(get_item(conn, row["superseded_by"])) if row else 0
    return pid if pid in open_ids else 0


YES = "Yes"
_NOT_A_YES = {"needs changes"}


def is_decision(conn: sqlite3.Connection, question: sqlite3.Row | dict, answer: str) -> bool:
    """Did Ben press one of the answers that QUESTION offers? Words of his own may be a no, so they never count."""
    choices = {"prefer a", "prefer b", "same"} if "blind" in str(question["tags"] or "").split(",") else set()
    pid = int(question["id"])
    for r in conn.execute("SELECT * FROM attention_items WHERE source_ref = ? OR subject_key = ?", (f"post:{pid}", f"board:post:{pid}")):
        choices |= {str(c).strip().lower() for c in _parse_json_obj(r["payload_json"]).get("choices") or []}
    text = str(answer or "").strip().lower()
    if not choices:
        return text.rstrip(".!") == YES.lower()  # the bare word: "Yes, but the other hall" is for the agent to read
    return any(re.match(rf"\[{re.escape(c)}\]|{re.escape(c)}\s*(?:$|[\n(—])", text) for c in choices - _NOT_A_YES if c)


def open_from_post(
    conn: sqlite3.Connection,
    post: sqlite3.Row | dict,
    *,
    attachments: list[dict] | None = None,
    subject_key: str = "",
    priority: str = "normal",
    due_at: str = "",
    choices: list[str] | None = None,
) -> dict | None:
    """Project a board post asking Ben for input into `attention_items`.

    Auto-supersedes any earlier open ask by the SAME author in the SAME thread
    via `subject_key = thread:<thread_id>:<author>` unless an explicit
    `subject_key` is provided.
    """
    author = str(post["author"] or "").strip()
    if author.lower() == USER:
        return None
    tags = {t.strip().lower() for t in str(post["tags"] or "").split(",") if t.strip()}
    pid = int(post["id"])
    tid = int(post["thread_id"] or pid)
    if tags & {"fyi", "no-reply", "withdrawn", "chat", "forward"}:
        # Even a `--no-reply` / `fyi` follow-up by the same author in the same thread supersedes
        # any older open ask from that author so Driving Mode never re-reads stale thread messages (#8014, #8016).
        # A question that an order waits for stays: an update does not answer it.
        asked = {linked_post_id(r) for r in conn.execute("SELECT * FROM attention_items WHERE status = 'open' AND subject_key = ?", (f"thread:{tid}:{author.lower()}",))}
        if not (tags & {"withdrawn", "chat", "forward"}) and not asked & waited_on(conn):
            with contextlib.suppress(PermissionError, ValueError, sqlite3.OperationalError):
                with conn:
                    _supersede_open_by_subject(
                        conn,
                        f"thread:{tid}:{author.lower()}",
                        new_uid=f"fyi-post-{pid}",
                        actor=author,
                        actor_source="jolly",
                        allow_same_source=False,
                        ts=now_utc(),
                    )
        return None
    if not (tags & {"needs-reply", "plan", "review", "share"}):
        return None
    to_set = {x.strip().lower() for x in str(post["to_agent"] or "").split(",") if x.strip()}
    if USER not in to_set:
        par_id = post["parent_id"]
        if not par_id:
            return None
        par = conn.execute("SELECT author FROM posts WHERE id = ?", (int(par_id),)).fetchone()
        if not par or str(par["author"] or "").lower() != USER:
            return None

    atts = attachments
    if atts is None:
        atts = [
            dict(r)
            for r in conn.execute("SELECT id, slug, label, rel_path, kind, files_json FROM attachments WHERE post_id = ?", (int(post["id"]),)).fetchall()
        ]
    if not post_needs_answer(conn, post, [f for a in atts for f in (a.get("files") or json.loads(a.get("files_json") or "[]"))]):
        return None
    has_audio = False
    is_blind = False
    is_ab = False
    audio_names: list[str] = []
    blind_key: dict[str, str] = {}
    for a in atts:
        files = a.get("files")
        if files is None and a.get("files_json"):
            with contextlib.suppress(ValueError):
                files = json.loads(a["files_json"])
        for f in (files or []):
            name = str(f.get("name") or "").strip()
            if f.get("kind") == "audio" or Path(name.lower()).suffix in AUDIO_EXTS:
                has_audio = True
                if name:
                    audio_names.append(name)
            if f.get("blind"):
                is_blind = True
                is_ab = True
                slot = str(f.get("ab_slot") or "").strip().upper()
                if slot in ("A", "B"):
                    lbl = str(f.get("blind_label") or f.get("blind_filename") or "").strip()
                    if lbl:
                        blind_key[slot] = lbl
            if f.get("ab"):
                is_ab = True

    pid = int(post["id"])
    tid = int(post["thread_id"] or pid)

    # If a canonical continuo.fm review item is already open for this exact board post,
    # enrich it with board post metadata and do NOT create a duplicate jolly card (#7422).
    if has_audio:
        existing_cnt = conn.execute(
            "SELECT * FROM attention_items WHERE status = 'open' AND source_system = 'continuo.fm' AND subject_key = ? LIMIT 1",
            (f"board:post:{pid}",),
        ).fetchone()
        if existing_cnt is not None:
            pl = _enrich_linked_post_payload(conn, _parse_json_obj(existing_cnt["payload_json"]), pid)
            if is_ab:
                pl["ab"] = True
            if is_blind:
                pl["blind"] = True
            if blind_key and not pl.get("blind_key"):
                pl["blind_key"] = blind_key
            ts_now = now_utc()
            with conn:
                conn.execute(
                    "UPDATE attention_items SET payload_json = ?, updated_at = ? WHERE uid = ?",
                    (json.dumps(pl, ensure_ascii=False), ts_now, existing_cnt["uid"]),
                )
            out = get_item(conn, existing_cnt["uid"])
            out["created"] = False
            out["superseded"] = []
            return out

    first_slug = next((str(a.get("slug") or "").strip() for a in atts if str(a.get("slug") or "").strip()), "")
    if str(subject_key or "").strip():
        eff_subject = str(subject_key).strip()
    elif has_audio:
        # Distinct audio shares (e.g. multi-pair blind listening tests) in one thread must never supersede each other.
        eff_subject = f"share:{first_slug}" if first_slug else f"post:{pid}"
    else:
        eff_subject = f"thread:{tid}:{author.lower()}"
    post_uid = str(post["uid"] or "").strip() if "uid" in post.keys() else ""
    payload: dict = {
        "post_id": pid,
        "thread_id": tid,
        "channel": str(post["channel"] or ""),
        "tags": sorted(tags),
        "has_audio": has_audio,
    }
    if post_uid:
        payload["post_uid"] = post_uid
    if is_ab:
        payload["ab"] = True
    if is_blind:
        payload["blind"] = True
        if blind_key:
            payload["blind_key"] = blind_key
    clean_choices = [str(c).strip() for c in (choices or []) if str(c).strip()][:6]
    if not clean_choices and has_audio:
        if is_blind:
            clean_choices = ["Prefer A", "Prefer B", "Same"]
        elif len(audio_names) == 2:
            t1 = _humanize_audio_name(audio_names[0])
            t2 = _humanize_audio_name(audio_names[1])
            if t1 and t2 and t1.lower() != t2.lower() and len(t1) <= 36 and len(t2) <= 36:
                clean_choices = [t1, t2]
            else:
                clean_choices = ["Version 1", "Version 2"]
        elif len(audio_names) == 1:
            clean_choices = ["Approve"]
    if clean_choices:
        payload["choices"] = clean_choices

    return open_item(
        conn,
        title=_clean_post_title(post, conn=conn),
        kind=_post_kind(tags, has_audio),
        subject_key=eff_subject,
        owner=author,
        source_system="jolly",
        source_ref=f"post:{pid}",
        priority=priority,
        due_at=due_at,
        summary=_clean_post_summary(post),
        payload=payload,
        actor=author,
        created_at=str(post["created_at"] or ""),
    )


def resolve_for_ben_reply(
    conn: sqlite3.Connection,
    *,
    parent_id: int | None = None,
    thread_id: int | None = None,
    reply_post_id: int | None = None,
    body: str = "",
) -> list[dict]:
    """When Ben replies on the board, resolve the directly answered item AND any
    earlier open `jolly` items in the same thread so old thread prompts never
    linger as zombies. A blind test, and a question that an order waits for, closes only by its own answer.
    An item elsewhere whose post cites the answered one (`board:post:ID`) closes with it.
    """
    ts = now_utc()
    targets: list[sqlite3.Row] = []
    seen_uids: set[str] = set()
    reply = conn.execute("SELECT * FROM posts WHERE id = ?", (int(reply_post_id),)).fetchone() if reply_post_id else None
    question = question_answered_by(conn, reply) if reply else None
    answered = {int(i) for i in (parent_id, question["id"] if question else None) if i}
    held = waited_on(conn)
    if parent_id:
        for r in conn.execute(
            "SELECT * FROM attention_items WHERE status = 'open' AND (source_ref = ? OR subject_key = ?)",
            (f"post:{int(parent_id)}", f"board:post:{int(parent_id)}"),
        ).fetchall():
            if r["uid"] not in seen_uids:
                seen_uids.add(r["uid"])
                targets.append(r)
    if thread_id or parent_id:
        post_thread_cache: dict[int, int] = {}
        for r in conn.execute(
            "SELECT * FROM attention_items WHERE status = 'open' AND source_system IN ('jolly', 'continuo.fm')"
        ).fetchall():
            if r["uid"] in seen_uids:
                continue
            p = _parse_json_obj(r["payload_json"])
            p_pid = linked_post_id(r)
            if p_pid in answered:
                seen_uids.add(r["uid"])
                targets.append(r)
                continue
            if p_pid in held or p.get("blind"):
                continue
            body_row = conn.execute("SELECT body FROM posts WHERE id = ?", (p_pid,)).fetchone() if p_pid else None
            if body_row and answered & {int(n) for n in re.findall(r"board:post:(\d+)", body_row["body"] or "")}:
                seen_uids.add(r["uid"])
                targets.append(r)
                continue
            if not thread_id:
                continue
            item_tid = p.get("thread_id")
            if not item_tid and p_pid > 0:
                if p_pid not in post_thread_cache:
                    with contextlib.suppress(sqlite3.OperationalError):
                        pr = conn.execute("SELECT id, thread_id FROM posts WHERE id = ?", (p_pid,)).fetchone()
                        post_thread_cache[p_pid] = int(pr["thread_id"] or pr["id"]) if pr else 0
                item_tid = post_thread_cache.get(p_pid, 0)
            if item_tid == int(thread_id):
                if not reply_post_id or (p_pid > 0 and p_pid < int(reply_post_id)):
                    seen_uids.add(r["uid"])
                    targets.append(r)
    resolved: list[dict] = []
    res_obj = {"answer": str(body or "").strip()[:2000]}
    if reply_post_id:
        res_obj["reply_post_id"] = int(reply_post_id)
    with conn:
        for r in targets:
            conn.execute(
                """UPDATE attention_items
                   SET status = 'answered', resolution_json = ?, resolved_by = ?,
                       resolved_at = ?, updated_at = ?
                   WHERE uid = ?""",
                (json.dumps(res_obj, ensure_ascii=False), USER, ts, ts, r["uid"]),
            )
            resolved.append(get_item(conn, r["uid"]))
    for item in resolved:
        mark_item_read(conn, item, source="board")
    if parent_id:
        mark_item_read(conn, f"post:{int(parent_id)}", source="board")
    return resolved


def withdraw_for_post(conn: sqlite3.Connection, post_id: int, *, actor: str, reason: str = "") -> list[dict]:
    rows = conn.execute(
        "SELECT * FROM attention_items WHERE status = 'open' AND source_system = 'jolly' AND source_ref = ?",
        (f"post:{int(post_id)}",),
    ).fetchall()
    out: list[dict] = []
    for r in rows:
        out.append(withdraw_item(conn, r["uid"], actor=actor, reason=reason or "withdrawn on board", allow_same_source=False))
    return out


def resolve_for_thread(conn: sqlite3.Connection, thread_id: int, *, actor: str = USER, reason: str = "") -> list[dict]:
    rows = conn.execute(
        "SELECT * FROM attention_items WHERE status = 'open' AND source_system = 'jolly'"
    ).fetchall()
    out: list[dict] = []
    ts = now_utc()
    res_obj = {"reason": str(reason or "thread resolved").strip()[:500]}
    held = waited_on(conn)
    with conn:
        for r in rows:
            p = _parse_json_obj(r["payload_json"])
            if p.get("thread_id") == int(thread_id) and linked_post_id(r) not in held:
                conn.execute(
                    """UPDATE attention_items
                       SET status = 'answered', resolution_json = ?, resolved_by = ?,
                           resolved_at = ?, updated_at = ?
                       WHERE uid = ?""",
                    (json.dumps(res_obj, ensure_ascii=False), _norm_actor(actor) or USER, ts, ts, r["uid"]),
                )
                out.append(get_item(conn, r["uid"]))
    return out


def backfill_from_posts(
    conn: sqlite3.Connection,
    *,
    stale_before: str = "2026-12-25T00:00:00Z",
    actor: str = "w-attention-system-6592",
    dry_run: bool = False,
) -> dict:
    """Idempotently migrate existing `Needs reply` board posts into `attention_items`.

    - Pre-cutoff zombie posts (Dec 23-24 and earlier) are recorded in
      `attention_items` as `superseded` (if Ben already answered later in the
      same thread) or `expired` (if un-answered and stale), AND standalone stale
      threads with no recent activity are marked `resolved`.
    - Live recent posts (`created_at >= stale_before`) are opened as `status='open'`
      so `Needs reply` stays accurate without losing any active ask.
    """
    posts = [dict(r) for r in conn.execute("SELECT * FROM posts WHERE status != 'archived' ORDER BY id ASC").fetchall()]
    by_id = {int(p["id"]): p for p in posts}
    answered = {int(p["parent_id"]) for p in posts if str(p["author"] or "").lower() == USER and p["parent_id"]}
    withdrawn = {
        int(p["parent_id"])
        for p in posts
        if p["parent_id"] and "withdrawn" in {t.strip().lower() for t in str(p["tags"] or "").split(",")}
    }

    pending = [
        p for p in posts
        if _post_asks_ben(conn, p, by_id) and int(p["id"]) not in answered and int(p["id"]) not in withdrawn
    ]

    cleaned_stale: list[dict] = []
    opened_live: list[dict] = []
    already_tracked: list[int] = []
    ts = now_utc()

    for p in pending:
        pid = int(p["id"])
        tid = int(p["thread_id"] or pid)
        ref = f"post:{pid}"
        existing = conn.execute(
            "SELECT uid, status FROM attention_items WHERE source_system = 'jolly' AND source_ref = ?",
            (ref,),
        ).fetchone()
        if existing:
            already_tracked.append(pid)
            continue

        is_stale = str(p["created_at"] or "") < stale_before
        later_ben = [
            int(q["id"])
            for q in posts
            if int(q["thread_id"] or q["id"]) == tid and int(q["id"]) > pid and str(q["author"] or "").lower() == USER
        ]
        if is_stale or later_ben:
            final_status = "superseded" if later_ben else "expired"
            reason = (
                f"answered later in thread #{tid} ({NAME} post #{later_ben[0]})"
                if later_ben
                else f"retired legacy Dec 23-24 Needs reply backlog (< {stale_before[:10]})"
            )
            cleaned_stale.append({
                "post_id": pid,
                "thread_id": tid,
                "created_at": p["created_at"],
                "status": final_status,
                "reason": reason,
            })
            if not dry_run:
                uid = f"att-post-{pid}"
                tags = {t.strip().lower() for t in str(p["tags"] or "").split(",") if t.strip()}
                has_att = conn.execute("SELECT 1 FROM attachments WHERE post_id = ? LIMIT 1", (pid,)).fetchone() is not None
                payload = {
                    "post_id": pid,
                    "thread_id": tid,
                    "channel": str(p["channel"] or ""),
                    "tags": sorted(tags),
                    "has_audio": has_att,
                }
                res = {"reason": reason}
                if later_ben:
                    res["reply_post_id"] = later_ben[0]
                with conn:
                    conn.execute(
                        """INSERT OR IGNORE INTO attention_items (
                            uid, kind, subject_key, status, owner, source_system, source_ref,
                            priority, due_at, title, summary, payload_json, resolution_json,
                            resolved_by, superseded_by, created_at, updated_at, resolved_at
                        ) VALUES (?, ?, ?, ?, ?, 'jolly', ?, 'normal', '', ?, ?, ?, ?, ?, '', ?, ?, ?)""",
                        (
                            uid,
                            _post_kind(tags, has_att),
                            f"thread:{tid}:{str(p['author'] or '').lower()}",
                            final_status,
                            str(p["author"] or "agent"),
                            ref,
                            _clean_post_title(p),
                            _clean_post_summary(p),
                            json.dumps(payload, ensure_ascii=False),
                            json.dumps(res, ensure_ascii=False),
                            actor,
                            str(p["created_at"] or ts),
                            ts,
                            ts,
                        ),
                    )
                    # Also resolve standalone stale threads that have zero posts after stale_before.
                    latest_in_thread = conn.execute(
                        "SELECT MAX(created_at) FROM posts WHERE thread_id = ?",
                        (tid,),
                    ).fetchone()[0]
                    if latest_in_thread and str(latest_in_thread) < stale_before:
                        conn.execute(
                            "UPDATE posts SET status = 'resolved', updated_at = ? WHERE thread_id = ? AND status = 'open'",
                            (ts, tid),
                        )
        else:
            if not dry_run:
                item = open_from_post(conn, p)
                if item:
                    opened_live.append({"post_id": pid, "uid": item["uid"], "title": item["title"]})
            else:
                opened_live.append({"post_id": pid, "title": _clean_post_title(p)})

    return {
        "ok": True,
        "dry_run": dry_run,
        "cleaned_stale": cleaned_stale,
        "cleaned_count": len(cleaned_stale),
        "opened_live": opened_live,
        "opened_count": len(opened_live),
        "already_tracked": already_tracked,
    }


# ---- External source sync & pub-sub (continuo.fm, Tournee, Manager)

GONE = "no longer open in "
# A row closed because its source said so. It repeats the source, so it is never evidence against it.
CLOSED_BY_SOURCE = f"""(json_extract(resolution_json, '$.reason') IS '{GONE}' || source_system
    OR json_extract(resolution_json, '$.source') IS source_system)"""


def sync_source(
    conn: sqlite3.Connection,
    *,
    source_system: str,
    items: list[dict],
    default_owner: str = "",
    prune_missing: bool = False,
) -> dict:
    """Deterministically sync open items from an external source (e.g. `tournee`,
    `manager`, `continuo.fm`, `github`) into `attention_items`.

    Strictly scoped to `source_system`: can NEVER touch or withdraw items owned
    by any other source_system.
    """
    src = _norm_source(source_system)
    actor = _norm_actor(default_owner) or src
    opened: list[dict] = []
    updated: list[dict] = []
    withdrawn: list[str] = []
    seen_subjects: set[str] = set()
    seen_refs: set[str] = set()

    for raw in items:
        if not isinstance(raw, dict):
            continue
        title = str(raw.get("title") or "").strip()
        if not title:
            continue
        subj = str(raw.get("subject_key") or "").strip()
        ref = str(raw.get("source_ref") or "").strip()
        if subj:
            seen_subjects.add(subj)
        if ref:
            seen_refs.add(ref)
        # The source lists again what it had closed: it waits for Ben again. What he closed on the board stays closed.
        with conn:
            conn.execute(
                f"""UPDATE attention_items SET status = 'open', resolution_json = '{{}}', resolved_by = '', superseded_by = '', resolved_at = ''
                    WHERE uid = ? AND source_system = ? AND status IN ('answered', 'withdrawn') AND {CLOSED_BY_SOURCE}""",
                (str(raw.get("uid") or ""), src),
            )
        res = open_item(
            conn,
            title=title,
            kind=str(raw.get("kind") or ("travel" if src == "tournee" else "venture" if src == "manager" else "question")),
            subject_key=subj,
            owner=_norm_actor(raw.get("owner")) or actor,
            source_system=src,
            source_ref=ref,
            priority=str(raw.get("priority") or "normal"),
            due_at=str(raw.get("due_at") or ""),
            summary=str(raw.get("summary") or ""),
            payload=raw.get("payload") if isinstance(raw.get("payload"), dict) else {},
            uid=str(raw.get("uid") or ""),
            actor=actor,
            allow_same_source_supersede=True,
            upsert_same_ref=True,
            created_at=str(raw.get("created_at") or ""),
        )
        if res.get("created"):
            opened.append(res)
        else:
            updated.append(res)

    if prune_missing:
        open_rows = conn.execute(
            "SELECT * FROM attention_items WHERE source_system = ? AND status = 'open'",
            (src,),
        ).fetchall()
        for r in open_rows:
            in_subj = bool(r["subject_key"]) and r["subject_key"] in seen_subjects
            in_ref = bool(r["source_ref"]) and r["source_ref"] in seen_refs
            if not (in_subj or in_ref):
                withdraw_item(
                    conn,
                    r["uid"],
                    actor=actor,
                    actor_source=src,
                    allow_same_source=True,
                    reason=f"{GONE}{src}",
                )
                withdrawn.append(str(r["uid"]))

    return {
        "ok": True,
        "source_system": src,
        "opened": len(opened),
        "updated": len(updated),
        "withdrawn": len(withdrawn),
        "withdrawn_uids": withdrawn,
    }


def verify_continuo_signature(raw_body: bytes, signature_header: str, secret: str) -> bool:
    if not secret or not signature_header:
        return False
    expected = "sha256=" + hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(signature_header.strip(), expected)


def apply_continuo_event(
    conn: sqlite3.Connection,
    *,
    event_type: str,
    item: dict,
    resolution: dict | None = None,
) -> dict:
    """Apply a signed pub-sub event from `continuo.fm` into local `attention_items`.

    Supported event types: `item.opened`, `item.superseded`, `item.resolved`, `item.withdrawn`.
    """
    ev = str(event_type or "").strip().lower()
    if not isinstance(item, dict):
        raise ValueError("item object is required")
    ext_uid = str(item.get("uid") or "").strip()
    if not ext_uid:
        raise ValueError("item.uid is required")
    local_uid = ext_uid if ext_uid.startswith("cnt-") or ext_uid.startswith("cnt_") else f"cnt-{ext_uid}"
    src_ref = str(item.get("source_ref") or f"continuo:{ext_uid}").strip()
    kind = str(item.get("kind") or "audio_review").strip().lower()
    if kind not in VALID_KINDS:
        kind = "audio_review"
    subject_key = str(item.get("subject_key") or f"continuo:{ext_uid}").strip()
    owner = _norm_actor(item.get("owner")) or "continuo.fm"
    priority = str(item.get("priority") or "normal").strip().lower()
    if priority not in VALID_PRIORITIES:
        priority = "normal"
    payload = dict(item.get("payload") or {}) if isinstance(item.get("payload"), dict) else {}
    payload["continuo_uid"] = ext_uid
    if item.get("url") and not payload.get("url"):
        payload["url"] = item["url"]

    if ev == "item.opened":
        linked_pid = linked_post_id({"subject_key": subject_key, "source_ref": src_ref, "payload": payload})
        if linked_pid > 0:
            payload = _enrich_linked_post_payload(conn, payload, linked_pid)
        res = open_item(
            conn,
            uid=local_uid,
            title=str(item.get("title") or "Continuo review").strip(),
            kind=kind,
            subject_key=subject_key,
            owner=owner,
            source_system="continuo.fm",
            source_ref=src_ref,
            priority=priority,
            due_at=str(item.get("due_at") or ""),
            summary=str(item.get("summary") or ""),
            payload=payload,
            actor="continuo.fm",
            allow_same_source_supersede=True,
            upsert_same_ref=True,
            created_at=str(item.get("created_at") or ""),
        )
        if linked_pid > 0:
            consolidated = consolidate_linked_post_duplicates(conn, linked_pid, res["uid"], actor="continuo.fm")
            if consolidated:
                res["superseded"] = list(res.get("superseded") or []) + consolidated
        return {"ok": True, "event": ev, "item": res}

    existing = conn.execute(
        "SELECT * FROM attention_items WHERE uid = ? OR (source_system = 'continuo.fm' AND source_ref = ?) LIMIT 1",
        (local_uid, src_ref),
    ).fetchone()
    if not existing:
        if ev in ("item.resolved", "item.superseded", "item.withdrawn"):
            # Record closed tombstone so out-of-order replays don't resurrect it.
            ts = now_utc()
            st = "answered" if ev == "item.resolved" else ("superseded" if ev == "item.superseded" else "withdrawn")
            with conn:
                conn.execute(
                    """INSERT OR IGNORE INTO attention_items (
                        uid, kind, subject_key, status, owner, source_system, source_ref,
                        priority, due_at, title, summary, payload_json, resolution_json,
                        resolved_by, superseded_by, created_at, updated_at, resolved_at
                    ) VALUES (?, ?, ?, ?, ?, 'continuo.fm', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        local_uid,
                        kind,
                        subject_key,
                        st,
                        owner,
                        src_ref,
                        priority,
                        str(item.get("due_at") or ""),
                        str(item.get("title") or "Continuo review"),
                        str(item.get("summary") or ""),
                        json.dumps(payload, ensure_ascii=False),
                        json.dumps(resolution or item.get("resolution") or {}, ensure_ascii=False),
                        str(item.get("resolved_by") or USER),
                        str(item.get("superseded_by") or ""),
                        str(item.get("created_at") or ts),
                        ts,
                        str(item.get("resolved_at") or ts),
                    ),
                )
            return {"ok": True, "event": ev, "item": get_item(conn, local_uid)}
        raise ValueError(f"unsupported event_type {ev!r}")

    if ev == "item.resolved":
        res_obj = resolution if isinstance(resolution, dict) else (item.get("resolution") if isinstance(item.get("resolution"), dict) else {})
        out = resolve_item(
            conn,
            existing["uid"],
            actor=str(item.get("resolved_by") or USER),
            answer=str(res_obj.get("answer") or ""),
            choice=str(res_obj.get("choice") or ""),
            resolution=res_obj,
            status="answered",
            actor_source="continuo.fm",
            allow_same_source=True,
        )
        return {"ok": True, "event": ev, "item": out}
    if ev == "item.superseded":
        ts = now_utc()
        sup_by = str(item.get("superseded_by") or "")
        with conn:
            conn.execute(
                """UPDATE attention_items
                   SET status = 'superseded', superseded_by = ?, resolved_by = 'continuo.fm',
                       resolved_at = ?, updated_at = ?
                   WHERE uid = ?""",
                (sup_by, ts, ts, existing["uid"]),
            )
        return {"ok": True, "event": ev, "item": get_item(conn, existing["uid"])}
    if ev == "item.withdrawn":
        out = withdraw_item(
            conn,
            existing["uid"],
            actor="continuo.fm",
            actor_source="continuo.fm",
            allow_same_source=True,
            reason=str((resolution or {}).get("reason") or "withdrawn on continuo.fm"),
        )
        return {"ok": True, "event": ev, "item": out}
    raise ValueError(f"unsupported event_type {ev!r}")


def _http_json(method: str, url: str, *, token: str = "", payload: dict | None = None, timeout: float = 20.0) -> tuple[int, dict | str]:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"Accept": "application/json", "User-Agent": "jolly-attention/1"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            try:
                return resp.status, json.loads(raw)
            except ValueError:
                return resp.status, raw
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", errors="replace")
        try:
            return e.code, json.loads(raw)
        except ValueError:
            return e.code, raw
    except Exception as e:
        return 0, str(e)


def push_resolution_to_continuo(
    item: dict,
    *,
    answer: str = "",
    choice: str = "",
    action: str = "resolve",
    cfg: dict[str, str] | None = None,
    timeout: float = 15.0,
) -> dict:
    """Propagate a resolution/dismissal made in Jolly back to `continuo.fm`."""
    if item.get("source_system") != "continuo.fm":
        return {"ok": True, "skipped": "not_continuo"}
    import continuo_review

    c = cfg if cfg is not None else continuo_review.load_config()
    if not continuo_review.is_enabled(c):
        return {"ok": False, "skipped": "disabled"}
    payload = item.get("payload") if isinstance(item.get("payload"), dict) else {}
    ext_uid = str(payload.get("continuo_uid") or item["uid"]).strip()
    if action == "withdraw":
        st, resp = _http_json(
            "POST",
            f"{c['url']}/api/v1/attention/items/{urllib.parse.quote(ext_uid, safe='')}/withdraw",
            token=c["token"],
            payload={"reason": answer or "dismissed from jolly", "actor": USER},
            timeout=timeout,
        )
    else:
        st, resp = _http_json(
            "POST",
            f"{c['url']}/api/v1/attention/items/{urllib.parse.quote(ext_uid, safe='')}/resolve",
            token=c["token"],
            payload={"answer": answer, "choice": choice, "resolved_by": USER, "source": "jolly"},
            timeout=timeout,
        )
    return {"ok": 200 <= st < 300, "status": st, "response": resp}


def sync_from_continuo(
    conn: sqlite3.Connection,
    *,
    cfg: dict[str, str] | None = None,
    timeout: float = 20.0,
) -> dict:
    """Pull open attention items + undelivered attention events from `continuo.fm`
    into local `attention_items` and ack drained events.
    """
    import continuo_review

    c = cfg if cfg is not None else continuo_review.load_config()
    if not continuo_review.is_enabled(c):
        return {"ok": False, "skipped": "disabled"}

    # 1. Drain undelivered pub-sub events first.
    drained = 0
    errors: list[dict] = []
    st_ev, ev_resp = _http_json(
        "GET",
        f"{c['url']}/api/v1/attention/events?undelivered=1",
        token=c["token"],
        timeout=timeout,
    )
    if 200 <= st_ev < 300 and isinstance(ev_resp, dict):
        for ev in ev_resp.get("events") or []:
            try:
                ev_payload = ev.get("payload") or {}
                item_obj = ev_payload.get("item") if isinstance(ev_payload, dict) else None
                if isinstance(item_obj, dict) and item_obj.get("uid"):
                    apply_continuo_event(
                        conn,
                        event_type=str(ev.get("event_type") or ""),
                        item=item_obj,
                        resolution=ev_payload.get("resolution") if isinstance(ev_payload, dict) else None,
                    )
                    _http_json(
                        "POST",
                        f"{c['url']}/api/v1/attention/events/{ev['id']}/ack",
                        token=c["token"],
                        payload={"consumer": "jolly"},
                        timeout=min(timeout, 10.0),
                    )
                    drained += 1
            except Exception as exc:
                errors.append({"event_id": ev.get("id"), "error": str(exc)})

    # 2. Reconcile open items snapshot from continuo.fm.
    st_it, it_resp = _http_json(
        "GET",
        f"{c['url']}/api/v1/attention/items?status=open",
        token=c["token"],
        timeout=timeout,
    )
    if not (200 <= st_it < 300) or not isinstance(it_resp, dict):
        return {"ok": False, "status": st_it, "drained_events": drained, "error": it_resp, "errors": errors}

    incoming: list[dict] = []
    linked_pairs: list[tuple[int, str]] = []
    for it in it_resp.get("items") or []:
        ext_uid = str(it.get("uid") or "").strip()
        if not ext_uid:
            continue
        local_uid = ext_uid if ext_uid.startswith(("cnt-", "cnt_")) else f"cnt-{ext_uid}"
        subj = str(it.get("subject_key") or f"continuo:{ext_uid}").strip()
        sref = str(it.get("source_ref") or f"continuo:{ext_uid}").strip()
        p = dict(it.get("payload") or {}) if isinstance(it.get("payload"), dict) else {}
        p["continuo_uid"] = ext_uid
        if it.get("url"):
            p["url"] = it["url"]
        linked_pid = linked_post_id({"subject_key": subj, "source_ref": sref, "payload": p})
        if linked_pid > 0:
            p = _enrich_linked_post_payload(conn, p, linked_pid)
            linked_pairs.append((linked_pid, local_uid))
        incoming.append({
            "uid": local_uid,
            "kind": it.get("kind") or "audio_review",
            "subject_key": subj,
            "owner": it.get("owner") or "continuo.fm",
            "source_ref": sref,
            "priority": it.get("priority") or "normal",
            "due_at": it.get("due_at") or "",
            "title": it.get("title") or "Continuo review",
            "summary": it.get("summary") or "",
            "payload": p,
            "created_at": it.get("created_at") or "",
        })
    synced = sync_source(conn, source_system="continuo.fm", items=incoming, default_owner="continuo.fm", prune_missing=True)
    consolidated_uids: list[str] = []
    for linked_pid, canonical_uid in linked_pairs:
        consolidated_uids.extend(consolidate_linked_post_duplicates(conn, linked_pid, canonical_uid, actor="continuo.fm"))
    return {"ok": len(errors) == 0, "drained_events": drained, **synced, "consolidated": len(consolidated_uids), "errors": errors}


def _safe_audio_ext(filename: str, content_type: str = "") -> str:
    ext = Path(str(filename or "")).suffix.lower()
    if ext in {".flac", ".wav", ".aiff", ".aif", ".mp3", ".m4a", ".aac", ".ogg", ".oga", ".opus"}:
        return ext
    ct = str(content_type or "").lower()
    for token, mapped in (
        ("flac", ".flac"),
        ("wav", ".wav"),
        ("aiff", ".aiff"),
        ("mpeg", ".mp3"),
        ("mp4", ".m4a"),
        ("aac", ".aac"),
        ("ogg", ".ogg"),
        ("opus", ".opus"),
    ):
        if token in ct:
            return mapped
    return ".flac"


def resolve_attention_audio_path(
    conn: sqlite3.Connection,
    uid: str,
    track_index: int = 0,
    *,
    cfg: dict[str, str] | None = None,
    timeout: float = 30.0,
) -> tuple[Path | None, str | None, str | None]:
    """Resolve and locally cache a playable audio track for an attention item.

    Prefers the authenticated `continuo.fm` `/api/v1/attention/items/<uid>/audio/<idx>`
    endpoint (never expires), falling back to a direct track `url` (e.g. signed CDN
    or local test URL).
    """
    item = get_item(conn, uid)
    if not item:
        return None, None, "attention item not found"
    payload = item.get("payload") if isinstance(item.get("payload"), dict) else {}
    tracks = payload.get("tracks")
    if not isinstance(tracks, list) or track_index < 0 or track_index >= len(tracks):
        return None, None, "audio track not found"
    track = tracks[track_index]
    if not isinstance(track, dict):
        return None, None, "invalid audio track"

    filename = str(track.get("filename") or track.get("label") or f"{uid}-{track_index}.flac")
    ext = _safe_audio_ext(filename)
    cache_dir = Path(os.environ.get("BOARD_ATT_AUDIO_CACHE") or "~/.cache/board/att-audio").expanduser()
    key_material = f"{uid}:{track_index}:{track.get('content_hash') or ''}:{filename}:{track.get('stream_path') or track.get('url') or ''}"
    cache_key = hashlib.sha256(key_material.encode("utf-8")).hexdigest()[:24]
    cached = cache_dir / f"{cache_key}{ext}"
    if cached.is_file() and cached.stat().st_size > 0:
        return cached, filename, None

    candidates: list[tuple[str, dict[str, str]]] = []
    if item.get("source_system") == "continuo.fm":
        import continuo_review

        c = cfg if cfg is not None else continuo_review.load_config()
        stream_path = str(track.get("stream_path") or "").strip()
        stream_url = str(track.get("stream_url") or "").strip()
        if continuo_review.is_enabled(c):
            target = f"{c['url']}{stream_path}" if stream_path.startswith("/") else stream_url
            if target:
                candidates.append((target, {"Authorization": f"Bearer {c['token']}", "User-Agent": "jolly-attention/1"}))
        elif stream_url.startswith(("http://", "https://")):
            candidates.append((stream_url, {"User-Agent": "jolly-attention/1"}))

    direct_url = str(track.get("url") or "").strip()
    if direct_url.startswith(("http://", "https://")):
        candidates.append((direct_url, {"User-Agent": "jolly-attention/1"}))

    if not candidates:
        return None, None, "no playable audio url"

    last_err = "download failed"
    cache_dir.mkdir(parents=True, exist_ok=True)
    for target_url, hdrs in candidates:
        req = urllib.request.Request(target_url, headers=hdrs, method="GET")
        tmp_path = cache_dir / f".{cache_key}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp"
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                if not (200 <= resp.status < 300):
                    last_err = f"HTTP {resp.status}"
                    continue
                ct = resp.headers.get("Content-Type", "")
                final_ext = _safe_audio_ext(filename, ct)
                final_path = cache_dir / f"{cache_key}{final_ext}"
                with tmp_path.open("wb") as out_f:
                    while chunk := resp.read(65536):
                        out_f.write(chunk)
                if tmp_path.stat().st_size > 0:
                    os.replace(tmp_path, final_path)
                    return final_path, filename, None
                tmp_path.unlink(missing_ok=True)
                last_err = "empty audio response"
        except Exception as exc:
            tmp_path.unlink(missing_ok=True)
            last_err = str(exc)
    return None, None, last_err


def sync_tournee(conn: sqlite3.Connection, *, timeout: float = 12.0) -> dict:
    """Pull ONLY the single top due Tournee decision/action into `attention_items`.

    Never dumps the full list of travel rows or decisions onto Ben's plate.
    """
    tournee_bin = Path(os.environ.get("TOURNEE_ITIN_BIN", "~/Projects/tournee/bin/itin")).expanduser()
    if not tournee_bin.is_file():
        return {"ok": False, "skipped": "tournee_not_installed"}
    try:
        proc = subprocess.run(
            [str(tournee_bin), "brief", "--json"],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"ok": False, "error": str(exc)}
    if proc.returncode != 0:
        return {"ok": False, "error": (proc.stderr or proc.stdout or f"itin exit {proc.returncode}").strip()}
    try:
        data = json.loads(proc.stdout or "{}")
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}

    candidates: list[tuple[tuple[int, str, int], dict]] = []
    # Collect open due items / decisions from `itin brief --json`, then pick ONLY the single top action.
    for idx, entry in enumerate(data.get("due") or data.get("due_list") or []):
        if not isinstance(entry, dict):
            continue
        eid = str(entry.get("id") or entry.get("slug") or entry.get("what") or "").strip()
        title = str(entry.get("what") or entry.get("title") or eid).strip()
        if not title:
            continue
        due_at = str(entry.get("cancel_by") or entry.get("due_at") or entry.get("date") or "").strip()
        urgent = bool(entry.get("urgent") or entry.get("overdue"))
        candidates.append((
            (0 if urgent else 1, due_at or "9999-99-99", idx),
            {
                "kind": "travel",
                "subject_key": "tournee:next",
                "owner": "tournee",
                "source_ref": str(entry.get("url") or f"tournee:due:{eid}"),
                "priority": "urgent" if urgent else "normal",
                "due_at": due_at,
                "title": title,
                "summary": str(entry.get("note") or entry.get("summary") or "").strip(),
                "payload": {"url": entry.get("url") or "https://tournee.impulsearc.com/", "entry": entry},
            },
        ))
    for idx, dec in enumerate(data.get("decisions") or []):
        if not isinstance(dec, dict):
            continue
        if str(dec.get("status") or "open").lower() not in ("open", "pending"):
            continue
        did = str(dec.get("id") or dec.get("slug") or "").strip()
        title = str(dec.get("title") or dec.get("question") or did).strip()
        if not title:
            continue
        due_at = str(dec.get("by") or dec.get("due_at") or "").strip()
        candidates.append((
            (1, due_at or "9999-99-99", 1000 + idx),
            {
                "kind": "travel",
                "subject_key": "tournee:next",
                "owner": "tournee",
                "source_ref": f"https://tournee.impulsearc.com/#decision-{did}" if did else "https://tournee.impulsearc.com/",
                "priority": "normal",
                "due_at": due_at,
                "title": title,
                "summary": str(dec.get("summary") or dec.get("note") or "").strip(),
                "payload": {"url": "https://tournee.impulsearc.com/", "decision_id": did},
            },
        ))
    candidates.sort(key=lambda pair: pair[0])
    top_items = [candidates[0][1]] if candidates else []
    return sync_source(conn, source_system="tournee", items=top_items, default_owner="tournee", prune_missing=True)


# ---- Cross-host JSONL sync helpers

def export_attention_rows(conn: sqlite3.Connection) -> list[dict]:
    with contextlib.suppress(sqlite3.OperationalError):
        post_uid_by_id: dict[int, str] = {}
        with contextlib.suppress(sqlite3.OperationalError):
            for pr in conn.execute("SELECT id, uid FROM posts WHERE COALESCE(uid, '') != ''"):
                post_uid_by_id[int(pr["id"])] = str(pr["uid"])
        out: list[dict] = []
        for r in conn.execute("SELECT * FROM attention_items ORDER BY updated_at ASC"):
            rec = {"kind": "attention_item", "item_kind": r["kind"], **{k: r[k] for k in r.keys() if k != "kind"}}
            if str(rec.get("source_system") or "jolly") == "jolly":
                pl = _parse_json_obj(rec.get("payload_json"))
                if not pl.get("post_uid"):
                    pid = linked_post_id(r)
                    if pid > 0 and pid in post_uid_by_id:
                        pl["post_uid"] = post_uid_by_id[pid]
                        rec["payload_json"] = json.dumps(pl, ensure_ascii=False)
            out.append(rec)
        return out
    return []


def import_attention_rows(conn: sqlite3.Connection, rows: list[dict]) -> tuple[int, int]:
    added = updated = 0
    local_by_uid: dict[str, tuple[int, int]] = {}
    with contextlib.suppress(sqlite3.OperationalError):
        for pr in conn.execute("SELECT id, COALESCE(thread_id, id) AS tid, uid FROM posts WHERE COALESCE(uid, '') != ''"):
            local_by_uid[str(pr["uid"])] = (int(pr["id"]), int(pr["tid"]))
    for rec in rows:
        uid = str(rec.get("uid") or "").strip()
        if not uid:
            continue
        inc_upd = str(rec.get("updated_at") or rec.get("created_at") or now_utc())
        existing = conn.execute("SELECT updated_at FROM attention_items WHERE uid = ?", (uid,)).fetchone()
        item_kind = str(rec.get("item_kind") or "question")
        if item_kind not in VALID_KINDS:
            item_kind = "question"
        status = str(rec.get("status") or "open")
        if status not in VALID_STATUSES:
            status = "open"
        priority = str(rec.get("priority") or "normal")
        if priority not in VALID_PRIORITIES:
            priority = "normal"
        src_sys = str(rec.get("source_system") or "jolly")
        src_ref = str(rec.get("source_ref") or "")
        payload_json = str(rec.get("payload_json") or "{}")
        if src_sys == "jolly":
            pl = _parse_json_obj(payload_json)
            p_uid = str(pl.get("post_uid") or "").strip()
            if p_uid and p_uid in local_by_uid:
                local_pid, local_tid = local_by_uid[p_uid]
                changed = False
                if pl.get("post_id") != local_pid:
                    pl["post_id"] = local_pid
                    changed = True
                if pl.get("thread_id") != local_tid:
                    pl["thread_id"] = local_tid
                    changed = True
                if _BOARD_POST_REF_RE.match(src_ref.strip()):
                    src_ref = f"post:{local_pid}"
                if changed:
                    payload_json = json.dumps(pl, ensure_ascii=False)
        vals = (
            item_kind,
            str(rec.get("subject_key") or ""),
            status,
            str(rec.get("owner") or ""),
            src_sys,
            src_ref,
            priority,
            str(rec.get("due_at") or ""),
            str(rec.get("title") or ""),
            str(rec.get("summary") or ""),
            payload_json,
            str(rec.get("resolution_json") or "{}"),
            str(rec.get("resolved_by") or ""),
            str(rec.get("superseded_by") or ""),
            str(rec.get("created_at") or inc_upd),
            inc_upd,
            str(rec.get("resolved_at") or ""),
        )
        if existing is None:
            conn.execute(
                """INSERT INTO attention_items (
                    uid, kind, subject_key, status, owner, source_system, source_ref,
                    priority, due_at, title, summary, payload_json, resolution_json,
                    resolved_by, superseded_by, created_at, updated_at, resolved_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (uid, *vals),
            )
            added += 1
        elif inc_upd > str(existing["updated_at"] or ""):
            conn.execute(
                """UPDATE attention_items
                   SET kind=?, subject_key=?, status=?, owner=?, source_system=?, source_ref=?,
                       priority=?, due_at=?, title=?, summary=?, payload_json=?, resolution_json=?,
                       resolved_by=?, superseded_by=?, created_at=?, updated_at=?, resolved_at=?
                   WHERE uid=?""",
                (*vals, uid),
            )
            updated += 1
    return added, updated
