"""Deterministic automatic disk-hygiene pruner for build artifacts and temp scratch.

Shared by `board` (periodic serve/sync maintenance + PreToolUse low-disk self-heal + `board tidy-disk`)
and `homebase-janitor` so homebase stays comfortably above 30 GB free without manual intervention.
"""
from __future__ import annotations

import contextlib
import fnmatch
import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
import time
from collections.abc import Iterable
from pathlib import Path

PROACTIVE_FREE_GB = 35.0      # tighten build-cache TTLs whenever free disk drops below this
URGENT_FREE_GB = 24.0         # emergency TTL tightening before hitting the 20 GB floor

NORMAL_BUILD_TTL_SEC = 2 * 3600       # /tmp/*-dd*, /tmp/*.xcresult
NORMAL_DERIVED_TTL_SEC = 6 * 3600     # ~/Library/Developer/Xcode/DerivedData/*
NORMAL_TMP_SCRATCH_TTL_SEC = 24 * 3600
NORMAL_CLAUDE_SCRATCH_TTL_SEC = 24 * 3600
NORMAL_STEMS_CACHE_TTL_SEC = 24 * 3600
PROACTIVE_BUILD_TTL_SEC = 600         # 10 min when free_gb < 35 GB
PROACTIVE_CLAUDE_SCRATCH_TTL_SEC = 12 * 3600
PROACTIVE_STEMS_CACHE_TTL_SEC = 6 * 3600
URGENT_BUILD_TTL_SEC = 120            # 2 min when free_gb < 24 GB
URGENT_EPHEMERAL_TMP_TTL_SEC = 3600   # 1h for device-demo.*/tmp*/cno-* in urgent mode
URGENT_CLAUDE_SCRATCH_TTL_SEC = 6 * 3600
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
_UUID_DIR_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$",
    re.IGNORECASE,
)
_CLAUDE_SUBPATH_REF_RE = re.compile(r"claude-\d+/(?:s|-[^/\s\"'\\]+)/([0-9A-Za-z._-]+)")
_NUMERIC_ID_REF_RE = re.compile(r"[0-9]{8,20}")
_UUID_REF_RE = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}",
    re.IGNORECASE,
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
            ["lsof", "-n", "-P", "-u", str(os.getuid()), "-Fn"],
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


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _live_tmux_texts(timeout: float = 10.0) -> list[str]:
    """Capture scrollback from all live tmux panes so worker-referenced scratchpads stay safe."""
    try:
        res = subprocess.run(
            ["tmux", "list-panes", "-a", "-F", "#{session_name}:#{window_index}.#{pane_index}"],
            capture_output=True, text=True, timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    if res.returncode != 0:
        return []
    texts: list[str] = []
    for pane in res.stdout.splitlines():
        pane = pane.strip()
        if not pane:
            continue
        try:
            cap = subprocess.run(
                ["tmux", "capture-pane", "-t", pane, "-p", "-S", "-2000"],
                capture_output=True, text=True, timeout=timeout,
            )
            if cap.returncode == 0 and cap.stdout:
                texts.append(cap.stdout)
        except (OSError, subprocess.SubprocessError):
            continue
    return texts


def _live_claude_session_texts(
    claude_config_dirs: Iterable[Path] | None = None,
) -> tuple[set[str], list[str]]:
    """Return (live_session_ids, active_texts) from running Claude sessions and their transcripts."""
    dirs = list(Path.home().glob(".claude*")) if claude_config_dirs is None else list(claude_config_dirs)
    live_sids: set[str] = set()
    texts: list[str] = []
    for cfg in sorted(dirs):
        sdir = cfg / "sessions"
        if not sdir.is_dir():
            continue
        meta_files: list[Path] = []
        with contextlib.suppress(OSError):
            meta_files = sorted(sdir.glob("*.json"))
        for meta_file in meta_files:
            try:
                raw = meta_file.read_text(errors="ignore")
                meta = json.loads(raw)
                pid = int(meta.get("pid", 0))
            except (OSError, ValueError, TypeError):
                continue
            if not _pid_alive(pid):
                continue
            texts.append(raw)
            sid = str(meta.get("sessionId") or "").strip()
            cwd = str(meta.get("cwd") or "").strip()
            if not sid:
                continue
            live_sids.add(sid)
            transcript: Path | None = None
            if cwd:
                enc = re.sub(r"[^a-zA-Z0-9]", "-", cwd)
                direct = cfg / "projects" / enc / f"{sid}.jsonl"
                if direct.is_file():
                    transcript = direct
            if transcript is None:
                with contextlib.suppress(OSError):
                    matches = list(cfg.glob(f"projects/*/{sid}.jsonl"))
                    if matches:
                        transcript = matches[0]
            if transcript is not None:
                with contextlib.suppress(OSError):
                    texts.append(transcript.read_text(errors="ignore"))
    return live_sids, texts


def _live_simq_job_texts(simq_jobs_dir: Path | None = None) -> list[str]:
    jobs_dir = (
        Path(os.environ.get("STILE_DIR") or os.environ.get("SIMQ_DIR") or Path.home() / ".cache/stile").expanduser() / "jobs"
        if simq_jobs_dir is None
        else Path(simq_jobs_dir)
    )
    if not jobs_dir.is_dir():
        return []
    texts: list[str] = []
    with contextlib.suppress(OSError):
        for jf in sorted(jobs_dir.glob("*.json")):
            with contextlib.suppress(OSError):
                texts.append(jf.read_text(errors="ignore"))
    return texts


def _extract_reference_tokens(texts: Iterable[str]) -> set[str]:
    tokens: set[str] = set()
    for text in texts:
        if not text:
            continue
        stripped = text.strip()
        if stripped and len(stripped) <= 256 and "\n" not in stripped:
            tokens.add(stripped)
        tokens.update(_CLAUDE_SUBPATH_REF_RE.findall(text))
        tokens.update(_NUMERIC_ID_REF_RE.findall(text))
        for u in _UUID_REF_RE.findall(text):
            tokens.add(u.lower())
    return tokens


def current_live_references(
    timeout: float = 10.0,
    *,
    claude_config_dirs: Iterable[Path] | None = None,
    simq_jobs_dir: Path | None = None,
) -> set[str]:
    """Return IDs/paths referenced by live tmux panes, active Claude sessions/transcripts, or simq jobs."""
    live_sids, claude_texts = _live_claude_session_texts(claude_config_dirs)
    tmux_texts = _live_tmux_texts(timeout=timeout)
    simq_texts = _live_simq_job_texts(simq_jobs_dir)
    tokens = _extract_reference_tokens([*claude_texts, *tmux_texts, *simq_texts])
    for sid in live_sids:
        tokens.add(sid)
        tokens.add(sid.lower())
    return tokens


def _path_aliases(path: Path, *, is_symlink: bool = False) -> set[str]:
    p_str = str(path)
    p_real = str(path.resolve()) if not is_symlink else p_str
    aliases = {p_str, p_real}
    for p in (p_str, p_real):
        if p.startswith("/private/tmp/"):
            aliases.add("/tmp/" + p[len("/private/tmp/"):])
        elif p.startswith("/tmp/"):
            aliases.add("/private/tmp/" + p[len("/tmp/"):])
    return aliases


def _is_live_referenced(path: Path, ref_tokens: set[str], ref_texts: list[str]) -> bool:
    name = path.name
    if name in ref_tokens or name.lower() in ref_tokens:
        return True
    aliases = _path_aliases(path, is_symlink=path.is_symlink())
    if any(a in ref_tokens for a in aliases):
        return True
    # Standard numeric scratchpad IDs and UUID session dirs are fully indexed into ref_tokens.
    # For non-standard names (e.g. custom dirs or synthetic test names), scan ref_texts directly.
    if ref_texts and not (name.isdigit() or _UUID_DIR_RE.match(name)):
        if any(
            any(a in txt for a in aliases) or (len(name) >= 8 and name in txt)
            for txt in ref_texts
        ):
            return True
    return False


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


def _reraise(err: OSError) -> None:
    raise err


def _index_held_paths(held_paths: set[str]) -> tuple[set[str], set[str]]:
    """Return (held_exact, held_ancestors) for O(1) file and subtree open-handle checks."""
    exact: set[str] = set()
    ancestors: set[str] = set()
    for raw in held_paths:
        if not raw:
            continue
        forms = [raw]
        if raw.startswith("/private/tmp/"):
            forms.append("/tmp/" + raw[len("/private/tmp/"):])
        elif raw.startswith("/tmp/"):
            forms.append("/private/tmp/" + raw[len("/tmp/"):])
        for p in forms:
            exact.add(p)
            cur = os.path.dirname(p.rstrip("/"))
            while cur and cur not in ancestors:
                ancestors.add(cur)
                parent = os.path.dirname(cur)
                if parent == cur:
                    break
                cur = parent
    return exact, ancestors


def _inspect_stale_and_unused(
    path: Path,
    cutoff: float,
    held_exact: set[str],
    held_ancestors: set[str],
    live_cmd_tokens: set[str],
    live_cmd_blob: str,
) -> tuple[float, int] | None:
    """Return (latest_mtime, size_bytes) when `path` is stale and unused, else None."""
    try:
        st = path.lstat()
    except OSError:
        return None
    if st.st_mtime > cutoff or stat.S_ISSOCK(st.st_mode):
        return None
    is_link = stat.S_ISLNK(st.st_mode)
    aliases = _path_aliases(path, is_symlink=is_link)
    if any(a in held_exact for a in aliases):
        return None
    if stat.S_ISDIR(st.st_mode) and not is_link:
        if any(a.rstrip("/") in held_ancestors for a in aliases):
            return None
    name = path.name
    if name in live_cmd_tokens or name.lower() in live_cmd_tokens or any(a in live_cmd_tokens for a in aliases):
        return None
    if live_cmd_blob:
        if any(a in live_cmd_blob for a in aliases):
            return None
        if len(name) >= 8 and not (name.isdigit() or _UUID_DIR_RE.match(name)) and name in live_cmd_blob:
            return None
    latest = st.st_mtime
    if not stat.S_ISDIR(st.st_mode) or is_link:
        size = st.st_blocks * 512 if hasattr(st, "st_blocks") else st.st_size
        return latest, size
    total_size = 0
    try:
        for dirpath, dirnames, filenames in os.walk(path, onerror=_reraise):
            for n in dirnames:
                child = os.path.join(dirpath, n)
                cs = os.lstat(child)
                if cs.st_mtime > cutoff or stat.S_ISSOCK(cs.st_mode) or child in held_exact:
                    return None
                if cs.st_mtime > latest:
                    latest = cs.st_mtime
            for n in filenames:
                child = os.path.join(dirpath, n)
                cs = os.lstat(child)
                if cs.st_mtime > cutoff or stat.S_ISSOCK(cs.st_mode) or child in held_exact:
                    return None
                if cs.st_mtime > latest:
                    latest = cs.st_mtime
                total_size += cs.st_blocks * 512 if hasattr(cs, "st_blocks") else cs.st_size
    except OSError:
        return None
    return latest, total_size


def _path_is_stale_and_unused(path: Path, cutoff: float, held_paths: set[str], live_cmds: list[str]) -> bool:
    """True when nothing inside `path` changed since `cutoff`, no process holds it open or names it, and no socket exists."""
    held_exact, held_ancestors = _index_held_paths(held_paths)
    cmd_tokens = _extract_reference_tokens(live_cmds)
    cmd_blob = "\n".join(live_cmds)
    return _inspect_stale_and_unused(path, cutoff, held_exact, held_ancestors, cmd_tokens, cmd_blob) is not None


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
    live_references: Iterable[str] | None = None,
    claude_config_dirs: Iterable[Path] | None = None,
    simq_jobs_dir: Path | None = None,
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
        claude_scratch_ttl = URGENT_CLAUDE_SCRATCH_TTL_SEC
        stems_ttl = URGENT_STEMS_CACHE_TTL_SEC
    elif free_val < PROACTIVE_FREE_GB:
        mode = "proactive"
        build_ttl = PROACTIVE_BUILD_TTL_SEC
        derived_ttl = PROACTIVE_BUILD_TTL_SEC
        ephemeral_ttl = 6 * 3600
        scratch_ttl = 12 * 3600
        claude_scratch_ttl = PROACTIVE_CLAUDE_SCRATCH_TTL_SEC
        stems_ttl = PROACTIVE_STEMS_CACHE_TTL_SEC
    else:
        mode = "normal"
        build_ttl = NORMAL_BUILD_TTL_SEC
        derived_ttl = NORMAL_DERIVED_TTL_SEC
        ephemeral_ttl = NORMAL_TMP_SCRATCH_TTL_SEC
        scratch_ttl = NORMAL_TMP_SCRATCH_TTL_SEC
        claude_scratch_ttl = NORMAL_CLAUDE_SCRATCH_TTL_SEC
        stems_ttl = NORMAL_STEMS_CACHE_TTL_SEC

    held = current_open_paths() if open_paths is None else set(open_paths)
    held_exact, held_ancestors = _index_held_paths(held)
    cmds = current_live_commands() if live_commands is None else list(live_commands)
    cmd_tokens = _extract_reference_tokens(cmds)
    cmd_blob = "\n".join(cmds)
    ref_state: dict[str, object] = {"loaded": False, "tokens": set(), "texts": []}

    def _ensure_live_refs() -> tuple[set[str], list[str]]:
        if not ref_state["loaded"]:
            if live_references is None:
                live_sids, claude_texts = _live_claude_session_texts(claude_config_dirs)
                texts = [*claude_texts, *_live_tmux_texts(), *_live_simq_job_texts(simq_jobs_dir)]
                tokens = _extract_reference_tokens(texts)
                for sid in live_sids:
                    tokens.add(sid)
                    tokens.add(sid.lower())
                ref_state["tokens"] = tokens
                ref_state["texts"] = texts
            else:
                raw_list = [str(r) for r in live_references if r]
                ref_state["tokens"] = _extract_reference_tokens(raw_list)
                ref_state["texts"] = raw_list
            ref_state["loaded"] = True
        return ref_state["tokens"], ref_state["texts"]  # type: ignore[return-value]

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

    def consider(
        entry: Path,
        kind: str,
        ttl: float,
        *,
        check_git: bool = False,
        check_live_refs: bool = False,
    ) -> None:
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
        inspected = _inspect_stale_and_unused(entry, cutoff, held_exact, held_ancestors, cmd_tokens, cmd_blob)
        if inspected is None:
            return
        latest_mtime, size_bytes = inspected
        if check_live_refs:
            ref_tokens, ref_texts = _ensure_live_refs()
            if _is_live_referenced(entry, ref_tokens, ref_texts):
                return
        if check_git and entry.is_dir() and not entry.is_symlink() and _has_unsaved_git_work(entry):
            return
        seen.add(key)
        age_sec = max(0.0, now_ts - latest_mtime)
        candidates.append({
            "path": key,
            "kind": kind,
            "size_bytes": size_bytes,
            "age_sec": round(age_sec, 1),
            "reason": f"{kind} untouched {age_sec / 3600:.1f}h ({mode} hygiene)",
        })

    def _consider_claude_tmp_dir(claude_root: Path) -> None:
        """Prune only stale dead session scratchpads (s/<id>) and session task dirs (-<proj>/<uuid>).

        Never touches claude-<uid> itself, shell-snapshots, vm, bash-edit-diff, sockets, or top-level files.
        """
        try:
            if claude_root.lstat().st_uid != my_uid:
                return
        except OSError:
            return
        s_dir = claude_root / "s"
        if s_dir.is_dir() and not s_dir.is_symlink():
            with contextlib.suppress(OSError):
                for child in sorted(s_dir.iterdir()):
                    if child.is_dir() and not child.is_symlink():
                        consider(
                            child,
                            "claude-scratchpad",
                            claude_scratch_ttl,
                            check_git=True,
                            check_live_refs=True,
                        )
        with contextlib.suppress(OSError):
            for proj_dir in sorted(claude_root.iterdir()):
                if not (proj_dir.name.startswith("-") and proj_dir.is_dir() and not proj_dir.is_symlink()):
                    continue
                with contextlib.suppress(OSError):
                    for sess_dir in sorted(proj_dir.iterdir()):
                        if (
                            _UUID_DIR_RE.match(sess_dir.name)
                            and sess_dir.is_dir()
                            and not sess_dir.is_symlink()
                        ):
                            consider(
                                sess_dir,
                                "claude-session-tasks",
                                claude_scratch_ttl,
                                check_git=True,
                                check_live_refs=True,
                            )

    # 1) /tmp and $TMPDIR finished build dirs (*-dd*, *.xcresult), ephemeral scratch, dead Claude scratchpads, and >24h scratch
    claude_dir_name = f"claude-{my_uid}"
    for troot in tmp_dirs:
        if not troot.is_dir():
            continue
        with contextlib.suppress(OSError):
            for entry in sorted(troot.iterdir()):
                name = entry.name
                if name == claude_dir_name and entry.is_dir() and not entry.is_symlink():
                    _consider_claude_tmp_dir(entry)
                    continue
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
    live_references: Iterable[str] | None = None,
    claude_config_dirs: Iterable[Path] | None = None,
    simq_jobs_dir: Path | None = None,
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
        live_references=live_references,
        claude_config_dirs=claude_config_dirs,
        simq_jobs_dir=simq_jobs_dir,
        uid=uid,
    )
    reclaimable_bytes = sum(int(item["size_bytes"]) for item in candidates)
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
        "reclaimable_bytes": reclaimable_bytes,
        "reclaimable_gb": round(reclaimable_bytes / (1024 ** 3), 2),
        "freed_bytes": freed_bytes,
        "freed_gb": round(freed_bytes / (1024 ** 3), 2),
        "candidates": candidates,
        "removed": removed,
    }
