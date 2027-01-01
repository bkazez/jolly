"""Deterministic cache- and context-aware reuse vs rollover engine for board workers."""
from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path

import agy_tokens

# Empirically measured first-turn base prompt sizes (median on homebase) when a
# session's own first turn has not been recorded yet.
DEFAULT_BASE_TOKENS: dict[str, int] = {
    "agy": 35_000,
    "claude": 60_000,
}

DEFAULT_HARD_CAP_TOKENS: dict[str, int] = {
    "agy": 300_000,
    "claude": 180_000,
}

# Relative token-weight pricing: (cache_write_or_uncached_input, cache_read).
# Matches bin/claude-usage WEIGHTS / GEMINI_WEIGHTS.
CACHE_WEIGHTS: dict[str, tuple[float, float]] = {
    "agy": (1.0, 0.10),
    "claude": (1.25, 0.10),
}

# Empirically measured Gemini (agy) prompt-cache hit probability by idle duration
# across real transcripts on homebase: (max_idle_sec, p_hit).
AGY_CACHE_SURVIVAL: tuple[tuple[int, float], ...] = (
    (600, 0.95),     # <= 10m: 95-99% hit
    (1200, 0.90),    # 10-20m: 90% hit
    (1800, 0.83),    # 20-30m: 83% hit
    (3600, 0.43),    # 30-60m: 43% hit
    (14400, 0.14),   # 1-4h:   14% hit
)

DEFAULT_CLAUDE_TTL_SEC = 3600
DEFAULT_MAX_IDLE_SEC = 14400  # 4h: cache cold + prior-day context stale
DEFAULT_EXPECTED_TURNS = 6
DEFAULT_HYSTERESIS = 1.05
HEAD_READ_BYTES = 128 * 1024
TAIL_READ_BYTES = 512 * 1024
BARE_SHELL_NAMES = frozenset({"sh", "zsh", "bash", "fish"})


def _parse_iso_ts(raw: str | None) -> float | None:
    s = (raw or "").strip()
    if not s:
        return None
    with contextlib.suppress(ValueError, TypeError):
        return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
    return None


def cache_hit_probability(
    idle_sec: float | None,
    *,
    tool: str = "agy",
    cache_ttl_sec: int | None = None,
) -> float:
    """Expected probability that Turn 1 hits the provider's prompt cache."""
    if idle_sec is None:
        return 0.0
    idle = max(0.0, float(idle_sec))
    kind = (tool or "agy").strip().lower()
    if kind == "claude":
        ttl = int(cache_ttl_sec) if (cache_ttl_sec and cache_ttl_sec > 0) else DEFAULT_CLAUDE_TTL_SEC
        return 1.0 if idle < ttl else 0.0
    for ceiling, prob in AGY_CACHE_SURVIVAL:
        if idle <= ceiling:
            return prob
    return 0.0


def _extract_agy_usage(rec: dict) -> tuple[int, float | None] | None:
    cr = rec.get("cache_read_tokens")
    inp = rec.get("input_tokens")
    if cr is None and inp is None:
        return None
    try:
        total = int(cr or 0) + int(inp or 0)
    except (TypeError, ValueError):
        return None
    if total <= 0:
        return None
    ts = _parse_iso_ts(rec.get("created_at") or rec.get("timestamp"))
    return total, ts


def _extract_claude_usage(rec: dict) -> tuple[int, float | None, int | None] | None:
    msg = rec.get("message")
    if not isinstance(msg, dict):
        return None
    u = msg.get("usage")
    if not isinstance(u, dict):
        return None
    try:
        total = sum(int(u.get(k) or 0) for k in ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"))
    except (TypeError, ValueError):
        return None
    if total <= 0:
        return None
    ts = _parse_iso_ts(rec.get("timestamp") or rec.get("created_at"))
    ttl: int | None = None
    cc = u.get("cache_creation")
    if isinstance(cc, dict):
        if int(cc.get("ephemeral_1h_input_tokens") or 0) > 0:
            ttl = 3600
        elif int(cc.get("ephemeral_5m_input_tokens") or 0) > 0:
            ttl = 300
    return total, ts, ttl


def read_transcript_usage(path: Path, *, tool: str = "") -> dict:
    """Read first-turn base tokens, latest context tokens, last turn ts, and cache TTL."""
    out: dict = {
        "context_tokens": 0,
        "base_tokens": 0,
        "last_turn_ts": None,
        "cache_ttl_sec": None,
        "transcript_path": str(path),
    }
    try:
        st = path.stat()
    except OSError:
        return out
    if st.st_size <= 0:
        return out

    kind = (tool or "").strip().lower()
    if kind not in ("agy", "claude"):
        kind = "agy" if path.name == "transcript.jsonl" else "claude"

    # Head scan: first turn's base prompt size.
    with contextlib.suppress(OSError), path.open("rb") as fh:
        head = fh.read(HEAD_READ_BYTES)
        for line in head.splitlines():
            if kind == "agy":
                if b"cache_read_tokens" not in line and b"input_tokens" not in line:
                    continue
                with contextlib.suppress(ValueError):
                    rec = json.loads(line)
                    if isinstance(rec, dict):
                        got = _extract_agy_usage(rec)
                        if got:
                            out["base_tokens"] = got[0]
                            break
            else:
                if b'"usage"' not in line:
                    continue
                with contextlib.suppress(ValueError):
                    rec = json.loads(line)
                    if isinstance(rec, dict):
                        got = _extract_claude_usage(rec)
                        if got:
                            out["base_tokens"] = got[0]
                            break

    # Tail scan: latest prompt context size, last turn timestamp, and Claude cache TTL.
    with contextlib.suppress(OSError), path.open("rb") as fh:
        if st.st_size > TAIL_READ_BYTES:
            fh.seek(st.st_size - TAIL_READ_BYTES)
            fh.readline()
        tail = fh.read()
        for line in reversed(tail.splitlines()):
            if kind == "agy":
                if b"cache_read_tokens" not in line and b"input_tokens" not in line:
                    continue
                with contextlib.suppress(ValueError):
                    rec = json.loads(line)
                    if isinstance(rec, dict):
                        got = _extract_agy_usage(rec)
                        if got:
                            out["context_tokens"] = got[0]
                            out["last_turn_ts"] = got[1] or st.st_mtime
                            break
            else:
                if b'"usage"' not in line:
                    continue
                with contextlib.suppress(ValueError):
                    rec = json.loads(line)
                    if isinstance(rec, dict):
                        got = _extract_claude_usage(rec)
                        if got:
                            out["context_tokens"] = got[0]
                            out["last_turn_ts"] = got[1] or st.st_mtime
                            if got[2] is not None:
                                out["cache_ttl_sec"] = got[2]
                            break

    if out["last_turn_ts"] is None:
        out["last_turn_ts"] = st.st_mtime
    if kind == "claude" and out["cache_ttl_sec"] is None:
        out["cache_ttl_sec"] = DEFAULT_CLAUDE_TTL_SEC
    return out


def inspect_session_transcript(
    session_id: str,
    *,
    tool: str = "",
    now: float | None = None,
) -> dict:
    """Resolve and read transcript metrics for an agy conversation or Claude session."""
    now_ts = time.time() if now is None else float(now)
    sid = (session_id or "").strip()
    empty = {
        "context_tokens": 0,
        "base_tokens": 0,
        "last_turn_ts": None,
        "idle_sec": None,
        "cache_ttl_sec": None,
        "transcript_path": "",
    }
    if not sid:
        return empty
    kind = (tool or "").strip().lower()
    tp: Path | None = None
    if kind != "agy":
        for cand in Path.home().glob(f".claude*/projects/*/{sid}.jsonl"):
            if cand.is_file():
                tp = cand
                kind = "claude"
                break
    if tp is None and kind != "claude":
        cand = agy_tokens.transcript_path(sid)
        if cand is not None and cand.is_file():
            tp = cand
            kind = "agy"
    if tp is None:
        return empty
    info = read_transcript_usage(tp, tool=kind)
    last_ts = info.get("last_turn_ts")
    info["idle_sec"] = max(0.0, now_ts - float(last_ts)) if last_ts is not None else None
    return info


def _norm_dir(path: str | None) -> str:
    s = (path or "").strip()
    if not s:
        return ""
    with contextlib.suppress(OSError):
        return os.path.realpath(os.path.expanduser(s))
    return s


def decide_worker_action(
    state: dict,
    *,
    expected_dir: str,
    expected_tool: str = "agy",
    expected_turns: int = DEFAULT_EXPECTED_TURNS,
    max_context_tokens: int | None = None,
    max_idle_sec: int = DEFAULT_MAX_IDLE_SEC,
    hysteresis: float = DEFAULT_HYSTERESIS,
) -> dict:
    """Deterministically decide whether to spawn, reuse, or rollover a board worker.

    Compares expected prompt-token cost (weighted by provider cache write/read rates
    and empirical/TTL cache hit probability) of reusing the warm session vs starting
    fresh, while enforcing hard safety and staleness rails.
    """
    exp_tool = (expected_tool or "agy").strip().lower()
    if exp_tool not in ("agy", "claude"):
        exp_tool = "agy"
    turns = max(1, int(expected_turns or DEFAULT_EXPECTED_TURNS))
    hard_cap = int(max_context_tokens) if (max_context_tokens and max_context_tokens > 0) else DEFAULT_HARD_CAP_TOKENS[exp_tool]
    max_idle = max(60, int(max_idle_sec))
    hyst = max(1.0, float(hysteresis))

    running = bool(state.get("running"))
    exited = bool(state.get("exited"))
    busy = bool(state.get("busy"))
    cur_tool = (state.get("tool") or "").strip().lower()
    cur_cwd = str(state.get("cwd") or "")
    ctx = max(0, int(state.get("context_tokens") or 0))
    measured_base = max(0, int(state.get("base_tokens") or 0))
    base = measured_base if measured_base > 0 else DEFAULT_BASE_TOKENS[exp_tool]
    raw_idle = state.get("idle_sec")
    idle_sec: float | None = max(0.0, float(raw_idle)) if raw_idle is not None else None
    ttl_sec = state.get("cache_ttl_sec")

    cost_tool = cur_tool if cur_tool in CACHE_WEIGHTS else exp_tool
    w_write, w_read = CACHE_WEIGHTS[cost_tool]
    p_hit = cache_hit_probability(idle_sec, tool=cost_tool, cache_ttl_sec=ttl_sec) if running else 0.0

    # Expected prompt-token cost (weighted units) over `turns` turns.
    fresh_cost = round(base * (w_write + (turns - 1) * w_read), 1)
    if ctx > 0 and running:
        turn1_weight = p_hit * w_read + (1.0 - p_hit) * w_write
        reuse_cost = round(ctx * (turn1_weight + (turns - 1) * w_read), 1)
    else:
        reuse_cost = None
    savings_pct = round(((fresh_cost - reuse_cost) / fresh_cost) * 100.0, 1) if (reuse_cost is not None and fresh_cost > 0) else None

    def result(action: str, reason: str, summary: str) -> dict:
        return {
            "action": action,
            "reason": reason,
            "summary": summary,
            "running": running,
            "busy": busy,
            "session_id": str(state.get("session_id") or ""),
            "tool": cur_tool or exp_tool,
            "cwd": cur_cwd,
            "context_tokens": ctx,
            "base_tokens": base,
            "hard_cap_tokens": hard_cap,
            "expected_turns": turns,
            "idle_sec": round(idle_sec, 1) if idle_sec is not None else None,
            "max_idle_sec": max_idle,
            "cache_hit_prob": round(p_hit, 3),
            "expected_reuse_cost": reuse_cost,
            "expected_fresh_cost": fresh_cost,
            "savings_pct": savings_pct,
        }

    if not running:
        return result("spawn", "not_running", "no live worker running; spawning fresh session")
    if exited:
        return result("rollover", "exited", "worker pane exited; rolling over to fresh session")
    if busy:
        return result("reuse", "busy_reuse", "worker is actively mid-turn; reusing without interrupting")

    exp_norm = _norm_dir(expected_dir)
    cur_norm = _norm_dir(cur_cwd)
    if exp_norm and cur_norm and exp_norm != cur_norm:
        return result("rollover", "cwd_mismatch", f"worker cwd ({cur_cwd}) differs from target ({expected_dir}); rolling over")
    if cur_tool and cur_tool != exp_tool:
        return result("rollover", "tool_mismatch", f"worker tool ({cur_tool}) differs from requested ({exp_tool}); rolling over")
    if ctx >= hard_cap:
        return result(
            "rollover",
            "context_cap",
            f"context {ctx // 1000}k >= {hard_cap // 1000}k cap; rolling over to fresh session",
        )
    if idle_sec is not None and idle_sec >= max_idle:
        reason = "stale_cache" if ctx > 0 else "stale_no_usage"
        hrs = idle_sec / 3600.0
        return result(
            "rollover",
            reason,
            f"idle {hrs:.1f}h >= {max_idle / 3600.0:.1f}h staleness cap (cache cold); rolling over to fresh session",
        )
    if ctx > 0 and reuse_cost is not None:
        if reuse_cost <= fresh_cost * hyst:
            idle_m = (idle_sec or 0.0) / 60.0
            return result(
                "reuse",
                "cache_warm_cheaper",
                f"reusing warm session ({ctx // 1000}k ctx, idle {idle_m:.0f}m, p_hit={p_hit:.0%}, "
                f"est {reuse_cost / 1000:.1f}k vs fresh {fresh_cost / 1000:.1f}k)",
            )
        idle_m = (idle_sec or 0.0) / 60.0
        return result(
            "rollover",
            "fresh_cheaper",
            f"rolling over to fresh session ({ctx // 1000}k ctx, idle {idle_m:.0f}m, p_hit={p_hit:.0%}, "
            f"est reuse {reuse_cost / 1000:.1f}k > fresh {fresh_cost / 1000:.1f}k)",
        )
    return result("reuse", "warm_no_usage", "live warm worker with no recorded token bloat yet; reusing")


def decide_resume_action(
    *,
    session_id: str,
    tool: str = "agy",
    transcript_info: dict | None = None,
    live_worker_state: dict | None = None,
    expected_turns: int = DEFAULT_EXPECTED_TURNS,
    max_context_tokens: int | None = None,
    max_idle_sec: int = DEFAULT_MAX_IDLE_SEC,
    hysteresis: float = DEFAULT_HYSTERESIS,
) -> dict:
    """Decide whether follow-up work on a prior order should reuse a live worker, resume its saved
    conversation (`--resume`), or fall back to a fresh spawn pointing at its transcript.

    Unlike periodic cron rollovers (`decide_worker_action`), follow-up feedback on a delivered
    order incurs real cold re-onboarding cost when spawned fresh (re-reading files, diffs, and
    measurements), so fresh_cost includes bounded context re-hydration while still enforcing hard
    context-headroom caps, staleness caps, and cold-cache write economics.
    """
    sid = (session_id or "").strip()
    exp_tool = (tool or "agy").strip().lower()
    if exp_tool not in ("agy", "claude"):
        exp_tool = "agy"
    turns = max(1, int(expected_turns or DEFAULT_EXPECTED_TURNS))
    hard_cap = int(max_context_tokens) if (max_context_tokens and max_context_tokens > 0) else DEFAULT_HARD_CAP_TOKENS[exp_tool]
    max_idle = max(60, int(max_idle_sec))
    hyst = max(1.0, float(hysteresis))

    live = live_worker_state or {}
    live_running = bool(live.get("running")) and not bool(live.get("exited"))
    live_busy = bool(live.get("busy"))

    tx = transcript_info if transcript_info is not None else (inspect_session_transcript(sid, tool=exp_tool) if sid else {})
    ctx = max(0, int((tx.get("context_tokens") or 0) or (live.get("context_tokens") or 0)))
    measured_base = max(0, int((tx.get("base_tokens") or 0) or (live.get("base_tokens") or 0)))
    base = measured_base if measured_base > 0 else DEFAULT_BASE_TOKENS[exp_tool]
    raw_idle = tx.get("idle_sec")
    if raw_idle is None:
        raw_idle = live.get("idle_sec")
    idle_sec: float | None = max(0.0, float(raw_idle)) if raw_idle is not None else None
    ttl_sec = tx.get("cache_ttl_sec") or live.get("cache_ttl_sec")
    transcript_path = str(tx.get("transcript_path") or "")

    w_write, w_read = CACHE_WEIGHTS[exp_tool]
    p_hit = cache_hit_probability(idle_sec, tool=exp_tool, cache_ttl_sec=ttl_sec) if (sid or live_running) else 0.0

    rehydrate = min(max(0, ctx - base), int(base * 2.5)) if ctx > base else 0
    fresh_cost = round(
        base * (w_write + (turns - 1) * w_read)
        + rehydrate * (w_write + max(0, turns - 2) * 0.5 * w_read),
        1,
    )
    if ctx > 0 and (sid or live_running):
        turn1_weight = p_hit * w_read + (1.0 - p_hit) * w_write
        resume_cost: float | None = round(ctx * (turn1_weight + (turns - 1) * w_read), 1)
    else:
        resume_cost = None
    savings_pct = round(((fresh_cost - resume_cost) / fresh_cost) * 100.0, 1) if (resume_cost is not None and fresh_cost > 0) else None

    def result(action: str, reason: str, summary: str) -> dict:
        return {
            "action": action,
            "reason": reason,
            "summary": summary,
            "session_id": sid,
            "tool": exp_tool,
            "transcript_path": transcript_path,
            "live_running": live_running,
            "live_busy": live_busy,
            "context_tokens": ctx,
            "base_tokens": base,
            "hard_cap_tokens": hard_cap,
            "expected_turns": turns,
            "idle_sec": round(idle_sec, 1) if idle_sec is not None else None,
            "max_idle_sec": max_idle,
            "cache_hit_prob": round(p_hit, 3),
            "expected_resume_cost": resume_cost,
            "expected_fresh_cost": fresh_cost,
            "savings_pct": savings_pct,
        }

    if live_running and live_busy:
        return result("spawn_fresh", "live_worker_busy", "original worker is actively mid-turn; spawning fresh with prior transcript path")
    if not live_running and not sid:
        return result("spawn_fresh", "missing_session_id", "no saved conversation/session ID on prior order; spawning fresh")
    if not live_running and not transcript_path:
        return result("spawn_fresh", "session_not_here", f"{exp_tool} session {sid[:8]} is not on this computer; spawning fresh")
    if ctx >= hard_cap:
        return result(
            "spawn_fresh",
            "context_cap",
            f"prior context {ctx // 1000}k >= {hard_cap // 1000}k cap; spawning fresh with prior transcript path",
        )
    if idle_sec is not None and idle_sec >= max_idle:
        reason = "stale_cache" if ctx > 0 else "stale_no_usage"
        hrs = idle_sec / 3600.0
        return result(
            "spawn_fresh",
            reason,
            f"prior session idle {hrs:.1f}h >= {max_idle / 3600.0:.1f}h staleness cap; spawning fresh with prior transcript path",
        )
    if ctx > 0 and resume_cost is not None and resume_cost > fresh_cost * hyst:
        idle_m = (idle_sec or 0.0) / 60.0
        return result(
            "spawn_fresh",
            "fresh_cheaper",
            f"spawning fresh ({ctx // 1000}k ctx, idle {idle_m:.0f}m, p_hit={p_hit:.0%}, "
            f"est resume {resume_cost / 1000:.1f}k > fresh {fresh_cost / 1000:.1f}k)",
        )
    if live_running:
        idle_m = (idle_sec or 0.0) / 60.0
        detail = f"{ctx // 1000}k ctx, idle {idle_m:.0f}m" if ctx > 0 else "idle at prompt"
        return result("reuse_live", "live_worker_idle", f"original worker is live and idle ({detail}); reusing directly")
    if ctx > 0 and resume_cost is not None:
        idle_m = (idle_sec or 0.0) / 60.0
        return result(
            "resume",
            "cache_warm_cheaper",
            f"resuming {exp_tool}:{sid[:8]} ({ctx // 1000}k ctx, idle {idle_m:.0f}m, p_hit={p_hit:.0%}, "
            f"est {resume_cost / 1000:.1f}k vs fresh {fresh_cost / 1000:.1f}k)",
        )
    return result("resume", "resume_no_usage", f"resuming {exp_tool}:{sid[:8]} (context headroom clear)")


def _tmux(*args: str, timeout: float = 15.0) -> subprocess.CompletedProcess:
    tmux_bin = shutil.which("tmux") or "/opt/homebrew/bin/tmux"
    return subprocess.run([tmux_bin, *args], capture_output=True, text=True, timeout=timeout)


def _find_pane_agent(pane_pid: int, pane_tty: str) -> tuple[int | None, str]:
    """Return (pid, tool) for the antigravity/claude process in the given tmux pane."""
    try:
        ps = subprocess.run(["ps", "-axo", "pid=,ppid=,tty=,comm=,args="], capture_output=True, text=True, timeout=15.0)
    except (OSError, subprocess.SubprocessError):
        return None, ""
    if ps.returncode != 0:
        return None, ""
    short_tty = (pane_tty or "").removeprefix("/dev/")
    children_by_ppid: dict[int, list[int]] = {}
    procs: dict[int, tuple[str, str, str]] = {}
    for line in ps.stdout.splitlines():
        m = re.match(r"\s*(\d+)\s+(\d+)\s+(\S+)\s+(\S+)\s+(.*)", line)
        if not m:
            continue
        pid, ppid = int(m.group(1)), int(m.group(2))
        tty, comm, args = m.group(3), m.group(4), m.group(5)
        children_by_ppid.setdefault(ppid, []).append(pid)
        procs[pid] = (tty, comm, args)

    # Collect pane_pid descendants (BFS) so subshells without matching tty are still found.
    descendants: set[int] = set()
    queue = [pane_pid] if pane_pid > 0 else []
    while queue:
        cur = queue.pop(0)
        if cur in descendants:
            continue
        descendants.add(cur)
        queue.extend(children_by_ppid.get(cur, ()))

    candidates: list[tuple[int, int, str]] = []
    for pid, (tty, comm, args) in procs.items():
        if pid not in descendants and (not short_tty or tty != short_tty):
            continue
        exe = os.path.basename(args.split()[0]) if args.split() else comm
        tool = ""
        if exe == "antigravity" or comm == "antigravity":
            tool = "agy"
        elif exe == "claude" or comm == "claude":
            tool = "claude"
        if tool:
            # Prefer exact tty match, then descendant.
            rank = 0 if (short_tty and tty == short_tty) else 1
            candidates.append((rank, pid, tool))
    if not candidates:
        return None, ""
    candidates.sort()
    _, best_pid, best_tool = candidates[0]
    return best_pid, best_tool


def _pane_has_exited(pane_dead: str, pane_pid: int, pane_cmd: str) -> bool:
    if pane_dead == "1":
        return True
    base_cmd = Path((pane_cmd or "").lstrip("-")).name.lower()
    if base_cmd not in BARE_SHELL_NAMES or pane_pid <= 0:
        return False
    try:
        ps = subprocess.run(["ps", "-axo", "pid=,ppid=,args="], capture_output=True, text=True, timeout=15.0)
    except (OSError, subprocess.SubprocessError):
        return False
    if ps.returncode != 0:
        return False
    has_child = False
    pane_args = ""
    for line in ps.stdout.splitlines():
        parts = line.strip().split(None, 2)
        if len(parts) < 3:
            continue
        with contextlib.suppress(ValueError):
            pid, ppid = int(parts[0]), int(parts[1])
            if ppid == pane_pid:
                has_child = True
            if pid == pane_pid:
                pane_args = parts[2]
    if has_child or not pane_args:
        return False
    toks = pane_args.split()
    return not any(t in ("-c", "-lc") or (t.startswith("-") and "c" in t[1:] and not t.startswith("--")) for t in toks[1:])


def _inspect_agy_process(pid: int) -> tuple[str, bool]:
    """Return (conversation_id, busy) for a live antigravity PID."""
    conv = ""
    with contextlib.suppress(OSError, subprocess.SubprocessError):
        lsof = subprocess.run(["lsof", "-n", "-P", "-Fn", "-p", str(pid)], capture_output=True, text=True, timeout=15.0)
        for line in lsof.stdout.splitlines():
            if line.startswith("n") and "/presence/" in line and line.endswith(".lock"):
                conv = Path(line[1:]).stem
                break
    busy = False
    if conv:
        db = agy_tokens.agy_brain_dir().parent / "conversation_summaries.db"
        if db.is_file():
            with contextlib.suppress(sqlite3.Error, OSError), contextlib.closing(
                sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=1.0)
            ) as c:
                row = c.execute(
                    "SELECT status, not_fully_idle FROM conversation_summaries WHERE conversation_id = ?",
                    (conv,),
                ).fetchone()
                if row:
                    status_s = str(row[0] or "").upper()
                    busy = bool(row[1]) or status_s == "CASCADE_RUN_STATUS_RUNNING"
    return conv, busy


def _inspect_claude_process(pid: int) -> tuple[str, bool]:
    """Return (session_id, busy) for a live claude PID."""
    for sf in Path.home().glob(f".claude*/sessions/{pid}.json"):
        with contextlib.suppress(OSError, ValueError):
            data = json.loads(sf.read_text())
            if isinstance(data, dict):
                sid = str(data.get("sessionId") or "")
                st = str(data.get("status") or "").lower()
                return sid, st in ("busy", "working", "running", "active")
    return "", False


def running_session_holder(session_id: str) -> str:
    """Name who runs a session on this computer now: its tmux session, or the process; empty when nobody does."""
    for record in Path.home().glob(".claude*/sessions/*.json"):
        with contextlib.suppress(OSError, ValueError, KeyError, TypeError):
            data = json.loads(record.read_text())
            if data["sessionId"] != session_id:
                continue
            os.kill(int(data["pid"]), 0)
            return str(data.get("tmux") or "").split(":")[0] or f"process {data['pid']}"
    lock = agy_tokens.agy_brain_dir().parent / "presence" / f"{session_id}.lock"
    if lock.is_file():
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            pids = subprocess.run(["lsof", "-t", str(lock)], capture_output=True, text=True, timeout=15.0).stdout.split()
            if pids:
                return f"process {pids[0]}"
    return ""


def inspect_tmux_worker(name: str, *, now: float | None = None) -> dict:
    """Inspect live tmux worker `w-<name>` for rollover decision inputs."""
    now_ts = time.time() if now is None else float(now)
    short = (name or "").strip()
    if short.startswith("w-"):
        short = short[2:]
    sess = f"w-{short}"
    empty = {
        "running": False,
        "exited": False,
        "busy": False,
        "session": sess,
        "cwd": "",
        "tool": "",
        "session_id": "",
        "context_tokens": 0,
        "base_tokens": 0,
        "idle_sec": None,
        "cache_ttl_sec": None,
    }
    if os.environ.get("BOARD_NO_TMUX") == "1":
        return empty
    try:
        res = _tmux(
            "list-panes", "-t", sess, "-F",
            "#{pane_pid}\t#{pane_tty}\t#{pane_current_path}\t#{pane_dead}\t#{pane_current_command}\t#{session_created}\t#{session_activity}",
        )
    except (OSError, subprocess.SubprocessError):
        return empty
    if res.returncode != 0 or not res.stdout.strip():
        return empty

    parts = res.stdout.splitlines()[0].split("\t")
    if len(parts) < 7:
        return empty
    pane_pid = int(parts[0]) if parts[0].isdigit() else 0
    pane_tty = parts[1]
    cwd = parts[2]
    pane_dead = parts[3]
    pane_cmd = parts[4]
    activity_ts = int(parts[6]) if parts[6].isdigit() else 0

    exited = _pane_has_exited(pane_dead, pane_pid, pane_cmd)
    agent_pid, tool = _find_pane_agent(pane_pid, pane_tty)
    session_id = ""
    busy = False
    if agent_pid:
        if tool == "agy":
            session_id, busy = _inspect_agy_process(agent_pid)
        elif tool == "claude":
            session_id, busy = _inspect_claude_process(agent_pid)

    tx = inspect_session_transcript(session_id, tool=tool, now=now_ts) if session_id else {}
    idle_sec = tx.get("idle_sec")
    if idle_sec is None and activity_ts > 0:
        idle_sec = max(0.0, now_ts - float(activity_ts))

    return {
        "running": True,
        "exited": exited,
        "busy": busy,
        "session": sess,
        "cwd": cwd,
        "tool": tool,
        "session_id": session_id,
        "context_tokens": int(tx.get("context_tokens") or 0),
        "base_tokens": int(tx.get("base_tokens") or 0),
        "idle_sec": idle_sec,
        "cache_ttl_sec": tx.get("cache_ttl_sec"),
    }
