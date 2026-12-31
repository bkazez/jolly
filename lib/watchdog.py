"""Deterministic hourly fleet & performance watchdog (`board watchdog`).

Runs zero LLM calls when healthy: computes Mix CI speed/RTF/profile_json metrics,
order velocity & stalls, ops-cno-worker & AC laptop utilization, stale simq heavy
jobs, homebase disk free space, and cno version drift. Persists every snapshot in
SQLite (`watchdog_runs`), runs safe deterministic remediations under `--act`, and
posts ONE hourly per-host resource/queue table to `@overlord` under `--act` (findings folded in, never deduped).
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import shutil
import signal
import sqlite3
import statistics
import subprocess
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

import disk_hygiene
import mix_ci

WATCHDOG_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS watchdog_runs (
    uid               TEXT PRIMARY KEY,
    host              TEXT NOT NULL,
    status            TEXT NOT NULL,
    checked_at        TEXT NOT NULL,
    ci_median_s       REAL,
    ci_p95_s          REAL,
    ci_median_rtf     REAL,
    ci_slowest_slug   TEXT NOT NULL DEFAULT '',
    ci_slowest_s      REAL,
    ci_top_phase      TEXT NOT NULL DEFAULT '',
    orders_done_24h   INTEGER NOT NULL DEFAULT 0,
    orders_stalled    INTEGER NOT NULL DEFAULT 0,
    ops_cpu_pct       INTEGER,
    ops_idle_flagged  INTEGER NOT NULL DEFAULT 0,
    simq_stale_count  INTEGER NOT NULL DEFAULT 0,
    disk_free_gb      REAL,
    cno_drift_min     REAL,
    findings_count    INTEGER NOT NULL DEFAULT 0,
    findings_json     TEXT NOT NULL DEFAULT '[]',
    actions_json      TEXT NOT NULL DEFAULT '[]',
    metrics_json      TEXT NOT NULL DEFAULT '{}',
    alert_post_id     INTEGER
);
CREATE INDEX IF NOT EXISTS idx_watchdog_runs_checked ON watchdog_runs(checked_at DESC);
"""

# Deterministic thresholds (plain, auditable defaults)
DEFAULT_CI_STAGE_A_BUDGET_S = 120.0
DEFAULT_CI_STAGE_A_SEVERE_S = 300.0
DEFAULT_CI_REGRESSION_RATIO = 2.0
DEFAULT_CI_REGRESSION_MIN_S = 30.0
DEFAULT_ORDER_STALL_HOURS = 2.0
DEFAULT_OPEN_ORDER_QUEUE_MIN = 15.0
DEFAULT_OPS_IDLE_CPU_PCT = 15
DEFAULT_SIMQ_STALE_MIN = 45.0
DEFAULT_HOMEBASE_MIN_DISK_GB = 22.0
DEFAULT_CNO_DRIFT_MIN = 30.0
DEFAULT_ALERT_DEDUP_HOURS = 4.0
DEFAULT_BEN_UNANSWERED_MIN = 5.0
DEFAULT_BEN_RELAUNCH_MIN = 10.0
DEFAULT_OVERLORD_RELAUNCH_COOLDOWN_S = 180.0
DEFAULT_BEN_LOOKBACK_HOURS = 24.0
DEFAULT_ETA_OVERDUE_GRACE_MIN = 2.0
DEFAULT_OVERLORD_BOOTSTRAP_PROMPT = (
    "<!-- resume-prompt -->\n"
    "You are **overlord**, running as tmux worker `w-overlord` on homebase. Post as `--from overlord`.\n\n"
    "1. Answer every unanswered `@ben` post immediately.\n"
    "2. Arm background `board wait --as overlord --orders --ben --workers --hosts --interval 5 --timeout 3600`.\n"
    "3. Coordinate active orders and respect homebase worker capacity."
)

_SEV_RANK = {"ok": 0, "warn": 1, "degraded": 2}
_PROFILE_IGNORE_KEYS = frozenset({"total_s", "wall_s", "elapsed_s", "span_s", "audio_s", "rtf"})
_CI_PROC_RE = re.compile(
    r"^\s*(?:(?:\S*/)?python\d*(?:\.\d+)?\s+)?(?:\S*/)?board\s+ci\s+(?:run|tick)\b",
    re.I,
)
_TARGETED_CI_RUN_RE = re.compile(r"(?:^|\s)(?:--project|-p|--stage|--deliver)\b", re.I)


def now_utc() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_iso(ts: str | None) -> datetime | None:
    s = (ts or "").strip()
    if not s:
        return None
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _percentile(vals: list[float], pct: float) -> float | None:
    if not vals:
        return None
    s = sorted(vals)
    if len(s) == 1:
        return s[0]
    k = (len(s) - 1) * (pct / 100.0)
    lo = int(k)
    hi = min(len(s) - 1, lo + 1)
    frac = k - lo
    return s[lo] * (1.0 - frac) + s[hi] * frac


def ensure_watchdog_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(WATCHDOG_SCHEMA_SQL)
    conn.commit()


def _extract_profile_info(raw: Any) -> tuple[float | None, dict[str, float]]:
    """Gracefully parse ci_runs.profile_json (supporting #181 dict/list/flat shapes)."""
    if not raw:
        return None, {}
    obj = raw
    if isinstance(raw, str):
        s = raw.strip()
        if not s:
            return None, {}
        try:
            obj = json.loads(s)
        except ValueError:
            return None, {}
    if not isinstance(obj, dict):
        return None, {}

    wall_s: float | None = None
    for k in ("wall_s", "total_s", "elapsed_s"):
        v = obj.get(k)
        if isinstance(v, (int, float)) and v > 0:
            wall_s = float(v)
            break

    phases: dict[str, float] = {}
    raw_phases = obj.get("phases")
    if isinstance(raw_phases, dict):
        for k, v in raw_phases.items():
            pname = str(k)[:-2] if str(k).endswith("_s") else str(k)
            if isinstance(v, (int, float)) and v >= 0:
                phases[pname] = float(v)
            elif isinstance(v, dict):
                for sk in ("wall_s", "elapsed_s", "s", "seconds", "duration_s"):
                    sv = v.get(sk)
                    if isinstance(sv, (int, float)) and sv >= 0:
                        phases[pname] = float(sv)
                        break
    elif isinstance(raw_phases, list):
        for item in raw_phases:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name") or item.get("phase") or "").strip()
            if not name:
                continue
            for sk in ("wall_s", "elapsed_s", "s", "seconds", "duration_s"):
                sv = item.get(sk)
                if isinstance(sv, (int, float)) and sv >= 0:
                    phases[name] = float(sv)
                    break

    # Also support flat numeric *_s keys on top-level profile dict
    if not phases:
        for k, v in obj.items():
            if k in _PROFILE_IGNORE_KEYS:
                continue
            if k.endswith("_s") and isinstance(v, (int, float)) and v >= 0:
                phases[k[:-2]] = float(v)

    if wall_s is None and phases:
        tot = sum(phases.values())
        if tot > 0:
            wall_s = tot
    return wall_s, phases


def analyze_ci_performance(
    conn: sqlite3.Connection,
    *,
    now_dt: datetime,
    window_hours: float = 72.0,
    budget_s: float = DEFAULT_CI_STAGE_A_BUDGET_S,
    severe_s: float = DEFAULT_CI_STAGE_A_SEVERE_S,
    regression_ratio: float = DEFAULT_CI_REGRESSION_RATIO,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Compute Stage A Mix CI wall-time median/p95, RTF, top profile_json phase, and regressions."""
    mix_ci.ensure_ci_schema(conn)
    run_cols = {r[1] for r in conn.execute("PRAGMA table_info(ci_runs)").fetchall()}
    has_profile_col = "profile_json" in run_cols
    cutoff_iso = (now_dt - timedelta(hours=window_hours)).strftime("%Y-%m-%dT%H:%M:%SZ")

    sel_prof = ", r.profile_json" if has_profile_col else ""
    rows = conn.execute(
        f"""SELECT r.uid, r.project_slug, r.stage, r.status, r.runner_host, r.cno_sha, r.cno_build,
                   r.started_at, r.finished_at, p.stage_a_from_s, p.stage_a_to_s{sel_prof}
            FROM ci_runs r
            LEFT JOIN ci_projects p ON p.slug = r.project_slug
            WHERE r.stage = 'a' AND r.status IN ('pass', 'fail')
              AND r.started_at != '' AND r.finished_at != ''
              AND r.started_at >= ?
            ORDER BY r.started_at DESC
            LIMIT 120""",
        (cutoff_iso,),
    ).fetchall()

    by_slug: dict[str, list[dict[str, Any]]] = {}
    all_walls: list[float] = []
    all_rtfs: list[float] = []
    phase_samples: dict[str, list[float]] = {}
    any_profile = False

    for row in rows:
        rd = dict(row)
        prof_wall, phases = _extract_profile_info(rd.get("profile_json") if has_profile_col else None)
        if phases or prof_wall is not None:
            any_profile = True
        wall_s = prof_wall
        if wall_s is None:
            t0 = _parse_iso(rd.get("started_at"))
            t1 = _parse_iso(rd.get("finished_at"))
            if t0 and t1:
                dt_s = (t1 - t0).total_seconds()
                if dt_s > 0.5:
                    wall_s = dt_s
        if wall_s is None or wall_s <= 0:
            continue
        f_s = rd.get("stage_a_from_s")
        t_s = rd.get("stage_a_to_s")
        span_s = float(t_s - f_s) if (isinstance(f_s, (int, float)) and isinstance(t_s, (int, float)) and t_s > f_s) else 30.0
        rtf = wall_s / max(1.0, span_s)
        slug = str(rd.get("project_slug") or "")
        entry = {
            "uid": rd["uid"],
            "slug": slug,
            "status": rd["status"],
            "runner_host": rd.get("runner_host") or "",
            "wall_s": round(wall_s, 2),
            "span_s": round(span_s, 1),
            "rtf": round(rtf, 2),
            "phases": {k: round(v, 2) for k, v in phases.items()},
            "top_phase": max(phases.items(), key=lambda kv: kv[1])[0] if phases else "",
            "started_at": rd["started_at"],
        }
        by_slug.setdefault(slug, []).append(entry)
        all_walls.append(wall_s)
        all_rtfs.append(rtf)
        for pk, pv in phases.items():
            phase_samples.setdefault(pk, []).append(pv)

    # Latest run per project for budget/slowest/regression checks
    latest_per_slug = {slug: items[0] for slug, items in by_slug.items() if items}
    median_s = round(statistics.median(all_walls), 1) if all_walls else None
    p95_s = round(_percentile(all_walls, 95.0), 1) if all_walls else None
    median_rtf = round(statistics.median(all_rtfs), 2) if all_rtfs else None

    slowest_slug = ""
    slowest_s: float | None = None
    if latest_per_slug:
        slowest_item = max(latest_per_slug.values(), key=lambda x: x["wall_s"])
        slowest_slug = slowest_item["slug"]
        slowest_s = slowest_item["wall_s"]

    top_phase = ""
    phase_summary: dict[str, dict[str, float]] = {}
    for pk, vals in phase_samples.items():
        phase_summary[pk] = {
            "median_s": round(statistics.median(vals), 2),
            "max_s": round(max(vals), 2),
        }
    if phase_summary:
        top_phase = max(phase_summary.items(), key=lambda kv: kv[1]["median_s"])[0]

    findings: list[dict[str, Any]] = []
    regressions: list[dict[str, Any]] = []
    over_budget: list[dict[str, Any]] = []

    for slug, items in sorted(by_slug.items()):
        latest = items[0]
        if len(items) >= 2:
            prior_walls = [it["wall_s"] for it in items[1:]]
            prior_med = statistics.median(prior_walls)
            if prior_med > 0 and latest["wall_s"] >= DEFAULT_CI_REGRESSION_MIN_S and (latest["wall_s"] / prior_med) > regression_ratio:
                regressions.append({
                    "slug": slug,
                    "latest_s": latest["wall_s"],
                    "prior_median_s": round(prior_med, 1),
                    "ratio": round(latest["wall_s"] / prior_med, 2),
                    "top_phase": latest["top_phase"],
                })
        if latest["wall_s"] > budget_s:
            over_budget.append({
                "slug": slug,
                "wall_s": latest["wall_s"],
                "rtf": latest["rtf"],
                "top_phase": latest["top_phase"],
            })

    over_budget.sort(key=lambda x: -x["wall_s"])
    if regressions:
        desc = ", ".join(
            f"{r['slug']} {r['latest_s']:.0f}s vs {r['prior_median_s']:.0f}s ({r['ratio']:.1f}×"
            + (f", phase={r['top_phase']}" if r["top_phase"] else "")
            + ")"
            for r in regressions[:4]
        )
        findings.append({
            "code": "ci_runtime_regression",
            "severity": "degraded",
            "summary": f"Mix CI Stage A regressed >{regression_ratio:.0f}×: {desc}",
            "details": {"regressions": regressions},
        })

    if over_budget:
        max_w = over_budget[0]["wall_s"]
        sev = "degraded" if (max_w > severe_s or any_profile) else "warn"
        top_str = ", ".join(
            f"{x['slug']} {x['wall_s']:.0f}s ({x['rtf']:.1f}× RT"
            + (f", {x['top_phase']}" if x["top_phase"] else "")
            + ")"
            for x in over_budget[:4]
        )
        phase_note = f"; slowest phase: {top_phase} ({phase_summary[top_phase]['median_s']}s med)" if top_phase else ""
        findings.append({
            "code": "ci_budget_exceeded",
            "severity": sev,
            "summary": f"{len(over_budget)} Mix CI Stage A project(s) exceed {budget_s:.0f}s budget: {top_str}{phase_note}",
            "details": {"budget_s": budget_s, "over_budget": over_budget[:10], "top_phase": top_phase},
        })

    metrics = {
        "sample_count": len(all_walls),
        "project_count": len(latest_per_slug),
        "has_profile_json": any_profile,
        "median_s": median_s,
        "p95_s": p95_s,
        "median_rtf": median_rtf,
        "slowest_slug": slowest_slug,
        "slowest_s": slowest_s,
        "top_phase": top_phase,
        "phases": phase_summary,
        "over_budget_count": len(over_budget),
        "regression_count": len(regressions),
    }
    return metrics, findings


def analyze_orders(
    conn: sqlite3.Connection,
    *,
    now_dt: datetime,
    stall_hours: float = DEFAULT_ORDER_STALL_HOURS,
    workers: list[dict[str, Any]] | None = None,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Measure 24h order delivery velocity and flag open/running orders stalled >2h.

    Waiting orders (DB status='waiting' or running orders whose live worker is currently
    waiting on a queue/resource/dependency) are explicitly excluded from `orders_stalled`.
    """
    cutoff_24h = (now_dt - timedelta(hours=24)).strftime("%Y-%m-%dT%H:%M:%SZ")
    done_24h = int(
        conn.execute(
            "SELECT COUNT(*) FROM orders WHERE status = 'delivered' AND COALESCE(NULLIF(delivered_at, ''), updated_at) >= ?",
            (cutoff_24h,),
        ).fetchone()[0]
    )

    active_rows = conn.execute(
        """SELECT id, title, status, worker, host, room, post_id, eta_at, started_at, created_at, updated_at
           FROM orders WHERE status IN ('open', 'running', 'waiting') ORDER BY id ASC"""
    ).fetchall()

    waiting_worker_sessions: set[str] = set()
    for w in workers or ():
        if not isinstance(w, dict):
            continue
        if w.get("waiting") or str(w.get("state") or "").strip().lower() == "waiting":
            sess = str(w.get("session") or "").strip().lower()
            name = str(w.get("name") or "").strip().lower()
            if sess:
                waiting_worker_sessions.add(sess)
                if sess.startswith("w-"):
                    waiting_worker_sessions.add(sess[2:])
            if name:
                waiting_worker_sessions.add(name)
                waiting_worker_sessions.add(f"w-{name}" if not name.startswith("w-") else name)

    stalled: list[dict[str, Any]] = []
    open_unassigned_ready: list[dict[str, Any]] = []
    waiting_count = 0
    stall_sec = stall_hours * 3600.0

    for row in active_rows:
        o = dict(row)
        oid = int(o["id"])
        worker = str(o.get("worker") or "").strip()
        if o["status"] == "waiting" or (o["status"] == "running" and worker and worker.lower() in waiting_worker_sessions):
            waiting_count += 1
            continue
        eta_dt = _parse_iso(o.get("eta_at"))
        # An active future ETA means the worker recently gave an honest estimate still in range
        if eta_dt and eta_dt > now_dt:
            continue

        # Latest activity across order timestamps and any recent board post by worker or referencing #oid
        ts_candidates = [
            _parse_iso(o.get("updated_at")),
            _parse_iso(o.get("started_at")),
            _parse_iso(o.get("created_at")),
        ]
        if worker:
            prow = conn.execute(
                "SELECT MAX(created_at) FROM posts WHERE LOWER(author) = LOWER(?)",
                (worker,),
            ).fetchone()
            if prow and prow[0]:
                ts_candidates.append(_parse_iso(prow[0]))
        valid_ts = [t for t in ts_candidates if t is not None]
        last_act = max(valid_ts) if valid_ts else now_dt
        idle_s = max(0.0, (now_dt - last_act).total_seconds())

        if o["status"] == "open" and not worker:
            created_dt = _parse_iso(o.get("created_at")) or last_act
            q_min = max(0.0, (now_dt - created_dt).total_seconds() / 60.0)
            if q_min >= DEFAULT_OPEN_ORDER_QUEUE_MIN:
                open_unassigned_ready.append({"id": oid, "title": o["title"], "queued_min": round(q_min, 1)})

        eta_overdue_s = (now_dt - eta_dt).total_seconds() if eta_dt else None
        if idle_s > stall_sec and (eta_overdue_s is None or eta_overdue_s > 1800.0):
            stalled.append({
                "id": oid,
                "title": str(o.get("title") or "")[:80],
                "status": o["status"],
                "worker": worker,
                "idle_hours": round(idle_s / 3600.0, 2),
                "eta_at": o.get("eta_at") or "",
            })

    findings: list[dict[str, Any]] = []
    if stalled:
        worst_h = max(s["idle_hours"] for s in stalled)
        sev = "degraded" if (len(stalled) >= 2 or worst_h >= 4.0) else "warn"
        brief = ", ".join(
            f"#{s['id']} ({s['status']}" + (f" @{s['worker']}" if s["worker"] else "") + f", {s['idle_hours']:.1f}h idle)"
            for s in stalled[:5]
        )
        findings.append({
            "code": "orders_stalled",
            "severity": sev,
            "summary": f"{len(stalled)} open/running order(s) stalled >{stall_hours:.0f}h: {brief}",
            "details": {"stalled": stalled},
        })

    metrics = {
        "delivered_24h": done_24h,
        "active_count": len(active_rows),
        "open_count": sum(1 for r in active_rows if r["status"] == "open"),
        "running_count": sum(1 for r in active_rows if r["status"] == "running"),
        "waiting_count": waiting_count,
        "stalled_count": len(stalled),
        "stalled": stalled,
        "open_unassigned_ready": open_unassigned_ready,
    }
    return metrics, findings


def _terminate_ci_daemon_pids(
    pids: list[int],
    *,
    ps_fn: Callable[[], list[tuple[int, int, str]]] | None = None,
    kill_fn: Callable[[int, int], None] | None = None,
) -> list[int]:
    """Terminate stale `board ci` daemon PIDs and their descendant simq/audio-route/cno children."""
    roots = {int(p) for p in pids if int(p) > 1 and int(p) != os.getpid()}
    if not roots:
        return []
    procs = (ps_fn or mix_ci._list_local_processes)()
    children_by_ppid: dict[int, list[int]] = {}
    for pid, ppid, _args in procs:
        if pid > 1:
            children_by_ppid.setdefault(ppid, []).append(pid)
    descendants: set[int] = set()
    stack = list(roots)
    while stack:
        cur = stack.pop()
        for ch in children_by_ppid.get(cur, ()):
            if ch not in roots and ch not in descendants and ch != os.getpid():
                descendants.add(ch)
                stack.append(ch)
    ordered = sorted(descendants) + sorted(roots)
    killed: list[int] = []
    killer = kill_fn or os.kill
    for pid in ordered:
        with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
            killer(pid, signal.SIGTERM)
            killed.append(pid)
    return killed


def find_stale_ci_daemons(
    *,
    code_paths: list[Path] | None = None,
    proc_list: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Detect running `board ci run` / `board ci tick` processes started before code on disk changed."""
    paths = code_paths or [
        Path(mix_ci.__file__).resolve(),
        Path(mix_ci.__file__).resolve().parent.parent / "bin" / "board",
    ]
    latest_mtime = 0.0
    for p in paths:
        with contextlib.suppress(OSError):
            st = p.stat()
            if st.st_mtime > latest_mtime:
                latest_mtime = st.st_mtime
    if latest_mtime <= 0:
        return []

    procs = proc_list
    if procs is None:
        procs = _scan_local_ci_processes()

    stale: list[dict[str, Any]] = []
    for pr in procs:
        cmd = str(pr.get("command") or "")
        if not _CI_PROC_RE.match(cmd) or _TARGETED_CI_RUN_RE.search(cmd):
            continue
        pid = int(pr.get("pid") or 0)
        if pid <= 0 or pid == os.getpid():
            continue
        started_ts = pr.get("started_ts")
        if isinstance(started_ts, (int, float)) and started_ts > 0 and started_ts < (latest_mtime - 2.0):
            stale.append({
                "pid": pid,
                "started_ts": float(started_ts),
                "code_mtime": float(latest_mtime),
                "stale_by_min": round((latest_mtime - float(started_ts)) / 60.0, 1),
                "command": cmd[:180],
            })
    return stale


def _scan_local_ci_processes() -> list[dict[str, Any]]:
    if os.environ.get("BOARD_NO_OS_SCAN") == "1":
        return []
    out: list[dict[str, Any]] = []
    try:
        res = subprocess.run(
            ["ps", "-eo", "pid=,etime=,command="],
            capture_output=True, text=True, timeout=5,
        )
        if res.returncode != 0:
            return []
        now_ts = time.time()
        for raw in res.stdout.splitlines():
            line = raw.strip()
            if not line:
                continue
            parts = line.split(None, 2)
            if len(parts) < 3 or not parts[0].isdigit():
                continue
            pid = int(parts[0])
            etime_s = _parse_ps_etime(parts[1])
            if etime_s is None:
                continue
            cmd = parts[2]
            if _CI_PROC_RE.match(cmd):
                out.append({"pid": pid, "started_ts": now_ts - etime_s, "command": cmd})
    except (OSError, subprocess.SubprocessError):
        return []
    return out


def _parse_ps_etime(s: str) -> float | None:
    """Parse ps etime format `[[DD-]HH:]MM:SS` into elapsed seconds."""
    m = re.match(r"^(?:(\d+)-)?(?:(\d+):)?(\d+):(\d+)$", s.strip())
    if not m:
        return None
    days = int(m.group(1) or 0)
    hours = int(m.group(2) or 0)
    mins = int(m.group(3) or 0)
    secs = int(m.group(4) or 0)
    return float(days * 86400 + hours * 3600 + mins * 60 + secs)


def _check_gh_linux_arm64_active() -> bool | None:
    if os.environ.get("BOARD_NO_CONTINUO") == "1" or os.environ.get("BOARD_NO_OS_SCAN") == "1":
        return None
    tool_repo = (os.environ.get("BOARD_CI_TOOL_REPO") or "").strip()
    if not tool_repo:
        return None
    gh_bin = shutil.which("gh")
    if not gh_bin:
        return None
    try:
        res = subprocess.run(
            [gh_bin, "run", "list", "-R", tool_repo, "-w", "linux-arm64-cli.yml", "-L", "3", "--json", "status"],
            capture_output=True, text=True, timeout=8,
        )
        if res.returncode != 0:
            return None
        runs = json.loads(res.stdout or "[]")
        return any(
            str(r.get("status") or "").lower() in ("queued", "in_progress", "waiting", "pending")
            for r in runs if isinstance(r, dict)
        )
    except Exception:
        return None


def _get_origin_commit_ts(continuo_dir: Path | None, ops_worker: dict[str, Any] | None) -> float | None:
    if isinstance(ops_worker, dict):
        orig = ops_worker.get("origin")
        if isinstance(orig, dict) and isinstance(orig.get("commit_ts"), (int, float)):
            return float(orig["commit_ts"])
    cdir = continuo_dir or mix_ci.default_continuo_dir()
    if cdir and (cdir / ".git").exists():
        try:
            r = subprocess.run(
                ["git", "-C", str(cdir), "show", "-s", "--format=%ct", "origin/main"],
                capture_output=True, text=True, timeout=5,
            )
            if r.returncode == 0 and r.stdout.strip().isdigit():
                return float(int(r.stdout.strip()))
        except (OSError, subprocess.SubprocessError):
            pass
    return None


def _default_board_state_dir() -> Path:
    env_dir = (os.environ.get("BOARD_STATE_DIR") or "").strip()
    if env_dir:
        return Path(env_dir).expanduser()
    env_db = (os.environ.get("BOARD_DB") or "").strip()
    if env_db:
        return Path(env_db).expanduser().parent
    return Path.home() / ".local" / "state" / "board"


def overlord_handoff_path(state_dir: Path | None = None) -> Path:
    override = (os.environ.get("BOARD_OVERLORD_HANDOFF") or "").strip()
    if override and state_dir is None:
        return Path(override).expanduser()
    base = state_dir if state_dir is not None else _default_board_state_dir()
    return base / "overlord-handoff.md"


def overlord_watchdog_state_path(state_dir: Path | None = None) -> Path:
    base = state_dir if state_dir is not None else _default_board_state_dir()
    return base / "overlord-watchdog-state.json"


_RELAUNCH_BANNER_PREFIX = "[WATCHDOG AUTO-RELAUNCH:"
_TRIVIAL_BEN_ACK_RE = re.compile(
    r"^(?:ok|okay|great|thanks|thank you|approved|got it|sounds good)[.!\s]*$",
    re.I,
)
_AUTO_LOGGED_BEN_RE = re.compile(
    r"^(?:\[sounds good\]|blind test\s*\[)",
    re.I,
)


def _strip_relaunch_header(text: str) -> str:
    body = (text or "").strip()
    if body.startswith("<!-- resume-prompt -->"):
        body = body[len("<!-- resume-prompt -->"):].lstrip("\n")
    lines = body.splitlines()
    while lines and (
        lines[0].startswith(_RELAUNCH_BANNER_PREFIX)
        or lines[0].startswith("Answer these unanswered @ben post(s) FIRST:")
        or not lines[0].strip()
    ):
        lines.pop(0)
    return "\n".join(lines).strip()


def save_overlord_handoff(prompt: str, path: Path | None = None) -> Path | None:
    text = (prompt or "").strip()
    if not text:
        return None
    # Never overwrite the saved handoff with a watchdog auto-relaunch wrapper.
    if _RELAUNCH_BANNER_PREFIX in text:
        return None
    dest = path if path is not None else overlord_handoff_path()
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.parent / f".{dest.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp"
    tmp.write_text(text + "\n", encoding="utf-8")
    os.replace(tmp, dest)
    return dest


def load_overlord_handoff(
    path: Path | None = None,
    *,
    unanswered_posts: list[dict[str, Any]] | None = None,
    reason: str = "",
) -> str:
    src = path if path is not None else overlord_handoff_path()
    base = ""
    with contextlib.suppress(OSError):
        if src.is_file():
            base = _strip_relaunch_header(src.read_text(encoding="utf-8"))
    if not base:
        base = _strip_relaunch_header(DEFAULT_OVERLORD_BOOTSTRAP_PROMPT)
    if not unanswered_posts and not reason:
        return "<!-- resume-prompt -->\n" + base
    lines = ["<!-- resume-prompt -->"]
    why = reason or "watchdog recovery"
    lines.append(f"{_RELAUNCH_BANNER_PREFIX} {why}]")
    if unanswered_posts:
        ids = ", ".join(f"#{p['id']} ({p['age_min']:.0f}m)" for p in unanswered_posts[:12])
        lines.append(f"Answer these unanswered @ben post(s) FIRST: {ids}")
    lines.append("")
    lines.append(base)
    return "\n".join(lines)


def is_overlord_live(workers: list[dict[str, Any]] | None) -> bool:
    for w in workers or []:
        if not isinstance(w, dict):
            continue
        sess = str(w.get("session") or "").strip().lower()
        name = str(w.get("name") or "").strip().lower()
        if sess != "w-overlord" and name != "overlord":
            continue
        if w.get("parked"):
            continue
        if w.get("alive") is False:
            continue
        state = str(w.get("state") or "").strip().lower()
        if state in ("parked", "exited", "dead"):
            continue
        return True
    return False


def _is_non_question_ben_post(body: str, tags: str = "") -> bool:
    tag_set = {t.strip().lower() for t in (tags or "").split(",") if t.strip()}
    if "chat" in tag_set:
        return True
    cleaned = re.sub(r"\s+", " ", str(body or "")).strip()
    if not cleaned:
        return True
    if _TRIVIAL_BEN_ACK_RE.match(cleaned):
        return True
    if _AUTO_LOGGED_BEN_RE.match(cleaned):
        return True
    return False


def _latest_overlord_post_ts(conn: sqlite3.Connection) -> float | None:
    with contextlib.suppress(sqlite3.Error):
        row = conn.execute(
            "SELECT created_at FROM posts WHERE LOWER(author) = 'overlord' ORDER BY id DESC LIMIT 1"
        ).fetchone()
        if row is not None:
            dt = _parse_iso(row["created_at"] if isinstance(row, sqlite3.Row) else row[0])
            if dt is not None:
                return dt.timestamp()
    return None


def find_unanswered_ben_posts(
    conn: sqlite3.Connection,
    *,
    now_dt: datetime,
    grace_min: float = DEFAULT_BEN_UNANSWERED_MIN,
    lookback_hours: float = DEFAULT_BEN_LOOKBACK_HOURS,
    ben_author: str = "ben",
) -> list[dict[str, Any]]:
    """Return open @ben board posts older than `grace_min` (within `lookback_hours`) with no non-ben reply."""
    cols = {r[1] for r in conn.execute("PRAGMA table_info(posts)").fetchall()}
    if not cols or "author" not in cols or "created_at" not in cols:
        return []
    lo_iso = (now_dt - timedelta(hours=lookback_hours)).strftime("%Y-%m-%dT%H:%M:%SZ")
    hi_iso = (now_dt - timedelta(minutes=max(0.0, float(grace_min)))).strftime("%Y-%m-%dT%H:%M:%SZ")
    has_status = "status" in cols
    has_parent = "parent_id" in cols
    has_thread = "thread_id" in cols
    has_channel = "channel" in cols
    has_tags = "tags" in cols
    status_clause = " AND COALESCE(status, 'open') != 'resolved'" if has_status else ""
    sel_parent = "parent_id" if has_parent else "NULL AS parent_id"
    sel_thread = "thread_id" if has_thread else "NULL AS thread_id"
    sel_channel = "channel" if has_channel else "'' AS channel"
    sel_tags = "tags" if has_tags else "'' AS tags"

    ben_rows = conn.execute(
        f"SELECT id, {sel_thread}, {sel_parent}, {sel_channel}, {sel_tags}, body, created_at FROM posts "
        f"WHERE LOWER(author) = LOWER(?) AND created_at >= ? AND created_at <= ?{status_clause} "
        f"ORDER BY id ASC",
        (ben_author, lo_iso, hi_iso),
    ).fetchall()
    if not ben_rows:
        return []

    min_ben_id = int(ben_rows[0]["id"])
    reply_rows = conn.execute(
        f"SELECT id, {sel_thread}, {sel_parent}, author, body FROM posts "
        f"WHERE id > ? AND LOWER(author) != LOWER(?) ORDER BY id ASC",
        (min_ben_id, ben_author),
    ).fetchall()

    # Map thread_id and parent_id -> max non-ben reply id, and keep non-ben bodies for cross-post `#ID` answers.
    max_reply_by_parent: dict[int, int] = {}
    max_reply_by_thread: dict[int, int] = {}
    non_ben_posts: list[tuple[int, str]] = []
    for rr in reply_rows:
        rid = int(rr["id"])
        pid = rr["parent_id"]
        if pid is not None:
            pid_i = int(pid)
            if rid > max_reply_by_parent.get(pid_i, 0):
                max_reply_by_parent[pid_i] = rid
        tid = rr["thread_id"]
        if tid is not None:
            tid_i = int(tid)
            if rid > max_reply_by_thread.get(tid_i, 0):
                max_reply_by_thread[tid_i] = rid
        non_ben_posts.append((rid, str(rr["body"] or "")))

    unanswered: list[dict[str, Any]] = []
    for br in ben_rows:
        if _is_non_question_ben_post(str(br["body"] or ""), str(br["tags"] or "")):
            continue
        bid = int(br["id"])
        bparent = int(br["parent_id"]) if br["parent_id"] is not None else None
        bthread = int(br["thread_id"]) if br["thread_id"] is not None else None
        answered = False
        if max_reply_by_parent.get(bid, 0) > bid:
            answered = True
        elif bparent is not None and max_reply_by_parent.get(bparent, 0) > bid:
            answered = True
        elif bthread is not None and max_reply_by_thread.get(bthread, 0) > bid:
            answered = True
        else:
            ref_pat = re.compile(rf"(?<!\d)#{bid}(?!\d)")
            for oid, obody in non_ben_posts:
                if oid > bid and ref_pat.search(obody):
                    answered = True
                    break
        if answered:
            continue
        created_dt = _parse_iso(br["created_at"])
        age_min = round(max(0.0, (now_dt - created_dt).total_seconds() / 60.0), 1) if created_dt else float(grace_min)
        snippet = re.sub(r"\s+", " ", str(br["body"] or "")).strip()[:120]
        unanswered.append({
            "id": bid,
            "thread_id": bthread,
            "parent_id": bparent,
            "channel": str(br["channel"] or ""),
            "created_at": str(br["created_at"] or ""),
            "age_min": age_min,
            "snippet": snippet,
        })
    return unanswered


def _load_overlord_wd_state(path: Path) -> dict[str, Any]:
    with contextlib.suppress(OSError, ValueError):
        if path.is_file():
            obj = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(obj, dict):
                return obj
    return {}


def _save_overlord_wd_state(path: Path, state: dict[str, Any]) -> None:
    with contextlib.suppress(OSError):
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.parent / f".{path.name}.{os.getpid()}.tmp"
        tmp.write_text(json.dumps(state, indent=2), encoding="utf-8")
        os.replace(tmp, path)


def find_overdue_order_etas(
    conn: sqlite3.Connection,
    *,
    now_dt: datetime,
    grace_min: float = DEFAULT_ETA_OVERDUE_GRACE_MIN,
) -> list[dict[str, Any]]:
    """Return active (open/running) orders whose promised `eta_at` has passed by >= `grace_min`."""
    cols = {r[1] for r in conn.execute("PRAGMA table_info(orders)").fetchall()}
    if not cols or "eta_at" not in cols or "status" not in cols:
        return []
    has_post_id = "post_id" in cols
    has_worker = "worker" in cols
    sel_pid = "post_id" if has_post_id else "NULL AS post_id"
    sel_w = "COALESCE(worker, '') AS worker" if has_worker else "'' AS worker"
    rows = conn.execute(
        f"SELECT id, title, status, {sel_w}, {sel_pid}, eta_at FROM orders "
        "WHERE status IN ('open', 'running') AND COALESCE(eta_at, '') != '' "
        "ORDER BY eta_at ASC, id ASC"
    ).fetchall()
    overdue: list[dict[str, Any]] = []
    min_s = max(0.0, float(grace_min)) * 60.0
    for r in rows:
        eta_raw = str(r["eta_at"] or "").strip()
        eta_dt = _parse_iso(eta_raw)
        if eta_dt is None:
            continue
        delta_s = (now_dt - eta_dt).total_seconds()
        if delta_s < min_s:
            continue
        eta_local = eta_dt.astimezone().strftime("%H:%M %Z")
        overdue.append({
            "id": int(r["id"]),
            "title": str(r["title"] or ""),
            "status": str(r["status"] or ""),
            "worker": str(r["worker"] or ""),
            "post_id": int(r["post_id"]) if r["post_id"] is not None else None,
            "eta_at": eta_raw,
            "eta_local": eta_local,
            "overdue_min": round(delta_s / 60.0, 1),
        })
    return overdue


def check_overlord_health(
    conn: sqlite3.Connection,
    *,
    now_dt: datetime | None = None,
    local_host: str = "homebase",
    workers: list[dict[str, Any]] | None = None,
    overlord_live: bool | None = None,
    unanswered_grace_min: float = DEFAULT_BEN_UNANSWERED_MIN,
    relaunch_after_min: float = DEFAULT_BEN_RELAUNCH_MIN,
    cooldown_s: float = DEFAULT_OVERLORD_RELAUNCH_COOLDOWN_S,
    eta_grace_min: float = DEFAULT_ETA_OVERDUE_GRACE_MIN,
    ben_author: str = "ben",
    act: bool = False,
    handoff_path: Path | None = None,
    state_path: Path | None = None,
    relaunch_fn: Callable[[str, str, list[dict[str, Any]]], dict[str, Any]] | None = None,
    nudge_fn: Callable[[list[dict[str, Any]]], dict[str, Any]] | None = None,
    eta_nudge_fn: Callable[[list[dict[str, Any]]], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Deterministic check (zero LLM calls) that overlord is live, answering @ben posts, and catching missed order ETAs."""
    now = now_dt or datetime.now(timezone.utc)
    now_ts = now.timestamp()
    live = bool(overlord_live) if overlord_live is not None else is_overlord_live(workers)
    unanswered = find_unanswered_ben_posts(
        conn, now_dt=now, grace_min=unanswered_grace_min, ben_author=ben_author,
    )
    overdue_etas = find_overdue_order_etas(
        conn, now_dt=now, grace_min=eta_grace_min,
    )

    findings: list[dict[str, Any]] = []
    actions: list[dict[str, Any]] = []
    st_path = state_path if state_path is not None else overlord_watchdog_state_path()
    wd_state = _load_overlord_wd_state(st_path)

    if not live:
        findings.append({
            "code": "overlord_missing",
            "severity": "degraded",
            "summary": f"no live w-overlord worker on {local_host}" + (
                f" ({len(unanswered)} @ben post(s) unanswered)" if unanswered else ""
            ),
            "details": {"host": local_host, "unanswered_ids": [p["id"] for p in unanswered]},
        })
    if unanswered:
        oldest = max(p["age_min"] for p in unanswered)
        ids_s = ", ".join(f"#{p['id']} ({p['age_min']:.0f}m)" for p in unanswered[:6])
        findings.append({
            "code": "ben_posts_unanswered",
            "severity": "degraded",
            "summary": f"{len(unanswered)} @ben post(s) unanswered >={unanswered_grace_min:.0f}m (oldest {oldest:.0f}m): {ids_s}",
            "details": {"posts": unanswered[:10], "oldest_min": oldest},
        })
    if overdue_etas:
        ids_s = ", ".join(f"#{o['id']} (promised {o['eta_local']}, +{o['overdue_min']:.0f}m)" for o in overdue_etas[:6])
        findings.append({
            "code": "order_eta_overdue",
            "severity": "degraded",
            "summary": f"{len(overdue_etas)} active order(s) past promised ETA: {ids_s}",
            "details": {"orders": overdue_etas[:10]},
        })

    if act:
        last_relaunch_ts = float(wd_state.get("last_relaunch_ts") or 0.0)
        since_relaunch = now_ts - last_relaunch_ts
        should_relaunch = False
        relaunch_reason = ""
        if not live:
            should_relaunch = True
            relaunch_reason = "overlord_missing"
        elif unanswered:
            current_ids = {int(p["id"]) for p in unanswered}
            nudge_grace_s = max(120.0, (float(relaunch_after_min) - float(unanswered_grace_min)) * 60.0)
            last_ol_ts = _latest_overlord_post_ts(conn)
            overlord_active_recently = (
                last_ol_ts is not None
                and (now_ts - last_ol_ts) < max(60.0, float(unanswered_grace_min) * 60.0)
            )
            raw_prev_ids = wd_state.get("last_nudged_ids")
            prev_nudged_ids = {int(x) for x in raw_prev_ids} if isinstance(raw_prev_ids, list) else set()
            if not prev_nudged_ids and wd_state.get("last_nudged_oldest_id") is not None:
                prev_nudged_ids.add(int(wd_state["last_nudged_oldest_id"]))
            prev_nudged_ts = float(wd_state.get("last_nudged_ts") or 0.0)
            since_nudge = (now_ts - prev_nudged_ts) if prev_nudged_ts > 0 else -1.0
            posted_since_nudge = (
                last_ol_ts is not None and prev_nudged_ts > 0 and last_ol_ts > prev_nudged_ts
            )
            still_unanswered_after_nudge = bool(prev_nudged_ids & current_ids)
            if (
                still_unanswered_after_nudge
                and prev_nudged_ts > 0
                and since_nudge >= nudge_grace_s
                and not posted_since_nudge
                and not overlord_active_recently
            ):
                should_relaunch = True
                relaunch_reason = "ben_posts_unanswered_stalled"
            elif not still_unanswered_after_nudge or prev_nudged_ts <= 0 or since_nudge >= nudge_grace_s:
                if nudge_fn is not None:
                    nres = nudge_fn(unanswered)
                    actions.append({"action": "nudge_overlord", "post_ids": [p["id"] for p in unanswered], **nres})
                else:
                    actions.append({"action": "nudge_overlord_skipped", "reason": "no_nudge_fn"})
                wd_state["last_nudged_ids"] = sorted(current_ids)
                wd_state["last_nudged_oldest_id"] = unanswered[0]["id"]
                wd_state["last_nudged_ts"] = now_ts
                _save_overlord_wd_state(st_path, wd_state)
            else:
                actions.append({
                    "action": "nudge_overlord_waiting",
                    "post_ids": [p["id"] for p in unanswered],
                    "wait_s": round(nudge_grace_s - since_nudge, 1),
                })
        else:
            if wd_state.get("last_nudged_oldest_id") is not None or wd_state.get("last_nudged_ids"):
                wd_state.pop("last_nudged_oldest_id", None)
                wd_state.pop("last_nudged_ids", None)
                wd_state.pop("last_nudged_ts", None)
                _save_overlord_wd_state(st_path, wd_state)

        if live and not should_relaunch:
            raw_eta_map = wd_state.get("last_overdue_eta_nudged")
            prev_eta_map = {str(k): str(v) for k, v in raw_eta_map.items()} if isinstance(raw_eta_map, dict) else {}
            active_overdue_map = {str(o["id"]): o["eta_at"] for o in overdue_etas}
            newly_overdue = [o for o in overdue_etas if prev_eta_map.get(str(o["id"])) != o["eta_at"]]
            pruned_map = {k: v for k, v in prev_eta_map.items() if active_overdue_map.get(k) == v}
            if newly_overdue:
                if eta_nudge_fn is not None:
                    eres = eta_nudge_fn(newly_overdue)
                    actions.append({"action": "nudge_overlord_eta", "order_ids": [o["id"] for o in newly_overdue], **eres})
                    if eres.get("ok", True):
                        for o in newly_overdue:
                            pruned_map[str(o["id"])] = o["eta_at"]
                else:
                    actions.append({"action": "nudge_overlord_eta_skipped", "order_ids": [o["id"] for o in newly_overdue], "reason": "no_eta_nudge_fn"})
            if pruned_map != prev_eta_map:
                if pruned_map:
                    wd_state["last_overdue_eta_nudged"] = pruned_map
                else:
                    wd_state.pop("last_overdue_eta_nudged", None)
                _save_overlord_wd_state(st_path, wd_state)

        if should_relaunch:
            if last_relaunch_ts > 0 and since_relaunch < cooldown_s:
                actions.append({
                    "action": "relaunch_overlord_cooldown",
                    "reason": relaunch_reason,
                    "wait_s": round(cooldown_s - since_relaunch, 1),
                })
            else:
                prompt = load_overlord_handoff(
                    handoff_path, unanswered_posts=unanswered, reason=relaunch_reason,
                )
                if relaunch_fn is not None:
                    rres = relaunch_fn(prompt, relaunch_reason, unanswered)
                else:
                    rres = _default_relaunch_overlord(prompt)
                actions.append({
                    "action": "relaunch_overlord",
                    "reason": relaunch_reason,
                    "unanswered_ids": [p["id"] for p in unanswered],
                    **rres,
                })
                if rres.get("ok", True):
                    wd_state["last_relaunch_ts"] = now_ts
                    wd_state["last_relaunch_reason"] = relaunch_reason
                    wd_state.pop("last_nudged_oldest_id", None)
                    wd_state.pop("last_nudged_ids", None)
                    wd_state.pop("last_nudged_ts", None)
                    _save_overlord_wd_state(st_path, wd_state)

    status = "degraded" if findings else "ok"
    return {
        "host": local_host,
        "status": status,
        "ok": status == "ok",
        "checked_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "overlord_live": live,
        "unanswered_ben_posts": unanswered,
        "overdue_order_etas": overdue_etas,
        "findings": findings,
        "actions": actions,
    }


def _default_relaunch_overlord(prompt: str) -> dict[str, Any]:
    board_bin = shutil.which("board") or str(Path(mix_ci.__file__).resolve().parent.parent / "bin" / "board")
    projects_dir = str(Path.home() / "Projects")
    tmp_path = ""
    try:
        # Clear any wedged/dead w-overlord tmux session before respawning cleanly.
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            subprocess.run(["tmux", "kill-session", "-t", "w-overlord"], capture_output=True, text=True, timeout=5)
        tmp_dir = _default_board_state_dir()
        tmp_dir.mkdir(parents=True, exist_ok=True)
        pf = tmp_dir / f"overlord-relaunch-{os.getpid()}-{uuid.uuid4().hex[:6]}.md"
        pf.write_text(prompt, encoding="utf-8")
        tmp_path = str(pf)
        res = subprocess.run(
            [board_bin, "worker", "spawn", "overlord", "--dir", projects_dir, "--prompt-file", tmp_path, "--json"],
            capture_output=True, text=True, timeout=30,
        )
        return {
            "ok": res.returncode == 0,
            "returncode": res.returncode,
            "detail": (res.stdout or res.stderr or "").strip()[:240],
        }
    except Exception as exc:
        return {"ok": False, "error": str(exc)}
    finally:
        if tmp_path:
            with contextlib.suppress(OSError):
                Path(tmp_path).unlink(missing_ok=True)


# ---------------------------------------------------------------------------
# Hourly deterministic hardware / queue table (#352)
# ---------------------------------------------------------------------------
EXPECTED_HOSTS = ("homebase", "ops", "Beethovens-MacBook-Pro")
OPS_CNO_WORKER = "ops-cno-worker"
_HEAVY_KINDS = frozenset({"heavy", "mix", "build"})
_HEAVY_TOKENS = ("cno ", "cno-", "mix ci", "board ci", "bin/build", "cmake", "pytest", "heavy")


def is_heavy_simq_job(j: dict[str, Any]) -> bool:
    """A simq job that needs a heavy slot. Normalized board jobs carry `kind`/`label`/`project`
    (never `command`), so judge by kind first, then by any text field."""
    if bool(j.get("heavy") or j.get("is_heavy")):
        return True
    if str(j.get("kind") or "").lower() in _HEAVY_KINDS:
        return True
    text = " ".join(str(j.get(k) or "") for k in ("command", "cmd", "label", "project")).lower()
    return any(tok in text for tok in _HEAVY_TOKENS)


def simq_counts(jobs: list[dict[str, Any]], host: str | None = None, *, default_host: str = "") -> dict[str, int]:
    """Running / waiting / heavy-waiting simq job counts, optionally for one host (jobs without host -> default_host)."""
    want = (host or "").strip().lower()
    out = {"running": 0, "waiting": 0, "heavy_waiting": 0}
    for j in jobs:
        if not isinstance(j, dict):
            continue
        if want and str(j.get("host") or default_host).strip().lower() != want:
            continue
        st = str(j.get("state") or "").lower()
        if st == "running":
            out["running"] += 1
        elif st == "waiting":
            out["waiting"] += 1
            if is_heavy_simq_job(j):
                out["heavy_waiting"] += 1
    return out


def _num(v: Any) -> float | None:
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def _active_ci_runs_by_host(conn: sqlite3.Connection, local_host: str) -> dict[str, int]:
    out: dict[str, int] = {}
    with contextlib.suppress(sqlite3.Error):
        for r in conn.execute("SELECT runner_host, COUNT(*) AS n FROM ci_runs WHERE status = 'running' GROUP BY runner_host"):
            k = (str(r[0] or "").strip() or local_host).lower()
            out[k] = out.get(k, 0) + int(r[1])
    return out


def build_fleet_table(
    conn: sqlite3.Connection,
    *,
    hosts: list[dict[str, Any]],
    simq_jobs: list[dict[str, Any]],
    ops_raw: dict[str, Any],
    ops_jobs: dict[str, Any],
    ops_reach: bool,
    local_host: str,
) -> list[dict[str, Any]]:
    """One deterministic row per host (every expected host always present) + ops-cno-worker."""
    ci_by_host = _active_ci_runs_by_host(conn, local_host)
    rows: list[dict[str, Any]] = []
    seen: set[str] = set()
    entries = [h for h in hosts if isinstance(h, dict) and h.get("host")]
    by_name = {str(h["host"]).lower(): h for h in entries}
    names = [str(h["host"]) for h in entries if str(h["host"]).lower() != OPS_CNO_WORKER]
    for exp in EXPECTED_HOSTS:
        if exp.lower() not in {n.lower() for n in names}:
            names.append(exp)
    for name in names:
        key = name.lower()
        if key in seen:
            continue
        seen.add(key)
        h = by_name.get(key)
        if h is None:
            rows.append({"host": name, "reachable": False, "cpu_pct": None, "ram_used_gb": None, "ram_total_gb": None,
                         "load_1m": None, "active_workers": None, "waiting_workers": None, "parked_workers": None,
                         "simq_running": None, "simq_waiting": None, "ci_runs": ci_by_host.get(key, 0)})
            continue
        hl = h.get("host_load") if isinstance(h.get("host_load"), dict) else {}
        sc = simq_counts(simq_jobs, name, default_host=local_host)
        rows.append({
            "host": name, "reachable": True,
            "cpu_pct": _num(hl.get("cpu_busy_pct") if hl.get("cpu_busy_pct") is not None else h.get("cpu_busy_pct")),
            "ram_used_gb": _num(h.get("ram_used_gb")), "ram_total_gb": _num(h.get("ram_total_gb")),
            "load_1m": _num(h.get("load_1m") if h.get("load_1m") is not None else hl.get("load_1m")),
            "active_workers": int(h.get("active_workers") or 0),
            "waiting_workers": int(h.get("waiting_workers") or 0),
            "parked_workers": int(h.get("parked_workers") or 0),
            "simq_running": sc["running"], "simq_waiting": sc["waiting"], "ci_runs": ci_by_host.get(key, 0),
        })
    q = ops_jobs.get("queued") if isinstance(ops_jobs, dict) else None
    rows.append({
        "host": OPS_CNO_WORKER, "reachable": ops_reach,
        "cpu_pct": _num(ops_raw.get("cpu_pct")),
        "ram_used_gb": _num(ops_raw.get("ram_used_gb")), "ram_total_gb": _num(ops_raw.get("ram_total_gb")),
        "load_1m": _num(ops_raw.get("load_1m")),
        "active_workers": None, "waiting_workers": None, "parked_workers": None,
        "simq_running": len(ops_jobs.get("running") or []) if ops_reach and isinstance(ops_jobs, dict) else None,
        "simq_waiting": len(q or []) if ops_reach and isinstance(q, list) else (0 if ops_reach else None),
        "ci_runs": ci_by_host.get(OPS_CNO_WORKER, 0),
    })
    return rows


def format_fleet_table(rows: list[dict[str, Any]]) -> str:
    def f(v: Any, fmt: str = "{:g}", suffix: str = "") -> str:
        return (fmt.format(v) + suffix) if v is not None else "-"

    out = [f"{'host':<24}{'CPU':>5} {'RAM GB':>11} {'load':>6} {'wrk a/p':>8} {'simq r/w':>9} {'CI':>3}"]
    for r in rows:
        if not r["reachable"]:
            out.append(f"{r['host'][:23]:<24}(no fresh data / offline)  CI={r['ci_runs']}")
            continue
        ram = f"{r['ram_used_gb']:.1f}/{r['ram_total_gb']:.1f}" if r["ram_used_gb"] is not None and r["ram_total_gb"] is not None else "-"
        wk = f"{r['active_workers']}/{r['parked_workers']}" if r["active_workers"] is not None else "-"
        sq = f"{r['simq_running']}/{r['simq_waiting']}" if r["simq_running"] is not None else "-"
        out.append(
            f"{r['host'][:23]:<24}{f(r['cpu_pct'], '{:.0f}', '%'):>5} {ram:>11} {f(r['load_1m'], '{:.1f}'):>6} "
            f"{wk:>8} {sq:>9} {r['ci_runs']:>3}"
        )
    return "\n".join(out)


def run_watchdog(
    conn: sqlite3.Connection,
    *,
    local_host: str = "homebase",
    active_work: dict[str, Any] | None = None,
    cno_info: dict[str, Any] | None = None,
    continuo_dir: Path | None = None,
    now_dt: datetime | None = None,
    ci_budget_s: float = DEFAULT_CI_STAGE_A_BUDGET_S,
    disk_free_gb_override: float | None = None,
    reclaim_candidates_fn: Callable[[float], tuple[str, list[dict[str, Any]]]] | None = None,
    reclaim_fn: Callable[[], dict[str, Any]] | None = None,
    ci_procs: list[dict[str, Any]] | None = None,
    code_paths: list[Path] | None = None,
    gh_arm64_active_fn: Callable[[], bool | None] | None = None,
    origin_commit_ts_override: float | None = None,
    act: bool = False,
    record: bool = True,
    post_alert_fn: Callable[[str, str], int | None] | None = None,
    restart_ci_fn: Callable[[list[int]], dict[str, Any]] | None = None,
    trigger_ops_sync_fn: Callable[[], dict[str, Any]] | None = None,
    trigger_ci_run_fn: Callable[[], dict[str, Any]] | None = None,
    auto_resume_fn: Callable[[], dict[str, Any]] | None = None,
    overlord_live: bool | None = None,
    overlord_handoff: Path | None = None,
    overlord_state_path: Path | None = None,
    overlord_relaunch_fn: Callable[[str, str, list[dict[str, Any]]], dict[str, Any]] | None = None,
    overlord_nudge_fn: Callable[[list[dict[str, Any]]], dict[str, Any]] | None = None,
    overlord_eta_nudge_fn: Callable[[list[dict[str, Any]]], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Run all deterministic fleet & performance checks, persist snapshot, optionally remediate & alert."""
    ensure_watchdog_schema(conn)
    mix_ci.ensure_ci_schema(conn)
    now = now_dt or datetime.now(timezone.utc)
    checked_at = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    aw = active_work or {}
    ops_worker = aw.get("ops_worker") if isinstance(aw.get("ops_worker"), dict) else {}
    hosts = aw.get("hosts") if isinstance(aw.get("hosts"), list) else []
    simq_jobs = aw.get("simq") if isinstance(aw.get("simq"), list) else []

    cdir = continuo_dir or mix_ci.default_continuo_dir()
    cno = cno_info if cno_info is not None else mix_ci.get_continuo_head_info(cdir, fetch=False)

    findings: list[dict[str, Any]] = []
    actions: list[dict[str, Any]] = []

    # 0. Overlord availability & unanswered @ben SLA check (when worker state is observable on homebase)
    overlord_health: dict[str, Any] | None = None
    if overlord_live is not None or (
        "workers" in aw
        and os.environ.get("BOARD_NO_TMUX") != "1"
        and local_host.lower().startswith("homebase")
    ):
        overlord_health = check_overlord_health(
            conn,
            now_dt=now,
            local_host=local_host,
            workers=aw.get("workers") if isinstance(aw.get("workers"), list) else None,
            overlord_live=overlord_live,
            act=act,
            handoff_path=overlord_handoff,
            state_path=overlord_state_path,
            relaunch_fn=overlord_relaunch_fn,
            nudge_fn=overlord_nudge_fn,
            eta_nudge_fn=overlord_eta_nudge_fn,
        )
        findings.extend(overlord_health["findings"])
        actions.extend(overlord_health["actions"])

    # 1. Throughput & Performance: Mix CI + Orders
    ci_metrics, ci_findings = analyze_ci_performance(conn, now_dt=now, budget_s=ci_budget_s)
    findings.extend(ci_findings)

    order_metrics, order_findings = analyze_orders(
        conn,
        now_dt=now,
        workers=aw.get("workers") if isinstance(aw.get("workers"), list) else None,
    )
    findings.extend(order_findings)

    # 2. Runner utilization: ops-cno-worker + stale CI daemon + AC laptop
    projects = mix_ci.list_projects(conn)
    active_projects = [p for p in projects if p.get("status") == "active"]
    origin_sha = str(
        cno.get("origin_sha")
        or (ops_worker.get("origin") or {}).get("sha")
        or (ops_worker.get("origin") or {}).get("short_sha")
        or ""
    ).strip()
    target_sha = str(cno.get("installed_sha") or origin_sha or "").strip()

    stale_ci_projects = [
        p for p in active_projects
        if not (
            target_sha
            and p.get("last_cno_sha")
            and mix_ci._same_sha(str(p.get("last_cno_sha")), target_sha)
            and p.get("last_status") in ("pass", "skipped")
        )
    ]
    empty_cloud_slugs = mix_ci._extract_ops_empty_cloud_slugs(ops_worker)
    missing_cloud_active = sorted(p["slug"] for p in active_projects if p["slug"] in empty_cloud_slugs)

    stale_daemons = find_stale_ci_daemons(code_paths=code_paths, proc_list=ci_procs)
    live_ci_procs = [
        p for p in (ci_procs if ci_procs is not None else _scan_local_ci_processes())
        if _CI_PROC_RE.match(str(p.get("command") or ""))
    ]

    ops_raw = ops_worker.get("ops") if isinstance(ops_worker.get("ops"), dict) else {}
    ops_jobs = ops_worker.get("jobs") if isinstance(ops_worker.get("jobs"), dict) else {}
    ops_reach = bool(ops_raw.get("reachable"))
    ops_cpu = ops_raw.get("cpu_pct")
    ops_running = len(ops_jobs.get("running") or []) if isinstance(ops_jobs, dict) else 0
    ops_active_proc = str(ops_raw.get("active_proc") or "").strip()
    ops_sha = str(ops_raw.get("cno_sha") or "").strip()

    runner_plan = mix_ci.select_ci_runners(
        cno_info=cno,
        ops_worker=ops_worker if ops_raw else None,
        hosts=hosts,
        local_host=local_host,
        continuo_dir=cdir,
        projects=active_projects,
    )
    ops_runner = next((r for r in runner_plan["runners"] if r["kind"] == "ops"), {})

    # Count ALL waiting heavy simq jobs across every host. Normalized jobs have `kind`/`label`, not `command`;
    # the old "cno mix" substring match on command/label counted 0 while 11 heavy jobs waited (#352).
    simq_cloud_waiting = [
        j for j in simq_jobs
        if isinstance(j, dict) and str(j.get("state") or "").lower() == "waiting" and is_heavy_simq_job(j)
    ]
    hb_queue = simq_counts(simq_jobs, "homebase", default_host=local_host)
    fleet_rows = build_fleet_table(
        conn, hosts=hosts, simq_jobs=simq_jobs, ops_raw=ops_raw, ops_jobs=ops_jobs,
        ops_reach=ops_reach, local_host=local_host,
    )

    ops_idle_flagged = False
    ops_causes: list[str] = []
    if ops_reach and ops_running == 0 and not ops_active_proc and (ops_cpu is None or int(ops_cpu) < DEFAULT_OPS_IDLE_CPU_PCT):
        has_work = bool(stale_ci_projects or simq_cloud_waiting)
        if has_work:
            ops_idle_flagged = True
            if stale_daemons:
                ops_causes.append(f"stale_ci_daemon (PIDs {','.join(str(d['pid']) for d in stale_daemons)})")
            if ops_sha and target_sha and not mix_ci._same_sha(ops_sha, target_sha) and not ops_runner.get("ready"):
                wait_step = "auto-update" if ops_raw.get("manifest_current") else "linux-arm64-cli"
                ops_causes.append(f"version_lag (ops {ops_sha[:7]} vs {target_sha[:7]}, waiting {wait_step})")
            if missing_cloud_active:
                ops_causes.append(f"missing_cloud_media ({len(missing_cloud_active)} projects: {', '.join(missing_cloud_active[:5])})")
            if stale_ci_projects and not live_ci_procs:
                ops_causes.append(f"no_ci_dispatcher ({len(stale_ci_projects)} stale CI project(s) waiting)")
            if not ops_causes:
                ops_causes.append(ops_raw.get("idle_reason") or "no cloud-eligible job dispatched")
            findings.append({
                "code": "ops_idle_with_work",
                "severity": "degraded",
                "summary": (
                    f"ops-cno-worker idle ({ops_cpu if ops_cpu is not None else 0}% CPU, 0 jobs) with "
                    f"{len(stale_ci_projects)} stale CI project(s) & {len(simq_cloud_waiting)} waiting heavy simq job(s): "
                    + "; ".join(ops_causes)
                ),
                "details": {
                    "cpu_pct": ops_cpu,
                    "stale_ci_projects": len(stale_ci_projects),
                    "simq_cloud_waiting": len(simq_cloud_waiting),
                    "causes": ops_causes,
                    "missing_cloud_media": missing_cloud_active,
                    "stale_daemons": stale_daemons,
                },
            })

    # ops (coding host) idle while work is queued/open (#352)
    ops_row = next((r for r in fleet_rows if r["host"].lower() == "ops"), None)
    ops_underutilized = False
    open_ready = order_metrics["open_unassigned_ready"]
    if (
        ops_row and ops_row["reachable"] and ops_row["active_workers"] == 0
        and ops_row["cpu_pct"] is not None and ops_row["cpu_pct"] < DEFAULT_OPS_IDLE_CPU_PCT
        and (open_ready or hb_queue["heavy_waiting"] > 0)
    ):
        ops_underutilized = True
        findings.append({
            "code": "ops_underutilized",
            "severity": "degraded",
            "summary": (
                f"ops idle ({ops_row['cpu_pct']:.0f}% CPU, 0 active workers) while {len(open_ready)} open order(s) "
                f"sit unassigned and homebase has {hb_queue['heavy_waiting']} heavy simq job(s) waiting "
                f"({hb_queue['running']} running)"
            ),
            "details": {"cpu_pct": ops_row["cpu_pct"], "open_orders": len(open_ready),
                        "homebase_heavy_waiting": hb_queue["heavy_waiting"], "homebase_running": hb_queue["running"]},
        })

    if stale_daemons:
        findings.append({
            "code": "stale_ci_daemon",
            "severity": "warn",
            "summary": (
                f"{len(stale_daemons)} running `board ci` process(es) predate code on disk: "
                + ", ".join(f"PID {d['pid']} ({d['stale_by_min']}m older)" for d in stale_daemons)
            ),
            "details": {"daemons": stale_daemons},
        })

    # Laptop AC underutilization check
    laptop_underutilized: list[dict[str, Any]] = []
    if order_metrics["open_unassigned_ready"]:
        for h in hosts:
            hname = str(h.get("host") or "")
            if not hname or hname.lower() in ("homebase", "ops-cno-worker"):
                continue
            hl = h.get("host_load") if isinstance(h.get("host_load"), dict) else h
            from laptop_policy import laptop_daytime_block_reason
            if laptop_daytime_block_reason(hl):
                continue
            on_batt = bool(hl.get("on_battery") or hl.get("not_charging"))
            at_cap = bool(hl.get("at_cap"))
            headroom = hl.get("headroom_pct")
            cpu_busy = hl.get("cpu_busy_pct")
            act_w = int(h.get("active_workers") or 0)
            if (
                not on_batt
                and not at_cap
                and (headroom is None or float(headroom) >= 20.0)
                and (act_w == 0 or (isinstance(cpu_busy, (int, float)) and float(cpu_busy) < 25.0))
            ):
                laptop_underutilized.append({
                    "host": hname,
                    "cpu_busy_pct": cpu_busy,
                    "headroom_pct": headroom,
                    "active_workers": act_w,
                    "open_orders": len(order_metrics["open_unassigned_ready"]),
                })
    if laptop_underutilized:
        lu = laptop_underutilized[0]
        findings.append({
            "code": "laptop_ac_underutilized",
            "severity": "warn",
            "summary": (
                f"{lu['host']} on AC with free capacity (workers={lu['active_workers']}, "
                f"cpu={lu['cpu_busy_pct'] if lu['cpu_busy_pct'] is not None else '?'}%) "
                f"while {lu['open_orders']} open order(s) sit unassigned"
            ),
            "details": {"hosts": laptop_underutilized, "open_orders": order_metrics["open_unassigned_ready"][:5]},
        })

    # 3. Resource & drift hygiene: stale simq heavy jobs, homebase disk, cno drift
    stale_simq: list[dict[str, Any]] = []
    manifest_mtime: float | None = None
    manifest_path = Path(os.environ.get("AUDIO_ROUTE_CNO_MANIFEST", str(Path.home() / ".local/cno/current/MANIFEST"))).expanduser()
    with contextlib.suppress(OSError):
        if manifest_path.is_file():
            manifest_mtime = manifest_path.stat().st_mtime

    for j in simq_jobs:
        if str(j.get("state") or "").lower() != "running":
            continue
        is_heavy = bool(j.get("heavy") or j.get("is_heavy") or "cno" in str(j.get("command") or j.get("label") or "").lower())
        if not is_heavy:
            continue
        elapsed_s = j.get("elapsed_s")
        started_dt = _parse_iso(j.get("started_at"))
        if elapsed_s is None and started_dt is not None:
            elapsed_s = max(0.0, (now - started_dt).total_seconds())
        if not isinstance(elapsed_s, (int, float)):
            continue
        elapsed_min = float(elapsed_s) / 60.0
        if elapsed_min > DEFAULT_SIMQ_STALE_MIN:
            job_cno_sha = str(j.get("cno_sha") or "").strip()
            older_cno = False
            if job_cno_sha and origin_sha and not mix_ci._same_sha(job_cno_sha, origin_sha):
                older_cno = True
            elif started_dt is not None and manifest_mtime is not None and started_dt.timestamp() < (manifest_mtime - 60.0):
                older_cno = True
            stale_simq.append({
                "id": j.get("id"),
                "host": j.get("host") or local_host,
                "label": str(j.get("label") or j.get("command") or "")[:90],
                "elapsed_min": round(elapsed_min, 1),
                "older_cno": older_cno,
                "cno_sha": job_cno_sha,
            })

    if stale_simq:
        brief = ", ".join(
            f"#{x.get('id') or '?'} ({x['elapsed_min']:.0f}m"
            + (", OLDER cno" if x["older_cno"] else "")
            + f": {x['label'][:40]})"
            for x in stale_simq[:4]
        )
        findings.append({
            "code": "simq_stale_heavy",
            "severity": "degraded",
            "summary": f"{len(stale_simq)} heavy simq job(s) running >{DEFAULT_SIMQ_STALE_MIN:.0f}m: {brief}",
            "details": {"jobs": stale_simq},
        })

    # Homebase disk free check
    hb_entry = next((h for h in hosts if str(h.get("host") or "").lower() == "homebase"), None)
    hb_disk_gb: float | None = None
    if disk_free_gb_override is not None:
        hb_disk_gb = round(float(disk_free_gb_override), 1)
    elif hb_entry and isinstance(hb_entry.get("disk_free_gb"), (int, float)):
        hb_disk_gb = round(float(hb_entry["disk_free_gb"]), 1)
    elif local_host.lower() == "homebase":
        hb_disk_gb = disk_hygiene.disk_free_gb()

    reclaimable_summary: list[dict[str, Any]] = []
    if hb_disk_gb is not None and hb_disk_gb < DEFAULT_HOMEBASE_MIN_DISK_GB:
        if reclaim_candidates_fn is not None:
            _, cands = reclaim_candidates_fn(hb_disk_gb)
        elif local_host.lower() == "homebase" and os.environ.get("BOARD_NO_OS_SCAN") != "1":
            _, cands = disk_hygiene.find_reclaimable_disk(free_gb=hb_disk_gb)
        else:
            cands = []
        reclaimable_summary = cands[:8]
        rec_gb = round(sum(int(c.get("size_bytes") or 0) for c in cands) / (1024 ** 3), 2)
        findings.append({
            "code": "homebase_low_disk",
            "severity": "degraded",
            "summary": (
                f"homebase disk low: {hb_disk_gb:.1f} GB free (< {DEFAULT_HOMEBASE_MIN_DISK_GB:.0f} GB floor)"
                + (f"; {rec_gb:.2f} GiB safely reclaimable across {len(cands)} cache(s)" if cands else "")
            ),
            "details": {"free_gb": hb_disk_gb, "floor_gb": DEFAULT_HOMEBASE_MIN_DISK_GB, "reclaimable_gb": rec_gb, "candidates": reclaimable_summary},
        })

    # cno version drift check (>30 min behind origin/main without active linux-arm64-cli build)
    origin_ts = origin_commit_ts_override if origin_commit_ts_override is not None else _get_origin_commit_ts(cdir, ops_worker)
    drift_min: float | None = None
    hb_sha = str(
        (ops_worker.get("homebase") or {}).get("short_sha")
        or (ops_worker.get("homebase") or {}).get("sha")
        or (cno.get("installed_sha") if local_host.lower() == "homebase" else "")
        or ""
    ).strip()
    hb_lags = bool(origin_sha and hb_sha and not mix_ci._same_sha(hb_sha, origin_sha))
    ops_lags = bool(origin_sha and ops_reach and ops_sha and not mix_ci._same_sha(ops_sha, origin_sha))

    arm64_active: bool | None = None
    if (hb_lags or ops_lags) and origin_ts is not None:
        age_min = max(0.0, (now.timestamp() - float(origin_ts)) / 60.0)
        drift_min = round(age_min, 1)
        if age_min > DEFAULT_CNO_DRIFT_MIN:
            if ops_lags and not ops_raw.get("manifest_current"):
                arm64_active = gh_arm64_active_fn() if gh_arm64_active_fn is not None else _check_gh_linux_arm64_active()
            lag_parts: list[str] = []
            if hb_lags:
                lag_parts.append(f"homebase={hb_sha[:7]}")
            if ops_lags and not arm64_active:
                lag_parts.append(f"ops={ops_sha[:7]}" + (" (manifest ready)" if ops_raw.get("manifest_current") else " (no linux-arm64-cli build running)"))
            if lag_parts:
                findings.append({
                    "code": "cno_drift",
                    "severity": "degraded" if age_min > 60.0 else "warn",
                    "summary": f"cno lagging continuo/main {origin_sha[:7]} by {age_min:.0f}m: {', '.join(lag_parts)}",
                    "details": {
                        "origin_sha": origin_sha[:7],
                        "drift_min": drift_min,
                        "homebase_lags": hb_lags,
                        "ops_lags": ops_lags,
                        "arm64_build_active": arm64_active,
                    },
                })

    # 4. Safe deterministic auto-remediations (--act)
    if act:
        if stale_daemons:
            pids = [int(d["pid"]) for d in stale_daemons]
            if restart_ci_fn is not None:
                actions.append({"action": "restart_stale_ci_daemon", **restart_ci_fn(pids)})
            else:
                killed = _terminate_ci_daemon_pids(pids)
                reaped_uids: list[str] = []
                if killed:
                    time.sleep(0.5)
                    with contextlib.suppress(Exception):
                        reap_res = mix_ci.reap_orphan_running_runs(conn, local_host=local_host)
                        reaped_uids = list(reap_res.get("reaped") or [])
                spawned = False
                if killed:
                    board_bin = shutil.which("board") or str(Path(mix_ci.__file__).resolve().parent.parent / "bin" / "board")
                    with contextlib.suppress(OSError):
                        subprocess.Popen(
                            [board_bin, "ci", "run", "--changed"],
                            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                            start_new_session=True,
                        )
                        spawned = True
                actions.append({
                    "action": "restart_stale_ci_daemon",
                    "killed_pids": killed,
                    "reaped_runs": reaped_uids,
                    "respawned": spawned,
                })

        if hb_disk_gb is not None and hb_disk_gb < DEFAULT_HOMEBASE_MIN_DISK_GB and (reclaim_fn is not None or local_host.lower() == "homebase"):
            rec_res = reclaim_fn() if reclaim_fn is not None else disk_hygiene.reclaim_disk(dry_run=False)
            actions.append({
                "action": "reclaim_disk",
                "freed_gb": rec_res.get("freed_gb", 0.0),
                "free_gb_before": rec_res.get("free_gb_before"),
                "free_gb_after": rec_res.get("free_gb_after"),
            })

        if ops_lags and not ops_raw.get("manifest_current") and not arm64_active and (drift_min or 0.0) > DEFAULT_CNO_DRIFT_MIN:
            if trigger_ops_sync_fn is not None:
                actions.append({"action": "trigger_ops_cno_sync", **trigger_ops_sync_fn()})
            else:
                ar = shutil.which("audio-route") or str(Path(mix_ci.__file__).resolve().parent.parent / "bin" / "audio-route")
                if os.path.exists(ar):
                    with contextlib.suppress(OSError, subprocess.SubprocessError):
                        r = subprocess.run([ar, "ensure-cno", "--target", "ops", "--json"], capture_output=True, text=True, timeout=30)
                        actions.append({"action": "trigger_ops_cno_sync", "returncode": r.returncode})

        if ops_idle_flagged and ops_runner.get("ready") and stale_ci_projects and not live_ci_procs and not stale_daemons:
            if trigger_ci_run_fn is not None:
                actions.append({"action": "trigger_ci_run", **trigger_ci_run_fn()})
            else:
                board_bin = shutil.which("board") or str(Path(mix_ci.__file__).resolve().parent.parent / "bin" / "board")
                with contextlib.suppress(OSError):
                    subprocess.Popen(
                        [board_bin, "ci", "run", "--changed"],
                        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                        start_new_session=True,
                    )
                    actions.append({"action": "trigger_ci_run", "spawned": True})

        if auto_resume_fn is not None:
            with contextlib.suppress(Exception):
                nr = auto_resume_fn()
                resumed_list = (nr or {}).get("resumed") or []
                if resumed_list:
                    actions.append({
                        "action": "auto_resume_network_workers",
                        "count": len(resumed_list),
                        "workers": [f"{r.get('worker')}@{r.get('host')}" for r in resumed_list[:10]],
                    })

    # Overall status
    max_sev = max((_SEV_RANK.get(f["severity"], 0) for f in findings), default=0)
    status = "degraded" if max_sev >= 2 else ("warn" if max_sev == 1 else "ok")

    # Hourly deterministic wake-up: ALWAYS one post to @overlord per --act run with the per-host
    # resource/queue table; degraded findings are folded into the same post (never 4h-deduped, #352).
    alert_post_id: int | None = None
    alert_deduped = False
    fp = _findings_fingerprint(findings)
    if act and post_alert_fn is not None:
        codes = ", ".join(sorted({f["code"] for f in findings}))[:80]
        title = f"Hourly fleet {status}" + (f": {codes}" if codes else " - all clear")
        body = format_alert_body(status, findings, actions, ci_metrics, order_metrics, hb_disk_gb, ops_cpu, fleet_rows=fleet_rows)
        alert_post_id = post_alert_fn(title, body)

    run_uid = f"wd-{local_host}-{uuid.uuid4().hex[:10]}"
    all_metrics = {
        "ci": ci_metrics,
        "orders": order_metrics,
        "ops": {
            "reachable": ops_reach,
            "cpu_pct": ops_cpu,
            "running_jobs": ops_running,
            "cno_sha": ops_sha[:7],
            "ready": bool(ops_runner.get("ready")),
            "lag_partial": bool(ops_runner.get("lag_partial")),
            "idle_flagged": ops_idle_flagged,
            "causes": ops_causes,
            "missing_cloud_media": missing_cloud_active,
            "underutilized": ops_underutilized,
        },
        "fleet": fleet_rows,
        "simq": {"stale_heavy_count": len(stale_simq), "stale_heavy": stale_simq},
        "disk": {"homebase_free_gb": hb_disk_gb},
        "cno": {"origin_sha": origin_sha[:7], "homebase_sha": hb_sha[:7], "ops_sha": ops_sha[:7], "drift_min": drift_min},
        "overlord": overlord_health,
        "alert_fingerprint": fp,
        "alert_deduped": alert_deduped,
    }

    if record:
        conn.execute(
            """INSERT INTO watchdog_runs (
                uid, host, status, checked_at, ci_median_s, ci_p95_s, ci_median_rtf,
                ci_slowest_slug, ci_slowest_s, ci_top_phase, orders_done_24h, orders_stalled,
                ops_cpu_pct, ops_idle_flagged, simq_stale_count, disk_free_gb, cno_drift_min,
                findings_count, findings_json, actions_json, metrics_json, alert_post_id
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                run_uid, local_host, status, checked_at,
                ci_metrics["median_s"], ci_metrics["p95_s"], ci_metrics["median_rtf"],
                ci_metrics["slowest_slug"], ci_metrics["slowest_s"], ci_metrics["top_phase"],
                order_metrics["delivered_24h"], order_metrics["stalled_count"],
                int(ops_cpu) if isinstance(ops_cpu, (int, float)) else None,
                1 if ops_idle_flagged else 0,
                len(stale_simq), hb_disk_gb, drift_min,
                len(findings), json.dumps(findings), json.dumps(actions), json.dumps(all_metrics),
                alert_post_id,
            ),
        )
        conn.commit()

    return {
        "uid": run_uid,
        "host": local_host,
        "status": status,
        "ok": status == "ok",
        "checked_at": checked_at,
        "findings": findings,
        "actions": actions,
        "metrics": all_metrics,
        "alert_post_id": alert_post_id,
        "alert_deduped": alert_deduped,
    }


def _findings_fingerprint(findings: list[dict[str, Any]]) -> str:
    if not findings:
        return ""
    keys = sorted(f"{f.get('code')}:{f.get('severity')}" for f in findings)
    return hashlib.sha256("|".join(keys).encode()).hexdigest()[:16]


def _recently_alerted(
    conn: sqlite3.Connection,
    fingerprint: str,
    status: str,
    *,
    now_dt: datetime,
    hours: float = DEFAULT_ALERT_DEDUP_HOURS,
) -> bool:
    if not fingerprint:
        return False
    cutoff = (now_dt - timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%SZ")
    rows = conn.execute(
        "SELECT status, metrics_json FROM watchdog_runs WHERE alert_post_id IS NOT NULL AND checked_at >= ? ORDER BY checked_at DESC LIMIT 10",
        (cutoff,),
    ).fetchall()
    cur_rank = _SEV_RANK.get(status, 0)
    for r in rows:
        try:
            m = json.loads(r["metrics_json"] or "{}")
        except ValueError:
            continue
        if m.get("alert_fingerprint") == fingerprint and _SEV_RANK.get(r["status"], 0) >= cur_rank:
            return True
    return False


def format_alert_body(
    status: str,
    findings: list[dict[str, Any]],
    actions: list[dict[str, Any]],
    ci_metrics: dict[str, Any],
    order_metrics: dict[str, Any],
    hb_disk_gb: float | None,
    ops_cpu: Any,
    fleet_rows: list[dict[str, Any]] | None = None,
) -> str:
    lines = [f"@overlord Hourly fleet watchdog: **{status}** ({len(findings)} finding(s))"]
    if fleet_rows:
        lines.append("```\n" + format_fleet_table(fleet_rows) + "\n```")
    for f in findings:
        lines.append(f"- **[{f['severity'].upper()}] `{f['code']}`**: {f['summary']}")
    if actions:
        act_bits = ", ".join(str(a.get("action") or "?") for a in actions)
        lines.append(f"- **Auto-remediations run**: {act_bits}")
    stat_bits = []
    if ci_metrics.get("median_s") is not None:
        stat_bits.append(f"CI Stage A med={ci_metrics['median_s']}s p95={ci_metrics['p95_s']}s ({ci_metrics['median_rtf']}× RT)")
    stat_bits.append(f"orders 24h={order_metrics['delivered_24h']} stalled={order_metrics['stalled_count']}")
    if ops_cpu is not None:
        stat_bits.append(f"ops CPU={ops_cpu}%")
    if hb_disk_gb is not None:
        stat_bits.append(f"homebase disk={hb_disk_gb:.1f} GB")
    lines.append("Snapshot: " + " | ".join(stat_bits))
    return "\n".join(lines)


def list_watchdog_runs(conn: sqlite3.Connection, *, limit: int = 24) -> list[dict[str, Any]]:
    ensure_watchdog_schema(conn)
    rows = conn.execute(
        "SELECT * FROM watchdog_runs ORDER BY checked_at DESC LIMIT ?",
        (max(1, int(limit)),),
    ).fetchall()
    out: list[dict[str, Any]] = []
    for r in rows:
        d = dict(r)
        for src, dst, default in (
            ("findings_json", "findings", []),
            ("actions_json", "actions", []),
            ("metrics_json", "metrics", {}),
        ):
            try:
                d[dst] = json.loads(d.get(src) or json.dumps(default))
            except ValueError:
                d[dst] = default
        out.append(d)
    return out
