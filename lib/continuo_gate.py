"""Whether continuo's main is red, so no mix runs on a build its own tests reject."""
from __future__ import annotations

import os
import subprocess
import tempfile
import time
from pathlib import Path

CACHE_S = 60
_cache: dict[str, tuple[float, str]] = {}


def default_continuo_dir() -> Path:
    env = os.environ.get("BOARD_CI_CONTINUO_DIR")
    return Path(env).expanduser() if env else Path("~/Projects/continuo").expanduser()


def red_main(continuo_dir: Path | None = None, *, now: float | None = None) -> str:
    """One line saying why mixing must wait, or '' when it may go ahead.

    Only a red verdict from `bin/gate --ship origin/main` blocks: a machine without the
    repo, `gh` or a verdict yet is not told to stop. The gate is origin/main's own, never the
    working tree's, which can be old or lack one."""
    if os.environ.get("JOLLY_ALLOW_RED_MAIN") == "1" or os.environ.get("BOARD_NO_CONTINUO") == "1":
        return ""
    cdir = continuo_dir or default_continuo_dir()
    key = str(cdir)
    at = time.time() if now is None else now
    hit = _cache.get(key)
    if hit and at - hit[0] < CACHE_S:
        return hit[1]
    try:
        subprocess.run(["git", "-C", str(cdir), "fetch", "--quiet", "origin", "main"],
                       capture_output=True, timeout=20)
        gate = subprocess.run(["git", "-C", str(cdir), "show", "origin/main:bin/gate"],
                              capture_output=True, timeout=20)
        if gate.returncode:
            return ""
        with tempfile.TemporaryDirectory(prefix="continuo-gate-") as tmp:
            script = Path(tmp) / "gate"
            script.write_bytes(gate.stdout)
            script.chmod(0o700)
            done = subprocess.run([str(script), "--ship", "origin/main"], cwd=cdir,
                                  capture_output=True, text=True, timeout=120)
    except (OSError, subprocess.SubprocessError):
        return ""
    why = ""
    if done.returncode == 1:
        why = (done.stderr.strip().splitlines() or ["main is red"])[-1]
    _cache[key] = (at, why)
    return why
