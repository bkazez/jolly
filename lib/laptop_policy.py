"""Shared overnight-only laptop compute policy (#7472).

Ben may grab his laptop and walk out the door at a moment's notice during the day.
Non-homebase laptops may only accept overflow workers or Mix CI tasks overnight
while plugged in on AC (default 22:00-07:00 local laptop time; blocked 07:00-22:00).
"""
from __future__ import annotations

import os
from datetime import datetime
from typing import Any

DEFAULT_OVERNIGHT_START_HOUR = 22  # 22:00 local
DEFAULT_OVERNIGHT_END_HOUR = 7     # 07:00 local


def laptop_overnight_window() -> tuple[int, int]:
    """Return (start_hour, end_hour) in 0..23 for allowed overnight laptop compute."""
    def _parse_hour(env_key: str, default: int) -> int:
        raw = os.environ.get(env_key, "").strip()
        if not raw:
            return default
        try:
            v = int(raw)
            if 0 <= v <= 23:
                return v
        except ValueError:
            pass
        return default

    return (
        _parse_hour("BOARD_LAPTOP_OVERNIGHT_START_HOUR", DEFAULT_OVERNIGHT_START_HOUR),
        _parse_hour("BOARD_LAPTOP_OVERNIGHT_END_HOUR", DEFAULT_OVERNIGHT_END_HOUR),
    )


def resolve_local_hour(host_load: dict[str, Any] | None = None, *, now_hour: int | None = None) -> int:
    """Resolve the laptop's local hour (0..23), preferring host_load['local_hour']."""
    if now_hour is not None:
        return int(now_hour) % 24
    hl = host_load if isinstance(host_load, dict) else {}
    raw_hl = hl.get("local_hour")
    if isinstance(raw_hl, (int, float)) and not isinstance(raw_hl, bool):
        return int(raw_hl) % 24
    env_raw = os.environ.get("BOARD_LAPTOP_LOCAL_HOUR", "").strip()
    if env_raw:
        try:
            return int(env_raw) % 24
        except ValueError:
            pass
    return datetime.now().hour


def is_overnight_hour(hour: int, start_hour: int | None = None, end_hour: int | None = None) -> bool:
    """Return True when `hour` falls inside the allowed overnight window [start_hour, end_hour)."""
    s, e = laptop_overnight_window()
    if start_hour is not None:
        s = int(start_hour) % 24
    if end_hour is not None:
        e = int(end_hour) % 24
    h = int(hour) % 24
    if s == e:
        return True
    if s > e:
        return h >= s or h < e
    return s <= h < e


NON_LAPTOP_ROLES = {"cloud_worker", "homebase", "server"}
NON_LAPTOP_HOSTS = {"ops", "homebase", "ops-cno-worker"}


def is_non_laptop_host(host_load: dict[str, Any] | None) -> bool:
    """Return True when host metadata clearly marks a server/cloud VM rather than a laptop."""
    if not isinstance(host_load, dict):
        return False
    if host_load.get("is_cloud") or host_load.get("is_homebase"):
        return True
    role = str(host_load.get("role") or "").strip().lower()
    if role in NON_LAPTOP_ROLES:
        return True
    os_name = str(host_load.get("os") or "").strip().lower()
    if os_name == "linux":
        return True
    host = str(host_load.get("host") or "").strip().lower()
    if host in NON_LAPTOP_HOSTS:
        return True
    return False


def laptop_daytime_block_reason(host_load: dict[str, Any] | None = None, *, now_hour: int | None = None) -> str:
    """Return a non-empty block reason during daytime (07:00-22:00 local) for laptops, else ''."""
    if is_non_laptop_host(host_load):
        return ""
    s, e = laptop_overnight_window()
    h = resolve_local_hour(host_load, now_hour=now_hour)
    if is_overnight_hour(h, s, e):
        return ""
    return f"daytime laptop-free window ({e:02d}:00-{s:02d}:00 local; overnight AC only, #7472)"
