"""Apple Push Notification service (APNs) delivery for Continuo evaluation mode.

Zero external dependencies: signs ES256 provider JWTs via `openssl` and posts
HTTP/2 alerts via `curl --http2` (matching tournee/lib/itin/push.py).

Features:
- Stores Continuo iOS device tokens in `push_devices` (`board.db`).
- Sends neutral, plain-English, zero-priming evaluation alerts whenever a new
  mix or blind A/B lands on Ben's plate (`board share`, `board ci`,
  `continuo.fm` attention events/sync).
- Strict deduplication via `push_deliveries` + `apns-collapse-id` so repeated
  syncs NEVER spam duplicates.
- Automatic HTTP 410 / `Unregistered` / `BadDeviceToken` token pruning.
"""
from __future__ import annotations

import base64
import contextlib
import hashlib
import json
import os
import re
import sqlite3
import subprocess
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

DEFAULT_TEAM_ID = "VQ6TS4BXMZ"
DEFAULT_TOPIC = "com.impulsearc.Continuo"
DEFAULT_KEY_ID = "477AG4C45P"
DEFAULT_KEY_PATH = Path("~/Projects/credentials/travel-agent/AuthKey_477AG4C45P.p8").expanduser()
DEFAULT_BOARD_DB = Path("~/.local/state/board/board.db").expanduser()

HOSTS = {
    "production": "api.push.apple.com",
    "sandbox": "api.sandbox.push.apple.com",
    "development": "api.sandbox.push.apple.com",
}

DEAD_REASONS = {"Unregistered", "BadDeviceToken", "DeviceTokenNotForTopic"}
EVALUATION_KINDS = {"audio_review", "mix_sentinel", "share_review"}

APNS_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS push_devices (
    token       TEXT PRIMARY KEY,
    environment TEXT NOT NULL DEFAULT 'production',
    bundle_id   TEXT NOT NULL DEFAULT 'com.impulsearc.Continuo',
    updated_at  TEXT NOT NULL,
    last_error  TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS push_deliveries (
    dedup_key      TEXT PRIMARY KEY,
    kind           TEXT NOT NULL DEFAULT 'evaluation',
    attention_uid  TEXT NOT NULL DEFAULT '',
    post_id        INTEGER,
    review_item_id INTEGER,
    title          TEXT NOT NULL DEFAULT '',
    body           TEXT NOT NULL DEFAULT '',
    phones_sent    INTEGER NOT NULL DEFAULT 0,
    pushed_at      TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_push_deliveries_pushed_at
    ON push_deliveries(pushed_at DESC);
"""

# Optional test hook: `(device_dict, payload_dict, collapse_id) -> (status_int, reason_str)`.
_TEST_SENDER: Callable[[dict, dict, str], tuple[int, str]] | None = None
_TOKEN_CACHE: dict[str, object] = {"at": 0.0, "jwt": None, "key_id": ""}


def now_utc() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def ensure_apns_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(APNS_SCHEMA_SQL)


def set_test_sender(fn: Callable[[dict, dict, str], tuple[int, str]] | None) -> None:
    global _TEST_SENDER
    _TEST_SENDER = fn


def _is_isolated_test_db() -> bool:
    raw = (os.environ.get("BOARD_DB") or "").strip()
    if not raw:
        return False
    try:
        return Path(raw).expanduser().resolve() != DEFAULT_BOARD_DB.resolve()
    except OSError:
        return True


def load_config() -> dict[str, str] | None:
    if os.environ.get("BOARD_NO_APNS") == "1":
        return None
    team_id = (os.environ.get("APNS_TEAM_ID") or DEFAULT_TEAM_ID).strip()
    topic = (os.environ.get("APNS_TOPIC") or DEFAULT_TOPIC).strip()
    key_pem = (os.environ.get("APNS_KEY") or "").strip()
    key_path = (os.environ.get("APNS_KEY_PATH") or "").strip()
    key_id = (os.environ.get("APNS_KEY_ID") or "").strip()

    if not key_pem and not key_path and not _is_isolated_test_db():
        if DEFAULT_KEY_PATH.is_file():
            key_path = str(DEFAULT_KEY_PATH)
            if not key_id:
                key_id = DEFAULT_KEY_ID

    if not key_pem and key_path:
        p = Path(key_path).expanduser()
        if p.is_file():
            with contextlib.suppress(OSError):
                key_pem = p.read_text(encoding="utf-8").strip()
            if not key_id:
                m = re.search(r"AuthKey_([A-Z0-9]{10})\.p8$", p.name)
                if m:
                    key_id = m.group(1)

    if not (key_pem and key_id and team_id and topic):
        return None
    return {
        "key_pem": key_pem.replace("\\n", "\n"),
        "key_id": key_id,
        "team_id": team_id,
        "topic": topic,
    }


def configured() -> bool:
    return _TEST_SENDER is not None or load_config() is not None


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _der_to_raw(sig: bytes) -> bytes:
    """Convert OpenSSL ASN.1 DER ECDSA signature into raw 64-byte r||s for ES256 JWT."""
    if not sig or sig[0] != 0x30:
        raise ValueError("invalid DER signature")
    i = 2 if sig[1] < 0x80 else 2 + (sig[1] & 0x7F)
    out = b""
    for _ in range(2):
        if sig[i] != 0x02:
            raise ValueError("invalid DER integer")
        n = sig[i + 1]
        out += sig[i + 2:i + 2 + n].lstrip(b"\x00").rjust(32, b"\x00")
        i += 2 + n
    return out


def provider_token(cfg: dict[str, str]) -> str:
    now = time.time()
    if (
        _TOKEN_CACHE["jwt"]
        and _TOKEN_CACHE["key_id"] == cfg["key_id"]
        and 0 <= (now - float(_TOKEN_CACHE["at"])) < 3000
    ):
        return str(_TOKEN_CACHE["jwt"])
    head = _b64(json.dumps({"alg": "ES256", "kid": cfg["key_id"]}, separators=(",", ":")).encode())
    body = _b64(json.dumps({"iss": cfg["team_id"], "iat": int(now)}, separators=(",", ":")).encode())
    signing_input = f"{head}.{body}".encode("ascii")
    with tempfile.NamedTemporaryFile("w", suffix=".p8", delete=True) as kf:
        kf.write(cfg["key_pem"])
        kf.flush()
        proc = subprocess.run(
            ["openssl", "dgst", "-sha256", "-sign", kf.name],
            input=signing_input,
            capture_output=True,
            check=True,
            timeout=10,
        )
    jwt = f"{head}.{body}.{_b64(_der_to_raw(proc.stdout))}"
    _TOKEN_CACHE.update(at=now, jwt=jwt, key_id=cfg["key_id"])
    return jwt


def normalize_environment(raw: str | None) -> str:
    val = str(raw or "production").strip().lower()
    if val in ("sandbox", "development", "dev", "debug"):
        return "sandbox"
    return "production"


def register_device(
    conn: sqlite3.Connection,
    token: str,
    *,
    environment: str = "production",
    bundle_id: str = DEFAULT_TOPIC,
) -> dict:
    clean_tok = re.sub(r"[^0-9a-fA-F]", "", str(token or "").strip()).lower()
    if len(clean_tok) < 32 or len(clean_tok) > 256:
        raise ValueError("invalid APNs device token")
    env = normalize_environment(environment)
    bid = str(bundle_id or DEFAULT_TOPIC).strip()[:120] or DEFAULT_TOPIC
    ts = now_utc()
    ensure_apns_schema(conn)
    with conn:
        conn.execute(
            """INSERT INTO push_devices (token, environment, bundle_id, updated_at, last_error)
               VALUES (?, ?, ?, ?, '')
               ON CONFLICT(token) DO UPDATE SET
                   environment = excluded.environment,
                   bundle_id = excluded.bundle_id,
                   updated_at = excluded.updated_at,
                   last_error = ''""",
            (clean_tok, env, bid, ts),
        )
    return {
        "token": clean_tok,
        "environment": env,
        "bundle_id": bid,
        "updated_at": ts,
    }


def unregister_device(conn: sqlite3.Connection, token: str) -> bool:
    clean_tok = re.sub(r"[^0-9a-fA-F]", "", str(token or "").strip()).lower()
    if not clean_tok:
        return False
    ensure_apns_schema(conn)
    with conn:
        cur = conn.execute("DELETE FROM push_devices WHERE token = ?", (clean_tok,))
    return cur.rowcount > 0


def list_devices(conn: sqlite3.Connection, *, bundle_id: str | None = None) -> list[dict]:
    with contextlib.suppress(sqlite3.OperationalError):
        if bundle_id:
            rows = conn.execute(
                "SELECT * FROM push_devices WHERE bundle_id = ? ORDER BY updated_at DESC",
                (bundle_id,),
            ).fetchall()
        else:
            rows = conn.execute("SELECT * FROM push_devices ORDER BY updated_at DESC").fetchall()
        return [dict(r) for r in rows]
    return []


def _linked_post_id(item: dict) -> int:
    pl = item.get("payload") if isinstance(item.get("payload"), dict) else {}
    for raw in (
        pl.get("post_id"),
        (pl.get("reply_context") or {}).get("post_id") if isinstance(pl.get("reply_context"), dict) else None,
    ):
        if raw is not None and not isinstance(raw, bool):
            with contextlib.suppress(TypeError, ValueError):
                pid = int(raw)
                if pid > 0:
                    return pid
    for cand in (item.get("source_ref"), item.get("subject_key"), pl.get("source_id")):
        m = re.match(r"^(?:board:)?post:(\d+)$", str(cand or "").strip(), re.I)
        if m:
            return int(m.group(1))
    return 0


def is_evaluation_item(item: dict | None) -> bool:
    """True only for mixes / blind A/B listening tests (never ordinary text posts)."""
    if not isinstance(item, dict):
        return False
    if str(item.get("status") or "open").lower() != "open":
        return False
    kind = str(item.get("kind") or "").strip().lower()
    src = str(item.get("source_system") or "").strip().lower()
    pl = item.get("payload") if isinstance(item.get("payload"), dict) else {}
    if src == "continuo.fm":
        return True
    if kind in ("audio_review", "mix_sentinel"):
        return True
    if kind == "share_review" and bool(pl.get("has_audio")):
        return True
    if bool(pl.get("has_audio")) and src == "jolly":
        return True
    return False


def _clean_eval_title(raw_title: str) -> str:
    try:
        import continuo_review
        cleaned = continuo_review.clean_plain_title(raw_title)
    except Exception:
        cleaned = str(raw_title or "").strip()
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if len(cleaned) > 90:
        cleaned = cleaned[:89].rstrip() + "…"
    return cleaned or "New mix"


def build_evaluation_push(item: dict, *, badge: int | None = None) -> tuple[str, str, dict]:
    """Build `(dedup_key, collapse_id, apns_payload)` with neutral, zero-priming text."""
    uid = str(item.get("uid") or "").strip()
    pl = item.get("payload") if isinstance(item.get("payload"), dict) else {}
    post_id = _linked_post_id(item)
    review_item_id = None
    for cand in (pl.get("review_item_id"), pl.get("item_id")):
        if cand is not None and not isinstance(cand, bool):
            with contextlib.suppress(TypeError, ValueError):
                v = int(cand)
                if v > 0:
                    review_item_id = v
                    break

    is_blind = bool(pl.get("blind") or pl.get("ab"))
    title = _clean_eval_title(str(item.get("title") or ""))
    body = "New blind A/B ready to evaluate" if is_blind else "New mix ready to evaluate"

    # Canonical dedup key so board share + continuo.fm sync for the same mix emit ONE push.
    if post_id > 0:
        dedup_key = f"eval:post:{post_id}"
    elif pl.get("continuo_uid"):
        dedup_key = f"eval:continuo:{pl['continuo_uid']}"
    elif review_item_id:
        dedup_key = f"eval:review:{review_item_id}"
    else:
        subj = str(item.get("subject_key") or "").strip()
        dedup_key = f"eval:uid:{uid}" if not subj else f"eval:subj:{subj}:{item.get('created_at') or uid}"

    collapse_id = "eval-" + hashlib.sha256(dedup_key.encode("utf-8")).hexdigest()[:32]

    share_slug = str(pl.get("share_slug") or pl.get("slug") or "").strip()
    aps: dict = {
        "alert": {"title": title, "body": body},
        "sound": "default",
    }
    if badge is not None and badge >= 0:
        aps["badge"] = int(badge)

    payload: dict = {
        "aps": aps,
        "type": "evaluation",
        "kind": "evaluation",
        "attention_uid": uid,
    }
    if post_id > 0:
        payload["post_id"] = post_id
    if review_item_id is not None:
        payload["review_item_id"] = review_item_id
    if share_slug:
        payload["share_slug"] = share_slug
    if is_blind:
        payload["blind"] = True

    return dedup_key, collapse_id, payload


def send_one(device: dict, payload: dict, collapse_id: str, cfg: dict[str, str]) -> tuple[int, str]:
    host = HOSTS.get(normalize_environment(device.get("environment")), HOSTS["production"])
    topic = str(device.get("bundle_id") or cfg["topic"] or DEFAULT_TOPIC).strip()
    cmd = [
        "curl", "-sS", "--http2", "--max-time", "10",
        "-o", "-", "-w", "\n%{http_code}",
        "-H", f"authorization: bearer {provider_token(cfg)}",
        "-H", f"apns-topic: {topic}",
        "-H", "apns-push-type: alert",
        "-H", "apns-priority: 10",
    ]
    if collapse_id:
        cmd.extend(["-H", f"apns-collapse-id: {collapse_id[:64]}"])
    cmd.extend(["--data-binary", "@-", f"https://{host}/3/device/{device['token']}"])
    try:
        proc = subprocess.run(
            cmd,
            input=json.dumps(payload).encode("utf-8"),
            capture_output=True,
            timeout=12,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 0, str(exc)[:200]
    parts = proc.stdout.decode(errors="replace").rsplit("\n", 1)
    status = int(parts[-1]) if parts[-1].isdigit() else 0
    reason = ""
    if len(parts) > 1 and parts[0].strip():
        try:
            reason = str(json.loads(parts[0]).get("reason") or "")
        except ValueError:
            reason = parts[0][:100]
    return status, reason or proc.stderr.decode(errors="replace").strip()[:200]


def notify_evaluation_item(
    conn: sqlite3.Connection,
    item: dict | None,
    *,
    sender: Callable[[dict, dict, str], tuple[int, str]] | None = None,
) -> dict:
    """Send an APNs alert for a newly arrived evaluation mix/blind A/B, with
    strict deduplication and automatic HTTP 410 token pruning."""
    if not is_evaluation_item(item):
        return {"ok": True, "skipped": "not_evaluation", "sent": 0}
    ensure_apns_schema(conn)

    badge = None
    with contextlib.suppress(sqlite3.OperationalError):
        row = conn.execute(
            """SELECT COUNT(*) FROM attention_items
               WHERE status = 'open'
                 AND (source_system = 'continuo.fm' OR kind IN ('audio_review', 'mix_sentinel'))"""
        ).fetchone()
        if row:
            badge = int(row[0])

    dedup_key, collapse_id, payload = build_evaluation_push(item, badge=badge)

    existing = conn.execute(
        "SELECT pushed_at FROM push_deliveries WHERE dedup_key = ?",
        (dedup_key,),
    ).fetchone()
    if existing:
        return {"ok": True, "skipped": "duplicate", "dedup_key": dedup_key, "sent": 0}

    devices = list_devices(conn)
    if not devices:
        return {"ok": True, "skipped": "no_devices", "dedup_key": dedup_key, "sent": 0}

    eff_sender = sender or _TEST_SENDER
    cfg = None
    if eff_sender is None:
        cfg = load_config()
        if not cfg:
            return {"ok": True, "skipped": "not_configured", "dedup_key": dedup_key, "sent": 0}

    sent = 0
    pruned: list[str] = []
    results: list[dict] = []
    for dev in devices:
        if eff_sender is not None:
            status, reason = eff_sender(dev, payload, collapse_id)
        else:
            status, reason = send_one(dev, payload, collapse_id, cfg)  # type: ignore[arg-type]
        results.append({"token": dev["token"][:8], "status": status, "reason": reason})
        if status == 200:
            sent += 1
            if dev.get("last_error"):
                with conn:
                    conn.execute("UPDATE push_devices SET last_error = '' WHERE token = ?", (dev["token"],))
        elif status == 410 or reason in DEAD_REASONS:
            with conn:
                conn.execute("DELETE FROM push_devices WHERE token = ?", (dev["token"],))
            pruned.append(dev["token"])
        else:
            err_msg = f"HTTP {status} {reason}".strip()[:240]
            with conn:
                conn.execute(
                    "UPDATE push_devices SET last_error = ?, updated_at = ? WHERE token = ?",
                    (err_msg, now_utc(), dev["token"]),
                )

    ts = now_utc()
    alert = (payload.get("aps") or {}).get("alert") or {}
    with conn:
        conn.execute(
            """INSERT OR IGNORE INTO push_deliveries (
                dedup_key, kind, attention_uid, post_id, review_item_id,
                title, body, phones_sent, pushed_at
            ) VALUES (?, 'evaluation', ?, ?, ?, ?, ?, ?, ?)""",
            (
                dedup_key,
                str(payload.get("attention_uid") or ""),
                payload.get("post_id"),
                payload.get("review_item_id"),
                str(alert.get("title") or ""),
                str(alert.get("body") or ""),
                sent,
                ts,
            ),
        )
    return {
        "ok": True,
        "dedup_key": dedup_key,
        "collapse_id": collapse_id,
        "sent": sent,
        "pruned": pruned,
        "results": results,
    }
