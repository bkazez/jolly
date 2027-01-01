"""Deterministic transient network-disconnect detection and capped auto-resume for Jolly workers.

Inspects live local and synced remote worker pane tails for transient network failures
(e.g. laptop sleep/wake Wi-Fi drops, ECONNRESET, ETIMEDOUT, context deadline exceeded,
502/503/504 upstream errors) and safely resumes workers attached to active `running`
orders when their host is online, eligible, and has active slot headroom.

A worker that Claude stopped with "Not logged in" because the login keychain was away (a signed iPhone
build takes it out of the search list) is told to go on once the keychain is back.

Strict guardrails:
  - Never resumes workers at auth/login/trust prompts (`Select login method`, etc.).
  - Never resumes workers hit by quota/billing/401/403 hard stops.
  - Never resumes active, exited, or cleanly parked workers, or non-running orders.
  - Enforces per-worker cooldown, consecutive retry cap, and hourly window cap,
    resetting consecutive attempts once the worker returns to `active` / progresses.
  - Respects host eligibility, active worker cap, and laptop `[user-active]` headroom.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Sequence

import trust

DEFAULT_COOLDOWN_SEC = 180.0
DEFAULT_MAX_ATTEMPTS = 4
DEFAULT_WINDOW_SEC = 3600.0
DEFAULT_MAX_WINDOW_ATTEMPTS = 6
DEFAULT_SWEEP_INTERVAL_SEC = 30.0

RESUME_PROMPT = "Network reconnected — please continue your order from where you left off."

LOGIN_RESUME_PROMPT = "Your login is back — please continue from where you left off."
LOGIN_AWAY = "login_away"

NET_RESUME_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS worker_net_resumes (
    worker_key         TEXT PRIMARY KEY,
    host               TEXT NOT NULL,
    worker             TEXT NOT NULL,
    order_id           INTEGER,
    attempts           INTEGER NOT NULL DEFAULT 0,
    window_attempts    INTEGER NOT NULL DEFAULT 0,
    window_started_at  TEXT NOT NULL DEFAULT '',
    last_attempt_at    TEXT NOT NULL DEFAULT '',
    last_error_sig     TEXT NOT NULL DEFAULT '',
    last_error_kind    TEXT NOT NULL DEFAULT '',
    last_error_excerpt TEXT NOT NULL DEFAULT '',
    last_seen_state    TEXT NOT NULL DEFAULT '',
    last_active_at     TEXT NOT NULL DEFAULT '',
    capped_logged_sig  TEXT NOT NULL DEFAULT '',
    updated_at         TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS worker_net_resume_events (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    ts                 TEXT NOT NULL,
    host               TEXT NOT NULL,
    worker             TEXT NOT NULL,
    order_id           INTEGER,
    action             TEXT NOT NULL,
    error_sig          TEXT NOT NULL DEFAULT '',
    error_kind         TEXT NOT NULL DEFAULT '',
    attempt_no         INTEGER NOT NULL DEFAULT 0,
    detail             TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_wnre_ts ON worker_net_resume_events(ts DESC);
"""

_BOX_RULE_RE = re.compile(r"^[─━═\-–—│┌┐└┘├┤┬┴┼\s]+$")
_IDLE_PROMPT_RE = re.compile(r"^[>❯›](?:\s*(?:Auto mode:.*|Try\s+\".*\"))?$")
_IDLE_HINT_RE = re.compile(r"\?\s*for shortcuts\b", re.I)
_FOOTER_NOISE_RE = re.compile(
    r"^(?:how's the cli experience so far\?|\[1\]\s*good\b|\?\s*for shortcuts\b)"
    r"|\b(?:shift\+tab to cycle|auto\s*·)\b",
    re.I,
)
_TURN_BOUNDARY_RE = re.compile(r"^(?:[●○]\s+|[>❯›]\s+\S)")
_ACTIVE_SIGNAL_RE = re.compile(
    r"\b(?:esc to cancel|esc to interrupt)\b"
    r"|\b\d+\s+task\(s\)"
    r"|Press up to edit queued messages"
    r"|[⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏⣾⣽⣻⢿⡿⣟⣯⣷]"
    r"|●\s*\[\d{2}:\d{2}:\d{2}\][^\n]*\brunning\b"
    r"|\b(?:Running command|Reading file|Editing|Searching|Thinking|Generating)\.\.\.",
    re.I,
)

AUTH_PROMPT_RE = re.compile(
    r"Select login method"
    r"|You are currently not signed in"
    r"|↑/↓\s*Navigate\s*·\s*enter\s*Select"
    r"|\b(?:not logged in|login:\s*expired|please (?:sign|log) in|sign in with|re-?authenticate)\b"
    r"|\b(?:authentication (?:required|failed|error)|invalid api key|invalid_grant)\b"
    r"|\b(?:http\s+401|401\s+unauthorized|403\s+forbidden)\b"
    r"|Do you trust the files in this folder|Yes,\s*I trust this folder|Trust this folder",
    re.I,
)

HARD_STOP_RE = re.compile(
    r"\b(?:quota exceeded|insufficient_quota|exceeded your current quota|resource_exhausted)\b"
    r"|\b(?:billing|credit balance|out of credits|payment required|402\s+payment\s+required)\b"
    r"|\b(?:usage limit|plan limit|spend limit|limit reached|account suspended|subscription expired)\b",
    re.I,
)

_ERROR_ID_RE = re.compile(r"\bError ID:\s*([A-Za-z0-9_-]{8,})", re.I)

NETWORK_ERROR_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("network_issue", re.compile(r"there was a network issue connecting to the server", re.I)),
    ("context_deadline", re.compile(r"\b(?:context deadline exceeded|client\.timeout exceeded)\b", re.I)),
    ("socket_code", re.compile(r"\b(?:econnreset|etimedout|enotfound|eai_again|econnrefused|ehostunreach|enetunreach|epipe)\b", re.I)),
    ("socket_hangup", re.compile(r"\b(?:socket hang up|unexpected eof|broken pipe)\b", re.I)),
    ("fetch_failed", re.compile(r"\b(?:fetch failed|err_network|net::err_[a-z0-9_]+)\b", re.I)),
    ("network_error", re.compile(r"\bnetwork\s+(?:error|issue|failure|timeout|unreachable|changed|disconnect(?:ed)?)\b", re.I)),
    (
        "connection_error",
        re.compile(
            r"\bconnection\s+(?:reset|timed out|refused|closed|terminated|aborted|lost|error)\b"
            r"|\b(?:dial tcp|no such host|tls handshake timeout|i/o timeout|stream disconnected|request timed out|unable to connect|failed to connect)\b",
            re.I,
        ),
    ),
    (
        "http_5xx",
        re.compile(
            r"(?:status(?:\s+code)?|http|error|returned|response|upstream|gateway|service)[^\n]{0,48}\b(?:502|503|504)\b"
            r"|\b(?:502\s+bad\s+gateway|503\s+service\s+unavailable|504\s+gateway\s+time-?out)\b",
            re.I,
        ),
    ),
)


def _to_lines(pane: Sequence[str] | str | None) -> list[str]:
    if pane is None:
        return []
    if isinstance(pane, str):
        raw = pane.splitlines()
    else:
        raw = [str(ln) for ln in pane]
    return [ln.strip() for ln in raw if ln and ln.strip()]


def _now_utc(now: float | None = None) -> tuple[float, str]:
    ts = datetime.now(timezone.utc).timestamp() if now is None else float(now)
    iso = datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return ts, iso


def _parse_iso_ts(raw: str | None) -> float:
    s = (raw or "").strip()
    if not s:
        return 0.0
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except ValueError:
        return 0.0


def ensure_net_resume_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(NET_RESUME_SCHEMA_SQL)


def worker_state_key(host: str, session: str) -> str:
    return f"{(host or '').strip().lower()}:{(session or '').strip()}"


def is_auth_prompt(pane: Sequence[str] | str | None) -> bool:
    """True when the pane tail is sitting on an interactive login/auth/trust prompt."""
    nonempty = _to_lines(pane)
    if not nonempty:
        return False
    recent = nonempty[-15:]
    if any(_ACTIVE_SIGNAL_RE.search(ln) for ln in recent[-8:]):
        return False
    return any(AUTH_PROMPT_RE.search(ln) for ln in recent)


_LOGIN_AWAY_RE = re.compile(r"^(?:[⎿⏺●]\s*)?Not logged in · Please run /login$")
_LOGIN_AWAY_INPUT_RE = re.compile(r"^[>❯›](?:\s*(?:Once fixed, send a message|Try\s+\".*\"))?$")


def detect_login_away(pane: Sequence[str] | str | None) -> dict[str, Any] | None:
    """Detect a Claude session whose last turn ended at once with "Not logged in", its input line still empty."""
    content = [ln for ln in _to_lines(pane) if not _BOX_RULE_RE.fullmatch(ln)]
    at = next((i for i in range(len(content) - 1, -1, -1) if _LOGIN_AWAY_RE.match(content[i])), None)
    if at is None:
        return None
    after = content[at + 1:]
    asked = [ln for ln in after if re.match(r"^(?:[●○⏺]\s+|[>❯›])", ln)]
    if len(asked) != 1 or not _LOGIN_AWAY_INPUT_RE.match(asked[0]) or any(_ACTIVE_SIGNAL_RE.search(ln) for ln in after):
        return None
    return {"matched": True, "kind": LOGIN_AWAY, "error_id": "", "error_sig": LOGIN_AWAY, "excerpt": content[at]}


_DIALOG_CHOICE_RE = re.compile(r"^[>❯›]\s+(?:\d+\.\s+\S|(?:Yes|No)\b)")
_DIALOG_FOOTER_RE = re.compile(r"\besc to cancel\b|\benter (?:to )?(?:confirm|select)\b", re.I)


def detect_approval_prompt(pane: Sequence[str] | str | None) -> str:
    """What a session asks in the dialog that holds its screen, or "" when no dialog does.

    An open dialog replaces the input line, so its marked choice is the last marked line on the screen; a dialog
    quoted in the session's own output always has the input line below it. Its footer holds "esc to cancel", which
    elsewhere on the screen means the session is at work.
    """
    lines = _to_lines(pane)
    marked = next((i for i in range(len(lines) - 1, -1, -1) if re.match(r"^[>❯›](?:\s|$)", lines[i])), None)
    if marked is None or not _DIALOG_CHOICE_RE.match(lines[marked]):
        return ""
    if not any(_DIALOG_FOOTER_RE.search(ln) for ln in lines[marked + 1:][-3:]):
        return ""
    top = next((i for i in range(marked - 1, -1, -1) if re.fullmatch(r"[─━]{10,}", lines[i])), -1)
    asked = [ln for ln in lines[top + 1:marked] if not re.fullmatch(r"[─━═\-–—╌│┌┐└┘├┤┬┴┼\s]+", ln)]
    if not asked:
        return ""
    at = next((i for i in range(len(asked) - 1, -1, -1) if asked[i].endswith("?")), len(asked) - 1)
    question, about = asked[at], " | ".join(asked[:at] + asked[at + 1:])
    return f"{question[:120]} ({about[:160]})" if about else question[:120]


def detect_network_disconnect(pane: Sequence[str] | str | None) -> dict[str, Any] | None:
    """Detect whether a pane is parked at an idle prompt immediately after a transient network error.

    Returns a structured dict `{matched, kind, error_id, error_sig, excerpt}` or `None`.
    Strictly returns `None` for active panes, auth/login prompts, quota/billing hard stops,
    cleanly idle prompts, and historical network errors followed by subsequent work.
    """
    nonempty = _to_lines(pane)
    if not nonempty:
        return None
    if any(_ACTIVE_SIGNAL_RE.search(ln) for ln in nonempty[-12:]):
        return None
    recent_text = "\n".join(nonempty[-18:])
    if AUTH_PROMPT_RE.search(recent_text):
        return None

    content = [ln for ln in nonempty if not _BOX_RULE_RE.fullmatch(ln)]
    if not content:
        return None

    bottom = content[-5:]
    prompt_rel_idx: int | None = None
    for idx in range(len(bottom) - 1, -1, -1):
        if _IDLE_PROMPT_RE.match(bottom[idx]):
            prompt_rel_idx = idx
            break
    if prompt_rel_idx is None:
        return None
    has_shortcuts = any(_IDLE_HINT_RE.search(ln) for ln in bottom)
    if not (has_shortcuts or _IDLE_PROMPT_RE.match(bottom[-1])):
        return None

    prompt_abs_idx = len(content) - len(bottom) + prompt_rel_idx
    before_prompt = list(content[:prompt_abs_idx])
    while before_prompt and _FOOTER_NOISE_RE.search(before_prompt[-1]):
        before_prompt.pop()
    if not before_prompt:
        return None

    # Isolate only the trailing event since the last tool/thought/user-prompt boundary.
    final_rev: list[str] = []
    for ln in reversed(before_prompt[-12:]):
        if _TURN_BOUNDARY_RE.match(ln):
            break
        final_rev.append(ln)
    final_lines = list(reversed(final_rev))
    if not final_lines:
        return None

    # Only inspect the immediate tail above the prompt box (prevents matching stale scrollback).
    tail_lines = final_lines[-6:]
    tail_text = "\n".join(tail_lines)
    if AUTH_PROMPT_RE.search(tail_text) or HARD_STOP_RE.search(tail_text):
        return None
    # Also reject if the broader final event block indicates a quota/billing hard stop.
    event_text = "\n".join(final_lines)
    if HARD_STOP_RE.search(event_text):
        return None

    matched_kind = ""
    for kind, pat in NETWORK_ERROR_PATTERNS:
        if pat.search(tail_text):
            matched_kind = kind
            break
    if not matched_kind:
        return None

    err_ids = _ERROR_ID_RE.findall(event_text)
    error_id = err_ids[-1] if err_ids else ""
    if error_id:
        error_sig = f"error-id:{error_id}"
    else:
        norm = re.sub(r"\s+", " ", tail_text).strip().lower()
        error_sig = "net:" + hashlib.sha256(norm.encode("utf-8")).hexdigest()[:12]

    # Build a crisp one-line excerpt (preferring the actual error line over Error ID alone).
    excerpt_lines = [ln for ln in tail_lines if not _ERROR_ID_RE.fullmatch(ln.strip())]
    excerpt = " ".join(excerpt_lines[-2:] if excerpt_lines else tail_lines[-2:])
    excerpt = re.sub(r"\s+", " ", excerpt).strip()[:200]
    return {
        "matched": True,
        "kind": matched_kind,
        "error_id": error_id,
        "error_sig": error_sig,
        "excerpt": excerpt,
    }


def _append_log_event(log_path: Path | None, event: dict[str, Any]) -> None:
    if log_path is None:
        return
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with log_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(event, sort_keys=True) + "\n")
    except OSError:
        pass


def _record_event(
    conn: sqlite3.Connection,
    *,
    ts: str,
    host: str,
    worker: str,
    order_id: int | None,
    action: str,
    error_sig: str = "",
    error_kind: str = "",
    attempt_no: int = 0,
    detail: str = "",
    log_path: Path | None = None,
) -> None:
    with conn:
        conn.execute(
            """INSERT INTO worker_net_resume_events
               (ts, host, worker, order_id, action, error_sig, error_kind, attempt_no, detail)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (ts, host, worker, order_id, action, error_sig, error_kind, int(attempt_no), detail[:300]),
        )
    _append_log_event(
        log_path,
        {
            "ts": ts,
            "host": host,
            "worker": worker,
            "order_id": order_id,
            "action": action,
            "error_sig": error_sig,
            "error_kind": error_kind,
            "attempt_no": int(attempt_no),
            "detail": detail[:300],
        },
    )


def sweep_network_resumes(
    conn: sqlite3.Connection,
    *,
    candidates: Sequence[dict[str, Any]],
    host_capacities: dict[str, dict[str, Any]],
    send_local_fn: Callable[[str, str], str],
    enqueue_remote_fn: Callable[[sqlite3.Connection, str, str, str, dict[str, Any]], dict[str, Any]],
    pending_remote_sends: set[tuple[str, str]] | None = None,
    resume_prompt: str = RESUME_PROMPT,
    login_ready_fn: Callable[[], bool] = trust.login_keychain_ready,
    cooldown_sec: float | None = None,
    max_attempts: int | None = None,
    window_sec: float | None = None,
    max_window_attempts: int | None = None,
    dry_run: bool = False,
    now: float | None = None,
    log_path: Path | None = None,
) -> dict[str, Any]:
    """Deterministically inspect worker candidates and resume network-disconnected running orders.

    Each entry in `candidates` should contain:
      - `host` (str), `is_local` (bool)
      - `name` (short name), `session` (`w-<name>`)
      - `state` (`active`|`parked`|`exited`), `tail` (str)
      - `order` (dict | None, with `id`, `status`)
      - optional `exited` (bool), `killed` (bool), `handed_off` (bool)

    `host_capacities` maps `host.lower()` -> `evaluate_host_capacity(...)` dict.
    """
    ensure_net_resume_schema(conn)
    now_ts, now_iso = _now_utc(now)

    def _env_float(name: str, default: float) -> float:
        try:
            return max(0.0, float(os.environ.get(name, str(default))))
        except ValueError:
            return default

    def _env_int(name: str, default: int) -> int:
        try:
            return max(1, int(os.environ.get(name, str(default))))
        except ValueError:
            return default

    eff_cooldown = _env_float("BOARD_NET_RESUME_COOLDOWN_SEC", DEFAULT_COOLDOWN_SEC) if cooldown_sec is None else max(0.0, float(cooldown_sec))
    eff_max_att = _env_int("BOARD_NET_RESUME_MAX_ATTEMPTS", DEFAULT_MAX_ATTEMPTS) if max_attempts is None else max(1, int(max_attempts))
    eff_window = _env_float("BOARD_NET_RESUME_WINDOW_SEC", DEFAULT_WINDOW_SEC) if window_sec is None else max(60.0, float(window_sec))
    eff_max_win = _env_int("BOARD_NET_RESUME_MAX_WINDOW_ATTEMPTS", DEFAULT_MAX_WINDOW_ATTEMPTS) if max_window_attempts is None else max(eff_max_att, int(max_window_attempts))

    pending_sends = pending_remote_sends or set()
    remaining_slots: dict[str, int] = {}
    for hkey, cap in host_capacities.items():
        if cap and cap.get("eligible") and cap.get("has_headroom"):
            remaining_slots[hkey.lower()] = max(0, int(cap.get("free_worker_slots") or 0))
        else:
            remaining_slots[hkey.lower()] = 0

    resumed: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    reset_workers: list[str] = []
    errors: list[dict[str, Any]] = []

    for w in candidates:
        host = str(w.get("host") or "").strip()
        hkey = host.lower()
        short = str(w.get("name") or "").strip()
        sess = str(w.get("session") or (f"w-{short}" if short else "")).strip()
        if not host or not short or not sess:
            continue
        is_local = bool(w.get("is_local"))
        state = str(w.get("state") or "").strip().lower()
        tail = str(w.get("tail") or w.get("last_line") or "")
        order = w.get("order") if isinstance(w.get("order"), dict) else None
        order_id = int(order["id"]) if (order and order.get("id") is not None) else None
        order_status = str((order or {}).get("status") or "").strip().lower()
        wkey = worker_state_key(host, sess)

        if w.get("exited") or w.get("killed") or w.get("handed_off") or state == "exited":
            continue

        det = (detect_network_disconnect(tail) or detect_login_away(tail)) if state != "active" else None
        login_away = det is not None and det["kind"] == LOGIN_AWAY

        existing = conn.execute(
            "SELECT * FROM worker_net_resumes WHERE worker_key = ?",
            (wkey,),
        ).fetchone()

        # Progress reset: worker transitioned back to active (or cleanly parked with no network error).
        if det is None:
            if existing is not None and not dry_run:
                prev_att = int(existing["attempts"] or 0)
                prev_state = str(existing["last_seen_state"] or "")
                prev_sig = str(existing["last_error_sig"] or "")
                # Reset consecutive attempts once observed active or cleanly idle (not on auth prompts).
                clean_healthy = (state == "active") or (state == "parked" and not is_auth_prompt(tail))
                if clean_healthy and (prev_att > 0 or prev_sig or prev_state != state):
                    new_active_at = now_iso if state == "active" else str(existing["last_active_at"] or "")
                    with conn:
                        conn.execute(
                            """UPDATE worker_net_resumes
                               SET attempts = 0, last_error_sig = '', capped_logged_sig = '',
                                   last_seen_state = ?, last_active_at = ?, updated_at = ?
                               WHERE worker_key = ?""",
                            (state, new_active_at, now_iso, wkey),
                        )
                    if prev_att > 0:
                        reset_workers.append(wkey)
            continue

        # Only this computer's keychain can be asked.
        if login_away and not (is_local and login_ready_fn()):
            skipped.append({
                "host": host, "worker": sess, "order_id": order_id, "reason": LOGIN_AWAY,
                "error_sig": det["error_sig"], "error_kind": det["kind"],
            })
            continue

        # Worker IS parked with a transient disconnect. Verify order is actively running; the overlord, which has none,
        # still goes on after a lost login.
        if order_status != "running" and not (login_away and order is None):
            skipped.append({
                "host": host, "worker": sess, "order_id": order_id,
                "reason": "order_not_running" if order else "no_order",
                "order_status": order_status,
                "error_sig": det["error_sig"], "error_kind": det["kind"],
            })
            continue

        # Load & evaluate rolling window / cooldown / retry cap.
        attempts = int(existing["attempts"] or 0) if existing else 0
        win_attempts = int(existing["window_attempts"] or 0) if existing else 0
        win_started_iso = str(existing["window_started_at"] or "") if existing else ""
        last_att_iso = str(existing["last_attempt_at"] or "") if existing else ""
        capped_logged_sig = str(existing["capped_logged_sig"] or "") if existing else ""
        last_active_at = str(existing["last_active_at"] or "") if existing else ""

        win_started_ts = _parse_iso_ts(win_started_iso)
        last_att_ts = _parse_iso_ts(last_att_iso)
        if not win_started_ts or (now_ts - win_started_ts) >= eff_window:
            win_attempts = 0
            win_started_iso = now_iso
            if attempts >= eff_max_att and (not last_att_ts or (now_ts - last_att_ts) >= eff_window):
                attempts = 0

        if last_att_ts and (now_ts - last_att_ts) < eff_cooldown:
            rem = round(eff_cooldown - (now_ts - last_att_ts), 1)
            skipped.append({
                "host": host, "worker": sess, "order_id": order_id,
                "reason": "cooldown", "retry_after_sec": rem,
                "attempts": attempts, "window_attempts": win_attempts,
                "error_sig": det["error_sig"], "error_kind": det["kind"],
            })
            continue

        if attempts >= eff_max_att or win_attempts >= eff_max_win:
            cap_reason = "max_attempts" if attempts >= eff_max_att else "max_window_attempts"
            skipped.append({
                "host": host, "worker": sess, "order_id": order_id,
                "reason": "retry_cap", "cap_kind": cap_reason,
                "attempts": attempts, "window_attempts": win_attempts,
                "error_sig": det["error_sig"], "error_kind": det["kind"],
            })
            if not dry_run and capped_logged_sig != det["error_sig"]:
                with conn:
                    conn.execute(
                        """UPDATE worker_net_resumes
                           SET capped_logged_sig = ?, last_seen_state = 'parked', updated_at = ?
                           WHERE worker_key = ?""",
                        (det["error_sig"], now_iso, wkey),
                    )
                _record_event(
                    conn,
                    ts=now_iso, host=host, worker=sess, order_id=order_id,
                    action="skipped_cap", error_sig=det["error_sig"], error_kind=det["kind"],
                    attempt_no=attempts,
                    detail=f"auto-resume cap reached ({attempts}/{eff_max_att} consecutive, {win_attempts}/{eff_max_win}/h): {det['excerpt']}",
                    log_path=log_path,
                )
            continue

        # Check host readiness & active slot headroom.
        cap = host_capacities.get(hkey)
        if not cap:
            skipped.append({
                "host": host, "worker": sess, "order_id": order_id,
                "reason": "host_offline",
                "error_sig": det["error_sig"], "error_kind": det["kind"],
            })
            continue
        if not cap.get("eligible"):
            skipped.append({
                "host": host, "worker": sess, "order_id": order_id,
                "reason": "host_ineligible",
                "detail": str(cap.get("ineligible_reason") or "ineligible"),
                "error_sig": det["error_sig"], "error_kind": det["kind"],
            })
            continue
        if not cap.get("has_headroom") or remaining_slots.get(hkey, 0) <= 0:
            skipped.append({
                "host": host, "worker": sess, "order_id": order_id,
                "reason": "host_full",
                "active_workers": cap.get("active_workers"),
                "worker_cap": cap.get("worker_cap"),
                "user_active": bool(cap.get("user_active")),
                "error_sig": det["error_sig"], "error_kind": det["kind"],
            })
            continue

        if not is_local and (hkey, short) in pending_sends:
            skipped.append({
                "host": host, "worker": sess, "order_id": order_id,
                "reason": "already_queued",
                "error_sig": det["error_sig"], "error_kind": det["kind"],
            })
            continue

        next_att = attempts + 1
        next_win = win_attempts + 1
        entry = {
            "host": host,
            "worker": sess,
            "name": short,
            "order_id": order_id,
            "mode": "local" if is_local else "remote_queue",
            "attempt": next_att,
            "window_attempts": next_win,
            "error_sig": det["error_sig"],
            "error_kind": det["kind"],
            "excerpt": det["excerpt"],
        }

        if dry_run:
            remaining_slots[hkey] = max(0, remaining_slots.get(hkey, 0) - 1)
            entry["dry_run"] = True
            resumed.append(entry)
            continue

        prompt = LOGIN_RESUME_PROMPT if login_away else resume_prompt
        try:
            if is_local:
                send_local_fn(short, prompt)
                act_name = "resumed"
            else:
                qres = enqueue_remote_fn(
                    conn, host, short, prompt,
                    {"auto_resume": True, "error_sig": det["error_sig"], "error_kind": det["kind"], "order_id": order_id},
                )
                entry["action_uid"] = str((qres or {}).get("uid") or "")
                pending_sends.add((hkey, short))
                act_name = "queued"
        except Exception as exc:
            err_rec = {**entry, "error": str(exc)}
            errors.append(err_rec)
            _record_event(
                conn,
                ts=now_iso, host=host, worker=sess, order_id=order_id,
                action="error", error_sig=det["error_sig"], error_kind=det["kind"],
                attempt_no=attempts, detail=str(exc), log_path=log_path,
            )
            continue

        remaining_slots[hkey] = max(0, remaining_slots.get(hkey, 0) - 1)
        with conn:
            conn.execute(
                """INSERT INTO worker_net_resumes (
                       worker_key, host, worker, order_id, attempts, window_attempts,
                       window_started_at, last_attempt_at, last_error_sig, last_error_kind,
                       last_error_excerpt, last_seen_state, last_active_at, capped_logged_sig, updated_at
                   ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'resumed', ?, '', ?)
                   ON CONFLICT(worker_key) DO UPDATE SET
                       host=excluded.host, worker=excluded.worker, order_id=excluded.order_id,
                       attempts=excluded.attempts, window_attempts=excluded.window_attempts,
                       window_started_at=excluded.window_started_at, last_attempt_at=excluded.last_attempt_at,
                       last_error_sig=excluded.last_error_sig, last_error_kind=excluded.last_error_kind,
                       last_error_excerpt=excluded.last_error_excerpt, last_seen_state='resumed',
                       capped_logged_sig='', updated_at=excluded.updated_at""",
                (
                    wkey, host, sess, order_id, next_att, next_win,
                    win_started_iso, now_iso, det["error_sig"], det["kind"],
                    det["excerpt"], last_active_at, now_iso,
                ),
            )
        _record_event(
            conn,
            ts=now_iso, host=host, worker=sess, order_id=order_id,
            action=act_name, error_sig=det["error_sig"], error_kind=det["kind"],
            attempt_no=next_att,
            detail=f"{det['kind']} ({det['error_sig']}): {det['excerpt']}",
            log_path=log_path,
        )
        resumed.append(entry)

    return {
        "checked_at": now_iso,
        "dry_run": bool(dry_run),
        "resumed": resumed,
        "skipped": skipped,
        "reset": reset_workers,
        "errors": errors,
        "cooldown_sec": eff_cooldown,
        "max_attempts": eff_max_att,
        "window_sec": eff_window,
        "max_window_attempts": eff_max_win,
    }
