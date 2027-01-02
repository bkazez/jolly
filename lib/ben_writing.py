"""Is Ben writing to this agent right now? Whatever ends an agent asks here first, and lets it live while he is.

When the computer is too busy to tell, the answer is that he may be: a wrong yes costs a second look, a wrong no his message.
Three signs: unsent text in the agent's own tmux prompt, a draft in the message field of its page on the board
(the page tells only that there is one), or a message from him in the last few minutes.
"""
from __future__ import annotations

import contextlib
import os
import re
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

RECENT_SEC = 300
LEFT_SEC = 12 * 3600    # text he left this long ago no longer holds an agent
SENT = ""               # the `page` of a row that says when he last sent something, where a draft has its page's own id

SGR_RE = re.compile(r"\x1b\[([0-9;:]*)m")
OTHER_ESCAPE_RE = re.compile(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b\[[0-9;:?]*[A-Za-ln-z]|[\x0e\x0f]")
PROMPT_RE = re.compile(r"^[│\s]*[❯›>!](?=\s|$)")
RULE_RE = re.compile(r"[─━═]{10}")
PLACEHOLDER_RE = re.compile(r"Auto mode:.*|Try\s+\".*\"|Press up to edit queued messages.*")


class BenIsWriting(RuntimeError):
    pass


class NoAnswer(RuntimeError):
    """Nobody can tell right now: a command or the database did not answer in time."""


def _gray(codes: list[int]) -> bool:
    if codes[1:2] == [5] and len(codes) > 2:
        return codes[2] == 8 or 232 <= codes[2] <= 250
    if codes[1:2] == [2] and len(codes) > 4:
        return max(codes[2:5]) - min(codes[2:5]) < 16 and max(codes[2:5]) < 190
    return False


def _unfaded_lines(screen: str) -> list[tuple[str, str]]:
    """Each line as (all its text, the text a person may have typed): agents draw their own hints dim or gray."""
    dim = gray = under_cursor = False
    out = []
    for line in OTHER_ESCAPE_RE.sub("", screen).split("\n"):
        whole = typed = ""
        for i, part in enumerate(SGR_RE.split(line)):
            if i % 2 == 0:
                whole += part
                typed += " " * len(part) if dim or gray or under_cursor else part
                continue
            codes = [int(c or 0) for c in re.split("[;:]", part)]
            while codes:
                c = codes[0]
                if c in (38, 48):
                    if c == 38:
                        gray = _gray(codes)
                    codes = codes[3 if codes[1:2] == [5] else 5:]
                    continue
                if c == 0:
                    dim = gray = under_cursor = False
                elif c in (2, 22):
                    dim = c == 2
                elif c in (7, 27):
                    under_cursor = c == 7
                elif 30 <= c <= 39 or 90 <= c <= 97:
                    gray = c == 90
                codes = codes[1:]
        out.append((whole, typed))
    return out


def typed_text(screen: str) -> str:
    """The unsent text in an agent's prompt box, as `tmux capture-pane -e` shows the screen; '' when there is none."""
    lines = [ln for ln in _unfaded_lines(screen) if ln[0].strip()]
    at = next((i for i in range(len(lines) - 1, 0, -1) if PROMPT_RE.match(lines[i][0]) and RULE_RE.search(lines[i - 1][0])), None)
    if at is None:
        return ""
    end = next((i for i in range(at + 1, len(lines)) if RULE_RE.search(lines[i][0])), at + 1)
    first = lines[at][1][PROMPT_RE.match(lines[at][0]).end():]
    text = "\n".join([first, *(typed for _, typed in lines[at + 1:end])]).replace("\xa0", " ").strip(" \n│")
    return "" if PLACEHOLDER_RE.fullmatch(text) else text


def _ask(*cmd: str) -> str:
    """What `cmd` prints, '' when it fails or is not installed."""
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, errors="replace", timeout=10)
    except subprocess.TimeoutExpired:
        raise NoAnswer(f"{Path(cmd[0]).name} did not answer in time, so he may be writing to it") from None
    except OSError:
        return ""
    return res.stdout if res.returncode == 0 else ""


def _tmux(*args: str) -> str:
    from tmux_reaper import _tmux_bin
    return _ask(_tmux_bin(), *args)


def unsent_text(target: str) -> str:
    """What stands unsent in `target`, a pane (`%7`) or every pane of a session (its name)."""
    panes = [target] if target.startswith("%") else _tmux("list-panes", "-s", "-t", f"={target}", "-F", "#{pane_id}").split()
    return next(filter(None, (typed_text(_tmux("capture-pane", "-e", "-p", "-J", "-t", p)) for p in panes)), "")


def may_hold_text(target: str) -> bool:
    try:
        return bool(unsent_text(target))
    except NoAnswer:
        return True


def _db(db_path: Path | str | None) -> Path:
    return Path(db_path or os.environ.get("BOARD_DB") or Path.home() / ".local/state/board/board.db").expanduser()


def note(conn: sqlite3.Connection, worker: str, page: str = SENT, *, writing: bool = True) -> None:
    """Ben sent `worker` a message (no page), or its field on `page` now holds a draft, or no longer does."""
    with conn:
        if writing:
            conn.execute("INSERT OR REPLACE INTO ben_writing(worker, page, at) VALUES (?, ?, ?)", (worker, page, time.time()))
        else:
            conn.execute("DELETE FROM ben_writing WHERE worker = ? AND page = ?", (worker, page))
        conn.execute("DELETE FROM ben_writing WHERE at < ?", (time.time() - LEFT_SEC,))


def _noted(session: str, db_path: Path | str | None) -> list[tuple[str, float]]:
    if not _db(db_path).exists():
        return []
    try:
        with contextlib.closing(sqlite3.connect(f"file:{_db(db_path)}?mode=ro", uri=True, timeout=5.0)) as conn:
            return conn.execute("SELECT page, at FROM ben_writing WHERE worker = ?", (session,)).fetchall()
    except sqlite3.Error as exc:
        if "no such table" in str(exc):
            return []
        raise NoAnswer(f"the board's database did not answer ({exc}), so he may be writing to it") from None


def reason(session: str, *, db_path: Path | str | None = None, sent: bool = True, info: dict | None = None) -> str:
    """Why the agent in tmux session `session` must live on for now, or ''. `sent=False`: what he has sent already does not count."""
    try:
        return _reason(session, db_path, sent, info)
    except NoAnswer as exc:
        return str(exc)


def _reason(session: str, db_path: Path | str | None, sent: bool, info: dict | None) -> str:
    from tmux_reaper import list_tmux_sessions
    if info is None:
        info = next((s for s in list_tmux_sessions() if s["session"] == session), None)
    if info is None and session in _tmux("list-sessions", "-F", "#{session_name}").splitlines():
        raise NoAnswer("tmux did not answer in time, so he may be writing to it")    # the list above is empty when it times out
    if info is None or info.get("exited"):
        return ""
    now, rows = time.time(), _noted(session, db_path)
    if any(page != SENT and now - at < LEFT_SEC for page, at in rows):
        return "Ben has an unsent message for it on the board"
    # Only the keys of an attached terminal move a session's activity: what the board itself types in leaves it alone.
    by_hand = now - float(info["activity"]) if float(info.get("activity") or 0) > float(info.get("created") or 0) else LEFT_SEC
    if by_hand < LEFT_SEC and unsent_text(session):
        return "Ben has unsent text in its prompt"
    last = min([by_hand, *(now - at for page, at in rows if page == SENT)])
    if sent and last < RECENT_SEC:
        return f"Ben wrote to it {int(last // 60)} min ago" if last >= 60 else "Ben wrote to it just now"
    return ""


def reason_for_pid(pid: int, **kw) -> str:
    """`reason` for the tmux session whose terminal process `pid` runs in; '' outside tmux."""
    try:
        tty = _ask("ps", "-o", "tty=", "-p", str(pid)).strip()
        panes = _tmux("list-panes", "-a", "-F", "#{pane_tty}\t#{session_name}").splitlines() if tty.strip("?") else []   # ttys003 on a Mac, pts/3 on Linux, ? without a terminal
    except NoAnswer as exc:
        return str(exc)
    for pane_tty, _, session in (line.partition("\t") for line in panes):
        if pane_tty == f"/dev/{tty}":
            return reason(session, **kw)
    return ""


def refuse(session: str, *, db_path: Path | str | None = None, sent: bool = True) -> None:
    if why := reason(session, db_path=db_path, sent=sent):
        raise BenIsWriting(f"{session} stays: {why}")


def close_later(target: str, delay: float, then: tuple[str, ...] = ()) -> None:
    """Close a pane (`%7`) or a session (its name) after `delay` seconds, or once it holds no unsent text; then run `then`.
    Runs on its own, out of reach of the agent's tool runner."""
    subprocess.run([sys.executable, __file__, target, str(max(0.0, float(delay))), *then], stdin=subprocess.DEVNULL,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)


def _close(target: str, delay: float, then: list[str]) -> None:
    if os.fork() > 0:
        os._exit(0)
    os.setsid()
    if os.fork() > 0:
        os._exit(0)
    end = time.time() + LEFT_SEC
    time.sleep(delay)
    while may_hold_text(target) and time.time() < end:
        time.sleep(1)
    with contextlib.suppress(NoAnswer):
        _tmux(*(("kill-pane", "-t", target) if target.startswith("%") else ("kill-session", "-t", f"={target}")))
    if then:
        subprocess.run(then, check=False)


if __name__ == "__main__":
    _close(sys.argv[1], float(sys.argv[2]), sys.argv[3:])
