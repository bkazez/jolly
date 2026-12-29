"""Shared local configuration loader for Jolly (`~/.config/jolly/env`).

Keeps installation-specific settings (front URL, credential file paths, LaunchAgent
label, private CI seed catalog, trusted git owner regex, guarded repos file) outside
the public repository while remaining completely invisible to isolated temp-DB tests.
"""
from __future__ import annotations

import os
from pathlib import Path

DEFAULT_BOARD_DB = Path("~/.local/state/board/board.db").expanduser()


def config_dir() -> Path:
    raw = (os.environ.get("JOLLY_CONFIG_DIR") or "").strip()
    if raw:
        return Path(raw).expanduser()
    return Path("~/.config/jolly").expanduser()


def is_isolated_test_db() -> bool:
    """True when BOARD_DB points to an isolated/temp DB outside the default board state."""
    raw = (os.environ.get("BOARD_DB") or "").strip()
    if not raw:
        return False
    try:
        return Path(raw).expanduser().resolve() != DEFAULT_BOARD_DB.resolve()
    except OSError:
        return True


def parse_env_file(path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    try:
        if not path.is_file():
            return out
        for raw in path.read_text(encoding="utf-8", errors="ignore").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            k = k.strip()
            v = v.strip()
            if len(v) >= 2 and v[0] == v[-1] and v[0] in ("'", '"'):
                v = v[1:-1]
            if k:
                out[k] = v
    except OSError:
        pass
    return out


def load_local_env(*, apply: bool = True) -> dict[str, str]:
    """Load `<JOLLY_CONFIG_DIR>/env` defaults without overriding explicit env vars.

    Skipped automatically when `JOLLY_NO_CONFIG=1` or when running against an isolated
    test `BOARD_DB` (unless `JOLLY_CONFIG_DIR` is explicitly set).
    """
    if os.environ.get("JOLLY_NO_CONFIG") == "1":
        return {}
    if not os.environ.get("JOLLY_CONFIG_DIR") and is_isolated_test_db():
        return {}
    vals = parse_env_file(config_dir() / "env")
    if apply:
        for k, v in vals.items():
            if k not in os.environ:
                os.environ[k] = v
    return vals
