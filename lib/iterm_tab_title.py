"""Shared helpers for iTerm2 tab title state, repo detection, and graphical tab launching."""
from __future__ import annotations

import contextlib
import json
import os
import re
import shlex
import subprocess
import tempfile
import time
from pathlib import Path

ITERM_OPEN_SAME_WINDOW = """on run argv
  set ownerId to item 1 of argv
  set tabCmd to item 2 of argv
  tell application "iTerm2"
    if (count of windows) = 0 then
      set w to (create window with default profile command tabCmd)
      return unique id of current session of w
    end if
    set targetWin to current window
    set wasTab to current tab of targetWin
    set ownerActive to false
    if ownerId is not "" then
      repeat with w in windows
        repeat with t in tabs of w
          repeat with s in sessions of t
            if unique id of s is ownerId then
              set targetWin to w
              set wasTab to current tab of w
              if wasTab is t then set ownerActive to true
              exit repeat
            end if
          end repeat
        end repeat
      end repeat
    end if
    tell targetWin to set nt to (create tab with default profile command tabCmd)
    if not ownerActive then
      try
        select wasTab
      end try
    end if
    return unique id of current session of nt
  end tell
end run"""


def write_launcher_script(shell_line: str, launcher_dir: str = "/tmp", prefix: str = "self-resume-run-") -> str:
    """Write a self-deleting script in a space-free dir so iTerm2 never parses nested quotes."""
    fd, path = tempfile.mkstemp(prefix=prefix, suffix=".sh", dir=launcher_dir)
    try:
        os.fchmod(fd, 0o700)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(f"rm -f {shlex.quote(path)}\n{shell_line}\n")
    except Exception:
        with contextlib.suppress(OSError):
            os.unlink(path)
        raise
    return path


def build_tab_command(shell_bin: str, launcher_path: str) -> str:
    """Flat, quote-free command line for iTerm2's AppleScript command parser."""
    return shlex.join([shell_bin, "-li", launcher_path])


def open_iterm_tab(
    shell_line: str,
    *,
    owner_id: str = "",
    shell_bin: str | None = None,
    launcher_dir: str = "/tmp",
    prefix: str = "board-iterm-",
    osascript_bin: str = "osascript",
    timeout: float = 15.0,
) -> dict:
    """Open a graphical iTerm2 tab running `shell_line` via a self-deleting launcher script."""
    sh_bin = shell_bin or os.environ.get("SHELL", "/bin/zsh")
    launcher_path = write_launcher_script(shell_line, launcher_dir=launcher_dir, prefix=prefix)
    tab_cmd = build_tab_command(sh_bin, launcher_path)
    try:
        res = subprocess.run(
            [osascript_bin, "-e", ITERM_OPEN_SAME_WINDOW, owner_id, tab_cmd],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        with contextlib.suppress(OSError):
            os.unlink(launcher_path)
        return {
            "ok": False,
            "error": str(exc),
            "tab_command": tab_cmd,
            "launcher_path": launcher_path,
        }
    if res.returncode != 0 or not (res.stdout or "").strip():
        with contextlib.suppress(OSError):
            os.unlink(launcher_path)
        return {
            "ok": False,
            "error": (res.stderr or res.stdout or f"osascript exited {res.returncode}").strip(),
            "tab_command": tab_cmd,
            "launcher_path": launcher_path,
        }
    return {
        "ok": True,
        "session_id": res.stdout.strip(),
        "tab_command": tab_cmd,
        "launcher_path": launcher_path,
    }


def state_dir(env=None):
    env = env if env is not None else os.environ
    return Path(env.get("ITERM_TAB_TITLE_DIR") or "/tmp/iterm-tab-titles")


def session_uuid(env=None):
    env = env if env is not None else os.environ
    sid = env.get("ITERM_SESSION_ID") or ""
    if not sid:
        return ""
    return sid.split(":", 1)[-1].strip()


def in_tmux(env=None):
    env = env if env is not None else os.environ
    return bool((env.get("TMUX") or "").strip() and (env.get("TMUX_PANE") or "").strip())


def tmux_session(env=None):
    """Name of the tmux session this process runs in, or ''."""
    env = env if env is not None else os.environ
    if not in_tmux(env):
        return ""
    try:
        res = subprocess.run(["tmux", "display-message", "-p", "-t", env["TMUX_PANE"], "#S"], capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return ""
    return res.stdout.strip() if res.returncode == 0 else ""


def norm_tty(raw):
    s = (raw or "").strip()
    if not s or s in ("?", "??", "-"):
        return ""
    return s if s.startswith("/dev/") else f"/dev/{s}"


def ancestor_ttys(start_pid=None, ps_table=None):
    """Return normalized `/dev/<tty>` paths from stdio and ancestor PIDs (nearest first)."""
    found = []
    seen = set()

    def _add(raw):
        t = norm_tty(raw)
        if t and t not in seen:
            seen.add(t)
            found.append(t)

    if start_pid is None and ps_table is None:
        for fd in (0, 1, 2):
            try:
                _add(os.ttyname(fd))
            except OSError:
                pass

    table = ps_table
    if table is None:
        table = {}
        try:
            res = subprocess.run(
                ["ps", "-eo", "pid=,ppid=,tty="],
                capture_output=True,
                text=True,
                timeout=3,
            )
            if res.returncode == 0:
                for line in res.stdout.splitlines():
                    parts = line.strip().split(None, 2)
                    if len(parts) < 3:
                        continue
                    try:
                        table[int(parts[0])] = (int(parts[1]), parts[2].strip())
                    except ValueError:
                        continue
        except (OSError, subprocess.SubprocessError):
            table = {}

    cur = os.getpid() if start_pid is None else int(start_pid)
    visited = set()
    while cur > 1 and cur not in visited:
        visited.add(cur)
        entry = table.get(cur)
        if not entry:
            break
        ppid, tty = entry[0], entry[1]
        _add(tty)
        cur = ppid
    return found


def resolve_iterm_session_id(
    sessions,
    env=None,
    *,
    start_pid=None,
    ps_table=None,
    allow_in_tmux=True,
):
    """Resolve the current iTerm2 session UUID using $ITERM_SESSION_ID with ancestor-TTY fallback.

    Pass `allow_in_tmux=False` in callers that have a dedicated tmux backend so they never target
    a stale $ITERM_SESSION_ID inherited from a tmux server.
    """
    env = env if env is not None else os.environ
    if not allow_in_tmux and in_tmux(env):
        return ""

    env_uuid = session_uuid(env)
    by_id = {}
    by_tty = {}
    for s in sessions or ():
        sid = str(s.get("session_id") or "").strip()
        if ":" in sid:
            sid = sid.split(":", 1)[1].strip()
        if not sid:
            continue
        by_id[sid] = s
        stty = norm_tty(s.get("tty"))
        if stty and stty not in by_tty:
            by_tty[stty] = sid

    ttys = ancestor_ttys(start_pid=start_pid, ps_table=ps_table)
    if env_uuid and env_uuid in by_id:
        stty = norm_tty(by_id[env_uuid].get("tty"))
        if not ttys or not stty or stty in ttys:
            return env_uuid

    for t in ttys:
        if t in by_tty:
            return by_tty[t]

    if env_uuid and (not by_id or env_uuid in by_id):
        return env_uuid
    return ""


def state_path(uuid, env=None):
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", uuid)
    return state_dir(env) / f"{safe}.json"


def is_running(name="iTerm2"):
    """Is a process with exactly this name running? `-a`: macOS pgrep leaves out its own ancestors, and iTerm2 is one of every tab's."""
    try:
        return subprocess.run(["pgrep", "-a", "-x", name], capture_output=True, timeout=2).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def close_marker_path(uuid, env=None):
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", uuid)
    return state_dir(env) / f"{safe}.close.json"


def write_close_marker(uuid, *, delay=3.0, reason="handoff", env=None):
    if not uuid:
        return None
    path = close_marker_path(uuid, env)
    now = time.time()
    prev = read_state(path)
    data = {
        "session_id": uuid,
        "delay": max(0.0, float(delay)),
        "reason": str(reason or "handoff"),
        "requested_at": float(prev.get("requested_at") or now) if prev.get("session_id") == uuid else now,
    }
    if prev.get("session_id") == uuid and prev.get("dispatched_at"):
        data["dispatched_at"] = float(prev["dispatched_at"])
    write_state(path, data)
    return path


def read_close_marker(uuid, env=None):
    if not uuid:
        return {}
    return read_state(close_marker_path(uuid, env))


def clear_close_marker(uuid, env=None):
    if not uuid:
        return
    try:
        close_marker_path(uuid, env).unlink(missing_ok=True)
    except OSError:
        pass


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
