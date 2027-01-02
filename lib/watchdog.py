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
import sqlite3
import statistics
import subprocess
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

import claude_config
import disk_hygiene
import health
import mix_ci
import mix_steps
import net_resume
import ben_writing
import order_waits
import subscription_usage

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
CREATE TABLE IF NOT EXISTS watchdog_told_pairs (
    album TEXT NOT NULL,
    order_id INTEGER NOT NULL,
    told_at TEXT NOT NULL,
    PRIMARY KEY (album, order_id)
);
"""

# Deterministic thresholds (plain, auditable defaults)
from cli_defaults import DEFAULT_CI_STAGE_A_BUDGET_S
DEFAULT_CI_STAGE_A_SEVERE_S = 300.0
DEFAULT_CI_REGRESSION_RATIO = 2.0
DEFAULT_CI_REGRESSION_MIN_S = 30.0
DEFAULT_ORDER_STALL_HOURS = 2.0
DEFAULT_OPEN_ORDER_QUEUE_MIN = 15.0
DEFAULT_OPS_IDLE_CPU_PCT = 15
DEFAULT_SIMQ_STALE_MIN = 45.0
DEFAULT_SIMQ_STAGE_C_MAX_MIN = 360.0
DEFAULT_HOMEBASE_MIN_DISK_GB = 22.0
DEFAULT_CNO_DRIFT_MIN = 30.0
DEFAULT_ALERT_DEDUP_HOURS = 4.0
DEFAULT_REMEDIATION_COOLDOWN_HOURS = 4.0
DEFAULT_MAX_SPAWNS_PER_RUN = 2
DEFAULT_HOMEBASE_MAX_CPP_WORKERS = 3
from cli_defaults import DEFAULT_BEN_UNANSWERED_MIN
DEFAULT_BEN_RELAUNCH_MIN = 10.0
DEFAULT_OVERLORD_RELAUNCH_COOLDOWN_S = 180.0
DEFAULT_BEN_LOOKBACK_HOURS = 24.0
DEFAULT_ETA_OVERDUE_GRACE_MIN = 2.0
OVERLORD_NEVER_BUILDS = (
    "**You never build.** You answer Ben, decide what comes next and hand it out. Any task that changes code, "
    "a recording or a page goes to a dedicated worker, however small, and so does one you already began: "
    "`board worker spawn <name> --dir <repo> --worktree <branch> --order <id>`."
)
DEFAULT_OVERLORD_BOOTSTRAP_PROMPT = (
    "<!-- resume-prompt -->\n"
    "You are **overlord**, running as tmux worker `w-overlord` on homebase. Post as `--from overlord`.\n\n"
    "1. Answer every unanswered `@ben` post immediately.\n"
    "2. Arm background `board wait --as overlord --orders --ben --workers --hosts --interval 5 --timeout 3600`.\n"
    "3. Coordinate active orders and respect homebase worker capacity.\n"
    "4. **Queue priority & leverage**: Any order that improves the sound or efficiency of other items (automixer defects, never a listener's preference for one recording, performance speedups, CI/scheduler/tooling improvements) MUST be created or tagged with `--priority multiplier` (`--improves-others`) so it auto-enqueues at the top of the queue, strictly below `urgent` items and above individual-record/`normal`/`low` items.\n"
    "5. **Hourly worker/agent introspection**: During every hourly investigation and whenever anything looks slow, stalled, or messed up, introspect active workers and agents directly — inspect their tmux panes (`board worker tail <name>`), linked order specs (`board sql`), and running commands/processes (`simq ls`, `ps`) before reporting or deciding next steps."
)

# The check runs every hour, so only what somebody is answering right now may wait for the next one.
HELD_ATTENDED_MIN = 5.0
HELD_LOGIN_UNRESENT_MIN = 30.0

_SEV_RANK = {"ok": 0, "warn": 1, "degraded": 2}
_PROFILE_IGNORE_KEYS = frozenset({"total_s", "wall_s", "total_wall_s", "run_s", "queue_wait_s", "elapsed_s", "span_s", "audio_s", "rtf"})
_CI_PROC_RE = re.compile(
    r"^\s*(?:(?:\S*/)?python\d*(?:\.\d+)?\s+)?(?:\S*/)?board\s+ci\s+(?:run|tick)\b",
    re.I,
)
_TARGETED_CI_RUN_RE = re.compile(r"(?:^|\s)(?:--project|-p|--stage|--deliver)\b", re.I)
_STAGE_C_JOB_RE = re.compile(r"(?:--stage[\s=]+c\b|\bstage[-_\s]?c\b|\bfull[-_\s]?album\b)", re.I)
PROTECTED_WORKERS = frozenset({"w-nessie-archive", "nessie-archive", "w-overlord", "overlord"})
META_ORDER_IDS = frozenset({57, 202})
_META_ORDER_RE = re.compile(r"\b(?:background\s+ticket\s+sweeper|meta[- ]order|nessie\s+archive)\b", re.I)
_CI_PERF_WORKER_RE = re.compile(r"(?:wd-fix-ci-perf|ci[-_]perf|mix[-_]perf|ci[-_]fix)", re.I)
_MAC_ONLY_ORDER_RE = re.compile(
    r"\b(?:xcode|ios|macos|videotoolbox|coreaudio|vst3|audio\s*unit|dropbox|imessage|maestro|concert\s+video|color\s+grade|local\s+media|recital|stage\s*c|mix\s+ci\s+stage\s*c)\b",
    re.I,
)
_CPP_REPO_NAMES = frozenset({"continuo"})
_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
# An album is the result many orders owe, so "full album" alone says nothing about needless mixes.
_HEAVY_SPEC_RE = re.compile(
    r"\b(?:benchmark\s+mix(?:es)?|heavy\s+mix\s+job|queue\s+heavy|all\s+projects|full[- ]catalog|re-?mix\s+all)\b",
    re.I,
)
_LOOP_TAIL_RE = re.compile(
    r"\b(?:retrying|retry\s+#?\d|error:|traceback|timed?\s*out|waiting\s+(?:for|on)\s+simq|command\s+not\s+found|unrecognized\s+arguments|syntaxerror|no\s+such\s+file)\b",
    re.I,
)
_BROKEN_TAIL_RE = re.compile(
    r"\b(?:command\s+not\s+found|unrecognized\s+arguments|syntaxerror|no\s+such\s+file\s+or\s+directory|modulenotfounderror)\b",
    re.I,
)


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


def _extract_profile_info(raw: Any) -> tuple[float | None, dict[str, float], bool]:
    """ci_runs.profile_json (dict/list/flat shapes) as: seconds of work without the wait in line, the same per phase,
    and whether it has no finished mix (stopped, or a check of the project file alone)."""
    if not raw:
        return None, {}, False
    obj = raw
    if isinstance(raw, str):
        s = raw.strip()
        if not s:
            return None, {}, False
        try:
            obj = json.loads(s)
        except ValueError:
            return None, {}, False
    if not isinstance(obj, dict):
        return None, {}, False

    def _waited(d: dict[str, Any]) -> float:
        return float(d["queue_wait_s"]) if isinstance(d.get("queue_wait_s"), (int, float)) else 0.0

    work_s: float | None = None
    for k in ("run_s", "wall_s", "total_s", "elapsed_s", "total_wall_s"):
        v = obj.get(k)
        if isinstance(v, (int, float)) and v > 0:
            work_s = float(v) if k == "run_s" else max(0.0, float(v) - _waited(obj))
            break

    phases: dict[str, float] = {}
    raw_phases = obj.get("phases")
    if isinstance(raw_phases, dict):
        for k, v in raw_phases.items():
            pname = str(k)[:-2] if str(k).endswith("_s") else str(k)
            if isinstance(v, (int, float)) and v >= 0:
                phases[pname] = float(v)
            elif isinstance(v, dict):
                for sk in ("run_s", "wall_s", "elapsed_s", "s", "seconds", "duration_s"):
                    sv = v.get(sk)
                    if isinstance(sv, (int, float)) and sv >= 0:
                        phases[pname] = float(sv) if sk == "run_s" else max(0.0, float(sv) - _waited(v))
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

    if work_s is None and phases:
        work_s = sum(phases.values())
    mix = raw_phases.get("mix") if isinstance(raw_phases, dict) else None
    return work_s or None, phases, (bool(phases) and "mix" not in phases) or (isinstance(mix, dict) and bool(mix.get("rc")))


CI_PERF_CODES = ("ci_runtime_regression", "ci_budget_exceeded")


def analyze_ci_performance(
    conn: sqlite3.Connection,
    *,
    now_dt: datetime,
    window_hours: float = 72.0,
    budget_s: float = DEFAULT_CI_STAGE_A_BUDGET_S,
    severe_s: float = DEFAULT_CI_STAGE_A_SEVERE_S,
    regression_ratio: float = DEFAULT_CI_REGRESSION_RATIO,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Stage A mixing time, without the wait in line: median/p95, RTF, top phase, regressions.

    A run that never recorded its mixing time, or that finished no mix, measures no speed.
    """
    mix_ci.ensure_ci_schema(conn)
    run_cols = {r[1] for r in conn.execute("PRAGMA table_info(ci_runs)").fetchall()}
    has_profile_col = "profile_json" in run_cols
    cutoff_iso = (now_dt - timedelta(hours=window_hours)).strftime("%Y-%m-%dT%H:%M:%SZ")

    sel_prof = ", r.profile_json" if has_profile_col else ""
    rows = conn.execute(
        f"""SELECT r.uid, r.project_slug, r.stage, r.status, r.runner_host, r.cno_sha, r.cno_build,
                   r.started_at, r.finished_at, p.steps_json{sel_prof}, r.queue_wait_s, r.run_s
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
    all_work: list[float] = []
    all_rtfs: list[float] = []
    phase_samples: dict[str, list[float]] = {}
    any_profile = False
    unmeasured = 0

    for row in rows:
        rd = dict(row)
        prof_s, phases, no_mix = _extract_profile_info(rd.get("profile_json") if has_profile_col else None)
        work_s = float(rd["run_s"] or 0.0) or prof_s
        if no_mix or not work_s:
            unmeasured += 1
            continue
        any_profile = any_profile or bool(phases)
        span_s = mix_steps.clip_seconds({"steps": json.loads(rd["steps_json"] or "{}")})
        rtf = work_s / max(1.0, span_s)
        slug = str(rd.get("project_slug") or "")
        entry = {
            "uid": rd["uid"],
            "slug": slug,
            "status": rd["status"],
            "runner_host": rd.get("runner_host") or "",
            "work_s": round(work_s, 2),
            "span_s": round(span_s, 1),
            "rtf": round(rtf, 2),
            "phases": {k: round(v, 2) for k, v in phases.items()},
            "top_phase": max(phases.items(), key=lambda kv: kv[1])[0] if phases else "",
            "started_at": rd["started_at"],
        }
        by_slug.setdefault(slug, []).append(entry)
        all_work.append(work_s)
        all_rtfs.append(rtf)
        for pk, pv in phases.items():
            phase_samples.setdefault(pk, []).append(pv)

    # Latest run per project for budget/slowest/regression checks
    latest_per_slug = {slug: items[0] for slug, items in by_slug.items() if items}
    median_s = round(statistics.median(all_work), 1) if all_work else None
    p95_s = round(_percentile(all_work, 95.0), 1) if all_work else None
    median_rtf = round(statistics.median(all_rtfs), 2) if all_rtfs else None

    slowest_slug = ""
    slowest_s: float | None = None
    if latest_per_slug:
        slowest_item = max(latest_per_slug.values(), key=lambda x: x["work_s"])
        slowest_slug = slowest_item["slug"]
        slowest_s = slowest_item["work_s"]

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
            prior_work = [it["work_s"] for it in items[1:]]
            prior_med = statistics.median(prior_work)
            if prior_med > 0 and latest["work_s"] >= DEFAULT_CI_REGRESSION_MIN_S and (latest["work_s"] / prior_med) > regression_ratio:
                regressions.append({
                    "uid": latest["uid"],
                    "slug": slug,
                    "latest_s": latest["work_s"],
                    "prior_median_s": round(prior_med, 1),
                    "ratio": round(latest["work_s"] / prior_med, 2),
                    "top_phase": latest["top_phase"],
                })
        if latest["work_s"] > budget_s:
            over_budget.append({
                "uid": latest["uid"],
                "slug": slug,
                "work_s": latest["work_s"],
                "rtf": latest["rtf"],
                "top_phase": latest["top_phase"],
            })

    over_budget.sort(key=lambda x: -x["work_s"])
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
            "summary": f"Mix CI Stage A mixing time regressed >{regression_ratio:.0f}×: {desc}",
            "details": {"regressions": regressions},
        })

    if over_budget:
        max_w = over_budget[0]["work_s"]
        sev = "degraded" if (max_w > severe_s or any_profile) else "warn"
        top_str = ", ".join(
            f"{x['slug']} {x['work_s']:.0f}s ({x['rtf']:.1f}× RT"
            + (f", {x['top_phase']}" if x["top_phase"] else "")
            + ")"
            for x in over_budget[:4]
        )
        phase_note = f"; slowest phase: {top_phase} ({phase_summary[top_phase]['median_s']}s med)" if top_phase else ""
        findings.append({
            "code": "ci_budget_exceeded",
            "severity": sev,
            "summary": f"{len(over_budget)} Mix CI Stage A project(s) exceed the {budget_s:.0f}s mixing-time budget: {top_str}{phase_note}",
            "details": {"budget_s": budget_s, "over_budget": over_budget, "top_phase": top_phase},
        })

    metrics = {
        "sample_count": len(all_work),
        "unmeasured_count": unmeasured,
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

    ocols = {r[1] for r in conn.execute("PRAGMA table_info(orders)").fetchall()}
    sel_prio = "priority" if "priority" in ocols else "'normal' AS priority"
    sel_after = "after_ids" if "after_ids" in ocols else "'' AS after_ids"
    sel_sort = "sort_order" if "sort_order" in ocols else "0 AS sort_order"
    order_clause = (
        "ORDER BY CASE WHEN sort_order > 0 THEN 0 ELSE 1 END ASC, "
        "CASE WHEN sort_order > 0 THEN sort_order ELSE 0 END ASC, "
        "CASE priority WHEN 'urgent' THEN 0 WHEN 'multiplier' THEN 1 WHEN 'normal' THEN 2 WHEN 'low' THEN 3 ELSE 2 END ASC, "
        "id ASC"
        if ("priority" in ocols and "sort_order" in ocols)
        else "ORDER BY id ASC"
    )
    active_rows = conn.execute(
        f"""SELECT id, title, status, worker, host, room, post_id, {sel_prio}, {sel_sort}, {sel_after}, eta_at, started_at, created_at, updated_at
           FROM orders WHERE status IN ('open', 'running', 'waiting') {order_clause}"""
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
        if o["status"] == "waiting" or o["after_ids"] or (o["status"] == "running" and worker and worker.lower() in waiting_worker_sessions):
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
                open_unassigned_ready.append({
                    "id": oid,
                    "title": o["title"],
                    "priority": str(o.get("priority") or "normal"),
                    "queued_min": round(q_min, 1),
                })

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
    overlord_tasks = [
        dict(r) for r in conn.execute(
            "SELECT id, title, status, worker FROM orders WHERE status IN ('running', 'waiting', 'blocked') AND worker != '' ORDER BY id"
        ).fetchall() if is_overlord_name(r["worker"])
    ]
    if overlord_tasks:
        findings.append({
            "code": "overlord_owns_task",
            "severity": "degraded",
            "summary": "the overlord owns " + ", ".join(f"#{o['id']} ({o['title'][:80]})" for o in overlord_tasks)
                       + "; give each to a dedicated worker: " + dedicated_worker_cmd(overlord_tasks[0]["id"]),
            "details": {"orders": overlord_tasks},
        })

    metrics = {
        "delivered_24h": done_24h,
        "active_count": len(active_rows),
        "open_count": sum(1 for r in active_rows if r["status"] == "open"),
        "running_count": sum(1 for r in active_rows if r["status"] == "running"),
        "waiting_count": waiting_count,
        "waits_for": [f"#{r['id']} {order_waits.label(r)}" for r in active_rows if r["after_ids"]],
        "stalled_count": len(stalled),
        "stalled": stalled,
        "open_unassigned_ready": open_unassigned_ready,
    }
    return metrics, findings


def _descendant_pids(roots: set[int], procs: list[tuple[int, int, str]]) -> set[int]:
    """Every process below ROOTS in PROCS ([(pid, ppid, args), ...]), without ROOTS or this process."""
    children_by_ppid: dict[int, list[int]] = {}
    for pid, ppid, _args in procs:
        if pid > 1:
            children_by_ppid.setdefault(ppid, []).append(pid)
    descendants: set[int] = set()
    stack = list(roots)
    while stack:
        for ch in children_by_ppid.get(stack.pop(), ()):
            if ch not in roots and ch not in descendants and ch != os.getpid():
                descendants.add(ch)
                stack.append(ch)
    return descendants


def find_stale_ci_daemons(
    *,
    code_paths: list[Path] | None = None,
    proc_list: list[dict[str, Any]] | None = None,
    ps_fn: Callable[[], list[tuple[int, int, str]]] | None = None,
) -> list[dict[str, Any]]:
    """Detect idle `board ci run` / `board ci tick` processes started before code on disk changed.

    One with a job running or queued is left out: a mix is written only when it ends, so stopping it
    loses all of it, and the run exits by itself afterwards. The watchdog only reports these; whether
    to stop one is the overlord's decision.
    """
    paths = code_paths or [
        Path(mix_ci.__file__).resolve(),
        Path(mix_ci.__file__).resolve().parent.parent / "bin" / "board",
        Path(mix_ci.__file__).resolve().parent.parent / "bin" / "board_main.py",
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
    if stale:
        procs = (ps_fn or mix_ci._list_local_processes)()
        working = {pid for pid, _ppid, args in procs if mix_ci._process_program(args) in ("cno", "simq", "audio-route")}
        stale = [d for d in stale if not working & _descendant_pids({d["pid"]}, procs)]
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


def may_start_overlord(declared_host: str) -> bool:
    """Only homebase ever starts an overlord (#423, #553). The name a process declares (BOARD_HOST) can be set by anything
    that reaches it; the computer's own name cannot, so both must say homebase. Tests say so with BOARD_TEST_HOMEBASE=1."""
    if not declared_host.lower().startswith("homebase"):
        return False
    if os.environ.get("BOARD_TEST_HOMEBASE") == "1":
        return True
    return os.uname().nodename.split(".")[0].lower().startswith("homebase")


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


def is_overlord_name(name: str | None) -> bool:
    return (name or "").strip().lower() in ("overlord", "w-overlord")


def dedicated_worker_cmd(order_id: int | None) -> str:
    return f"board worker spawn <name> --dir <repo> --worktree <branch> --order {order_id if order_id is not None else '<id>'}"


def with_overlord_rule(prompt: str) -> str:
    """The overlord writes its own handoffs, so the rule is put back into each one that lost it."""
    return prompt if OVERLORD_NEVER_BUILDS in prompt else f"{prompt.rstrip()}\n\n{OVERLORD_NEVER_BUILDS}"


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
    base = with_overlord_rule(base)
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
    """Return active (open/running) orders whose forecast `eta_at` has passed by >= `grace_min`."""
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
    """Deterministic check (zero LLM calls) that overlord is live, answering @ben posts, and keeping order forecasts current."""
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
        ids_s = ", ".join(f"#{o['id']} ({o['eta_local']})" for o in overdue_etas[:6])
        findings.append({
            "code": "order_eta_overdue",
            "severity": "info",
            "summary": f"{len(overdue_etas)} active order(s) with an out-of-date forecast: {ids_s}",
            "details": {"orders": overdue_etas[:10]},
        })

    # Each computer sees another's overlord only through a synced copy that is minutes old, so an overlord
    # that is restarting on homebase looks missing everywhere else. Only homebase may act on that (#423).
    if act and not may_start_overlord(local_host):
        if findings:
            actions.append({"action": "overlord_left_to_homebase", "host": local_host})
    elif act:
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

    status = "degraded" if any(f["severity"] == "degraded" for f in findings) else "ok"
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
    if why := ben_writing.reason("w-overlord"):
        return {"ok": False, "detail": f"not now: {why}"}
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


# ---------------------------------------------------------------------------
# Deterministic fix-worker auto-spawning (#358)
# ---------------------------------------------------------------------------


def _conn_db_path(conn: sqlite3.Connection | None) -> str:
    if conn is None:
        return ""
    with contextlib.suppress(sqlite3.Error):
        for row in conn.execute("PRAGMA database_list").fetchall():
            name = row[1] if len(row) > 1 else ""
            path = row[2] if len(row) > 2 else ""
            if name == "main" and path and path != ":memory:":
                return str(path)
    return ""


def _effective_cpp_cap(override: int | None = None) -> int:
    if override is not None:
        return max(1, int(override))
    raw = (os.environ.get("BOARD_MAX_CPP_WORKERS") or "").strip()
    if raw:
        with contextlib.suppress(ValueError):
            v = int(raw)
            if v > 0:
                return v
    return DEFAULT_HOMEBASE_MAX_CPP_WORKERS


def _is_worker_live(w: dict[str, Any]) -> bool:
    if not isinstance(w, dict):
        return False
    if w.get("alive") is False:
        return False
    if w.get("parked"):
        return False
    st = str(w.get("state") or "").strip().lower()
    if st in ("parked", "exited", "dead"):
        return False
    return bool(str(w.get("session") or w.get("name") or "").strip())


def _worker_norm_names(w: dict[str, Any]) -> set[str]:
    out: set[str] = set()
    for k in ("session", "name"):
        v = str(w.get(k) or "").strip().lower()
        if not v:
            continue
        out.add(v)
        if v.startswith("w-"):
            out.add(v[2:])
        else:
            out.add(f"w-{v}")
    return out


def _worker_order_id(w: dict[str, Any]) -> int | None:
    raw = w.get("order_id")
    if isinstance(raw, int) and not isinstance(raw, bool):
        return raw
    ord_obj = w.get("order")
    if isinstance(ord_obj, dict) and isinstance(ord_obj.get("id"), int):
        return int(ord_obj["id"])
    return None


def _cwd_matches_repo(cwd: str, repo_name: str) -> bool:
    raw = (cwd or "").strip()
    if not raw or not repo_name:
        return False
    rlow = repo_name.lower()
    parts = [p.lower() for p in Path(raw).parts if p]
    for seg in parts:
        if seg == rlow or seg.startswith(f"{rlow}-") or seg.startswith(f"{rlow}_"):
            return True
    return False


def _count_host_cpp_workers(
    workers: list[dict[str, Any]],
    host_name: str,
    repo_name: str,
    *,
    local_host: str = "homebase",
) -> int:
    want = host_name.strip().lower()
    count = 0
    for w in workers:
        if not _is_worker_live(w):
            continue
        wh = str(w.get("host") or local_host).strip().lower()
        if wh != want:
            continue
        cwd = str(w.get("cwd") or w.get("worktree") or w.get("dir") or "")
        if _cwd_matches_repo(cwd, repo_name):
            count += 1
            continue
        repo_f = str(w.get("repo") or "").strip().lower()
        if repo_f and (repo_f == repo_name.lower() or repo_f.endswith(f"/{repo_name.lower()}")):
            count += 1
    return count


def _is_meta_or_ineligible_order(order: dict[str, Any]) -> bool:
    oid = int(order.get("id") or 0)
    if oid in META_ORDER_IDS:
        return True
    status = str(order.get("status") or "").strip().lower()
    if status != "open":
        return True
    if str(order.get("worker") or "").strip() or order.get("after_ids"):
        return True
    title = str(order.get("title") or "").strip()
    deliverable = str(order.get("deliverable") or "").strip()
    ben_words = str(order.get("ben_words") or "").strip()
    note = str(order.get("note") or "").strip()
    if not title or (not deliverable and not ben_words):
        return True
    if note.lower().startswith(("blocked", "[blocked]", "waiting on ben", "paused")):
        return True
    combined = f"{title} {deliverable}"
    if _META_ORDER_RE.search(combined):
        return True
    return False


def _infer_order_target(
    order: dict[str, Any],
    *,
    continuo_dir: Path | None = None,
    jolly_dir: Path | None = None,
    projects_dir: Path | None = None,
) -> dict[str, Any]:
    oid = int(order.get("id") or 0)
    wt_existing = str(order.get("worktree") or "").strip()
    room = str(order.get("room") or "").strip().lower()
    text = " ".join(
        str(order.get(k) or "") for k in ("title", "deliverable", "ben_words", "room")
    )
    tlow = text.lower()
    needs_mac = bool(_MAC_ONLY_ORDER_RE.search(text))

    c_dir = str(continuo_dir) if continuo_dir is not None else "~/Projects/continuo"
    j_dir = str(jolly_dir) if jolly_dir is not None else "~/Projects/jolly"
    p_dir = str(projects_dir) if projects_dir is not None else "~/Projects"

    if wt_existing:
        is_cpp = _cwd_matches_repo(wt_existing, "continuo")
        return {
            "dir": wt_existing,
            "worktree": "",
            "is_cpp": is_cpp,
            "repo_name": "continuo" if is_cpp else Path(wt_existing).name,
            "needs_mac": needs_mac,
        }
    if "jolly" in tlow or "board watchdog" in tlow or "bin/board" in tlow or room == "jolly":
        return {
            "dir": j_dir,
            "worktree": f"wd-order-{oid}",
            "is_cpp": False,
            "repo_name": "jolly",
            "needs_mac": needs_mac,
        }
    if (
        room in ("continuo", "continuo-mix")
        or "continuo" in tlow
        or "automixer" in tlow
        or "mix ci" in tlow
        or re.search(r"\bcno\b", tlow)
    ):
        return {
            "dir": c_dir,
            "worktree": f"wd-order-{oid}",
            "is_cpp": True,
            "repo_name": "continuo",
            "needs_mac": needs_mac,
        }
    return {
        "dir": p_dir,
        "worktree": "",
        "is_cpp": False,
        "repo_name": "",
        "needs_mac": needs_mac,
    }


def _select_remediation_host(
    hosts: list[dict[str, Any]],
    *,
    needs_mac: bool,
    is_cpp: bool,
    repo_name: str,
    workers: list[dict[str, Any]],
    local_host: str,
    cpp_cap: int,
    extra_cpp_by_host: dict[str, int],
    prefer_auto: bool = False,
) -> tuple[str | None, str, str]:
    """Choose a host with free capacity while honoring homebase C++ cap & daytime laptop guard.

    Returns (host_arg_for_spawn, resolved_host_name, skip_reason_if_none).
    """
    from laptop_policy import is_non_laptop_host, laptop_daytime_block_reason

    valid_hosts = [
        h for h in (hosts or [])
        if isinstance(h, dict) and str(h.get("host") or "").strip()
        and str(h.get("host") or "").strip().lower() != OPS_CNO_WORKER
    ]
    if not valid_hosts:
        if is_cpp and local_host.lower() == "homebase":
            cur_cpp = _count_host_cpp_workers(workers, "homebase", repo_name or "continuo", local_host=local_host)
            cur_cpp += extra_cpp_by_host.get("homebase", 0)
            if cur_cpp >= cpp_cap:
                return None, "", "cpp_worker_cap"
        return ("auto" if prefer_auto else local_host), local_host, ""

    cloud_ready: list[tuple[float, str]] = []
    homebase_ready: str | None = None
    laptop_ready: list[tuple[float, str]] = []
    saw_cpp_cap = False
    saw_daytime_laptop = False

    for h in valid_hosts:
        hname = str(h.get("host") or "").strip()
        hlow = hname.lower()
        hl_raw = h.get("host_load") if isinstance(h.get("host_load"), dict) else {}
        hl = {**hl_raw, "host": hname}
        for k in ("on_battery", "not_charging", "at_cap", "headroom_pct", "cpu_busy_pct", "memory_pressure", "local_hour", "os", "role", "is_cloud", "is_homebase"):
            if k not in hl and k in h:
                hl[k] = h[k]

        is_hb = hlow == "homebase" or bool(hl.get("is_homebase"))
        is_cloud = (
            hlow == "ops"
            or hlow.startswith("ops-burst")
            or bool(hl.get("is_cloud"))
            or str(hl.get("role") or "").lower() == "cloud_worker"
            or str(hl.get("os") or "").lower() == "linux"
        )
        is_laptop = not is_hb and not is_cloud and not is_non_laptop_host(hl)

        if is_laptop:
            if laptop_daytime_block_reason(hl):
                saw_daytime_laptop = True
                continue
            if hl.get("on_battery") or hl.get("not_charging"):
                continue

        if hl.get("at_cap"):
            continue
        mem_p = hl.get("memory_pressure")
        if isinstance(mem_p, (int, float)):
            if (is_laptop and mem_p >= 2) or (not is_laptop and mem_p >= 3):
                continue
        disk_gb = h.get("disk_free_gb")
        if isinstance(disk_gb, (int, float)) and float(disk_gb) < 10.0:
            continue
        headroom = _num(hl.get("headroom_pct"))
        min_hr = 20.0 if is_laptop else 15.0
        if headroom is not None and headroom < min_hr:
            continue
        cpu_busy = _num(hl.get("cpu_busy_pct"))
        max_cpu = 80.0 if is_laptop else 85.0
        if cpu_busy is not None and cpu_busy >= max_cpu:
            continue

        if is_hb and is_cpp:
            cur_cpp = _count_host_cpp_workers(workers, hname, repo_name or "continuo", local_host=local_host)
            cur_cpp += extra_cpp_by_host.get("homebase", 0)
            if cur_cpp >= cpp_cap:
                saw_cpp_cap = True
                continue

        score = float(headroom) if headroom is not None else (100.0 - float(cpu_busy or 0.0))
        if is_cloud:
            if not needs_mac:
                cloud_ready.append((-score, hname))
        elif is_hb:
            homebase_ready = hname
        else:
            laptop_ready.append((-score, hname))

    if cloud_ready:
        cloud_ready.sort()
        picked = cloud_ready[0][1]
        return ("auto" if prefer_auto else picked), picked, ""
    if homebase_ready is not None:
        return homebase_ready, homebase_ready, ""
    if laptop_ready:
        laptop_ready.sort()
        picked = laptop_ready[0][1]
        return picked, picked, ""
    if saw_cpp_cap:
        return None, "", "cpp_worker_cap"
    if saw_daytime_laptop:
        return None, "", "daytime_laptop_blocked"
    return None, "", "no_eligible_host"


def recent_remediation_spawns(
    conn: sqlite3.Connection | None,
    *,
    now_dt: datetime,
    cooldown_hours: float = DEFAULT_REMEDIATION_COOLDOWN_HOURS,
) -> dict[str, str]:
    """Return {remediation_key: checked_at} for fix workers successfully spawned within cooldown_hours."""
    if conn is None or cooldown_hours <= 0:
        return {}
    cutoff = (now_dt - timedelta(hours=float(cooldown_hours))).strftime("%Y-%m-%dT%H:%M:%SZ")
    now_iso = now_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    found: dict[str, str] = {}
    with contextlib.suppress(sqlite3.Error):
        rows = conn.execute(
            "SELECT checked_at, actions_json FROM watchdog_runs "
            "WHERE checked_at > ? AND checked_at <= ? ORDER BY checked_at DESC LIMIT 200",
            (cutoff, now_iso),
        ).fetchall()
        for r in rows:
            try:
                acts = json.loads(r["actions_json"] or "[]")
            except ValueError:
                continue
            if not isinstance(acts, list):
                continue
            for a in acts:
                if not isinstance(a, dict):
                    continue
                if a.get("action") == "spawn_fix_worker" and a.get("spawned") is True:
                    k = str(a.get("key") or "").strip()
                    if k and k not in found:
                        found[k] = str(r["checked_at"] or "")
    return found


def _has_matching_live_worker(
    key: str,
    worker_name: str,
    *,
    order_id: int | None,
    workers: list[dict[str, Any]],
    conn: sqlite3.Connection | None = None,
) -> str | None:
    """Return the matching active worker session/name if a remediation is already being worked on."""
    want_w = worker_name.strip().lower()
    want_variants = {want_w, want_w[2:] if want_w.startswith("w-") else f"w-{want_w}"}
    live_workers = [w for w in (workers or []) if _is_worker_live(w)]
    known_dead_sessions = {
        n
        for w in (workers or [])
        if isinstance(w, dict) and not _is_worker_live(w)
        for n in _worker_norm_names(w)
    }

    for w in live_workers:
        names = _worker_norm_names(w)
        sess_label = str(w.get("session") or w.get("name") or "")
        if names & want_variants:
            return sess_label
        w_oid = _worker_order_id(w)
        if order_id is not None:
            if w_oid == order_id:
                return sess_label
            if any(n.endswith(f"-{order_id}") or n == f"order-{order_id}" for n in names):
                return sess_label
        if key == "ci_perf":
            if any(_CI_PERF_WORKER_RE.search(n) for n in names):
                return sess_label
            ord_obj = w.get("order") if isinstance(w.get("order"), dict) else {}
            ord_txt = f"{ord_obj.get('title') or ''} {ord_obj.get('deliverable') or ''}"
            if _CI_PERF_WORKER_RE.search(ord_txt) or "ci_runtime_regression" in ord_txt.lower() or "ci_budget_exceeded" in ord_txt.lower():
                return sess_label
        elif key == "cloud_media":
            if any(("cloud-media" in n or "cloud_media" in n or "sync-cloud" in n) for n in names):
                return sess_label
        elif key == "stale_simq":
            if any(("stale-simq" in n or "stale_simq" in n) for n in names):
                return sess_label

    if conn is not None:
        with contextlib.suppress(sqlite3.Error):
            running_rows = conn.execute(
                "SELECT id, title, worker FROM orders WHERE status IN ('running', 'waiting') AND COALESCE(worker, '') != ''"
            ).fetchall()
            for r in running_rows:
                rw = str(r["worker"] or "").strip()
                if not rw or rw.lower() in known_dead_sessions:
                    continue
                if order_id is not None and int(r["id"]) == order_id:
                    return rw
                if key == "ci_perf":
                    rtxt = f"{rw} {r['title'] or ''}"
                    if _CI_PERF_WORKER_RE.search(rtxt) or ("stage a" in rtxt.lower() and "perf" in rtxt.lower()):
                        return rw
    return None


def _select_eligible_open_orders(
    conn: sqlite3.Connection | None,
    *,
    workers: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    if conn is None:
        return []
    cols = {r[1] for r in conn.execute("PRAGMA table_info(orders)").fetchall()}
    if not cols or "status" not in cols:
        return []
    has_sort = "sort_order" in cols
    has_prio = "priority" in cols
    has_wt = "worktree" in cols
    has_note = "note" in cols
    has_verify = "verify_cmd" in cols
    has_ben = "ben_words" in cols
    has_deliv = "deliverable" in cols
    has_room = "room" in cols
    sel = [
        "id", "title", "status",
        "COALESCE(worker, '') AS worker",
        "COALESCE(worktree, '') AS worktree" if has_wt else "'' AS worktree",
        "COALESCE(room, '') AS room" if has_room else "'' AS room",
        "COALESCE(deliverable, '') AS deliverable" if has_deliv else "'' AS deliverable",
        "COALESCE(ben_words, '') AS ben_words" if has_ben else "'' AS ben_words",
        "COALESCE(verify_cmd, '') AS verify_cmd" if has_verify else "'' AS verify_cmd",
        "COALESCE(note, '') AS note" if has_note else "'' AS note",
        "after_ids" if "after_ids" in cols else "'' AS after_ids",
        "COALESCE(priority, 'normal') AS priority" if has_prio else "'normal' AS priority",
        "COALESCE(sort_order, 0) AS sort_order" if has_sort else "0 AS sort_order",
        "created_at",
    ]
    rows = conn.execute(
        f"SELECT {', '.join(sel)} FROM orders WHERE status = 'open' AND COALESCE(worker, '') = '' ORDER BY id ASC"
    ).fetchall()
    live_order_ids = {
        oid for w in (workers or []) if _is_worker_live(w)
        for oid in (_worker_order_id(w),) if oid is not None
    }
    eligible: list[dict[str, Any]] = []
    for r in rows:
        o = dict(r)
        if int(o["id"]) in live_order_ids:
            continue
        if _is_meta_or_ineligible_order(o):
            continue
        eligible.append(o)
    _prio_rank = {"urgent": 0, "multiplier": 1, "normal": 2, "low": 3}
    eligible.sort(
        key=lambda o: (
            0 if int(o.get("sort_order") or 0) > 0 else 1,
            int(o.get("sort_order") or 0),
            _prio_rank.get(str(o.get("priority") or "normal").strip().lower(), 2),
            str(o.get("created_at") or ""),
            int(o["id"]),
        )
    )
    return eligible


def _capture_local_tmux_tail(session: str, lines: int = 20) -> str:
    if os.environ.get("BOARD_NO_TMUX") == "1" or not session:
        return ""
    tmux_bin = shutil.which("tmux")
    if not tmux_bin:
        return ""
    try:
        res = subprocess.run(
            [tmux_bin, "capture-pane", "-p", "-t", session, "-S", f"-{max(5, int(lines))}"],
            capture_output=True, text=True, timeout=2,
        )
        if res.returncode == 0:
            return res.stdout or ""
    except (OSError, subprocess.SubprocessError):
        pass
    return ""


def _clean_tail_lines(raw: str) -> list[str]:
    if not raw:
        return []
    cleaned = _ANSI_RE.sub("", raw)
    return [ln.strip() for ln in cleaned.splitlines() if ln.strip()]


def introspect_active_workers(
    conn: sqlite3.Connection | None,
    *,
    active_work: dict[str, Any] | None = None,
    local_host: str = "homebase",
    now_dt: datetime | None = None,
    tail_fn: Callable[[str], str] | None = None,
) -> dict[str, Any]:
    """Deterministically introspect active workers, subagents, order specs, live tmux tails, and running simq/ops commands (#8826)."""
    now = now_dt or datetime.now(timezone.utc)
    aw = active_work or {}
    raw_workers = aw.get("workers") if isinstance(aw.get("workers"), list) else []
    raw_subs = aw.get("subagents") if isinstance(aw.get("subagents"), list) else []
    simq_jobs = aw.get("simq") if isinstance(aw.get("simq"), list) else []
    ops_worker = aw.get("ops_worker") if isinstance(aw.get("ops_worker"), dict) else {}
    ops_raw = ops_worker.get("ops") if isinstance(ops_worker.get("ops"), dict) else {}
    ops_jobs = ops_worker.get("jobs") if isinstance(ops_worker.get("jobs"), dict) else {}

    orders_by_id: dict[int, dict[str, Any]] = {}
    orders_by_worker: dict[str, dict[str, Any]] = {}
    if conn is not None:
        with contextlib.suppress(sqlite3.Error):
            cols = {r[1] for r in conn.execute("PRAGMA table_info(orders)").fetchall()}
            if cols and "status" in cols:
                sel = [
                    "id", "title", "status",
                    "COALESCE(worker, '') AS worker" if "worker" in cols else "'' AS worker",
                    "COALESCE(deliverable, '') AS deliverable" if "deliverable" in cols else "'' AS deliverable",
                    "COALESCE(ben_words, '') AS ben_words" if "ben_words" in cols else "'' AS ben_words",
                    "COALESCE(verify_cmd, '') AS verify_cmd" if "verify_cmd" in cols else "'' AS verify_cmd",
                    "COALESCE(note, '') AS note" if "note" in cols else "'' AS note",
                ]
                for r in conn.execute(f"SELECT {', '.join(sel)} FROM orders WHERE status IN ('open', 'running', 'waiting', 'blocked')"):
                    d = dict(r)
                    orders_by_id[int(d["id"])] = d
                    wname = str(d.get("worker") or "").strip().lower()
                    if wname:
                        orders_by_worker[wname] = d
                        if wname.startswith("w-"):
                            orders_by_worker[wname[2:]] = d

    running_commands: list[dict[str, Any]] = []
    heavy_active_count = 0
    for j in simq_jobs:
        if not isinstance(j, dict):
            continue
        st = str(j.get("state") or "").strip().lower()
        if st not in ("running", "waiting"):
            continue
        cmd_text = str(j.get("command") or j.get("cmd") or j.get("label") or j.get("project") or "").strip()
        heavy = is_heavy_simq_job(j)
        if heavy:
            heavy_active_count += 1
        el_s = j.get("elapsed_s")
        if el_s is None and j.get("started_at"):
            sdt = _parse_iso(j.get("started_at"))
            if sdt is not None:
                el_s = max(0.0, (now - sdt).total_seconds())
        el_min = round(float(el_s) / 60.0, 1) if isinstance(el_s, (int, float)) else None
        running_commands.append({
            "source": "simq",
            "id": j.get("id"),
            "host": str(j.get("host") or local_host),
            "state": st,
            "heavy": heavy,
            "elapsed_min": el_min,
            "command": cmd_text[:140],
        })

    ops_proc = str(ops_raw.get("active_proc") or "").strip()
    ops_running_jobs = ops_jobs.get("running") if isinstance(ops_jobs.get("running"), list) else []
    if ops_running_jobs:
        for oj in ops_running_jobs[:8]:
            if isinstance(oj, dict):
                cmd_text = str(oj.get("command") or oj.get("cmd") or oj.get("label") or oj.get("project") or ops_proc or "cno job").strip()
                running_commands.append({
                    "source": OPS_CNO_WORKER,
                    "id": oj.get("id"),
                    "host": OPS_CNO_WORKER,
                    "state": "running",
                    "heavy": True,
                    "elapsed_min": round(float(oj["elapsed_s"]) / 60.0, 1) if isinstance(oj.get("elapsed_s"), (int, float)) else None,
                    "command": cmd_text[:140],
                })
                heavy_active_count += 1
    elif ops_proc:
        running_commands.append({
            "source": OPS_CNO_WORKER,
            "id": None,
            "host": OPS_CNO_WORKER,
            "state": "running",
            "heavy": True,
            "elapsed_min": None,
            "command": ops_proc[:140],
        })
        heavy_active_count += 1

    workers_out: list[dict[str, Any]] = []
    anomalies: list[dict[str, Any]] = []
    for w in raw_workers:
        if not _is_worker_live(w):
            continue
        sess = str(w.get("session") or w.get("name") or "").strip()
        if not sess:
            continue
        whost = str(w.get("host") or local_host).strip()
        oid = _worker_order_id(w)
        ord_info: dict[str, Any] = {}
        if isinstance(w.get("order"), dict):
            ord_info = dict(w["order"])
        if oid is not None and oid in orders_by_id:
            ord_info = {**orders_by_id[oid], **ord_info}
        elif sess.lower() in orders_by_worker:
            ord_info = {**orders_by_worker[sess.lower()], **ord_info}
        if oid is None and ord_info.get("id") is not None:
            with contextlib.suppress(ValueError, TypeError):
                oid = int(ord_info["id"])

        raw_tail = str(w.get("tail") or w.get("last_line") or "").strip()
        if not raw_tail:
            if tail_fn is not None:
                with contextlib.suppress(Exception):
                    raw_tail = str(tail_fn(sess) or "").strip()
            elif whost.lower() == local_host.lower():
                raw_tail = _capture_local_tmux_tail(sess)
        tail_lines = _clean_tail_lines(raw_tail)
        tail_snippet = " | ".join(tail_lines[-4:])[:300]

        order_title = str(ord_info.get("title") or "").strip()
        deliverable = str(ord_info.get("deliverable") or ord_info.get("ben_words") or "").strip()
        verify_cmd = str(ord_info.get("verify_cmd") or "").strip()
        spec_text = " ".join(x for x in (order_title, deliverable, verify_cmd) if x)

        flags: list[str] = []
        if sess.lower() not in PROTECTED_WORKERS:
            if spec_text and _HEAVY_SPEC_RE.search(spec_text) and (
                heavy_active_count > 0 or any(("simq" in ln.lower() or "cno mix" in ln.lower()) for ln in tail_lines[-8:])
            ):
                flags.append("heavy_queue_spec")
                anomalies.append({
                    "worker": sess,
                    "host": whost,
                    "order_id": oid,
                    "kind": "heavy_queue_spec",
                    "detail": f"{sess} (order #{oid or '?'}) spec schedules heavy mix/benchmark jobs while queue is active: {deliverable[:140] or order_title[:140]}",
                })
            loop_hits = sum(1 for ln in tail_lines[-12:] if _LOOP_TAIL_RE.search(ln))
            if loop_hits >= 3:
                flags.append("heavy_loop")
                anomalies.append({
                    "worker": sess,
                    "host": whost,
                    "order_id": oid,
                    "kind": "heavy_loop",
                    "detail": f"{sess} pane tail shows {loop_hits} repeated error/retry/wait lines: {tail_snippet[:160]}",
                })
            if any(_BROKEN_TAIL_RE.search(ln) for ln in tail_lines[-8:]):
                flags.append("broken_spec")
                anomalies.append({
                    "worker": sess,
                    "host": whost,
                    "order_id": oid,
                    "kind": "broken_spec",
                    "detail": f"{sess} pane tail hit command/arg/file failure: {tail_snippet[:160]}",
                })

        workers_out.append({
            "session": sess,
            "host": whost,
            "state": str(w.get("state") or "active"),
            "cwd": str(w.get("cwd") or w.get("worktree") or ""),
            "order_id": oid,
            "order_title": order_title[:120],
            "deliverable": deliverable[:220],
            "verify_cmd": verify_cmd[:140],
            "tail": tail_snippet,
            "flags": flags,
        })

    subs_out: list[dict[str, Any]] = []
    for sa in raw_subs:
        if not isinstance(sa, dict):
            continue
        if str(sa.get("state") or "").strip().lower() in ("exited", "dead", "done", "completed"):
            continue
        subs_out.append({
            "id": str(sa.get("short_id") or sa.get("id") or "")[:24],
            "host": str(sa.get("host") or local_host),
            "state": str(sa.get("state") or "running"),
            "role": str(sa.get("role") or sa.get("title") or sa.get("task") or sa.get("name") or "")[:100],
            "cwd": str(sa.get("cwd") or sa.get("project") or "")[:100],
        })

    return {
        "workers": workers_out,
        "subagents": subs_out,
        "running_commands": running_commands,
        "anomalies": anomalies,
    }


def unseen_held_sessions(
    conn: sqlite3.Connection, held: list[dict[str, Any]], *, now_dt: datetime,
) -> list[dict[str, Any]]:
    """The held sessions nobody is dealing with, each with `why` in words.

    Hands-off sessions count too: this only reports. A lost login counts once the resend did not help, or when none
    came (only workers get one).
    """
    out: list[dict[str, Any]] = []
    for h in held:
        active_at = _parse_iso(h.get("activity_at"))
        quiet_min = (now_dt - active_at).total_seconds() / 60.0 if active_at else float("inf")
        if h["kind"] == net_resume.LOGIN_AWAY:
            row = conn.execute(
                "SELECT attempts FROM worker_net_resumes WHERE worker_key = ?",
                (net_resume.worker_state_key(h["host"], h["session"]),),
            ).fetchone()
            resent = int(row[0]) if row else 0
            if not resent and quiet_min < HELD_LOGIN_UNRESENT_MIN:
                continue
            why = 'stopped at "Not logged in" ' + ("again after its prompt was sent again" if resent else "and was not resumed")
        else:
            if h.get("attached") and quiet_min < HELD_ATTENDED_MIN:
                continue
            why = f"waits at an approval prompt: {h['asks']}"
        out.append({**h, "why": why})
    return out


def format_worker_introspection_brief(introspection: dict[str, Any] | None, *, max_workers: int = 8) -> str:
    """Format compact, deterministic worker/spec/tail/command introspection for alerts and fix-worker prompts."""
    if not isinstance(introspection, dict):
        return ""
    workers = introspection.get("workers") or []
    subs = introspection.get("subagents") or []
    cmds = introspection.get("running_commands") or []
    anomalies = introspection.get("anomalies") or []
    if not workers and not subs and not cmds and not anomalies:
        return ""

    lines: list[str] = []
    if anomalies:
        lines.append("Detected worker/spec anomalies:")
        for an in anomalies[:6]:
            lines.append(f"  * [{an.get('kind')}] {an.get('detail')}")
    shown_workers = [
        w for w in workers
        if str(w.get("session") or "").lower() not in ("w-overlord", "overlord") or w.get("flags")
    ]
    if shown_workers:
        lines.append(f"Active workers ({len(shown_workers)}):")
        for w in shown_workers[:max_workers]:
            oid_bit = f" #{w['order_id']}" if w.get("order_id") is not None else ""
            flag_bit = f" [FLAGS: {','.join(w['flags'])}]" if w.get("flags") else ""
            spec_bit = w.get("deliverable") or w.get("order_title") or ""
            tail_bit = w.get("tail") or ""
            parts = [f"  * `{w['session']}@{w['host']}`{oid_bit}{flag_bit}"]
            if spec_bit:
                parts.append(f"spec: {spec_bit[:140]}")
            if w.get("verify_cmd"):
                parts.append(f"verify: {w['verify_cmd'][:80]}")
            if tail_bit:
                parts.append(f"tail: {tail_bit[:160]}")
            lines.append(" | ".join(parts))
    if subs:
        sub_bits = [
            f"{s.get('id') or '?'}@{s.get('host') or '?'}" + (f" ({s['role']})" if s.get("role") else "")
            for s in subs[:6]
        ]
        lines.append("Active subagents: " + ", ".join(sub_bits))
    if cmds:
        lines.append(f"Running/queued simq & ops commands ({len(cmds)}):")
        for c in cmds[:8]:
            el_bit = f" {c['elapsed_min']}m" if c.get("elapsed_min") is not None else ""
            id_bit = f" #{c['id']}" if c.get("id") is not None else ""
            lines.append(f"  * [{c['source']}:{c['state']}@{c['host']}{id_bit}{el_bit}] {c.get('command') or ''}")
    return "\n".join(lines)


def plan_remediation_spawns(
    findings: list[dict[str, Any]],
    *,
    conn: sqlite3.Connection | None = None,
    active_work: dict[str, Any] | None = None,
    local_host: str = "homebase",
    now_dt: datetime | None = None,
    inline_resolved_codes: set[str] | None = None,
    recent_spawn_keys: dict[str, str] | None = None,
    cooldown_hours: float = DEFAULT_REMEDIATION_COOLDOWN_HOURS,
    max_spawns: int = DEFAULT_MAX_SPAWNS_PER_RUN,
    continuo_dir: Path | None = None,
    jolly_dir: Path | None = None,
    projects_dir: Path | None = None,
    cpp_cap: int | None = None,
    worker_introspection: dict[str, Any] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Deterministically map degraded/actionable findings into deduplicated fix-worker spawn specs."""
    now = now_dt or datetime.now(timezone.utc)
    if not findings:
        return [], []

    aw = active_work or {}
    hosts = aw.get("hosts") if isinstance(aw.get("hosts"), list) else []
    workers = aw.get("workers") if isinstance(aw.get("workers"), list) else []
    resolved = set(inline_resolved_codes or set())
    # Overlord health codes are always handled directly by check_overlord_health.
    resolved.update({"overlord_missing", "ben_posts_unanswered", "order_eta_overdue"})
    # Only the overlord can hand its own task over.
    resolved.add("overlord_owns_task")
    # A fixer must not answer another session's approval prompt.
    resolved.add("session_held")
    recent = (
        dict(recent_spawn_keys)
        if recent_spawn_keys is not None
        else recent_remediation_spawns(conn, now_dt=now, cooldown_hours=cooldown_hours)
    )
    eff_cpp_cap = _effective_cpp_cap(cpp_cap)
    ts_tag = now.strftime("%Y%m%d-%H%M")

    c_dir = str(continuo_dir) if continuo_dir is not None else "~/Projects/continuo"
    j_dir = str(jolly_dir) if jolly_dir is not None else "~/Projects/jolly"
    introspection = (
        worker_introspection
        if worker_introspection is not None
        else introspect_active_workers(conn, active_work=aw, local_host=local_host, now_dt=now)
    )
    introspection_brief = format_worker_introspection_brief(introspection)

    candidates: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    handled_codes: set[str] = set()

    # 1. Combined Mix CI performance regression / budget exceeded -> single wd-fix-ci-perf
    ci_perf_findings = [
        f for f in findings
        if f.get("code") in CI_PERF_CODES
    ]
    if ci_perf_findings:
        handled_codes.update(CI_PERF_CODES)
        if any(f.get("severity") == "degraded" for f in ci_perf_findings):
            lines = [
                "Watchdog auto-spawned fix worker for Mix CI Stage A performance degradation.",
                "Diagnose and fix the hot path on this isolated worktree, verify with benchmarks/tests, push cleanly, and report results in #agent-ops.",
                "Guardrail: NEVER kill or touch w-nessie-archive (Order #202).",
                "",
                "Findings:",
            ]
            for f in ci_perf_findings:
                lines.append(f"- [{str(f.get('severity') or '').upper()}] {f.get('code')}: {f.get('summary')}")
                det = f.get("details") if isinstance(f.get("details"), dict) else {}
                for r in (det.get("regressions") or [])[:8]:
                    lines.append(
                        f"  * regression: {r.get('slug')} {r.get('latest_s')}s vs {r.get('prior_median_s')}s "
                        f"({r.get('ratio')}x, top_phase={r.get('top_phase') or '?'})"
                    )
                for ob in (det.get("over_budget") or [])[:8]:
                    lines.append(
                        f"  * over_budget: {ob.get('slug')} {ob.get('work_s')}s "
                        f"({ob.get('rtf')}x RT, top_phase={ob.get('top_phase') or '?'})"
                    )
                if det.get("top_phase"):
                    lines.append(f"  * overall slowest phase: {det['top_phase']}")
            candidates.append({
                "key": "ci_perf",
                "worker": "wd-fix-ci-perf",
                "dir": c_dir,
                "worktree": f"wd-fix-ci-perf-{ts_tag}",
                "order_id": None,
                "finding_codes": sorted({str(f["code"]) for f in ci_perf_findings}),
                "priority": 10,
                "needs_mac": False,
                "is_cpp": True,
                "repo_name": "continuo",
                "prefer_auto": True,
                "prompt": "\n".join(lines),
            })

    # 2. Missing cloud media -> wd-fix-cloud-media
    missing_slugs: list[str] = []
    cloud_media_codes: set[str] = set()
    for f in findings:
        code = str(f.get("code") or "")
        det = f.get("details") if isinstance(f.get("details"), dict) else {}
        if code == "missing_cloud_media":
            handled_codes.add(code)
            cloud_media_codes.add(code)
            for s in det.get("slugs") or det.get("missing_cloud_media") or []:
                if s and str(s) not in missing_slugs:
                    missing_slugs.append(str(s))
        elif code == "ops_idle_with_work" and det.get("missing_cloud_media"):
            handled_codes.add(code)
            cloud_media_codes.add(code)
            for s in det.get("missing_cloud_media") or []:
                if s and str(s) not in missing_slugs:
                    missing_slugs.append(str(s))
    if missing_slugs:
        slug_str = ", ".join(missing_slugs[:12])
        candidates.append({
            "key": "cloud_media",
            "worker": "wd-fix-cloud-media",
            "dir": j_dir,
            "worktree": "",
            "order_id": None,
            "finding_codes": sorted(cloud_media_codes or {"missing_cloud_media"}),
            "priority": 20,
            "needs_mac": True,
            "is_cpp": False,
            "repo_name": "jolly",
            "prefer_auto": False,
            "prompt": (
                "Watchdog auto-spawned fix worker for missing cloud media on ops-cno-worker.\n"
                f"0-file cloud project(s): {slug_str}\n\n"
                "Sync the missing project audio/media to ops-cno-worker using `audio-route` / `cloud-run`, "
                "verify each project reports file_count > 0 on ops, and post a short summary in #agent-ops.\n"
                "Guardrail: NEVER kill or touch w-nessie-archive (Order #202)."
            ),
        })

    # 3. Stale heavy simq -> wd-fix-stale-simq (ONLY when older_cno or genuinely wedged non-Stage-C)
    simq_findings = [f for f in findings if f.get("code") == "simq_stale_heavy"]
    if simq_findings:
        handled_codes.add("simq_stale_heavy")
        actionable_jobs: list[dict[str, Any]] = []
        for f in simq_findings:
            det = f.get("details") if isinstance(f.get("details"), dict) else {}
            for j in det.get("jobs") or []:
                if not isinstance(j, dict):
                    continue
                is_sc = bool(j.get("is_stage_c")) or bool(_STAGE_C_JOB_RE.search(str(j.get("label") or "")))
                older = bool(j.get("older_cno"))
                elapsed_m = float(j.get("elapsed_min") or 0.0)
                if is_sc and not older and elapsed_m <= DEFAULT_SIMQ_STAGE_C_MAX_MIN:
                    continue
                actionable_jobs.append(j)
        if actionable_jobs:
            job_lines = [
                f"- simq #{j.get('id') or '?'} on {j.get('host') or local_host} "
                f"({j.get('elapsed_min')}m, older_cno={bool(j.get('older_cno'))}, sha={j.get('cno_sha') or '?'}): {j.get('label') or ''}"
                for j in actionable_jobs[:8]
            ]
            candidates.append({
                "key": "stale_simq",
                "worker": "wd-fix-stale-simq",
                "dir": j_dir,
                "worktree": "",
                "order_id": None,
                "finding_codes": ["simq_stale_heavy"],
                "priority": 30,
                "needs_mac": True,
                "is_cpp": False,
                "repo_name": "jolly",
                "prefer_auto": False,
                "prompt": (
                    "Watchdog auto-spawned fix worker for genuinely stale/outdated heavy simq job(s).\n"
                    "Inspect the following simq job(s), check live process progress & logs, and cancel/requeue cleanly "
                    "if truly wedged or running an older cno SHA:\n"
                    + "\n".join(job_lines)
                    + "\n\nGuardrails: NEVER kill a healthy current-SHA Stage C full-album mix, and NEVER kill or touch w-nessie-archive (Order #202). "
                    "Report actions taken in #agent-ops."
                ),
            })
        else:
            skipped.append({
                "key": "stale_simq",
                "worker": "wd-fix-stale-simq",
                "finding_codes": ["simq_stale_heavy"],
                "skipped_reason": "not_actionable",
                "detail": "healthy Stage C full-album mix on current cno SHA",
            })

    # 4. Stalled open orders / idle capacity (orders_stalled, laptop_ac_underutilized, ops_underutilized)
    dispatch_findings = [
        f for f in findings
        if f.get("code") in ("orders_stalled", "laptop_ac_underutilized", "ops_underutilized")
    ]
    if dispatch_findings:
        handled_codes.update({"orders_stalled", "laptop_ac_underutilized", "ops_underutilized"})
        dispatch_codes = sorted({str(f["code"]) for f in dispatch_findings})
        eligible_orders = _select_eligible_open_orders(conn, workers=workers)
        if eligible_orders:
            picked_order: dict[str, Any] | None = None
            picked_target: dict[str, Any] | None = None
            for cand_order in eligible_orders:
                c_oid = int(cand_order["id"])
                c_key = f"order_{c_oid}"
                c_worker = f"wd-order-{c_oid}"
                if _has_matching_live_worker(c_key, c_worker, order_id=c_oid, workers=workers, conn=conn):
                    continue
                if c_key in recent:
                    continue
                c_target = _infer_order_target(
                    cand_order, continuo_dir=continuo_dir, jolly_dir=jolly_dir, projects_dir=projects_dir,
                )
                h_arg, _rh, _hskip = _select_remediation_host(
                    hosts,
                    needs_mac=bool(c_target["needs_mac"]),
                    is_cpp=bool(c_target["is_cpp"]),
                    repo_name=str(c_target["repo_name"] or ""),
                    workers=workers,
                    local_host=local_host,
                    cpp_cap=eff_cpp_cap,
                    extra_cpp_by_host={},
                    prefer_auto=False,
                )
                if h_arg:
                    picked_order = cand_order
                    picked_target = c_target
                    break
            if picked_order is None:
                # Fall back to the top-priority order so the guardrail loop records the exact skip reason
                # (already_running / cooldown / daytime_laptop_blocked / cpp_worker_cap / no_eligible_host).
                picked_order = eligible_orders[0]
                picked_target = _infer_order_target(
                    picked_order, continuo_dir=continuo_dir, jolly_dir=jolly_dir, projects_dir=projects_dir,
                )
            oid = int(picked_order["id"])
            target = picked_target
            candidates.append({
                "key": f"order_{oid}",
                "worker": f"wd-order-{oid}",
                "dir": target["dir"],
                "worktree": target["worktree"],
                "order_id": oid,
                "finding_codes": dispatch_codes,
                "priority": 40,
                "needs_mac": bool(target["needs_mac"]),
                "is_cpp": bool(target["is_cpp"]),
                "repo_name": str(target["repo_name"] or ""),
                "prefer_auto": False,
                "prompt": (
                    f"Watchdog auto-dispatched worker for stalled open Order #{oid}: {picked_order['title']}\n"
                    f"Room: {picked_order.get('room') or 'agent-ops'}\n"
                    f"Deliverable: {picked_order.get('deliverable') or picked_order.get('ben_words') or picked_order['title']}\n"
                    + (f"Verify command: `{picked_order['verify_cmd']}`\n" if picked_order.get("verify_cmd") else "")
                    + "\nExecute Order #" + str(oid) + " end-to-end, verify cleanly, "
                    f"mark it done (`board order done {oid}`), and write your result as your final message.\n"
                    "Guardrail: NEVER kill or touch w-nessie-archive (Order #202)."
                ),
            })
        elif any(f.get("code") == "orders_stalled" and f.get("severity") == "degraded" for f in dispatch_findings):
            stalled_items: list[dict[str, Any]] = []
            for f in dispatch_findings:
                if f.get("code") == "orders_stalled":
                    det = f.get("details") if isinstance(f.get("details"), dict) else {}
                    for s in det.get("stalled") or []:
                        if isinstance(s, dict) and int(s.get("id") or 0) not in META_ORDER_IDS:
                            stalled_items.append(s)
            if stalled_items:
                stalled_lines = [
                    f"- Order #{s.get('id')} ({s.get('status')}, worker={s.get('worker') or 'none'}, {s.get('idle_hours')}h idle): {s.get('title') or ''}"
                    for s in stalled_items[:8]
                ]
                candidates.append({
                    "key": "orders_stalled",
                    "worker": "wd-fix-orders-stalled",
                    "dir": j_dir,
                    "worktree": "",
                    "order_id": None,
                    "finding_codes": dispatch_codes,
                    "priority": 45,
                    "needs_mac": False,
                    "is_cpp": False,
                    "repo_name": "jolly",
                    "prefer_auto": True,
                    "prompt": (
                        "Watchdog auto-spawned fix worker for stalled order(s):\n"
                        + "\n".join(stalled_lines)
                        + "\n\nInspect why these orders are stalled, unblock/dispatch or update their status cleanly, "
                        "and report in #agent-ops. Guardrail: NEVER kill or touch w-nessie-archive (Order #202)."
                    ),
                })

    # 4c. Active worker / broken spec / heavy loop anomaly (#8826) -> wd-fix-worker-spec
    spec_findings = [f for f in findings if f.get("code") == "worker_spec_anomaly"]
    if spec_findings:
        handled_codes.add("worker_spec_anomaly")
        an_lines: list[str] = []
        for f in spec_findings:
            det = f.get("details") if isinstance(f.get("details"), dict) else {}
            for an in (det.get("anomalies") or [])[:8]:
                an_lines.append(f"- [{an.get('kind')}] {an.get('detail')}")
        candidates.append({
            "key": "worker_spec",
            "worker": "wd-fix-worker-spec",
            "dir": j_dir,
            "worktree": "",
            "order_id": None,
            "finding_codes": ["worker_spec_anomaly"],
            "priority": 15,
            "needs_mac": False,
            "is_cpp": False,
            "repo_name": "jolly",
            "prefer_auto": True,
            "prompt": (
                "Watchdog auto-spawned fix worker for active worker spec / heavy-loop anomaly (#8826).\n"
                + ("\n".join(an_lines) + "\n\n" if an_lines else "")
                + "Inspect each flagged worker's live tmux pane (`board worker tail <name>`), order spec/deliverable, "
                "and running simq/ops commands. Strip broken heavy-queue specs or stop/unblock looping commands so "
                "the fleet unblocks fast, and report actions taken in #agent-ops.\n"
                "Guardrail: NEVER kill or touch w-nessie-archive (Order #202)."
            ),
        })

    # 5. Deterministic fallback for any other degraded finding not resolved inline
    for f in findings:
        code = str(f.get("code") or "").strip()
        if not code or code in handled_codes or code in resolved:
            continue
        if f.get("severity") != "degraded":
            continue
        handled_codes.add(code)
        slug = re.sub(r"[^a-z0-9]+", "-", code.lower()).strip("-")[:28] or "finding"
        det = f.get("details") if isinstance(f.get("details"), dict) else {}
        candidates.append({
            "key": f"finding_{slug}",
            "worker": f"wd-fix-{slug}",
            "dir": j_dir,
            "worktree": "",
            "order_id": None,
            "finding_codes": [code],
            "priority": 80,
            "needs_mac": False,
            "is_cpp": False,
            "repo_name": "jolly",
            "prefer_auto": True,
            "prompt": (
                f"Watchdog auto-spawned fix worker for degraded finding `{code}`.\n"
                f"Summary: {f.get('summary') or code}\n"
                f"Details: {json.dumps(det, sort_keys=True)[:1200]}\n\n"
                "Diagnose the root cause, apply a deterministic fix + tests if applicable, verify health, "
                "and post a brief summary in #agent-ops. Guardrail: NEVER kill or touch w-nessie-archive (Order #202)."
            ),
        })

    # Sort deterministically by priority then key, and apply guardrails
    candidates.sort(key=lambda c: (int(c.get("priority") or 99), str(c.get("key") or "")))
    to_spawn: list[dict[str, Any]] = []
    seen_keys: set[str] = set()
    extra_cpp_by_host: dict[str, int] = {}
    cap_per_run = max(0, int(max_spawns))

    for spec in candidates:
        key = str(spec["key"])
        worker_name = str(spec["worker"])
        if key in seen_keys:
            continue
        seen_keys.add(key)

        if worker_name.lower() in PROTECTED_WORKERS or f"w-{worker_name.lower()}" in PROTECTED_WORKERS:
            skipped.append({
                "key": key, "worker": worker_name, "finding_codes": spec["finding_codes"],
                "skipped_reason": "protected_worker", "detail": worker_name,
            })
            continue

        live_match = _has_matching_live_worker(
            key, worker_name, order_id=spec.get("order_id"), workers=workers, conn=conn,
        )
        if live_match:
            skipped.append({
                "key": key, "worker": worker_name, "finding_codes": spec["finding_codes"],
                "skipped_reason": "already_running", "detail": live_match,
            })
            continue

        if key in recent:
            skipped.append({
                "key": key, "worker": worker_name, "finding_codes": spec["finding_codes"],
                "skipped_reason": "cooldown", "detail": f"last spawned at {recent[key]}",
            })
            continue

        if len(to_spawn) >= cap_per_run:
            skipped.append({
                "key": key, "worker": worker_name, "finding_codes": spec["finding_codes"],
                "skipped_reason": "max_spawns_per_run", "detail": f"cap={cap_per_run}",
            })
            continue

        host_arg, resolved_host, host_skip = _select_remediation_host(
            hosts,
            needs_mac=bool(spec.get("needs_mac")),
            is_cpp=bool(spec.get("is_cpp")),
            repo_name=str(spec.get("repo_name") or ""),
            workers=workers,
            local_host=local_host,
            cpp_cap=eff_cpp_cap,
            extra_cpp_by_host=extra_cpp_by_host,
            prefer_auto=bool(spec.get("prefer_auto")),
        )
        if not host_arg:
            skipped.append({
                "key": key, "worker": worker_name, "finding_codes": spec["finding_codes"],
                "skipped_reason": host_skip or "no_eligible_host", "detail": f"needs_mac={bool(spec.get('needs_mac'))}",
            })
            continue

        tool = subscription_usage.preferred_spawn_tool() if host_arg.lower() == "homebase" else ""
        full_prompt = spec["prompt"] + "".join(
            f"\nIf `{c}` is a false alarm, record it, or the next check starts another worker for it: "
            f"`board watchdog --false-alarm {c} --why \"<the proof>\"` (`--item NAME` for each false part when it names more than one; `--undo POST_ID` takes it back)."
            for c in spec["finding_codes"]
        )
        if introspection_brief:
            full_prompt = (
                full_prompt
                + "\n\nActive worker, spec & command introspection (check for broken specs or heavy loops):\n"
                + introspection_brief
                + "\nIntrospect active workers (`board worker tail <name>`), order specs, and running simq/ops jobs "
                "before applying fixes so broken specs or runaway loops inside workers are surfaced and fixed directly."
            )
        out_spec = {
            "key": key,
            "worker": worker_name,
            "dir": spec["dir"],
            "worktree": spec["worktree"],
            "host": host_arg,
            "resolved_host": resolved_host,
            "tool": tool,
            "order_id": spec.get("order_id"),
            "needs_mac": bool(spec.get("needs_mac")),
            "finding_codes": list(spec["finding_codes"]),
            "prompt": full_prompt,
        }
        to_spawn.append(out_spec)
        if spec.get("is_cpp") and resolved_host.lower() == "homebase":
            extra_cpp_by_host["homebase"] = extra_cpp_by_host.get("homebase", 0) + 1

    return to_spawn, skipped


def _default_spawn_fix_worker(spec: dict[str, Any], *, db_path: str = "") -> dict[str, Any]:
    """Real default fix-worker spawner invoking `board worker spawn ... --json` with a temp prompt file."""
    worker = str(spec.get("worker") or "").strip()
    host = str(spec.get("host") or "").strip()
    if not worker:
        return {"spawned": False, "host": host, "error": "missing worker name"}
    if worker.lower() in PROTECTED_WORKERS or f"w-{worker.lower()}" in PROTECTED_WORKERS:
        return {"spawned": False, "host": host, "error": f"refusing to touch protected worker {worker}"}
    if os.environ.get("BOARD_NO_TMUX") == "1" or os.environ.get("BOARD_WATCHDOG_NO_SPAWN") == "1":
        why = "BOARD_NO_TMUX=1" if os.environ.get("BOARD_NO_TMUX") == "1" else "BOARD_WATCHDOG_NO_SPAWN=1"
        return {"spawned": False, "host": host, "error": f"spawning disabled ({why})"}
    board_bin = shutil.which("board") or str(Path(mix_ci.__file__).resolve().parent.parent / "bin" / "board")
    target_dir = str(spec.get("dir") or "").strip() or "~/Projects"
    worktree = str(spec.get("worktree") or "").strip()
    order_id = spec.get("order_id")
    tool = str(spec.get("tool") or "").strip()
    prompt = str(spec.get("prompt") or "").strip()

    tmp_path = ""
    try:
        cmd = [board_bin, "worker", "spawn", worker, "--dir", target_dir]
        if worktree:
            cmd.extend(["--worktree", worktree])
        if order_id is not None:
            cmd.extend(["--order", str(int(order_id))])
        if host:
            cmd.extend(["--host", host])
        if tool:
            cmd.extend(["--tool", tool])
        if spec.get("needs_mac") and host.lower() == "auto":
            cmd.append("--mac")
        if prompt:
            tmp_dir = _default_board_state_dir()
            tmp_dir.mkdir(parents=True, exist_ok=True)
            pf = tmp_dir / f"wd-fix-{worker}-{os.getpid()}-{uuid.uuid4().hex[:6]}.md"
            pf.write_text(prompt, encoding="utf-8")
            tmp_path = str(pf)
            cmd.extend(["--prompt-file", tmp_path])
        cmd.append("--json")
        env = dict(os.environ)
        if db_path:
            env["BOARD_DB"] = db_path
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=45, env=env)
        stdout = (res.stdout or "").strip()
        stderr = (res.stderr or "").strip()
        parsed: dict[str, Any] = {}
        if stdout:
            with contextlib.suppress(ValueError):
                obj = json.loads(stdout)
                if isinstance(obj, dict):
                    parsed = obj
        if res.returncode == 0:
            actual_host = str(parsed.get("host") or spec.get("resolved_host") or host or "").strip()
            actual_sess = str(parsed.get("session") or (worker if worker.startswith("w-") else f"w-{worker}"))
            return {
                "spawned": True,
                "host": actual_host,
                "session": actual_sess,
                "tool": str(parsed.get("tool") or tool or ""),
                "queued": bool(parsed.get("queued")),
                "error": "",
            }
        err = str(parsed.get("error") or stderr or stdout or f"exit {res.returncode}")[:240]
        return {"spawned": False, "host": host, "error": err}
    except Exception as exc:
        return {"spawned": False, "host": host, "error": str(exc)[:240]}
    finally:
        if tmp_path:
            with contextlib.suppress(OSError):
                Path(tmp_path).unlink(missing_ok=True)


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
    trigger_ops_sync_fn: Callable[[], dict[str, Any]] | None = None,
    trigger_ci_run_fn: Callable[[], dict[str, Any]] | None = None,
    auto_resume_fn: Callable[[], dict[str, Any]] | None = None,
    spawn_fix_worker_fn: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
    worker_tail_fn: Callable[[str], str] | None = None,
    max_spawns_per_run: int = DEFAULT_MAX_SPAWNS_PER_RUN,
    remediation_cooldown_hours: float = DEFAULT_REMEDIATION_COOLDOWN_HOURS,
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

    scan_os = os.environ.get("BOARD_NO_OS_SCAN") != "1"
    if act and scan_os:
        reaped = mix_ci.reap_orphan_running_runs(conn, local_host=local_host, now_ts=now.timestamp())
        if reaped["reaped"] or reaped["cancelled_jobs"]:
            actions.append({"action": "end_dead_mix_runs", **reaped})

    # 1. Throughput & Performance: Mix CI + Orders
    ci_metrics, ci_findings = analyze_ci_performance(conn, now_dt=now, budget_s=ci_budget_s)
    findings.extend(ci_findings)

    order_metrics, order_findings = analyze_orders(
        conn,
        now_dt=now,
        workers=aw.get("workers") if isinstance(aw.get("workers"), list) else None,
    )
    findings.extend(order_findings)
    health_numbers = health.of_orders(conn, now.timestamp())

    told = {(r[0], r[1]) for r in conn.execute("SELECT album, order_id FROM watchdog_told_pairs")}
    pairs = [p for p in mix_ci.same_recording_pairs(conn) if (p["album"], p["order_id"]) not in told]
    if pairs:
        findings.append({
            "code": "same_recording",
            "severity": "warn",
            "summary": "; ".join(p["line"] for p in pairs),
            "details": {"pairs": pairs},
        })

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
    ci_pause_chk = mix_ci.check_ci_pause(conn, current_cno_sha=target_sha, auto_clear=act)
    ci_paused = bool(ci_pause_chk.get("paused"))

    stale_ci_projects = [
        p for p in active_projects
        if not (
            target_sha
            and p.get("last_cno_sha")
            and mix_ci._same_sha(str(p.get("last_cno_sha")), target_sha)
            and p.get("last_status") in ("pass", "skipped")
        )
    ]
    actionable_stale_ci = [] if ci_paused else [
        p for p in stale_ci_projects if not mix_ci.album_hold(conn, p["slug"], p["stage"])
    ]
    ops_cloud_slugs, ops_cloud_repos = mix_ci._extract_ops_cloud_maps(ops_worker)
    empty_cloud_slugs = mix_ci._extract_ops_empty_cloud_slugs(ops_worker)
    missing_cloud_active = sorted(
        p["slug"]
        for p in active_projects
        if not mix_ci.resolve_ops_cloud_slug(
            p, ops_cloud_slugs=ops_cloud_slugs, ops_cloud_repos=ops_cloud_repos
        )
        and (
            p["slug"] in empty_cloud_slugs
            or (mix_steps.share(p) in empty_cloud_slugs)
        )
    )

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
    unowned = mix_ci.unowned_cloud_jobs(
        conn, ops_jobs.get("running") or [], ps_fn=None if scan_os else (lambda: []),
    )
    if unowned:
        findings.append({
            "code": "unowned_cloud_job",
            "severity": "warn",
            "summary": f"{len(unowned)} cloud job(s) running that no live run owns (end one with `cloud-run cancel ID`): "
            + "; ".join(f"{j['id']} ({j['project']}, since {j.get('started_at') or j.get('created_at') or '?'})" for j in unowned),
            "details": {"jobs": unowned},
        })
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

    hb_queue = simq_counts(simq_jobs, "homebase", default_host=local_host)
    fleet_rows = build_fleet_table(
        conn, hosts=hosts, simq_jobs=simq_jobs, ops_raw=ops_raw, ops_jobs=ops_jobs,
        ops_reach=ops_reach, local_host=local_host,
    )

    # Only Mix CI projects are work for the cloud worker. simq offers a waiting cno job to it after ten seconds in line
    # (simq_cno.cloud_plan, placed like any other job, order #577), so a job in line may leave its machine.
    ops_idle_flagged = False
    ops_causes: list[str] = []
    if ops_reach and ops_running == 0 and not ops_active_proc and (ops_cpu is None or int(ops_cpu) < DEFAULT_OPS_IDLE_CPU_PCT):
        if actionable_stale_ci:
            ops_idle_flagged = True
            if stale_daemons:
                ops_causes.append(f"stale_ci_daemon (PIDs {','.join(str(d['pid']) for d in stale_daemons)})")
            if ops_sha and target_sha and not mix_ci._same_sha(ops_sha, target_sha) and not ops_runner.get("ready"):
                wait_step = "auto-update" if ops_raw.get("manifest_current") else "linux-arm64-cli"
                ops_causes.append(f"version_lag (ops {ops_sha[:7]} vs {target_sha[:7]}, waiting {wait_step})")
            if missing_cloud_active:
                ops_causes.append(f"missing_cloud_media ({len(missing_cloud_active)} projects: {', '.join(missing_cloud_active[:5])})")
            if not live_ci_procs:
                ops_causes.append(f"no_ci_dispatcher ({len(actionable_stale_ci)} stale CI project(s) waiting)")
            if not ops_causes:
                ops_causes.append(ops_raw.get("idle_reason") or "no cloud-eligible job dispatched")
            findings.append({
                "code": "ops_idle_with_work",
                "severity": "degraded",
                "summary": (
                    f"ops-cno-worker idle ({ops_cpu if ops_cpu is not None else 0}% CPU, 0 jobs) with "
                    f"{len(actionable_stale_ci)} stale CI project(s): "
                    + "; ".join(ops_causes)
                ),
                "details": {
                    "cpu_pct": ops_cpu,
                    "stale_ci_projects": len(actionable_stale_ci),
                    "causes": ops_causes,
                    "missing_cloud_media": missing_cloud_active,
                    "stale_daemons": stale_daemons,
                    "ci_paused": ci_paused,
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

    unloaded = {
        str(h.get("host")): claude_config.lacks(h.get("claude_config"))
        for h in hosts if (h.get("workers") or 0) > 0
    }
    unloaded = {h: what for h, what in unloaded.items() if what}
    if unloaded:
        findings.append({
            "code": "agent_config_missing",
            "severity": "degraded",
            "summary": "agents run where they do not load Ben's " + "; ".join(
                f"{' and '.join(what)} on {h}" for h, what in sorted(unloaded.items())
            ) + " (on Linux: `~/Projects/dotfiles/claude/install-linux`)",
            "details": {"hosts": unloaded},
        })

    if missing_cloud_active:
        findings.append({
            "code": "missing_cloud_media",
            "severity": "degraded",
            "summary": (
                f"{len(missing_cloud_active)} active cloud project(s) have 0 media files on ops-cno-worker: "
                + ", ".join(missing_cloud_active[:6])
            ),
            "details": {"slugs": missing_cloud_active, "missing_cloud_media": missing_cloud_active},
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

    active_stage_c_slugs: set[str] = set()
    with contextlib.suppress(sqlite3.Error):
        for r in conn.execute("SELECT DISTINCT project_slug FROM ci_runs WHERE status = 'running' AND LOWER(stage) = 'c'"):
            sl = str(r[0] or "").strip().lower()
            if sl:
                active_stage_c_slugs.add(sl)

    for j in simq_jobs:
        if str(j.get("state") or "").lower() != "running":
            continue
        raw_job_text = " ".join(str(j.get(k) or "") for k in ("command", "cmd", "label", "project"))
        is_heavy = bool(j.get("heavy") or j.get("is_heavy") or "cno" in raw_job_text.lower())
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
            job_proj = str(j.get("project") or "").strip().lower()
            is_stage_c = bool(
                str(j.get("stage") or "").strip().lower() == "c"
                or _STAGE_C_JOB_RE.search(raw_job_text)
                or (job_proj and job_proj in active_stage_c_slugs)
                or any(sl in raw_job_text.lower() for sl in active_stage_c_slugs)
            )
            # Do not falsely flag a healthy Stage C full-album mix running on the current cno SHA.
            if is_stage_c and not older_cno and elapsed_min <= DEFAULT_SIMQ_STAGE_C_MAX_MIN:
                continue
            stale_simq.append({
                "id": j.get("id"),
                "host": j.get("host") or local_host,
                "label": str(j.get("label") or j.get("command") or "")[:90],
                "elapsed_min": round(elapsed_min, 1),
                "older_cno": older_cno,
                "is_stage_c": is_stage_c,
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

    # 3b. Active worker, spec, tmux tail & running command introspection (#8826)
    worker_introspection = introspect_active_workers(
        conn, active_work=aw, local_host=local_host, now_dt=now, tail_fn=worker_tail_fn,
    )
    if worker_introspection["anomalies"]:
        an_brief = "; ".join(a["detail"][:120] for a in worker_introspection["anomalies"][:4])
        findings.append({
            "code": "worker_spec_anomaly",
            "severity": "degraded",
            "summary": f"{len(worker_introspection['anomalies'])} active worker spec/loop anomaly(s): {an_brief}",
            "details": {
                "anomalies": worker_introspection["anomalies"],
                "workers": [w for w in worker_introspection["workers"] if w.get("flags")][:10],
            },
        })

    held = unseen_held_sessions(conn, aw.get("held_sessions") or [], now_dt=now)
    if held:
        findings.append({
            "code": "session_held",
            "severity": "degraded",
            "summary": f"{len(held)} session(s) stopped until somebody answers: "
                       + "; ".join(f"`{h['session']}@{h['host']}` {h['why']}" for h in held),
            "details": {"sessions": held},
        })

    findings, judged_false = leave_out_judged_false(findings, false_alarm_judgments(conn, now_dt=now))

    # 4. Safe deterministic auto-remediations (--act)
    inline_resolved_codes: set[str] = set()
    planned_spawns: list[dict[str, Any]] = []
    skipped_spawns: list[dict[str, Any]] = []
    if act:
        if hb_disk_gb is not None and hb_disk_gb < DEFAULT_HOMEBASE_MIN_DISK_GB and (reclaim_fn is not None or local_host.lower() == "homebase"):
            rec_res = reclaim_fn() if reclaim_fn is not None else disk_hygiene.reclaim_disk(dry_run=False)
            actions.append({
                "action": "reclaim_disk",
                "freed_gb": rec_res.get("freed_gb", 0.0),
                "free_gb_before": rec_res.get("free_gb_before"),
                "free_gb_after": rec_res.get("free_gb_after"),
            })
            if float(rec_res.get("freed_gb") or 0.0) > 0.0 or float(rec_res.get("free_gb_after") or 0.0) >= DEFAULT_HOMEBASE_MIN_DISK_GB:
                inline_resolved_codes.add("homebase_low_disk")

        if ops_lags and not ops_raw.get("manifest_current") and not arm64_active and (drift_min or 0.0) > DEFAULT_CNO_DRIFT_MIN:
            if trigger_ops_sync_fn is not None:
                sres = trigger_ops_sync_fn()
                actions.append({"action": "trigger_ops_cno_sync", **sres})
                if sres.get("returncode") == 0 or sres.get("ok"):
                    inline_resolved_codes.add("cno_drift")
            else:
                ar = shutil.which("audio-route") or str(Path(mix_ci.__file__).resolve().parent.parent / "bin" / "audio-route")
                if os.path.exists(ar):
                    with contextlib.suppress(OSError, subprocess.SubprocessError):
                        r = subprocess.run([ar, "ensure-cno", "--target", "ops", "--json"], capture_output=True, text=True, timeout=30)
                        actions.append({"action": "trigger_ops_cno_sync", "returncode": r.returncode})
                        if r.returncode == 0:
                            inline_resolved_codes.add("cno_drift")

        if ops_idle_flagged and ops_runner.get("ready") and actionable_stale_ci and not live_ci_procs and not stale_daemons and not ci_paused:
            if trigger_ci_run_fn is not None:
                cres = trigger_ci_run_fn()
                actions.append({"action": "trigger_ci_run", **cres})
                if cres.get("spawned") or cres.get("ok"):
                    inline_resolved_codes.add("ops_idle_with_work")
            else:
                board_bin = shutil.which("board") or str(Path(mix_ci.__file__).resolve().parent.parent / "bin" / "board")
                with contextlib.suppress(OSError):
                    mix_ci.spawn_ci_runner([board_bin, "ci", "run", "--changed"], _default_board_state_dir())
                    actions.append({"action": "trigger_ci_run", "spawned": True})
                    inline_resolved_codes.add("ops_idle_with_work")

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

        # 4b. Deterministic fix-worker auto-spawning for unresolved degraded findings (#358)
        if findings:
            planned_spawns, skipped_spawns = plan_remediation_spawns(
                [f for f in findings if not (ci_paused and f.get("code") in CI_PERF_CODES)],
                conn=conn,
                active_work=aw,
                local_host=local_host,
                now_dt=now,
                inline_resolved_codes=inline_resolved_codes,
                cooldown_hours=remediation_cooldown_hours,
                max_spawns=max_spawns_per_run,
                continuo_dir=continuo_dir,
                worker_introspection=worker_introspection,
            )
            db_file = _conn_db_path(conn)
            spawner = spawn_fix_worker_fn or (lambda sp: _default_spawn_fix_worker(sp, db_path=db_file))
            for spec in planned_spawns:
                try:
                    sres = spawner(spec) or {}
                except Exception as exc:
                    sres = {"spawned": False, "host": spec.get("host") or "", "error": str(exc)[:240]}
                spawned_ok = bool(sres.get("spawned") if "spawned" in sres else sres.get("ok", False))
                act_entry: dict[str, Any] = {
                    "action": "spawn_fix_worker",
                    "key": spec["key"],
                    "worker": spec["worker"],
                    "host": str(sres.get("host") or spec.get("resolved_host") or spec.get("host") or ""),
                    "finding_codes": list(spec.get("finding_codes") or []),
                    "spawned": spawned_ok,
                    "error": str(sres.get("error") or ""),
                }
                if spec.get("order_id") is not None:
                    act_entry["order_id"] = int(spec["order_id"])
                if sres.get("session"):
                    act_entry["session"] = str(sres["session"])
                if sres.get("tool"):
                    act_entry["tool"] = str(sres["tool"])
                actions.append(act_entry)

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
        body = format_alert_body(
            status, findings, actions, ci_metrics, order_metrics, hb_disk_gb, ops_cpu,
            fleet_rows=fleet_rows, worker_introspection=worker_introspection, health_numbers=health_numbers,
        )
        alert_post_id = post_alert_fn(title, body)
        if alert_post_id is not None:
            conn.executemany("INSERT OR IGNORE INTO watchdog_told_pairs VALUES (?, ?, ?)",
                             [(p["album"], p["order_id"], checked_at) for p in pairs])
            conn.commit()

    run_uid = f"wd-{local_host}-{uuid.uuid4().hex[:10]}"
    all_metrics = {
        "ci": ci_metrics,
        "orders": order_metrics,
        "health": health_numbers,
        "ops": {
            "reachable": ops_reach,
            "cpu_pct": ops_cpu,
            "running_jobs": ops_running,
            "cno_sha": ops_sha[:7],
            "ready": bool(ops_runner.get("ready")),
            "lag_partial": bool(ops_runner.get("lag_partial")),
            "idle_flagged": ops_idle_flagged,
            "ci_paused": ci_paused,
            "causes": ops_causes,
            "missing_cloud_media": missing_cloud_active,
            "underutilized": ops_underutilized,
        },
        "fleet": fleet_rows,
        "simq": {"stale_heavy_count": len(stale_simq), "stale_heavy": stale_simq},
        "disk": {"homebase_free_gb": hb_disk_gb},
        "cno": {"origin_sha": origin_sha[:7], "homebase_sha": hb_sha[:7], "ops_sha": ops_sha[:7], "drift_min": drift_min},
        "overlord": overlord_health,
        "worker_introspection": worker_introspection,
        "judged_false": judged_false,
        "remediation_spawns": {
            "planned": [
                {
                    "key": s["key"],
                    "worker": s["worker"],
                    "host": s["host"],
                    "resolved_host": s.get("resolved_host", ""),
                    "finding_codes": s["finding_codes"],
                    "order_id": s.get("order_id"),
                }
                for s in planned_spawns
            ],
            "skipped": skipped_spawns,
        },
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


def finding_subjects(finding: dict[str, Any]) -> dict[str, Any]:
    """What a finding is about, one key for each run, worker, order or job it names, with the named thing itself.

    The keys hold no measurement, so they are the same an hour later; a new run of the same project is a new key.
    """
    code = str(finding.get("code") or "")
    details = finding.get("details") if isinstance(finding.get("details"), dict) else {}
    out: dict[str, Any] = {}
    for listed in details.values():
        for it in listed if isinstance(listed, list) else ():
            names = [str(it[k]) for k in _SUBJECT_KEYS if it.get(k) not in (None, "")] if isinstance(it, dict) else [str(it)]
            if names:
                out[" ".join([code, *names])] = it
    return out or {code: finding}


_SUBJECT_KEYS = ("uid", "slug", "worker", "session", "host", "kind", "id", "order_id", "pid", "album")
FALSE_ALARM_TAG = "false-alarm"
FALSE_ALARM_UNDONE_TAG = "false-alarm-undone"
# As long as the Mix CI window: after that the same thing still being there is worth a new look.
FALSE_ALARM_HOURS = 72.0


def false_alarm_body(subjects: list[str], why: str) -> str:
    return "\n".join([f"The hourly check was wrong about this, and leaves it out for {FALSE_ALARM_HOURS:.0f} hours: {why}",
                      "", *(f"- `{s}`" for s in subjects)])


def false_alarm_posts(conn: sqlite3.Connection, *, now_dt: datetime) -> dict[int, list[str]]:
    """{post id: subjects} for what somebody judged a false alarm. Posts hold it because posts reach every computer;
    a reply tagged FALSE_ALARM_UNDONE_TAG takes the post it answers back."""
    since = (now_dt - timedelta(hours=FALSE_ALARM_HOURS)).strftime("%Y-%m-%dT%H:%M:%SZ")
    rows = [(r, re.split(r"[,\s]+", r["tags"])) for r in conn.execute(
        "SELECT id, uid, parent_uid, tags, body FROM posts WHERE tags LIKE ? AND created_at >= ? ORDER BY id", (f"%{FALSE_ALARM_TAG}%", since))]
    undone = {r["parent_uid"] for r, tags in rows if FALSE_ALARM_UNDONE_TAG in tags}
    return {int(r["id"]): re.findall(r"^- `(.+)`$", r["body"], re.M) for r, tags in rows if FALSE_ALARM_TAG in tags and r["uid"] not in undone}


def false_alarm_judgments(conn: sqlite3.Connection, *, now_dt: datetime) -> dict[str, int]:
    """{subject: post id of the newest judgment about it}."""
    return {s: post_id for post_id, subjects in false_alarm_posts(conn, now_dt=now_dt).items() for s in subjects}


def leave_out_judged_false(
    findings: list[dict[str, Any]], judged: dict[str, int],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """(FINDINGS without what was judged false, what was left out with the post that says why)."""
    kept, left_out = [], []
    for f in findings:
        subjects = finding_subjects(f)
        false = {s: it for s, it in subjects.items() if s in judged}
        left_out += [{"subject": s, "post_id": judged[s]} for s in false]
        if len(false) == len(subjects):
            continue
        if false:
            drop = list(false.values())
            f = {**f, "summary": f"{f['summary']} (judged false, ignore: {', '.join(false)})",
                 "details": {k: [it for it in v if it not in drop] if isinstance(v, list) else v for k, v in f["details"].items()}}
        kept.append(f)
    return kept, left_out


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
    worker_introspection: dict[str, Any] | None = None,
    health_numbers: list[dict[str, Any]] | None = None,
) -> str:
    lines = [f"@overlord Hourly fleet watchdog: **{status}** ({len(findings)} finding(s))"]
    lines += [f"- {line}" for line in health.lines(health_numbers or [])]
    if fleet_rows:
        lines.append("```\n" + format_fleet_table(fleet_rows) + "\n```")
    for f in findings:
        lines.append(f"- **[{f['severity'].upper()}] `{f['code']}`**: {f['summary']}")
    if actions:
        spawned_workers = [a for a in actions if a.get("action") == "spawn_fix_worker" and a.get("spawned")]
        failed_spawns = [a for a in actions if a.get("action") == "spawn_fix_worker" and not a.get("spawned")]
        if spawned_workers:
            w_bits = []
            for a in spawned_workers:
                w = str(a.get("worker") or "?")
                h = str(a.get("host") or "").strip()
                codes = ",".join(str(c) for c in (a.get("finding_codes") or []))
                oid = a.get("order_id")
                lbl = f"`{w}`" + (f"@{h}" if h else "") + (f" (order #{oid})" if oid is not None else "") + (f" [{codes}]" if codes else "")
                w_bits.append(lbl)
            lines.append("- **Fix workers spawned**: " + ", ".join(w_bits))
        if failed_spawns:
            e_bits = [
                f"`{a.get('worker') or '?'}` ({str(a.get('error') or 'failed')[:80]})"
                for a in failed_spawns
            ]
            lines.append("- **Fix worker spawn errors**: " + ", ".join(e_bits))
        act_bits = ", ".join(str(a.get("action") or "?") for a in actions)
        lines.append(f"- **Auto-remediations run**: {act_bits}")
    if status != "ok" and worker_introspection:
        brief = format_worker_introspection_brief(worker_introspection)
        if brief:
            lines.append("- **Active worker & command introspection**:\n" + brief)
    if order_metrics.get("waits_for"):
        lines.append("- **Orders that wait**: " + "; ".join(order_metrics["waits_for"]))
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
