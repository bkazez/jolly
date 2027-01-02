"""What simq does for a cno job before it queues: refuse a mix while continuo's tests are red, send eligible work to
ops, and keep a stale cno from starting."""
import contextlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import continuo_gate

HOME = Path.home()


def _audio_route_bin():
    override = os.environ.get("SIMQ_AUDIO_ROUTE_BIN", "").strip()
    if override and Path(override).is_file():
        return override
    sibling = Path(__file__).resolve().parent.parent / "bin/audio-route"
    if sibling.is_file():
        return str(sibling)
    found = shutil.which("audio-route") or str(HOME / "bin/audio-route")
    return found if Path(found).is_file() else None


def extract_cno_commands(argv):
    """Return parsed cno command list(s) if ARGV directly invokes cno (or via bash -c / sh -c)."""
    if not argv:
        return []
    exe = Path(argv[0]).name
    if exe in ("cno", "arc"):
        return [list(argv)]
    if exe in ("bash", "sh", "zsh"):
        for i, tok in enumerate(argv[1:], start=1):
            if tok in ("-c", "-lc", "-ec", "-eoc") and i + 1 < len(argv):
                body = argv[i + 1]
                segs = re.split(r"(?:&&|\|\||;|\n)", body)
                cmds = []
                for seg in segs:
                    s = seg.strip()
                    if not s or s.startswith("#") or s.startswith(("set ", "cd ", "export ")):
                        continue
                    try:
                        toks = shlex.split(s)
                    except ValueError:
                        return []
                    while toks and "=" in toks[0] and not toks[0].startswith(("/", ".", "~")):
                        toks = toks[1:]
                    if not toks:
                        continue
                    if Path(toks[0]).name not in ("cno", "arc"):
                        return []
                    cmds.append(toks)
                return cmds
    return []


def _normalize_repo_id(url):
    s = str(url or "").strip().lower()
    if s.startswith("git@github.com:"):
        s = s[len("git@github.com:"):]
    elif "github.com/" in s:
        s = s.split("github.com/", 1)[1]
    if s.endswith(".git"):
        s = s[:-4]
    return s.strip("/")


def _is_readonly_cno_script(cno_cmds):
    """True when every cno command is read-only/stdout (safe to auto-offload without writing local files)."""
    if not cno_cmds:
        return False
    readonly_subs = {"brief", "heard", "check", "query", "show", "diff", "version", "list"}
    file_out_flags = {"--out", "-o", "--dump-stems", "--save", "--write"}
    for toks in cno_cmds:
        if len(toks) < 2:
            return False
        sub = toks[1].lower()
        for t in toks[2:]:
            if t in file_out_flags or any(t.startswith(f + "=") for f in file_out_flags):
                return False
        if sub in readonly_subs:
            continue
        if sub == "mix" and "--dry-run" in toks[2:]:
            continue
        return False
    return True


def _infer_ops_slug_for_cwd(cwd, cno_cmds):
    """Auto-infer a continuo.fm cloud slug from cwd's git origin when the command is read-only and .cno is clean."""
    if not _is_readonly_cno_script(cno_cmds):
        return "", ""
    try:
        r_url = subprocess.run(
            ["git", "-C", str(cwd), "remote", "get-url", "origin"],
            capture_output=True, text=True, timeout=3,
        )
        if r_url.returncode != 0 or not r_url.stdout.strip():
            return "", ""
        repo_id = _normalize_repo_id(r_url.stdout)
        if not repo_id:
            return "", ""
        r_st = subprocess.run(
            ["git", "-C", str(cwd), "status", "--porcelain", "--", "*.cno", "*.arc"],
            capture_output=True, text=True, timeout=3,
        )
        if r_st.returncode != 0 or r_st.stdout.strip():
            return "", ""
        r_head = subprocess.run(
            ["git", "-C", str(cwd), "rev-parse", "HEAD"],
            capture_output=True, text=True, timeout=3,
        )
        head_sha = r_head.stdout.strip() if r_head.returncode == 0 else ""
    except (OSError, subprocess.SubprocessError):
        return "", ""

    cache_path = Path(os.environ.get("AUDIO_ROUTE_OPS_STATUS_FILE", str(HOME / ".cache/audio-route/ops-status.json"))).expanduser()
    projects = []
    if cache_path.is_file():
        try:
            cached = json.loads(cache_path.read_text())
            if isinstance(cached, dict) and isinstance(cached.get("cloud_projects"), list):
                projects = cached["cloud_projects"]
        except (OSError, ValueError):
            pass
    for p in projects:
        if not isinstance(p, dict):
            continue
        p_repo = _normalize_repo_id(p.get("repo") or "")
        p_slug = str(p.get("slug") or "").strip()
        if p_slug and p_repo and p_repo == repo_id:
            return p_slug, head_sha
    return "", ""


MIXING_SUBCOMMANDS = {"mix", "auto-fader-ride", "solve-fader-ride"}


def refuse_on_red_main(argv):
    """Exit code when ARGV runs a mix and continuo's own tests reject main, else None."""
    for toks in extract_cno_commands(argv):
        if len(toks) < 2 or toks[1].lower() not in MIXING_SUBCOMMANDS or "--dry-run" in toks[2:]:
            continue
        why = continuo_gate.red_main()
        if why:
            print(f"simq: not run: continuo tests are red ({why}); JOLLY_ALLOW_RED_MAIN=1 overrides", file=sys.stderr)
            return 4
        return None
    return None


def _slug_for(cwd, cno_cmds, ops_slug=""):
    """(the continuo.fm project slug for CWD, the commit to run at when it was inferred from git)."""
    slug = (ops_slug or os.environ.get("SIMQ_OPS_SLUG") or os.environ.get("CONTINUO_PROJECT_SLUG") or "").strip()
    if not slug:
        for fname in (".continuo-slug", ".cno-slug"):
            p = Path(cwd) / fname
            if p.is_file():
                try:
                    slug = p.read_text().strip().splitlines()[0].strip()
                    if slug:
                        return slug, ""
                except (OSError, IndexError):
                    pass
        return _infer_ops_slug_for_cwd(cwd, cno_cmds)
    return slug, ""


def _testing():
    return os.environ.get("SIMQ_SKIP_CNO_CHECK") == "1" or (
        not os.environ.get("SIMQ_FORCE_CNO_CHECK") and any(k.startswith("SIMQ_TEST_") for k in os.environ))


def cloud_plan(argv, *, kind, cwd, ops_slug="", no_auto_offload=False):
    """The way a heavy headless cno job may run on ops's cno worker instead (simq_place calls it a computer that offers 'cno-cloud'),
    or None: {'ar': audio-route, 'slug', 'commit', 'script'}. Whether the worker is ready now is `cloud_ready`'s question."""
    if _testing() or kind != "heavy" or no_auto_offload or os.environ.get("SIMQ_AUTO_OFFLOAD", "1") == "0":
        return None
    cno_cmds = extract_cno_commands(argv)
    ar_bin = _audio_route_bin()
    if not cno_cmds or not ar_bin:
        return None
    slug, commit = _slug_for(cwd, cno_cmds, ops_slug)
    if not slug:
        return None
    script = "\n".join(" ".join(shlex.quote(t) for t in c) for c in cno_cmds)
    try:
        if subprocess.run([sys.executable, ar_bin, "check", "--script", script, "--json"], capture_output=True, text=True, timeout=5).returncode:
            return None
    except (OSError, subprocess.SubprocessError):
        return None
    return {"ar": ar_bin, "slug": slug, "commit": commit, "script": script, "cwd": str(cwd)}


def cloud_ready(plan):
    """Whether ops's cno worker can take the job now; a worker behind in cno versions is sent for, and not ready."""
    try:
        st = subprocess.run([sys.executable, plan["ar"], "status", "--probe-ops", "--json"], capture_output=True, text=True, timeout=22)
        info = (json.loads(st.stdout) if st.returncode == 0 and st.stdout.strip() else {}).get("ops")
    except (OSError, ValueError, subprocess.SubprocessError):
        return False
    if isinstance(info, dict) and info.get("ready"):
        return True
    if isinstance(info, dict) and info.get("reachable") and not info.get("current"):
        with contextlib.suppress(OSError):
            subprocess.Popen([sys.executable, plan["ar"], "ensure-cno", "--target", "ops", "--json"], stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    return False


def cloud_command(plan):
    cmd = [sys.executable, plan["ar"], "run", "--slug", plan["slug"], "--script", plan["script"]]
    return cmd + (["--commit", plan["commit"]] if plan["commit"] else ["--dir", plan["cwd"], "--media-only"])


def _installed(exe, cwd):
    """Whether EXE, as a command names it, is the cno installed here: a worktree's ./bin/cno is its own."""
    if "/" not in exe:
        return True
    found = shutil.which(Path(exe).name) or str(HOME / "bin/cno")
    return os.path.realpath(os.path.join(cwd, os.path.expanduser(exe))) == os.path.realpath(found)


def needs_current_cno(argv, cwd):
    """Whether ARGV runs homebase's installed cno, which must match continuo's origin/main (#5758) before the job may start."""
    return not _testing() and bool(_audio_route_bin()) and any(_installed(c[0], cwd) for c in extract_cno_commands(argv))


def _ensure(ar_bin, *flags):
    res = subprocess.run([sys.executable, ar_bin, "ensure-cno", "--target", "homebase", "--json", *flags], capture_output=True, text=True)
    try:
        info = json.loads(res.stdout or "{}")
    except ValueError:
        info = {}
    hb, orig = info.get("homebase") or {}, info.get("origin") or {}
    return res.returncode, f"installed {hb.get('short_sha') or 'missing'}, origin/main {orig.get('short_sha') or 'unknown'}"


def make_cno_current(said):
    """Brings homebase's cno up to origin/main while the job stands in line, telling SAID why it waits. An exit code to stop
    with, or None. Jobs that wait for one cno share its install: audio-route runs one at a time, and the rest find it done."""
    ar_bin = _audio_route_bin()
    try:
        code, versions = _ensure(ar_bin, "--check-only")
        if code == 0:
            return None
        said(f"waiting for homebase's cno to be installed ({versions})")
        code, versions = _ensure(ar_bin, "--no-fetch")   # an install waits in line; simq limits it once it runs
        if code == 0:
            return None
        print(f"simq: refusing to start cno on stale build ({versions}); run ~/Projects/arc-build/bin/install-app or set SIMQ_SKIP_CNO_CHECK=1", file=sys.stderr)
        return code or 3
    except (OSError, subprocess.SubprocessError) as exc:
        print(f"simq: warning: cno pre-flight check failed ({exc}); continuing", file=sys.stderr)
    return None
