"""Deterministic deadline parsing, urgency classification, and priority ranking.

Shared by `simq`, `board`, `dispatch`, and `brain` so every queue and task picker
agrees on when a deadline is due, how much slack remains, and why deadline-bound
work outranks open-ended background work.
"""
from __future__ import annotations

import math
import re
import time
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

TZ_ALIASES = {
    "UTC": "UTC",
    "Z": "UTC",
    "GMT": "UTC",
    "CET": "Europe/Berlin",
    "CEST": "Europe/Berlin",
    "EUROPE": "Europe/Berlin",
    "EUROPE/CENTRAL": "Europe/Berlin",
    "EET": "Europe/Athens",
    "EEST": "Europe/Athens",
    "WET": "Europe/London",
    "BST": "Europe/London",
    "UK": "Europe/London",
    "PST": "America/Los_Angeles",
    "PDT": "America/Los_Angeles",
    "PT": "America/Los_Angeles",
    "PACIFIC": "America/Los_Angeles",
    "MST": "America/Denver",
    "MDT": "America/Denver",
    "MT": "America/Denver",
    "CST": "America/Chicago",
    "CDT": "America/Chicago",
    "CT": "America/Chicago",
    "EST": "America/New_York",
    "EDT": "America/New_York",
    "ET": "America/New_York",
    "EASTERN": "America/New_York",
}

_REL_RE = re.compile(
    r"^(?:\+|in\s+)(?:(?P<d>\d+)d)?\s*(?:(?P<h>\d+)h)?\s*(?:(?P<m>\d+)m)?\s*(?:(?P<s>\d+)s)?$",
    re.I,
)
_WALL_RE = re.compile(
    r"^(?:(?P<day>today|tomorrow)\s+)?"
    r"(?P<hour>\d{1,2})(?::(?P<min>\d{2}))?(?::(?P<sec>\d{2}))?\s*(?P<ampm>am|pm)?"
    r"(?:\s+(?P<tz>[A-Za-z0-9_/+:-]+))?$",
    re.I,
)
_DATE_TIME_TZ_RE = re.compile(
    r"^(?P<date>\d{4}-\d{2}-\d{2})[T\s]+(?P<hour>\d{1,2}):(?P<min>\d{2})(?::(?P<sec>\d{2}))?\s*(?P<ampm>am|pm)?"
    r"(?:\s+(?P<tz>[A-Za-z_][A-Za-z0-9_/+:-]*))?$",
    re.I,
)

SIMQ_CRITICAL_DUE_SEC = 2 * 3600
SIMQ_CRITICAL_SLACK_SEC = 1 * 3600
SIMQ_SOON_DUE_SEC = 6 * 3600
SIMQ_SOON_SLACK_SEC = 3 * 3600

TASK_CRITICAL_DUE_SEC = 4 * 3600
TASK_UPCOMING_DUE_SEC = 24 * 3600


def _resolve_tz(tz_name: str | None):
    if not tz_name:
        return datetime.now().astimezone().tzinfo
    cleaned = tz_name.strip()
    mapped = TZ_ALIASES.get(cleaned.upper(), cleaned)
    try:
        return ZoneInfo(mapped)
    except (ZoneInfoNotFoundError, KeyError, ValueError) as exc:
        raise ValueError(f"unknown timezone: {tz_name!r}") from exc


def _to_24h(hour: int, ampm: str | None) -> int:
    if ampm:
        ap = ampm.lower()
        if hour < 1 or hour > 12:
            raise ValueError(f"invalid 12-hour clock hour: {hour}")
        if ap == "am":
            return 0 if hour == 12 else hour
        return 12 if hour == 12 else hour + 12
    if hour < 0 or hour > 23:
        raise ValueError(f"invalid 24-hour clock hour: {hour}")
    return hour


def parse_iso_ts(iso: str | None) -> float | None:
    """Parse an ISO-8601 timestamp into UTC epoch seconds, or None if empty/invalid."""
    text = (iso or "").strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def parse_deadline(spec: str, *, now: float | None = None) -> str:
    """Normalize a deadline spec into canonical UTC ISO-8601 (`YYYY-MM-DDTHH:MM:SSZ`).

    Accepts:
      - relative offsets: `+90m`, `+2h`, `+1h30m`, `+2d`, `in 45m`
      - ISO-8601 timestamps: `2026-12-26T21:00Z`, `2026-12-26T22:00+01:00`
      - date + time + optional zone: `2026-12-26 22:00 Europe/Berlin`, `2026-12-26 10pm CET`
      - wall-clock + optional zone: `22:00 Europe/Berlin`, `10pm CET`, `10pm Europe`, `tomorrow 09:00 PST`
    """
    raw = (spec or "").strip()
    if not raw:
        return ""
    now_ts = time.time() if now is None else float(now)
    now_utc = datetime.fromtimestamp(now_ts, tz=timezone.utc)

    m = _REL_RE.match(raw)
    if m and any(m.group(k) for k in ("d", "h", "m", "s")):
        delta = timedelta(
            days=int(m.group("d") or 0),
            hours=int(m.group("h") or 0),
            minutes=int(m.group("m") or 0),
            seconds=int(m.group("s") or 0),
        )
        return (now_utc + delta).strftime("%Y-%m-%dT%H:%M:%SZ")

    # Strict ISO-8601 (with Z or numeric offset)
    iso_candidate = raw[:-1] + "+00:00" if raw.endswith(("Z", "z")) else raw
    if re.match(r"^\d{4}-\d{2}-\d{2}[T\s]\d{2}:\d{2}(?::\d{2})?(?:\.\d+)?(?:[+-]\d{2}:?\d{2})?$", iso_candidate):
        try:
            dt = datetime.fromisoformat(iso_candidate)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=datetime.now().astimezone().tzinfo)
            return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        except ValueError:
            pass

    m = _DATE_TIME_TZ_RE.match(raw)
    if m:
        tz = _resolve_tz(m.group("tz"))
        hour = _to_24h(int(m.group("hour")), m.group("ampm"))
        minute = int(m.group("min"))
        second = int(m.group("sec") or 0)
        y, mo, d = (int(x) for x in m.group("date").split("-"))
        dt = datetime(y, mo, d, hour, minute, second, tzinfo=tz)
        return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    m = _WALL_RE.match(raw)
    if m and (m.group("min") is not None or m.group("ampm") is not None or m.group("tz") is not None or m.group("day") is not None):
        tz = _resolve_tz(m.group("tz"))
        hour = _to_24h(int(m.group("hour")), m.group("ampm"))
        minute = int(m.group("min") or 0)
        second = int(m.group("sec") or 0)
        local_now = now_utc.astimezone(tz)
        dt = local_now.replace(hour=hour, minute=minute, second=second, microsecond=0)
        day_word = (m.group("day") or "").lower()
        if day_word == "tomorrow":
            dt += timedelta(days=1)
        elif not day_word and (local_now - dt).total_seconds() > 6 * 3600:
            # A wall-clock time more than 6h earlier today refers to tomorrow (e.g. `09:00 CET` at 22:00 CET);
            # a recently missed time stays today so an already-missed deadline remains overdue.
            dt += timedelta(days=1)
        return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    raise ValueError(f"cannot parse deadline: {spec!r} (examples: '2026-12-26T21:00Z', '10pm Europe/Berlin', '22:00 CET', '+90m')")


def deadline_metrics(due_at: str | None, *, now: float | None = None, est_sec: float = 0.0) -> dict:
    """Compute remaining time, slack, urgency band, and simq floor priority for a deadline."""
    iso = (due_at or "").strip()
    due_ts = parse_iso_ts(iso)
    if due_ts is None:
        return {
            "due_at": "",
            "due_ts": None,
            "due_in_sec": None,
            "due_in_min": None,
            "slack_sec": None,
            "urgency": "none",
            "simq_band": 0,
            "simq_floor_priority": None,
        }
    now_ts = time.time() if now is None else float(now)
    due_in = due_ts - now_ts
    slack = due_in - max(0.0, float(est_sec or 0.0))
    if due_in <= 0:
        urgency, band, floor = "overdue", 2, "urgent"
    elif due_in <= SIMQ_CRITICAL_DUE_SEC or slack <= SIMQ_CRITICAL_SLACK_SEC:
        urgency, band, floor = "critical", 2, "urgent"
    elif due_in <= SIMQ_SOON_DUE_SEC or slack <= SIMQ_SOON_SLACK_SEC:
        urgency, band, floor = "soon", 1, "high"
    elif due_in <= TASK_UPCOMING_DUE_SEC:
        urgency, band, floor = "upcoming", 0, None
    else:
        urgency, band, floor = "scheduled", 0, None
    return {
        "due_at": iso,
        "due_ts": due_ts,
        "due_in_sec": round(due_in, 1),
        "due_in_min": int(math.floor(due_in / 60.0)),
        "slack_sec": round(slack, 1),
        "urgency": urgency,
        "simq_band": band,
        "simq_floor_priority": floor,
    }


def format_duration_short(sec: float) -> str:
    s = max(0, int(abs(sec)))
    if s >= 48 * 3600:
        return f"{s // 86400}d{(s % 86400) // 3600:02d}h"
    if s >= 3600:
        return f"{s // 3600}h{(s % 3600) // 60:02d}m"
    if s >= 60:
        return f"{s // 60}m"
    return f"{s}s"


def format_due(due_at: str | None, *, now: float | None = None) -> str:
    m = deadline_metrics(due_at, now=now)
    if m["due_in_sec"] is None:
        return ""
    dur = format_duration_short(m["due_in_sec"])
    if m["due_in_sec"] <= 0:
        return f"OVERDUE {dur}"
    return f"due in {dur}"


def task_priority_key(task: dict, *, focus: bool = False, now: float | None = None) -> tuple:
    """Global deterministic sort key (smaller = higher priority) for board tasks and brain next.

    Ordering guarantees:
      0. Overdue or imminent deadline (<=4h) — earliest due_ts first (outranks open-ended focus!)
      1. Upcoming deadline (<=24h) — earliest due_ts first (outranks open-ended focus!)
      2. Open-ended focus-project work (`gives` first, then task id)
      3. Scheduled future deadline (>24h) — earliest due_ts first
      4. Open-ended background work (`gives` first, then task id)
    """
    due_at = (task.get("due_at") or "").strip() if hasattr(task, "get") else (task["due_at"] or "").strip()
    gives = bool((task.get("gives") or "") if hasattr(task, "get") else (task["gives"] or ""))
    tid = int((task.get("id") or 0) if hasattr(task, "get") else (task["id"] or 0))
    m = deadline_metrics(due_at, now=now)
    due_ts = m["due_ts"]
    if due_ts is not None:
        due_in = m["due_in_sec"]
        if due_in <= TASK_CRITICAL_DUE_SEC:
            band = 0
        elif due_in <= TASK_UPCOMING_DUE_SEC:
            band = 1
        else:
            band = 3
        return (band, due_ts, not gives, tid)
    return (2 if focus else 4, float("inf"), not gives, tid)
