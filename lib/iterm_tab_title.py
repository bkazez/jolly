"""Shared helpers for iTerm2 tab title state and repo detection."""
import json
import os
import re
import subprocess
from pathlib import Path


def state_dir(env=None):
    env = env if env is not None else os.environ
    return Path(env.get("ITERM_TAB_TITLE_DIR") or "/tmp/iterm-tab-titles")


def session_uuid(env=None):
    env = env if env is not None else os.environ
    sid = env.get("ITERM_SESSION_ID") or ""
    if not sid:
        return ""
    return sid.split(":", 1)[-1].strip()


def state_path(uuid, env=None):
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", uuid)
    return state_dir(env) / f"{safe}.json"


def read_state(path):
    try:
        data = json.loads(Path(path).read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def write_state(path, state):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(f".tmp.{os.getpid()}")
    tmp.write_text(json.dumps(state) + "\n")
    os.replace(tmp, path)


def repo_name(cwd):
    if not cwd:
        return ""
    path = Path(cwd)
    try:
        done = subprocess.run(
            ["git", "-C", str(path), "rev-parse", "--path-format=absolute", "--git-common-dir"],
            capture_output=True,
            text=True,
            timeout=2,
        )
        if done.returncode == 0:
            common = Path(done.stdout.strip())
            if common.name == ".git":
                return common.parent.name
            return common.name.removesuffix(".git")
    except (OSError, subprocess.SubprocessError):
        pass
    try:
        resolved = path.resolve()
        if resolved == Path.home().resolve():
            return "~"
        return resolved.name or str(resolved)
    except OSError:
        return path.name


def sanitize_word(text):
    cleaned = re.sub(r"[\x00-\x1f\x7f]+", " ", text or "").strip()
    if not cleaned:
        return ""
    return cleaned.split()[0]


def format_title(repo, task=""):
    repo = sanitize_word(repo)
    task = sanitize_word(task)
    if repo and task:
        return f"{repo} {task}"
    return repo or task


def apply_helper(env=None):
    env = env if env is not None else os.environ
    override = env.get("ITERM_TAB_TITLE_APPLY")
    if override:
        return override
    it2 = env.get("ITERM_TAB_STATUS_IT2") or str(Path.home() / ".config/iterm2/it2")
    if not (os.path.isfile(it2) and os.access(it2, os.X_OK)):
        return None
    return str(Path(__file__).resolve().parent / "iterm-tab-title-apply")


def trigger_apply(uuid, path, env=None, preserve_existing=False, sync=False):
    env = env if env is not None else os.environ
    helper = apply_helper(env)
    if not helper or not (os.path.isfile(helper) and os.access(helper, os.X_OK)):
        return False
    cmd = [helper, uuid, str(path)]
    if preserve_existing:
        cmd.append("--preserve-existing")
    run_sync = sync or env.get("ITERM_TAB_TITLE_SYNC") == "1"
    try:
        if run_sync:
            done = subprocess.run(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5,
            )
            return done.returncode == 0
        subprocess.Popen(
            cmd,
            start_new_session=True,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return True
    except (OSError, subprocess.SubprocessError):
        return False
