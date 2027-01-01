"""Deterministic reaper for stale unattached tmux sessions (board-*, rs-*, exited w-*).

Shared by `board` (periodic sync/serve hook + `board tidy-tmux`) and `homebase-janitor`
so idle leftover sessions never pile up RAM/processes or require manual permission.
"""
from __future__ import annotations

import contextlib
import json
import os
import shutil
import sqlite3
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path

import ben_writing

DEFAULT_STALE_TTL_SEC = 12 * 3600       # 12h idle & unattached for board-* / rs-*
DEFAULT_EXITED_GRACE_SEC = 300          # 5m grace for exited w-* sessions
DEFAULT_FINISHED_TTL_SEC = 1800         # 30m after a w-* delivered its order or pushed: long enough for CI on main to turn red and wake it
DEFAULT_RAN_GRACE_SEC = 3600            # an agent whose order was running this recently is never ended, whatever took the order from it

STALE_IDLE_PREFIXES = ("board-", "rs-")
PROTECTED_PREFIXES = ("hb-", "manage-", "rc-")
PROTECTED_EXACT = frozenset({"remote"})
BARE_SHELL_NAMES = frozenset({"sh", "zsh", "bash", "fish"})


def _tmux_bin() -> str:
    return shutil.which("tmux") or "/opt/homebrew/bin/tmux"


def _ps_children_and_args(timeout: float = 10.0) -> dict[int, tuple[str, bool]]:
    """Return {pid: (args_str, has_child)} in one fast ps scan."""
    try:
        res = subprocess.run(["ps", "-axo", "pid=,ppid=,args="], capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return {}
    if res.returncode != 0:
        return {}
    args_by_pid: dict[int, str] = {}
    has_child: set[int] = set()
    for line in res.stdout.splitlines():
        parts = line.strip().split(None, 2)
        if len(parts) < 3:
            continue
        try:
            pid, ppid = int(parts[0]), int(parts[1])
        except ValueError:
            continue
        args_by_pid[pid] = parts[2]
        if ppid > 1:
            has_child.add(ppid)
    return {pid: (args_s, pid in has_child) for pid, args_s in args_by_pid.items()}


def pane_agent_exited(pane_dead: str, pane_pid_s: str, pane_cmd: str, ps_map: dict[int, tuple[str, bool]]) -> bool:
    """True when a tmux pane's process has exited or dropped back to a bare interactive shell with no child."""
    if str(pane_dead) == "1":
        return True
    base_cmd = Path(str(pane_cmd or "").lstrip("-")).name.lower()
    if base_cmd in BARE_SHELL_NAMES and str(pane_pid_s).isdigit():
        entry = ps_map.get(int(pane_pid_s))
        if entry is not None:
            args_s, has_child = entry
            toks = args_s.split()
            if not has_child and not any(
                t in ("-c", "-lc") or (t.startswith("-") and "c" in t[1:] and not t.startswith("--"))
                for t in toks[1:]
            ):
                return True
    return False


def _parse_iso_ts(raw: str) -> float:
    s = (raw or "").strip()
    if not s:
        return 0.0
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0


def list_tmux_sessions(*, timeout: float = 10.0) -> list[dict]:
    """Return metadata for every live tmux session on the current tmux server."""
    if os.environ.get("BOARD_NO_TMUX") == "1":
        return []
    try:
        res = subprocess.run(
            [
                _tmux_bin(), "list-sessions", "-F",
                "#{session_name}\t#{session_created}\t#{session_activity}\t#{session_attached}\t#{pane_dead}\t#{pane_pid}\t#{pane_current_command}",
            ],
            capture_output=True, text=True, timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    if res.returncode != 0:
        return []
    ps_map = _ps_children_and_args(timeout=timeout)
    out: list[dict] = []
    for line in res.stdout.splitlines():
        parts = line.split("\t")
        if len(parts) < 4 or not parts[0].strip():
            continue
        name = parts[0].strip()
        try:
            created = int(parts[1] or 0)
        except ValueError:
            created = 0
        try:
            activity = int(parts[2] or 0)
        except ValueError:
            activity = created
        attached = parts[3].strip() not in ("", "0")
        pane_dead = parts[4].strip() if len(parts) > 4 else "0"
        pane_pid = parts[5].strip() if len(parts) > 5 else ""
        pane_cmd = parts[6].strip() if len(parts) > 6 else ""
        exited = pane_agent_exited(pane_dead, pane_pid, pane_cmd, ps_map)
        out.append({
            "session": name,
            "created": created,
            "activity": activity or created,
            "attached": attached,
            "pane_dead": pane_dead == "1",
            "pane_pid": int(pane_pid) if pane_pid.isdigit() else None,
            "pane_cmd": pane_cmd,
            "exited": exited,
        })
    return out


def load_worker_order_maps(db_path: Path | str | None = None) -> tuple[set[str], dict[str, float]]:
    """Return (active_order_workers, finished_order_ts_by_worker) from board.db.

    A worker whose order was running within the last hour counts as active.
    """
    if db_path is None:
        env_db = os.environ.get("BOARD_DB", "").strip()
        db_path = Path(env_db).expanduser() if env_db else (Path.home() / ".local/state/board/board.db")
    p = Path(db_path)
    if not p.is_file():
        return set(), {}
    active: set[str] = set()
    finished: dict[str, float] = {}
    with contextlib.suppress(sqlite3.Error, OSError):
        with contextlib.closing(sqlite3.connect(f"file:{p}?mode=ro", uri=True, timeout=1.0)) as conn:
            conn.row_factory = sqlite3.Row
            active.update(r["worker"] for r in conn.execute(
                "SELECT worker FROM worker_last_ran WHERE at > ?", (time.time() - DEFAULT_RAN_GRACE_SEC,)))
            for r in conn.execute(
                "SELECT worker, status, updated_at, delivered_at FROM orders WHERE worker != '' ORDER BY id DESC"
            ):
                w = str(r["worker"] or "").strip()
                if not w:
                    continue
                st = str(r["status"] or "").lower()
                if st in ("running", "waiting", "blocked"):
                    active.add(w)
                elif st in ("delivered", "cancelled") and w not in finished:
                    ts = _parse_iso_ts(str(r["delivered_at"] or r["updated_at"] or ""))
                    finished[w] = ts
    return active, finished


def classify_session(
    sess: dict,
    *,
    now: float | None = None,
    stale_ttl_sec: float = DEFAULT_STALE_TTL_SEC,
    exited_grace_sec: float = DEFAULT_EXITED_GRACE_SEC,
    finished_ttl_sec: float = DEFAULT_FINISHED_TTL_SEC,
    active_order_workers: set[str] | frozenset[str] = frozenset(),
    finished_order_ts: dict[str, float] | None = None,
    pushed_since: dict[str, float] | None = None,
) -> str | None:
    """Return a plain-English reap reason if `sess` should be killed, or None to preserve it.

    Never kills:
      - attached sessions
      - hb-*, manage-*, rc-*, remote, or custom user-named sessions
      - non-exited w-* workers with live processes (active OR parked) unless their work finished more than finished_ttl_sec ago
    """
    name = str(sess.get("session") or "").strip()
    if not name:
        return None
    if sess.get("attached"):
        return None
    if name in PROTECTED_EXACT or name.startswith(PROTECTED_PREFIXES):
        return None
    now_ts = time.time() if now is None else float(now)
    created = float(sess.get("created") or 0)
    activity = float(sess.get("activity") or created or now_ts)
    last_ts = max(created, activity) if (created or activity) else now_ts
    idle_sec = max(0.0, now_ts - last_ts)

    if name.startswith(STALE_IDLE_PREFIXES):
        if idle_sec >= float(stale_ttl_sec):
            return f"stale unattached session idle {idle_sec / 3600:.1f}h (>= {stale_ttl_sec / 3600:g}h)"
        return None

    if name.startswith("w-"):
        if sess.get("exited"):
            if idle_sec >= float(exited_grace_sec):
                return f"exited worker idle {int(idle_sec // 60)}m (unattached)"
            return None
        if name in active_order_workers:
            return None
        # tmux never updates an unattached session's activity, so time is counted from when the work finished.
        fin_ts = (finished_order_ts or {}).get(name)
        if fin_ts is not None and (not created or created <= fin_ts):
            since = now_ts - max(fin_ts, last_ts)
            if since >= float(finished_ttl_sec):
                return f"worker delivered its order {int(since // 60)}m ago (unattached)"
        done_ts = (pushed_since or {}).get(name)
        if done_ts:
            since = now_ts - max(float(done_ts), last_ts)
            if since >= float(finished_ttl_sec):
                return f"worker pushed its work {int(since // 60)}m ago and has no order (unattached)"
        return None

    return None


def find_stale_tmux_sessions(
    *,
    sessions: list[dict] | None = None,
    now: float | None = None,
    stale_ttl_sec: float | None = None,
    exited_grace_sec: float | None = None,
    finished_ttl_sec: float | None = None,
    active_order_workers: set[str] | None = None,
    finished_order_ts: dict[str, float] | None = None,
    pushed_since: dict[str, float] | None = None,
    db_path: Path | str | None = None,
) -> list[dict]:
    """Return list of {session, reason, idle_sec, exited} for all stale tmux sessions."""
    if stale_ttl_sec is None:
        try:
            stale_ttl_sec = float(os.environ.get("BOARD_TMUX_REAP_TTL_SEC", str(DEFAULT_STALE_TTL_SEC)))
        except ValueError:
            stale_ttl_sec = float(DEFAULT_STALE_TTL_SEC)
    if exited_grace_sec is None:
        try:
            exited_grace_sec = float(os.environ.get("BOARD_TMUX_EXITED_GRACE_SEC", str(DEFAULT_EXITED_GRACE_SEC)))
        except ValueError:
            exited_grace_sec = float(DEFAULT_EXITED_GRACE_SEC)
    if finished_ttl_sec is None:
        try:
            finished_ttl_sec = float(os.environ.get("BOARD_TMUX_FINISHED_TTL_SEC", str(DEFAULT_FINISHED_TTL_SEC)))
        except ValueError:
            finished_ttl_sec = float(DEFAULT_FINISHED_TTL_SEC)

    now_ts = time.time() if now is None else float(now)
    all_sessions = list_tmux_sessions() if sessions is None else list(sessions)
    if active_order_workers is None or finished_order_ts is None:
        act_db, fin_db = load_worker_order_maps(db_path=db_path)
        if active_order_workers is None:
            active_order_workers = act_db
        if finished_order_ts is None:
            finished_order_ts = fin_db

    stale: list[dict] = []
    for s in all_sessions:
        reason = classify_session(
            s,
            now=now_ts,
            stale_ttl_sec=stale_ttl_sec,
            exited_grace_sec=exited_grace_sec,
            finished_ttl_sec=finished_ttl_sec,
            active_order_workers=active_order_workers,
            finished_order_ts=finished_order_ts,
            pushed_since=pushed_since,
        )
        if reason and not ben_writing.reason(s["session"], db_path=db_path, info=s):
            last_ts = max(float(s.get("created") or 0), float(s.get("activity") or 0))
            stale.append({
                "session": s["session"],
                "reason": reason,
                "idle_sec": round(max(0.0, now_ts - last_ts), 1) if last_ts else 0.0,
                "exited": bool(s.get("exited")),
            })
    stale.sort(key=lambda item: item["session"])
    return stale


def end_session(session: str, db_path: Path | str | None = None) -> str:
    """Kill one session found stale, unless Ben has begun to write to it since. Returns '' or why it still lives."""
    if why := ben_writing.reason(session, db_path=db_path):
        return why
    try:
        res = subprocess.run([_tmux_bin(), "kill-session", "-t", f"={session}"], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError) as exc:
        return str(exc)
    return "" if res.returncode == 0 else res.stderr.strip() or f"exit {res.returncode}"


def reap_stale_tmux_sessions(
    *,
    dry_run: bool = False,
    sessions: list[dict] | None = None,
    now: float | None = None,
    stale_ttl_sec: float | None = None,
    exited_grace_sec: float | None = None,
    finished_ttl_sec: float | None = None,
    active_order_workers: set[str] | None = None,
    finished_order_ts: dict[str, float] | None = None,
    pushed_since: dict[str, float] | None = None,
    db_path: Path | str | None = None,
) -> dict:
    """Find and kill stale unattached tmux sessions (unless dry_run=True)."""
    candidates = find_stale_tmux_sessions(
        sessions=sessions,
        now=now,
        stale_ttl_sec=stale_ttl_sec,
        exited_grace_sec=exited_grace_sec,
        finished_ttl_sec=finished_ttl_sec,
        active_order_workers=active_order_workers,
        finished_order_ts=finished_order_ts,
        pushed_since=pushed_since,
        db_path=db_path,
    )
    killed: list[dict] = []
    failed: list[dict] = []
    if not dry_run:
        for item in candidates:
            if error := end_session(item["session"], db_path):
                failed.append({**item, "error": error})
            else:
                killed.append(item)
    return {
        "ok": not failed,
        "dry_run": bool(dry_run),
        "candidates": candidates,
        "killed": killed,
        "failed": failed,
        "checked_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
