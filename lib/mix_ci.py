"""Deterministic staged Mix CI pipeline (a=30s sentinel -> b=1 song -> c=full record).

Backed by SQLite tables in board.db (`ci_projects`, `ci_runs`, `ci_stage_results`),
synced cleanly across hosts via board JSONL export/merge.
"""
from __future__ import annotations

import concurrent.futures
import contextlib
import fcntl
import hashlib
import json
import os
import re
import shlex
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import unicodedata
import urllib.parse
import uuid
from datetime import datetime, timezone
from pathlib import Path

import continuo_gate
import node_caps
from jolly_identity import USER
from typing import Any, Callable, Sequence

extract_cno_required_plugins = node_caps.extract_cno_required_plugins
project_requirements = node_caps.project_requirements
node_satisfies = node_caps.node_satisfies
parse_missing_plugin_error = node_caps.parse_missing_plugin_error
record_host_capability_miss = node_caps.record_host_capability_miss
load_host_capability_miss = node_caps.load_host_capability_miss
clear_host_capability_miss = node_caps.clear_host_capability_miss
ops_worker_capabilities = node_caps.ops_worker_capabilities

CI_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS ci_projects (
    slug                  TEXT PRIMARY KEY,
    name                  TEXT NOT NULL,
    repo                  TEXT NOT NULL DEFAULT '',
    project_file          TEXT NOT NULL DEFAULT '',
    local_dir             TEXT NOT NULL DEFAULT '',
    status                TEXT NOT NULL DEFAULT 'active',
    stage                 TEXT NOT NULL DEFAULT 'a',
    sequence              TEXT NOT NULL DEFAULT '',
    stage_a_region        TEXT NOT NULL DEFAULT '',
    stage_a_from_s        REAL,
    stage_a_to_s          REAL,
    stage_b_region        TEXT NOT NULL DEFAULT '',
    stage_c_sequence      TEXT NOT NULL DEFAULT '',
    subsystems_json       TEXT NOT NULL DEFAULT '[]',
    mix_args_json         TEXT NOT NULL DEFAULT '[]',
    last_cno_sha          TEXT NOT NULL DEFAULT '',
    last_project_sha      TEXT NOT NULL DEFAULT '',
    last_status           TEXT NOT NULL DEFAULT 'never',
    last_run_uid          TEXT NOT NULL DEFAULT '',
    last_summary          TEXT NOT NULL DEFAULT '',
    baseline_run_uid      TEXT NOT NULL DEFAULT '',
    baseline_metrics_json TEXT NOT NULL DEFAULT '{}',
    baseline_wav_path     TEXT NOT NULL DEFAULT '',
    deliver_set           TEXT NOT NULL DEFAULT '',
    deliver_share         TEXT NOT NULL DEFAULT '',
    deliver_only          TEXT NOT NULL DEFAULT 'continuo',
    deliver_auto          INTEGER NOT NULL DEFAULT 0,
    last_delivered_at     TEXT NOT NULL DEFAULT '',
    last_delivered_url    TEXT NOT NULL DEFAULT '',
    approved_run_uid      TEXT NOT NULL DEFAULT '',
    approved_stage        TEXT NOT NULL DEFAULT '',
    approved_cno_sha      TEXT NOT NULL DEFAULT '',
    approved_at           TEXT NOT NULL DEFAULT '',
    approved_post_id      INTEGER NOT NULL DEFAULT 0,
    updated_at            TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS ci_runs (
    uid                     TEXT PRIMARY KEY,
    project_slug            TEXT NOT NULL REFERENCES ci_projects(slug) ON DELETE CASCADE,
    stage                   TEXT NOT NULL DEFAULT 'a',
    status                  TEXT NOT NULL DEFAULT 'queued',
    trigger                 TEXT NOT NULL DEFAULT 'manual',
    cno_sha                 TEXT NOT NULL DEFAULT '',
    cno_build               TEXT NOT NULL DEFAULT '',
    project_sha             TEXT NOT NULL DEFAULT '',
    changed_subsystems_json TEXT NOT NULL DEFAULT '[]',
    skipped_reason          TEXT NOT NULL DEFAULT '',
    runner_host             TEXT NOT NULL DEFAULT '',
    cache_hit               INTEGER NOT NULL DEFAULT 0,
    cache_key               TEXT NOT NULL DEFAULT '',
    passed_count            INTEGER NOT NULL DEFAULT 0,
    failed_count            INTEGER NOT NULL DEFAULT 0,
    metrics_json            TEXT NOT NULL DEFAULT '{}',
    delta_json              TEXT NOT NULL DEFAULT '{}',
    diff_notable            INTEGER NOT NULL DEFAULT 0,
    ab_share_post_id        INTEGER,
    fix_order_id            INTEGER,
    delivered               INTEGER NOT NULL DEFAULT 0,
    delivery_status         TEXT NOT NULL DEFAULT '',
    delivery_url            TEXT NOT NULL DEFAULT '',
    delivery_detail         TEXT NOT NULL DEFAULT '',
    profile_json            TEXT NOT NULL DEFAULT '{}',
    queue_wait_s            REAL NOT NULL DEFAULT 0.0,
    run_s                   REAL NOT NULL DEFAULT 0.0,
    summary                 TEXT NOT NULL DEFAULT '',
    driver                  TEXT NOT NULL DEFAULT '',
    cloud_job_id            TEXT NOT NULL DEFAULT '',
    overrides_pause         TEXT NOT NULL DEFAULT '',
    started_at              TEXT NOT NULL,
    finished_at             TEXT NOT NULL DEFAULT '',
    updated_at              TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS ci_stage_results (
    uid          TEXT PRIMARY KEY,
    run_uid      TEXT NOT NULL REFERENCES ci_runs(uid) ON DELETE CASCADE,
    project_slug TEXT NOT NULL,
    stage        TEXT NOT NULL DEFAULT 'a',
    assertion_id TEXT NOT NULL,
    ok           INTEGER NOT NULL DEFAULT 1,
    measured     REAL,
    threshold    TEXT NOT NULL DEFAULT '',
    unit         TEXT NOT NULL DEFAULT '',
    at_s         REAL,
    detail       TEXT NOT NULL DEFAULT '',
    fix_cmd      TEXT NOT NULL DEFAULT '',
    created_at   TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_ci_runs_project ON ci_runs(project_slug, started_at DESC);
CREATE INDEX IF NOT EXISTS idx_ci_runs_status ON ci_runs(status, started_at DESC);
CREATE INDEX IF NOT EXISTS idx_ci_results_run ON ci_stage_results(run_uid, ok);

CREATE TABLE IF NOT EXISTS ci_mix_sentinels (
    project_slug       TEXT NOT NULL REFERENCES ci_projects(slug) ON DELETE CASCADE,
    mix_key            TEXT NOT NULL,
    mix_name           TEXT NOT NULL,
    sequence_name      TEXT NOT NULL,
    excerpt_title      TEXT NOT NULL DEFAULT '',
    from_s             REAL,
    to_s               REAL,
    wav_path           TEXT NOT NULL DEFAULT '',
    stem_lead_path     TEXT NOT NULL DEFAULT '',
    stem_residual_path TEXT NOT NULL DEFAULT '',
    rendered_at        TEXT NOT NULL DEFAULT '',
    approved_at        TEXT NOT NULL DEFAULT '',
    run_uid            TEXT NOT NULL DEFAULT '',
    cno_sha            TEXT NOT NULL DEFAULT '',
    project_sha        TEXT NOT NULL DEFAULT '',
    status             TEXT NOT NULL DEFAULT 'pending',
    sort_order         INTEGER NOT NULL DEFAULT 0,
    updated_at         TEXT NOT NULL,
    audio_sha256       TEXT NOT NULL DEFAULT '',
    approved_sha256    TEXT NOT NULL DEFAULT '',
    approved_wav_path  TEXT NOT NULL DEFAULT '',
    last_delta_db      REAL,
    approval_note      TEXT NOT NULL DEFAULT '',
    continuo_share_slug TEXT NOT NULL DEFAULT '',
    continuo_share_url  TEXT NOT NULL DEFAULT '',
    continuo_embed_url  TEXT NOT NULL DEFAULT '',
    continuo_embed_sig  TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (project_slug, mix_key)
);
CREATE INDEX IF NOT EXISTS idx_ci_mix_sentinels_project ON ci_mix_sentinels(project_slug, sort_order);

CREATE TABLE IF NOT EXISTS ci_fixer_slots (
    host          TEXT NOT NULL,
    slot_num      INTEGER NOT NULL,
    worktree_path TEXT NOT NULL DEFAULT '',
    status        TEXT NOT NULL DEFAULT 'free',
    worker        TEXT NOT NULL DEFAULT '',
    order_id      INTEGER,
    cluster_key   TEXT NOT NULL DEFAULT '',
    cno_sha       TEXT NOT NULL DEFAULT '',
    acquired_at   TEXT NOT NULL DEFAULT '',
    released_at   TEXT NOT NULL DEFAULT '',
    updated_at    TEXT NOT NULL,
    PRIMARY KEY (host, slot_num)
);
CREATE INDEX IF NOT EXISTS idx_ci_fixer_slots_host_status ON ci_fixer_slots(host, status, slot_num);
"""

STAGE_ORDER = ("a", "b", "c")
CI_RUN_UID_RE = re.compile(r"^[A-Za-z0-9._-]+$")


def parse_csv_names(raw: str) -> list[str]:
    """Split a comma-separated list of sequence or render-set names cleanly."""
    return [s.strip() for s in str(raw or "").split(",") if s.strip()]

STAGE_LABELS = {
    "a": "30s sentinel",
    "b": "1 full song",
    "c": "Full record",
}

# Delta thresholds that warrant staging an old-vs-new A/B for Ben on green builds.
DIFF_THRESHOLDS = {
    "integrated_lufs": 0.4,
    "true_peak_dbtp": 0.5,
    "verified_over_phon": 0.35,
    "broadband_width_db": 1.0,
    "broadband_correlation": 0.08,
    "lean_weighted_db": 0.5,
    "lra_lu": 1.0,
}

# Seed projects are loaded from a local JSON catalog (BOARD_CI_SEED_FILE or
# ~/.config/jolly/ci-projects.json) so private project lists stay out of the repo.
# Tests or callers may also populate SEED_PROJECTS in memory.
SEED_PROJECTS: list[dict[str, Any]] = []


def load_seed_projects() -> list[dict[str, Any]]:
    """Return configured Mix CI seed projects from BOARD_CI_SEED_FILE / config dir or SEED_PROJECTS."""
    if SEED_PROJECTS:
        return list(SEED_PROJECTS)
    env_file = (os.environ.get("BOARD_CI_SEED_FILE") or "").strip()
    candidates: list[Path] = []
    if env_file:
        candidates.append(Path(env_file).expanduser())
    else:
        try:
            import jolly_config
            if os.environ.get("JOLLY_CONFIG_DIR") or not jolly_config.is_isolated_test_db():
                candidates.append(jolly_config.config_dir() / "ci-projects.json")
        except Exception:
            candidates.append(Path("~/.config/jolly/ci-projects.json").expanduser())
    for path in candidates:
        if path.is_file():
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(data, list):
                    return [dict(item) for item in data if isinstance(item, dict) and item.get("slug")]
            except (OSError, ValueError):
                pass
    return []


# File-path prefix/substring rules mapping continuo source edits -> affected subsystems.
SUBSYSTEM_PATH_RULES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("core/hall", ("hall",)),
    ("core/space", ("hall",)),
    ("core/room", ("hall",)),
    ("core/mix_room", ("hall", "mix")),
    ("cli/cmd_hall", ("hall",)),
    ("cli/cmd_room", ("hall",)),
    ("core/mix_sep", ("sep", "mix")),
    ("core/separate", ("sep", "mix")),
    ("core/heard", ("sep", "mix")),
    ("core/mix_verify", ("sep", "mix")),
    ("core/mix_audibility", ("sep", "mix")),
    ("core/mix_bleed", ("sep", "mix")),
    ("core/mix_prep", ("prep", "mix")),
    ("core/align", ("prep",)),
    ("core/polarity", ("prep", "mono")),
    ("core/cohere", ("prep", "mono")),
    ("core/match_eq", ("eq", "prep")),
    ("core/eq", ("eq",)),
    ("core/mix_mono_compat", ("mono", "mix")),
    ("core/mono", ("mono",)),
    ("core/width", ("mono", "mix")),
    ("core/stereo", ("mono", "mix")),
    ("core/mix_spotlight", ("spotlight", "mix")),
    ("core/spotlight", ("spotlight",)),
    ("core/applause", ("applause", "mix")),
    ("cli/mix_loudness", ("applause", "mix")),
    ("core/tune", ("tune",)),
    ("cli/cmd_tune", ("tune",)),
    ("core/noise", ("noise",)),
    ("core/denoise", ("noise",)),
    ("core/retouch", ("noise",)),
    ("core/video", ("video",)),
    ("core/v", ("video",)),
    ("cli/cmd_video", ("video",)),
    ("core/automix", ("ride", "mix")),
    ("core/level", ("ride", "mix")),
    ("core/skyline", ("ride", "mix")),
    ("core/xfade", ("edit",)),
    ("core/splice", ("edit",)),
    ("core/edits", ("edit",)),
    ("core/mix", ("mix",)),
    ("core/spectral_mix", ("mix",)),
    ("core/goal", ("mix",)),
    ("cli/cmd_mix", ("mix",)),
    ("cli/cmd_check_mix", ("mix",)),
    ("core/nativefx", ("mix", "hall", "eq")),
)


def now_utc() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def default_cache_root() -> Path:
    env = os.environ.get("BOARD_CI_CACHE_DIR")
    if env:
        return Path(env).expanduser()
    return Path("~/.cache/board-mix-ci").expanduser()


def is_valid_run_uid(run_uid: str) -> bool:
    uid = str(run_uid or "").strip()
    return bool(uid and CI_RUN_UID_RE.fullmatch(uid) and ".." not in uid)


def ci_run_wav_path(
    run_uid: str,
    *,
    cache_root: Path | None = None,
    fallback_path: str = "",
) -> Path | None:
    """Resolve a rendered Mix CI WAV safely for `run_uid` inside `<cache_root>/renders/`."""
    if not is_valid_run_uid(run_uid):
        return None
    renders_dir = ((cache_root or default_cache_root()) / "renders").resolve()
    try:
        cand = (renders_dir / f"{run_uid}.wav").resolve()
    except OSError:
        return None
    if cand.is_relative_to(renders_dir) and cand.is_file():
        with contextlib.suppress(OSError):
            if cand.stat().st_size > 0:
                return cand
    if fallback_path:
        try:
            fb = Path(fallback_path).expanduser().resolve()
            if fb.suffix.lower() == ".wav" and fb.stem == run_uid and fb.is_file() and fb.stat().st_size > 0:
                return fb
        except OSError:
            pass
    return None


default_continuo_dir = continuo_gate.default_continuo_dir


def ensure_ci_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(CI_SCHEMA_SQL)
    # Idempotent migrations for existing board.db files created before Stage c delivery columns
    proj_cols = {r[1] for r in conn.execute("PRAGMA table_info(ci_projects)").fetchall()}
    for col, ddl in (
        ("deliver_set", "TEXT NOT NULL DEFAULT ''"),
        ("deliver_share", "TEXT NOT NULL DEFAULT ''"),
        ("deliver_only", "TEXT NOT NULL DEFAULT 'continuo'"),
        ("deliver_auto", "INTEGER NOT NULL DEFAULT 0"),
        ("last_delivered_at", "TEXT NOT NULL DEFAULT ''"),
        ("last_delivered_url", "TEXT NOT NULL DEFAULT ''"),
        ("approved_run_uid", "TEXT NOT NULL DEFAULT ''"),
        ("approved_stage", "TEXT NOT NULL DEFAULT ''"),
        ("approved_cno_sha", "TEXT NOT NULL DEFAULT ''"),
        ("approved_at", "TEXT NOT NULL DEFAULT ''"),
        ("approved_post_id", "INTEGER NOT NULL DEFAULT 0"),
        ("node_selector_json", "TEXT NOT NULL DEFAULT '{}'"),
    ):
        if col not in proj_cols:
            conn.execute(f"ALTER TABLE ci_projects ADD COLUMN {col} {ddl}")
    run_cols = {r[1] for r in conn.execute("PRAGMA table_info(ci_runs)").fetchall()}
    for col, ddl in (
        ("delivered", "INTEGER NOT NULL DEFAULT 0"),
        ("delivery_status", "TEXT NOT NULL DEFAULT ''"),
        ("delivery_url", "TEXT NOT NULL DEFAULT ''"),
        ("delivery_detail", "TEXT NOT NULL DEFAULT ''"),
        ("profile_json", "TEXT NOT NULL DEFAULT '{}'"),
        ("queue_wait_s", "REAL NOT NULL DEFAULT 0.0"),
        ("run_s", "REAL NOT NULL DEFAULT 0.0"),
        ("stem_key", "TEXT NOT NULL DEFAULT ''"),
        ("driver", "TEXT NOT NULL DEFAULT ''"),
        ("cloud_job_id", "TEXT NOT NULL DEFAULT ''"),
        ("overrides_pause", "TEXT NOT NULL DEFAULT ''"),
    ):
        if col not in run_cols:
            conn.execute(f"ALTER TABLE ci_runs ADD COLUMN {col} {ddl}")
    sent_cols = {r[1] for r in conn.execute("PRAGMA table_info(ci_mix_sentinels)").fetchall()}
    for col, ddl in (
        ("stem_lead_path", "TEXT NOT NULL DEFAULT ''"),
        ("stem_residual_path", "TEXT NOT NULL DEFAULT ''"),
        ("rendered_at", "TEXT NOT NULL DEFAULT ''"),
        ("approved_at", "TEXT NOT NULL DEFAULT ''"),
        ("audio_sha256", "TEXT NOT NULL DEFAULT ''"),
        ("approved_sha256", "TEXT NOT NULL DEFAULT ''"),
        ("approved_wav_path", "TEXT NOT NULL DEFAULT ''"),
        ("last_delta_db", "REAL"),
        ("approval_note", "TEXT NOT NULL DEFAULT ''"),
        ("continuo_share_slug", "TEXT NOT NULL DEFAULT ''"),
        ("continuo_share_url", "TEXT NOT NULL DEFAULT ''"),
        ("continuo_embed_url", "TEXT NOT NULL DEFAULT ''"),
        ("continuo_embed_sig", "TEXT NOT NULL DEFAULT ''"),
    ):
        if col not in sent_cols:
            conn.execute(f"ALTER TABLE ci_mix_sentinels ADD COLUMN {col} {ddl}")


def map_paths_to_subsystems(paths: list[str]) -> list[str]:
    """Deterministically map changed continuo repo file paths to affected subsystems."""
    hit: set[str] = set()
    for raw in paths:
        p = raw.strip().lstrip("./")
        if not p:
            continue
        # Non-DSP / docs / UI / tests never invalidate mix audio outputs.
        if p.startswith(("tests/", "docs/", "marketing/", "app/", "ios/", "packaging/", "signing/", "evals/")):
            continue
        if p.endswith((".md", ".txt", ".json", ".yml", ".yaml")):
            continue
        matched = False
        for prefix, subs in SUBSYSTEM_PATH_RULES:
            if p.startswith(prefix):
                hit.update(subs)
                matched = True
                break
        if not matched and p.startswith(("core/", "cli/")):
            # Conservative fallback for core engine changes (e.g. renderer / DSP primitives)
            if any(tok in p for tok in ("render", "mix", "graph", "bus", "gain", "limiter", "fader", "pan", "doc")):
                hit.add("mix")
    return sorted(hit)


def detect_changed_subsystems(continuo_dir: Path, old_sha: str, new_sha: str = "HEAD") -> tuple[list[str], list[str]]:
    """Return (changed_subsystems, changed_files) between old_sha and new_sha in continuo."""
    if not old_sha or not continuo_dir.is_dir():
        return (["mix", "sep", "hall", "prep", "mono", "applause", "spotlight", "tune", "noise", "ride", "eq", "video"], [])
    if old_sha == new_sha:
        return ([], [])
    r = subprocess.run(
        ["git", "-C", str(continuo_dir), "diff", "--name-only", f"{old_sha}..{new_sha}"],
        capture_output=True, text=True, timeout=15,
    )
    if r.returncode != 0:
        return (["mix", "sep", "hall", "prep", "mono", "applause", "spotlight", "tune", "noise", "ride", "eq", "video"], [])
    files = [ln.strip() for ln in r.stdout.splitlines() if ln.strip()]
    return (map_paths_to_subsystems(files), files)


def project_affected_by(project_subsystems: list[str], changed_subsystems: list[str]) -> bool:
    if not changed_subsystems:
        return False
    if not project_subsystems:
        return True
    return bool(set(project_subsystems) & set(changed_subsystems))


def compute_stem_cache_key(project_sha: str, media_sig: str, separator_sha: str) -> str:
    # cno's stem/prep/soundstage caches are strictly audio-content-keyed (media_sig + separator),
    # so omit project_sha to keep warm stems across .cno intent commits that leave Media/ untouched.
    _ = project_sha
    raw = f"v2|{media_sig}|{separator_sha}"
    return hashlib.sha256(raw.encode()).hexdigest()[:20]


def cno_cache_name(project_path: Path) -> str:
    """The folder cno names under CNO_CACHE_DIR for a project: `project_key` in continuo core/paths.cpp."""
    root = project_path.resolve().parent
    digest = 1469598103934665603
    for byte in str(root).encode():
        digest = ((digest ^ byte) * 1099511628211) & 0xFFFFFFFFFFFFFFFF
    return f"{root.name}-{digest:016x}"


def share_project_cache(stem_cache_dir: Path, slug: str, project_path: Path, origin: Path) -> None:
    """Link the cache folder cno names after this run's checkout to the one folder all the project's runs share.

    ORIGIN must outlive the run: cno drops a cache whose origin is gone. `keep` stops cno removing a
    folder that holds only `origin`, which would leave the link dangling.
    """
    shared = stem_cache_dir / slug
    shared.mkdir(parents=True, exist_ok=True)
    (shared / "origin").write_text(f"{origin}\n")
    (shared / "keep").touch()
    link = stem_cache_dir / cno_cache_name(project_path)
    if not link.exists():
        link.symlink_to(slug, target_is_directory=True)


def live_stem_keys(conn: sqlite3.Connection) -> set[str]:
    return {str(r[0]) for r in conn.execute(
        "SELECT stem_key FROM ci_runs WHERE status = 'running' AND stem_key != ''")}


def prune_stem_cache(
    cache_root: Path,
    *,
    max_bytes: int = 24 * 1024 * 1024 * 1024,
    max_dirs: int = 60,
    keep: set[str] | None = None,
) -> dict[str, Any]:
    """LRU-prune ~/.cache/board-mix-ci/stems/ by mtime so stem caches stay bounded on disk."""
    stems_root = cache_root / "stems"
    if not stems_root.is_dir():
        return {"pruned": [], "kept": 0, "total_bytes": 0}
    protected = set(keep or ())
    entries: list[tuple[float, int, Path]] = []
    for p in stems_root.iterdir():
        if not p.is_dir() or p.name.startswith("."):
            continue
        try:
            mtime = p.stat().st_mtime
        except OSError:
            mtime = 0.0
        size = 0
        for root_dir, _, files in os.walk(p):
            for fn in files:
                with contextlib.suppress(OSError):
                    size += (Path(root_dir) / fn).lstat().st_size
        entries.append((mtime, size, p))
    # Sort newest first so oldest entries are evicted from the tail.
    entries.sort(key=lambda x: x[0], reverse=True)
    total_bytes = sum(sz for _, sz, _ in entries)
    pruned: list[str] = []
    kept = list(entries)
    idx = len(kept) - 1
    while idx >= 0 and (len(kept) > max_dirs or total_bytes > max_bytes):
        mtime, sz, p = kept[idx]
        if p.name in protected:
            idx -= 1
            continue
        shutil.rmtree(p, ignore_errors=True)
        pruned.append(p.name)
        total_bytes = max(0, total_bytes - sz)
        kept.pop(idx)
        idx -= 1
    return {"pruned": pruned, "kept": len(kept), "total_bytes": total_bytes}


def _discover_live_ci_slugs(
    *,
    ps_fn: Callable[[], list[tuple[int, int, str]]] | None = None,
    include_simq: bool = True,
) -> tuple[set[str], set[str]]:
    """Return (simq_active_slugs, proc_active_slugs) observed right now on this host.

    Matches real CI runner programs via `_process_program`, never arbitrary prompt argv
    on agent processes (e.g. `antigravity`/`claude` resume prompts quoting `board ci`),
    and skips our own PID/PPID so `board ci run --project X` can reap an orphaned row for X.
    """
    simq_slugs: set[str] = set()
    proc_slugs: set[str] = set()
    orphan_simq_pids: set[int] = set()
    repo_re = re.compile(r"board-mix-ci/repos/([a-z0-9._-]+)", re.I)
    ops_run_re = re.compile(r"/ops-runs/([a-z0-9._-]+)-[0-9a-f]{8}(?![0-9a-z])", re.I)
    proj_flag_re = re.compile(r"--project(?:=|\s+)([a-z0-9._-]+)", re.I)

    my_pid = os.getpid()
    my_ppid = os.getppid()
    for pid, ppid, line in (ps_fn or _list_local_processes)():
        if pid <= 1 or pid in (my_pid, my_ppid):
            continue
        prog = _process_program(line)
        if prog == "simq" and ppid == 1 and "board-mix-ci/repos/" in line and "@ci-" in line:
            # Reparented to PID 1: parent `board ci` died; not a live waiter, allow reap + kill.
            orphan_simq_pids.add(pid)
            continue
        if prog in ("cno", "simq", "git", "board") and "board-mix-ci/repos/" in line:
            for m in repo_re.finditer(line):
                proc_slugs.add(m.group(1))
                if prog == "simq":
                    simq_slugs.add(m.group(1))
        if prog in ("audio-route", "cloud-run", "board"):
            for m in ops_run_re.finditer(line):
                proc_slugs.add(m.group(1))
        if prog == "board" and " ci " in line:
            for m in proj_flag_re.finditer(line):
                proc_slugs.add(m.group(1))

    if include_simq:
        simq = shutil.which("simq") or str(Path("~/bin/simq").expanduser())
        if os.path.exists(simq):
            with contextlib.suppress(Exception):
                r = subprocess.run([simq, "ls", "--json"], capture_output=True, text=True, timeout=10)
                if r.returncode == 0 and r.stdout.strip():
                    data = json.loads(r.stdout)
                    for job in (data.get("jobs") or []):
                        if str(job.get("state") or "").lower() not in ("running", "waiting"):
                            continue
                        try:
                            jpid = int(job.get("pid") or 0)
                        except (TypeError, ValueError):
                            jpid = 0
                        if jpid and jpid in orphan_simq_pids:
                            continue
                        lbl = str(job.get("label") or "")
                        for m in repo_re.finditer(lbl):
                            simq_slugs.add(m.group(1))
                        for m in proj_flag_re.finditer(lbl):
                            simq_slugs.add(m.group(1))
    return simq_slugs, proc_slugs


def _list_local_processes() -> list[tuple[int, int, str]]:
    """Return [(pid, ppid, args), ...] for all local processes."""
    procs: list[tuple[int, int, str]] = []
    with contextlib.suppress(Exception):
        r_ps = subprocess.run(["ps", "-ax", "-o", "pid=,ppid=,args="], capture_output=True, text=True, timeout=5)
        if r_ps.returncode == 0:
            for line in r_ps.stdout.splitlines():
                parts = line.strip().split(None, 2)
                if len(parts) < 3:
                    continue
                try:
                    procs.append((int(parts[0]), int(parts[1]), parts[2]))
                except ValueError:
                    continue
    return procs


_INTERPRETER_RE = re.compile(r"(?:python[\d.]*|node|bash|zsh|sh)", re.I)


def _process_program(args: str) -> str:
    """Name of the program a `ps` args line runs, looking through an interpreter to its script."""
    tokens = args.split()
    program = os.path.basename(tokens[0]) if tokens else ""
    if _INTERPRETER_RE.fullmatch(program) and len(tokens) > 1 and not tokens[1].startswith("-"):
        program = os.path.basename(tokens[1])
    return program


def _kill_orphan_ci_processes(
    uids: set[str],
    *,
    ps_fn: Callable[[], list[tuple[int, int, str]]] | None = None,
    kill_fn: Callable[[int, int], None] | None = None,
) -> list[int]:
    """Terminate local cno/simq processes carrying any reaped/aborted CI run uid.

    Matches the program, never words in its arguments: an agent's prompt sits on its command line,
    and one that named an aborted run got the agent itself killed.
    """
    targets = {u.strip() for u in uids if u and u.strip()}
    if not targets:
        return []
    my_pid = os.getpid()
    my_ppid = os.getppid()
    matched: list[int] = []
    for pid, _ppid, args in (ps_fn or _list_local_processes)():
        if pid <= 1 or pid in (my_pid, my_ppid):
            continue
        if _process_program(args) not in ("cno", "simq"):
            continue
        if not any(u in args for u in targets):
            continue
        matched.append(pid)
    if not matched:
        return []

    killed: list[int] = []
    if kill_fn is not None:
        for pid in sorted(set(matched)):
            with contextlib.suppress(Exception):
                kill_fn(pid, signal.SIGTERM)
                killed.append(pid)
        return killed

    signalled: list[int] = []
    for pid in sorted(set(matched)):
        try:
            os.kill(pid, signal.SIGTERM)
            signalled.append(pid)
        except ProcessLookupError:
            continue
        except PermissionError:
            continue
    if not signalled:
        return []

    deadline = time.monotonic() + 0.5
    alive = list(signalled)
    while alive and time.monotonic() < deadline:
        still_alive: list[int] = []
        for pid in alive:
            try:
                os.kill(pid, 0)
                still_alive.append(pid)
            except ProcessLookupError:
                continue
            except PermissionError:
                continue
        alive = still_alive
        if alive:
            time.sleep(0.05)

    for pid in alive:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.kill(pid, signal.SIGKILL)
    return signalled


def _parse_iso_utc(ts: str) -> float | None:
    if not ts:
        return None
    try:
        return datetime.strptime(ts.strip(), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()
    except ValueError:
        return None


def start_run(conn: sqlite3.Connection, row: dict[str, Any], *, host: str = "") -> dict[str, Any] | None:
    """Insert a `running` row, or return the project's live run (on HOST when given) and insert nothing.

    One write lock covers the look and the insert: two schedulers waking in the same second sent every clip twice.
    """
    conn.commit()
    conn.execute("BEGIN IMMEDIATE")
    try:
        live = active_run_for_project(conn, row["project_slug"], host=host)
        if live is None:
            row = {"status": "running", "summary": "running...", "updated_at": row["started_at"], **row}
            conn.execute(f"INSERT INTO ci_runs ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})", tuple(row.values()))
        return live
    finally:
        conn.commit()


def run_driver(host: str) -> str:
    """The process that drives a run, as `host:pid`: its row is live only while that process is."""
    return f"{host}:{os.getpid()}"


def _driver_alive(driver: str) -> bool:
    try:
        os.kill(int(driver.rpartition(":")[2]), 0)
    except PermissionError:
        return True
    except (ValueError, OSError):
        return False
    return True


def cloud_run_bin() -> str | None:
    override = os.environ.get("BOARD_CLOUD_RUN_BIN", "").strip()
    if override and Path(override).is_file():
        return override
    repo_bin = Path.home() / "Projects/continuo-web/bin/cloud-run"
    if repo_bin.is_file():
        return str(repo_bin)
    return shutil.which("cloud-run")


def cancel_cloud_job(job_id: str) -> bool:
    """Cancel one cloud job; True once it no longer runs, so a caller that gets False tries again later."""
    cli = cloud_run_bin()
    if not cli:
        return False
    try:
        r = subprocess.run([cli, "cancel", job_id], capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.SubprocessError):
        return False
    return r.returncode == 0 or bool(re.search(r"HTTP (404|409)\b", r.stderr or ""))  # gone, or already ended


_CLOUD_JOB_QUEUED_RE = re.compile(r"^Queued (\S+) on project ")
_CLOUD_JOB_ENDED_RE = re.compile(r"^Job (\S+): (?:succeeded|failed|cancelled) \(", re.M)


def run_cloud_job(cmd: list[str], *, timeout: float, on_job: Callable[[str], None] | None = None) -> subprocess.CompletedProcess:
    """Run a command that queues a cloud job and waits for it, telling `on_job` the job's id as soon as it is known.

    The cloud keeps mixing when the waiter stops, so a wait that ends before its job does cancels the job.
    """
    out: list[str] = []
    err: list[str] = []
    job = ""

    def read_out() -> None:
        nonlocal job
        for line in proc.stdout:
            out.append(line)
            m = None if job else _CLOUD_JOB_QUEUED_RE.match(line)
            if m:
                job = m.group(1)
                if on_job:
                    on_job(job)

    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, start_new_session=True)
    readers = [threading.Thread(target=read_out, daemon=True),
               threading.Thread(target=lambda: err.extend(proc.stderr), daemon=True)]
    try:
        for t in readers:
            t.start()
        proc.wait(timeout=timeout)
    finally:
        if proc.poll() is None:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)
            proc.wait()
        for t in readers:
            t.join(timeout=10)
        if job and not _CLOUD_JOB_ENDED_RE.search("".join(out)):
            cancel_cloud_job(job)
    return subprocess.CompletedProcess(cmd, proc.returncode, "".join(out), "".join(err))


def cloud_job_ended(job_id: str) -> bool:
    """True only when the cloud itself says so: the cached list of running jobs lags behind it."""
    cli = cloud_run_bin()
    if not cli:
        return False
    with contextlib.suppress(OSError, subprocess.SubprocessError, ValueError, AttributeError):
        r = subprocess.run([cli, "status", job_id], capture_output=True, text=True, timeout=60)
        return r.returncode == 0 and json.loads(r.stdout).get("state") not in ("queued", "running")
    return False


def unowned_cloud_jobs(
    conn: sqlite3.Connection,
    jobs: list[dict[str, Any]],
    *,
    ps_fn: Callable[[], list[tuple[int, int, str]]] | None = None,
) -> list[dict[str, Any]]:
    """Cloud jobs that no live Mix CI run owns and no other command on this computer waits for."""
    jobs = [j for j in jobs if j.get("id") and j.get("project")]
    if not jobs:
        return []
    owned = {r[0] for r in conn.execute("SELECT cloud_job_id FROM ci_runs WHERE status = 'running' AND cloud_job_id != ''")}
    # A Mix CI waiter (it downloads to ops-runs) proves nothing: it outlives the run that started it.
    waiters = [a.split() for _pid, _ppid, a in (ps_fn or _list_local_processes)()
               if _process_program(a) in ("audio-route", "cloud-run") and "/ops-runs/" not in a]
    return [j for j in jobs if j["id"] not in owned
            and not any(j["id"] in w or j["project"] in w for w in waiters)
            and not cloud_job_ended(j["id"])]


def reap_orphan_running_runs(
    conn: sqlite3.Connection,
    *,
    local_host: str = "",
    max_age_sec: float = 2700.0,
    active_slugs_fn: Callable[[], tuple[set[str], set[str]]] | None = None,
    ps_fn: Callable[[], list[tuple[int, int, str]]] | None = None,
    kill_fn: Callable[[int, int], None] | None = None,
    now_ts: float | None = None,
) -> dict[str, Any]:
    """Mark `ci_runs` rows this host started (local or on ops) as `aborted` when orphaned or paused,
    end what aborted runs left behind (OS processes here, jobs in the cloud), and refresh project status."""
    ensure_ci_schema(conn)
    loc = (local_host or "").strip().lower()
    rows = conn.execute(
        "SELECT uid, project_slug, runner_host, driver, overrides_pause, started_at, updated_at FROM ci_runs WHERE status = 'running'"
    ).fetchall()
    reaped: list[str] = []
    affected_slugs: set[str] = set()

    if rows:
        simq_slugs, proc_slugs = (active_slugs_fn or _discover_live_ci_slugs)()
        live_any = simq_slugs | proc_slugs
        cur_ts = float(now_ts if now_ts is not None else time.time())
        ts_str = now_utc()

        for r in rows:
            uid = str(r["uid"])
            slug = str(r["project_slug"])
            r_host = str(r["runner_host"] or "").strip().lower()
            driver = str(r["driver"] or "")
            driver_host = driver.rpartition(":")[0].strip().lower()
            on_ops = r_host == "ops-cno-worker"
            if loc and r_host and r_host != loc and not on_ops:
                continue
            ref_iso = str(r["updated_at"] or r["started_at"] or "")
            ref_t = _parse_iso_utc(ref_iso)
            age_s = (cur_ts - ref_t) if ref_t is not None else (max_age_sec + 1.0)
            if driver and loc and driver_host and driver_host != loc:
                # Rows sync between computers: another one's process cannot be seen from here, only its long silence.
                is_dead = age_s > 6 * 3600
            elif driver:
                is_dead = not _driver_alive(driver) or age_s > max_age_sec
            elif on_ops:
                # _run_heartbeat refreshes updated_at every 300s; once >360s stale with no local waiter, the owner died.
                ops_stale_s = min(max_age_sec, 360.0)
                is_dead = slug not in live_any and age_s > ops_stale_s
            else:
                is_dead = (slug not in live_any) or (age_s > max_age_sec and slug not in simq_slugs)
            elsewhere = bool(driver and loc and driver_host and driver_host != loc)
            stop = "" if elsewhere else stop_reason(conn, slug, overrides_pause=str(r["overrides_pause"]))
            if not is_dead and not stop:
                continue
            conn.execute(
                """UPDATE ci_runs
                   SET status = 'aborted',
                       summary = ?,
                       finished_at = ?,
                       updated_at = ?
                   WHERE uid = ? AND status = 'running'""",
                (f"stopped, {stop}" if stop else "reaped orphaned running row after daemon restart", ts_str, ts_str, uid),
            )
            reaped.append(uid)
            affected_slugs.add(slug)

    refreshed: list[str] = []
    if affected_slugs:
        ts_str = now_utc()
        for slug in sorted(affected_slugs):
            latest = conn.execute(
                """SELECT uid, status, summary FROM ci_runs
                   WHERE project_slug = ? AND status IN ('pass', 'fail', 'error')
                   ORDER BY started_at DESC LIMIT 1""",
                (slug,),
            ).fetchone()
            if latest is None:
                latest = conn.execute(
                    """SELECT uid, status, summary FROM ci_runs
                       WHERE project_slug = ? AND status = 'skipped'
                       ORDER BY started_at DESC LIMIT 1""",
                    (slug,),
                ).fetchone()
            if latest:
                new_status = "fail" if str(latest["status"]) == "error" else str(latest["status"])
                conn.execute(
                    """UPDATE ci_projects
                       SET last_status = ?, last_run_uid = ?, last_summary = ?, updated_at = ?
                       WHERE slug = ? AND last_status = 'running'""",
                    (new_status, str(latest["uid"]), str(latest["summary"] or ""), ts_str, slug),
                )
            else:
                conn.execute(
                    """UPDATE ci_projects
                       SET last_status = 'never', last_run_uid = '', last_summary = '', updated_at = ?
                       WHERE slug = ? AND last_status = 'running'""",
                    (ts_str, slug),
                )
            refreshed.append(slug)

    if reaped:
        conn.commit()

    cancelled_jobs: list[str] = []
    for ar in conn.execute(
        "SELECT uid, driver, cloud_job_id FROM ci_runs WHERE status = 'aborted' AND cloud_job_id != ''"
    ).fetchall():
        driver_host = str(ar["driver"]).rpartition(":")[0].strip().lower()
        if loc and driver_host and driver_host != loc:
            continue
        if cancel_cloud_job(ar["cloud_job_id"]):
            conn.execute(
                "UPDATE ci_runs SET cloud_job_id = '', summary = summary || ?, updated_at = ? WHERE uid = ?",
                (f"; its cloud job {ar['cloud_job_id']} was cancelled", now_utc(), ar["uid"]),
            )
            conn.commit()
            cancelled_jobs.append(ar["cloud_job_id"])

    aborted_uids: set[str] = set(reaped)
    for ar in conn.execute(
        """SELECT uid, runner_host FROM ci_runs
           WHERE status = 'aborted'
           ORDER BY updated_at DESC LIMIT 50"""
    ).fetchall():
        r_host = str(ar["runner_host"] or "").strip().lower()
        if loc and r_host and r_host != loc:
            continue
        aborted_uids.add(str(ar["uid"]))

    killed_pids = _kill_orphan_ci_processes(aborted_uids, ps_fn=ps_fn, kill_fn=kill_fn)
    return {"reaped": reaped, "refreshed_projects": refreshed, "killed_pids": killed_pids, "cancelled_jobs": cancelled_jobs}


def summarize_run_profile(run: dict[str, Any]) -> dict[str, Any]:
    """Extract concise wall/queue/run/phase breakdown from a decoded ci_runs dict."""
    prof = run.get("profile") if isinstance(run.get("profile"), dict) else {}
    phases_raw = prof.get("phases") if isinstance(prof.get("phases"), dict) else {}
    queue_wait_s = float(run.get("queue_wait_s") or prof.get("queue_wait_s") or 0.0)
    run_s = float(run.get("run_s") or prof.get("run_s") or 0.0)
    total_wall_s = float(prof.get("total_wall_s") or (queue_wait_s + run_s) or 0.0)
    if run_s <= 0.0 and total_wall_s > 0.0:
        run_s = max(0.0, total_wall_s - queue_wait_s)

    phase_summary: dict[str, Any] = {}
    top_cno_phases: list[dict[str, Any]] = []
    counters: dict[str, int] = {}
    for pname in ("mix", "render", "check"):
        pdata = phases_raw.get(pname)
        if not isinstance(pdata, dict):
            continue
        p_entry: dict[str, Any] = {
            "wall_s": round(float(pdata.get("wall_s") or 0.0), 3),
            "queue_wait_s": round(float(pdata.get("queue_wait_s") or 0.0), 3),
            "run_s": round(float(pdata.get("run_s") if pdata.get("run_s") is not None else (pdata.get("wall_s") or 0.0)), 3),
            "rc": pdata.get("rc"),
        }
        cno_prof = pdata.get("cno")
        if isinstance(cno_prof, dict):
            if cno_prof.get("total_ms") is not None:
                p_entry["cno_total_ms"] = round(float(cno_prof["total_ms"]), 1)
            for ck, cv in (cno_prof.get("counters") or {}).items():
                if isinstance(cv, (int, float)):
                    counters[str(ck)] = counters.get(str(ck), 0) + int(cv)
            for ph in (cno_prof.get("phases") or []):
                if isinstance(ph, dict) and ph.get("name"):
                    top_cno_phases.append({
                        "step": pname,
                        "name": str(ph["name"]),
                        "self_ms": round(float(ph.get("self_ms") or ph.get("ms") or 0.0), 1),
                        "ms": round(float(ph.get("ms") or 0.0), 1),
                        "calls": int(ph.get("calls") or 1),
                    })
        phase_summary[pname] = p_entry

    top_cno_phases.sort(key=lambda x: x["self_ms"], reverse=True)
    return {
        "uid": run.get("uid", ""),
        "project_slug": run.get("project_slug", ""),
        "stage": run.get("stage", ""),
        "status": run.get("status", ""),
        "cno_sha": (run.get("cno_sha") or "")[:7],
        "started_at": run.get("started_at", ""),
        "total_wall_s": round(total_wall_s, 3),
        "queue_wait_s": round(queue_wait_s, 3),
        "run_s": round(run_s, 3),
        "phases": phase_summary,
        "top_cno_phases": top_cno_phases[:8],
        "counters": counters,
    }


_PROFILE_JSON_SUPPORT_CACHE: dict[tuple[str, int, int], bool] = {}


def _cno_supports_profile_json(cno_bin: str) -> bool:
    """Return True if cno_bin accepts the global --profile-json flag."""
    resolved = shutil.which(cno_bin) or cno_bin
    cache_key: tuple[str, int, int] | None = None
    try:
        rp = Path(resolved).resolve()
        st = rp.stat()
        cache_key = (str(rp), st.st_mtime_ns, st.st_size)
        if cache_key in _PROFILE_JSON_SUPPORT_CACHE:
            return _PROFILE_JSON_SUPPORT_CACHE[cache_key]
    except OSError:
        pass
    supported = False
    try:
        with tempfile.TemporaryDirectory(prefix="cno-prof-probe-") as td:
            r = subprocess.run(
                [cno_bin, "version", "--profile-json", str(Path(td) / "probe.json")],
                capture_output=True, text=True, timeout=10,
            )
            supported = r.returncode == 0
    except (OSError, subprocess.SubprocessError):
        supported = False
    if cache_key is not None:
        _PROFILE_JSON_SUPPORT_CACHE[cache_key] = supported
    return supported


def compute_run_cache_key(
    *,
    project_sha: str,
    media_sig: str,
    separator_sha: str,
    cno_sha: str,
    stage: str,
    sequence: str,
    region: str,
    from_s: float | None,
    to_s: float | None,
) -> str:
    raw = f"v1|{project_sha}|{media_sig}|{separator_sha}|{cno_sha}|{stage}|{sequence}|{region}|{from_s}|{to_s}"
    return hashlib.sha256(raw.encode()).hexdigest()[:24]


def compute_media_signature(media_dir: Path) -> str:
    """Fast deterministic signature over Media/ file names and sizes (no full-file hashing)."""
    if not media_dir.exists():
        return "no-media"
    entries: list[str] = []
    try:
        for p in sorted(media_dir.iterdir()):
            if p.name.startswith("."):
                continue
            with contextlib.suppress(OSError):
                st = p.stat()
                entries.append(f"{p.name}:{st.st_size}")
    except OSError:
        return "no-media"
    if not entries:
        return "empty-media"
    return hashlib.sha256("\n".join(entries).encode()).hexdigest()[:16]


def compute_metrics_delta(baseline: dict[str, Any] | None, current: dict[str, Any] | None) -> tuple[dict[str, float], bool, str]:
    """Compare numeric mix metrics against previous green baseline."""
    if not isinstance(baseline, dict) or not baseline or not isinstance(current, dict) or not current:
        return ({}, False, "")
    delta: dict[str, float] = {}
    notable_parts: list[str] = []
    for key, thresh in DIFF_THRESHOLDS.items():
        bval = baseline.get(key)
        cval = current.get(key)
        if isinstance(bval, (int, float)) and isinstance(cval, (int, float)):
            diff = round(float(cval) - float(bval), 2)
            delta[key] = diff
            if abs(diff) >= thresh:
                notable_parts.append(f"{key} {diff:+.2f}")
    return (delta, bool(notable_parts), ", ".join(notable_parts))


def get_continuo_head_info(continuo_dir: Path | None = None, *, fetch: bool = False) -> dict[str, Any]:
    cdir = continuo_dir or default_continuo_dir()
    info: dict[str, Any] = {
        "origin_sha": "",
        "origin_short": "",
        "installed_build": "",
        "installed_sha": "",
        "up_to_date": None,
        "separator_sha": "",
    }
    if cdir.is_dir():
        if fetch:
            with contextlib.suppress(Exception):
                subprocess.run(["git", "-C", str(cdir), "fetch", "origin", "--quiet"],
                               capture_output=True, timeout=15)
        for ref in ("origin/main", "HEAD"):
            r = subprocess.run(["git", "-C", str(cdir), "rev-parse", ref],
                               capture_output=True, text=True, timeout=10)
            if r.returncode == 0 and r.stdout.strip():
                info["origin_sha"] = r.stdout.strip()
                info["origin_short"] = info["origin_sha"][:7]
                break
        r_sep = subprocess.run(
            ["git", "-C", str(cdir), "log", "-n", "1", "--format=%h", "--",
             "core/separate.cpp", "core/mix_separate.cpp", "bin/cno-separate"],
            capture_output=True, text=True, timeout=10,
        )
        if r_sep.returncode == 0:
            info["separator_sha"] = r_sep.stdout.strip() or info["origin_short"]
    cno_bin = shutil.which("cno") or str(Path("~/bin/cno").expanduser())
    if os.path.exists(cno_bin):
        r_ver = subprocess.run([cno_bin, "version"], capture_output=True, text=True, timeout=10)
        if r_ver.returncode == 0:
            out = r_ver.stdout
            m_id = re.search(r'\b(?:id|cno_build):\s*"([^"]+)"', out)
            if m_id:
                info["installed_build"] = m_id.group(1).strip()
            m_sha = re.search(r'\bcommit:\s*"([^"]+)"', out)
            if m_sha:
                info["installed_sha"] = m_sha.group(1).strip()
            if not info["installed_build"] or not info["installed_sha"]:
                for ln in out.splitlines():
                    parts = ln.split(None, 1)
                    if len(parts) == 2:
                        k = parts[0].rstrip(":")
                        v = parts[1].strip().strip('"')
                        if k in ("id", "cno_build") and not info["installed_build"]:
                            info["installed_build"] = v
                        elif k == "commit" and not info["installed_sha"]:
                            info["installed_sha"] = v
    if info["origin_short"] and info["installed_sha"]:
        info["up_to_date"] = info["installed_sha"].startswith(info["origin_short"][:7]) or info["origin_short"].startswith(info["installed_sha"][:7])
    return info


def preflight_cno(continuo_dir: Path | None = None) -> dict[str, Any]:
    """Run lightweight pre-flight latest-cno check reusing audio-route when installed."""
    info = get_continuo_head_info(continuo_dir, fetch=False)
    if info["up_to_date"] is False:
        # The installed cno may be ahead of an origin/main this checkout has not fetched yet.
        info = get_continuo_head_info(continuo_dir, fetch=True)
    ar = shutil.which("audio-route") or str(Path("~/bin/audio-route").expanduser())
    if os.path.exists(ar):
        with contextlib.suppress(Exception):
            r = subprocess.run([ar, "ensure-cno", "--check-only", "--no-fetch", "--json"],
                               capture_output=True, text=True, timeout=8)
            if r.stdout.strip().startswith("{"):
                info["audio_route"] = json.loads(r.stdout)
    return info


def _remote_git_url(repo: str) -> str:
    """Resolve a CI project's `repo` field into a git remote URL (GitHub slug or local/full URL)."""
    raw = str(repo or "").strip()
    if not raw:
        return ""
    if raw.startswith(("http://", "https://", "ssh://", "file://", "git@", "/")):
        return raw
    if "/" in raw:
        return f"https://github.com/{raw}.git"
    return ""


def probe_remote_has_branch(repo: str, *, timeout: int = 12) -> dict[str, Any]:
    """Check via non-interactive `git ls-remote --heads` whether a remote repo exists and has a branch."""
    url = _remote_git_url(repo)
    if not url:
        return {"exists": False, "branch": "", "sha": "", "reason": "no_repo"}
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    try:
        r = subprocess.run(
            ["git", "ls-remote", "--heads", url],
            capture_output=True, text=True, env=env, timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return {"exists": False, "branch": "", "sha": "", "reason": "timeout"}
    except OSError as exc:
        return {"exists": False, "branch": "", "sha": "", "reason": str(exc)[:160]}
    if r.returncode != 0:
        err = (r.stderr or r.stdout or f"exit {r.returncode}").strip()[:160]
        return {"exists": False, "branch": "", "sha": "", "reason": err}
    heads: dict[str, str] = {}
    for ln in r.stdout.splitlines():
        parts = ln.strip().split()
        if len(parts) >= 2 and parts[1].startswith("refs/heads/"):
            heads[parts[1][len("refs/heads/"):]] = parts[0]
    if not heads:
        return {"exists": False, "branch": "", "sha": "", "reason": "empty_repo"}
    if "main" in heads:
        return {"exists": True, "branch": "main", "sha": heads["main"]}
    first_br = next(iter(heads))
    return {"exists": True, "branch": first_br, "sha": heads[first_br]}


def reconcile_pending_remotes(
    conn: sqlite3.Connection,
    *,
    cache_root: Path | None = None,
    min_interval_sec: float = 180.0,
    force: bool = False,
    dry_run: bool = False,
    probe_fn: Callable[[str], dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Probe `pending-remote` projects against GitHub and auto-promote any that now have a branch."""
    ensure_ci_schema(conn)
    rows = conn.execute(
        "SELECT slug, repo FROM ci_projects WHERE status = 'pending-remote' AND repo != '' ORDER BY slug"
    ).fetchall()
    if not rows:
        return []
    croot = cache_root or default_cache_root()
    stamp_path = croot / ".ci-pending-remote-probe.stamp"
    if not force and min_interval_sec > 0 and stamp_path.exists():
        with contextlib.suppress(OSError):
            if (time.time() - stamp_path.stat().st_mtime) < min_interval_sec:
                return []
    if not dry_run:
        with contextlib.suppress(OSError):
            croot.mkdir(parents=True, exist_ok=True)
            stamp_path.write_text(f"{now_utc()}\n")

    probe = probe_fn or probe_remote_has_branch
    promoted: list[dict[str, Any]] = []
    ts = now_utc()
    for row in rows:
        slug = str(row["slug"])
        repo = str(row["repo"])
        res = probe(repo)
        if not isinstance(res, dict) or not res.get("exists"):
            continue
        if not dry_run:
            conn.execute(
                "UPDATE ci_projects SET status = 'active', updated_at = ? WHERE slug = ? AND status = 'pending-remote'",
                (ts, slug),
            )
        promoted.append({
            "slug": slug,
            "repo": repo,
            "branch": str(res.get("branch") or ""),
            "sha": str(res.get("sha") or ""),
            "dry_run": dry_run,
        })
    if promoted and not dry_run:
        conn.commit()
    return promoted


def seed_projects(conn: sqlite3.Connection, *, overwrite: bool = False, projects: list[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
    """Seed all configured recording projects into `ci_projects` (idempotent unless overwrite=True)."""
    ensure_ci_schema(conn)
    ts = now_utc()
    seeded: list[dict[str, Any]] = []
    items = list(projects) if projects is not None else load_seed_projects()
    for p in items:
        existing = conn.execute("SELECT slug, status FROM ci_projects WHERE slug = ?", (p["slug"],)).fetchone()
        if existing and not overwrite:
            # Refresh static metadata without clobbering stage, last_status, baseline, or delivery history!
            # Auto-promote pending-remote -> active once a seeded project is pushed to GitHub;
            # never demote an already-active project back to pending-remote.
            cur_status = str(existing["status"])
            eff_status = "active" if (cur_status == "pending-remote" and p["status"] == "active") else cur_status
            conn.execute(
                """UPDATE ci_projects SET name=?, repo=?, project_file=?, local_dir=?,
                   status=CASE WHEN status='pending-remote' AND ?='active' THEN 'active' ELSE status END,
                   sequence=?, stage_a_region=?, stage_a_from_s=?, stage_a_to_s=?,
                   stage_b_region=?, stage_c_sequence=?, subsystems_json=?, mix_args_json=?,
                   deliver_set=CASE WHEN deliver_set='' THEN ? ELSE deliver_set END,
                   deliver_share=CASE WHEN deliver_share='' THEN ? ELSE deliver_share END,
                   deliver_only=CASE WHEN deliver_only='' THEN ? ELSE deliver_only END,
                   deliver_auto=CASE WHEN deliver_auto=0 AND ?=1 THEN 1 ELSE deliver_auto END,
                   updated_at=? WHERE slug=?""",
                (
                    p["name"], p["repo"], p["project_file"], p["local_dir"],
                    p["status"],
                    p["sequence"], p["stage_a_region"], p["stage_a_from_s"], p["stage_a_to_s"],
                    p["stage_b_region"], p["stage_c_sequence"],
                    json.dumps(p["subsystems"]), json.dumps(p["mix_args"]),
                    str(p.get("deliver_set") or ""), str(p.get("deliver_share") or ""),
                    str(p.get("deliver_only") or "continuo"), int(bool(p.get("deliver_auto"))),
                    ts, p["slug"],
                ),
            )
            seeded.append({"slug": p["slug"], "action": "updated", "status": eff_status})
        else:
            conn.execute(
                """INSERT INTO ci_projects (
                    slug, name, repo, project_file, local_dir, status, stage, sequence,
                    stage_a_region, stage_a_from_s, stage_a_to_s, stage_b_region, stage_c_sequence,
                    subsystems_json, mix_args_json, deliver_set, deliver_share, deliver_only,
                    deliver_auto, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(slug) DO UPDATE SET
                    name=excluded.name, repo=excluded.repo, project_file=excluded.project_file,
                    local_dir=excluded.local_dir, status=excluded.status, stage=excluded.stage,
                    sequence=excluded.sequence, stage_a_region=excluded.stage_a_region,
                    stage_a_from_s=excluded.stage_a_from_s, stage_a_to_s=excluded.stage_a_to_s,
                    stage_b_region=excluded.stage_b_region, stage_c_sequence=excluded.stage_c_sequence,
                    subsystems_json=excluded.subsystems_json, mix_args_json=excluded.mix_args_json,
                    deliver_set=excluded.deliver_set, deliver_share=excluded.deliver_share,
                    deliver_only=excluded.deliver_only, deliver_auto=excluded.deliver_auto,
                    updated_at=excluded.updated_at""",
                (
                    p["slug"], p["name"], p["repo"], p["project_file"], p["local_dir"],
                    p["status"], p["stage"], p["sequence"], p["stage_a_region"],
                    p["stage_a_from_s"], p["stage_a_to_s"], p["stage_b_region"], p["stage_c_sequence"],
                    json.dumps(p["subsystems"]), json.dumps(p["mix_args"]),
                    str(p.get("deliver_set") or ""), str(p.get("deliver_share") or ""),
                    str(p.get("deliver_only") or "continuo"), int(bool(p.get("deliver_auto"))),
                    ts,
                ),
            )
            seeded.append({"slug": p["slug"], "action": "inserted", "status": p["status"]})
    conn.commit()
    return seeded


def register_project(conn: sqlite3.Connection, spec: dict[str, Any]) -> dict[str, Any]:
    """Register or update a single CI project (omitted/None fields preserve existing values)."""
    ensure_ci_schema(conn)
    slug = str(spec.get("slug") or "").strip().lower()
    if not slug:
        raise ValueError("project slug required")
    existing = get_project(conn, slug)
    merged: dict[str, Any] = dict(existing) if existing else {}
    for k, v in spec.items():
        if v is not None:
            merged[k] = v
    stage = str(merged.get("stage") or "a").strip().lower()
    if stage not in STAGE_ORDER:
        raise ValueError(f"stage must be one of {STAGE_ORDER}")
    status = str(merged.get("status") or "active").strip().lower()
    if status not in ("active", "pending-remote", "paused"):
        raise ValueError("status must be active, pending-remote, or paused")
    ts = now_utc()
    subsystems = merged.get("subsystems")
    if subsystems is None:
        subsystems = ["mix"]
    elif isinstance(subsystems, str):
        subsystems = [s.strip() for s in subsystems.split(",") if s.strip()]
    mix_args = merged.get("mix_args") or []
    node_selector = node_caps.project_requirements(merged)
    node_selector_json = json.dumps(node_selector) if (node_selector["plugins"] or node_selector["labels"]) else "{}"
    approved_post_id = int(merged.get("approved_post_id") or 0)
    approved_at = str(merged.get("approved_at") or "")
    if spec.get("approved_post_id") is not None:
        approved_post_id = int(spec["approved_post_id"] or 0)
        if approved_post_id > 0:
            prow = conn.execute(
                "SELECT id, author FROM posts WHERE id = ?", (approved_post_id,)
            ).fetchone()
            if not prow or str(prow["author"] or "") != USER:
                raise ValueError(f"approved_post_id {approved_post_id} must reference a post authored by {USER}")
            if not approved_at:
                approved_at = ts
    conn.execute(
        """INSERT INTO ci_projects (
            slug, name, repo, project_file, local_dir, status, stage, sequence,
            stage_a_region, stage_a_from_s, stage_a_to_s, stage_b_region, stage_c_sequence,
            subsystems_json, mix_args_json, deliver_set, deliver_share, deliver_only,
            deliver_auto, approved_at, approved_post_id, node_selector_json, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(slug) DO UPDATE SET
            name=excluded.name, repo=excluded.repo, project_file=excluded.project_file,
            local_dir=excluded.local_dir, status=excluded.status, stage=excluded.stage,
            sequence=excluded.sequence, stage_a_region=excluded.stage_a_region,
            stage_a_from_s=excluded.stage_a_from_s, stage_a_to_s=excluded.stage_a_to_s,
            stage_b_region=excluded.stage_b_region, stage_c_sequence=excluded.stage_c_sequence,
            subsystems_json=excluded.subsystems_json, mix_args_json=excluded.mix_args_json,
            deliver_set=excluded.deliver_set, deliver_share=excluded.deliver_share,
            deliver_only=excluded.deliver_only, deliver_auto=excluded.deliver_auto,
            approved_at=excluded.approved_at, approved_post_id=excluded.approved_post_id,
            node_selector_json=excluded.node_selector_json,
            updated_at=excluded.updated_at""",
        (
            slug, str(merged.get("name") or slug), str(merged.get("repo") or ""),
            str(merged.get("project_file") or ""), str(merged.get("local_dir") or ""),
            status, stage, str(merged.get("sequence") or ""),
            str(merged.get("stage_a_region") or ""),
            merged.get("stage_a_from_s"), merged.get("stage_a_to_s"),
            str(merged.get("stage_b_region") or ""), str(merged.get("stage_c_sequence") or ""),
            json.dumps(subsystems), json.dumps(mix_args),
            str(merged.get("deliver_set") or ""), str(merged.get("deliver_share") or ""),
            str(merged.get("deliver_only") or "continuo"), int(bool(merged.get("deliver_auto"))),
            approved_at, approved_post_id, node_selector_json, ts,
        ),
    )
    conn.commit()
    return get_project(conn, slug) or {"slug": slug}


def _decode_project_row(r: sqlite3.Row) -> dict[str, Any]:
    d = dict(r)
    for k, target, default in (
        ("subsystems_json", "subsystems", []),
        ("mix_args_json", "mix_args", []),
        ("baseline_metrics_json", "baseline_metrics", {}),
        ("node_selector_json", "node_selector", {}),
    ):
        try:
            d[target] = json.loads(d.get(k) or json.dumps(default))
        except ValueError:
            d[target] = default
    d["deliver_auto"] = bool(d.get("deliver_auto"))
    return d


def _decode_run_row(r: sqlite3.Row) -> dict[str, Any]:
    d = dict(r)
    for k, target, default in (
        ("changed_subsystems_json", "changed_subsystems", []),
        ("metrics_json", "metrics", {}),
        ("delta_json", "delta", {}),
        ("profile_json", "profile", {}),
    ):
        try:
            d[target] = json.loads(d.get(k) or json.dumps(default))
        except ValueError:
            d[target] = default
    d["cache_hit"] = bool(d.get("cache_hit"))
    d["diff_notable"] = bool(d.get("diff_notable"))
    d["delivered"] = bool(d.get("delivered"))
    return d


def get_project(conn: sqlite3.Connection, slug: str) -> dict[str, Any] | None:
    row = conn.execute("SELECT * FROM ci_projects WHERE slug = ?", (slug,)).fetchone()
    return _decode_project_row(row) if row else None


def list_projects(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    ensure_ci_schema(conn)
    rows = conn.execute(
        """SELECT * FROM ci_projects
           ORDER BY CASE status WHEN 'active' THEN 0 WHEN 'pending-remote' THEN 1 ELSE 2 END, name"""
    ).fetchall()
    return [_decode_project_row(r) for r in rows]


def list_runs(conn: sqlite3.Connection, *, project_slug: str = "", limit: int = 30) -> list[dict[str, Any]]:
    ensure_ci_schema(conn)
    if project_slug:
        rows = conn.execute(
            "SELECT * FROM ci_runs WHERE project_slug = ? ORDER BY started_at DESC LIMIT ?",
            (project_slug, limit),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM ci_runs ORDER BY started_at DESC LIMIT ?",
            (limit,),
        ).fetchall()
    return [_decode_run_row(r) for r in rows]


def get_run_assertions(conn: sqlite3.Connection, run_uid: str) -> list[dict[str, Any]]:
    ensure_ci_schema(conn)
    rows = conn.execute(
        "SELECT * FROM ci_stage_results WHERE run_uid = ? ORDER BY ok ASC, assertion_id ASC",
        (run_uid,),
    ).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["ok"] = bool(d.get("ok"))
        out.append(d)
    return out


def promote_project(
    conn: sqlite3.Connection,
    slug: str,
    to_stage: str,
    *,
    force: bool = False,
    approved_post_id: int | None = None,
) -> dict[str, Any]:
    """Explicitly promote a project from a -> b or b -> c (requires green current stage unless force)."""
    ensure_ci_schema(conn)
    to_stage = to_stage.strip().lower()
    if to_stage not in ("b", "c"):
        raise ValueError("promote target must be 'b' or 'c'")
    proj = get_project(conn, slug)
    if not proj:
        raise KeyError(f"unknown CI project '{slug}'")
    if proj["status"] == "pending-remote" and not force:
        raise ValueError(f"project '{slug}' is pending-remote; push to GitHub before promoting")
    cur_stage = proj["stage"]
    cur_idx = STAGE_ORDER.index(cur_stage) if cur_stage in STAGE_ORDER else 0
    tgt_idx = STAGE_ORDER.index(to_stage)
    if tgt_idx != cur_idx + 1 and not force:
        raise ValueError(f"cannot promote '{slug}' directly from stage '{cur_stage}' to '{to_stage}' (promote one stage at a time, or pass --force)")
    if proj["last_status"] != "pass" and not force:
        raise ValueError(f"stage '{cur_stage}' on '{slug}' is '{proj['last_status']}', not green 'pass' (pass --force to override)")
    ts = now_utc()
    if approved_post_id is not None and int(approved_post_id) > 0:
        pid = int(approved_post_id)
        prow = conn.execute("SELECT id, author FROM posts WHERE id = ?", (pid,)).fetchone()
        if not prow or str(prow["author"] or "") != USER:
            raise ValueError(f"approved_post_id {pid} must reference a post authored by {USER}")
        conn.execute(
            "UPDATE ci_projects SET stage = ?, approved_post_id = ?, approved_at = CASE WHEN approved_at = '' THEN ? ELSE approved_at END, updated_at = ? WHERE slug = ?",
            (to_stage, pid, ts, ts, slug),
        )
    else:
        conn.execute(
            "UPDATE ci_projects SET stage = ?, updated_at = ? WHERE slug = ?",
            (to_stage, ts, slug),
        )
    conn.commit()
    return get_project(conn, slug) or proj


def record_project_approval(
    conn: sqlite3.Connection,
    slug: str,
    *,
    run_uid: str = "",
    stage: str = "",
    cno_sha: str = "",
    auto_promote: bool = True,
    deliver_fn: Callable[..., dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Record Ben's approval on a Mix CI project and auto-promote a->b / b->c (or trigger Stage c deliver_auto)."""
    ensure_ci_schema(conn)
    proj = get_project(conn, slug)
    if not proj:
        raise KeyError(f"unknown CI project '{slug}'")
    eff_run_uid = (run_uid or proj.get("last_run_uid") or "").strip()
    eff_stage = (stage or proj.get("stage") or "a").strip().lower()
    eff_cno_sha = (cno_sha or proj.get("last_cno_sha") or "").strip()
    ts = now_utc()
    conn.execute(
        """UPDATE ci_projects SET
            approved_run_uid = ?, approved_stage = ?, approved_cno_sha = ?, approved_at = ?, updated_at = ?
           WHERE slug = ?""",
        (eff_run_uid, eff_stage, eff_cno_sha, ts, ts, slug),
    )
    conn.commit()
    promoted_to = ""
    delivered_res: dict[str, Any] | None = None
    # A run-level [Sounds good] approves the project's primary sentinel (recording its audio
    # signature); the project then goes straight to stage c once every sentinel is approved (#309).
    sentinel_rows = list_mix_sentinels(conn, slug)
    if sentinel_rows:
        pkey = normalize_mix_key(proj.get("sequence") or "Mix")
        target = next((r for r in sentinel_rows if r["mix_key"] == pkey), sentinel_rows[0] if len(sentinel_rows) == 1 else None)
        if target is not None and not target.get("approved_at"):
            with contextlib.suppress(Exception):
                set_sentinel_approval(conn, slug, target["mix_key"], approved=True)
        proj = get_project(conn, slug) or proj
        if auto_promote:
            promoted_to = promote_if_sentinels_approved(conn, slug)
            proj = get_project(conn, slug) or proj
    if auto_promote and not sentinel_rows and proj.get("status") == "active" and proj.get("last_status") == "pass":
        cur_stage = str(proj.get("stage") or "a").strip().lower()
        if cur_stage == "a":
            promote_project(conn, slug, "b")
            promoted_to = "b"
        elif cur_stage == "b":
            promote_project(conn, slug, "c")
            promoted_to = "c"
    if auto_promote and not promoted_to and proj.get("status") == "active" and proj.get("last_status") == "pass":
        if str(proj.get("stage") or "") == "c" and proj.get("deliver_auto") and (proj.get("deliver_set") or "").strip():
            fn = deliver_fn or deliver_project_ci
            delivered_res = fn(conn, slug, run_uid=eff_run_uid)
    return {
        "ok": True,
        "slug": slug,
        "approved_run_uid": eff_run_uid,
        "approved_stage": eff_stage,
        "approved_cno_sha": eff_cno_sha,
        "approved_at": ts,
        "promoted_to": promoted_to,
        "delivered": delivered_res,
    }


def _find_local_media_dir(local_dir: Path | None) -> Path | None:
    """Locate a project's local Media/ directory (in local_dir, a sibling git worktree, or ~/Documents/Music/Recordings)."""
    if not local_dir:
        return None
    if local_dir.is_dir():
        direct = local_dir / "Media"
        if direct.exists() and (direct.is_dir() or direct.is_symlink()):
            return direct.resolve()
        if (local_dir / ".git").exists():
            with contextlib.suppress(Exception):
                r = subprocess.run(
                    ["git", "-C", str(local_dir), "worktree", "list", "--porcelain"],
                    capture_output=True, text=True, timeout=10,
                )
                if r.returncode == 0:
                    for ln in r.stdout.splitlines():
                        if ln.startswith("worktree "):
                            wt = Path(ln[len("worktree "):].strip())
                            cand = wt / "Media"
                            if cand.exists() and (cand.is_dir() or cand.is_symlink()):
                                return cand.resolve()
    # Fallback: ~/Documents/Music/Recordings/<name>/Media
    rec_fallback = Path("~/Documents/Music/Recordings").expanduser() / local_dir.name / "Media"
    if rec_fallback.exists() and (rec_fallback.is_dir() or rec_fallback.is_symlink()):
        return rec_fallback.resolve()
    return None


def _symlink_if_missing(src: Path, dst: Path) -> None:
    if dst.is_symlink():
        if dst.resolve() != src:
            dst.unlink()
            dst.symlink_to(src)
    elif not dst.exists():
        dst.symlink_to(src)


def run_checkout_dir(cache_root: Path, slug: str, run_uid: str) -> Path:
    """One run's own checkout; `@` ends the slug wherever a process line is searched for `repos/<slug>`."""
    return cache_root / "repos" / f"{slug}@{run_uid}"


@contextlib.contextmanager
def _clone_lock(cache_root: Path, slug: str):
    (cache_root / "repos").mkdir(parents=True, exist_ok=True)
    with open(cache_root / "repos" / f".{slug}.lock", "a") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        yield


def _remove_run_checkout(cache_root: Path, slug: str, checkout: Path) -> None:
    subprocess.run(["git", "-C", str(cache_root / "repos" / slug), "worktree", "remove", "--force", str(checkout)],
                   capture_output=True, timeout=60)
    if checkout.exists():
        shutil.rmtree(checkout, ignore_errors=True)


def prune_run_checkouts(conn: sqlite3.Connection, slug: str, cache_root: Path, *, keep: int = 2) -> list[str]:
    """Drop old runs' checkouts, never one still running nor the project's latest, which `board ci deliver` sends."""
    kept = {str(r[0]) for r in conn.execute(
        """SELECT uid FROM ci_runs WHERE project_slug = ? AND status = 'running'
           UNION SELECT last_run_uid FROM ci_projects WHERE slug = ?""", (slug, slug))}
    found = sorted((cache_root / "repos").glob(f"{slug}@*"), key=lambda p: p.stat().st_mtime, reverse=True)
    pruned = [p for p in found[keep:] if p.name.partition("@")[2] not in kept]
    for p in pruned:
        _remove_run_checkout(cache_root, slug, p)
    return [p.name for p in pruned]


def prepare_isolated_project(proj: dict[str, Any], cache_root: Path, run_uid: str = "") -> tuple[Path | None, str, str, str]:
    """Check out `origin/main` away from active worker trees; with RUN_UID, into that run's own checkout.

    Anything that writes to the project passes RUN_UID: the clone without one is reset by every call.
    Returns (project_file_path, project_sha, media_sig, note).
    """
    with _clone_lock(cache_root, proj["slug"]):
        return _prepare_isolated_project(proj, cache_root, run_uid)


def _prepare_isolated_project(proj: dict[str, Any], cache_root: Path, run_uid: str) -> tuple[Path | None, str, str, str]:
    slug = proj["slug"]
    repo = proj["repo"]
    proj_file = proj["project_file"]
    local_dir = Path(proj["local_dir"]).expanduser() if proj["local_dir"] else None

    work_dir = cache_root / "repos" / slug
    work_dir.parent.mkdir(parents=True, exist_ok=True)
    proj_sha = ""

    # Prefer isolated clone/reset from GitHub origin/main (or local bare/git remote if offline)
    gh_url = _remote_git_url(repo)
    if gh_url:
        if not (work_dir / ".git").exists():
            # Clone from local git repo if it has origin, else directly from GitHub
            src = str(local_dir) if (local_dir and (local_dir / ".git").exists()) else gh_url
            try:
                r = subprocess.run(["git", "clone", "--depth", "1", src, str(work_dir)],
                                   capture_output=True, text=True, timeout=120)
                if r.returncode != 0 and src != gh_url:
                    r = subprocess.run(["git", "clone", "--depth", "1", gh_url, str(work_dir)],
                                       capture_output=True, text=True, timeout=120)
            except subprocess.TimeoutExpired:
                return (None, "", "no-media", "git clone timed out after 120s (transient network/github)")
            if r.returncode != 0:
                return (None, "", "no-media", f"git clone failed: {r.stderr.strip()[:160]}")
            if src != gh_url:
                subprocess.run(["git", "-C", str(work_dir), "remote", "set-url", "origin", gh_url],
                               capture_output=True, timeout=10)
        # Reset isolated CI workdir cleanly to origin/main (never touches user's checkout).
        # Retry once on transient network/GitHub timeouts so parallel CI fetches don't false-fail.
        fetch_ok = False
        last_fetch_err = ""
        for _attempt in range(2):
            try:
                r_fetch = subprocess.run(
                    ["git", "-C", str(work_dir), "fetch", "origin", "main", "--depth", "1", "--quiet"],
                    capture_output=True, text=True, timeout=90,
                )
                if r_fetch.returncode == 0:
                    fetch_ok = True
                    break
                last_fetch_err = (r_fetch.stderr or r_fetch.stdout or f"exit {r_fetch.returncode}").strip()[:160]
            except subprocess.TimeoutExpired:
                last_fetch_err = "timed out after 90s"
        if not fetch_ok:
            return (None, "", "no-media", f"git fetch failed ({last_fetch_err})")
        r_rst = subprocess.run(["git", "-C", str(work_dir), "reset", "--hard", "FETCH_HEAD"],
                               capture_output=True, text=True, timeout=15)
        if r_rst.returncode != 0:
            subprocess.run(["git", "-C", str(work_dir), "reset", "--hard", "HEAD"],
                           capture_output=True, timeout=15)
        r_sha = subprocess.run(["git", "-C", str(work_dir), "rev-parse", "--short=12", "HEAD"],
                               capture_output=True, text=True, timeout=10)
        proj_sha = r_sha.stdout.strip()
        if run_uid:
            clone, work_dir = work_dir, run_checkout_dir(cache_root, slug, run_uid)
            if not work_dir.exists():
                r_wt = subprocess.run(["git", "-C", str(clone), "worktree", "add", "--detach", "--force", str(work_dir), "HEAD"],
                                      capture_output=True, text=True, timeout=120)
                if r_wt.returncode != 0:
                    return (None, "", "no-media", f"git worktree add failed: {r_wt.stderr.strip()[-160:]}")
    elif local_dir and local_dir.is_dir():
        if run_uid:
            work_dir = run_checkout_dir(cache_root, slug, run_uid)
        work_dir.mkdir(parents=True, exist_ok=True)
        src_cno = local_dir / proj_file
        if src_cno.is_file():
            shutil.copy2(src_cno, work_dir / proj_file)
            proj_sha = hashlib.sha256(src_cno.read_bytes()).hexdigest()[:12]

    # Symlink local Media/, non-tracked asset dirs (IR/, Prints/, Rooms/, etc.),
    # and root-level audio files read-only into isolated workdir (and beside nested project files).
    proj_sub = Path(proj_file).parent if proj_file and Path(proj_file).parent != Path(".") else None
    sub_work_dir = (work_dir / proj_sub) if proj_sub else None
    media_sig = "no-media"
    target_media = work_dir / "Media"
    src_media = _find_local_media_dir(local_dir)
    if src_media is None and repo and "/" in repo and not repo.startswith(("/", "http://", "https://", "ssh://", "file://", "git@")):
        alt_local = Path("~/Projects").expanduser() / repo.split("/", 1)[1]
        if alt_local.is_dir():
            src_media = _find_local_media_dir(alt_local)
            if src_media is not None and (local_dir is None or not local_dir.is_dir()):
                local_dir = alt_local
    if src_media is not None:
        _symlink_if_missing(src_media, target_media)
        media_sig = compute_media_signature(src_media)
    elif target_media.exists():
        media_sig = compute_media_signature(target_media)

    if sub_work_dir is not None and sub_work_dir.is_dir():
        sub_local_media = _find_local_media_dir(local_dir / proj_sub) if (local_dir and (local_dir / proj_sub).is_dir()) else None
        chosen_sub_media = sub_local_media or src_media
        if chosen_sub_media is not None:
            _symlink_if_missing(chosen_sub_media, sub_work_dir / "Media")
            if media_sig in ("no-media", "empty-media"):
                media_sig = compute_media_signature(chosen_sub_media)

    if local_dir and local_dir.is_dir():
        for extra in ("IR", "Prints", "Rooms", "Video", "cedar_roundtrip", "Takes WAV", "Audio Files"):
            src_extra = local_dir / extra
            if src_extra.exists() and (src_extra.is_dir() or src_extra.is_symlink()):
                _symlink_if_missing(src_extra.resolve(), work_dir / extra)
                if sub_work_dir is not None and sub_work_dir.is_dir():
                    _symlink_if_missing(src_extra.resolve(), sub_work_dir / extra)
        root_audio = [
            p for p in sorted(local_dir.iterdir())
            if p.is_file() and p.suffix.lower() in (".wav", ".aif", ".aiff", ".flac", ".caf")
        ]
        if root_audio:
            entries = []
            for p in root_audio:
                _symlink_if_missing(p.resolve(), work_dir / p.name)
                if sub_work_dir is not None and sub_work_dir.is_dir():
                    _symlink_if_missing(p.resolve(), sub_work_dir / p.name)
                with contextlib.suppress(OSError):
                    entries.append(f"{p.name}:{p.stat().st_size}")
            if entries and media_sig in ("no-media", "empty-media"):
                media_sig = hashlib.sha256("\n".join(entries).encode()).hexdigest()[:16]

    if proj_file:
        cand = work_dir / proj_file
        if cand.is_file():
            return (cand, proj_sha, media_sig, "")
        # Handle .arc <-> .cno upgrades by exact stem before falling back to globs
        stem_path = Path(proj_file)
        alt_ext = ".cno" if stem_path.suffix.lower() == ".arc" else (".arc" if stem_path.suffix.lower() == ".cno" else "")
        if alt_ext:
            alt_cand = work_dir / stem_path.with_suffix(alt_ext)
            if alt_cand.is_file():
                return (alt_cand, proj_sha, media_sig, "")
    # Fallback: find first .cno/.arc in work_dir
    for pat in ("*.cno", "*.arc"):
        hits = sorted(work_dir.glob(pat))
        if hits:
            return (hits[0], proj_sha, media_sig, "")
    return (None, proj_sha, media_sig, f"project file '{proj_file}' not found in {work_dir}")


def _parse_json_stdout(text: str) -> dict[str, Any]:
    s = text.strip()
    if not s:
        return {}
    if s.startswith("{"):
        with contextlib.suppress(ValueError):
            return json.loads(s)
    # Sometimes warnings precede JSON on stdout; locate last top-level object
    idx = s.rfind("\n{")
    if idx != -1:
        with contextlib.suppress(ValueError):
            return json.loads(s[idx + 1:])
    return {}


def _infer_single_region_stage_c(proj_path: Path | None, seq_name: str) -> str:
    """When a Stage C sequence defines exactly one region (e.g. a single piece inside
    a multi-hour concert timeline), return that region so cno mix/check scope to it
    rather than processing hours of unregioned raw recording."""
    if not proj_path or not proj_path.is_file() or not (seq_name or "").strip():
        return ""
    with contextlib.suppress(Exception):
        c = sqlite3.connect(f"file:{proj_path}?mode=ro", uri=True, timeout=5)
        try:
            row = c.execute("SELECT id FROM sequence WHERE name = ? LIMIT 1", (seq_name.strip(),)).fetchone()
            if not row:
                return ""
            regs = [
                str(r[0]).strip()
                for r in c.execute(
                    "SELECT name FROM region WHERE sequence_id = ? AND TRIM(COALESCE(name, '')) != '' ORDER BY ord ASC, start ASC",
                    (row[0],),
                ).fetchall()
                if str(r[0] or "").strip()
            ]
            if len(regs) == 1:
                return regs[0]
        finally:
            c.close()
    return ""


# Whole-album Stage C mixes can run several hours; never abort a healthy album at 3h (#309, #8362).
STAGE_C_TIMEOUT_S = 600 * 60


def _stage_phase_timeout(stage: str, phase: str) -> int:
    """Active run-time budget (seconds) per Mix CI stage and phase."""
    s = (stage or "a").strip().lower()
    if s == "c":
        return STAGE_C_TIMEOUT_S
    if phase == "mix":
        return 1800
    if phase == "check":
        return 600 if s == "b" else 300
    if phase == "deliver":
        return 2400
    return 600


def measured_ram_gb(conn: sqlite3.Connection, slug: str, stage: str, phase: str) -> float | None:
    """The most memory PHASE has used at STAGE: this project's own peak, else the largest of any project's,
    else None (simq's default, which holds anything under 4 GB)."""
    own = other = 0.0
    for r in conn.execute("SELECT project_slug, profile_json FROM ci_runs WHERE stage = ? AND profile_json LIKE '%peak_rss_mb%'", (stage,)):
        try:
            ph = json.loads(r["profile_json"])["phases"][phase]
        except (ValueError, KeyError, TypeError):
            continue
        parts = [ph, *(ph.get("by_sequence") or {}).values()]
        gb = max(float((p.get("cno") or {}).get("peak_rss_mb") or 0.0) for p in parts) / 1024
        if r["project_slug"] == slug:
            own = max(own, gb)
        else:
            other = max(other, gb)
    gb = round(own or other, 1)
    return gb if gb >= 4 else None


def _simq_ram_args(ram_gb: float | None) -> list[str]:
    """The reservation is a forecast; the wall is this machine's, or an album that outgrew its last run is killed
    hours in, records no new peak, and is killed again at the same place."""
    wall = 0.65 * os.sysconf("SC_PHYS_PAGES") * os.sysconf("SC_PAGE_SIZE") / 1024 ** 3
    return [*(["--ram", f"{ram_gb:g}"] if ram_gb else []), "--max-ram", f"{max(wall, ram_gb or 0):.0f}"]


SIMQ_REQUEUES = 3


def _run_cmd(cmd: list[str], *, env: dict[str, str] | None = None, timeout: int = 600,
             use_simq: bool = False, heavy: bool = True,
             timing_out: dict[str, float] | None = None, cwd: Path | None = None,
             ram_gb: float | None = None, stopped: Callable[[], bool] = lambda: False) -> subprocess.CompletedProcess:
    """Run CMD, through simq when asked, reserving RAM_GB; it is not queued again once STOPPED. CWD is the checkout it works in: simq runs one job per checkout,
    so jobs for different projects started from one folder would wait for each other."""
    full_cmd = list(cmd)
    eff_env = env if env is not None else os.environ
    wall_timeout: int | None = timeout
    stamp_path: Path | None = None
    using_simq = False
    if use_simq and not eff_env.get("SIMQ_JOB") and eff_env.get("SIMQ") != "off":
        simq = shutil.which("simq") or str(Path("~/bin/simq").expanduser())
        if os.path.exists(simq):
            using_simq = True
            # Pass active run-time timeout to simq so queue wait time never kills a valid job.
            simq_min = max(1, (timeout + 59) // 60)
            label = " ".join(cmd[:8])[:160]
            fd, tmp_stamp = tempfile.mkstemp(prefix="board-ci-start-", suffix=".ts")
            os.close(fd)
            stamp_path = Path(tmp_stamp)
            wrapper = (
                "import os, sys, time; "
                "open(sys.argv[1], 'w').write(f'{time.time():.6f}'); "
                "os.execvp(sys.argv[2], sys.argv[2:])"
            )
            inner_cmd = [sys.executable, "-c", wrapper, str(stamp_path), *full_cmd]
            full_cmd = [
                simq, "run", "--label", label, "--timeout", str(simq_min),
                *(["--priority", prio] if (prio := eff_env.get("BOARD_CI_PRIORITY", "")) else []),
                # Mix CI picks the runner itself: an offloaded mix would leave the local clone unmixed.
                "--no-auto-offload",
                *_simq_ram_args(ram_gb),
                *(["--heavy"] if heavy else []), "--", *inner_cmd,
            ]
            # cno freshness was gated before the run; a push to continuo hours later must not refuse check/deliver.
            eff_env = {**eff_env, "SIMQ_SKIP_CNO_CHECK": "1"}
            wall_timeout = None   # simq stops it --timeout minutes after it starts; the wait in line has no limit
    t_enqueue = time.time()
    try:
        for _ in range(SIMQ_REQUEUES + 1):
            res = subprocess.run(full_cmd, capture_output=True, text=True, env=eff_env, timeout=wall_timeout, cwd=cwd)
            if res.returncode >= 0 or stamp_path is None or stamp_path.stat().st_size or stopped():
                break
            res.stderr = f"simq was killed (signal {-res.returncode}) before this job started\n{res.stderr}"
    except subprocess.TimeoutExpired as exc:
        out = exc.stdout.decode("utf-8", "replace") if isinstance(exc.stdout, bytes) else (exc.stdout or "")
        err = exc.stderr.decode("utf-8", "replace") if isinstance(exc.stderr, bytes) else (exc.stderr or "")
        msg = f"command timed out after {wall_timeout}s: {' '.join(cmd[:4])}"
        res = subprocess.CompletedProcess(full_cmd, 124, out, (err + "\n" + msg).strip())
    finally:
        t_end = time.time()
        if timing_out is not None:
            total_s = max(0.0, t_end - t_enqueue)
            queue_wait_s = 0.0
            run_s = total_s
            if using_simq and stamp_path is not None and stamp_path.is_file():
                with contextlib.suppress(OSError, ValueError):
                    raw_ts = stamp_path.read_text(encoding="utf-8").strip()
                    if raw_ts:
                        t_start = float(raw_ts)
                        queue_wait_s = max(0.0, min(total_s, t_start - t_enqueue))
                        run_s = max(0.0, t_end - t_start)
            timing_out["wall_s"] = round(total_s, 3)
            timing_out["queue_wait_s"] = round(queue_wait_s, 3)
            timing_out["run_s"] = round(run_s, 3)
        if stamp_path is not None:
            with contextlib.suppress(OSError):
                stamp_path.unlink()
    return res


def dispatch_fix_for_run(
    conn: sqlite3.Connection,
    run_uid: str,
    *,
    order_fn: Callable[..., dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Open a structured bugfix Order for a red CI run with exact failing assertions and repro."""
    ensure_ci_schema(conn)
    row = conn.execute("SELECT * FROM ci_runs WHERE uid = ?", (run_uid,)).fetchone()
    if not row:
        raise KeyError(f"unknown CI run '{run_uid}'")
    run = _decode_run_row(row)
    if run["status"] not in ("fail", "error"):
        raise ValueError(f"CI run '{run_uid}' status is '{run['status']}', not a failing build")
    if run.get("fix_order_id"):
        return {"run_uid": run_uid, "order_id": run["fix_order_id"], "already_dispatched": True}

    proj = get_project(conn, run["project_slug"])
    proj_name = proj["name"] if proj else run["project_slug"]
    assertions = [a for a in get_run_assertions(conn, run_uid) if not a["ok"]]
    fail_ids = ", ".join(a["assertion_id"] for a in assertions) or "build_error"
    lines = [
        f"Mix CI red build on {proj_name} (stage {run['stage']}, cno {run['cno_sha'][:7] or 'unknown'}, run {run_uid}):",
    ]
    for a in assertions[:8]:
        lines.append(f"- {a['assertion_id']}: {a['detail']} (threshold: {a['threshold']})" +
                     (f" | fix: {a['fix_cmd']}" if a.get("fix_cmd") else ""))
    if not assertions and run.get("summary"):
        lines.append(f"- {run['summary']}")
    deliverable = (
        f"Fix upstream cno regression causing Mix CI failure ({fail_ids}) on {proj_name} "
        f"(stage {run['stage']}), add bidirectional test in {os.environ.get('BOARD_CI_TOOL_REPO', 'continuo')}, push, and re-run "
        f"`board ci run --project {run['project_slug']} --stage {run['stage']}` until green."
    )
    title = f"Mix CI red ({proj_name} stage {run['stage']}): {fail_ids}"[:120]
    order_id = None
    if order_fn is not None:
        created = order_fn(
            title=title,
            ben_words="\n".join(lines),
            deliverable=deliverable,
            verify_cmd=f"board ci run --project {run['project_slug']} --stage {run['stage']} --json",
            room="continuo-mix",
            note=f"auto-dispatched from ci_run {run_uid}",
        )
        order_id = created.get("id")
    if order_id is not None:
        conn.execute(
            "UPDATE ci_runs SET fix_order_id = ?, updated_at = ? WHERE uid = ?",
            (int(order_id), now_utc(), run_uid),
        )
        conn.commit()
    return {"run_uid": run_uid, "order_id": order_id, "title": title, "failures": fail_ids, "already_dispatched": False}


def _locate_existing_isolated_project(proj: dict[str, Any], cache_root: Path, run_uid: str = "") -> Path | None:
    """Locate the project file RUN_UID mixed, or without one the latest run's, else the plain clone's."""
    work_dir = run_checkout_dir(cache_root, proj["slug"], run_uid or str(proj.get("last_run_uid") or ""))
    if not run_uid and not work_dir.is_dir():
        work_dir = cache_root / "repos" / proj["slug"]
    if not work_dir.is_dir():
        return None
    proj_file = proj.get("project_file") or ""
    if proj_file:
        cand = work_dir / proj_file
        if cand.is_file():
            return cand
        sp = Path(proj_file)
        alt_ext = ".cno" if sp.suffix.lower() == ".arc" else (".arc" if sp.suffix.lower() == ".cno" else "")
        if alt_ext and (work_dir / (sp.stem + alt_ext)).is_file():
            return work_dir / (sp.stem + alt_ext)
    for pat in ("*.cno", "*.arc"):
        hits = sorted(work_dir.glob(pat))
        if hits:
            return hits[0]
    return None


def listener_approval_words(conn: sqlite3.Connection, slug: str, limit: int = 3) -> str:
    """The owner's own approvals of this project's Mix CI audio, quoted with their post ids, newest first.

    `cno deliver` publishes a new sound only with the words of whoever heard it. Empty unless
    the project's approval still stands, so words about superseded audio are never reused.
    """
    proj = get_project(conn, slug)
    if not proj:
        return ""
    approved_post_id = int(proj.get("approved_post_id") or 0)
    if not str(proj.get("approved_at") or "") and approved_post_id <= 0:
        return ""
    with contextlib.suppress(sqlite3.OperationalError):
        rows = conn.execute(
            """SELECT id, body FROM posts WHERE author = ?
               AND (body LIKE '[Sounds good]%' OR body LIKE '[Approved]%') AND instr(body, ?) > 0
               ORDER BY id DESC LIMIT ?""",
            (USER, f"({slug} · ci-", limit),
        ).fetchall()
        if rows:
            return "; ".join(f"{USER} #{r['id']}: {' '.join(str(r['body']).split())}" for r in rows)
        if approved_post_id > 0:
            row = conn.execute(
                "SELECT id, body FROM posts WHERE id = ? AND author = ?",
                (approved_post_id, USER),
            ).fetchone()
            if row:
                return f"{USER} #{row['id']}: {' '.join(str(row['body']).split())}"
    return ""


def _parse_deliver_destinations(out_s: str) -> list[dict[str, Any]]:
    """Extract destinations[] from either JSON or cno key-value deliver output."""
    if not out_s:
        return []
    if out_s.startswith("{"):
        try:
            parsed = json.loads(out_s)
            dests = parsed.get("destinations")
            if isinstance(dests, list):
                return [d for d in dests if isinstance(d, dict)]
        except Exception:
            pass
    for line in out_s.splitlines():
        m = re.match(r"^\s*destinations\s+(\[.*\])\s*$", line)
        if m:
            try:
                dests = json.loads(m.group(1))
                if isinstance(dests, list):
                    return [d for d in dests if isinstance(d, dict)]
            except Exception:
                pass
    return []


def render_set_regions(project_file: Path, set_name: str) -> list[str]:
    """Songs of a render set in album order, read straight from the .cno."""
    with contextlib.closing(sqlite3.connect(f"{project_file.resolve().as_uri()}?mode=ro", uri=True)) as c:
        return [str(r[0]) for r in c.execute(
            """SELECT r.name FROM render_set rs JOIN sequence s ON s.name = rs.sequence
               JOIN region r ON r.sequence_id = s.id WHERE rs.name = ? ORDER BY r.ord""", (set_name,))]


def _render_first_takes(run: Callable[[list[str]], subprocess.CompletedProcess], cno_bin: str,
                        project_file: Path, set_name: str) -> str:
    """Render one take of each distinct sound in a set, which `cno --approved` requires; returns an error or ''.

    cno itself decides which songs share a sound: it refuses, without rendering, a second take of an unapproved one.
    """
    for region in render_set_regions(project_file, set_name):
        res = run([cno_bin, "render", str(project_file), "--set", set_name, "--region", region])
        said = f"{res.stdout or ''}\n{res.stderr or ''}"
        if res.returncode != 0 and "then pass --approved" not in said:
            return f"rendering first take \"{region}\": {said.strip()[-400:]}"
    return ""


def deliver_project_ci(
    conn: sqlite3.Connection,
    slug: str,
    *,
    run_uid: str = "",
    proj_path: Path | None = None,
    dry_run: bool = False,
    use_simq: bool = True,
    cache_root: Path | None = None,
    cno_bin: str = "cno",
    allow: Sequence[str] = (),
) -> dict[str, Any]:
    """Execute declarative Stage c `cno deliver` to continuo.fm after a green Stage c build.

    Refuses unless the project is active, promoted to stage c, has a configured
    `deliver_set`, and its target Stage c run is green (`pass`). Never pushes to
    the recording project's GitHub remote or modifies active user checkouts.
    `allow` names `cno deliver --allow-*` refusals a person has decided to lift for this push.
    """
    ensure_ci_schema(conn)
    proj = get_project(conn, slug)
    if not proj:
        raise KeyError(f"unknown CI project '{slug}'")
    if proj["status"] != "active":
        raise ValueError(f"project '{slug}' is '{proj['status']}', not active")
    if proj["stage"] != "c":
        raise ValueError(f"project '{slug}' is at stage '{proj['stage']}', not promoted to stage 'c'")
    deliver_set = (proj.get("deliver_set") or "").strip()
    if not deliver_set:
        raise ValueError(f"project '{slug}' has no deliver_set configured for continuo.fm delivery")

    target_uid = run_uid or proj.get("last_run_uid") or ""
    if not target_uid:
        raise ValueError(f"project '{slug}' has no completed stage c run to deliver")
    row = conn.execute("SELECT * FROM ci_runs WHERE uid = ?", (target_uid,)).fetchone()
    if not row:
        raise KeyError(f"unknown CI run '{target_uid}'")
    run = _decode_run_row(row)
    if run["stage"] != "c" or run["status"] != "pass":
        raise ValueError(
            f"refusing delivery for '{slug}': run '{target_uid}' is stage '{run['stage']}' / '{run['status']}' "
            f"(requires green stage 'c' pass)"
        )

    croot = cache_root or default_cache_root()
    pfile = proj_path or _locate_existing_isolated_project(proj, croot, target_uid)
    if not pfile or not pfile.is_file():
        # A fresh checkout would hold the project before this run mixed it.
        raise RuntimeError(f"the mix run '{target_uid}' made is no longer on this machine; run stage c again")

    # `cno deliver` requires HEAD to match what renders; commit locally inside the
    # isolated CI cache clone only (never pushed, never touching user repos).
    work_dir = pfile.parent
    if (work_dir / ".git").exists():
        st = subprocess.run(["git", "-C", str(work_dir), "status", "--porcelain", pfile.name],
                            capture_output=True, text=True, timeout=15)
        if st.returncode == 0 and st.stdout.strip():
            subprocess.run(["git", "-C", str(work_dir), "add", pfile.name], capture_output=True, timeout=15)
            subprocess.run(
                ["git", "-C", str(work_dir), "-c", "user.name=Mix CI", "-c", "user.email=ci@local",
                 "commit", "-m", f"Mix CI stage c ({run['cno_sha'][:7] or 'local'})"],
                capture_output=True, timeout=15,
            )

    deliver_only = (proj.get("deliver_only") or "continuo").strip() or "continuo"
    deliver_sets = parse_csv_names(deliver_set)
    deliver_all = deliver_only.lower() in ("all", "*")
    deliver_kinds = [""] if deliver_all else (parse_csv_names(deliver_only) or ["continuo"])
    wants_continuo = deliver_all or any(k.lower() == "continuo" for k in deliver_kinds)
    del_env = os.environ.copy()
    del_env["BOARD_CI_RUN"] = "1"
    approval = listener_approval_words(conn, slug)

    def run_cno(cmd: list[str]) -> subprocess.CompletedProcess:
        return _run_cmd(cmd, env=del_env, timeout=_stage_phase_timeout("c", "deliver"),
                        ram_gb=measured_ram_gb(conn, slug, "c", "check"),  # both render the whole album
                        use_simq=use_simq and not dry_run, heavy=True, cwd=work_dir)

    combined_parts: list[str] = []
    delivered_urls: list[str] = []
    delivered_dirs: list[str] = []
    ok = True
    failed_set = ""
    last_rc = 0
    for one_set in deliver_sets:
        for one_kind in deliver_kinds:
            # --force only skips cno's five-take sample: the green Stage c check just covered every song.
            cmd = [cno_bin, "deliver", str(pfile), "--set", one_set]
            if one_kind:
                cmd += ["--only", one_kind]
            cmd += ["--force", *(f"--allow-{a}" for a in allow)]
            if dry_run:
                cmd.append("--dry-run")
            elif approval:
                cmd += ["--approved", approval]
            r_del = run_cno(cmd)
            if r_del.returncode != 0 and re.search(r"so render (one|it again) first", f"{r_del.stdout}{r_del.stderr}"):
                why = _render_first_takes(run_cno, cno_bin, pfile, one_set)
                r_del = run_cno(cmd) if not why else subprocess.CompletedProcess(cmd, 1, "", why)
            out_s = (r_del.stdout or "").strip()
            err_s = (r_del.stderr or "").strip()
            piece = "\n".join(x for x in (out_s, err_s) if x)
            if piece:
                combined_parts.append(f"[{one_set}] {piece}" if len(deliver_sets) > 1 else piece)
            # Prefer structured destinations[] from cno deliver output before regex fallback.
            found_url = ""
            for d in _parse_deliver_destinations(out_s):
                if isinstance(d.get("url"), str) and d["url"].startswith("https://continuo.fm/"):
                    if not found_url:
                        found_url = d["url"]
                if d.get("kind") == "dir" and isinstance(d.get("path"), str) and d["path"].strip():
                    dpath = d["path"].strip()
                    if dpath not in delivered_dirs:
                        delivered_dirs.append(dpath)
            if not found_url and wants_continuo:
                m_url = re.search(r"https://continuo\.fm/[^\s\"'<>]+", piece)
                if m_url:
                    found_url = m_url.group(0)
            if found_url and found_url not in delivered_urls:
                delivered_urls.append(found_url)
            if r_del.returncode != 0:
                ok = False
                failed_set = one_set
                last_rc = r_del.returncode
                break
        if not ok:
            break
    combined = "\n".join(combined_parts).strip()
    share_slug = (proj.get("deliver_share") or "").strip()
    delivery_url = (
        delivered_urls[0]
        if delivered_urls
        else (f"https://continuo.fm/{share_slug}" if (share_slug and wants_continuo) else "")
    )
    ts = now_utc()
    if ok:
        del_status = "dry-run" if dry_run else "delivered"
        fallback_target = ", ".join(delivered_dirs) if delivered_dirs else deliver_only
        detail = combined[-400:] if combined else f"delivered set '{deliver_set}' ({fallback_target})"
    else:
        del_status = "failed"
        detail = combined[-500:] if combined else f"cno deliver --set '{failed_set}' exited {last_rc}"

    conn.execute(
        """UPDATE ci_runs SET delivered=?, delivery_status=?, delivery_url=?, delivery_detail=?, updated_at=?
           WHERE uid=?""",
        (1 if (ok and not dry_run) else 0, del_status, delivery_url, detail, ts, target_uid),
    )
    if ok and not dry_run:
        conn.execute(
            """UPDATE ci_projects SET last_delivered_at=?, last_delivered_url=?, updated_at=?
               WHERE slug=?""",
            (ts, delivery_url, ts, slug),
        )
    conn.commit()
    return {
        "ok": ok,
        "slug": slug,
        "run_uid": target_uid,
        "dry_run": dry_run,
        "deliver_set": deliver_set,
        "deliver_sets": deliver_sets,
        "deliver_only": deliver_only,
        "delivery_status": del_status,
        "delivery_url": delivery_url,
        "delivery_urls": delivered_urls,
        "delivered_dirs": delivered_dirs,
        "detail": detail,
    }


RUN_STALE_S = {"a": 2 * 3600, "b": 3 * 3600, "c": 8 * 3600}
RUN_STOP_POLL_S = 5.0


class RunStopped(Exception):
    """The run was ended (a pause, or the reaper) while its commands ran; its row already says why."""


def run_aborted(conn: sqlite3.Connection, run_uid: str) -> bool:
    row = conn.execute("SELECT status FROM ci_runs WHERE uid = ?", (run_uid,)).fetchone()
    return row is not None and row["status"] == "aborted"


@contextlib.contextmanager
def _run_heartbeat(conn: sqlite3.Connection, run_uid: str, every_s: float = 300.0):
    """Keep a running row's `updated_at` fresh, so a run longer than RUN_STALE_S is not taken for dead, and end it
    within seconds of a pause, along with whatever it starts afterwards."""
    db = next((r[2] for r in conn.execute("PRAGMA database_list") if r[1] == "main"), "")
    done = threading.Event()

    def beat() -> None:
        fresh_at = time.monotonic()
        while not done.wait(min(every_s, RUN_STOP_POLL_S)):
            with contextlib.suppress(sqlite3.Error), contextlib.closing(sqlite3.connect(db, timeout=30)) as c:
                c.row_factory = sqlite3.Row
                run = c.execute("SELECT project_slug, status, driver, overrides_pause FROM ci_runs WHERE uid = ?", (run_uid,)).fetchone()
                if run is None:
                    continue
                if run["status"] == "aborted" or stop_reason(c, run["project_slug"], overrides_pause=run["overrides_pause"]):
                    reap_orphan_running_runs(c, local_host=run["driver"].rpartition(":")[0])
                elif time.monotonic() - fresh_at >= every_s:
                    c.execute("UPDATE ci_runs SET updated_at = ? WHERE uid = ? AND status = 'running'", (now_utc(), run_uid))
                    c.commit()
                    fresh_at = time.monotonic()
    t = threading.Thread(target=beat, daemon=True)
    if db:
        t.start()
    try:
        yield
    finally:
        done.set()
        if db:
            t.join()


def active_run_for_project(conn: sqlite3.Connection, slug: str, *, stale_s: float | None = None,
                           exclude_uid: str = "", host: str = "") -> dict[str, Any] | None:
    """Newest still-fresh `running` ci_runs row for a project, on HOST when given."""
    rows = conn.execute(
        "SELECT * FROM ci_runs WHERE project_slug = ? AND status = 'running' ORDER BY started_at DESC", (slug,),
    ).fetchall()
    now = time.time()
    for r in rows:
        if exclude_uid and r["uid"] == exclude_uid:
            continue
        if host and r["runner_host"] and r["runner_host"] != host:
            continue
        limit = stale_s if stale_s is not None else RUN_STALE_S.get(str(r["stage"] or "a"), 2 * 3600)
        ts = _parse_iso_utc(str(r["updated_at"] or r["started_at"] or "")) or _parse_iso_utc(str(r["started_at"] or ""))
        if ts is not None and now - ts <= limit:
            return _decode_run_row(r)
    return None


def run_project_ci(
    conn: sqlite3.Connection,
    slug: str,
    *,
    stage: str | None = None,
    trigger: str = "manual",
    changed_since: str = "",
    dry_run: bool = False,
    auto_fix: bool = False,
    skip_mix: bool = False,
    deliver: bool = False,
    use_simq: bool = True,
    host: str = "",
    continuo_dir: Path | None = None,
    cache_root: Path | None = None,
    cno_bin: str = "cno",
    share_fn: Callable[..., int | None] | None = None,
    order_fn: Callable[..., dict[str, Any]] | None = None,
    for_order: int | None = None,
    ignore_pause: bool = False,
) -> dict[str, Any]:
    """Execute one deterministic staged Mix CI run for a project and record all SQLite rows."""
    ensure_ci_schema(conn)
    proj = get_project(conn, slug)
    if not proj:
        raise KeyError(f"unknown CI project '{slug}'")

    eff_stage = (stage or proj["stage"] or "a").strip().lower()
    if eff_stage not in STAGE_ORDER:
        raise ValueError(f"invalid stage '{eff_stage}'")

    cdir = continuo_dir or default_continuo_dir()
    croot = cache_root or default_cache_root()
    cno_info = preflight_cno(cdir)
    cno_sha = cno_info.get("origin_sha") or cno_info.get("installed_sha") or ""
    cno_build = cno_info.get("installed_build") or ""
    sep_sha = cno_info.get("separator_sha") or cno_sha[:7]
    run_uid = f"ci-{slug}-{eff_stage}-{uuid.uuid4().hex[:10]}"
    ts_start = now_utc()

    def skipped(reason: str, sha: str = cno_sha) -> dict[str, Any]:
        """Record why nothing ran; the same reason twice in a row is one row."""
        last = conn.execute("SELECT * FROM ci_runs WHERE project_slug = ? ORDER BY started_at DESC, rowid DESC LIMIT 1", (slug,)).fetchone()
        if last is not None and last["skipped_reason"] == reason:
            return _decode_run_row(last)
        conn.execute(
            """INSERT INTO ci_runs (
                uid, project_slug, stage, status, trigger, cno_sha, cno_build,
                skipped_reason, runner_host, summary, started_at, finished_at, updated_at
            ) VALUES (?, ?, ?, 'skipped', ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (run_uid, slug, eff_stage, trigger, sha, cno_build, reason, host, reason, ts_start, ts_start, ts_start),
        )
        conn.commit()
        return _decode_run_row(conn.execute("SELECT * FROM ci_runs WHERE uid = ?", (run_uid,)).fetchone())

    # Pending-remote laptop projects skip cleanly without failing the pipeline (#5826)
    if proj["status"] == "pending-remote":
        return skipped("pending-remote: no GitHub repo yet (auto-activates on push)")

    overrides_pause = get_ci_pause_state(conn)["paused_at"] if ignore_pause else ""
    stop = "" if dry_run else stop_reason(conn, slug, overrides_pause=overrides_pause, cno_sha=usable_cno_sha(cno_info))
    if stop:
        return skipped(stop)

    # If installed cno lags origin/main (e.g. waiting on CI gate / install ship), skip cleanly
    # instead of letting simq refuse every project and turning green CI builds falsely red.
    if use_simq and cno_info.get("up_to_date") is False and cno_info.get("installed_sha") and cno_info.get("origin_sha"):
        inst_s = str(cno_info["installed_sha"])[:7]
        orig_s = str(cno_info["origin_sha"])[:7]
        return skipped(f"installed cno {inst_s} behind origin/main {orig_s}; waiting for install ship", str(cno_info["installed_sha"]))

    red = "" if dry_run else continuo_gate.red_main(cdir)
    if red:
        return skipped(f"continuo tests red: {red}")

    # last_status and last_cno_sha stay as they are, so the album starts once those tasks close.
    hold = album_hold(conn, slug, eff_stage, for_order=for_order)
    if hold:
        return skipped(hold)

    def deduped(live: dict[str, Any]) -> dict[str, Any]:
        return {**live, "deduped": True, "dedupe_reason": f"run {live['uid']} ({live['stage']}) already running for '{slug}'"}

    # One live run per project and machine: check before changed_since skip so a
    # concurrent tick never inserts a skipped row or clobbers a running project.
    if not dry_run:
        live = active_run_for_project(conn, slug, host=host)
        if live is not None:
            return deduped(live)

    # Subsystem-filtered incremental skip check
    changed_subs: list[str] = []
    if changed_since:
        changed_subs, _ = detect_changed_subsystems(cdir, changed_since, cno_sha or "HEAD")
        if not project_affected_by(proj["subsystems"], changed_subs):
            reason = (
                "no DSP/mix changes since " + changed_since[:7]
                if not changed_subs
                else f"unaffected subsystems ({','.join(changed_subs)} not in {','.join(proj['subsystems'])})"
            )
            conn.execute(
                """INSERT INTO ci_runs (
                    uid, project_slug, stage, status, trigger, cno_sha, cno_build,
                    changed_subsystems_json, skipped_reason, runner_host, summary,
                    started_at, finished_at, updated_at
                ) VALUES (?, ?, ?, 'skipped', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    run_uid, slug, eff_stage, trigger, cno_sha, cno_build,
                    json.dumps(changed_subs), reason, host, reason, ts_start, ts_start, ts_start,
                ),
            )
            # Never clobber last_run_uid or last_summary with a skipped run: doing so
            # erases a failed project's real assertions (making classify_failure_group
            # misclassify "no DSP/mix changes" as build_error) or hides a passing run.
            conn.execute(
                """UPDATE ci_projects SET last_cno_sha = ?, updated_at = ?
                   WHERE slug = ? AND last_status IN ('pass', 'fail')""",
                (cno_sha, ts_start, slug),
            )
            conn.commit()
            return _decode_run_row(conn.execute("SELECT * FROM ci_runs WHERE uid = ?", (run_uid,)).fetchone())

    # Stage span parameters
    seq = proj["stage_c_sequence"] if eff_stage == "c" and proj["stage_c_sequence"] else proj["sequence"]
    region = ""
    from_s: float | None = None
    to_s: float | None = None
    if eff_stage == "a":
        region = proj["stage_a_region"]
        from_s = proj["stage_a_from_s"]
        to_s = proj["stage_a_to_s"]
    elif eff_stage == "b":
        region = proj["stage_b_region"] or proj["stage_a_region"]

    if dry_run:
        summary = f"dry-run stage {eff_stage} ({STAGE_LABELS[eff_stage]}): seq={seq or '-'} region={region or '-'}"
        if from_s is not None and to_s is not None:
            summary += f" [{from_s:.0f}s..{to_s:.0f}s]"
        conn.execute(
            """INSERT INTO ci_runs (
                uid, project_slug, stage, status, trigger, cno_sha, cno_build,
                changed_subsystems_json, runner_host, summary, started_at, finished_at, updated_at
            ) VALUES (?, ?, ?, 'skipped', ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (run_uid, slug, eff_stage, trigger, cno_sha, cno_build, json.dumps(changed_subs),
             host, summary, ts_start, ts_start, ts_start),
        )
        conn.commit()
        return _decode_run_row(conn.execute("SELECT * FROM ci_runs WHERE uid = ?", (run_uid,)).fetchone())

    # Insert running row so UI immediately sees live run
    live = start_run(conn, {
        "uid": run_uid, "project_slug": slug, "stage": eff_stage, "trigger": trigger, "cno_sha": cno_sha, "cno_build": cno_build,
        "changed_subsystems_json": json.dumps(changed_subs), "runner_host": host, "driver": run_driver(host), "started_at": ts_start,
        "overrides_pause": overrides_pause,
    }, host=host)
    if live is not None:
        return deduped(live)
    conn.execute(
        "UPDATE ci_projects SET last_status = 'running', last_run_uid = ?, updated_at = ? WHERE slug = ?",
        (run_uid, ts_start, slug),
    )
    conn.commit()

    try:
        with _run_heartbeat(conn, run_uid):
            ended = _execute_project_ci_body(
                conn, proj, slug, eff_stage, run_uid, ts_start, cdir, croot, cno_sha, cno_build,
                sep_sha, seq, region, from_s, to_s, skip_mix=skip_mix, deliver=deliver,
                dry_run=dry_run, auto_fix=auto_fix, use_simq=use_simq, cno_bin=cno_bin,
                share_fn=share_fn, order_fn=order_fn,
            )
        # An album can leave 90 GB of stems, and the runs already waiting pruned before it wrote them.
        # One that broke keeps its stems, so its retry starts warm.
        if ended["status"] != "error":
            with contextlib.suppress(OSError):
                prune_stem_cache(croot, keep=live_stem_keys(conn))
        return ended
    except Exception as exc:
        if run_aborted(conn, run_uid):   # ended on purpose: no error, no fixer, no delivery
            return _decode_run_row(conn.execute("SELECT * FROM ci_runs WHERE uid = ?", (run_uid,)).fetchone())
        ts_err = now_utc()
        err_detail = f"{type(exc).__name__}: {exc}"[-600:]
        a_uid = f"res-{uuid.uuid4().hex[:12]}"
        conn.execute(
            """INSERT INTO ci_stage_results (
                uid, run_uid, project_slug, stage, assertion_id, ok, measured,
                threshold, unit, at_s, detail, fix_cmd, created_at
            ) VALUES (?, ?, ?, ?, 'ci_harness_error', 0, NULL, 'no exception', 'error', NULL, ?, '', ?)""",
            (a_uid, run_uid, slug, eff_stage, err_detail, ts_err),
        )
        conn.execute(
            "UPDATE ci_runs SET status='error', failed_count=1, summary=?, finished_at=?, updated_at=? WHERE uid=?",
            (f"ERROR: {err_detail[:180]}", ts_err, ts_err, run_uid),
        )
        conn.execute(
            "UPDATE ci_projects SET last_status='fail', last_summary=?, updated_at=? WHERE slug=? AND (last_run_uid = ? OR last_run_uid IS NULL OR last_run_uid = '')",
            (f"ERROR: {err_detail[:180]}", ts_err, slug, run_uid),
        )
        conn.commit()
        return _decode_run_row(conn.execute("SELECT * FROM ci_runs WHERE uid = ?", (run_uid,)).fetchone())


def _execute_project_ci_body(
    conn: sqlite3.Connection,
    proj: dict[str, Any],
    slug: str,
    eff_stage: str,
    run_uid: str,
    ts_start: str,
    cdir: Path,
    croot: Path,
    cno_sha: str,
    cno_build: str,
    sep_sha: str,
    seq: str,
    region: str,
    from_s: float | None,
    to_s: float | None,
    *,
    skip_mix: bool,
    deliver: bool,
    dry_run: bool,
    auto_fix: bool,
    use_simq: bool,
    cno_bin: str,
    share_fn: Callable[..., int | None] | None,
    order_fn: Callable[..., dict[str, Any]] | None,
) -> dict[str, Any]:
    # Prepare isolated project clone from origin/main
    proj_path, proj_sha, media_sig, prep_err = prepare_isolated_project(proj, croot, run_uid)
    with contextlib.suppress(Exception):
        prune_run_checkouts(conn, slug, croot)
    if run_aborted(conn, run_uid):
        raise RunStopped(run_uid)
    if not proj_path:
        ts_end = now_utc()
        conn.execute(
            "UPDATE ci_runs SET status='error', summary=?, finished_at=?, updated_at=? WHERE uid=?",
            (prep_err, ts_end, ts_end, run_uid),
        )
        conn.execute(
            "UPDATE ci_projects SET last_status='fail', last_summary=?, updated_at=? WHERE slug=? AND (last_run_uid = ? OR last_run_uid IS NULL OR last_run_uid = '')",
            (prep_err, ts_end, slug, run_uid),
        )
        conn.commit()
        return _decode_run_row(conn.execute("SELECT * FROM ci_runs WHERE uid = ?", (run_uid,)).fetchone())

    def run_step(cmd: list[str], **kw: Any) -> subprocess.CompletedProcess:
        res = _run_cmd(cmd, env=run_env, cwd=proj_path.parent, stopped=lambda: run_aborted(conn, run_uid), **kw)
        if run_aborted(conn, run_uid):
            raise RunStopped(run_uid)
        return res

    seq_list = parse_csv_names(seq) if eff_stage == "c" else ([seq.strip()] if seq.strip() else [])
    multi_seq_stage_c = eff_stage == "c" and len(seq_list) > 1
    if eff_stage == "c" and not multi_seq_stage_c and not region and seq:
        region = _infer_single_region_stage_c(proj_path, seq)

    stem_key = compute_stem_cache_key(proj_sha, media_sig, sep_sha)
    run_key = compute_run_cache_key(
        project_sha=proj_sha, media_sig=media_sig, separator_sha=sep_sha, cno_sha=cno_sha,
        stage=eff_stage, sequence=seq, region=region, from_s=from_s, to_s=to_s,
    )
    stem_cache_dir = croot / "stems" / stem_key
    cache_hit = int(any(p.name not in ("origin", "keep") for p in (stem_cache_dir / slug).glob("*")))
    stem_cache_dir.mkdir(parents=True, exist_ok=True)
    conn.execute("UPDATE ci_runs SET stem_key = ? WHERE uid = ?", (stem_key, run_uid))
    conn.commit()
    share_project_cache(stem_cache_dir, slug, proj_path, croot / "repos" / slug)
    with contextlib.suppress(OSError):
        os.utime(stem_cache_dir, None)
    with contextlib.suppress(Exception):
        prune_stem_cache(croot, keep={stem_key} | live_stem_keys(conn))
    renders_dir = croot / "renders"
    renders_dir.mkdir(parents=True, exist_ok=True)

    run_env = os.environ.copy()
    run_env["CNO_CACHE_DIR"] = str(stem_cache_dir)
    run_env["BOARD_CI_RUN"] = "1"

    span_args: list[str] = []
    if seq and not multi_seq_stage_c:
        span_args += ["--sequence", seq]
    if region:
        span_args += ["--region", region]
    if from_s is not None:
        span_args += ["--from", str(from_s)]
    if to_s is not None:
        span_args += ["--to", str(to_s)]

    has_media = media_sig not in ("no-media", "empty-media")
    mix_report_path = renders_dir / f"{run_uid}-mix.json"
    render_wav_path = renders_dir / f"{run_uid}.wav"
    mix_err = ""
    ci_t0 = time.monotonic()
    profile_phases: dict[str, Any] = {}

    def _read_profile_file(path: Path) -> dict[str, Any]:
        if not path.is_file():
            return {}
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}
        finally:
            with contextlib.suppress(OSError):
                path.unlink()

    total_queue_wait_s = 0.0
    total_run_s = 0.0
    use_profile_json = _cno_supports_profile_json(cno_bin)

    primary_lead_wav: Path | None = None
    primary_residual_wav: Path | None = None
    rendered_ok = False
    assertions: list[dict[str, Any]] = []
    metrics: dict[str, Any] = {}
    passed_count = 0
    failed_count = 0
    chk_rc = 0
    chk_data: dict[str, Any] = {}

    if multi_seq_stage_c:
        mix_by_seq: dict[str, Any] = {}
        chk_by_seq: dict[str, Any] = {}
        per_seq_metrics: dict[str, Any] = {}
        mix_wall_sum = mix_wait_sum = mix_run_sum = 0.0
        chk_wall_sum = chk_wait_sum = chk_run_sum = 0.0
        mix_rc_agg = 0
        for s_idx, one_seq in enumerate(seq_list):
            one_span = ["--sequence", one_seq]
            seq_mix_err = ""
            if has_media and not skip_mix:
                mix_prof_path = renders_dir / f"{run_uid}-prof-mix-{s_idx}.json"
                mix_cmd = [cno_bin, "mix", str(proj_path), *one_span, *(proj.get("mix_args") or [])]
                if use_profile_json:
                    mix_cmd += ["--profile-json", str(mix_prof_path)]
                t_mix = time.monotonic()
                mix_timing: dict[str, float] = {}
                r_mix = run_step(mix_cmd, timeout=_stage_phase_timeout(eff_stage, "mix"), ram_gb=measured_ram_gb(conn, slug, eff_stage, "mix"), use_simq=use_simq, heavy=True, timing_out=mix_timing)
                mw = round(time.monotonic() - t_mix, 3)
                mwait = round(float(mix_timing.get("queue_wait_s", 0.0)), 3)
                mrun = round(float(mix_timing.get("run_s", mw)), 3)
                mix_wall_sum += mw
                mix_wait_sum += mwait
                mix_run_sum += mrun
                total_queue_wait_s += mwait
                total_run_s += mrun
                mprof = _read_profile_file(mix_prof_path)
                mix_by_seq[one_seq] = {
                    "wall_s": mw, "queue_wait_s": mwait, "run_s": mrun,
                    "rc": r_mix.returncode, **({"cno": mprof} if mprof else {}),
                }
                if r_mix.returncode != 0:
                    mix_rc_agg = r_mix.returncode
                    seq_mix_err = (r_mix.stderr or r_mix.stdout or "cno mix failed").strip()[-600:]
                    if not mix_err:
                        mix_err = f"[{one_seq}] {seq_mix_err}"
                    assertions.append({
                        "id": "cno_mix_error",
                        "ok": False,
                        "measured": None,
                        "threshold": "exit 0",
                        "unit": "exit",
                        "at_s": None,
                        "detail": f"[{one_seq}] {seq_mix_err}",
                        "fix": f"cno mix {proj_path} --sequence {shlex.quote(one_seq)}",
                    })
                    failed_count += 1
                    continue

            chk_prof_path = renders_dir / f"{run_uid}-prof-check-{s_idx}.json"
            check_cmd = [cno_bin, "check", str(proj_path), "--mix", *one_span, "--json"]
            if use_profile_json:
                check_cmd += ["--profile-json", str(chk_prof_path)]
            if not has_media:
                check_cmd += ["--no-render"]
            t_chk = time.monotonic()
            chk_timing: dict[str, float] = {}
            r_chk = run_step(check_cmd, timeout=_stage_phase_timeout(eff_stage, "check"), ram_gb=measured_ram_gb(conn, slug, eff_stage, "check"), use_simq=use_simq and has_media, heavy=False, timing_out=chk_timing)
            cw = round(time.monotonic() - t_chk, 3)
            cwait = round(float(chk_timing.get("queue_wait_s", 0.0)), 3)
            crun = round(float(chk_timing.get("run_s", cw)), 3)
            chk_wall_sum += cw
            chk_wait_sum += cwait
            chk_run_sum += crun
            total_queue_wait_s += cwait
            total_run_s += crun
            cprof = _read_profile_file(chk_prof_path)
            chk_by_seq[one_seq] = {
                "wall_s": cw, "queue_wait_s": cwait, "run_s": crun,
                "rc": r_chk.returncode, **({"cno": cprof} if cprof else {}),
            }
            if r_chk.returncode != 0:
                chk_rc = r_chk.returncode
            one_chk = _parse_json_stdout(r_chk.stdout)
            one_asserts = one_chk.get("assertions") if isinstance(one_chk.get("assertions"), list) else []
            one_metrics = one_chk.get("metrics") if isinstance(one_chk.get("metrics"), dict) else {}
            if one_metrics:
                per_seq_metrics[one_seq] = one_metrics
                if not metrics:
                    metrics = dict(one_metrics)
            if one_asserts:
                for a in one_asserts:
                    a_copy = dict(a)
                    det = str(a_copy.get("detail") or "").strip()
                    a_copy["detail"] = f"[{one_seq}] {det}" if det else f"[{one_seq}]"
                    assertions.append(a_copy)
                passed_count += int(one_chk.get("passed", sum(1 for a in one_asserts if a.get("ok"))))
                failed_count += int(one_chk.get("failed", sum(1 for a in one_asserts if not a.get("ok"))))
            elif not one_chk and r_chk.returncode != 0:
                err_msg = (r_chk.stderr or r_chk.stdout or "cno check --mix failed").strip()[-600:]
                assertions.append({
                    "id": "cno_check_error",
                    "ok": False,
                    "measured": None,
                    "threshold": "exit 0",
                    "unit": "exit",
                    "at_s": None,
                    "detail": f"[{one_seq}] {err_msg}",
                    "fix": "",
                })
                failed_count += 1
        if per_seq_metrics:
            metrics["sequences"] = per_seq_metrics
        if mix_by_seq:
            profile_phases["mix"] = {
                "wall_s": round(mix_wall_sum, 3), "queue_wait_s": round(mix_wait_sum, 3),
                "run_s": round(mix_run_sum, 3), "rc": mix_rc_agg, "by_sequence": mix_by_seq,
            }
        if chk_by_seq:
            profile_phases["check"] = {
                "wall_s": round(chk_wall_sum, 3), "queue_wait_s": round(chk_wait_sum, 3),
                "run_s": round(chk_run_sum, 3), "rc": chk_rc, "by_sequence": chk_by_seq,
            }
    else:
        # Step 1: Run `cno mix` on isolated clone (preserving git-tracked intent & hand FX)
        if has_media and not skip_mix:
            mix_prof_path = renders_dir / f"{run_uid}-prof-mix.json"
            stems_tmp_dir = (renders_dir / f".stems-{run_uid}") if eff_stage == "a" else None
            mix_cmd = [cno_bin, "mix", str(proj_path), *span_args, *(proj.get("mix_args") or [])]
            if use_profile_json:
                mix_cmd += ["--profile-json", str(mix_prof_path)]
            if stems_tmp_dir is not None:
                mix_cmd += ["--dump-stems", str(stems_tmp_dir)]
            t_mix = time.monotonic()
            mix_timing: dict[str, float] = {}
            r_mix = run_step(mix_cmd, timeout=_stage_phase_timeout(eff_stage, "mix"), ram_gb=measured_ram_gb(conn, slug, eff_stage, "mix"), use_simq=use_simq, heavy=True, timing_out=mix_timing)
            mix_wall_s = round(time.monotonic() - t_mix, 3)
            mix_wait_s = round(float(mix_timing.get("queue_wait_s", 0.0)), 3)
            mix_run_s = round(float(mix_timing.get("run_s", mix_wall_s)), 3)
            total_queue_wait_s += mix_wait_s
            total_run_s += mix_run_s
            mix_prof = _read_profile_file(mix_prof_path)
            profile_phases["mix"] = {
                "wall_s": mix_wall_s, "queue_wait_s": mix_wait_s, "run_s": mix_run_s,
                "rc": r_mix.returncode, **({"cno": mix_prof} if mix_prof else {}),
            }
            if r_mix.returncode != 0:
                mix_err = (r_mix.stderr or r_mix.stdout or "cno mix failed").strip()[-600:]
            elif stems_tmp_dir is not None:
                lp, rp = _stage_dumped_stems(stems_tmp_dir, renders_dir, run_uid)
                primary_lead_wav = Path(lp) if lp else None
                primary_residual_wav = Path(rp) if rp else None
            if stems_tmp_dir is not None:
                shutil.rmtree(stems_tmp_dir, ignore_errors=True)

        # Step 2: Render sentinel WAV (for stage a A/B comparison & WAV ARCM/ARCV audit)
        if has_media and not mix_err and eff_stage == "a":
            rend_prof_path = renders_dir / f"{run_uid}-prof-render.json"
            rend_cmd = [cno_bin, "render", str(proj_path), *span_args, "--no-tests"]
            if use_profile_json:
                rend_cmd += ["--profile-json", str(rend_prof_path)]
            rend_cmd += ["--out", str(render_wav_path)]
            t_rend = time.monotonic()
            rend_timing: dict[str, float] = {}
            r_rend = run_step(rend_cmd, timeout=300, use_simq=use_simq, heavy=False, timing_out=rend_timing)
            rend_wall_s = round(time.monotonic() - t_rend, 3)
            rend_wait_s = round(float(rend_timing.get("queue_wait_s", 0.0)), 3)
            rend_run_s = round(float(rend_timing.get("run_s", rend_wall_s)), 3)
            total_queue_wait_s += rend_wait_s
            total_run_s += rend_run_s
            rend_prof = _read_profile_file(rend_prof_path)
            profile_phases["render"] = {
                "wall_s": rend_wall_s, "queue_wait_s": rend_wait_s, "run_s": rend_run_s,
                "rc": r_rend.returncode, **({"cno": rend_prof} if rend_prof else {}),
            }
            rendered_ok = r_rend.returncode == 0 and render_wav_path.is_file()
            # Record primary sentinel + render additional per-mix sentinels for multi-mix projects (#6450, #6834).
            if rendered_ok:
                with contextlib.suppress(Exception):
                    record_and_render_mix_sentinels(
                        conn,
                        proj,
                        proj_path,
                        primary_wav=render_wav_path,
                        primary_lead_wav=primary_lead_wav,
                        primary_residual_wav=primary_residual_wav,
                        run_uid=run_uid,
                        cno_bin=cno_bin,
                        run_env=run_env,
                        renders_dir=renders_dir,
                        cno_sha=cno_sha,
                        proj_sha=proj_sha,
                        status="pass",
                        use_simq=use_simq,
                        dump_stems=True,
                    )

        # Step 3: Run deterministic `cno check PROJ --mix --json` (skip when cno mix failed
        # so we don't render un-remixed audio and misattribute stale mix assertions).
        if not mix_err:
            chk_prof_path = renders_dir / f"{run_uid}-prof-check.json"
            check_cmd = [cno_bin, "check", str(proj_path), "--mix", *span_args, "--json"]
            if use_profile_json:
                check_cmd += ["--profile-json", str(chk_prof_path)]
            if rendered_ok:
                check_cmd += ["--wav", str(render_wav_path)]
            elif not has_media:
                check_cmd += ["--no-render"]
            if mix_report_path.is_file():
                check_cmd += ["--mix-report", str(mix_report_path)]

            # When --wav is already rendered, cno check reads the WAV directly (~1s) — no extra simq queue trip needed.
            t_chk = time.monotonic()
            chk_timing: dict[str, float] = {}
            r_chk = run_step(check_cmd, timeout=_stage_phase_timeout(eff_stage, "check"), ram_gb=measured_ram_gb(conn, slug, eff_stage, "check"), use_simq=use_simq and has_media and not rendered_ok, heavy=False, timing_out=chk_timing)
            chk_wall_s = round(time.monotonic() - t_chk, 3)
            chk_wait_s = round(float(chk_timing.get("queue_wait_s", 0.0)), 3)
            chk_run_s = round(float(chk_timing.get("run_s", chk_wall_s)), 3)
            total_queue_wait_s += chk_wait_s
            total_run_s += chk_run_s
            chk_prof = _read_profile_file(chk_prof_path)
            profile_phases["check"] = {
                "wall_s": chk_wall_s, "queue_wait_s": chk_wait_s, "run_s": chk_run_s,
                "rc": r_chk.returncode, **({"cno": chk_prof} if chk_prof else {}),
            }
            chk_rc = r_chk.returncode
            chk_data = _parse_json_stdout(r_chk.stdout)
            assertions = chk_data.get("assertions") if isinstance(chk_data.get("assertions"), list) else []
            metrics = chk_data.get("metrics") if isinstance(chk_data.get("metrics"), dict) else {}
            passed_count = int(chk_data.get("passed", sum(1 for a in assertions if a.get("ok"))))
            failed_count = int(chk_data.get("failed", sum(1 for a in assertions if not a.get("ok"))))

        if mix_err:
            assertions.append({
                "id": "cno_mix_error",
                "ok": False,
                "measured": None,
                "threshold": "exit 0",
                "unit": "exit",
                "at_s": None,
                "detail": mix_err,
                "fix": f"cno mix {proj_path}",
            })
            failed_count += 1
        elif not chk_data and chk_rc != 0:
            err_msg = (r_chk.stderr or r_chk.stdout or "cno check --mix failed").strip()[-600:]
            assertions.append({
                "id": "cno_check_error",
                "ok": False,
                "measured": None,
                "threshold": "exit 0",
                "unit": "exit",
                "at_s": None,
                "detail": err_msg,
                "fix": "",
            })
            failed_count += 1

    status = "pass" if (failed_count == 0 and not mix_err and chk_rc == 0) else "fail"
    ts_end = now_utc()
    if rendered_ok and eff_stage == "a":
        with contextlib.suppress(Exception):
            primary_key = normalize_mix_key(proj.get("sequence") or "Mix")
            conn.execute(
                "UPDATE ci_mix_sentinels SET status = ?, updated_at = ? WHERE project_slug = ? AND mix_key = ?",
                (status, ts_end, slug, primary_key),
            )

    for a in assertions:
        a_uid = f"res-{uuid.uuid4().hex[:12]}"
        conn.execute(
            """INSERT INTO ci_stage_results (
                uid, run_uid, project_slug, stage, assertion_id, ok, measured,
                threshold, unit, at_s, detail, fix_cmd, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                a_uid, run_uid, slug, eff_stage, str(a.get("id") or "unknown"),
                1 if a.get("ok") else 0, a.get("measured"),
                str(a.get("threshold") or ""), str(a.get("unit") or ""),
                a.get("at_s"), str(a.get("detail") or ""), str(a.get("fix") or ""), ts_end,
            ),
        )

    delta, diff_notable, delta_summary = compute_metrics_delta(proj.get("baseline_metrics"), metrics)
    ab_post_id: int | None = None
    if status == "pass" and diff_notable and rendered_ok and proj.get("baseline_wav_path"):
        prev_wav = Path(proj["baseline_wav_path"])
        if prev_wav.is_file() and share_fn is not None:
            ab_dir = renders_dir / f"ab-{run_uid}"
            ab_dir.mkdir(parents=True, exist_ok=True)
            shutil.copy2(prev_wav, ab_dir / f"01-{slug}-previous-mix.wav")
            shutil.copy2(render_wav_path, ab_dir / f"02-{slug}-new-mix.wav")
            note = (
                f"Mix CI green build with measurable delta on {proj['name']} (stage {eff_stage}, "
                f"cno {cno_sha[:7] or cno_build}): {delta_summary}.\n"
                f"01/02 Baseline ({proj['last_cno_sha'][:7] or 'prev'}) vs new ({cno_sha[:7] or 'cur'}) — "
                f"approve to promote to stage {'b' if eff_stage == 'a' else 'c'}?"
            )
            with contextlib.suppress(Exception):
                ab_post_id = share_fn(ab_dir, slug=f"ci-{slug}-{eff_stage}", room="continuo-mix", note=note)

    fail_ids = [a["id"] for a in assertions if not a.get("ok")]
    if status == "pass":
        summary = f"PASS {passed_count}/{passed_count}" + (f" | Δ {delta_summary}" if delta_summary else "")
        if not has_media:
            summary += " (no local Media; metadata/doc only)"
    else:
        summary = f"FAIL ({failed_count}): {', '.join(fail_ids[:4])}"
        if mix_err:
            concise = extract_concise_error(mix_err)
            if concise:
                summary = f"FAIL ({failed_count}): {concise}"[:200]

    total_wall_s = round(time.monotonic() - ci_t0, 3)
    total_queue_wait_s = round(total_queue_wait_s, 3)
    total_run_s = round(total_run_s if total_run_s > 0.0 else max(0.0, total_wall_s - total_queue_wait_s), 3)
    profile_blob = {
        "total_wall_s": total_wall_s,
        "queue_wait_s": total_queue_wait_s,
        "run_s": total_run_s,
        "phases": profile_phases,
    }
    conn.execute(
        """UPDATE ci_runs SET
            status=?, project_sha=?, cache_hit=?, cache_key=?, passed_count=?, failed_count=?,
            metrics_json=?, delta_json=?, diff_notable=?, ab_share_post_id=?, profile_json=?,
            queue_wait_s=?, run_s=?, summary=?, finished_at=?, updated_at=?
           WHERE uid=?""",
        (
            status, proj_sha, cache_hit, run_key, passed_count, failed_count,
            json.dumps(metrics), json.dumps(delta), 1 if diff_notable else 0,
            ab_post_id, json.dumps(profile_blob), total_queue_wait_s, total_run_s,
            summary, ts_end, ts_end, run_uid,
        ),
    )

    if status == "pass":
        new_base_wav = str(render_wav_path) if rendered_ok else proj.get("baseline_wav_path", "")
        conn.execute(
            """UPDATE ci_projects SET
                last_cno_sha=?, last_project_sha=?, last_status='pass', last_run_uid=?,
                last_summary=?, baseline_run_uid=?, baseline_metrics_json=?, baseline_wav_path=?,
                updated_at=?
               WHERE slug=?""",
            (
                cno_sha, proj_sha, run_uid, summary, run_uid,
                json.dumps(metrics), new_base_wav, ts_end, slug,
            ),
        )
    else:
        conn.execute(
            """UPDATE ci_projects SET
                last_cno_sha=?, last_project_sha=?, last_status='fail', last_run_uid=?,
                last_summary=?, updated_at=?
               WHERE slug=?""",
            (cno_sha, proj_sha, run_uid, summary, ts_end, slug),
        )
    conn.commit()

    if status == "fail" and auto_fix and order_fn is not None:
        dispatch_fix_for_run(conn, run_uid, order_fn=order_fn)

    # Declarative Stage c delivery to continuo.fm (only when explicitly enabled on a green Stage c run)
    should_deliver = (
        status == "pass"
        and eff_stage == "c"
        and proj["stage"] == "c"
        and bool((proj.get("deliver_set") or "").strip())
        and (deliver or bool(proj.get("deliver_auto")))
    )
    if should_deliver:
        deliver_project_ci(
            conn,
            slug,
            run_uid=run_uid,
            proj_path=proj_path,
            dry_run=dry_run,
            use_simq=use_simq,
            cache_root=croot,
            cno_bin=cno_bin,
        )

    return _decode_run_row(conn.execute("SELECT * FROM ci_runs WHERE uid = ?", (run_uid,)).fetchone())


def _same_sha(a: str, b: str) -> bool:
    a, b = (a or "").strip(), (b or "").strip()
    if not a or not b:
        return False
    n = min(len(a), len(b), 7)
    return n >= 7 and a[:n] == b[:n]


def usable_cno_sha(info: dict[str, Any]) -> str:
    """The cno commit a run would use now: origin's, or the installed one while its install is still on the way."""
    origin, installed = (str(info.get(k) or "").strip() for k in ("origin_sha", "installed_sha"))
    return origin if (origin and info.get("up_to_date") is not False) else (installed or origin)


CI_PAUSE_KEY = "ci_pause"   # a row of `settings`, which every computer syncs; '' = not paused


def get_ci_pause_state(conn: sqlite3.Connection) -> dict[str, Any]:
    """The Mix CI pause that holds on every computer."""
    data: Any = None
    with contextlib.suppress(sqlite3.OperationalError, ValueError):   # a database without settings has no pause
        r = conn.execute("SELECT value FROM settings WHERE key = ?", (CI_PAUSE_KEY,)).fetchone()
        data = json.loads(r[0]) if r and r[0] else None
    if not isinstance(data, dict) or not data.get("paused"):
        data = {}
    return {
        "paused": bool(data),
        "reason": str(data.get("reason") or ""),
        "paused_at": str(data.get("paused_at") or ""),
        "until_new_cno": bool(data.get("until_new_cno")),
        "pinned_cno_sha": str(data.get("pinned_cno_sha") or "").strip(),
    }


def _save_ci_pause(conn: sqlite3.Connection, value: str) -> None:
    conn.execute("INSERT OR REPLACE INTO settings(key, value, at) VALUES (?, ?, ?)",
                 (CI_PAUSE_KEY, value, datetime.now(timezone.utc).isoformat(timespec="microseconds")))
    conn.commit()


def pause_ci(
    conn: sqlite3.Connection,
    *,
    reason: str = "",
    until_new_cno: bool = False,
    pinned_cno_sha: str = "",
    continuo_dir: Path | None = None,
    cno_info: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Pause Mix CI on every computer until resumed (or until a new cno SHA lands when until_new_cno=True)."""
    pinned = str(pinned_cno_sha or "").strip()
    if until_new_cno and not pinned:
        info = cno_info if cno_info is not None else get_continuo_head_info(continuo_dir, fetch=False)
        pinned = usable_cno_sha(info)
    payload = {
        "paused": True,
        "reason": str(reason or "").strip(),
        "paused_at": now_utc(),
        "until_new_cno": bool(until_new_cno),
        "pinned_cno_sha": pinned,
    }
    _save_ci_pause(conn, json.dumps(payload))
    return payload


def resume_ci(conn: sqlite3.Connection) -> dict[str, Any]:
    """Clear the Mix CI pause, on every computer."""
    prev = get_ci_pause_state(conn)
    if prev["paused"]:
        _save_ci_pause(conn, "")
    return {"paused": False, "was_paused": prev["paused"], "previous": prev}


def check_ci_pause(
    conn: sqlite3.Connection,
    *,
    current_cno_sha: str = "",
    auto_clear: bool = True,
) -> dict[str, Any]:
    """Return pause state; if paused with --until-new-cno and current_cno_sha differs from pinned_cno_sha, auto-resume."""
    st = get_ci_pause_state(conn)
    if not st["paused"]:
        return {**st, "auto_resumed": False}
    cur = str(current_cno_sha or "").strip()
    pinned = str(st.get("pinned_cno_sha") or "").strip()
    if st.get("until_new_cno") and pinned and cur and not _same_sha(cur, pinned):
        if auto_clear:
            _save_ci_pause(conn, "")
        return {
            "paused": False,
            "reason": "",
            "paused_at": "",
            "until_new_cno": False,
            "pinned_cno_sha": "",
            "auto_resumed": True,
            "previous_pinned_sha": pinned,
            "current_cno_sha": cur,
        }
    return {**st, "auto_resumed": False}


def stop_reason(conn: sqlite3.Connection, slug: str, *, overrides_pause: str = "", cno_sha: str = "") -> str:
    """Why no mix of this project may start or go on, or "". The one check for every way a mix starts.

    OVERRIDES_PAUSE is the `paused_at` of the pause a person chose to ignore for this run; a later pause stops it too.
    A time comparison cannot replace it: a pause made on another computer arrives after runs that started since.
    """
    proj = get_project(conn, slug)
    if proj and proj["status"] == "paused":
        return f"paused: `board ci register {slug} --status active` lets it run again"
    st = check_ci_pause(conn, current_cno_sha=cno_sha)
    if not st["paused"] or st["paused_at"] == overrides_pause:
        return ""
    return "Mix CI is paused" + (f": {st['reason']}" if st["reason"] else "")


def maybe_trigger_ci_rerun(
    conn: sqlite3.Connection,
    *,
    state_dir: Path,
    continuo_dir: Path | None = None,
    cno_info: dict[str, Any] | None = None,
    min_interval_sec: float = 300.0,
    stale_running_sec: float = 3600.0,
    board_bin: str = "board",
    spawn_fn: Callable[[list[str]], Any] | None = None,
) -> dict[str, Any]:
    """Debounced trigger: spawn `board ci run --changed` when cno advances and no run is in flight."""
    ensure_ci_schema(conn)
    if not conn.execute("SELECT 1 FROM ci_projects WHERE status = 'active' LIMIT 1").fetchone():
        return {"triggered": False, "cno_sha": "", "reason": "no_active_projects"}
    info = cno_info if cno_info is not None else get_continuo_head_info(continuo_dir, fetch=False)
    origin_sha = str(info.get("origin_sha") or "").strip()
    installed_sha = str(info.get("installed_sha") or "").strip()
    if origin_sha and installed_sha and info.get("up_to_date") is False:
        return {"triggered": False, "cno_sha": installed_sha, "reason": "cno_install_pending"}
    cur_sha = usable_cno_sha(info)
    pause_chk = check_ci_pause(conn, current_cno_sha=cur_sha, auto_clear=True)
    if pause_chk["paused"]:
        return {"triggered": False, "cno_sha": cur_sha, "reason": "ci_paused", "pause": pause_chk}
    if not cur_sha:
        return {"triggered": False, "cno_sha": "", "reason": "no_cno_sha"}

    row = conn.execute(
        "SELECT cno_sha FROM ci_runs WHERE cno_sha != '' ORDER BY started_at DESC LIMIT 1"
    ).fetchone()
    last_run_sha = str(row[0] or "") if row else ""
    if _same_sha(cur_sha, last_run_sha):
        return {"triggered": False, "cno_sha": cur_sha, "reason": "unchanged"}

    cutoff = datetime.fromtimestamp(time.time() - stale_running_sec, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    active = conn.execute(
        "SELECT uid FROM ci_runs WHERE status IN ('running', 'queued') AND COALESCE(NULLIF(updated_at, ''), started_at) >= ? LIMIT 1",
        (cutoff,),
    ).fetchone()
    if active:
        return {"triggered": False, "cno_sha": cur_sha, "reason": "run_in_flight", "active_run_uid": str(active[0])}

    state_dir.mkdir(parents=True, exist_ok=True)
    lock_path = state_dir / ".ci-auto-rerun.lock"
    stamp_path = state_dir / ".ci-auto-rerun.stamp"
    with open(lock_path, "a+") as lf:
        try:
            fcntl.flock(lf.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return {"triggered": False, "cno_sha": cur_sha, "reason": "locked"}
        try:
            if stamp_path.exists():
                lines = stamp_path.read_text().splitlines()
                prev_sha = lines[0].strip() if lines else ""
                if _same_sha(cur_sha, prev_sha):
                    return {"triggered": False, "cno_sha": cur_sha, "reason": "already_triggered"}
                if min_interval_sec > 0 and (time.time() - stamp_path.stat().st_mtime) < min_interval_sec:
                    return {"triggered": False, "cno_sha": cur_sha, "reason": "debounced"}
            cmd = [board_bin, "ci", "run", "--changed"]
            if os.environ.get("BOARD_CI_AUTO_FIX") != "0":
                cmd.append("--auto-fix")
            if spawn_fn is not None:
                spawn_fn(cmd)
            else:
                spawn_ci_runner(cmd, state_dir)
            stamp_path.write_text(f"{cur_sha}\n{now_utc()}\n")
            res: dict[str, Any] = {"triggered": True, "cno_sha": cur_sha, "cmd": cmd, "reason": "cno_advanced"}
            if pause_chk.get("auto_resumed"):
                res["auto_resumed"] = True
            return res
        finally:
            with contextlib.suppress(OSError):
                fcntl.flock(lf.fileno(), fcntl.LOCK_UN)


def spawn_ci_runner(cmd: list[str], state_dir: Path) -> subprocess.Popen:
    """Start a detached CI runner whose output, or crash, lands in STATE_DIR/ci-runner.log."""
    state_dir.mkdir(parents=True, exist_ok=True)
    with open(state_dir / "ci-runner.log", "a") as log:
        proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                                start_new_session=True,
                                env={**os.environ, "PYTHONFAULTHANDLER": "1", "PYTHONUNBUFFERED": "1"})
        log.write(f"== {now_utc()} runner {proc.pid} started: {' '.join(cmd)}\n")
    return proc


def run_ci_tick(
    conn: sqlite3.Connection,
    *,
    dry_run: bool = False,
    auto_fix: bool = False,
    skip_mix: bool = False,
    use_simq: bool = True,
    host: str = "",
    continuo_dir: Path | None = None,
    cache_root: Path | None = None,
    cno_bin: str = "cno",
    share_fn: Callable[..., int | None] | None = None,
    order_fn: Callable[..., dict[str, Any]] | None = None,
    conn_factory: Callable[[], sqlite3.Connection] | None = None,
    ops_worker: dict[str, Any] | None = None,
    hosts: list[dict[str, Any]] | None = None,
    parallel: bool = True,
    ops_exec_fn: Callable[..., dict[str, Any] | None] | None = None,
    peer_exec_fn: Callable[..., dict[str, Any] | None] | None = None,
    reconcile_remotes: bool = True,
    remote_probe_fn: Callable[[str], dict[str, Any]] | None = None,
    remote_probe_interval_sec: float = 0.0,
    code_fingerprint: tuple[tuple[str, int, int], ...] | None = None,
    reload_signal: list[bool] | None = None,
    ignore_pause: bool = False,
) -> list[dict[str, Any]]:
    """Incremental trigger: auto-promote pushed pending-remote repos, check continuo HEAD, and run lagging active projects."""
    if not dry_run:
        with contextlib.suppress(Exception):
            reap_orphan_running_runs(conn, local_host=host)
    if reconcile_remotes:
        reconcile_pending_remotes(
            conn,
            cache_root=cache_root,
            min_interval_sec=remote_probe_interval_sec,
            force=remote_probe_interval_sec <= 0,
            dry_run=dry_run,
            probe_fn=remote_probe_fn,
        )
    cdir = continuo_dir or default_continuo_dir()
    cno_info = get_continuo_head_info(cdir, fetch=False)
    head_sha = usable_cno_sha(cno_info)
    if not ignore_pause:
        pause_chk = check_ci_pause(conn, current_cno_sha=head_sha, auto_clear=not dry_run)
        if pause_chk["paused"]:
            return []
    targets: list[dict[str, Any]] = []
    for proj in list_projects(conn):
        if proj["status"] != "active":
            continue
        if head_sha and _same_sha(proj["last_cno_sha"], head_sha) and proj["last_status"] in ("pass", "skipped", "fail"):
            continue
        if not dry_run and active_run_for_project(conn, proj["slug"]) is not None:
            continue  # already has a live run: never queue a second one behind it (#309)
        targets.append(proj)
    if not targets:
        return []
    if parallel and not dry_run and conn_factory is not None and len(targets) > 1:
        return run_ci_parallel(
            conn_factory,
            [p["slug"] for p in targets],
            stage_by_slug={p["slug"]: p["stage"] for p in targets},
            changed_since_by_slug={p["slug"]: (p["last_cno_sha"] or "") for p in targets},
            trigger="tick",
            dry_run=dry_run,
            auto_fix=auto_fix,
            skip_mix=skip_mix,
            use_simq=use_simq,
            local_host=host or "homebase",
            continuo_dir=cdir,
            cache_root=cache_root,
            cno_bin=cno_bin,
            ops_worker=ops_worker,
            hosts=hosts,
            share_fn=share_fn,
            order_fn=order_fn,
            ops_exec_fn=ops_exec_fn,
            peer_exec_fn=peer_exec_fn,
            code_fingerprint=code_fingerprint,
            reload_signal=reload_signal,
            ignore_pause=ignore_pause,
        )
    results: list[dict[str, Any]] = []
    for proj in targets:
        if code_fingerprint is not None and code_changed_on_disk(code_fingerprint):
            if reload_signal is not None:
                reload_signal.append(True)
            break
        r = run_project_ci(
            conn,
            proj["slug"],
            stage=proj["stage"],
            trigger="tick",
            changed_since=proj["last_cno_sha"] or "",
            ignore_pause=ignore_pause,
            dry_run=dry_run,
            auto_fix=auto_fix,
            skip_mix=skip_mix,
            use_simq=use_simq,
            host=host,
            continuo_dir=cdir,
            cache_root=cache_root,
            cno_bin=cno_bin,
            share_fn=share_fn,
            order_fn=order_fn,
        )
        results.append(r)
    return results


# ---- Parametrizable Mix CI Fixer Config, Warm Slots, Wave Debounce, Clustering & Triage ----

CI_FIXER_DEFAULTS: dict[str, Any] = {
    "ci_fixer_slots": 3,
    "ci_fixer_triage_threshold": 3,
    "ci_fixer_debounce_s": 90,
    "ci_fixer_slot_root": "~/Projects",
    "ci_fixer_triage_model": "",
}

# key -> (field_name, env_var, kind, min_val, max_val)
CI_FIXER_SETTINGS_SPEC: dict[str, tuple[str, str, str, int | None, int | None]] = {
    "ci_fixer_slots": ("slots", "BOARD_CI_FIXER_SLOTS", "int", 0, 12),
    "ci_fixer_triage_threshold": ("triage_threshold", "BOARD_CI_FIXER_TRIAGE_THRESHOLD", "int", 0, 50),
    "ci_fixer_debounce_s": ("debounce_s", "BOARD_CI_FIXER_DEBOUNCE_S", "int", 0, 3600),
    "ci_fixer_slot_root": ("slot_root", "BOARD_CI_FIXER_SLOT_ROOT", "str", None, 300),
    "ci_fixer_triage_model": ("triage_model", "BOARD_CI_FIXER_TRIAGE_MODEL", "str", None, 120),
}


def validate_ci_fixer_setting(key: str, raw_value: str) -> str:
    """Validate and normalize a `ci_fixer_*` setting for `board setting`. Empty string resets to default."""
    if key not in CI_FIXER_SETTINGS_SPEC:
        raise ValueError(f"unknown CI fixer setting '{key}'")
    _, _, kind, lo, hi = CI_FIXER_SETTINGS_SPEC[key]
    val = " ".join(str(raw_value or "").split())
    if not val:
        return ""
    if kind == "int":
        if not val.isdecimal():
            raise ValueError(f"Between {lo} and {hi}")
        n = int(val)
        if (lo is not None and n < lo) or (hi is not None and n > hi):
            raise ValueError(f"Between {lo} and {hi}")
        return str(n)
    if hi is not None and len(val) > hi:
        raise ValueError(f"Up to {hi} characters")
    return val


def _read_settings_map(conn: sqlite3.Connection | None) -> dict[str, str]:
    if conn is None:
        return {}
    try:
        rows = conn.execute(
            "SELECT key, value FROM settings WHERE key LIKE 'ci_fixer_%'"
        ).fetchall()
        return {str(r["key"]): str(r["value"] or "") for r in rows}
    except sqlite3.OperationalError:
        return {}


def get_ci_fixer_config(
    conn: sqlite3.Connection | None = None,
    *,
    slots: int | None = None,
    triage_threshold: int | None = None,
    debounce_s: int | float | None = None,
    slot_root: str | Path | None = None,
    triage_model: str | None = None,
    env: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Resolve effective Mix CI fixer parameters with precedence: explicit override > env > settings table > default."""
    eff_env = os.environ if env is None else env
    db_settings = _read_settings_map(conn)
    overrides: dict[str, Any] = {
        "ci_fixer_slots": slots,
        "ci_fixer_triage_threshold": triage_threshold,
        "ci_fixer_debounce_s": int(round(float(debounce_s))) if debounce_s is not None else None,
        "ci_fixer_slot_root": str(slot_root) if slot_root is not None else None,
        "ci_fixer_triage_model": triage_model,
    }
    resolved: dict[str, Any] = {}
    sources: dict[str, str] = {}

    for key, (field, env_name, kind, lo, hi) in CI_FIXER_SETTINGS_SPEC.items():
        default_val = CI_FIXER_DEFAULTS[key]
        val: Any = default_val
        src = "default"

        db_raw = db_settings.get(key, "").strip()
        if db_raw:
            if kind == "int":
                with contextlib.suppress(ValueError):
                    parsed = int(db_raw)
                    if (lo is None or parsed >= lo) and (hi is None or parsed <= hi):
                        val = parsed
                        src = "setting"
            else:
                val = db_raw
                src = "setting"

        env_raw = (eff_env.get(env_name) or "").strip()
        if not env_raw and key == "ci_fixer_slots":
            # Honor legacy BOARD_CI_MAX_FIXERS only when BOARD_CI_FIXER_SLOTS is unset and no DB setting exists.
            legacy_raw = (eff_env.get("BOARD_CI_MAX_FIXERS") or "").strip()
            if legacy_raw and src == "default":
                env_raw = legacy_raw
        if env_raw:
            if kind == "int":
                with contextlib.suppress(ValueError):
                    parsed = int(env_raw)
                    if (lo is None or parsed >= lo) and (hi is None or parsed <= hi):
                        val = parsed
                        src = "env"
            else:
                val = env_raw
                src = "env"

        ov = overrides.get(key)
        if ov is not None:
            if kind == "int":
                parsed = int(ov)
                if lo is not None:
                    parsed = max(lo, parsed)
                if hi is not None:
                    parsed = min(hi, parsed)
                val = parsed
            else:
                val = str(ov).strip()
            src = "override"

        if field == "slot_root":
            val = str(Path(str(val or "~/Projects")).expanduser())
        resolved[field] = val
        sources[field] = src

    resolved["sources"] = sources
    return resolved


def fixer_slot_path(slot_num: int, slot_root: str | Path | None = None) -> Path:
    root = Path(str(slot_root or CI_FIXER_DEFAULTS["ci_fixer_slot_root"])).expanduser()
    return root / f"continuo-ci-slot-{int(slot_num)}"


def _slot_lock_path(slot_root: str | Path | None = None, lock_dir: Path | None = None) -> Path:
    base = Path(lock_dir).expanduser() if lock_dir is not None else Path(str(slot_root or CI_FIXER_DEFAULTS["ci_fixer_slot_root"])).expanduser()
    base.mkdir(parents=True, exist_ok=True)
    return base / ".ci-fixer-slots.lock"


@contextlib.contextmanager
def _fixer_slot_flock(slot_root: str | Path | None = None, lock_dir: Path | None = None):
    lp = _slot_lock_path(slot_root=slot_root, lock_dir=lock_dir)
    with open(lp, "a+") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        try:
            yield lp
        finally:
            with contextlib.suppress(OSError):
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def _db_is_temp_path(conn: sqlite3.Connection | None) -> bool:
    if conn is None:
        return True
    try:
        row = conn.execute("PRAGMA database_list").fetchone()
        db_file = str(row[2] or "") if row and len(row) >= 3 else ""
    except sqlite3.Error:
        return True
    if not db_file or db_file == ":memory:":
        return True
    norm = os.path.realpath(db_file)
    tmp_roots = {
        os.path.realpath(tempfile.gettempdir()),
        os.path.realpath("/tmp"),
        os.path.realpath("/private/tmp"),
    }
    return any(norm.startswith(tr + os.sep) or norm == tr for tr in tmp_roots)


def reconcile_fixer_slots(
    conn: sqlite3.Connection,
    *,
    host: str = "homebase",
    live_workers: set[str] | list[dict[str, Any]] | None = None,
    open_order_ids: set[int] | None = None,
) -> list[int]:
    """Reclaim any busy warm fixer slot whose order is closed/missing or whose worker exited."""
    ensure_ci_schema(conn)
    rows = conn.execute(
        "SELECT slot_num, worker, order_id FROM ci_fixer_slots WHERE host = ? AND status = 'busy'",
        (host,),
    ).fetchall()
    if not rows:
        return []

    live_set: set[str] | None = None
    if live_workers is not None:
        live_set = set()
        for item in live_workers:
            if isinstance(item, str):
                live_set.add(item)
                if item.startswith("w-"):
                    live_set.add(item[2:])
            elif isinstance(item, dict):
                for k in ("session", "name"):
                    v = str(item.get(k) or "").strip()
                    if v:
                        live_set.add(v)
                        if v.startswith("w-"):
                            live_set.add(v[2:])

    active_oids = open_order_ids
    if active_oids is None:
        active_oids = {
            int(o["id"])
            for o in _load_open_orders_from_conn(conn)
            if o.get("id") is not None
        }

    reclaimed: list[int] = []
    ts = now_utc()
    for r in rows:
        snum = int(r["slot_num"])
        oid = r["order_id"]
        wname = str(r["worker"] or "").strip()
        wshort = wname[2:] if wname.startswith("w-") else wname
        order_alive = oid is not None and int(oid) in active_oids
        worker_alive = (
            True
            if (live_set is None or not wname)
            else (wname in live_set or wshort in live_set)
        )
        # Reclaim if its linked order is closed/cancelled/delivered, OR if a known worker exited.
        if (oid is not None and not order_alive) or (wname and live_set is not None and not worker_alive):
            conn.execute(
                """UPDATE ci_fixer_slots
                   SET status = 'free', worker = '', order_id = NULL, cluster_key = '',
                       released_at = ?, updated_at = ?
                   WHERE host = ? AND slot_num = ?""",
                (ts, ts, host, snum),
            )
            reclaimed.append(snum)
    if reclaimed:
        conn.commit()
    return reclaimed


def list_fixer_slots(
    conn: sqlite3.Connection,
    *,
    host: str = "homebase",
    max_slots: int | None = None,
    slot_root: str | Path | None = None,
    live_workers: set[str] | list[dict[str, Any]] | None = None,
    open_order_ids: set[int] | None = None,
    reconcile: bool = True,
) -> list[dict[str, Any]]:
    """Return status for warm build worktree slots 1..K on `host`."""
    ensure_ci_schema(conn)
    cfg = get_ci_fixer_config(conn, slots=max_slots, slot_root=slot_root)
    k = max(0, int(cfg["slots"]))
    sroot = Path(cfg["slot_root"])
    if reconcile:
        reconcile_fixer_slots(conn, host=host, live_workers=live_workers, open_order_ids=open_order_ids)
    by_num = {
        int(r["slot_num"]): dict(r)
        for r in conn.execute("SELECT * FROM ci_fixer_slots WHERE host = ? ORDER BY slot_num ASC", (host,)).fetchall()
    }
    out: list[dict[str, Any]] = []
    for n in range(1, k + 1):
        row = by_num.get(n) or {}
        spath = Path(str(row.get("worktree_path") or fixer_slot_path(n, sroot)))
        exists = spath.is_dir() and (spath / ".git").exists()
        has_build = (spath / "build").is_dir()
        has_venv = (spath / ".venv").is_dir()
        out.append({
            "host": host,
            "slot_num": n,
            "worktree_path": str(spath),
            "status": str(row.get("status") or "free"),
            "worker": str(row.get("worker") or ""),
            "order_id": row.get("order_id"),
            "cluster_key": str(row.get("cluster_key") or ""),
            "cno_sha": str(row.get("cno_sha") or ""),
            "acquired_at": str(row.get("acquired_at") or ""),
            "released_at": str(row.get("released_at") or ""),
            "exists": exists,
            "has_build": has_build,
            "has_venv": has_venv,
        })
    return out


def reset_fixer_slot(
    slot_path: Path | str,
    continuo_dir: Path | str,
    *,
    fetch: bool = True,
    git_fn: Callable[[list[str]], subprocess.CompletedProcess] | None = None,
) -> dict[str, Any]:
    """Create or reset warm build slot worktree at `origin/main` while preserving `build/` and `.venv/`."""
    spath = Path(slot_path).expanduser().resolve()
    cdir = Path(continuo_dir).expanduser().resolve()
    if not cdir.is_dir():
        raise RuntimeError(f"continuo repo not found: {cdir}")

    def _git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
        cmd = ["git", "-C", str(repo), *args]
        if git_fn is not None:
            res = git_fn(cmd)
        else:
            env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
            res = subprocess.run(cmd, capture_output=True, text=True, env=env, timeout=120)
        if check and res.returncode != 0:
            err = (res.stderr or res.stdout or f"exit {res.returncode}").strip()[:240]
            raise RuntimeError(f"git {' '.join(args[:3])} failed in {repo}: {err}")
        return res

    has_origin = _git(cdir, "remote", "get-url", "origin", check=False).returncode == 0
    if fetch and has_origin:
        _git(cdir, "fetch", "origin", "--quiet", check=False)

    ref = "origin/main" if _git(cdir, "rev-parse", "--verify", "--quiet", "origin/main", check=False).returncode == 0 else "HEAD"
    created = False

    if not (spath / ".git").exists():
        spath.parent.mkdir(parents=True, exist_ok=True)
        if spath.exists() and not any(spath.iterdir()):
            spath.rmdir()
        # Prune stale git worktree records pointing to this path if any
        _git(cdir, "worktree", "prune", check=False)
        _git(cdir, "worktree", "add", "--detach", str(spath), ref, check=True)
        created = True
    else:
        if fetch and has_origin:
            _git(spath, "fetch", "origin", "--quiet", check=False)
        slot_ref = "origin/main" if _git(spath, "rev-parse", "--verify", "--quiet", "origin/main", check=False).returncode == 0 else "HEAD"
        _git(spath, "checkout", "--force", "--detach", slot_ref, check=True)
        _git(spath, "reset", "--hard", slot_ref, check=True)
        _git(spath, "clean", "-fd", "--exclude=build", "--exclude=.venv", check=True)

    r_sha = _git(spath, "rev-parse", "--short=12", "HEAD", check=False)
    head_sha = (r_sha.stdout or "").strip()
    return {
        "worktree_path": str(spath),
        "created": created,
        "ref": ref,
        "cno_sha": head_sha,
        "build_preserved": (spath / "build").is_dir(),
        "venv_preserved": (spath / ".venv").is_dir(),
    }


def acquire_fixer_slot(
    conn: sqlite3.Connection,
    *,
    host: str = "homebase",
    max_slots: int | None = None,
    slot_root: str | Path | None = None,
    continuo_dir: Path | str | None = None,
    worker: str = "",
    order_id: int | None = None,
    cluster_key: str = "",
    live_workers: set[str] | list[dict[str, Any]] | None = None,
    open_order_ids: set[int] | None = None,
    prepare_worktree: bool = False,
    fetch: bool = True,
    lock_dir: Path | None = None,
    git_fn: Callable[[list[str]], subprocess.CompletedProcess] | None = None,
) -> dict[str, Any] | None:
    """Atomically reserve the lowest free warm fixer slot (1..K), optionally preparing/resetting its worktree."""
    ensure_ci_schema(conn)
    cfg = get_ci_fixer_config(conn, slots=max_slots, slot_root=slot_root)
    k = max(0, int(cfg["slots"]))
    if k <= 0:
        return None
    sroot = Path(cfg["slot_root"])

    chosen: dict[str, Any] | None = None
    with _fixer_slot_flock(slot_root=sroot, lock_dir=lock_dir):
        reconcile_fixer_slots(conn, host=host, live_workers=live_workers, open_order_ids=open_order_ids)
        busy_nums = {
            int(r["slot_num"])
            for r in conn.execute(
                "SELECT slot_num FROM ci_fixer_slots WHERE host = ? AND status = 'busy'",
                (host,),
            ).fetchall()
        }
        free_num = next((n for n in range(1, k + 1) if n not in busy_nums), None)
        if free_num is None:
            return None
        spath = fixer_slot_path(free_num, sroot)
        ts = now_utc()
        conn.execute(
            """INSERT INTO ci_fixer_slots (
                host, slot_num, worktree_path, status, worker, order_id, cluster_key,
                cno_sha, acquired_at, released_at, updated_at
            ) VALUES (?, ?, ?, 'busy', ?, ?, ?, '', ?, '', ?)
            ON CONFLICT(host, slot_num) DO UPDATE SET
                worktree_path=excluded.worktree_path,
                status='busy',
                worker=excluded.worker,
                order_id=excluded.order_id,
                cluster_key=excluded.cluster_key,
                acquired_at=excluded.acquired_at,
                updated_at=excluded.updated_at""",
            (host, free_num, str(spath), worker, order_id, cluster_key, ts, ts),
        )
        conn.commit()
        chosen = {
            "host": host,
            "slot_num": free_num,
            "worktree_path": str(spath),
            "status": "busy",
            "worker": worker,
            "order_id": order_id,
            "cluster_key": cluster_key,
            "cno_sha": "",
            "acquired_at": ts,
            "prepared": False,
            "build_preserved": (spath / "build").is_dir(),
            "venv_preserved": (spath / ".venv").is_dir(),
        }

    if prepare_worktree and chosen is not None:
        cdir = Path(continuo_dir).expanduser() if continuo_dir is not None else default_continuo_dir()
        try:
            prep = reset_fixer_slot(chosen["worktree_path"], cdir, fetch=fetch, git_fn=git_fn)
            chosen["prepared"] = True
            chosen["cno_sha"] = prep.get("cno_sha") or ""
            chosen["created"] = bool(prep.get("created"))
            chosen["build_preserved"] = bool(prep.get("build_preserved"))
            chosen["venv_preserved"] = bool(prep.get("venv_preserved"))
            conn.execute(
                "UPDATE ci_fixer_slots SET cno_sha = ?, updated_at = ? WHERE host = ? AND slot_num = ?",
                (chosen["cno_sha"], now_utc(), host, chosen["slot_num"]),
            )
            conn.commit()
        except Exception:
            release_fixer_slot(conn, host=host, slot_num=chosen["slot_num"], lock_dir=lock_dir, slot_root=sroot)
            raise

    return chosen


def release_fixer_slot(
    conn: sqlite3.Connection,
    *,
    host: str = "homebase",
    slot_num: int | None = None,
    order_id: int | None = None,
    worker: str = "",
    reset_worktree: bool = False,
    continuo_dir: Path | str | None = None,
    slot_root: str | Path | None = None,
    fetch: bool = False,
    lock_dir: Path | None = None,
    git_fn: Callable[[list[str]], subprocess.CompletedProcess] | None = None,
) -> list[dict[str, Any]]:
    """Release busy warm slot(s) matching slot_num, order_id, or worker, optionally resetting worktree."""
    ensure_ci_schema(conn)
    conds = ["host = ?"]
    params: list[Any] = [host]
    if slot_num is not None:
        conds.append("slot_num = ?")
        params.append(int(slot_num))
    elif order_id is not None:
        conds.append("order_id = ?")
        params.append(int(order_id))
    elif worker:
        w = worker.strip()
        w_alt = w[2:] if w.startswith("w-") else f"w-{w}"
        conds.append("(worker = ? OR worker = ?)")
        params.extend([w, w_alt])
    else:
        return []

    cfg = get_ci_fixer_config(conn, slot_root=slot_root)
    sroot = Path(cfg["slot_root"])
    released: list[dict[str, Any]] = []
    with _fixer_slot_flock(slot_root=sroot, lock_dir=lock_dir):
        rows = conn.execute(
            f"SELECT * FROM ci_fixer_slots WHERE {' AND '.join(conds)}",
            tuple(params),
        ).fetchall()
        ts = now_utc()
        for r in rows:
            snum = int(r["slot_num"])
            spath = str(r["worktree_path"] or fixer_slot_path(snum, sroot))
            reset_info: dict[str, Any] | None = None
            if reset_worktree and Path(spath).is_dir() and (Path(spath) / ".git").exists():
                cdir = Path(continuo_dir).expanduser() if continuo_dir is not None else default_continuo_dir()
                with contextlib.suppress(Exception):
                    reset_info = reset_fixer_slot(spath, cdir, fetch=fetch, git_fn=git_fn)
            conn.execute(
                """UPDATE ci_fixer_slots
                   SET status = 'free', worker = '', order_id = NULL, cluster_key = '',
                       cno_sha = COALESCE(NULLIF(?, ''), cno_sha),
                       released_at = ?, updated_at = ?
                   WHERE host = ? AND slot_num = ?""",
                (str((reset_info or {}).get("cno_sha") or ""), ts, ts, host, snum),
            )
            released.append({
                "host": host,
                "slot_num": snum,
                "worktree_path": spath,
                "previous_worker": str(r["worker"] or ""),
                "previous_order_id": r["order_id"],
                "reset": reset_info,
            })
        if rows:
            conn.commit()
    return released


# ---- Root-cause grouping, live owner resolution, autonomous fixer sweep, and parallel runners ----

_PROJECT_ONLY_ASSERTIONS = {"hand_mix_fx", "hand_mix_lanes"}
_CI_ROOT_CAUSE_RE = re.compile(r"ci-root-cause:([^\s,;]+)")
_CI_FP_RE = re.compile(r"ci-fp:([^\s,;]+)")
_FIXER_NOTE_MARKERS = ("ci-root-cause:", "auto-dispatched from ci_run")


def extract_concise_error(detail: str) -> str:
    """Extract the actionable error line from cno/simq stderr instead of opaque progress noise."""
    raw = (detail or "").strip()
    if not raw:
        return ""
    lines = [ln.strip() for ln in raw.splitlines() if ln.strip()]
    for ln in reversed(lines):
        if re.match(r"simq: #\d+ stopped: ", ln):
            return ln[:160]
    # Prefer explicit `cno: <err>` or timeout/error lines over progress ticks (`simq: #N running`, `% left`)
    for ln in reversed(lines):
        low = ln.lower()
        if "ran past " in low or "timed out" in low:
            # Pair timeout with last progress context if present (e.g. "solving unbleed on Voc")
            ctx = next((re.sub(r"^(?:cno:\s*)?", "", x).split(":", 1)[0].strip() for x in reversed(lines) if "solving " in x.lower() or "separating " in x.lower()), "")
            return f"{ln} ({ctx})"[:160] if ctx else ln[:160]
    _PROGRESS_PREFIXES = (
        "cno: mix: before:",
        "cno: mix: [",
        "cno: mix: done",
        "cno: separate: running",
        "cno: separate: done",
    )
    for ln in reversed(lines):
        low = ln.lower()
        if low.startswith("cno:") and not any(low.startswith(p) for p in _PROGRESS_PREFIXES) and not any(
            tok in low for tok in ("realtime", "% left", "solving ")
        ):
            return ln[:160]
    for ln in reversed(lines):
        low = ln.lower()
        if any(tok in low for tok in ("error:", "failed", "not found", "missing", "no mix goals")):
            return ln[:160]
    # Fallback: last non-simq-wrapper line
    for ln in reversed(lines):
        if not ln.lower().startswith("simq: #"):
            return ln[:160]
    return lines[-1][:160]


def make_fix_fingerprint(group_key: str, cno_sha: str, project_shas: list[str]) -> str:
    """Deterministic fingerprint for anti-infinite-loop protection per (root_cause, cno_sha, project_shas)."""
    c_short = (cno_sha or "").strip().lower()[:7] or "none"
    p_sig = ",".join(sorted({(s or "").strip().lower()[:12] for s in project_shas if (s or "").strip()})) or "none"
    return f"{group_key}@{c_short}@{p_sig}"


def _order_fingerprints(order: dict[str, Any]) -> set[str]:
    note = str(order.get("note") or "")
    return {m.group(1).strip() for m in _CI_FP_RE.finditer(note) if m.group(1).strip()}


def _load_all_ci_fixer_orders(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """Return historical CI fixer orders (including delivered/cancelled) for anti-loop & post-fix checks."""
    try:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(orders)").fetchall()}
        deliv_col = "delivered_at" if "delivered_at" in cols else "'' AS delivered_at"
        rows = conn.execute(
            f"""SELECT id, status, note, title, created_at, updated_at, {deliv_col} FROM orders
                WHERE note LIKE '%ci-fp:%' OR note LIKE '%ci-root-cause:%' OR note LIKE '%auto-dispatched from ci_run%'
                ORDER BY id DESC LIMIT 200"""
        ).fetchall()
        return [dict(r) for r in rows]
    except sqlite3.OperationalError:
        return []


def classify_failure_group(
    proj: dict[str, Any],
    run: dict[str, Any] | None,
    assertions: list[dict[str, Any]],
) -> dict[str, Any]:
    """Deterministically group a red CI build by (is_upstream, assertion_signature, error_class, scope)."""
    slug = str(proj.get("slug") or "")
    failed = [a for a in assertions if not a.get("ok")]
    fail_ids = sorted({str(a.get("assertion_id") or a.get("id") or "unknown") for a in failed})
    raw_details = "\n".join(str(a.get("detail") or "") for a in failed if a.get("detail"))
    concise_err = extract_concise_error(raw_details) if raw_details else extract_concise_error(
        str((run or {}).get("summary") or proj.get("last_summary") or "")
    )
    details = raw_details.lower()
    summary = str((run or {}).get("summary") or proj.get("last_summary") or "").lower()
    combined = f"{details} {summary}"

    if (
        (run is not None and str(run.get("status") or "") == "skipped")
        or (not fail_ids and any(tok in summary for tok in ("no dsp/mix changes since", "unaffected subsystems (")))
    ):
        return {
            "key": "infra:skipped_no_changes",
            "kind": "infra_skipped",
            "scope": "infra",
            "error_class": "infra_skipped",
            "assertion_signature": "skipped",
            "is_upstream": False,
            "skip_sweep": True,
            "label": "skipped (no DSP/mix changes)",
            "concise_error": concise_err,
            "assertions": ["skipped"],
        }
    if "refusing to start cno on stale build" in combined or "behind origin/main" in combined:
        return {
            "key": "infra:stale_cno_install",
            "kind": "infra_stale_cno",
            "scope": "infra",
            "error_class": "infra_stale_cno",
            "assertion_signature": "+".join(fail_ids) or "cno_mix_error",
            "is_upstream": False,
            "skip_sweep": True,
            "label": "waiting for local cno install",
            "concise_error": concise_err,
            "assertions": fail_ids or ["cno_mix_error"],
        }
    if any(tok in combined for tok in ("git fetch", "git clone", "'git'", "could not resolve host", "unable to access")):
        return {
            "key": "infra:git_fetch_error",
            "kind": "infra_git",
            "scope": "infra",
            "error_class": "infra_git",
            "assertion_signature": "+".join(fail_ids) or "ci_harness_error",
            "is_upstream": False,
            "skip_sweep": True,
            "label": "transient git fetch error",
            "concise_error": concise_err,
            "assertions": fail_ids or ["ci_harness_error"],
        }
    if any(tok in combined for tok in ("database is locked", "database table is locked", "operationalerror: database")):
        return {
            "key": "infra:sqlite_locked",
            "kind": "infra_sqlite",
            "scope": "infra",
            "error_class": "infra_sqlite",
            "assertion_signature": "+".join(fail_ids) or "ci_harness_error",
            "is_upstream": False,
            "skip_sweep": True,
            "label": "transient sqlite lock",
            "concise_error": concise_err,
            "assertions": fail_ids or ["ci_harness_error"],
        }
    if "no mix goals set" in combined:
        return {
            "key": f"project:{slug}:no_mix_goals",
            "kind": "project_config",
            "scope": "project_only",
            "error_class": "no_mix_goals",
            "assertion_signature": "+".join(fail_ids) or "cno_mix_error",
            "is_upstream": False,
            "label": "no mix goals set",
            "concise_error": concise_err,
            "assertions": fail_ids or ["cno_mix_error"],
        }
    if "refusing to mix over legacy hand mix state" in combined:
        return {
            "key": f"project:{slug}:hand_mix_provenance",
            "kind": "project_mix",
            "scope": "project_only",
            "error_class": "hand_mix_provenance",
            "assertion_signature": "+".join(fail_ids) or "cno_mix_error",
            "is_upstream": False,
            "label": "legacy hand mix state (run cno reset)",
            "concise_error": concise_err,
            "assertions": fail_ids or ["cno_mix_error"],
        }
    if any(tok in combined for tok in ("ran past ", "timed out", "exit 124")) and any(
        tok in combined for tok in ("waiting for gpu lock", "cno-separate.lock")
    ):
        return {
            "key": "infra:gpu_lock_contention",
            "kind": "infra_gpu_lock",
            "scope": "infra",
            "error_class": "infra_gpu_lock",
            "assertion_signature": "+".join(fail_ids) or "cno_mix_error",
            "is_upstream": False,
            "skip_sweep": True,
            "label": "transient GPU-lock contention timeout",
            "concise_error": concise_err,
            "assertions": fail_ids or ["cno_mix_error"],
        }
    _simq_waiting = bool(re.search(r"simq:\s*#\d+\s+waiting\b", combined)) or "held back:" in combined
    _cno_err_in_detail = bool(re.search(r"(?:^|\n)\s*cno:", details)) or "traceback" in details
    if "ran past " not in combined and (
        any(tok in combined for tok in (
            "was removed from the queue", "ran 0s, exit 75", "simq was killed",
            "stopped: somebody took it out of the queue",
        ))
        or (
            _simq_waiting
            and (any(tok in combined for tok in ("timed out", "exit 124")) or not _cno_err_in_detail)
        )
    ):
        return {
            "key": "infra:simq_queue_timeout",
            "kind": "infra_simq_queue",
            "scope": "infra",
            "error_class": "infra_simq_queue",
            "assertion_signature": "+".join(fail_ids) or "cno_mix_error",
            "is_upstream": False,
            "skip_sweep": True,
            "label": "simq queue wait timeout before cno started",
            "concise_error": concise_err,
            "assertions": fail_ids or ["cno_mix_error"],
        }
    if "ci_harness_error" not in fail_ids and any(tok in combined for tok in ("ran past ", "timed out", "exit 124")):
        return {
            "key": "upstream:cno_mix_timeout",
            "kind": "upstream_perf",
            "scope": "upstream",
            "error_class": "timeout",
            "assertion_signature": "cno_mix_timeout",
            "is_upstream": True,
            "label": "cno mix timeout",
            "concise_error": concise_err,
            "assertions": fail_ids or ["cno_mix_error"],
        }
    if fail_ids and set(fail_ids).issubset(_PROJECT_ONLY_ASSERTIONS):
        sig = "+".join(fail_ids)
        return {
            "key": f"project:{slug}:{sig}",
            "kind": "project_mix",
            "scope": "project_only",
            "error_class": "project_assertion",
            "assertion_signature": sig,
            "is_upstream": False,
            "label": ", ".join(fail_ids),
            "concise_error": concise_err,
            "assertions": fail_ids,
        }
    upstream_ids = [aid for aid in fail_ids if aid not in _PROJECT_ONLY_ASSERTIONS]
    if upstream_ids:
        # Primary shared root cause: group projects hitting the same upstream assertion set
        # (or common balance/solver failure) into one upstream cno fix order.
        if "verify_balance_miss" in upstream_ids and set(upstream_ids).issubset({"verify_balance_miss", "solver_verify_mismatch"}):
            sig = "verify_balance_miss"
            key = "upstream:verify_balance_miss"
            lbl = "verify_balance_miss"
            err_cls = "balance_miss"
        else:
            sig = "+".join(upstream_ids)
            key = f"upstream:{sig}"
            lbl = ", ".join(upstream_ids[:3])
            err_cls = "cno_mix_error" if "cno_mix_error" in upstream_ids else (
                "cno_check_error" if "cno_check_error" in upstream_ids else "upstream_dsp"
            )
        return {
            "key": key,
            "kind": "upstream_dsp",
            "scope": "upstream",
            "error_class": err_cls,
            "assertion_signature": sig,
            "is_upstream": True,
            "label": lbl,
            "concise_error": concise_err,
            "assertions": upstream_ids,
        }
    return {
        "key": f"project:{slug}:build_error",
        "kind": "build_error",
        "scope": "project_only",
        "error_class": "build_error",
        "assertion_signature": "build_error",
        "is_upstream": False,
        "label": "build error",
        "concise_error": concise_err,
        "assertions": fail_ids or ["build_error"],
    }


def _project_match_tokens(proj: dict[str, Any]) -> tuple[list[str], list[str]]:
    """Return (identity_tokens, exact_artifact_tokens) for unambiguous project-to-order matching.

    identity_tokens (slug, name, repo tail) match against an order's primary identity
    fields (room, worker, worktree, title, verify_cmd).
    exact_artifact_tokens (repo basename, project filename/stem) are specific enough
    to also match in the order's deliverable without cross-project false positives.
    """
    ident_raw: list[str] = []
    exact_raw: list[str] = []
    slug = str(proj.get("slug") or "").strip().lower()
    if slug:
        ident_raw.append(slug)
        if "-" in slug:
            ident_raw.append(slug.replace("-", " "))
    name = str(proj.get("name") or "").strip().lower()
    if len(name) >= 4:
        ident_raw.append(name)
    repo = str(proj.get("repo") or "").strip().lower()
    if "/" in repo:
        repo_base = repo.split("/", 1)[1]
        exact_raw.append(repo_base)
        ident_raw.append(repo_base)
        m_dated = re.match(r"^music-\d{4}-\d{2}-\d{2}-(.+)$", repo_base)
        if m_dated:
            tail = m_dated.group(1)
            ident_raw.append(tail)
            ident_raw.append(repo_base[len("music-"):])
            exact_raw.append(repo_base[len("music-"):])
    pfile = str(proj.get("project_file") or "").strip().lower()
    if pfile:
        fname = Path(pfile).name.strip().lower()
        stem = Path(pfile).stem.strip().lower()
        if len(fname) >= 6:
            exact_raw.append(fname)
            ident_raw.append(fname)
        if len(stem) >= 5 and stem not in ("remix", "master", "album", "project"):
            exact_raw.append(stem)
            ident_raw.append(stem)
    deliver_share = str(proj.get("deliver_share") or "").strip().lower()
    if len(deliver_share) >= 4 and deliver_share not in ("masters", "album"):
        ident_raw.append(deliver_share)

    stop = {"music", "remix", "master", "album", "video", "audio", "tours-songs"}

    def _clean(items: list[str]) -> list[str]:
        seen: set[str] = set()
        out: list[str] = []
        for tok in sorted(items, key=len, reverse=True):
            t = tok.strip()
            if len(t) < 4 or t in seen or t in stop:
                continue
            seen.add(t)
            out.append(t)
        return out

    return (_clean(ident_raw), _clean(exact_raw))


def _token_in_text(token: str, text: str) -> bool:
    if not token or not text:
        return False
    return re.search(rf"(?<![a-z0-9]){re.escape(token)}(?![a-z0-9])", text) is not None


def _is_ci_fixer_order(order: dict[str, Any]) -> bool:
    note = str(order.get("note") or "").lower()
    title = str(order.get("title") or "").lower()
    return any(m in note for m in _FIXER_NOTE_MARKERS) or title.startswith("mix ci red")


def norm_project_tokens(text: str) -> tuple[str, str]:
    """Return (ascii_spaced, ascii_compact) for accent- and punctuation-insensitive matching."""
    folded = unicodedata.normalize("NFKD", text or "").encode("ascii", "ignore").decode("ascii").lower()
    spaced = re.sub(r"[^a-z0-9]+", " ", folded).strip()
    compact = spaced.replace(" ", "")
    return spaced, compact


_DATE_PREFIX_RE = re.compile(r"^\s*\d{4}-\d{2}-\d{2}[\s_-]*")


def _ci_project_keys(r) -> set[str]:
    """Normalized (spaced) names a registered ci_projects row answers to; drives 100% from the registry."""
    keys: set[str] = set()

    def add(raw: str) -> None:
        raw = _DATE_PREFIX_RE.sub("", (raw or "").strip())
        raw = re.sub(r"\.(cno|json|toml|ya?ml)$", "", raw, flags=re.I)
        sp, comp = norm_project_tokens(raw)
        if len(comp) >= 4:
            keys.add(sp)

    add(str(r["slug"] or ""))
    add(str(r["name"] or ""))
    add(Path(str(r["project_file"] or "")).stem)
    repo = str(r["repo"] or "").rsplit("/", 1)[-1]
    add(re.sub(r"^music-", "", repo, flags=re.I))
    return keys


def project_hits(rows, text: str) -> dict[str, str]:
    """slug -> longest matched key for rows whose key appears word-bounded in text."""
    hs, _ = norm_project_tokens(text or "")
    if not hs:
        return {}
    hits: dict[str, str] = {}
    for r in rows:
        best = ""
        for k in _ci_project_keys(r):
            if _token_in_text(k, hs) and len(k) > len(best):
                best = k
        if best:
            hits[str(r["slug"])] = best
    # a project whose matched key is a word-subset of another hit's key is shadowed (leuven vs leuven cd)
    # and two projects in one .cno share its file name: the one whose own slug it is wins
    own = {norm_project_tokens(slug)[0] for slug in hits}
    out = {}
    for slug, k in hits.items():
        kw = set(k.split())
        if k in own and norm_project_tokens(slug)[0] != k:
            continue
        if any(o != slug and k != ok and kw < set(ok.split()) for o, ok in hits.items()):
            continue
        out[slug] = k
    return out


_SOUND_TASK_RE = re.compile(
    r"\b(reverbs?|halls?|rooms?|bloom|(?:pre-?)?delay(?:ed|s)?|reflections?|balance|dynamics?|ducking|compress\w*|"
    r"loud\w*|quiet\w*|congest\w*|stereo|cent(?:er|re)|distance|presence|harsh\w*|dull|bright\w*|boomy?|resonances?|"
    r"eq|bleed|unbleed|crossfades?|retouch|noise|clicks?|voc|vox|voices?|vocals?|re-?mix|remaster)\b", re.I)
_ALBUM_TASK_RE = re.compile(r"\b(albums?|(?:whole|full|entire) (?:record|recording|cd)|publish\w*|stage c)\b", re.I)


def _task_label(order: dict[str, Any]) -> str:
    return f"#{order['id']} ({textwrap.shorten(str(order['title']), 80, placeholder='...')})"


def _is_sound_task(order: dict[str, Any]) -> bool:
    """Will finishing this task change how its recording sounds? A red-CI fixer does not count: it repairs the run itself."""
    if _is_ci_fixer_order(order):
        return False
    title = str(order.get("title") or "")
    if title.startswith("Mix feedback (") or _SOUND_TASK_RE.search(title):
        return True
    first = str(order.get("ben_words") or "").strip().split("\n", 1)[0]
    return first.startswith("Mix CI feedback:") and "(approved)" not in first and not _ALBUM_TASK_RE.search(title)


def _task_projects(projects: list[dict[str, Any]], order: dict[str, Any]) -> set[str]:
    text = f"{order.get('title') or ''}\n{Path(str(order.get('worktree') or '')).name}"
    return set(project_hits(projects, text))


def sound_tasks(conn: sqlite3.Connection, slug: str) -> list[dict[str, Any]]:
    """Unfinished tasks that will change how this recording sounds, so an album made before them is made twice."""
    projects = list_projects(conn)
    return [o for o in _load_open_orders_from_conn(conn) if _is_sound_task(o) and slug in _task_projects(projects, o)]


def album_hold(conn: sqlite3.Connection, slug: str, stage: str, *, for_order: int | None = None) -> str:
    """Why a full album may not start yet, or "". FOR_ORDER is the task that is itself making this album."""
    if stage != "c":
        return ""
    waits = [o for o in sound_tasks(conn, slug) if int(o["id"]) != for_order]
    return "waiting for " + ", ".join(_task_label(o) for o in waits) if waits else ""


def same_recording_pairs(conn: sqlite3.Connection, *, order_id: int | None = None) -> list[dict[str, Any]]:
    """Each album or publish that runs while another task will change the same recording's sound.

    With ORDER_ID, only the pairs that task is part of, and its own album counts before it starts.
    """
    projects = list_projects(conn)
    orders = _load_open_orders_from_conn(conn)
    albums: dict[str, dict[str, Any]] = {}
    for p in projects:
        run = active_run_for_project(conn, p["slug"])
        if run is not None and run["stage"] == "c":
            albums[p["slug"]] = {"key": f"run {run['uid']}", "id": None, "what": "its full album mix"}
    for o in orders:
        if (o["status"] == "running" or o["id"] == order_id) and _ALBUM_TASK_RE.search(o["title"]) and not _is_ci_fixer_order(o):
            for slug in _task_projects(projects, o):
                albums[slug] = {"key": f"#{o['id']}", "id": o["id"], "what": _task_label(o), "status": o["status"]}
    names = {p["slug"]: p["name"] for p in projects}
    pairs = []
    for slug, album in albums.items():
        verb = "is running" if album.get("status", "running") == "running" else "is planned"
        for o in orders:
            if o["id"] == album["id"] or not _is_sound_task(o) or slug not in _task_projects(projects, o):
                continue
            if order_id is not None and order_id not in (o["id"], album["id"]):
                continue
            pairs.append({
                "slug": slug, "album": album["key"], "order_id": o["id"],
                "line": f"{names[slug]}: {album['what']} {verb}, and {_task_label(o)} would make it be done again",
            })
    return pairs


_MUSIC_CONTEXT_TOKENS = (
    "cno", "continuo", "music", "mix", "master", "recital", "concert", "album", "cd",
    "reverb", "hall", "unbleed", "audio", "stem", "vocal", "organ", "piano", "violin",
    "fortepiano", "track", "take", "recording",
)


def _order_is_music_related(order: dict[str, Any], ident_blob: str) -> bool:
    if _is_ci_fixer_order(order):
        return True
    room = str(order.get("room") or "").strip().lower()
    if room.startswith(("202", "music", "continuo")):
        return True
    return any(_token_in_text(tok, ident_blob) for tok in _MUSIC_CONTEXT_TOKENS)


def _order_root_cause_keys(order: dict[str, Any]) -> set[str]:
    note = str(order.get("note") or "")
    return {m.group(1).strip() for m in _CI_ROOT_CAUSE_RE.finditer(note) if m.group(1).strip()}


def _build_owner_dict(
    order: dict[str, Any],
    *,
    kind: str,
    workers_by_name: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    raw_worker = str(order.get("worker") or "").strip()
    wshort = raw_worker[2:] if raw_worker.startswith("w-") else raw_worker
    live_w = workers_by_name.get(wshort) or workers_by_name.get(raw_worker)
    status = str(order.get("effective_status") or order.get("status") or "open")
    parked = bool(live_w.get("parked") or live_w.get("state") == "parked") if live_w else bool(order.get("worker_parked"))
    waiting = bool(
        status == "waiting"
        or order.get("waiting")
        or (live_w and (live_w.get("waiting") or live_w.get("state") == "waiting"))
    )
    waiting_reason = str(order.get("waiting_reason") or (live_w or {}).get("waiting_reason") or "").strip()
    step = ""
    if live_w:
        step = str(live_w.get("last_line") or "").strip()[:120]
    eta_at = (
        str((live_w or {}).get("eta_at") or "").strip()
        or str(order.get("eta_at") or "").strip()
        or str(order.get("est_eta_at") or "").strip()
    )
    return {
        "order_id": int(order["id"]),
        "worker": raw_worker,
        "worker_short": wshort,
        "host": str((live_w or {}).get("host") or order.get("host") or ""),
        "status": status,
        "parked": parked,
        "waiting": waiting,
        "waiting_reason": waiting_reason,
        "kind": kind,
        "summary": str(order.get("title") or "")[:120],
        "step": step,
        "eta_at": eta_at,
        "room": str(order.get("room") or ""),
    }


def _load_open_orders_from_conn(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    try:
        rows = conn.execute(
            """SELECT * FROM orders
               WHERE status IN ('open', 'running', 'waiting', 'blocked')
               ORDER BY CASE status WHEN 'running' THEN 0 WHEN 'waiting' THEN 1 WHEN 'open' THEN 2 ELSE 3 END, id DESC"""
        ).fetchall()
        return [dict(r) for r in rows]
    except sqlite3.OperationalError:
        return []


def attach_ci_owners(
    conn: sqlite3.Connection,
    projects: list[dict[str, Any]],
    runs_by_uid: dict[str, dict[str, Any]],
    *,
    orders: list[dict[str, Any]] | None = None,
    workers: list[dict[str, Any]] | None = None,
) -> None:
    """Attach live fix `owner` and `failure_group` onto each CI project dict in place."""
    open_orders = list(orders) if orders is not None else _load_open_orders_from_conn(conn)
    active_orders = [o for o in open_orders if str(o.get("status") or "") in ("open", "running", "waiting", "blocked")]
    orders_by_id = {int(o["id"]): o for o in active_orders if o.get("id") is not None}

    workers_by_name: dict[str, dict[str, Any]] = {}
    for w in (workers or []):
        if not isinstance(w, dict):
            continue
        name = str(w.get("name") or "").strip()
        sess = str(w.get("session") or "").strip()
        if name:
            workers_by_name[name] = w
        if sess:
            workers_by_name[sess] = w
            if sess.startswith("w-"):
                workers_by_name[sess[2:]] = w

    def _order_rank(o: dict[str, Any]) -> tuple[int, int, int]:
        st = str(o.get("effective_status") or o.get("status") or "open")
        raw_w = str(o.get("worker") or "").strip()
        wshort = raw_w[2:] if raw_w.startswith("w-") else raw_w
        lw = workers_by_name.get(wshort) or workers_by_name.get(raw_w)
        is_active_w = bool(lw and not (lw.get("parked") or lw.get("state") == "parked" or lw.get("waiting") or lw.get("state") == "waiting"))
        is_running = st == "running"
        return (
            0 if is_active_w else (1 if is_running else (2 if st == "waiting" else (3 if st == "open" else 4))),
            0 if _is_ci_fixer_order(o) else 1,
            -int(o.get("id") or 0),
        )

    ranked_orders = sorted(active_orders, key=_order_rank)

    # Pre-index order identity fields vs deliverable text & root-cause keys (never ben_words)
    order_ident_texts: dict[int, str] = {}
    order_deliv_texts: dict[int, str] = {}
    order_rc_keys: dict[int, set[str]] = {}
    for o in ranked_orders:
        oid = int(o["id"])
        order_ident_texts[oid] = " ".join(
            str(o.get(k) or "")
            for k in ("room", "worker", "worktree", "title", "verify_cmd")
        ).lower()
        order_deliv_texts[oid] = str(o.get("deliverable") or "").lower()
        order_rc_keys[oid] = _order_root_cause_keys(o)

    for p in projects:
        uid = p.get("last_run_uid") or ""
        latest_run = runs_by_uid.get(uid)
        assertions = p.get("latest_assertions") or []
        is_red = p.get("status") == "active" and p["last_status"] == "fail"
        if is_red and (latest_run is None or str(latest_run.get("status") or "") == "skipped"):
            real_row = conn.execute(
                """SELECT * FROM ci_runs
                   WHERE project_slug = ? AND status IN ('fail', 'error')
                   ORDER BY started_at DESC LIMIT 1""",
                (p["slug"],),
            ).fetchone()
            if real_row is not None:
                latest_run = _decode_run_row(real_row)
                runs_by_uid[latest_run["uid"]] = latest_run
                if not assertions:
                    assertions = get_run_assertions(conn, latest_run["uid"])
                    p["latest_assertions"] = assertions
        fgroup = classify_failure_group(p, latest_run, assertions) if is_red else None
        p["failure_group"] = fgroup
        fail_reason = ""
        if is_red:
            failed_a = [a for a in assertions if not a.get("ok")]
            cno_err_a = next((a for a in failed_a if a.get("assertion_id") in ("cno_mix_error", "cno_check_error", "ci_harness_error")), None)
            if cno_err_a and cno_err_a.get("detail"):
                fail_reason = extract_concise_error(str(cno_err_a["detail"]))
            elif failed_a and failed_a[0].get("detail"):
                fail_reason = f"{failed_a[0]['assertion_id']}: {str(failed_a[0]['detail'])[:120]}"
        p["failure_reason"] = fail_reason

        owner: dict[str, Any] | None = None
        # 1. Explicit fix_order_id on the latest run (if still open/running/blocked)
        fix_oid = (latest_run or {}).get("fix_order_id")
        if fix_oid is not None and int(fix_oid) in orders_by_id:
            owner = _build_owner_dict(orders_by_id[int(fix_oid)], kind="ci_fix", workers_by_name=workers_by_name)

        # 2. Direct project/repo/file/room match against any open/running order
        if owner is None:
            ident_tokens, exact_tokens = _project_match_tokens(p)
            for o in ranked_orders:
                oid = int(o["id"])
                ident_blob = order_ident_texts[oid]
                deliv_blob = order_deliv_texts[oid]
                exact_hit = any(_token_in_text(tok, ident_blob) or _token_in_text(tok, deliv_blob) for tok in exact_tokens)
                ident_hit = _order_is_music_related(o, ident_blob) and any(_token_in_text(tok, ident_blob) for tok in ident_tokens)
                if exact_hit or ident_hit:
                    kind = "ci_fix" if _is_ci_fixer_order(o) else "order"
                    owner = _build_owner_dict(o, kind=kind, workers_by_name=workers_by_name)
                    break

        # 3. Shared upstream CI fix order covering the exact same failure root cause
        if owner is None and fgroup and fgroup.get("is_upstream"):
            rc_key = fgroup["key"]
            for o in ranked_orders:
                oid = int(o["id"])
                if rc_key in order_rc_keys[oid]:
                    owner = _build_owner_dict(o, kind="shared_fix", workers_by_name=workers_by_name)
                    break

        p["owner"] = owner


def _estimate_project_run_s(proj: dict[str, Any], run: dict[str, Any] | None) -> tuple[float, float]:
    """Return (measured_or_est_run_s, stage_span_s) for deterministic fastest-reproducer ranking."""
    stage = str(proj.get("stage") or "a").strip().lower()
    from_s = proj.get("stage_a_from_s")
    to_s = proj.get("stage_a_to_s")
    if stage == "a" and isinstance(from_s, (int, float)) and isinstance(to_s, (int, float)) and to_s > from_s:
        span_s = round(float(to_s) - float(from_s), 2)
    elif stage == "a":
        span_s = 30.0
    elif stage == "b":
        span_s = 300.0
    else:
        span_s = 1800.0

    measured = 0.0
    if isinstance(run, dict):
        rs = run.get("run_s")
        if isinstance(rs, (int, float)) and rs > 0:
            measured = float(rs)
        elif isinstance(run.get("profile"), dict):
            pr = run["profile"].get("run_s") or run["profile"].get("total_wall_s")
            if isinstance(pr, (int, float)) and pr > 0:
                measured = float(pr)
        if measured <= 0.0:
            t0 = _parse_iso_utc(str(run.get("started_at") or ""))
            t1 = _parse_iso_utc(str(run.get("finished_at") or ""))
            if t0 is not None and t1 is not None and t1 > t0:
                measured = float(t1 - t0)
    est = measured if measured > 0.0 else span_s
    return (round(est, 2), round(span_s, 2))


def _pick_fastest_reproducer(members: list[dict[str, Any]]) -> dict[str, Any]:
    """Select the single fastest Stage A sentinel reproducer deterministically from cluster members."""
    def _rank(m: dict[str, Any]) -> tuple[int, float, float, str]:
        st = str(m.get("stage") or "a").strip().lower()
        return (
            0 if st == "a" else (1 if st == "b" else 2),
            float(m.get("run_s") or 99999.0),
            float(m.get("span_s") or 99999.0),
            str(m.get("slug") or ""),
        )
    return min(members, key=_rank)


def evaluate_ci_wave_debounce(
    conn: sqlite3.Connection,
    state: dict[str, Any],
    *,
    stage: str = "a",
    debounce_s: int | float = 90,
    now_ts: float | None = None,
) -> dict[str, Any]:
    """Evaluate Stage 0 wave debounce & stale lagging-SHA filtering before clustering/dispatch."""
    deb_s = max(0.0, float(debounce_s))
    cur_ts = float(now_ts if now_ts is not None else time.time())
    cno_head = state.get("cno") or {}
    origin_sha = str(cno_head.get("origin_sha") or "").strip()
    installed_sha = str(cno_head.get("installed_sha") or "").strip()
    target_sha = origin_sha or installed_sha

    if deb_s <= 0.0:
        return {
            "debounced": False,
            "wave_in_flight": False,
            "debounce_s": 0,
            "wait_remaining_s": 0.0,
            "target_cno_sha": target_sha[:7],
            "active_wave_runs": [],
            "stale_slugs": [],
            "reason": "debounce_disabled",
        }

    # Find currently active (running/queued) CI runs that aren't ancient orphans.
    orphan_cutoff = max(deb_s * 4.0, 1800.0)
    runs = conn.execute(
        """SELECT uid, project_slug, stage, status, cno_sha, started_at, finished_at, updated_at
           FROM ci_runs
           WHERE status IN ('running', 'queued')
           ORDER BY COALESCE(NULLIF(updated_at, ''), started_at) DESC
           LIMIT 50"""
    ).fetchall()

    active_runs: list[dict[str, Any]] = []
    newest_active_age: float | None = None
    active_shas: set[str] = set()
    for r in runs:
        if stage and str(r["stage"] or "") != stage:
            continue
        ref_t = _parse_iso_utc(str(r["updated_at"] or r["started_at"] or ""))
        age_s = (cur_ts - ref_t) if ref_t is not None else 0.0
        if age_s > orphan_cutoff:
            continue
        active_runs.append({
            "uid": str(r["uid"]),
            "project_slug": str(r["project_slug"]),
            "stage": str(r["stage"]),
            "status": str(r["status"]),
            "cno_sha": str(r["cno_sha"] or "")[:7],
            "age_s": round(max(0.0, age_s), 1),
        })
        if r["cno_sha"]:
            active_shas.add(str(r["cno_sha"]))
        if newest_active_age is None or age_s < newest_active_age:
            newest_active_age = max(0.0, age_s)

    # Also check recently finished runs on target_sha within debounce_s (wave settling between sequential projects).
    recent_target_age: float | None = None
    if target_sha:
        rec_rows = conn.execute(
            """SELECT uid, project_slug, stage, status, cno_sha, finished_at, updated_at
               FROM ci_runs
               WHERE status IN ('pass', 'fail', 'error')
                 AND cno_sha != ''
               ORDER BY COALESCE(NULLIF(finished_at, ''), updated_at) DESC
               LIMIT 30"""
        ).fetchall()
        for r in rec_rows:
            if stage and str(r["stage"] or "") != stage:
                continue
            if not _same_sha(str(r["cno_sha"] or ""), target_sha):
                continue
            fin_t = _parse_iso_utc(str(r["finished_at"] or r["updated_at"] or ""))
            if fin_t is None:
                continue
            age_s = max(0.0, cur_ts - fin_t)
            if age_s < deb_s:
                recent_target_age = age_s if recent_target_age is None else min(recent_target_age, age_s)

    projects = state.get("projects") or []
    wave_in_flight = bool(active_runs)
    # Identify stale red projects whose cno_sha lags origin/main (or active wave SHA) while a newer wave is active/settling.
    newer_wave_sha = ""
    if target_sha and (
        any(_same_sha(s, target_sha) for s in active_shas)
        or recent_target_age is not None
        or (wave_in_flight and not active_shas)
    ):
        newer_wave_sha = target_sha
    elif active_shas:
        newer_wave_sha = next(iter(sorted(active_shas)))

    stale_slugs: list[str] = []
    if newer_wave_sha and (wave_in_flight or recent_target_age is not None):
        for p in projects:
            if p.get("status") != "active" or p.get("last_status") != "fail":
                continue
            if stage and p.get("stage") != stage:
                continue
            p_sha = str(p.get("last_cno_sha") or "").strip()
            if p_sha and not _same_sha(p_sha, newer_wave_sha):
                stale_slugs.append(str(p["slug"]))

    debounced = False
    wait_remaining_s = 0.0
    reason = "settled"
    if wave_in_flight and newest_active_age is not None and newest_active_age < deb_s:
        debounced = True
        wait_remaining_s = round(max(0.0, deb_s - newest_active_age), 1)
        reason = f"wave_in_flight ({len(active_runs)} active, settle window {wait_remaining_s}s left)"
    elif recent_target_age is not None and stale_slugs:
        debounced = True
        wait_remaining_s = round(max(0.0, deb_s - recent_target_age), 1)
        reason = f"wave_settling_on_{target_sha[:7]} ({len(stale_slugs)} lagging red project(s), {wait_remaining_s}s left)"

    return {
        "debounced": debounced,
        "wave_in_flight": wave_in_flight,
        "debounce_s": int(round(deb_s)),
        "wait_remaining_s": wait_remaining_s,
        "target_cno_sha": target_sha[:7],
        "newer_wave_sha": newer_wave_sha[:7],
        "active_wave_runs": active_runs,
        "stale_slugs": sorted(stale_slugs),
        "reason": reason,
    }


def _find_post_fix_stale_slugs(
    conn: sqlite3.Connection,
    state: dict[str, Any],
    hist_orders: list[dict[str, Any]],
    runs_by_uid: dict[str, dict[str, Any]],
    *,
    stage: str = "a",
) -> list[dict[str, Any]]:
    """Detect red projects whose latest failing run predates a newly-delivered upstream CI fix order."""
    cno_head = state.get("cno") or {}
    cur_sha = str(cno_head.get("origin_sha") or cno_head.get("installed_sha") or "").strip()
    delivered_upstream: list[tuple[str, int, set[str]]] = []
    for o in hist_orders:
        if str(o.get("status") or "") != "delivered":
            continue
        rks = _order_root_cause_keys(o)
        if not any(rk.startswith("upstream:") for rk in rks):
            continue
        deliv_ts = str(o.get("delivered_at") or o.get("updated_at") or "").strip()
        if deliv_ts:
            delivered_upstream.append((deliv_ts, int(o["id"]), rks))
    if not delivered_upstream:
        return []
    delivered_upstream.sort(key=lambda x: x[0], reverse=True)
    latest_deliv_ts, latest_oid, _ = delivered_upstream[0]
    stale: list[dict[str, Any]] = []
    for p in state.get("projects") or []:
        if p.get("status") != "active" or p.get("last_status") != "fail":
            continue
        if stage and p.get("stage") != stage:
            continue
        uid = str(p.get("last_run_uid") or "")
        run = runs_by_uid.get(uid) or {}
        run_ts = str(run.get("finished_at") or run.get("started_at") or "").strip()
        p_sha = str(p.get("last_cno_sha") or run.get("cno_sha") or "").strip()
        if run_ts and run_ts < latest_deliv_ts:
            if not cur_sha or not p_sha or not _same_sha(p_sha, cur_sha):
                stale.append({
                    "slug": str(p["slug"]),
                    "run_uid": uid,
                    "run_cno_sha": p_sha[:7],
                    "delivered_order_id": latest_oid,
                    "delivered_at": latest_deliv_ts,
                    "reason": f"predates delivered upstream fix Order #{latest_oid} (needs wave re-run)",
                })
    return stale


def build_ci_clusters(
    conn: sqlite3.Connection,
    *,
    stage: str = "a",
    include_owned: bool = False,
    continuo_dir: Path | None = None,
    orders: list[dict[str, Any]] | None = None,
    workers: list[dict[str, Any]] | None = None,
    debounce_s: int | float | None = None,
    slots: int | None = None,
    triage_threshold: int | None = None,
    slot_root: str | Path | None = None,
    triage_model: str | None = None,
    max_attempts_per_group: int = 2,
    attempt_window_sec: float = 86400.0,
    now_ts: float | None = None,
    state: dict[str, Any] | None = None,
    host: str = "homebase",
) -> dict[str, Any]:
    """Stage 0 deterministic clustering (0 LLM tokens): single-call view of clusters, reproducers, debounce, and slots."""
    ensure_ci_schema(conn)
    cfg = get_ci_fixer_config(
        conn,
        slots=slots,
        triage_threshold=triage_threshold,
        debounce_s=debounce_s,
        slot_root=slot_root,
        triage_model=triage_model,
    )
    st = state if state is not None else build_ci_state(
        conn, continuo_dir=continuo_dir, orders=orders, workers=workers, local_host=host,
    )
    open_orders = list(orders) if orders is not None else _load_open_orders_from_conn(conn)
    active_orders = [o for o in open_orders if str(o.get("status") or "") in ("open", "running", "waiting", "blocked")]
    active_fixers = [o for o in active_orders if _is_ci_fixer_order(o)]
    active_order_ids = {int(o["id"]) for o in active_orders if o.get("id") is not None}

    # Respect active order ownership across ALL active/open orders (not just auto-swept fixers).
    active_rc_keys: dict[str, dict[str, Any]] = {}
    for o in active_orders:
        for rk in _order_root_cause_keys(o):
            active_rc_keys.setdefault(rk, o)

    hist_orders = _load_all_ci_fixer_orders(conn)
    if orders is not None:
        known_ids = {int(o["id"]) for o in hist_orders if o.get("id") is not None}
        for o in orders:
            if o.get("id") is not None and int(o["id"]) not in known_ids and _is_ci_fixer_order(o):
                hist_orders.append(o)
    attempted_fp: dict[str, dict[str, Any]] = {}
    recent_rc_counts: dict[str, int] = {}
    cur_ts = float(now_ts if now_ts is not None else time.time())
    cutoff_iso = datetime.fromtimestamp(cur_ts - max(0.0, attempt_window_sec), tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    for o in hist_orders:
        for fp in _order_fingerprints(o):
            attempted_fp.setdefault(fp, o)
        created = str(o.get("created_at") or o.get("updated_at") or "")
        if not created or created >= cutoff_iso:
            for rk in _order_root_cause_keys(o):
                recent_rc_counts[rk] = recent_rc_counts.get(rk, 0) + 1

    runs_by_uid: dict[str, dict[str, Any]] = {r["uid"]: r for r in (st.get("runs") or []) if r.get("uid")}
    missing_uids = {
        str(p.get("last_run_uid") or "")
        for p in (st.get("projects") or [])
        if p.get("last_run_uid") and p.get("last_run_uid") not in runs_by_uid
    }
    if missing_uids:
        placeholders = ",".join("?" for _ in missing_uids)
        for row in conn.execute(f"SELECT * FROM ci_runs WHERE uid IN ({placeholders})", tuple(missing_uids)):
            dec = _decode_run_row(row)
            runs_by_uid[dec["uid"]] = dec

    debounce = evaluate_ci_wave_debounce(conn, st, stage=stage, debounce_s=cfg["debounce_s"], now_ts=cur_ts)
    stale_wave_set = set(debounce.get("stale_slugs") or [])
    post_fix_stale = _find_post_fix_stale_slugs(conn, st, hist_orders, runs_by_uid, stage=stage)
    post_fix_stale_map = {x["slug"]: x for x in post_fix_stale}

    groups: dict[str, dict[str, Any]] = {}
    skipped_owned: list[dict[str, Any]] = []
    skipped_infra: list[dict[str, Any]] = []
    skipped_stale: list[dict[str, Any]] = []

    for p in st.get("projects") or []:
        if p.get("status") != "active" or p.get("last_status") != "fail":
            continue
        if stage and p.get("stage") != stage:
            continue
        slug = str(p["slug"])
        uid = str(p.get("last_run_uid") or "")
        if not uid:
            continue
        latest_run = runs_by_uid.get(uid)
        if latest_run is not None and str(latest_run.get("status") or "") == "pass":
            skipped_owned.append({"slug": slug, "reason": "last_run_uid already pass"})
            continue

        fg = p.get("failure_group") or classify_failure_group(p, latest_run, p.get("latest_assertions") or [])
        if fg.get("skip_sweep"):
            rec = {"slug": slug, "key": fg["key"], "reason": fg.get("label") or fg["key"]}
            skipped_infra.append(rec)
            skipped_owned.append({"slug": slug, "reason": fg.get("label") or fg["key"]})
            continue

        if slug in stale_wave_set:
            skipped_stale.append({
                "slug": slug,
                "run_uid": uid,
                "cno_sha": str(p.get("last_cno_sha") or "")[:7],
                "reason": f"stale_cno_sha_while_wave_running ({debounce.get('newer_wave_sha') or 'newer'})",
            })
            continue

        if slug in post_fix_stale_map:
            skipped_stale.append(post_fix_stale_map[slug])
            continue

        owner = p.get("owner")
        rc_owner_order = active_rc_keys.get(fg["key"])
        is_owned = owner is not None or rc_owner_order is not None
        if is_owned and not include_owned:
            if owner is not None:
                skipped_owned.append({
                    "slug": slug,
                    "order_id": owner["order_id"],
                    "worker": owner.get("worker") or "",
                })
            else:
                skipped_owned.append({
                    "slug": slug,
                    "order_id": int(rc_owner_order["id"]),
                    "worker": str(rc_owner_order.get("worker") or ""),
                    "reason": f"active fixer for {fg['key']}",
                })
            continue

        run_s, span_s = _estimate_project_run_s(p, latest_run)
        member_stage = str(p.get("stage") or "a")
        failed_asserts = [a for a in (p.get("latest_assertions") or []) if not a.get("ok")]
        member_lines: list[str] = []
        for a in failed_asserts[:4]:
            line = f"- {p['name']} ({slug}): {a['assertion_id']}: {a.get('detail') or ''} (threshold: {a.get('threshold') or ''})"
            if a.get("fix_cmd"):
                line += f" | fix: {a['fix_cmd']}"
            member_lines.append(line)
        if not failed_asserts and p.get("last_summary"):
            member_lines.append(f"- {p['name']} ({slug}): {p['last_summary']}")

        member_rec = {
            "slug": slug,
            "name": str(p.get("name") or slug),
            "run_uid": uid,
            "stage": member_stage,
            "run_s": run_s,
            "span_s": span_s,
            "cno_sha": str(p.get("last_cno_sha") or (latest_run or {}).get("cno_sha") or ""),
            "project_sha": str(p.get("last_project_sha") or (latest_run or {}).get("project_sha") or ""),
            "local_dir": str(p.get("local_dir") or ""),
            "repo": str(p.get("repo") or ""),
            "project_file": str(p.get("project_file") or ""),
            "failure_reason": str(p.get("failure_reason") or fg.get("concise_error") or p.get("last_summary") or ""),
            "failure_lines": member_lines,
            "verify_cmd": f"board ci run --project {slug} --stage {member_stage} --json",
            "owned": is_owned,
            "owner": owner,
        }

        key = fg["key"]
        g = groups.setdefault(key, {
            "key": key,
            "cluster_keys": [key],
            "kind": fg["kind"],
            "scope": fg.get("scope") or ("upstream" if fg["is_upstream"] else "project_only"),
            "error_class": fg.get("error_class") or fg["kind"],
            "assertion_signature": fg.get("assertion_signature") or "+".join(fg.get("assertions") or []),
            "is_upstream": bool(fg["is_upstream"]),
            "label": fg["label"],
            "stage": member_stage,
            "members": [],
            "owned": is_owned,
            "owner": owner,
        })
        g["members"].append(member_rec)
        if is_owned and not g.get("owned"):
            g["owned"] = True
            g["owner"] = owner

    clusters: list[dict[str, Any]] = []
    for g in groups.values():
        repro = _pick_fastest_reproducer(g["members"])
        ordered_members = [repro] + sorted(
            [m for m in g["members"] if m["slug"] != repro["slug"]],
            key=lambda m: (float(m["run_s"]), m["slug"]),
        )
        slugs = [m["slug"] for m in ordered_members]
        names = [m["name"] for m in ordered_members]
        run_uids = [m["run_uid"] for m in ordered_members]
        cno_shas = [m["cno_sha"] for m in ordered_members if m["cno_sha"]]
        proj_shas = [m["project_sha"] for m in ordered_members if m["project_sha"]]
        local_dirs = [m["local_dir"] for m in ordered_members if m["local_dir"]]
        failure_lines = [ln for m in ordered_members for ln in m["failure_lines"]]
        cno_sha_key = max(cno_shas, default="") or str((st.get("cno") or {}).get("installed_sha") or "")
        fp = make_fix_fingerprint(g["key"], cno_sha_key, proj_shas)
        prior_same = attempted_fp.get(fp)
        recent_count = recent_rc_counts.get(g["key"], 0)
        loop_blocked_reason = ""
        if prior_same is not None:
            loop_blocked_reason = f"already_attempted_same_sha (Order #{prior_same.get('id')}, status={prior_same.get('status')})"
        elif max_attempts_per_group > 0 and recent_count >= max_attempts_per_group:
            loop_blocked_reason = f"attempt_cap_reached ({recent_count}/{max_attempts_per_group} in 24h)"

        clusters.append({
            "key": g["key"],
            "cluster_keys": list(g["cluster_keys"]),
            "kind": g["kind"],
            "scope": g["scope"],
            "error_class": g["error_class"],
            "assertion_signature": g["assertion_signature"],
            "is_upstream": g["is_upstream"],
            "label": g["label"],
            "stage": repro["stage"],
            "reproducer": {k: v for k, v in repro.items() if k != "failure_lines"},
            "reproducer_slug": repro["slug"],
            "reproducer_run_s": repro["run_s"],
            "sibling_slugs": slugs[1:],
            "project_slugs": slugs,
            "project_names": names,
            "run_uids": run_uids,
            "cno_shas": cno_shas,
            "project_shas": proj_shas,
            "local_dirs": local_dirs,
            "failure_lines": failure_lines,
            "concise_errors": sorted({m["failure_reason"] for m in ordered_members if m["failure_reason"]})[:4],
            "fingerprint": fp,
            "loop_blocked_reason": loop_blocked_reason,
            "prior_order_id": prior_same.get("id") if prior_same else None,
            "prior_status": prior_same.get("status") if prior_same else None,
            "owned": bool(g.get("owned")),
            "owner": g.get("owner"),
        })

    # Prioritize biggest blast radius first, then deterministic cluster key.
    clusters.sort(key=lambda c: (-len(c["project_slugs"]), c["key"]))

    slot_list = list_fixer_slots(
        conn,
        host=host,
        max_slots=cfg["slots"],
        slot_root=cfg["slot_root"],
        live_workers=workers,
        open_order_ids=active_order_ids,
    )
    unowned_clusters = [c for c in clusters if not c.get("owned")]
    triage_thresh = int(cfg["triage_threshold"])

    return {
        "ok": True,
        "stage": stage,
        "config": cfg,
        "cno": st.get("cno") or {},
        "debounce": debounce,
        "post_fix_rerun_needed": bool(post_fix_stale),
        "active_fixers": len(active_fixers),
        "clusters": clusters,
        "unowned_count": len(unowned_clusters),
        "triage_eligible": bool(triage_thresh > 0 and len(unowned_clusters) >= triage_thresh),
        "skipped_owned": skipped_owned,
        "skipped_infra": skipped_infra,
        "skipped_stale": skipped_stale,
        "slots": slot_list,
    }


def get_next_ci_cluster(
    conn: sqlite3.Connection,
    *,
    stage: str = "a",
    continuo_dir: Path | None = None,
    orders: list[dict[str, Any]] | None = None,
    workers: list[dict[str, Any]] | None = None,
    debounce_s: int | float | None = None,
    host: str = "homebase",
    now_ts: float | None = None,
) -> dict[str, Any]:
    """Return minimal complete context for the single highest-priority actionable CI failure cluster."""
    info = build_ci_clusters(
        conn,
        stage=stage,
        include_owned=False,
        continuo_dir=continuo_dir,
        orders=orders,
        workers=workers,
        debounce_s=debounce_s,
        host=host,
        now_ts=now_ts,
    )
    free_slots = [s["slot_num"] for s in info["slots"] if s["status"] == "free"]
    debounce = info["debounce"]

    if debounce.get("debounced"):
        return {
            "ok": True,
            "has_work": False,
            "reason": "wave_debounced",
            "cluster": None,
            "free_slots": free_slots,
            "slots": info["slots"],
            "config": info["config"],
            "debounce": debounce,
            "cno": info["cno"],
        }
    if info.get("post_fix_rerun_needed"):
        return {
            "ok": True,
            "has_work": False,
            "reason": "post_fix_rerun_needed",
            "cluster": None,
            "free_slots": free_slots,
            "slots": info["slots"],
            "config": info["config"],
            "debounce": debounce,
            "cno": info["cno"],
            "skipped_stale": info["skipped_stale"],
        }

    actionable = [c for c in info["clusters"] if not c.get("loop_blocked_reason")]
    if not actionable:
        if info["clusters"]:
            reason = "loop_guarded"
        elif info["skipped_owned"]:
            reason = "all_owned"
        elif info["skipped_stale"]:
            reason = "stale_only"
        else:
            reason = "all_green"
        return {
            "ok": True,
            "has_work": False,
            "reason": reason,
            "cluster": None,
            "free_slots": free_slots,
            "slots": info["slots"],
            "config": info["config"],
            "debounce": debounce,
            "cno": info["cno"],
        }

    top = actionable[0]
    return {
        "ok": True,
        "has_work": True,
        "reason": "ready" if free_slots else "no_free_slot",
        "cluster": top,
        "remaining_clusters": len(actionable) - 1,
        "free_slots": free_slots,
        "slots": info["slots"],
        "config": info["config"],
        "debounce": debounce,
        "cno": info["cno"],
    }


_TRIAGE_JSON_SCHEMA = json.dumps({
    "type": "object",
    "properties": {
        "groups": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "group_key": {"type": "string"},
                    "label": {"type": "string"},
                    "cluster_keys": {"type": "array", "items": {"type": "string"}},
                    "reproducer_slug": {"type": "string"},
                    "reason": {"type": "string"},
                },
                "required": ["cluster_keys"],
            },
        }
    },
    "required": ["groups"],
})


def _extract_triage_json(text: str) -> dict[str, Any]:
    """Extract strict triage JSON object from raw CLI output (unwrapping claude/agy JSON envelopes)."""
    raw = (text or "").strip()
    if not raw:
        return {}
    # Try direct JSON first
    parsed: Any = None
    with contextlib.suppress(ValueError):
        parsed = json.loads(raw)
    if isinstance(parsed, dict):
        if isinstance(parsed.get("groups"), list):
            return parsed
        for envelope_key in ("result", "output", "response", "text", "content"):
            inner = parsed.get(envelope_key)
            if isinstance(inner, dict) and isinstance(inner.get("groups"), list):
                return inner
            if isinstance(inner, str) and inner.strip():
                rec = _extract_triage_json(inner)
                if rec:
                    return rec
    # Strip markdown fences if model wrapped JSON
    cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw, flags=re.I | re.M).strip()
    dec = json.JSONDecoder()
    idx = 0
    while idx < len(cleaned):
        pos = cleaned.find("{", idx)
        if pos == -1:
            break
        try:
            obj, end = dec.raw_decode(cleaned, pos)
            if isinstance(obj, dict) and isinstance(obj.get("groups"), list):
                return obj
            idx = max(pos + 1, end)
        except ValueError:
            idx = pos + 1
    return {}


def _merge_cluster_group(
    members_clusters: list[dict[str, Any]],
    *,
    group_key: str = "",
    label: str = "",
    preferred_repro: str = "",
    triage_reason: str = "",
) -> dict[str, Any]:
    """Merge 2+ deterministic clusters into one triaged root-cause cluster preserving all constituent keys."""
    if len(members_clusters) == 1:
        c = dict(members_clusters[0])
        if triage_reason:
            c["triage_reason"] = triage_reason
        return c

    all_keys: list[str] = []
    for c in members_clusters:
        for k in (c.get("cluster_keys") or [c["key"]]):
            if k not in all_keys:
                all_keys.append(k)

    # Collect per-project metadata across merged clusters, deduping by slug
    by_slug: dict[str, dict[str, Any]] = {}
    all_lines: list[str] = []
    all_errors: list[str] = []
    all_cno_shas: list[str] = []
    all_proj_shas: list[str] = []
    all_local_dirs: list[str] = []
    for c in members_clusters:
        repro = c.get("reproducer") or {}
        if repro.get("slug"):
            by_slug.setdefault(repro["slug"], dict(repro))
        for idx, sl in enumerate(c.get("project_slugs") or []):
            if sl not in by_slug:
                nm = (c.get("project_names") or [sl])[idx] if idx < len(c.get("project_names") or []) else sl
                ruid = (c.get("run_uids") or [""])[idx] if idx < len(c.get("run_uids") or []) else ""
                by_slug[sl] = {
                    "slug": sl,
                    "name": nm,
                    "run_uid": ruid,
                    "stage": c.get("stage") or "a",
                    "run_s": float(c.get("reproducer_run_s") or 30.0) + 1.0,
                    "span_s": 30.0,
                    "local_dir": "",
                }
        all_lines.extend(c.get("failure_lines") or [])
        all_errors.extend(c.get("concise_errors") or [])
        all_cno_shas.extend(c.get("cno_shas") or [])
        all_proj_shas.extend(c.get("project_shas") or [])
        all_local_dirs.extend(c.get("local_dirs") or [])

    members_list = list(by_slug.values())
    if preferred_repro and preferred_repro in by_slug:
        chosen_repro = by_slug[preferred_repro]
    else:
        chosen_repro = _pick_fastest_reproducer(members_list)
    ordered = [chosen_repro] + sorted(
        [m for m in members_list if m["slug"] != chosen_repro["slug"]],
        key=lambda m: (float(m.get("run_s") or 99999.0), m["slug"]),
    )

    is_upstream = any(c.get("is_upstream") for c in members_clusters)
    slug_clean = re.sub(r"[^a-z0-9._:-]+", "-", (group_key or "").strip().lower()).strip("-")[:48]
    merged_key = (
        (slug_clean if slug_clean.startswith(("upstream:", "project:", "triage:")) else f"upstream:triage-{slug_clean}")
        if slug_clean
        else members_clusters[0]["key"]
    )
    if merged_key not in all_keys:
        all_keys.insert(0, merged_key)

    eff_label = (label or "").strip()[:80] or ", ".join(c["label"] for c in members_clusters[:3])
    cno_sha_key = max(all_cno_shas, default="")
    fp = make_fix_fingerprint(merged_key, cno_sha_key, all_proj_shas)
    return {
        "key": merged_key,
        "cluster_keys": all_keys,
        "kind": "upstream_dsp" if is_upstream else members_clusters[0]["kind"],
        "scope": "upstream" if is_upstream else members_clusters[0].get("scope", "project_only"),
        "error_class": members_clusters[0].get("error_class", "upstream_dsp"),
        "assertion_signature": "+".join(sorted({c.get("assertion_signature") or c["key"] for c in members_clusters})),
        "is_upstream": is_upstream,
        "label": eff_label,
        "stage": chosen_repro.get("stage") or members_clusters[0].get("stage") or "a",
        "reproducer": chosen_repro,
        "reproducer_slug": chosen_repro["slug"],
        "reproducer_run_s": float(chosen_repro.get("run_s") or 30.0),
        "sibling_slugs": [m["slug"] for m in ordered[1:]],
        "project_slugs": [m["slug"] for m in ordered],
        "project_names": [str(m.get("name") or m["slug"]) for m in ordered],
        "run_uids": [str(m.get("run_uid") or "") for m in ordered if m.get("run_uid")],
        "cno_shas": sorted(set(all_cno_shas)),
        "project_shas": sorted(set(all_proj_shas)),
        "local_dirs": sorted(set(all_local_dirs)),
        "failure_lines": all_lines[:24],
        "concise_errors": sorted(set(all_errors))[:6],
        "fingerprint": fp,
        "loop_blocked_reason": "",
        "triaged": True,
        "triage_reason": triage_reason,
        "owned": False,
        "owner": None,
    }


def _invoke_triage_cli(prompt: str, *, triage_model: str = "", timeout_s: float = 45.0) -> dict[str, Any]:
    """Run one bounded read-only CLI triage turn (never mutates files or loops)."""
    custom_cmd = (os.environ.get("BOARD_CI_TRIAGE_CMD") or "").strip()
    if custom_cmd:
        cmd = shlex.split(custom_cmd)
        if triage_model:
            cmd += ["--model", triage_model]
        res = subprocess.run(cmd, input=prompt, capture_output=True, text=True, timeout=timeout_s)
        if res.returncode != 0:
            raise RuntimeError((res.stderr or res.stdout or f"exit {res.returncode}").strip()[:200])
        return _extract_triage_json(res.stdout)

    model = (triage_model or "").strip()
    use_claude = bool(model and any(tok in model.lower() for tok in ("claude", "haiku", "sonnet", "opus")))
    agy_bin = shutil.which("agy")
    claude_bin = shutil.which("claude")
    if use_claude and claude_bin:
        cmd = [claude_bin, "-p", "--output-format", "json", "--max-turns", "1", "--tools", "", "--model", model]
    elif agy_bin:
        cmd = [
            agy_bin, "--print", "--output-format", "json",
            "--disable-slash-commands", "--print-timeout", f"{max(5, int(timeout_s))}s",
            "--json-schema", _TRIAGE_JSON_SCHEMA,
        ]
        if model:
            cmd += ["--model", model]
    elif claude_bin:
        cmd = [claude_bin, "-p", "--output-format", "json", "--max-turns", "1", "--tools", ""]
        if model:
            cmd += ["--model", model]
    else:
        raise RuntimeError("neither agy nor claude CLI available for triage")

    res = subprocess.run(cmd, input=prompt, capture_output=True, text=True, timeout=timeout_s)
    if res.returncode != 0:
        raise RuntimeError((res.stderr or res.stdout or f"exit {res.returncode}").strip()[:200])
    return _extract_triage_json(res.stdout)


def run_ci_triage_pass(
    clusters: list[dict[str, Any]],
    *,
    triage_threshold: int = 3,
    triage_model: str = "",
    timeout_s: float = 45.0,
    triage_fn: Callable[[list[dict[str, Any]], str], Any] | None = None,
    allow_live_cli: bool = True,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Stage 1 optional cheap 1-turn triage pass merging related upstream clusters with strict fallback."""
    if triage_threshold <= 0 or len(clusters) < triage_threshold:
        return list(clusters), {
            "ran": False,
            "used": False,
            "fallback": False,
            "reason": "disabled" if triage_threshold <= 0 else f"below_threshold ({len(clusters)}<{triage_threshold})",
            "input_clusters": len(clusters),
            "output_clusters": len(clusters),
        }

    if triage_fn is None and not allow_live_cli:
        return list(clusters), {
            "ran": False,
            "used": False,
            "fallback": False,
            "reason": "skipped_isolated_db",
            "input_clusters": len(clusters),
            "output_clusters": len(clusters),
        }

    compact_in = [
        {
            "cluster_key": c["key"],
            "is_upstream": c["is_upstream"],
            "label": c["label"],
            "error_class": c.get("error_class", ""),
            "assertion_signature": c.get("assertion_signature", ""),
            "reproducer_slug": c.get("reproducer_slug", ""),
            "reproducer_run_s": c.get("reproducer_run_s", 30.0),
            "project_slugs": c.get("project_slugs", []),
            "concise_errors": c.get("concise_errors", [])[:3],
        }
        for c in clusters
    ]
    prompt = (
        "You are a read-only Mix CI failure triager. Do NOT run tools or shell commands.\n"
        "Merge ONLY upstream clusters that clearly share one underlying cno root cause. "
        "Keep project-only clusters separate. Pick the fastest reproducer_slug per group.\n"
        "Respond immediately with ONLY valid JSON matching "
        '{"groups":[{"group_key":"short-slug","label":"short reason","cluster_keys":["..."],"reproducer_slug":"...","reason":"..."}]}.\n\n'
        f"Clusters:\n{json.dumps(compact_in, indent=2)}"
    )

    try:
        if triage_fn is not None:
            raw_out = triage_fn(compact_in, triage_model)
            if isinstance(raw_out, str):
                parsed = _extract_triage_json(raw_out)
            elif isinstance(raw_out, dict):
                parsed = raw_out
            else:
                parsed = {}
        else:
            parsed = _invoke_triage_cli(prompt, triage_model=triage_model, timeout_s=timeout_s)
    except Exception as exc:
        return list(clusters), {
            "ran": True,
            "used": False,
            "fallback": True,
            "error": str(exc)[:200],
            "model": triage_model,
            "input_clusters": len(clusters),
            "output_clusters": len(clusters),
        }

    groups_spec = parsed.get("groups") if isinstance(parsed, dict) else None
    if not isinstance(groups_spec, list) or not groups_spec:
        return list(clusters), {
            "ran": True,
            "used": False,
            "fallback": True,
            "error": "invalid_or_empty_triage_json",
            "model": triage_model,
            "input_clusters": len(clusters),
            "output_clusters": len(clusters),
        }

    by_key = {c["key"]: c for c in clusters}
    used_keys: set[str] = set()
    merged_out: list[dict[str, Any]] = []
    valid = True

    for gs in groups_spec:
        if not isinstance(gs, dict):
            valid = False
            break
        ckeys = gs.get("cluster_keys")
        if not isinstance(ckeys, list) or not ckeys:
            valid = False
            break
        resolved_members: list[dict[str, Any]] = []
        for ck in ckeys:
            ck_s = str(ck or "").strip()
            if ck_s not in by_key or ck_s in used_keys:
                valid = False
                break
            resolved_members.append(by_key[ck_s])
            used_keys.add(ck_s)
        if not valid:
            break
        # Never merge project-only clusters with upstream clusters.
        if len(resolved_members) > 1 and not all(m.get("is_upstream") for m in resolved_members):
            for m in resolved_members:
                merged_out.append(dict(m))
            continue
        merged_out.append(
            _merge_cluster_group(
                resolved_members,
                group_key=str(gs.get("group_key") or ""),
                label=str(gs.get("label") or ""),
                preferred_repro=str(gs.get("reproducer_slug") or ""),
                triage_reason=str(gs.get("reason") or ""),
            )
        )

    if not valid or not merged_out:
        return list(clusters), {
            "ran": True,
            "used": False,
            "fallback": True,
            "error": "triage_schema_validation_failed",
            "model": triage_model,
            "input_clusters": len(clusters),
            "output_clusters": len(clusters),
        }

    # Never drop any cluster omitted by triage: append untouched.
    for c in clusters:
        if c["key"] not in used_keys:
            merged_out.append(dict(c))

    merged_out.sort(key=lambda c: (-len(c["project_slugs"]), c["key"]))
    return merged_out, {
        "ran": True,
        "used": True,
        "fallback": False,
        "model": triage_model,
        "input_clusters": len(clusters),
        "output_clusters": len(merged_out),
        "merged_count": max(0, len(clusters) - len(merged_out)),
    }


def _build_fixer_prompt(group: dict[str, Any], order_id: int, *, slot: dict[str, Any] | None = None) -> str:
    slugs = ", ".join(group["project_slugs"])
    names = ", ".join(group["project_names"])
    repro_slug = str(group.get("reproducer_slug") or group["project_slugs"][0])
    siblings = list(group.get("sibling_slugs") or [s for s in group["project_slugs"] if s != repro_slug])
    asserts = "\n".join(group["failure_lines"][:12])
    repro_verify = f"board ci run --project {repro_slug} --stage {group['stage']} --json"
    verify_cmds = " && ".join(
        f"board ci run --project {s} --stage {group['stage']} --json"
        for s in group["project_slugs"]
    )
    eff_slot = slot or group.get("slot")
    slot_num = eff_slot.get("slot_num") if isinstance(eff_slot, dict) else None
    slot_path = eff_slot.get("worktree_path") if isinstance(eff_slot, dict) else ""
    release_hint = (
        f" (`board ci slots release {slot_num}` or automatically via `board order done {order_id}`)"
        if slot_num is not None
        else ""
    )
    share_step = (
        f"Once green, ALWAYS attach the passing Stage a audio clip to your delivery post so `@{USER}` can hear "
        "whether the mix goals themselves sound right (never just report 'passes CI cleanly' without audio): "
        "copy `~/.cache/board-mix-ci/renders/<uid>.wav` (using `uid` from the verify JSON) into a temp folder "
        "with a plain-English name (e.g. `01-<project>-ci-passing.wav`) and share it via `board share` with "
        "1-2 plain-English sentences + listening cue, then run `board order done "
        f"{order_id} --post <POST_ID>` and exit immediately (do not linger for other failures)."
    )
    sibling_note = (
        f"\nFastest Stage {group['stage']} sentinel reproducer: `{repro_slug}`"
        + (f" (sibling failing projects in this cluster: {', '.join(siblings)})" if siblings else "")
    )
    if group["is_upstream"]:
        slot_line = (
            f"\nWarm build worktree slot #{slot_num}: `{slot_path}` (pre-reset to `origin/main` with incremental `build/` preserved — "
            f"NEVER delete `build/`, `.venv/`, or this worktree)."
            if slot_num is not None and slot_path
            else ""
        )
        return (
            f"You own Mix CI auto-fix Order #{order_id} for shared upstream root cause `{group['key']}` "
            f"affecting {names} ({slugs}, stage {group['stage']}).{sibling_note}{slot_line}\n\n"
            f"Failing assertions:\n{asserts}\n\n"
            f"Steps:\n"
            f"1. Follow `work-the-tracker` + `board` skill; set `board worker eta` early. One-call context: `board ci clusters --json`.\n"
            f"2. Reproduce on the fastest sentinel `{repro_slug}` and diagnose the upstream root cause in `{os.environ.get('BOARD_CI_TOOL_REPO', 'continuo')}` (never a per-song special case).\n"
            f"3. Land a bidirectional-tested fix on `continuo/main`, install `cno` (`./bin/install ship`), and re-verify `{repro_slug}` first:\n"
            f"   {repro_verify}\n"
            f"   Full cluster check (sibling projects also auto-clear on the post-fix wave re-run):\n"
            f"   {verify_cmds}\n"
            f"4. {share_step} Slot #{slot_num or '?'} releases cleanly on completion{release_hint}."
        )
    slug = repro_slug
    return (
        f"You own Mix CI auto-fix Order #{order_id} for {names} ({slug}, stage {group['stage']}: {group['label']}).{sibling_note}\n\n"
        f"Failing assertions:\n{asserts}\n\n"
        f"Steps:\n"
        f"1. Follow `board` skill; set `board worker eta` early.\n"
        f"2. Before touching mix goals or plugins, inspect git log, sequences, and `render_set`: if the repo already "
        f"contains a finished custom/binaural/alternate master sequence and CI was pointed at an older sequence, DO NOT "
        f"overwrite it — pause CI (`board ci register {slug} --status paused`) or retarget CI, and explain plainly to `@{USER}`.\n"
        f"3. Otherwise diagnose & fix the project/mix issue cleanly (no hand-mix hacks), push to the project repo's `origin/main`.\n"
        f"4. Verify green with: {verify_cmds}\n"
        f"5. {share_step}"
    )


def sweep_ci_fixes(
    conn: sqlite3.Connection,
    *,
    stage: str = "a",
    max_concurrent: int | None = None,
    slots: int | None = None,
    triage_threshold: int | None = None,
    debounce_s: int | float | None = None,
    slot_root: str | Path | None = None,
    triage_model: str | None = None,
    max_attempts_per_group: int = 2,
    attempt_window_sec: float = 86400.0,
    dry_run: bool = False,
    spawn_workers: bool = True,
    prepare_worktrees: bool = False,
    enable_triage: bool = True,
    host_capacity_ok: bool = True,
    host: str = "homebase",
    orders: list[dict[str, Any]] | None = None,
    workers: list[dict[str, Any]] | None = None,
    order_fn: Callable[..., dict[str, Any]] | None = None,
    spawn_fn: Callable[..., dict[str, Any] | None] | None = None,
    triage_fn: Callable[[list[dict[str, Any]], str], Any] | None = None,
    rerun_fn: Callable[[], Any] | None = None,
    continuo_dir: Path | None = None,
    now_ts: float | None = None,
    lock_dir: Path | None = None,
) -> dict[str, Any]:
    """Option C 3-stage Mix CI fixer sweep:
    Stage 0: Wave debounce + deterministic root-cause clustering + fastest sentinel reproducer.
    Stage 1: Optional cheap 1-turn triage pass when unowned clusters >= triage_threshold.
    Stage 2: Reusable warm build worktree slots (continuo-ci-slot-1..K) + fresh 0-token session per cluster.
    """
    ensure_ci_schema(conn)
    if get_ci_pause_state(conn)["paused"]:   # nothing may be mixed, so no fixer could check its fix
        return {"ok": True, "dry_run": dry_run, "paused": True, "active_fixers": 0, "max_concurrent": 0, **{k: [] for k in (
            "dispatched", "deferred", "skipped_owned", "skipped_stale", "skipped_already_attempted")}}
    eff_slots_ov = slots if slots is not None else max_concurrent
    cfg = get_ci_fixer_config(
        conn,
        slots=eff_slots_ov,
        triage_threshold=triage_threshold,
        debounce_s=debounce_s,
        slot_root=slot_root,
        triage_model=triage_model,
    )
    cap = max(0, int(cfg["slots"]))

    cinfo = build_ci_clusters(
        conn,
        stage=stage,
        include_owned=False,
        continuo_dir=continuo_dir,
        orders=orders,
        workers=workers,
        debounce_s=cfg["debounce_s"],
        slots=cap,
        triage_threshold=cfg["triage_threshold"],
        slot_root=cfg["slot_root"],
        triage_model=cfg["triage_model"],
        max_attempts_per_group=max_attempts_per_group,
        attempt_window_sec=attempt_window_sec,
        now_ts=now_ts,
        host=host,
    )
    debounce = cinfo["debounce"]
    active_fixers_count = int(cinfo["active_fixers"])
    skipped_owned = list(cinfo["skipped_owned"])
    skipped_stale = list(cinfo["skipped_stale"])
    open_orders = list(orders) if orders is not None else _load_open_orders_from_conn(conn)
    active_order_ids = {
        int(o["id"])
        for o in open_orders
        if str(o.get("status") or "") in ("open", "running", "waiting", "blocked") and o.get("id") is not None
    }

    # If a recently delivered upstream fix predates stale red runs, trigger wave re-run BEFORE dispatching more fixers.
    rerun_triggered = False
    if cinfo.get("post_fix_rerun_needed") and not dry_run and rerun_fn is not None:
        with contextlib.suppress(Exception):
            rerun_fn()
            rerun_triggered = True

    if debounce.get("debounced"):
        deferred_wave = [
            {
                "key": c["key"],
                "projects": c["project_slugs"],
                "reproducer": c["reproducer_slug"],
                "reason": f"wave_debounced ({debounce['reason']})",
            }
            for c in cinfo["clusters"]
        ]
        return {
            "ok": True,
            "dry_run": dry_run,
            "config": cfg,
            "max_concurrent": cap,
            "active_fixers": active_fixers_count,
            "debounce": debounce,
            "triage": {"ran": False, "used": False, "fallback": False, "reason": "wave_debounced"},
            "rerun_triggered": rerun_triggered,
            "slots": cinfo["slots"],
            "dispatched": [],
            "skipped_owned": skipped_owned,
            "skipped_stale": skipped_stale,
            "skipped_already_attempted": [],
            "deferred": deferred_wave,
        }

    # Separate loop-guarded clusters before triage so triage only sees actionable unowned clusters.
    actionable_clusters: list[dict[str, Any]] = []
    skipped_already_attempted: list[dict[str, Any]] = []
    for c in cinfo["clusters"]:
        if c.get("loop_blocked_reason"):
            skipped_already_attempted.append({
                "key": c["key"],
                "fingerprint": c["fingerprint"],
                "projects": c["project_slugs"],
                **({"prior_order_id": c["prior_order_id"]} if c.get("prior_order_id") is not None else {}),
                **({"prior_status": c["prior_status"]} if c.get("prior_status") is not None else {}),
                "reason": c["loop_blocked_reason"],
            })
        else:
            actionable_clusters.append(c)

    # Stage 1: Optional cheap 1-turn triage pass when len(actionable_clusters) >= triage_threshold.
    allow_live_triage = (
        enable_triage
        and os.environ.get("BOARD_CI_NO_TRIAGE") != "1"
        and (
            bool(os.environ.get("BOARD_CI_TRIAGE_CMD"))
            or os.environ.get("BOARD_CI_TRIAGE_LIVE") == "1"
            or (not _db_is_temp_path(conn) and not os.environ.get("BOARD_DB"))
        )
    )
    if enable_triage:
        ordered_groups, triage_meta = run_ci_triage_pass(
            actionable_clusters,
            triage_threshold=int(cfg["triage_threshold"]),
            triage_model=str(cfg["triage_model"] or ""),
            triage_fn=triage_fn,
            allow_live_cli=allow_live_triage,
        )
    else:
        ordered_groups = list(actionable_clusters)
        triage_meta = {"ran": False, "used": False, "fallback": False, "reason": "disabled_by_caller"}

    slots_available = max(0, cap - active_fixers_count)
    dispatched: list[dict[str, Any]] = []
    deferred_cap: list[dict[str, Any]] = []
    cdir = continuo_dir or default_continuo_dir()
    preview_free_nums = [s["slot_num"] for s in cinfo["slots"] if s["status"] == "free"]

    for g in ordered_groups:
        fp = g["fingerprint"]
        if not host_capacity_ok:
            deferred_cap.append({"key": g["key"], "projects": g["project_slugs"], "reproducer": g["reproducer_slug"], "reason": "host_at_capacity"})
            continue
        if len(dispatched) >= slots_available:
            deferred_cap.append({"key": g["key"], "projects": g["project_slugs"], "reproducer": g["reproducer_slug"], "reason": f"concurrency_cap ({cap})"})
            continue

        proj_str = ", ".join(g["project_names"][:3]) + (f" +{len(g['project_names']) - 3}" if len(g["project_names"]) > 3 else "")
        title = f"Mix CI red ({proj_str} stage {g['stage']}): {g['label']}"[:120]
        ben_words = "\n".join([
            f"Auto-swept Mix CI red cluster `{g['key']}` (fastest reproducer: {g['reproducer_slug']}; "
            f"projects: {', '.join(g['project_slugs'])}, stage {g['stage']}):",
            *g["failure_lines"][:10],
        ])
        verify_cmd = " && ".join(
            f"board ci run --project {s} --stage {g['stage']} --json" for s in g["project_slugs"]
        )
        deliverable = (
            f"Fix {'upstream cno root cause' if g['is_upstream'] else 'project CI failure'} ({g['label']}) "
            f"starting from fastest sentinel `{g['reproducer_slug']}` for {proj_str} (stage {g['stage']}), "
            f"verify green via `{verify_cmd}`."
        )
        rc_tokens = " ".join(f"ci-root-cause:{rk}" for rk in (g.get("cluster_keys") or [g["key"]]))
        note = f"{rc_tokens} ci-fp:{fp} repro:{g['reproducer_slug']} auto-dispatched from ci_run {','.join(g['run_uids'])}"

        repro_slug = str(g["reproducer_slug"])
        slug_part = re.sub(r"[^a-z0-9-]+", "-", repro_slug.lower()).strip("-")[:18] or "mix"

        if dry_run:
            preview_slot_num = preview_free_nums.pop(0) if preview_free_nums else None
            preview_slot_path = str(fixer_slot_path(preview_slot_num, cfg["slot_root"])) if preview_slot_num is not None else ""
            dispatched.append({
                "key": g["key"],
                "cluster_keys": g.get("cluster_keys") or [g["key"]],
                "fingerprint": fp,
                "reproducer": repro_slug,
                "siblings": g.get("sibling_slugs") or [],
                "projects": g["project_slugs"],
                "run_uids": g["run_uids"],
                "title": title,
                "is_upstream": g["is_upstream"],
                "slot_num": preview_slot_num,
                "slot_path": preview_slot_path,
                "dry_run": True,
                "order_id": None,
                "worker": f"w-ci-slot-{preview_slot_num}-{slug_part}" if preview_slot_num is not None else "",
            })
            continue

        # Stage 2: Reserve warm slot atomically (prepare/reset git worktree preserving build/ for upstream fixes).
        slot_info: dict[str, Any] | None = None
        if spawn_workers and spawn_fn is not None:
            slot_info = acquire_fixer_slot(
                conn,
                host=host,
                max_slots=cap,
                slot_root=cfg["slot_root"],
                continuo_dir=cdir,
                cluster_key=g["key"],
                live_workers=workers,
                open_order_ids=active_order_ids,
                prepare_worktree=bool(prepare_worktrees and g["is_upstream"]),
                lock_dir=lock_dir,
            )
            if slot_info is None:
                deferred_cap.append({
                    "key": g["key"],
                    "projects": g["project_slugs"],
                    "reproducer": repro_slug,
                    "reason": f"concurrency_cap ({cap} warm slots busy)",
                })
                continue

        order_id = None
        if order_fn is not None:
            created = order_fn(
                title=title,
                ben_words=ben_words,
                deliverable=deliverable,
                verify_cmd=verify_cmd,
                room="continuo-mix",
                note=note + (f" ci-slot:{slot_info['slot_num']}" if slot_info else ""),
            )
            order_id = created.get("id")
        if order_id is not None:
            active_order_ids.add(int(order_id))
            ts = now_utc()
            for ruid in g["run_uids"]:
                conn.execute(
                    "UPDATE ci_runs SET fix_order_id = ?, updated_at = ? WHERE uid = ?",
                    (int(order_id), ts, ruid),
                )
            conn.commit()

        worker_name = ""
        spawn_err = ""
        if spawn_workers and spawn_fn is not None and order_id is not None:
            snum = slot_info["slot_num"] if slot_info else (len(dispatched) + 1)
            worker_short = f"ci-slot-{snum}-{slug_part}"
            if slot_info is not None:
                conn.execute(
                    "UPDATE ci_fixer_slots SET worker = ?, order_id = ?, updated_at = ? WHERE host = ? AND slot_num = ?",
                    (f"w-{worker_short}", int(order_id), now_utc(), host, snum),
                )
                conn.commit()
                slot_info["worker"] = f"w-{worker_short}"
                slot_info["order_id"] = int(order_id)
                g["slot"] = slot_info

            if g["is_upstream"] and slot_info is not None and (prepare_worktrees or Path(slot_info["worktree_path"]).is_dir()):
                target_dir = slot_info["worktree_path"]
            elif g["is_upstream"]:
                target_dir = slot_info["worktree_path"] if slot_info is not None else str(cdir)
            else:
                target_dir = g["local_dirs"][0] if g["local_dirs"] else str(cdir)

            prompt = _build_fixer_prompt(g, int(order_id), slot=slot_info)
            try:
                sp = spawn_fn(
                    name=worker_short,
                    order_id=int(order_id),
                    directory=target_dir,
                    worktree_branch="",
                    prompt=prompt,
                    group=g,
                )
                if isinstance(sp, dict):
                    worker_name = str(sp.get("session") or sp.get("worker") or f"w-{worker_short}")
            except Exception as exc:
                spawn_err = str(exc)[:200]
                if slot_info is not None:
                    release_fixer_slot(conn, host=host, slot_num=slot_info["slot_num"], slot_root=cfg["slot_root"], lock_dir=lock_dir)
                    slot_info = None
        elif slot_info is not None and order_id is None:
            release_fixer_slot(conn, host=host, slot_num=slot_info["slot_num"], slot_root=cfg["slot_root"], lock_dir=lock_dir)
            slot_info = None

        dispatched.append({
            "key": g["key"],
            "cluster_keys": g.get("cluster_keys") or [g["key"]],
            "fingerprint": fp,
            "reproducer": repro_slug,
            "siblings": g.get("sibling_slugs") or [],
            "projects": g["project_slugs"],
            "run_uids": g["run_uids"],
            "title": title,
            "is_upstream": g["is_upstream"],
            "slot_num": slot_info["slot_num"] if slot_info else None,
            "slot_path": slot_info["worktree_path"] if slot_info else "",
            "order_id": order_id,
            "worker": worker_name,
            **({"spawn_error": spawn_err} if spawn_err else {}),
        })

    return {
        "ok": True,
        "dry_run": dry_run,
        "config": cfg,
        "max_concurrent": cap,
        "active_fixers": active_fixers_count,
        "debounce": debounce,
        "triage": triage_meta,
        "rerun_triggered": rerun_triggered,
        "slots": list_fixer_slots(
            conn,
            host=host,
            max_slots=cap,
            slot_root=cfg["slot_root"],
            live_workers=workers,
            open_order_ids=active_order_ids,
            reconcile=False,
        ),
        "dispatched": dispatched,
        "skipped_owned": skipped_owned,
        "skipped_stale": skipped_stale,
        "skipped_already_attempted": skipped_already_attempted,
        "deferred": deferred_cap,
    }


OPS_MAX_QUEUED_JOBS = 2
_CNO_BUILD_LOG_RE = re.compile(r"\bcno\s+(\d+)\s+\(([0-9a-f]{7,40})\)", re.I)


def snapshot_code_fingerprint(extra_paths: list[Path] | None = None) -> tuple[tuple[str, int, int], ...]:
    """Capture (path, mtime_ns, size) for mix_ci.py and optional caller scripts to detect deploys mid-run."""
    paths: list[Path] = [Path(__file__).resolve()]
    for p in (extra_paths or []):
        try:
            rp = Path(p).resolve()
        except OSError:
            continue
        if rp not in paths:
            paths.append(rp)
    out: list[tuple[str, int, int]] = []
    for p in paths:
        try:
            st = p.stat()
            out.append((str(p), int(st.st_mtime_ns), int(st.st_size)))
        except OSError:
            out.append((str(p), 0, 0))
    return tuple(out)


def code_changed_on_disk(initial_fp: tuple[tuple[str, int, int], ...] | None) -> bool:
    """Return True if any fingerprinted Python source file changed mtime or size since initial_fp."""
    if not initial_fp:
        return False
    for path_s, old_mtime, old_size in initial_fp:
        try:
            st = Path(path_s).stat()
            if int(st.st_mtime_ns) != old_mtime or int(st.st_size) != old_size:
                return True
        except OSError:
            if old_mtime != 0 or old_size != 0:
                return True
    return False


def _git_commit_exists(repo_dir: Path | None, sha: str) -> bool:
    if not repo_dir or not sha or not repo_dir.is_dir():
        return False
    try:
        r = subprocess.run(
            ["git", "-C", str(repo_dir), "rev-parse", "--verify", "--quiet", f"{sha}^{{commit}}"],
            capture_output=True, text=True, timeout=5,
        )
        return r.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _is_sha_ahead(
    repo_dir: Path | None,
    older_sha: str,
    newer_sha: str,
    *,
    cache: dict[tuple[str, str], bool] | None = None,
) -> bool:
    """True when newer_sha is strictly ahead of older_sha (older_sha is a proper ancestor of newer_sha, or empty)."""
    new_s = (newer_sha or "").strip()
    old_s = (older_sha or "").strip()
    if not new_s:
        return False
    if not old_s:
        return True
    if _same_sha(old_s, new_s):
        return False
    if not repo_dir or not repo_dir.is_dir():
        return False
    key = (old_s[:12], new_s[:12])
    if cache is not None and key in cache:
        return cache[key]
    ok = False
    try:
        r = subprocess.run(
            ["git", "-C", str(repo_dir), "merge-base", "--is-ancestor", old_s, new_s],
            capture_output=True, text=True, timeout=5,
        )
        ok = r.returncode == 0
    except (OSError, subprocess.SubprocessError):
        ok = False
    if cache is not None:
        cache[key] = ok
    return ok


def ops_lag_allows_project(
    proj: dict[str, Any],
    *,
    ops_sha: str,
    target_sha: str,
    continuo_dir: Path | None = None,
    lag_changed_subs: list[str] | None = None,
    manifest_current: bool = False,
    ahead_cache: dict[tuple[str, str], bool] | None = None,
) -> tuple[bool, str]:
    """Decide whether a lagging ops-cno-worker build (ops_sha != target_sha) is valid to run PROJ.

    Allows execution when EITHER:
      1) No subsystem used by PROJ changed in `ops_sha..target_sha`, OR
      2) `target_sha` is still building Linux ARM64 (`not manifest_current`) AND `ops_sha` is
         strictly ahead of `proj['last_cno_sha']` (so ops advances the project with honest provenance).
    """
    if _same_sha(ops_sha, target_sha):
        return True, "sha_matches"
    if not ops_sha or not target_sha:
        return False, "missing_sha"
    if continuo_dir is not None and _is_sha_ahead(continuo_dir, target_sha, ops_sha, cache=ahead_cache):
        return True, "ops_newer_than_target"

    eff_subs = lag_changed_subs
    if eff_subs is None and continuo_dir is not None and _git_commit_exists(continuo_dir, ops_sha) and _git_commit_exists(continuo_dir, target_sha):
        eff_subs, _ = detect_changed_subsystems(continuo_dir, ops_sha, target_sha)

    if eff_subs is not None and not project_affected_by(proj.get("subsystems") or [], eff_subs):
        return True, "unaffected_subsystems"

    if not manifest_current and continuo_dir is not None:
        last_sha = str(proj.get("last_cno_sha") or "").strip()
        if not last_sha or _is_sha_ahead(continuo_dir, last_sha, ops_sha, cache=ahead_cache):
            return True, "ops_ahead_while_building"

    return False, "lag_affects_project"


def _normalize_repo_id(repo: str) -> str:
    s = str(repo or "").strip().lower()
    if s.startswith("git@github.com:"):
        s = s[len("git@github.com:"):]
    elif "github.com/" in s:
        s = s.split("github.com/", 1)[1]
    if s.endswith(".git"):
        s = s[:-4]
    return s.strip("/")


def _extract_ops_cloud_maps(ops_worker: dict[str, Any] | None) -> tuple[set[str] | None, dict[str, str]]:
    """Return (slugs_set_or_None, repo_id_to_slug) from ops_worker['cloud_projects'] that have uploaded files."""
    if not isinstance(ops_worker, dict):
        return None, {}
    raw = ops_worker.get("cloud_projects")
    if not isinstance(raw, list) or not raw:
        return None, {}
    slugs: set[str] = set()
    by_repo: dict[str, str] = {}
    for item in raw:
        if not isinstance(item, dict):
            continue
        sl = str(item.get("slug") or "").strip()
        if not sl:
            continue
        # When file_count is explicitly reported as 0, skip so Mix CI never wastes an ops job on empty storage.
        if "file_count" in item and item["file_count"] is not None:
            try:
                if int(item["file_count"]) <= 0:
                    continue
            except (TypeError, ValueError):
                pass
        slugs.add(sl)
        rp = _normalize_repo_id(str(item.get("repo") or ""))
        if rp:
            by_repo[rp] = sl
    return (slugs if slugs else set()), by_repo


def _extract_ops_empty_cloud_slugs(ops_worker: dict[str, Any] | None) -> set[str]:
    """Return cloud project slugs explicitly reported with file_count == 0."""
    if not isinstance(ops_worker, dict):
        return set()
    raw = ops_worker.get("cloud_projects")
    if not isinstance(raw, list):
        return set()
    empty: set[str] = set()
    for item in raw:
        if not isinstance(item, dict):
            continue
        sl = str(item.get("slug") or "").strip()
        if not sl or "file_count" not in item or item["file_count"] is None:
            continue
        try:
            if int(item["file_count"]) <= 0:
                empty.add(sl)
        except (TypeError, ValueError):
            pass
    return empty


def resolve_ops_cloud_slug(
    proj: dict[str, Any],
    *,
    ops_cloud_slugs: set[str] | None = None,
    ops_cloud_repos: dict[str, str] | None = None,
) -> str:
    """Resolve the continuo.fm cloud project slug for PROJ (by slug, share slug, or repo URL)."""
    slug = str(proj.get("slug") or "").strip()
    share_slug = str(proj.get("deliver_share") or "").strip()
    repo_id = _normalize_repo_id(str(proj.get("repo") or ""))
    if ops_cloud_repos and repo_id and repo_id in ops_cloud_repos:
        return ops_cloud_repos[repo_id]
    if ops_cloud_slugs is None:
        return slug
    if slug in ops_cloud_slugs:
        return slug
    if share_slug and share_slug in ops_cloud_slugs:
        return share_slug
    return ""


def select_ci_runners(
    *,
    cno_info: dict[str, Any],
    ops_worker: dict[str, Any] | None = None,
    hosts: list[dict[str, Any]] | None = None,
    local_host: str = "homebase",
    allow_ops: bool = True,
    allow_peer: bool = True,
    continuo_dir: Path | None = None,
    projects: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Deterministically evaluate available Mix CI runners: homebase + ops-cno-worker + AC peer (50% cap when active)."""
    target_sha = str(cno_info.get("installed_sha") or cno_info.get("origin_sha") or "").strip()
    target_short = target_sha[:7]
    target_build = str(cno_info.get("installed_build") or "").strip()
    if not target_build and ops_worker:
        hb_o = (ops_worker.get("homebase") or {})
        if hb_o.get("build"):
            target_build = f"cno {hb_o['build']}"
    if not target_short and ops_worker:
        target_short = str((ops_worker.get("homebase") or {}).get("short_sha") or (ops_worker.get("origin") or {}).get("short_sha") or "")[:7]
        if not target_sha:
            target_sha = target_short

    runners: list[dict[str, Any]] = []

    # 1. Local host (homebase)
    local_entry = next((h for h in (hosts or []) if str(h.get("host") or "").lower() == local_host.lower()), None)
    local_hl = (local_entry or {}).get("host_load") or local_entry or {}
    local_cpus = int(local_hl.get("cpus") or os.cpu_count() or 4)
    local_util = local_hl.get("utilization_pct")
    local_at_cap = bool(local_hl.get("at_cap"))
    local_active_w = int((local_entry or {}).get("active_workers") or 0)
    local_busy = bool(local_at_cap or (isinstance(local_util, (int, float)) and local_util >= 45) or local_active_w >= 3)
    local_slots = 1 if local_at_cap else 2
    local_reason = (
        f"local primary ({local_cpus} cores"
        + (f", {int(local_util)}% busy" if isinstance(local_util, (int, float)) else "")
        + f", {local_slots} parallel slot{'s' if local_slots != 1 else ''})"
    )
    local_caps = (
        node_caps.normalize_node_capabilities(local_entry.get("capabilities"), host=local_host, host_load=local_hl)
        if isinstance((local_entry or {}).get("capabilities"), dict)
        else node_caps.collect_local_capabilities()
    )
    runners.append({
        "id": local_host,
        "kind": "local",
        "ready": True,
        "slots": local_slots,
        "cpus": local_cpus,
        "busy": local_busy,
        "cno_build": target_build or target_short,
        "cno_sha": target_short,
        "capabilities": local_caps,
        "reason": local_reason,
    })

    # 2. ops-cno-worker (GCP ARM64 VM)
    ops_raw = (ops_worker or {}).get("ops") if isinstance(ops_worker, dict) else None
    ops_jobs = (ops_worker or {}).get("jobs") if isinstance(ops_worker, dict) else None
    if isinstance(ops_raw, dict):
        ops_id = str(ops_raw.get("runner_id") or "ops-cno-worker")
        ops_reach = bool(ops_raw.get("reachable"))
        ops_sha = str(ops_raw.get("cno_sha") or "").strip()
        ops_build = ops_raw.get("cno_build")
        ops_ver = f"cno {ops_build}" if ops_build else (ops_sha or "unknown")
        ops_vcpus = int(ops_raw.get("vcpus") or 2)
        ops_parallel_slots = max(1, min(4, ops_vcpus // 4))
        ops_max_queued = max(OPS_MAX_QUEUED_JOBS, ops_parallel_slots * 2)
        ops_cpu = ops_raw.get("cpu_pct")
        if ops_cpu is None and isinstance(ops_raw.get("load_1m"), (int, float)):
            ops_cpu = max(0, min(100, int(round((float(ops_raw["load_1m"]) / max(1, ops_vcpus)) * 100.0))))
        ops_running = len((ops_jobs or {}).get("running") or []) if isinstance(ops_jobs, dict) else 0
        ops_queued = len((ops_jobs or {}).get("queued") or []) if isinstance(ops_jobs, dict) else 0
        origin_sha_cand = str(
            cno_info.get("origin_sha")
            or ((ops_worker or {}).get("origin") or {}).get("sha")
            or ((ops_worker or {}).get("origin") or {}).get("short_sha")
            or ""
        ).strip()
        m_tb = re.search(r"\b(\d+)\b", target_build)
        target_build_num = int(m_tb.group(1)) if m_tb else None
        if target_build_num is None and isinstance(ops_worker, dict):
            hb_b = (ops_worker.get("homebase") or {}).get("build")
            if isinstance(hb_b, int):
                target_build_num = hb_b
        ops_build_num = int(ops_build) if isinstance(ops_build, int) or (isinstance(ops_build, str) and ops_build.isdigit()) else None
        ops_at_origin = bool(ops_sha and origin_sha_cand and _same_sha(ops_sha, origin_sha_cand))
        ops_newer_build = bool(ops_build_num is not None and target_build_num is not None and ops_build_num >= target_build_num)
        ops_newer_git = bool(
            continuo_dir is not None and ops_sha and target_sha
            and _is_sha_ahead(continuo_dir, target_sha, ops_sha)
        )
        sha_ok = bool(
            (ops_sha and target_short and _same_sha(ops_sha, target_short))
            or ops_at_origin
            or ops_newer_build
            or ops_newer_git
        )
        manifest_ok = bool(ops_raw.get("manifest_current"))
        ops_caps = node_caps.ops_worker_capabilities(ops_worker)
        lag_partial = False
        lag_changed_subs: list[str] | None = None
        lag_eligible_slugs: list[str] = []

        if not allow_ops:
            ops_ready, ops_slots, ops_reason = False, 0, "disabled"
        elif not ops_reach:
            err = str(ops_raw.get("error") or "unreachable")[:80]
            ops_ready, ops_slots, ops_reason = False, 0, f"ops-cno-worker unreachable ({err})"
        elif ops_running >= ops_parallel_slots and ops_queued >= ops_max_queued:
            ops_ready, ops_slots = False, 0
            ops_reason = f"ops-cno-worker queue full ({ops_running} running, {ops_queued} queued)"
        elif not sha_ok:
            wait_step = "auto-update" if manifest_ok else "linux-arm64-cli"
            # Determine if lagging ops_sha is valid for unaffected or older-last_cno_sha projects
            if continuo_dir is not None and ops_sha and target_sha:
                if _git_commit_exists(continuo_dir, ops_sha) and _git_commit_exists(continuo_dir, target_sha):
                    lag_changed_subs, _ = detect_changed_subsystems(continuo_dir, ops_sha, target_sha)
                ahead_cache: dict[tuple[str, str], bool] = {}
                if projects is not None:
                    c_slugs, c_repos = _extract_ops_cloud_maps(ops_worker)
                    for p in projects:
                        if p.get("status", "active") != "active":
                            continue
                        if c_slugs is not None and not resolve_ops_cloud_slug(p, ops_cloud_slugs=c_slugs, ops_cloud_repos=c_repos):
                            continue
                        if not node_caps.node_satisfies(ops_caps, node_caps.project_requirements(p), runner_id=ops_id)[0]:
                            continue
                        ok_p, _ = ops_lag_allows_project(
                            p,
                            ops_sha=ops_sha,
                            target_sha=target_sha,
                            continuo_dir=continuo_dir,
                            lag_changed_subs=lag_changed_subs,
                            manifest_current=manifest_ok,
                            ahead_cache=ahead_cache,
                        )
                        if ok_p:
                            lag_eligible_slugs.append(str(p.get("slug") or ""))
            if lag_eligible_slugs or (projects is None and lag_changed_subs == []):
                lag_partial = True
                ops_ready, ops_slots = True, ops_parallel_slots
                if ops_running >= 1:
                    ops_reason = f"running ({ops_running}/{ops_parallel_slots} running, {ops_queued} queued · lag-eligible {ops_ver})"
                elif lag_changed_subs == []:
                    ops_reason = (
                        f"ready ({ops_ver}, {ops_vcpus} vCPU"
                        + (f", {ops_cpu}% CPU" if ops_cpu is not None else "")
                        + f" · lagging commits unaffected, waiting {wait_step})"
                    )
                else:
                    ops_reason = (
                        f"ready ({ops_ver}, {ops_vcpus} vCPU"
                        + (f", {ops_cpu}% CPU" if ops_cpu is not None else "")
                        + f" · lag-eligible {len(lag_eligible_slugs)} project(s), {target_build or target_short} {wait_step})"
                    )
            else:
                ops_ready, ops_slots = False, 0
                ops_reason = (
                    f"ops-cno-worker on older {ops_ver} ({ops_sha or '?'}) vs {target_build or target_short}; "
                    f"waiting for {wait_step} upgrade"
                )
        elif ops_running >= 1:
            ops_ready, ops_slots = True, ops_parallel_slots
            ops_reason = f"running ({ops_running}/{ops_parallel_slots} running, {ops_queued} queued · accepting next)"
        else:
            ops_ready, ops_slots = True, ops_parallel_slots
            ops_reason = f"ready ({ops_ver}, {ops_vcpus} vCPU" + (f", {ops_cpu}% CPU" if ops_cpu is not None else "") + ")"
        runners.append({
            "id": ops_id,
            "kind": "ops",
            "ready": ops_ready,
            "slots": ops_slots,
            "busy": bool(ops_running >= ops_parallel_slots),
            "reachable": ops_reach,
            "cpus": ops_vcpus,
            "cpu_pct": ops_cpu,
            "cno_build": ops_ver,
            "cno_sha": ops_sha,
            "running_jobs": ops_running,
            "queued_jobs": ops_queued,
            "sha_matches": sha_ok,
            "manifest_current": manifest_ok,
            "lag_partial": lag_partial,
            "lag_changed_subsystems": lag_changed_subs,
            "lag_eligible_slugs": lag_eligible_slugs,
            "capabilities": ops_caps,
            "reason": ops_reason,
        })
    else:
        runners.append({
            "id": "ops-cno-worker",
            "kind": "ops",
            "ready": False,
            "slots": 0,
            "reachable": False,
            "cpus": 2,
            "cpu_pct": None,
            "cno_build": "",
            "cno_sha": "",
            "running_jobs": 0,
            "queued_jobs": 0,
            "sha_matches": False,
            "manifest_current": False,
            "lag_partial": False,
            "lag_changed_subsystems": None,
            "lag_eligible_slugs": [],
            "capabilities": node_caps.ops_worker_capabilities(None),
            "reason": "ops-cno-worker status not yet cached",
        })

    # 3. Awake AC peer(s) (50% CPU cap while the operator is active on AC, full when idle, never on battery)
    for h in (hosts or []):
        hname = str(h.get("host") or "").strip()
        hl = h.get("host_load") if isinstance(h.get("host_load"), dict) else h
        merged_hl = {**h, **hl}
        if (
            not hname
            or hname.lower() in (local_host.lower(), "ops-cno-worker", "ops")
            or bool(merged_hl.get("is_cloud"))
            or str(merged_hl.get("role") or "").strip().lower() == "cloud_worker"
        ):
            continue
        from laptop_policy import laptop_daytime_block_reason
        daytime_why = laptop_daytime_block_reason(merged_hl)
        on_batt = bool(hl.get("on_battery"))
        not_chg = bool(hl.get("not_charging"))
        user_act = bool(hl.get("user_active"))
        at_cap = bool(hl.get("at_cap"))
        mode = str(hl.get("mode") or "full")
        headroom = hl.get("headroom_pct")
        cpu_busy = hl.get("cpu_busy_pct")
        cpu_cap = hl.get("cpu_cap_pct")
        cpus = int(hl.get("cpus") or h.get("cpus") or 4)
        if not allow_peer:
            p_ready, p_slots, p_reason = False, 0, "disabled"
        elif on_batt or not_chg or mode in ("battery", "low_battery"):
            p_ready, p_slots, p_reason = False, 0, "on battery (never spill CI onto battery)"
        elif daytime_why:
            p_ready, p_slots, p_reason = False, 0, daytime_why
        elif mode == "throttled":
            p_ready, p_slots, p_reason = False, 0, f"throttled ({hl.get('reason') or mode})"
        elif at_cap:
            if user_act and isinstance(cpu_cap, (int, float)):
                p_ready, p_slots, p_reason = False, 0, f"at {int(round(cpu_cap))}% active AC cap"
            else:
                p_ready, p_slots, p_reason = False, 0, f"busy/throttled ({mode})"
        elif user_act:
            if isinstance(headroom, (int, float)) and headroom < 10.0:
                p_ready, p_slots, p_reason = False, 0, f"near active AC cap ({int(headroom)}% headroom)"
            else:
                p_ready, p_slots = True, 1
                if isinstance(cpu_busy, (int, float)) and isinstance(cpu_cap, (int, float)):
                    p_reason = f"AC active peer ({cpus} cores, {int(round(cpu_busy))}%/{int(round(cpu_cap))}% CPU)"
                else:
                    hr_s = f", {int(headroom)}% headroom" if isinstance(headroom, (int, float)) else ""
                    p_reason = f"AC active peer ({cpus} cores, 50% cap{hr_s})"
        elif isinstance(headroom, (int, float)) and headroom < 25.0:
            p_ready, p_slots, p_reason = False, 0, f"low CPU headroom ({int(headroom)}%)"
        else:
            p_ready, p_slots = True, 1
            hr_s = f", {int(headroom)}% headroom" if isinstance(headroom, (int, float)) else ""
            p_reason = f"AC idle peer ({cpus} cores{hr_s})"
        peer_caps = node_caps.normalize_node_capabilities(h.get("capabilities"), host=hname, host_load=merged_hl)
        runners.append({
            "id": hname,
            "kind": "peer",
            "ready": p_ready,
            "slots": p_slots,
            "cpus": cpus,
            "cpu_pct": int(round(cpu_busy)) if isinstance(cpu_busy, (int, float)) else None,
            "cpu_cap_pct": int(round(cpu_cap)) if isinstance(cpu_cap, (int, float)) else None,
            "on_battery": on_batt,
            "user_active": user_act,
            "headroom_pct": headroom,
            "overflow_ready": bool(p_ready and local_busy),
            "capabilities": peer_caps,
            "reason": p_reason,
        })

    return {
        "target_cno_sha": target_short,
        "target_cno_build": target_build,
        "local_busy": local_busy,
        "runners": runners,
    }


def plan_parallel_assignments(
    projects: list[dict[str, Any]],
    runner_plan: dict[str, Any],
    *,
    ops_cloud_slugs: set[str] | None = None,
    ops_cloud_repos: dict[str, str] | None = None,
    continuo_dir: Path | None = None,
    stage: str | None = None,
    stage_by_slug: dict[str, str] | None = None,
    cache_root: Path | None = None,
    project_paths: dict[str, Path] | None = None,
) -> list[tuple[dict[str, Any], dict[str, Any]]]:
    """Assign target projects across ready runners matching k8s-style node capabilities."""
    runners = runner_plan.get("runners") or []
    local_r = next((r for r in runners if r["kind"] == "local"), {"id": "homebase", "kind": "local", "ready": True, "slots": 1})
    ops_r = next((r for r in runners if r["kind"] == "ops" and r.get("ready")), None)
    peer_rs = [r for r in runners if r["kind"] == "peer" and r.get("ready")]
    use_peer = bool(peer_rs and (runner_plan.get("local_busy") or len(projects) > int(local_r.get("slots") or 1)))

    # Weighted round-robin pool: ops takes eligible capability-matching cloud-slug projects first,
    # then capability-matching peers, then local.
    assignments: list[tuple[dict[str, Any], dict[str, Any]]] = []
    counts: dict[str, int] = {r["id"]: 0 for r in runners}
    ahead_cache: dict[tuple[str, str], bool] = {}
    target_sha = str(runner_plan.get("target_cno_sha") or "")

    for proj in projects:
        slug = str(proj.get("slug") or "")
        eff_stage = ((stage_by_slug or {}).get(slug) or stage or proj.get("stage") or "a").strip().lower()
        eff_seq = str(proj.get("stage_c_sequence") or proj.get("sequence") or "") if eff_stage == "c" else str(proj.get("sequence") or "")
        ppath = (project_paths or {}).get(slug)
        if ppath is None and cache_root is not None:
            ppath = _locate_existing_isolated_project(proj, cache_root)
        reqs = node_caps.project_requirements(proj, project_path=ppath, sequence=eff_seq)

        def _caps_ok(r: dict[str, Any]) -> bool:
            rcaps = r.get("capabilities")
            if rcaps is None and r.get("kind") == "ops":
                rcaps = node_caps.ops_worker_capabilities(None)
            ok, _ = node_caps.node_satisfies(
                rcaps, reqs, runner_id=str(r.get("id") or ""), cache_root=cache_root, slug=slug,
            )
            return ok

        ops_slug = resolve_ops_cloud_slug(proj, ops_cloud_slugs=ops_cloud_slugs, ops_cloud_repos=ops_cloud_repos)
        candidates: list[dict[str, Any]] = []
        local_ok = _caps_ok(local_r)
        # Stage c (full record + continuo.fm delivery) PREFERS an up-to-date, ready, capability-matching ops-cno-worker
        # (#343, #357). Homebase runs it when ops lacks required plugins/capabilities, is not ready, or BOARD_CI_FORCE_LOCAL=1.
        force_local = os.environ.get("BOARD_CI_FORCE_LOCAL", "").strip().lower() in ("1", "true", "yes")
        if not force_local:
            if ops_r is not None and ops_slug and _caps_ok(ops_r):
                if ops_r.get("sha_matches", True):
                    candidates.append(ops_r)
                elif ops_r.get("lag_partial"):
                    ok_lag, _ = ops_lag_allows_project(
                        proj,
                        ops_sha=str(ops_r.get("cno_sha") or ""),
                        target_sha=target_sha,
                        continuo_dir=continuo_dir,
                        lag_changed_subs=ops_r.get("lag_changed_subsystems"),
                        manifest_current=bool(ops_r.get("manifest_current")),
                        ahead_cache=ahead_cache,
                    )
                    if ok_lag:
                        candidates.append(ops_r)
            if eff_stage != "c" and (use_peer or not local_ok):
                candidates.extend(p for p in peer_rs if _caps_ok(p))
        if local_ok or not candidates:
            candidates.append(local_r)
        if eff_stage == "c" and any(c["kind"] == "ops" for c in candidates):
            pick = next(c for c in candidates if c["kind"] == "ops")
            counts[pick["id"]] = counts.get(pick["id"], 0) + 1
            assignments.append((proj, pick))
            continue
        # Pick candidate with lowest load ratio (assigned / slots); prefer ops strongly when local is busy.
        local_is_busy = bool(runner_plan.get("local_busy"))
        def _cand_key(r: dict[str, Any]) -> tuple[float, int, str]:
            slots = max(1, int(r.get("slots") or 1))
            if r["kind"] == "ops" and local_is_busy:
                eff_slots = float(slots) * 2.0
            elif r["kind"] == "local" and local_is_busy:
                eff_slots = max(0.5, float(slots) * 0.5)
            else:
                eff_slots = float(slots)
            prio = 0 if r["kind"] == "ops" else (1 if r["kind"] == "peer" else 2)
            return (counts.get(r["id"], 0) / eff_slots, prio, r["id"])
        pick = min(candidates, key=_cand_key)
        counts[pick["id"]] = counts.get(pick["id"], 0) + 1
        assignments.append((proj, pick))
    return assignments


def _run_project_on_peer(
    peer_host: str,
    slug: str,
    stage: str,
    *,
    skip_mix: bool = False,
    ignore_pause: bool = False,
    timeout: int = 1800,
) -> dict[str, Any] | None:
    """Dispatch a single project CI run to an idle AC peer Mac over SSH; return run dict or None to fallback."""
    remote_cmd = f"~/bin/board ci run --project {shlex.quote(slug)} --stage {shlex.quote(stage)} --json"
    if skip_mix:
        remote_cmd += " --skip-mix"
    if ignore_pause:
        remote_cmd += " --force"
    try:
        r = subprocess.run(
            ["ssh", "-o", "ConnectTimeout=5", "-o", "BatchMode=yes", peer_host, remote_cmd],
            capture_output=True, text=True, timeout=timeout,
        )
        data = _parse_json_stdout(r.stdout)
        runs = data.get("runs") if isinstance(data, dict) else None
        if isinstance(runs, list) and runs and isinstance(runs[0], dict):
            run_obj = runs[0]
            # If peer lacked local Media/ or failed harness setup, let homebase run it instead.
            if run_obj.get("status") == "error" and "not found" in str(run_obj.get("summary") or "").lower():
                return None
            return run_obj
    except Exception:
        return None
    return None


def _extract_check_json(text: str) -> dict[str, Any]:
    """Extract the cno check --mix --json object from stdout (even when wrapped by cloud-run logs)."""
    s = (text or "").strip()
    if not s:
        return {}
    dec = json.JSONDecoder()
    best: dict[str, Any] = {}
    idx = 0
    while True:
        pos = s.find("{", idx)
        if pos == -1:
            break
        try:
            obj, end = dec.raw_decode(s, pos)
        except ValueError:
            idx = pos + 1
            continue
        if isinstance(obj, dict) and ("assertions" in obj or ("passed" in obj and "failed" in obj)):
            best = obj
        idx = max(pos + 1, end)
    return best


def _path_in_project(named: str, project_dir: Path) -> str:
    """NAMED as a path inside PROJECT_DIR, or "". An absolute path from another folder keeps its longest tail
    that exists here, the rule cno itself opens it by (`relocate_beside`)."""
    named = named.replace("\\", "/")
    if not named.startswith(("/", "~")):
        return named.removeprefix("./")
    parts = [p for p in named.split("/") if p]
    return next((tail for i in range(len(parts)) if (project_dir / (tail := "/".join(parts[i:]))).exists()), "")


def _region_media_files(proj_path: Path | None, seq: str, region: str) -> list[str]:
    """Query the local .cno SQLite DB for the asset paths, relative to the project, that (seq, region) needs."""
    if not proj_path or not proj_path.is_file():
        return []
    files: set[str] = set()
    try:
        conn = sqlite3.connect(f"file:{proj_path}?mode=ro", uri=True, timeout=5)
        try:
            seen_seqs: set[tuple[str, str, tuple[float, float] | None]] = set()
            queue: list[tuple[str, str, tuple[float, float] | None]] = [(seq, region, None)]
            while queue:
                cur_seq, cur_reg, inherited_bounds = queue.pop(0)
                if (cur_seq, cur_reg, inherited_bounds) in seen_seqs:
                    continue
                seen_seqs.add((cur_seq, cur_reg, inherited_bounds))
                s_row = (
                    conn.execute("SELECT id, through FROM sequence WHERE name = ?", (cur_seq,)).fetchone()
                    if cur_seq
                    else conn.execute("SELECT id, through FROM sequence ORDER BY ord LIMIT 1").fetchone()
                )
                if not s_row:
                    continue
                seq_id, through_seq = s_row[0], s_row[1]
                r_bounds: tuple[float, float] | None = inherited_bounds
                if cur_reg:
                    r_row = conn.execute(
                        "SELECT start, finish FROM region WHERE sequence_id = ? AND name = ? LIMIT 1",
                        (seq_id, cur_reg),
                    ).fetchone()
                    if r_row and r_row[0] is not None and r_row[1] is not None:
                        r_bounds = (float(r_row[0]), float(r_row[1]))
                if r_bounds is not None:
                    rows = conn.execute(
                        """SELECT i.src, i.ref_sequence, i.ref_region
                           FROM item i JOIN track t ON t.id = i.track_id
                           WHERE t.sequence_id = ?
                             AND COALESCE(i.at, 0) < ?
                             AND (COALESCE(i.at, 0) + COALESCE(i.len, 0)) > ?""",
                        (seq_id, r_bounds[1], r_bounds[0]),
                    ).fetchall()
                else:
                    rows = conn.execute(
                        """SELECT i.src, i.ref_sequence, i.ref_region
                           FROM item i JOIN track t ON t.id = i.track_id
                           WHERE t.sequence_id = ?""",
                        (seq_id,),
                    ).fetchall()
                # cno opens the first clip on each track of a sequence it reads, even outside the region it mixes.
                rows += conn.execute(
                    """SELECT i.src, NULL, NULL
                       FROM item i JOIN track t ON t.id = i.track_id
                       WHERE t.sequence_id = ? AND i.src IS NOT NULL AND NOT EXISTS (
                         SELECT 1 FROM item e WHERE e.track_id = i.track_id AND e.src IS NOT NULL
                           AND COALESCE(e.at, 0) < COALESCE(i.at, 0))""",
                    (seq_id,),
                ).fetchall()
                for src, ref_seq, ref_reg in rows:
                    if src and (inside := _path_in_project(str(src), proj_path.parent)):
                        files.add(inside)
                    if ref_seq:
                        queue.append((str(ref_seq), str(ref_reg or ""), None))
                # Follow embedded sequences (`embed` table) and `through` sequences preserving region bounds.
                with contextlib.suppress(sqlite3.OperationalError):
                    for (emb_seq,) in conn.execute(
                        "SELECT of_sequence FROM embed WHERE sequence_id = ?", (seq_id,)
                    ).fetchall():
                        if emb_seq:
                            queue.append((str(emb_seq), cur_reg, r_bounds))
                if through_seq:
                    queue.append((str(through_seq), cur_reg, r_bounds))
                # Include any impulse response / asset file referenced by FX parameters on this sequence.
                for (txt,) in conn.execute(
                    """SELECT p.text FROM fx_param p
                       JOIN fx f ON f.id = p.fx_id
                       JOIN track t ON t.id = f.owner_id
                       WHERE f.owner_kind = 'track' AND t.sequence_id = ? AND p.text IS NOT NULL""",
                    (seq_id,),
                ).fetchall():
                    tval = str(txt or "").strip()
                    if tval.lower().endswith((".wav", ".aif", ".aiff", ".flac", ".caf")) \
                            and (inside := _path_in_project(tval, proj_path.parent)):
                        files.add(inside)
        finally:
            conn.close()
    except Exception:
        return []
    return sorted(files)


def _run_project_on_ops(
    proj: dict[str, Any],
    stage: str,
    *,
    cno_info: dict[str, Any],
    cache_root: Path,
    cloud_slug: str = "",
    ops_cno_sha: str = "",
    ops_cno_build: str = "",
    runner_id: str = "ops-cno-worker",
    runner_caps: dict[str, Any] | None = None,
    skip_cno_check: bool = True,
    timeout: int | None = None,
    on_job: Callable[[str], None] | None = None,
) -> dict[str, Any] | None:
    """Dispatch one project CI run to ops-cno-worker via audio-route; return parsed result or None.

    Stage c mixes the whole record and brings the mixed project file back, because delivery renders from it.
    """
    eff_timeout = timeout or (STAGE_C_TIMEOUT_S if stage == "c" else 1800)
    ar = shutil.which("audio-route") or str(Path("~/bin/audio-route").expanduser())
    if not os.path.exists(ar):
        return None
    slug = str(proj.get("slug") or "")
    eff_cloud_slug = (cloud_slug or slug).strip()
    pfile = str(proj.get("project_file") or "")
    seq = proj["stage_c_sequence"] if stage == "c" and proj.get("stage_c_sequence") else (proj.get("sequence") or "")
    if stage == "c" and len(parse_csv_names(seq)) > 1:
        return None  # several masters: the local path mixes and checks each one
    region = ""
    if stage != "c":
        region = (proj.get("stage_b_region") if stage == "b" else "") or proj.get("stage_a_region") or ""

    # Refresh the isolated clone against origin/main so ops-cno-worker never runs a stale commit.
    proj_sha = ""
    file_filters: list[str] = []
    local_proj: Path | None = None
    if proj.get("repo") or proj.get("local_dir"):
        local_proj, proj_sha, _, _ = prepare_isolated_project(proj, cache_root)
    if local_proj is None:
        local_proj = _locate_existing_isolated_project(proj, cache_root)
    work_dir = cache_root / "repos" / slug
    if local_proj is not None and (work_dir / ".git").exists():
        if not (proj.get("repo") or proj.get("local_dir")):
            with contextlib.suppress(Exception):
                r_fetch = subprocess.run(
                    ["git", "-C", str(work_dir), "fetch", "origin", "main", "--depth", "1", "--quiet"],
                    capture_output=True, text=True, timeout=60,
                )
                if r_fetch.returncode == 0:
                    subprocess.run(
                        ["git", "-C", str(work_dir), "reset", "--hard", "FETCH_HEAD"],
                        capture_output=True, text=True, timeout=15,
                    )
        with contextlib.suppress(Exception):
            r_sha = subprocess.run(
                ["git", "-C", str(work_dir), "rev-parse", "HEAD"],
                capture_output=True, text=True, timeout=10,
            )
            if r_sha.returncode == 0 and r_sha.stdout.strip():
                proj_sha = r_sha.stdout.strip()
    if local_proj is not None:
        with contextlib.suppress(ValueError):
            pfile = str(local_proj.relative_to(work_dir))
        if stage == "c" and seq:
            region = _infer_single_region_stage_c(local_proj, seq)
        file_filters = _region_media_files(local_proj, seq, region)

    eff_caps = (
        node_caps.normalize_node_capabilities(runner_caps, host=runner_id)
        if isinstance(runner_caps, dict)
        else node_caps.ops_worker_capabilities(None)
    )
    reqs = node_caps.project_requirements(proj, project_path=local_proj, sequence=seq)
    cap_ok, _cap_missing = node_caps.node_satisfies(
        eff_caps, reqs, runner_id=runner_id, cache_root=cache_root, slug=slug,
    )
    if not cap_ok:
        return None  # runner lacks required plugin/capability: skip R2 media sync and fall back cleanly

    span_parts: list[str] = []
    if seq:
        span_parts += ["--sequence", shlex.quote(seq)]
    if region:
        span_parts += ["--region", shlex.quote(region)]
    if stage == "a":
        if proj.get("stage_a_from_s") is not None:
            span_parts += ["--from", str(proj["stage_a_from_s"])]
        if proj.get("stage_a_to_s") is not None:
            span_parts += ["--to", str(proj["stage_a_to_s"])]
    span = " ".join(span_parts)
    dl_dir = cache_root / "ops-runs" / f"{slug}-{uuid.uuid4().hex[:8]}"
    dl_dir.mkdir(parents=True, exist_ok=True)
    # cloud-script.js runs cno with shell:false and rejects redirects (>); read cno check JSON from streamed stdout.
    # Use a slash path (`renders/ci-sentinel.wav`) so `cno render --out` writes inside projectDir instead of cno scratch.
    out_rel = "renders/ci-sentinel.wav"
    stems_rel = "renders/stems"
    dump_flag = f" --dump-stems {stems_rel}" if stage == "a" else ""
    script = (
        f"cno version\n"
        f"cno mix {shlex.quote(pfile)} {span}{dump_flag}\n"
        + (
            f"cno check {shlex.quote(pfile)} --mix {span} --json"
            if stage == "c"
            else f"cno render {shlex.quote(pfile)} {span} --no-tests --out {out_rel}\n"
                 f"cno check {shlex.quote(pfile)} --mix {span} --wav {out_rel} --json"
        )
    )
    cmd = [
        ar, "run", "--slug", eff_cloud_slug,
        "--script", script,
        "--output", pfile if stage == "c" else out_rel,
        "--download", str(dl_dir),
    ]
    if stage == "a":
        cmd += ["--output", f"{stems_rel}/lead.wav", "--output", f"{stems_rel}/accomp.wav"]
    if skip_cno_check:
        cmd.append("--skip-cno-check")
    if proj_sha:
        cmd += ["--commit", proj_sha]
    for fpat in file_filters:
        cmd += ["--file", fpat]
    started_at = now_utc()
    try:
        r = run_cloud_job(cmd, timeout=eff_timeout, on_job=on_job)
        is_miss, miss_plugin = node_caps.parse_missing_plugin_error((r.stdout or "") + "\n" + (r.stderr or ""))
        if is_miss:
            with contextlib.suppress(OSError):
                node_caps.record_host_capability_miss(
                    cache_root,
                    runner_id,
                    slug,
                    plugin=miss_plugin,
                    detail=((r.stderr or r.stdout or "").strip()[:240]),
                    advertised_plugins=eff_caps.get("plugins"),
                )
            return None
        chk_data = _extract_check_json(r.stdout)
        if not chk_data:
            return None
        node_caps.clear_host_capability_miss(cache_root, runner_id, slug)
        mixed_project = next((p for p in (dl_dir / pfile, dl_dir / Path(pfile).name) if p.is_file()), None)
        if stage == "c" and mixed_project is None:
            return None
        # Record the exact cno build/SHA ops-cno-worker actually executed (zero false provenance).
        actual_sha = str(ops_cno_sha or "").strip()
        actual_build = str(ops_cno_build or "").strip()
        out_txt = r.stdout or ""
        m_ver = _CNO_BUILD_LOG_RE.search(out_txt)
        if m_ver:
            actual_build = f"cno {m_ver.group(1)} ({m_ver.group(2)[:7]})"
            actual_sha = m_ver.group(2).lower()
        else:
            m_b = re.search(r"^\s*build[:=\s]+(\d+)\b", out_txt, re.I | re.M)
            m_c = re.search(r'^\s*commit[:=\s]+"?([0-9a-f]{7,40})"?', out_txt, re.I | re.M)
            if m_b and m_c:
                actual_sha = m_c.group(1).lower()
                actual_build = f"cno {m_b.group(1)} ({actual_sha[:7]})"
            elif actual_build and actual_sha and "(" not in actual_build:
                actual_build = f"{actual_build} ({actual_sha[:7]})"
        if not actual_sha:
            actual_sha = str(cno_info.get("installed_sha") or cno_info.get("origin_sha") or "")
        if not actual_build:
            actual_build = str(cno_info.get("installed_build") or "")
        dl_wav = dl_dir / out_rel
        if not dl_wav.is_file():
            dl_wav = dl_dir / "ci-sentinel.wav"
        dl_lead = next(
            (p for p in (dl_dir / stems_rel / "lead.wav", dl_dir / "lead.wav") if p.is_file() and p.stat().st_size > 0),
            None,
        )
        dl_residual = next(
            (
                p for p in (
                    dl_dir / stems_rel / "residual.wav",
                    dl_dir / stems_rel / "accomp.wav",
                    dl_dir / "residual.wav",
                    dl_dir / "accomp.wav",
                )
                if p.is_file() and p.stat().st_size > 0
            ),
            None,
        )
        return {
            "chk_data": chk_data,
            "wav_path": str(dl_wav) if dl_wav.is_file() else "",
            "mixed_project_path": str(mixed_project) if mixed_project else "",
            "stem_lead_path": str(dl_lead) if dl_lead else "",
            "stem_residual_path": str(dl_residual) if dl_residual else "",
            "runner_host": "ops-cno-worker",
            "project_sha": proj_sha[:12],
            "cno_sha": actual_sha,
            "cno_build": actual_build,
            "started_at": started_at,
        }
    except Exception:
        return None


def _deliver_ops_mix(
    conn: sqlite3.Connection, proj: dict[str, Any], rec: dict[str, Any], ext: dict[str, Any],
    *, cache_root: Path, use_simq: bool, cno_bin: str,
) -> dict[str, Any]:
    """Put the project ops mixed into the isolated clone and deliver it; a failure is recorded on the run."""
    try:
        mixed = Path(str(ext.get("mixed_project_path") or ""))
        if not mixed.is_file():
            raise RuntimeError("ops returned no mixed project, so there is nothing new to deliver")
        if proj.get("repo") or proj.get("local_dir"):
            clone, _, _, why = prepare_isolated_project(proj, cache_root, rec["uid"])
        else:
            clone, why = _locate_existing_isolated_project(proj, cache_root), "no clone"
        if clone is None:
            raise RuntimeError(f"no checkout to deliver the ops mix from: {why}")
        with contextlib.closing(sqlite3.connect(f"file:{mixed}?mode=ro", uri=True)) as c:
            if c.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                raise RuntimeError("the mixed project from ops is damaged")
        shutil.copy2(mixed, clone)
        deliver_project_ci(
            conn, proj["slug"], run_uid=rec["uid"], proj_path=clone,
            use_simq=use_simq, cache_root=cache_root, cno_bin=cno_bin,
        )
    except Exception as exc:
        conn.execute(
            "UPDATE ci_runs SET delivery_status='failed', delivery_detail=?, updated_at=? WHERE uid=?",
            (f"{type(exc).__name__}: {exc}"[-500:], now_utc(), rec["uid"]),
        )
        conn.commit()
    return _decode_run_row(conn.execute("SELECT * FROM ci_runs WHERE uid = ?", (rec["uid"],)).fetchone())


def _record_external_ci_result(
    conn: sqlite3.Connection,
    proj: dict[str, Any],
    *,
    stage: str,
    trigger: str,
    runner_host: str,
    ext: dict[str, Any],
    cache_root: Path | None = None,
    auto_fix: bool = False,
    order_fn: Callable[..., dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Persist a completed remote (ops-cno-worker or peer) CI check result into SQLite."""
    ensure_ci_schema(conn)
    slug = proj["slug"]
    # If a peer returned a full ci_runs row (from `board ci run --json`), ensure runner_host is recorded.
    if ext.get("uid") and ext.get("status") in ("pass", "fail", "error", "skipped"):
        existing = conn.execute("SELECT * FROM ci_runs WHERE uid = ?", (ext["uid"],)).fetchone()
        if existing:
            return _decode_run_row(existing)
        ts = str(ext.get("finished_at") or ext.get("updated_at") or now_utc())
        conn.execute(
            """INSERT OR REPLACE INTO ci_runs (
                uid, project_slug, stage, status, trigger, cno_sha, cno_build, project_sha,
                runner_host, passed_count, failed_count, metrics_json, delta_json, summary,
                started_at, finished_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                ext["uid"], slug, stage, ext["status"], trigger,
                str(ext.get("cno_sha") or ""), str(ext.get("cno_build") or ""), str(ext.get("project_sha") or ""),
                str(ext.get("runner_host") or runner_host),
                int(ext.get("passed_count") or 0), int(ext.get("failed_count") or 0),
                json.dumps(ext.get("metrics") or {}), json.dumps(ext.get("delta") or {}),
                str(ext.get("summary") or ""), str(ext.get("started_at") or ts), ts, ts,
            ),
        )
        for a in (ext.get("assertions") or []):
            a_uid = str(a.get("uid") or f"res-{uuid.uuid4().hex[:12]}")
            conn.execute(
                """INSERT OR REPLACE INTO ci_stage_results (
                    uid, run_uid, project_slug, stage, assertion_id, ok, measured,
                    threshold, unit, at_s, detail, fix_cmd, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    a_uid, ext["uid"], slug, stage, str(a.get("assertion_id") or a.get("id") or "unknown"),
                    1 if a.get("ok") else 0, a.get("measured"),
                    str(a.get("threshold") or ""), str(a.get("unit") or ""),
                    a.get("at_s"), str(a.get("detail") or ""), str(a.get("fix_cmd") or a.get("fix") or ""), ts,
                ),
            )
        if ext["status"] in ("pass", "fail"):
            conn.execute(
                """UPDATE ci_projects SET last_cno_sha=?, last_status=?, last_run_uid=?, last_summary=?, updated_at=?
                   WHERE slug=?""",
                (str(ext.get("cno_sha") or ""), ext["status"], ext["uid"], str(ext.get("summary") or ""), ts, slug),
            )
        conn.commit()
        return _decode_run_row(conn.execute("SELECT * FROM ci_runs WHERE uid = ?", (ext["uid"],)).fetchone())

    # Raw cno check --mix --json payload from ops-cno-worker
    chk_data = ext.get("chk_data") or {}
    assertions = chk_data.get("assertions") if isinstance(chk_data.get("assertions"), list) else []
    metrics = chk_data.get("metrics") if isinstance(chk_data.get("metrics"), dict) else {}
    passed_count = int(chk_data.get("passed", sum(1 for a in assertions if a.get("ok"))))
    failed_count = int(chk_data.get("failed", sum(1 for a in assertions if not a.get("ok"))))
    status = "pass" if failed_count == 0 else "fail"
    run_uid = f"ci-{slug}-{stage}-{uuid.uuid4().hex[:10]}"
    ts = now_utc()
    delta, diff_notable, delta_summary = compute_metrics_delta(proj.get("baseline_metrics"), metrics)
    fail_ids = [str(a.get("id") or "unknown") for a in assertions if not a.get("ok")]
    summary = (
        f"PASS {passed_count}/{passed_count}" + (f" | Δ {delta_summary}" if delta_summary else "")
        if status == "pass"
        else f"FAIL ({failed_count}): {', '.join(fail_ids[:4])}"
    )
    started_at = str(ext.get("started_at") or ts)
    conn.execute(
        """INSERT INTO ci_runs (
            uid, project_slug, stage, status, trigger, cno_sha, cno_build, project_sha, runner_host,
            passed_count, failed_count, metrics_json, delta_json, diff_notable, summary,
            started_at, finished_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            run_uid, slug, stage, status, trigger,
            str(ext.get("cno_sha") or ""), str(ext.get("cno_build") or ""), str(ext.get("project_sha") or ""), runner_host,
            passed_count, failed_count, json.dumps(metrics), json.dumps(delta),
            1 if diff_notable else 0, summary, started_at, ts, ts,
        ),
    )
    for a in assertions:
        a_uid = f"res-{uuid.uuid4().hex[:12]}"
        conn.execute(
            """INSERT INTO ci_stage_results (
                uid, run_uid, project_slug, stage, assertion_id, ok, measured,
                threshold, unit, at_s, detail, fix_cmd, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                a_uid, run_uid, slug, stage, str(a.get("id") or "unknown"),
                1 if a.get("ok") else 0, a.get("measured"),
                str(a.get("threshold") or ""), str(a.get("unit") or ""),
                a.get("at_s"), str(a.get("detail") or ""), str(a.get("fix") or ""), ts,
            ),
        )
    # Stage downloaded ops WAV + computed stems into <cache_root>/renders/ so board.html plays them seamlessly.
    staged_wav = ""
    staged_lead = ""
    staged_residual = ""
    croot = cache_root or default_cache_root()
    renders_dir = croot / "renders"
    raw_wav = str(ext.get("wav_path") or "")
    if raw_wav and Path(raw_wav).is_file():
        renders_dir.mkdir(parents=True, exist_ok=True)
        dest_wav = renders_dir / f"{run_uid}.wav"
        with contextlib.suppress(OSError):
            shutil.copy2(raw_wav, dest_wav)
            staged_wav = str(dest_wav)
    raw_lead = str(ext.get("stem_lead_path") or "")
    if raw_lead and Path(raw_lead).is_file():
        renders_dir.mkdir(parents=True, exist_ok=True)
        dest_lead = renders_dir / f"{run_uid}-lead.wav"
        with contextlib.suppress(OSError):
            shutil.copy2(raw_lead, dest_lead)
            staged_lead = str(dest_lead)
    raw_res = str(ext.get("stem_residual_path") or "")
    if raw_res and Path(raw_res).is_file():
        renders_dir.mkdir(parents=True, exist_ok=True)
        dest_res = renders_dir / f"{run_uid}-residual.wav"
        with contextlib.suppress(OSError):
            shutil.copy2(raw_res, dest_res)
            staged_residual = str(dest_res)
    if stage == "a" and staged_wav:
        with contextlib.suppress(Exception):
            loc_proj = _locate_project_file(proj, croot)
            record_and_render_mix_sentinels(
                conn,
                proj,
                loc_proj,
                primary_wav=Path(staged_wav),
                primary_lead_wav=Path(staged_lead) if staged_lead else None,
                primary_residual_wav=Path(staged_residual) if staged_residual else None,
                run_uid=run_uid,
                renders_dir=renders_dir,
                cno_sha=str(ext.get("cno_sha") or ""),
                proj_sha=str(ext.get("project_sha") or ""),
                status=status,
                use_simq=False,
                render_secondary=bool(loc_proj is not None and loc_proj.is_file()),
                dump_stems=False,
            )
    if status == "pass":
        new_base_wav = staged_wav or raw_wav or proj.get("baseline_wav_path") or ""
        conn.execute(
            """UPDATE ci_projects SET
                last_cno_sha=?, last_project_sha=COALESCE(NULLIF(?, ''), last_project_sha),
                last_status='pass', last_run_uid=?, last_summary=?,
                baseline_run_uid=?, baseline_metrics_json=?, baseline_wav_path=?, updated_at=?
               WHERE slug=?""",
            (str(ext.get("cno_sha") or ""), str(ext.get("project_sha") or ""), run_uid, summary, run_uid, json.dumps(metrics), new_base_wav, ts, slug),
        )
    else:
        conn.execute(
            """UPDATE ci_projects SET last_cno_sha=?, last_project_sha=COALESCE(NULLIF(?, ''), last_project_sha),
               last_status='fail', last_run_uid=?, last_summary=?, updated_at=?
               WHERE slug=?""",
            (str(ext.get("cno_sha") or ""), str(ext.get("project_sha") or ""), run_uid, summary, ts, slug),
        )
    conn.commit()
    if status == "fail" and auto_fix and order_fn is not None:
        dispatch_fix_for_run(conn, run_uid, order_fn=order_fn)
    return _decode_run_row(conn.execute("SELECT * FROM ci_runs WHERE uid = ?", (run_uid,)).fetchone())


def run_ci_parallel(
    conn_factory: Callable[[], sqlite3.Connection],
    slugs: list[str],
    *,
    stage: str | None = None,
    stage_by_slug: dict[str, str] | None = None,
    changed_since: str = "",
    changed_since_by_slug: dict[str, str] | None = None,
    trigger: str = "manual",
    dry_run: bool = False,
    auto_fix: bool = False,
    skip_mix: bool = False,
    deliver: bool = False,
    use_simq: bool = True,
    local_host: str = "homebase",
    continuo_dir: Path | None = None,
    cache_root: Path | None = None,
    cno_bin: str = "cno",
    ops_worker: dict[str, Any] | None = None,
    hosts: list[dict[str, Any]] | None = None,
    ops_cloud_slugs: set[str] | None = None,
    share_fn: Callable[..., int | None] | None = None,
    order_fn: Callable[..., dict[str, Any]] | None = None,
    ops_exec_fn: Callable[..., dict[str, Any] | None] | None = None,
    peer_exec_fn: Callable[..., dict[str, Any] | None] | None = None,
    code_fingerprint: tuple[tuple[str, int, int], ...] | None = None,
    reload_signal: list[bool] | None = None,
    for_order: int | None = None,
    ignore_pause: bool = False,
) -> list[dict[str, Any]]:
    """Run independent Mix CI projects concurrently across homebase, ops-cno-worker, and idle AC peers."""
    if not slugs:
        return []
    cdir = continuo_dir or default_continuo_dir()
    croot = cache_root or default_cache_root()
    cno_info = get_continuo_head_info(cdir, fetch=False)
    with contextlib.closing(conn_factory()) as c0:
        ensure_ci_schema(c0)
        projects = [p for s in slugs if (p := get_project(c0, s)) is not None]
    if not projects:
        return []

    runner_plan = select_ci_runners(
        cno_info=cno_info,
        ops_worker=ops_worker,
        hosts=hosts,
        local_host=local_host,
        allow_ops=not dry_run and not skip_mix,
        allow_peer=not dry_run,
        continuo_dir=cdir,
        projects=projects,
    )
    detected_slugs, detected_repos = _extract_ops_cloud_maps(ops_worker)
    eff_ops_slugs = ops_cloud_slugs if ops_cloud_slugs is not None else detected_slugs
    assignments = plan_parallel_assignments(
        projects, runner_plan, ops_cloud_slugs=eff_ops_slugs, ops_cloud_repos=detected_repos, continuo_dir=cdir,
        stage=stage, stage_by_slug=stage_by_slug, cache_root=croot,
    )
    sems = {
        r["id"]: threading.Semaphore(max(1, int(r.get("slots") or 1)))
        for r in runner_plan["runners"]
    }
    max_workers = max(1, min(len(assignments), sum(max(0, int(r.get("slots") or 0)) for r in runner_plan["runners"] if r.get("ready"))))
    reload_event = threading.Event()

    def _exec_one(item: tuple[dict[str, Any], dict[str, Any]]) -> dict[str, Any] | None:
        proj, runner = item
        slug = proj["slug"]
        eff_stage = (stage_by_slug or {}).get(slug) or stage or proj.get("stage") or "a"
        eff_since = (changed_since_by_slug or {}).get(slug, changed_since)
        rid = runner["id"]
        rkind = runner["kind"]
        sem = sems.get(rid) or threading.Semaphore(1)
        with sem:
            if reload_event.is_set() or (code_fingerprint is not None and code_changed_on_disk(code_fingerprint)):
                reload_event.set()
                if reload_signal is not None:
                    reload_signal.append(True)
                return None
            if not dry_run:
                with contextlib.closing(conn_factory()) as cg:
                    if active_run_for_project(cg, slug) is not None:
                        return None  # one live run per project
                    overrides_pause = get_ci_pause_state(cg)["paused_at"] if ignore_pause else ""
                    if stop_reason(cg, slug, overrides_pause=overrides_pause, cno_sha=usable_cno_sha(cno_info)) \
                            or album_hold(cg, slug, eff_stage, for_order=for_order):
                        rkind = "local"  # run_project_ci records why nothing runs
            if rkind == "ops" and not dry_run:
                c_slug = resolve_ops_cloud_slug(proj, ops_cloud_slugs=eff_ops_slugs, ops_cloud_repos=detected_repos) or slug
                # A visible running row keeps the tick from starting the same project again while ops works.
                live_uid = f"ci-{slug}-{eff_stage}-ops-{uuid.uuid4().hex[:10]}"
                with contextlib.closing(conn_factory()) as cl:
                    if start_run(cl, {
                        "uid": live_uid, "project_slug": slug, "stage": eff_stage, "trigger": trigger,
                        "cno_sha": str(runner.get("cno_sha") or ""), "cno_build": str(runner.get("cno_build") or ""),
                        "runner_host": rid, "driver": run_driver(local_host), "started_at": now_utc(),
                        "overrides_pause": overrides_pause,
                    }) is not None:
                        return None

                def own_job(job_id: str, uid: str = live_uid) -> None:
                    with contextlib.closing(conn_factory()) as cj:
                        cj.execute("UPDATE ci_runs SET cloud_job_id = ? WHERE uid = ?", (job_id, uid))
                        cj.commit()
                try:
                    with contextlib.closing(conn_factory()) as ch, _run_heartbeat(ch, live_uid):
                        ext = (
                            ops_exec_fn(proj, eff_stage, cno_info=cno_info, cache_root=croot)
                            if ops_exec_fn is not None
                            else _run_project_on_ops(
                                proj, eff_stage, cno_info=cno_info, cache_root=croot, cloud_slug=c_slug,
                                ops_cno_sha=str(runner.get("cno_sha") or ""),
                                ops_cno_build=str(runner.get("cno_build") or ""),
                                runner_id=rid,
                                runner_caps=runner.get("capabilities"),
                                on_job=own_job,
                            )
                        )
                finally:
                    # A run that was stopped keeps its row: it holds the cloud job until the cancel succeeds.
                    with contextlib.closing(conn_factory()) as cl:
                        cl.execute("DELETE FROM ci_runs WHERE uid = ? AND status != 'aborted'", (live_uid,))
                        cl.commit()
                        ended = cl.execute("SELECT * FROM ci_runs WHERE uid = ?", (live_uid,)).fetchone()
                if ended is not None:
                    return _decode_run_row(ended)
                if ext:
                    with contextlib.closing(conn_factory()) as cw:
                        rec = _record_external_ci_result(
                            cw, proj, stage=eff_stage, trigger=trigger,
                            runner_host=rid, ext=ext, cache_root=croot, auto_fix=auto_fix, order_fn=order_fn,
                        )
                        if eff_stage == "c" and rec.get("status") == "pass" and (deliver or proj.get("deliver_auto")) \
                                and (proj.get("deliver_set") or "").strip():
                            rec = _deliver_ops_mix(cw, proj, rec, ext, cache_root=croot, use_simq=use_simq, cno_bin=cno_bin)
                        return rec
            elif rkind == "peer" and not dry_run and eff_stage != "c":
                ext = (
                    peer_exec_fn(rid, slug, eff_stage, skip_mix=skip_mix)
                    if peer_exec_fn is not None
                    else _run_project_on_peer(rid, slug, eff_stage, skip_mix=skip_mix, ignore_pause=ignore_pause)
                )
                if ext:
                    with contextlib.closing(conn_factory()) as cw:
                        return _record_external_ci_result(
                            cw, proj, stage=eff_stage, trigger=trigger,
                            runner_host=rid, ext=ext, cache_root=croot, auto_fix=auto_fix, order_fn=order_fn,
                        )
            # Local execution (or clean fallback when remote runner couldn't execute this project)
            with contextlib.closing(conn_factory()) as cw:
                return run_project_ci(
                    cw,
                    slug,
                    stage=eff_stage,
                    trigger=trigger,
                    changed_since=eff_since,
                    dry_run=dry_run,
                    auto_fix=auto_fix,
                    skip_mix=skip_mix,
                    deliver=deliver,
                    use_simq=use_simq,
                    host=local_host,
                    continuo_dir=cdir,
                    cache_root=croot,
                    cno_bin=cno_bin,
                    share_fn=share_fn,
                    order_fn=order_fn,
                    for_order=for_order,
                    ignore_pause=ignore_pause,
                )

    if max_workers <= 1 or len(assignments) <= 1:
        out: list[dict[str, Any]] = []
        for a in assignments:
            res = _exec_one(a)
            if res is not None:
                out.append(res)
            if reload_event.is_set():
                break
        return out

    results_by_slug: dict[str, dict[str, Any]] = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as pool:
        futs = {pool.submit(_exec_one, a): a[0]["slug"] for a in assignments}
        for fut in concurrent.futures.as_completed(futs):
            slug = futs[fut]
            res = fut.result()
            if res is not None:
                results_by_slug[slug] = res
    return [results_by_slug[p["slug"]] for p in projects if p["slug"] in results_by_slug]


def build_ci_state(
    conn: sqlite3.Connection,
    *,
    continuo_dir: Path | None = None,
    cache_root: Path | None = None,
    has_remote_peer: bool = False,
    orders: list[dict[str, Any]] | None = None,
    workers: list[dict[str, Any]] | None = None,
    ops_worker: dict[str, Any] | None = None,
    hosts: list[dict[str, Any]] | None = None,
    local_host: str = "homebase",
    reconcile_remotes: bool = False,
    remote_probe_interval_sec: float = 180.0,
    remote_probe_fn: Callable[[str], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Return full structured CI state for `board ci status --json`, `/api/ci`, and `board.html`."""
    ensure_ci_schema(conn)
    croot = cache_root or default_cache_root()
    if reconcile_remotes:
        with contextlib.suppress(Exception):
            reap_orphan_running_runs(conn, local_host=local_host)
    if reconcile_remotes and os.environ.get("BOARD_NO_REMOTE_PROBE") != "1":
        with contextlib.suppress(Exception):
            reconcile_pending_remotes(
                conn,
                cache_root=croot,
                min_interval_sec=remote_probe_interval_sec,
                force=False,
                probe_fn=remote_probe_fn,
            )
    projects = list_projects(conn)
    runs = list_runs(conn, limit=40)
    runs_by_uid: dict[str, dict[str, Any]] = {r["uid"]: r for r in runs}
    # Ensure any referenced last_run_uid / baseline_run_uid outside the top 40 runs is loaded for metadata
    extra_uids = {
        uid for p in projects for uid in (p.get("last_run_uid") or "", p.get("baseline_run_uid") or "")
        if uid and uid not in runs_by_uid
    }
    if extra_uids:
        placeholders = ",".join("?" for _ in extra_uids)
        for row in conn.execute(f"SELECT * FROM ci_runs WHERE uid IN ({placeholders})", tuple(extra_uids)):
            dec = _decode_run_row(row)
            runs_by_uid[dec["uid"]] = dec

    def _run_has_audio(uid: str, *, fallback_wav: str = "") -> bool:
        if not is_valid_run_uid(uid):
            return False
        if ci_run_wav_path(uid, cache_root=croot, fallback_path=fallback_wav):
            return True
        if has_remote_peer:
            r_obj = runs_by_uid.get(uid)
            r_host = str((r_obj or {}).get("runner_host") or "").strip().lower()
            loc = local_host.strip().lower()
            if fallback_wav and (not loc or not r_host or r_host != loc):
                return True
            if r_obj and r_host and r_host != loc and (r_obj.get("metrics") or {}).get("has_audio"):
                return True
        return False

    # Attach assertions for the latest run of each project + recent failing runs.
    # If a failed project's last_run_uid was previously overwritten by a skipped row,
    # also load its latest real fail/error run so assertions reflect the actual failure.
    effective_uid_by_slug: dict[str, str] = {}
    for p in projects:
        uid = str(p.get("last_run_uid") or "")
        if p.get("last_status") == "fail" and uid and (runs_by_uid.get(uid) or {}).get("status") == "skipped":
            real_row = conn.execute(
                """SELECT * FROM ci_runs
                   WHERE project_slug = ? AND status IN ('fail', 'error')
                   ORDER BY started_at DESC LIMIT 1""",
                (p["slug"],),
            ).fetchone()
            if real_row is not None:
                dec = _decode_run_row(real_row)
                runs_by_uid[dec["uid"]] = dec
                effective_uid_by_slug[p["slug"]] = dec["uid"]
    want_uids = {effective_uid_by_slug.get(p["slug"], p["last_run_uid"]) for p in projects if p.get("last_run_uid")}
    want_uids.update(r["uid"] for r in runs[:15])
    assertions_by_run: dict[str, list[dict[str, Any]]] = {}
    for uid in want_uids:
        if uid:
            assertions_by_run[uid] = get_run_assertions(conn, uid)
    for r in runs:
        r["assertions"] = assertions_by_run.get(r["uid"], [])
        r["audio_url"] = f"/api/ci/audio/{r['uid']}" if _run_has_audio(r["uid"]) else ""

    runs_by_slug: dict[str, list[dict[str, Any]]] = {}
    for r in runs:
        runs_by_slug.setdefault(r["project_slug"], []).append(r)

    sentinels_by_slug: dict[str, list[dict[str, Any]]] = {}
    for srow in list_mix_sentinels(conn):
        sentinels_by_slug.setdefault(srow["project_slug"], []).append(srow)

    def _sentinel_file_available(raw_path: str) -> bool:
        if not raw_path:
            return False
        p_file = Path(raw_path).expanduser()
        with contextlib.suppress(OSError):
            if p_file.is_file() and p_file.stat().st_size > 0:
                return True
        return bool(has_remote_peer)

    for p in projects:
        uid = p.get("last_run_uid") or ""
        base_uid = p.get("baseline_run_uid") or ""
        base_wav = p.get("baseline_wav_path") or ""
        p["latest_assertions"] = assertions_by_run.get(effective_uid_by_slug.get(p["slug"], uid), [])

        primary_uid = ""
        if uid and _run_has_audio(uid, fallback_wav=base_wav if uid == base_uid else ""):
            primary_uid = uid
        elif base_uid and _run_has_audio(base_uid, fallback_wav=base_wav):
            primary_uid = base_uid
        else:
            for r_cand in runs_by_slug.get(p["slug"], []):
                if r_cand.get("audio_url"):
                    primary_uid = r_cand["uid"]
                    break

        primary_run = runs_by_uid.get(primary_uid) if primary_uid else None
        p["audio_run_uid"] = primary_uid
        p["audio_url"] = f"/api/ci/audio/{primary_uid}" if primary_uid else ""
        # Ben hears, reviews and approves only a project's newest run, once it has passed.
        newest_passed = p.get("last_status") == "pass" and bool(uid)
        p["audio_playable"] = newest_passed and primary_uid == uid
        p["audio_cno_build"] = str((primary_run or {}).get("cno_build") or "")
        p["audio_finished_at"] = str((primary_run or {}).get("finished_at") or "")
        p["audio_stage"] = str((primary_run or {}).get("stage") or p.get("stage") or "")
        p["audio_status"] = str((primary_run or {}).get("status") or "")

        if base_uid and base_uid != primary_uid and _run_has_audio(base_uid, fallback_wav=base_wav):
            base_run = runs_by_uid.get(base_uid)
            p["baseline_audio_run_uid"] = base_uid
            p["baseline_audio_url"] = f"/api/ci/audio/{base_uid}"
            p["baseline_audio_cno_build"] = str((base_run or {}).get("cno_build") or "")
            p["baseline_audio_finished_at"] = str((base_run or {}).get("finished_at") or "")
        else:
            p["baseline_audio_run_uid"] = ""
            p["baseline_audio_url"] = ""
            p["baseline_audio_cno_build"] = ""
            p["baseline_audio_finished_at"] = ""

        # Attach per-mix sentinels (with inline audio + optional computed solo stem & accompaniment residual).
        raw_sents = sentinels_by_slug.get(p["slug"]) or []
        primary_mix_key = normalize_mix_key(p.get("sequence") or "Mix")
        encoded_sents: list[dict[str, Any]] = []
        for idx, s in enumerate(raw_sents):
            mk = str(s.get("mix_key") or "default")
            is_primary = bool(mk == primary_mix_key or (idx == 0 and len(raw_sents) == 1))
            s_uid = str(s.get("run_uid") or "")
            s_run = runs_by_uid.get(s_uid) if s_uid else None
            rendered_at = str(s.get("rendered_at") or (s_run or {}).get("finished_at") or s.get("updated_at") or "")
            raw_wav = str(s.get("wav_path") or "")
            raw_lead = str(s.get("stem_lead_path") or "")
            raw_res = str(s.get("stem_residual_path") or "")
            has_mix_audio = _sentinel_file_available(raw_wav)
            mix_ver = hashlib.sha1(f"{Path(raw_wav).name}|{rendered_at}".encode()).hexdigest()[:10] if has_mix_audio else ""
            audio_u = (
                f"/api/ci/sentinels/{urllib.parse.quote(p['slug'], safe='')}/{urllib.parse.quote(mk, safe='')}/audio?v={mix_ver}"
                if has_mix_audio
                else (p["audio_url"] if is_primary and p["audio_url"] else "")
            )
            has_lead = _sentinel_file_available(raw_lead)
            has_res = _sentinel_file_available(raw_res)
            lead_ver = hashlib.sha1(f"{Path(raw_lead).name}|{rendered_at}".encode()).hexdigest()[:10] if has_lead else ""
            res_ver = hashlib.sha1(f"{Path(raw_res).name}|{rendered_at}".encode()).hexdigest()[:10] if has_res else ""
            lead_u = (
                f"/api/ci/sentinels/{urllib.parse.quote(p['slug'], safe='')}/{urllib.parse.quote(mk, safe='')}/audio?track=lead&v={lead_ver}"
                if has_lead else ""
            )
            res_u = (
                f"/api/ci/sentinels/{urllib.parse.quote(p['slug'], safe='')}/{urllib.parse.quote(mk, safe='')}/audio?track=residual&v={res_ver}"
                if has_res else ""
            )
            approved_at = str(s.get("approved_at") or (p.get("approved_at") if is_primary else "") or "")
            encoded_sents.append({
                "project_slug": p["slug"],
                "mix_key": mk,
                "mix_name": str(s.get("mix_name") or s.get("sequence_name") or mk),
                "sequence_name": str(s.get("sequence_name") or ""),
                "excerpt_title": str(s.get("excerpt_title") or ""),
                "from_s": s.get("from_s"),
                "to_s": s.get("to_s"),
                "run_uid": s_uid,
                "cno_sha": str(s.get("cno_sha") or ""),
                "cno_build": str((s_run or {}).get("cno_build") or (p["audio_cno_build"] if is_primary else "")),
                "project_sha": str(s.get("project_sha") or ""),
                "status": str(s.get("status") or "pending"),
                "sort_order": int(s.get("sort_order") or idx),
                "rendered_at": rendered_at if audio_u else "",
                "updated_at": str(s.get("updated_at") or ""),
                "approved_at": approved_at,
                "approved": bool(approved_at),
                "is_primary": is_primary,
                "has_audio": bool(audio_u),
                "playable": newest_passed and s_uid == uid and s.get("status") == "pass" and bool(audio_u),
                "audio_url": audio_u,
                "has_lead_stem": has_lead,
                "stem_lead_url": lead_u,
                "has_residual_stem": has_res,
                "stem_residual_url": res_u,
                "baseline_audio_url": p["baseline_audio_url"] if is_primary else "",
                "baseline_audio_cno_build": p["baseline_audio_cno_build"] if is_primary else "",
            })
        if not encoded_sents and p.get("status") != "pending-remote":
            seq_lbl = str(p.get("sequence") or "Mix")
            reg_lbl = str(p.get("stage_a_region") or p.get("stage_b_region") or "")
            encoded_sents.append({
                "project_slug": p["slug"],
                "mix_key": primary_mix_key,
                "mix_name": seq_lbl,
                "sequence_name": seq_lbl,
                "excerpt_title": reg_lbl,
                "from_s": p.get("stage_a_from_s"),
                "to_s": p.get("stage_a_to_s"),
                "run_uid": primary_uid,
                "cno_sha": str(p.get("last_cno_sha") or ""),
                "cno_build": p["audio_cno_build"],
                "project_sha": str(p.get("last_project_sha") or ""),
                "status": str(p.get("last_status") or "pending"),
                "sort_order": 0,
                "rendered_at": p["audio_finished_at"] if p["audio_url"] else "",
                "updated_at": str(p.get("updated_at") or ""),
                "approved_at": str(p.get("approved_at") or ""),
                "approved": bool(p.get("approved_at")),
                "is_primary": True,
                "has_audio": bool(p["audio_url"]),
                "playable": p["audio_playable"],
                "audio_url": p["audio_url"],
                "has_lead_stem": False,
                "stem_lead_url": "",
                "has_residual_stem": False,
                "stem_residual_url": "",
                "baseline_audio_url": p["baseline_audio_url"],
                "baseline_audio_cno_build": p["baseline_audio_cno_build"],
            })
        p["sentinels"] = encoded_sents

    attach_ci_owners(conn, projects, runs_by_uid, orders=orders, workers=workers)

    def _ci_proj_sort_key(proj: dict[str, Any]) -> tuple[int, str]:
        if proj.get("status") == "pending-remote":
            rank = 5
        else:
            sents = proj.get("sentinels") or []
            needs_approval = any(
                s.get("playable") and not s.get("approved")
                for s in sents
            ) or (proj.get("last_status") == "pass" and not proj.get("approved_at") and not any(s.get("approved") for s in sents))
            if needs_approval:
                rank = 0
            elif proj.get("last_status") == "running":
                rank = 1
            elif proj.get("last_status") == "fail":
                rank = 2
            elif proj.get("last_status") == "pass":
                rank = 3
            else:
                rank = 4
        return (rank, str(proj.get("name") or proj.get("slug") or "").lower())

    projects.sort(key=_ci_proj_sort_key)

    cdir_eff = continuo_dir or default_continuo_dir()
    cno_head = get_continuo_head_info(cdir_eff, fetch=False)
    runner_plan = select_ci_runners(
        cno_info=cno_head,
        ops_worker=ops_worker,
        hosts=hosts,
        local_host=local_host,
        continuo_dir=cdir_eff,
        projects=projects,
    )
    failing_active = [p for p in projects if p["status"] == "active" and p["last_status"] == "fail"]
    owned_fail = sum(1 for p in failing_active if p.get("owner") is not None)
    counts = {
        "total": len(projects),
        "active": sum(1 for p in projects if p["status"] == "active"),
        "pending_remote": sum(1 for p in projects if p["status"] == "pending-remote"),
        "pass": sum(1 for p in projects if p["status"] == "active" and p["last_status"] == "pass"),
        "fail": len(failing_active),
        "owned_fail": owned_fail,
        "unowned_fail": len(failing_active) - owned_fail,
        "running": sum(1 for p in projects if p["last_status"] == "running"),
        "stale": sum(
            1 for p in projects
            if p["status"] == "active"
            and cno_head.get("origin_sha")
            and p.get("last_cno_sha")
            and not p["last_cno_sha"].startswith(cno_head["origin_sha"][:7])
        ),
    }
    fixer_cfg = get_ci_fixer_config(conn)
    fixer_slots = list_fixer_slots(
        conn,
        host=local_host,
        max_slots=fixer_cfg["slots"],
        slot_root=fixer_cfg["slot_root"],
        live_workers=workers,
        reconcile=False,
    )
    return {
        "cno": cno_head,
        "counts": counts,
        "projects": projects,
        "runs": runs,
        "runners": runner_plan["runners"],
        "ops_worker": ops_worker,
        "fixer_config": fixer_cfg,
        "fixer_slots": fixer_slots,
    }


def normalize_mix_key(raw: str) -> str:
    """Deterministic slug matching continuo-web's normalizeMixKey()."""
    s = unicodedata.normalize("NFKD", str(raw or "").strip().lower())
    s = "".join(ch for ch in s if not unicodedata.combining(ch))
    s = re.sub(r"[^a-z0-9]+", "-", s).strip("-")[:80]
    return s or "default"


def _pick_sentinel_region(regions: list[dict[str, Any]], preferred: str = "") -> tuple[str, float | None, float | None]:
    if preferred:
        pref_low = preferred.strip().lower()
        for r in regions:
            if str(r.get("name") or "").strip().lower() == pref_low:
                start = float(r.get("start") or 0.0)
                finish = float(r.get("finish") or 0.0)
                dur = max(0.0, finish - start)
                if dur >= 60.0:
                    return str(r["name"]), 30.0, 60.0
                if dur > 0.0:
                    return str(r["name"]), 0.0, round(min(30.0, dur), 1)
                return str(r["name"]), 30.0, 60.0
    if not regions:
        return "", None, None
    # Prefer non-archival, starred regions, then regions >= 30s, else first region.
    def _score(r: dict[str, Any]) -> tuple[int, int, int, float]:
        name = str(r.get("name") or "").strip()
        dur = max(0.0, float(r.get("finish") or 0.0) - float(r.get("start") or 0.0))
        is_archival = 1 if re.search(r"\b(?:archival|full|raw|speech|spoken|applause)\b", name, re.I) else 0
        is_starred = 0 if "*" in name else 1
        short = 0 if dur >= 30.0 else 1
        return (is_archival, is_starred, short, float(r.get("ord") or 0))
    chosen = min(regions, key=_score)
    dur = max(0.0, float(chosen.get("finish") or 0.0) - float(chosen.get("start") or 0.0))
    if dur >= 60.0:
        return str(chosen["name"]), 30.0, 60.0
    if dur > 0.0:
        return str(chosen["name"]), 0.0, round(min(30.0, dur), 1)
    return str(chosen["name"]), 30.0, 60.0


_SCRATCH_MIX_RE = re.compile(
    r"(?:\bcno[\s_-]*mix\b|\b(?:test|scratch|tmp|temp|draft|backup|old|copy|candidate|before|after)\b|\blufs\b)",
    re.IGNORECASE,
)


def _sibling_project_sequences(conn: sqlite3.Connection, proj: dict[str, Any]) -> set[str]:
    """Return primary sequence names owned by other active CI projects sharing the same repo/file."""
    slug = str(proj.get("slug") or "").strip().lower()
    repo = str(proj.get("repo") or "").strip().lower()
    pfile = str(proj.get("project_file") or "").strip().lower()
    own_seq = str(proj.get("sequence") or "").strip().lower()
    if not repo and not pfile:
        return set()
    out: set[str] = set()
    for other in list_projects(conn):
        if other.get("status") != "active":
            continue
        if str(other.get("slug") or "").strip().lower() == slug:
            continue
        o_repo = str(other.get("repo") or "").strip().lower()
        o_file = str(other.get("project_file") or "").strip().lower()
        if (repo and o_repo == repo) and (not pfile or not o_file or o_file == pfile):
            o_seq = str(other.get("sequence") or "").strip().lower()
            if o_seq and o_seq != own_seq:
                out.add(o_seq)
    return out


def discover_project_mixes(
    proj_path: Path | None,
    proj: dict[str, Any],
    *,
    sibling_sequences: set[str] | None = None,
) -> list[dict[str, Any]]:
    """Return every distinct real mix sequence (`sequence.kind = 'mix'`) in a .cno/.arc project
    with a deterministic sentinel region and 30s span (excluding sibling-owned sequences,
    scratch/candidate/loudness-variant duplicates, and unreferenced subset copies; falling back
    to the configured primary sequence when a project has no `kind = 'mix'` rows)."""
    cfg_seq = str(proj.get("sequence") or "").strip()
    cfg_reg = str(proj.get("stage_a_region") or proj.get("stage_b_region") or "").strip()
    cfg_from = proj.get("stage_a_from_s")
    cfg_to = proj.get("stage_a_to_s")
    sib_low = {s.strip().lower() for s in (sibling_sequences or set()) if s and s.strip()}

    mixes: list[dict[str, Any]] = []
    if proj_path is not None and proj_path.is_file():
        try:
            c = sqlite3.connect(f"file:{proj_path}?mode=ro", uri=True)
            c.row_factory = sqlite3.Row
            tables = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
            if "sequence" in tables:
                cols = {r[1] for r in c.execute("PRAGMA table_info(sequence)").fetchall()}
                if "kind" in cols:
                    rows = c.execute(
                        "SELECT id, name, ord FROM sequence WHERE kind = 'mix' ORDER BY ord ASC, name ASC"
                    ).fetchall()
                    # Map each mix sequence name (lowercased) -> set of region names explicitly referenced by master sequences.
                    master_refs: dict[str, set[str]] = {}
                    if "item" in tables and "track" in tables:
                        item_cols = {r[1] for r in c.execute("PRAGMA table_info(item)").fetchall()}
                        if {"ref_sequence", "ref_region"} <= item_cols:
                            for mr in c.execute(
                                """SELECT i.ref_sequence, i.ref_region
                                   FROM item i
                                   JOIN track t ON i.track_id = t.id
                                   JOIN sequence s ON t.sequence_id = s.id
                                   WHERE s.kind = 'master' AND i.ref_sequence IS NOT NULL AND i.ref_sequence != ''"""
                            ).fetchall():
                                rseq = str(mr["ref_sequence"] or "").strip().lower()
                                rreg = str(mr["ref_region"] or "").strip()
                                if rseq:
                                    master_refs.setdefault(rseq, set())
                                    if rreg:
                                        master_refs[rseq].add(rreg)

                    # First pass: load regions for each mix sequence so we know the primary's region set.
                    seq_records: list[tuple[sqlite3.Row, str, bool, list[dict[str, Any]]]] = []
                    primary_reg_names: set[str] = set()
                    for r in rows:
                        seq_name = str(r["name"] or "").strip()
                        if not seq_name:
                            continue
                        regs: list[dict[str, Any]] = []
                        if "region" in tables:
                            regs = [
                                dict(rr)
                                for rr in c.execute(
                                    "SELECT name, start, finish, ord FROM region WHERE sequence_id = ? ORDER BY ord ASC, start ASC",
                                    (r["id"],),
                                ).fetchall()
                            ]
                        is_primary = bool(cfg_seq and seq_name.lower() == cfg_seq.lower())
                        if is_primary:
                            primary_reg_names = {str(rr.get("name") or "").strip() for rr in regs if str(rr.get("name") or "").strip()}
                        seq_records.append((r, seq_name, is_primary, regs))

                    for r, seq_name, is_primary, regs in seq_records:
                        seq_low = seq_name.lower()
                        if not is_primary:
                            if not regs:
                                continue
                            if seq_low in sib_low:
                                continue
                            if _SCRATCH_MIX_RE.search(seq_name):
                                continue
                            reg_name_set = {str(rr.get("name") or "").strip() for rr in regs if str(rr.get("name") or "").strip()}
                            ref_regs = master_refs.get(seq_low, set())
                            # Skip secondary sequences whose regions are a strict/full subset of the primary mix,
                            # unless a master sequence explicitly routes distinct regions through a full multi-region mix
                            # (e.g., Duet + Piano routing a duet song in MASTER) rather than a single-take scratch copy.
                            if primary_reg_names and reg_name_set and reg_name_set <= primary_reg_names:
                                if not ref_regs or (len(reg_name_set) <= 1 and len(primary_reg_names) > 1):
                                    continue

                        if is_primary and cfg_reg:
                            reg_name = cfg_reg
                            from_s = float(cfg_from) if cfg_from is not None else 30.0
                            to_s = float(cfg_to) if cfg_to is not None else 60.0
                        else:
                            cand_regs = regs
                            if not is_primary:
                                ref_regs = master_refs.get(seq_low, set())
                                if ref_regs:
                                    matched = [rr for rr in regs if str(rr.get("name") or "").strip() in ref_regs]
                                    if matched:
                                        cand_regs = matched
                            reg_name, from_s, to_s = _pick_sentinel_region(cand_regs, preferred=cfg_reg if is_primary else "")
                        mixes.append({
                            "mix_key": normalize_mix_key(seq_name),
                            "mix_name": seq_name,
                            "sequence": seq_name,
                            "region": reg_name,
                            "from_s": from_s,
                            "to_s": to_s,
                            "is_primary": is_primary,
                            "ord": int(r["ord"] or 0),
                        })
            c.close()
        except sqlite3.Error:
            mixes = []

    if not mixes:
        fallback_name = cfg_seq or "Mix"
        mixes.append({
            "mix_key": normalize_mix_key(fallback_name),
            "mix_name": fallback_name,
            "sequence": cfg_seq,
            "region": cfg_reg,
            "from_s": float(cfg_from) if cfg_from is not None else 30.0,
            "to_s": float(cfg_to) if cfg_to is not None else 60.0,
            "is_primary": True,
            "ord": 0,
        })

    # Deduplicate by mix_key and put the configured primary mix first.
    seen: set[str] = set()
    unique: list[dict[str, Any]] = []
    mixes.sort(key=lambda m: (0 if m["is_primary"] else 1, m["ord"], m["mix_name"].lower()))
    for idx, m in enumerate(mixes):
        if m["mix_key"] in seen:
            continue
        seen.add(m["mix_key"])
        m["sort_order"] = idx
        unique.append(m)
    return unique


def _stage_dumped_stems(stems_dir: Path, out_dir: Path, prefix: str) -> tuple[str, str]:
    """Copy computed `lead.wav` and accompaniment residual (`residual.wav` or `accomp.wav`)
    from `cno mix --dump-stems` into `out_dir` with stable sentinel filenames."""
    lead_out = ""
    res_out = ""
    out_dir.mkdir(parents=True, exist_ok=True)
    lead_src = stems_dir / "lead.wav"
    if lead_src.is_file() and lead_src.stat().st_size > 0:
        dest = out_dir / f"{prefix}-lead.wav"
        with contextlib.suppress(OSError):
            shutil.copy2(lead_src, dest)
            if dest.is_file() and dest.stat().st_size > 0:
                lead_out = str(dest)
    res_src = next(
        (p for p in (stems_dir / "residual.wav", stems_dir / "accomp.wav") if p.is_file() and p.stat().st_size > 0),
        None,
    )
    if res_src is not None:
        dest = out_dir / f"{prefix}-residual.wav"
        with contextlib.suppress(OSError):
            shutil.copy2(res_src, dest)
            if dest.is_file() and dest.stat().st_size > 0:
                res_out = str(dest)
    return lead_out, res_out


def _locate_project_file(proj: dict[str, Any], cache_root: Path | None = None) -> Path | None:
    """Locate a Mix CI project's `.cno`/`.arc` file on disk (preferring a local dir with Media,
    else the isolated CI clone)."""
    croot = cache_root or default_cache_root()
    pfile = str(proj.get("project_file") or "").strip()
    ldir = str(proj.get("local_dir") or "").strip()
    local_cand = (Path(ldir).expanduser() / pfile) if (ldir and pfile) else None
    iso_cand = _locate_existing_isolated_project(proj, croot)
    # Prefer the authoritative git-synced CI repo when it has Media/, falling back to local_dir.
    for cand in (iso_cand, local_cand):
        if cand is not None and cand.is_file() and (cand.parent / "Media").exists():
            return cand
    for cand in (iso_cand, local_cand):
        if cand is not None and cand.is_file():
            return cand
    return None


def _render_sentinel_wav(
    proj_path: Path,
    span_args: list[str],
    target: Path,
    *,
    cno_bin: str = "cno",
    run_env: dict[str, str] | None = None,
    use_simq: bool = False,
) -> bool:
    """Render a 30s sentinel WAV via `cno render` without holding any SQLite lock."""
    r = _run_cmd(
        [cno_bin, "render", str(proj_path), *span_args, "--no-tests", "--out", str(target)],
        env=run_env,
        timeout=300,
        use_simq=use_simq,
        heavy=False,
    )
    return bool(r.returncode == 0 and target.is_file() and target.stat().st_size > 0)


def _dump_stems_dry_run(
    proj_path: Path,
    span_args: list[str],
    out_dir: Path,
    prefix: str,
    *,
    cno_bin: str = "cno",
    run_env: dict[str, str] | None = None,
    use_simq: bool = False,
    ram_gb: float | None = None,
    mix_args: list[str] | None = None,
) -> tuple[str, str]:
    """Extract computed lead + accompaniment residual stems for a sentinel span without mutating
    the `.cno` document (`cno mix --dry-run --dump-stems`)."""
    stems_tmp = out_dir / f".stems-{prefix}-{uuid.uuid4().hex[:6]}"
    try:
        r = _run_cmd(
            [cno_bin, "mix", str(proj_path), *span_args, *(mix_args or []), "--dry-run", "--dump-stems", str(stems_tmp)],
            env=run_env,
            timeout=600,
            use_simq=use_simq,
            ram_gb=ram_gb,
            heavy=True,
        )
        if r.returncode == 0 and stems_tmp.is_dir():
            return _stage_dumped_stems(stems_tmp, out_dir, prefix)
        return "", ""
    finally:
        shutil.rmtree(stems_tmp, ignore_errors=True)


def list_mix_sentinels(conn: sqlite3.Connection, project_slug: str = "", *, include_pruned: bool = False) -> list[dict[str, Any]]:
    ensure_ci_schema(conn)
    clause = "" if include_pruned else "status != 'pruned'"
    if project_slug:
        where = f"project_slug = ? AND {clause}" if clause else "project_slug = ?"
        rows = conn.execute(
            f"SELECT * FROM ci_mix_sentinels WHERE {where} ORDER BY sort_order ASC, mix_key ASC",
            (project_slug,),
        ).fetchall()
    else:
        where = f"WHERE {clause}" if clause else ""
        rows = conn.execute(
            f"SELECT * FROM ci_mix_sentinels {where} ORDER BY project_slug ASC, sort_order ASC, mix_key ASC"
        ).fetchall()
    return [dict(r) for r in rows]


discover_mix_sentinels = discover_project_mixes


def approved_sentinel_dir(project_slug: str, cache_root: Path | None = None) -> Path:
    return (cache_root or default_cache_root()) / "approved-sentinels" / project_slug


def _valid_wav_file(p: str | Path | None) -> bool:
    if not p:
        return False
    fp = Path(str(p))
    return fp.is_file() and fp.stat().st_size > 0


def _snapshot_approved_audio(row: dict[str, Any], cache_root: Path | None = None) -> tuple[str, str]:
    """Copy the sentinel's current WAV into the approved-sentinels store; return (sha256, copy_path)."""
    import sentinel_audio
    wav = row.get("wav_path")
    if not _valid_wav_file(wav):
        return "", ""
    sha = sentinel_audio.sha256_file(wav)
    dst_dir = approved_sentinel_dir(row["project_slug"], cache_root)
    dst_dir.mkdir(parents=True, exist_ok=True)
    dst = dst_dir / f"{row['mix_key']}.wav"
    tmp = dst.with_suffix(".wav.tmp")
    shutil.copyfile(str(wav), str(tmp))
    os.replace(tmp, dst)
    return sha, str(dst)


def set_sentinel_approval(
    conn: sqlite3.Connection,
    project_slug: str,
    mix_key: str,
    *,
    approved: bool = True,
    cache_root: Path | None = None,
    auto_promote: bool = False,
) -> dict[str, Any]:
    """Set or clear approval on a per-mix sentinel; approving snapshots the audio (SHA-256 + WAV copy)
    so later re-renders within 0.1 dB keep the approval (#309). With `auto_promote`, once every
    sentinel of the project is approved the project is promoted to stage c."""
    ensure_ci_schema(conn)
    mk = normalize_mix_key(mix_key)
    row = conn.execute(
        "SELECT * FROM ci_mix_sentinels WHERE project_slug = ? AND mix_key = ?",
        (project_slug, mk),
    ).fetchone()
    if not row:
        raise KeyError(f"unknown sentinel '{project_slug}/{mk}'")
    ts = now_utc()
    app_ts = ts if approved else ""
    if approved:
        sha, copy = _snapshot_approved_audio(dict(row), cache_root)
        conn.execute(
            """UPDATE ci_mix_sentinels SET approved_at = ?, approved_sha256 = ?, approved_wav_path = ?,
               audio_sha256 = CASE WHEN ? != '' THEN ? ELSE audio_sha256 END, last_delta_db = 0.0,
               approval_note = 'approved', updated_at = ? WHERE project_slug = ? AND mix_key = ?""",
            (app_ts, sha, copy, sha, sha, ts, project_slug, mk),
        )
    else:
        old_copy = str(row["approved_wav_path"] or "")
        conn.execute(
            """UPDATE ci_mix_sentinels SET approved_at = '', approved_sha256 = '', approved_wav_path = '',
               approval_note = 'approval cleared', updated_at = ? WHERE project_slug = ? AND mix_key = ?""",
            (ts, project_slug, mk),
        )
        if old_copy:
            with contextlib.suppress(OSError):
                Path(old_copy).unlink()
    proj = get_project(conn, project_slug)
    if proj and normalize_mix_key(proj.get("sequence") or "Mix") == mk:
        if approved:
            conn.execute(
                "UPDATE ci_projects SET approved_run_uid = COALESCE(NULLIF(?, ''), last_run_uid), approved_stage = stage, approved_cno_sha = last_cno_sha, approved_at = ?, updated_at = ? WHERE slug = ?",
                (str(row["run_uid"] or ""), app_ts, ts, project_slug),
            )
        else:
            conn.execute(
                "UPDATE ci_projects SET approved_at = '', updated_at = ? WHERE slug = ?",
                (ts, project_slug),
            )
    conn.commit()
    with contextlib.suppress(Exception):
        import attention as _att
        _att.reconcile_superseded_sentinels(conn, project_slug=project_slug, persist=True)
    updated = conn.execute(
        "SELECT * FROM ci_mix_sentinels WHERE project_slug = ? AND mix_key = ?",
        (project_slug, mk),
    ).fetchone()
    out = dict(updated)
    if approved and auto_promote:
        out["promoted_to"] = promote_if_sentinels_approved(conn, project_slug)
    return out


def project_sentinels_all_approved(conn: sqlite3.Connection, project_slug: str) -> bool:
    ensure_ci_schema(conn)
    rows = list_mix_sentinels(conn, project_slug)
    return bool(rows) and all(str(r.get("approved_at") or "") for r in rows)


def promote_if_sentinels_approved(conn: sqlite3.Connection, project_slug: str) -> str:
    """Promote an active, green project straight to stage c once all its sentinels are approved.

    Returns the new stage ('c') or '' when nothing changed."""
    proj = get_project(conn, project_slug)
    if not proj or proj.get("status") != "active" or proj.get("last_status") not in ("pass", "running"):
        return ""
    if proj.get("stage") not in ("a", "b"):
        return ""
    if proj.get("last_status") != "pass" and proj.get("stage") != "a":
        return ""
    if not project_sentinels_all_approved(conn, project_slug):
        return ""
    ts = now_utc()
    conn.execute("UPDATE ci_projects SET stage = 'c', updated_at = ? WHERE slug = ?", (ts, project_slug))
    conn.commit()
    return "c"


def carry_sentinel_approval(
    conn: sqlite3.Connection,
    project_slug: str,
    mix_key: str,
    *,
    threshold_db: float | None = None,
) -> dict[str, Any]:
    """After a sentinel was re-rendered: keep an existing approval when the audio is unchanged
    (same SHA-256) or within `threshold_db` (default 0.1 dB) of the approved WAV; otherwise
    invalidate it and record the measured delta. Returns {"action", "delta_db", "approved"}."""
    import sentinel_audio
    thr = sentinel_audio.THRESHOLD_DB if threshold_db is None else threshold_db
    row = conn.execute(
        "SELECT * FROM ci_mix_sentinels WHERE project_slug = ? AND mix_key = ?", (project_slug, mix_key),
    ).fetchone()
    if not row:
        return {"action": "none", "delta_db": None, "approved": False}
    r = dict(row)
    if not _valid_wav_file(r.get("wav_path")):
        return {"action": "no_audio", "delta_db": None, "approved": bool(r.get("approved_at"))}
    new_sha = sentinel_audio.sha256_file(r["wav_path"])
    ts = now_utc()
    if not r.get("approved_at"):
        conn.execute("UPDATE ci_mix_sentinels SET audio_sha256 = ? WHERE project_slug = ? AND mix_key = ?",
                     (new_sha, project_slug, mix_key))
        conn.commit()
        return {"action": "unapproved", "delta_db": None, "approved": False}
    if new_sha == (r.get("approved_sha256") or ""):
        conn.execute(
            "UPDATE ci_mix_sentinels SET audio_sha256 = ?, last_delta_db = 0.0, approval_note = ? WHERE project_slug = ? AND mix_key = ?",
            (new_sha, "approval kept: identical audio", project_slug, mix_key))
        conn.commit()
        return {"action": "kept_identical", "delta_db": 0.0, "approved": True}
    ref = r.get("approved_wav_path") or ""
    if not _valid_wav_file(ref):
        # Approved before signatures existed: adopt this render as the baseline instead of re-prompting.
        sha, copy = _snapshot_approved_audio(r)
        conn.execute(
            "UPDATE ci_mix_sentinels SET audio_sha256 = ?, approved_sha256 = ?, approved_wav_path = ?, last_delta_db = 0.0, approval_note = ? WHERE project_slug = ? AND mix_key = ?",
            (new_sha, sha, copy, "approval kept: baseline adopted from legacy approval", project_slug, mix_key))
        conn.commit()
        return {"action": "kept_legacy_baseline", "delta_db": 0.0, "approved": True}
    try:
        cmp_res = sentinel_audio.compare_wavs(ref, r["wav_path"], threshold_db=thr)
    except Exception as exc:  # unreadable audio => cannot prove it is unchanged
        cmp_res = {"max_db": sentinel_audio.LENGTH_MISMATCH_DB, "within": False, "reason": f"compare failed: {exc}"}
    delta = float(cmp_res["max_db"])
    if cmp_res.get("within"):
        conn.execute(
            "UPDATE ci_mix_sentinels SET audio_sha256 = ?, last_delta_db = ?, approval_note = ? WHERE project_slug = ? AND mix_key = ?",
            (new_sha, delta, f"approval kept: within {thr:g} dB of approved audio (max Δ {delta:.3f} dB)", project_slug, mix_key))
        conn.commit()
        return {"action": "kept_within_threshold", "delta_db": delta, "approved": True, "compare": cmp_res}
    conn.execute(
        """UPDATE ci_mix_sentinels SET approved_at = '', audio_sha256 = ?, last_delta_db = ?, approval_note = ?,
           updated_at = ? WHERE project_slug = ? AND mix_key = ?""",
        (new_sha, delta, f"re-approval needed: audio changed {delta:.2f} dB vs approved ({cmp_res.get('reason') or 'level/spectrum'})", ts, project_slug, mix_key))
    proj = get_project(conn, project_slug)
    if proj and normalize_mix_key(proj.get("sequence") or "Mix") == mix_key:
        conn.execute("UPDATE ci_projects SET approved_at = '', updated_at = ? WHERE slug = ?", (ts, project_slug))
    conn.commit()
    return {"action": "invalidated", "delta_db": delta, "approved": False, "compare": cmp_res}


def record_and_render_mix_sentinels(
    conn: sqlite3.Connection,
    proj: dict[str, Any],
    proj_path: Path | None,
    *,
    primary_wav: Path | None = None,
    primary_lead_wav: Path | None = None,
    primary_residual_wav: Path | None = None,
    run_uid: str = "",
    cno_bin: str = "cno",
    run_env: dict[str, str] | None = None,
    renders_dir: Path | None = None,
    cno_sha: str = "",
    proj_sha: str = "",
    status: str = "pass",
    use_simq: bool = False,
    render_secondary: bool = True,
    dump_stems: bool = True,
    force_render: bool = False,
) -> list[dict[str, Any]]:
    """Record the primary mix sentinel and render 30s sentinels + computed stems for every
    mix in a project (`#6450`, `#6620`, `#6834`)."""
    ensure_ci_schema(conn)
    if conn.in_transaction:
        conn.commit()
    slug = proj["slug"]
    sib_seqs = _sibling_project_sequences(conn, proj)
    mixes = discover_project_mixes(proj_path, proj, sibling_sequences=sib_seqs)
    existing_by_key = {s["mix_key"]: s for s in list_mix_sentinels(conn, slug)}
    ts = now_utc()
    out_dir = renders_dir or (default_cache_root() / "renders")
    out_dir.mkdir(parents=True, exist_ok=True)
    saved: list[dict[str, Any]] = []
    has_media = bool(proj_path is not None and proj_path.is_file() and (proj_path.parent / "Media").exists())

    def _valid_file(p: str | Path | None) -> bool:
        if not p:
            return False
        fp = Path(p)
        return fp.is_file() and fp.stat().st_size > 0

    for m in mixes:
        mix_key = m["mix_key"]
        prev = existing_by_key.get(mix_key) or {}
        wav_path = ""
        lead_path = ""
        residual_path = ""
        mix_status = status
        rendered_at = ""
        span: list[str] = []
        if m["sequence"]:
            span += ["--sequence", m["sequence"]]
        if m["region"]:
            span += ["--region", m["region"]]
        if m["from_s"] is not None:
            span += ["--from", str(m["from_s"])]
        if m["to_s"] is not None:
            span += ["--to", str(m["to_s"])]
        prefix = f"{run_uid or slug}-{mix_key}"

        if m["is_primary"]:
            if _valid_file(primary_wav):
                wav_path = str(primary_wav)
                rendered_at = ts
            elif _valid_file(prev.get("wav_path")):
                wav_path = str(prev["wav_path"])
                rendered_at = str(prev.get("rendered_at") or prev.get("updated_at") or "")
            if _valid_file(primary_lead_wav):
                lead_path = str(primary_lead_wav)
            if _valid_file(primary_residual_wav):
                residual_path = str(primary_residual_wav)
            if dump_stems and has_media and (force_render or (not lead_path and not _valid_file(prev.get("stem_lead_path")))):
                if conn.in_transaction:
                    conn.commit()
                lp, rp = _dump_stems_dry_run(
                    proj_path, span, out_dir, run_uid or prefix,
                    cno_bin=cno_bin, run_env=run_env, use_simq=use_simq, mix_args=proj.get("mix_args"),
                    ram_gb=measured_ram_gb(conn, slug, "a", "mix"),
                )
                if lp:
                    lead_path = lp
                if rp:
                    residual_path = rp
        else:
            prev_ok = _valid_file(prev.get("wav_path")) and str(prev.get("status") or "") == "pass"
            need_render = bool(render_secondary and proj_path is not None and proj_path.is_file() and (force_render or not prev_ok))
            if need_render:
                if conn.in_transaction:
                    conn.commit()
                target = out_dir / f"{prefix}.wav"
                if _render_sentinel_wav(
                    proj_path, span, target,
                    cno_bin=cno_bin, run_env=run_env, use_simq=use_simq,
                ):
                    wav_path = str(target)
                    mix_status = "pass"
                    rendered_at = ts
                else:
                    mix_status = "fail"
            elif _valid_file(prev.get("wav_path")):
                wav_path = str(prev["wav_path"])
                mix_status = str(prev.get("status") or "pass")
                rendered_at = str(prev.get("rendered_at") or prev.get("updated_at") or "")
            else:
                mix_status = str(prev.get("status") or "pending")

            if dump_stems and has_media and mix_status == "pass" and (
                force_render or (not _valid_file(prev.get("stem_lead_path")) and not _valid_file(prev.get("stem_residual_path")))
            ):
                if conn.in_transaction:
                    conn.commit()
                lp, rp = _dump_stems_dry_run(
                    proj_path, span, out_dir, prefix,
                    cno_bin=cno_bin, run_env=run_env, use_simq=use_simq,
                    ram_gb=measured_ram_gb(conn, slug, "a", "mix"),
                )
                if lp:
                    lead_path = lp
                if rp:
                    residual_path = rp

        conn.execute(
            """INSERT INTO ci_mix_sentinels (
                project_slug, mix_key, mix_name, sequence_name, excerpt_title,
                from_s, to_s, wav_path, stem_lead_path, stem_residual_path,
                rendered_at, approved_at, run_uid, cno_sha, project_sha,
                status, sort_order, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(project_slug, mix_key) DO UPDATE SET
                mix_name=excluded.mix_name,
                sequence_name=excluded.sequence_name,
                excerpt_title=excluded.excerpt_title,
                from_s=excluded.from_s,
                to_s=excluded.to_s,
                wav_path=CASE WHEN excluded.wav_path != '' THEN excluded.wav_path ELSE ci_mix_sentinels.wav_path END,
                stem_lead_path=CASE WHEN excluded.stem_lead_path != '' THEN excluded.stem_lead_path ELSE ci_mix_sentinels.stem_lead_path END,
                stem_residual_path=CASE WHEN excluded.stem_residual_path != '' THEN excluded.stem_residual_path ELSE ci_mix_sentinels.stem_residual_path END,
                rendered_at=CASE WHEN excluded.rendered_at != '' THEN excluded.rendered_at ELSE ci_mix_sentinels.rendered_at END,
                run_uid=CASE WHEN excluded.run_uid != '' THEN excluded.run_uid ELSE ci_mix_sentinels.run_uid END,
                cno_sha=CASE WHEN excluded.cno_sha != '' THEN excluded.cno_sha ELSE ci_mix_sentinels.cno_sha END,
                project_sha=CASE WHEN excluded.project_sha != '' THEN excluded.project_sha ELSE ci_mix_sentinels.project_sha END,
                status=excluded.status,
                sort_order=excluded.sort_order,
                updated_at=excluded.updated_at""",
            (
                slug, mix_key, m["mix_name"], m["sequence"], m["region"],
                m["from_s"], m["to_s"], wav_path, lead_path, residual_path,
                rendered_at, "", run_uid, cno_sha, proj_sha,
                mix_status, int(m["sort_order"]), ts,
            ),
        )
        # Never hold a SQLite write lock across subsequent render/stem subprocesses.
        conn.commit()
        carry: dict[str, Any] = {}
        if wav_path:
            with contextlib.suppress(Exception):
                carry = carry_sentinel_approval(conn, slug, mix_key)
        saved.append({
            "approval": carry.get("action", ""),
            "approval_delta_db": carry.get("delta_db"),
            "project_slug": slug,
            "mix_key": mix_key,
            "mix_name": m["mix_name"],
            "sequence_name": m["sequence"],
            "excerpt_title": m["region"],
            "wav_path": wav_path or str(prev.get("wav_path") or ""),
            "stem_lead_path": lead_path or str(prev.get("stem_lead_path") or ""),
            "stem_residual_path": residual_path or str(prev.get("stem_residual_path") or ""),
            "status": mix_status,
        })

    # Tombstone stale mix keys removed/filtered from the project document so cross-host sync
    # propagates the removal cleanly instead of resurrecting deleted rows from a peer DB.
    if proj_path is not None and proj_path.is_file() and mixes:
        valid_keys = {m["mix_key"] for m in mixes}
        pruned = False
        for old_k in set(existing_by_key) - valid_keys:
            conn.execute(
                "UPDATE ci_mix_sentinels SET status = 'pruned', updated_at = ? WHERE project_slug = ? AND mix_key = ?",
                (ts, slug, old_k),
            )
            pruned = True
        if pruned:
            conn.commit()

    with contextlib.suppress(Exception):
        import attention as _att
        _att.reconcile_superseded_sentinels(conn, project_slug=slug, persist=True)
    return saved


def sync_all_mix_sentinels(
    conn: sqlite3.Connection,
    *,
    slugs: list[str] | None = None,
    render_missing: bool = True,
    dump_stems: bool = True,
    force: bool = False,
    use_simq: bool = True,
    cache_root: Path | None = None,
    cno_bin: str = "cno",
) -> dict[str, Any]:
    """Discover and backfill `ci_mix_sentinels` (plus computed solo/residual stems) across
    all active Mix CI projects (`#6620`, `#6834`)."""
    ensure_ci_schema(conn)
    croot = cache_root or default_cache_root()
    renders_dir = croot / "renders"
    renders_dir.mkdir(parents=True, exist_ok=True)
    run_env = os.environ.copy()
    want = {s.strip().lower() for s in (slugs or []) if s and s.strip()} or None
    projects = [
        p for p in list_projects(conn)
        if p.get("status") == "active" and (want is None or p["slug"].lower() in want)
    ]

    results: list[dict[str, Any]] = []
    total_sentinels = 0
    with_audio = 0
    with_stems = 0
    for proj in projects:
        slug = proj["slug"]
        proj_path = _locate_project_file(proj, croot)
        # Resolve existing primary WAV if available from latest or baseline run.
        primary_wav: Path | None = None
        run_uid = str(proj.get("last_run_uid") or "")
        for cand_uid, fb in (
            (run_uid, ""),
            (str(proj.get("baseline_run_uid") or ""), str(proj.get("baseline_wav_path") or "")),
        ):
            if cand_uid:
                w = ci_run_wav_path(cand_uid, cache_root=croot, fallback_path=fb)
                if w is not None:
                    primary_wav = w
                    run_uid = cand_uid
                    break
        # If primary WAV is missing and render_missing=True and project file exists locally, render primary too.
        if primary_wav is None and render_missing and proj_path is not None and proj_path.is_file():
            mixes_preview = discover_project_mixes(proj_path, proj, sibling_sequences=_sibling_project_sequences(conn, proj))
            if mixes_preview:
                pm = mixes_preview[0]
                span: list[str] = []
                if pm["sequence"]:
                    span += ["--sequence", pm["sequence"]]
                if pm["region"]:
                    span += ["--region", pm["region"]]
                if pm["from_s"] is not None:
                    span += ["--from", str(pm["from_s"])]
                if pm["to_s"] is not None:
                    span += ["--to", str(pm["to_s"])]
                p_uid = run_uid or f"ci-{slug}-a-sync"
                target = renders_dir / f"{p_uid}.wav"
                if conn.in_transaction:
                    conn.commit()
                if _render_sentinel_wav(
                    proj_path, span, target,
                    cno_bin=cno_bin, run_env=run_env, use_simq=use_simq,
                ):
                    primary_wav = target
                    run_uid = p_uid

        primary_lead: Path | None = None
        primary_res: Path | None = None
        if run_uid:
            cand_l = renders_dir / f"{run_uid}-lead.wav"
            cand_r = renders_dir / f"{run_uid}-residual.wav"
            if cand_l.is_file() and cand_l.stat().st_size > 0:
                primary_lead = cand_l
            if cand_r.is_file() and cand_r.stat().st_size > 0:
                primary_res = cand_r

        p_status = str(proj.get("last_status") or "pending")
        if p_status not in ("pass", "fail", "running", "queued"):
            p_status = "pass" if primary_wav else "pending"

        saved = record_and_render_mix_sentinels(
            conn,
            proj,
            proj_path,
            primary_wav=primary_wav,
            primary_lead_wav=primary_lead,
            primary_residual_wav=primary_res,
            run_uid=run_uid or f"ci-{slug}-a-sync",
            cno_bin=cno_bin,
            run_env=run_env,
            renders_dir=renders_dir,
            cno_sha=str(proj.get("last_cno_sha") or ""),
            proj_sha=str(proj.get("last_project_sha") or ""),
            status=p_status,
            use_simq=use_simq,
            render_secondary=render_missing,
            dump_stems=dump_stems,
            force_render=force,
        )
        total_sentinels += len(saved)
        with_audio += sum(1 for s in saved if s.get("wav_path"))
        with_stems += sum(1 for s in saved if s.get("stem_lead_path") or s.get("stem_residual_path"))
        results.append({
            "slug": slug,
            "project_file_found": bool(proj_path is not None and proj_path.is_file()),
            "sentinels": saved,
        })

    return {
        "ok": True,
        "projects": results,
        "project_count": len(results),
        "sentinel_count": total_sentinels,
        "with_audio": with_audio,
        "with_stems": with_stems,
    }
