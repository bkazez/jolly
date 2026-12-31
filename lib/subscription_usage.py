"""Zero-probe cached AI subscription usage reader (Anthropic/Claude & Gemini).

Reads only local cache files written by `claude-usage` under `~/.cache/`
(overridable via `BOARD_USAGE_CACHE_DIR`):
  - claude-usage.json / claude-usage-history.jsonl / claude-usage-spend.json
  - gemini-usage.json / gemini-usage-history.jsonl / gemini-usage-spend.json

Never spawns `claude`, `agy`, or `claude-usage` and never runs an LLM probe.
"""
from __future__ import annotations

import json
import math
import os
import threading
import time
from pathlib import Path

WEEK = 7 * 86400
CACHE_TTL_SEC = 60.0
GEMINI_RESERVE_THRESHOLD = 0.90

_PROVIDERS = (
    ("plan", "spend", "claude"),
    ("gemini", "gemini_spend", "gemini"),
)

_LOCK = threading.Lock()
_MEM_CACHE: dict[str, tuple[float, tuple, dict]] = {}


def _cache_dir(cache_dir: str | os.PathLike | None = None) -> Path:
    raw = cache_dir if cache_dir is not None else os.environ.get("BOARD_USAGE_CACHE_DIR")
    if raw:
        return Path(raw).expanduser()
    return Path("~/.cache").expanduser()


def _is_num(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def has_active_week(reading) -> bool:
    return (
        isinstance(reading, dict)
        and _is_num(reading.get("seven_day"))
        and _is_num(reading.get("seven_day_resets"))
        and float(reading["seven_day_resets"]) > 0
    )


def _read_json(path: Path):
    try:
        with path.open("r", encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return None


def _pace(reading: dict, now: float) -> dict:
    used = float(reading["seven_day"])
    resets = float(reading["seven_day_resets"])
    start = resets - WEEK
    # When live, `now` sits inside [start, resets] (matching claude-usage).
    # For historical/synthetic fixtures outside that window, anchor at `reading["at"]` if valid.
    at_val = reading.get("at")
    ref_now = now
    if (ref_now < start or ref_now > resets) and _is_num(at_val) and start <= float(at_val) <= resets:
        ref_now = float(at_val)
    gone = min(1.0, max(1.0 / (7 * 24), 1.0 - (resets - ref_now) / WEEK))
    full = start + (ref_now - start) / used if used > 0 else None
    return {
        "week_gone": gone,
        "week_at_reset": used / gone,
        "week_full_at": full if full and full < resets else None,
    }


def _week_history(history_path: Path, start: float, resets: float) -> list[list[float]]:
    rows: list[list[float]] = []
    try:
        with history_path.open("r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    item = json.loads(line)
                except ValueError:
                    continue
                if isinstance(item, list) and len(item) >= 2 and _is_num(item[0]) and _is_num(item[1]):
                    at, used = float(item[0]), float(item[1])
                    if start <= at <= resets:
                        rows.append([at, used])
    except OSError:
        pass
    rows.sort(key=lambda r: r[0])
    return [[start, 0]] + rows


def _week_spend(spend_path: Path, start: float, resets: float) -> dict[str, float]:
    raw = _read_json(spend_path)
    if not isinstance(raw, dict):
        return {}
    totals: dict[int, float] = {}
    lo = start - 3600
    for seen in raw.values():
        if not isinstance(seen, dict):
            continue
        folders = seen.get("folders")
        if not isinstance(folders, dict):
            continue
        for hours in folders.values():
            if not isinstance(hours, dict):
                continue
            for h_str, w in hours.items():
                if not _is_num(w) or w <= 0:
                    continue
                try:
                    h = int(h_str)
                except (TypeError, ValueError):
                    continue
                if lo <= h <= resets:
                    totals[h] = totals.get(h, 0.0) + float(w)
    return {str(h): round(w, 2) for h, w in sorted(totals.items())}


def _files_signature(base: Path) -> tuple:
    sig = []
    for _, _, prefix in _PROVIDERS:
        for suffix in ("-usage.json", "-usage-history.jsonl", "-usage-spend.json"):
            p = base / f"{prefix}{suffix}"
            try:
                st = p.stat()
                sig.append((st.st_mtime_ns, st.st_size))
            except OSError:
                sig.append(None)
    return tuple(sig)


def _read_provider(base: Path, prefix: str, now: float) -> tuple[dict | None, dict[str, float]]:
    reading = _read_json(base / f"{prefix}-usage.json")
    if not has_active_week(reading):
        return None, {}
    resets = float(reading["seven_day_resets"])
    start = resets - WEEK
    out = {
        "seven_day": float(reading["seven_day"]),
        "seven_day_resets": resets,
        "status": reading.get("status"),
        "overage": bool(reading.get("overage")),
        **_pace(reading, now),
        "week_history": _week_history(base / f"{prefix}-usage-history.jsonl", start, resets),
    }
    if _is_num(reading.get("at")):
        out["at"] = float(reading["at"])
    if _is_num(reading.get("five_hour")):
        out["five_hour"] = float(reading["five_hour"])
    if _is_num(reading.get("five_hour_resets")) and float(reading["five_hour_resets"]) > 0:
        out["five_hour_resets"] = float(reading["five_hour_resets"])
    spend = _week_spend(base / f"{prefix}-usage-spend.json", start, resets)
    return out, spend


def collect_usage(*, cache_dir: str | os.PathLike | None = None, now: float | None = None, use_cache: bool = True) -> dict:
    """Return cached active subscription usage for Anthropic (`plan`) and Gemini (`gemini`).

    Returns `{}` when no active subscription reading exists or cache files are absent.
    """
    base = _cache_dir(cache_dir)
    key = str(base)
    now_ts = time.time() if now is None else float(now)
    sig = _files_signature(base)
    if use_cache and now is None:
        with _LOCK:
            hit = _MEM_CACHE.get(key)
            if hit and hit[1] == sig and (now_ts - hit[0]) < CACHE_TTL_SEC:
                return hit[2]
    payload: dict = {}
    for plan_key, spend_key, prefix in _PROVIDERS:
        plan, spend = _read_provider(base, prefix, now_ts)
        if plan is not None:
            payload[plan_key] = plan
            payload[spend_key] = spend
    if use_cache and now is None:
        with _LOCK:
            _MEM_CACHE[key] = (now_ts, sig, payload)
    return payload


def preferred_spawn_tool(
    *,
    cache_dir: str | os.PathLike | None = None,
    now: float | None = None,
    use_cache: bool = True,
    reserve_threshold: float = GEMINI_RESERVE_THRESHOLD,
) -> str:
    """Return 'claude' once Gemini 7-day usage reaches the reserve threshold (90%), else 'agy'."""
    usage = collect_usage(cache_dir=cache_dir, now=now, use_cache=use_cache)
    gemini = usage.get("gemini")
    if isinstance(gemini, dict) and _is_num(gemini.get("seven_day")):
        if float(gemini["seven_day"]) >= float(reserve_threshold):
            return "claude"
    return "agy"
