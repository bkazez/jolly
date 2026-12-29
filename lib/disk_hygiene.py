"""Deterministic automatic disk-hygiene pruner for build artifacts and temp scratch.

Shared by `board` (periodic serve/sync maintenance + PreToolUse low-disk self-heal + `board tidy-disk`)
and `homebase-janitor` so homebase stays comfortably above 30 GB free without manual intervention.
"""
from __future__ import annotations

import contextlib
import fnmatch
import os
import shutil
import stat
import subprocess
import tempfile
import time
from pathlib import Path

PROACTIVE_FREE_GB = 35.0      # tighten build-cache TTLs whenever free disk drops below this
URGENT_FREE_GB = 24.0         # emergency TTL tightening before hitting the 20 GB floor

NORMAL_BUILD_TTL_SEC = 2 * 3600       # /tmp/*-dd*, /tmp/*.xcresult
NORMAL_DERIVED_TTL_SEC = 6 * 3600     # ~/Library/Developer/Xcode/DerivedData/*
NORMAL_TMP_SCRATCH_TTL_SEC = 24 * 3600
NORMAL_STEMS_CACHE_TTL_SEC = 24 * 3600
PROACTIVE_BUILD_TTL_SEC = 600         # 10 min when free_gb < 35 GB
PROACTIVE_STEMS_CACHE_TTL_SEC = 6 * 3600
URGENT_BUILD_TTL_SEC = 120            # 2 min when free_gb < 24 GB
URGENT_EPHEMERAL_TMP_TTL_SEC = 3600   # 1h for device-demo.*/tmp*/cno-* in urgent mode
URGENT_STEMS_CACHE_TTL_SEC = 3600     # 1h for rebuildable Mix CI stem caches in urgent mode

BUILD_TMP_PATTERNS = ("*-dd", "*-dd-*", "*.xcresult", "*DerivedData*", "*derived-data*")
EPHEMERAL_TMP_PATTERNS = ("device-demo.*", "tmp*", "cno-*", "arc-*")
DERIVED_CACHE_DIRS = frozenset({
    "ModuleCache.noindex",
    "SDKExplicitPrecompiledModules",
    "SDKStatCaches.noindex",
    "CompilationCache.noindex",
})
TMP_PROTECTED_PREFIXES = (
    "com.apple.", "tmux-", "ssh-", "launch-", "claude-",
    "TemporaryItems", "WebKit", "org.chromium.", "audio-component", "app-",
)


def disk_free_gb(path: Path | None = None) -> float:
    target = path or (Path("/System/Volumes/Data") if Path("/System/Volumes/Data").exists() else Path("/"))
    try:
        return round(shutil.disk_usage(target).free / (1024 ** 3), 1)
    except OSError:
        return 999.0


def current_open_paths(timeout: float = 15.0) -> set[str]:
    try:
        res = subprocess.run(
            ["lsof", "-u", str(os.getuid()), "-Fn"],
            capture_output=True, text=True, timeout=timeout,
        )
        return {line[1:] for line in res.stdout.splitlines() if line.startswith("n/")}
    except (OSError, subprocess.SubprocessError):
        return set()


def current_live_commands(timeout: float = 10.0) -> list[str]:
    try:
        res = subprocess.run(["ps", "-axo", "command="], capture_output=True, text=True, timeout=timeout)
        return res.stdout.splitlines()
    except (OSError, subprocess.SubprocessError):
        return []


def _entry_size(path: Path) -> int:
    try:
        st = path.lstat()
    except OSError:
        return 0
    if not stat.S_ISDIR(st.st_mode) or stat.S_ISLNK(st.st_mode):
        return st.st_blocks * 512 if hasattr(st, "st_blocks") else st.st_size
    total = 0
    for dirpath, _, filenames in os.walk(path):
        for n in filenames:
            with contextlib.suppress(OSError):
                s = os.lstat(os.path.join(dirpath, n))
                total += s.st_blocks * 512 if hasattr(s, "st_blocks") else s.st_size
    return total


def _has_unsaved_git_work(entry: Path) -> bool:
    if not (entry / ".git").exists():
        return False
    try:
        st = subprocess.run(["git", "-C", str(entry), "status", "--porcelain"], capture_output=True, text=True, timeout=15)
        if st.returncode != 0 or st.stdout.strip():
            return True
        if (entry / ".git").is_file():
            return False
        lg = subprocess.run(
            ["git", "-C", str(entry), "log", "--branches", "--not", "--remotes", "--oneline", "-1"],
            capture_output=True, text=True, timeout=15,
        )
        return lg.returncode != 0 or bool(lg.stdout.strip())
    except (OSError, subprocess.SubprocessError):
        return True


def _path_is_stale_and_unused(path: Path, cutoff: float, held_paths: set[str], live_cmds: list[str]) -> bool:
    """True when nothing inside `path` changed since `cutoff`, no process holds it open or names it, and no socket exists."""
    try:
        st = path.lstat()
    except OSError:
        return False
    if st.st_mtime > cutoff or stat.S_ISSOCK(st.st_mode):
        return False
    p_str = str(path)
    p_real = str(path.resolve()) if not stat.S_ISLNK(st.st_mode) else p_str
    if p_str in held_paths or p_real in held_paths:
        return False
    # Fast prefix check for open files under a directory
    if stat.S_ISDIR(st.st_mode):
        prefixes = {p_str.rstrip("/") + "/", p_real.rstrip("/") + "/"}
        if any(h.startswith(pref) for h in held_paths for pref in prefixes):
            return False
    name = path.name
    if any((p_str in cmd or p_real in cmd or (len(name) >= 8 and name in cmd)) for cmd in live_cmds):
        return False
    if not stat.S_ISDIR(st.st_mode):
        return True
    try:
        for dirpath, dirnames, filenames in os.walk(path):
            for n in dirnames + filenames:
                child = os.path.join(dirpath, n)
                cs = os.lstat(child)
                if cs.st_mtime > cutoff or stat.S_ISSOCK(cs.st_mode) or child in held_paths:
                    return False
    except OSError:
        return False
    return True


def _is_build_tmp_name(name: str) -> bool:
    return any(fnmatch.fnmatch(name, pat) for pat in BUILD_TMP_PATTERNS)


def _is_ephemeral_tmp_name(name: str) -> bool:
    return any(fnmatch.fnmatch(name, pat) for pat in EPHEMERAL_TMP_PATTERNS)


def _default_tmp_dirs() -> list[Path]:
    dirs: list[Path] = []
    seen: set[str] = set()
    for raw in (Path("/tmp"), Path(tempfile.gettempdir())):
        with contextlib.suppress(OSError):
            resolved = raw.resolve()
            key = str(resolved)
            if key not in seen:
                seen.add(key)
                dirs.append(resolved)
    return dirs


def find_reclaimable_disk(
    *,
    free_gb: float | None = None,
    tmp_dirs: list[Path] | None = None,
    derived_dir: Path | None = None,
    scratch_dir: Path | None = None,
    stems_cache_dir: Path | None = None,
    now: float | None = None,
    open_paths: set[str] | None = None,
    live_commands: list[str] | None = None,
    uid: int | None = None,
) -> tuple[str, list[dict]]:
    """Return (mode, candidates) where mode is 'normal' | 'proactive' | 'urgent'."""
    now_ts = time.time() if now is None else float(now)
    free_val = disk_free_gb() if free_gb is None else float(free_gb)
    my_uid = os.getuid() if uid is None else int(uid)

    if free_val < URGENT_FREE_GB:
        mode = "urgent"
        build_ttl = URGENT_BUILD_TTL_SEC
        derived_ttl = URGENT_BUILD_TTL_SEC
        ephemeral_ttl = URGENT_EPHEMERAL_TMP_TTL_SEC
        scratch_ttl = 6 * 3600
        stems_ttl = URGENT_STEMS_CACHE_TTL_SEC
    elif free_val < PROACTIVE_FREE_GB:
        mode = "proactive"
        build_ttl = PROACTIVE_BUILD_TTL_SEC
        derived_ttl = PROACTIVE_BUILD_TTL_SEC
        ephemeral_ttl = 6 * 3600
        scratch_ttl = 12 * 3600
        stems_ttl = PROACTIVE_STEMS_CACHE_TTL_SEC
    else:
        mode = "normal"
        build_ttl = NORMAL_BUILD_TTL_SEC
        derived_ttl = NORMAL_DERIVED_TTL_SEC
        ephemeral_ttl = NORMAL_TMP_SCRATCH_TTL_SEC
        scratch_ttl = NORMAL_TMP_SCRATCH_TTL_SEC
        stems_ttl = NORMAL_STEMS_CACHE_TTL_SEC

    held = current_open_paths() if open_paths is None else set(open_paths)
    cmds = current_live_commands() if live_commands is None else list(live_commands)
    home = Path.home()
    if tmp_dirs is None:
        tmp_dirs = _default_tmp_dirs()
    if derived_dir is None:
        derived_dir = home / "Library/Developer/Xcode/DerivedData"
    if scratch_dir is None:
        scratch_dir = home / "scratch"
    if stems_cache_dir is None:
        stems_cache_dir = home / ".cache/board-mix-ci/stems"

    candidates: list[dict] = []
    seen: set[str] = set()

    def consider(entry: Path, kind: str, ttl: float, *, check_git: bool = False) -> None:
        key = str(entry)
        if key in seen:
            return
        try:
            st = entry.lstat()
        except OSError:
            return
        if st.st_uid != my_uid:
            return
        cutoff = now_ts - ttl
        if not _path_is_stale_and_unused(entry, cutoff, held, cmds):
            return
        if check_git and entry.is_dir() and not entry.is_symlink() and _has_unsaved_git_work(entry):
            return
        seen.add(key)
        age_sec = max(0.0, now_ts - st.st_mtime)
        candidates.append({
            "path": key,
            "kind": kind,
            "size_bytes": _entry_size(entry),
            "age_sec": round(age_sec, 1),
            "reason": f"{kind} untouched {age_sec / 3600:.1f}h ({mode} hygiene)",
        })

    # 1) /tmp and $TMPDIR finished build dirs (*-dd*, *.xcresult), ephemeral scratch, and >24h scratch
    for troot in tmp_dirs:
        if not troot.is_dir():
            continue
        with contextlib.suppress(OSError):
            for entry in sorted(troot.iterdir()):
                name = entry.name
                if name.startswith(TMP_PROTECTED_PREFIXES):
                    continue
                if _is_build_tmp_name(name):
                    consider(entry, "tmp-build", build_ttl)
                elif _is_ephemeral_tmp_name(name):
                    consider(entry, "tmp-ephemeral", ephemeral_ttl, check_git=True)
                else:
                    consider(entry, "tmp-scratch", scratch_ttl, check_git=True)

    # 2) ~/Library/Developer/Xcode/DerivedData/*
    if derived_dir.is_dir():
        with contextlib.suppress(OSError):
            for entry in sorted(derived_dir.iterdir()):
                if entry.name in DERIVED_CACHE_DIRS and mode != "urgent":
                    continue
                consider(entry, "derived-data", derived_ttl)

    # 3) ~/scratch/*-dd* / *.xcresult finished build outputs
    if scratch_dir.is_dir():
        with contextlib.suppress(OSError):
            for entry in sorted(scratch_dir.iterdir()):
                if _is_build_tmp_name(entry.name):
                    consider(entry, "scratch-build", build_ttl, check_git=True)

    # 4) ~/.cache/board-mix-ci/stems/* rebuildable stem-separation caches
    if stems_cache_dir.is_dir():
        with contextlib.suppress(OSError):
            for entry in sorted(stems_cache_dir.iterdir()):
                consider(entry, "mix-ci-stems", stems_ttl)

    candidates.sort(key=lambda c: (-c["size_bytes"], c["path"]))
    return mode, candidates


def reclaim_disk(
    *,
    dry_run: bool = False,
    free_gb: float | None = None,
    tmp_dirs: list[Path] | None = None,
    derived_dir: Path | None = None,
    scratch_dir: Path | None = None,
    stems_cache_dir: Path | None = None,
    now: float | None = None,
    open_paths: set[str] | None = None,
    live_commands: list[str] | None = None,
    uid: int | None = None,
) -> dict:
    """Reclaim stale build artifacts & temp scratch safely without touching active workers."""
    before_gb = disk_free_gb() if free_gb is None else float(free_gb)
    mode, candidates = find_reclaimable_disk(
        free_gb=before_gb,
        tmp_dirs=tmp_dirs,
        derived_dir=derived_dir,
        scratch_dir=scratch_dir,
        stems_cache_dir=stems_cache_dir,
        now=now,
        open_paths=open_paths,
        live_commands=live_commands,
        uid=uid,
    )
    removed: list[dict] = []
    freed_bytes = 0
    if not dry_run:
        for item in candidates:
            p = Path(item["path"])
            try:
                if p.is_dir() and not p.is_symlink():
                    shutil.rmtree(p, ignore_errors=False)
                else:
                    p.unlink(missing_ok=True)
                removed.append(item)
                freed_bytes += int(item["size_bytes"])
            except OSError:
                continue
    after_gb = before_gb if (dry_run or free_gb is not None) else disk_free_gb()
    return {
        "ok": True,
        "dry_run": bool(dry_run),
        "mode": mode,
        "free_gb_before": round(before_gb, 1),
        "free_gb_after": round(after_gb, 1),
        "freed_bytes": freed_bytes,
        "freed_gb": round(freed_bytes / (1024 ** 3), 2),
        "candidates": candidates,
        "removed": removed,
    }
