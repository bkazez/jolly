"""The final message of an agent's turn, word for word, read from the transcript its tool writes.

`turns(tool, session_id)` lists the finished turns of a session. A message that a Stop hook sent back
for a rewrite is not final and is left out; its rewrite is in.
"""
from __future__ import annotations

import json
import re
import time
from datetime import datetime
from pathlib import Path
from typing import Iterator, NamedTuple

import agy_tokens

# A last message with no end mark after it counts as final once the file has been still this long. Claude Code
# writes the mark when its Stop hooks are through, and one of them may still send the message back; agy has no mark.
QUIET_SEC = {"claude": 300, "agy": 60}
TAIL_BYTES = 200_000
SENT_BACK = "Stop hook feedback:"
AGY_SENT_BACK = re.compile(r"injected by an? Stop hook")
CLOSING = re.compile(r"\s*^\*\*\*PUSHED\*\*\*(?:\s*[^\w\s]{1,8})?\s*\Z", re.M)


class Turn(NamedTuple):
    message_id: str
    text: str
    ended_at: float


class Session(NamedTuple):
    found: bool
    turns: list[Turn]
    busy: bool       # in the middle of a turn
    quiet_sec: float  # since the transcript last grew
    sent_back_at: float  # when a Stop hook last refused a message of this session

    def first_since(self, at: float) -> Turn | None:
        return next((t for t in self.turns if t.ended_at >= at), None)


def without_closing(text: str) -> str:
    """The message without the ***PUSHED*** line and the emoji line after it, which speak to the terminal."""
    return CLOSING.sub("", text)


def transcript(tool: str, session_id: str) -> Path | None:
    if not re.fullmatch(r"[\w-]+", session_id or ""):
        return None
    if tool == "agy":
        short = agy_tokens.transcript_path(session_id)
        full = short.with_name("transcript_full.jsonl") if short else None
        return next((p for p in (full, short) if p and p.is_file()), None)
    found = [p for p in Path.home().glob(f".claude*/projects/*/{session_id}.jsonl") if p.is_file()]
    return max(found, key=lambda p: p.stat().st_mtime, default=None)


def read(tool: str, session_id: str, *, now: float | None = None) -> Session:
    path = transcript(tool, session_id)
    if path is None:
        return Session(False, [], False, 0.0, 0.0)
    quiet = (time.time() if now is None else now) - path.stat().st_mtime
    found, open_turn, busy, sent_back = (_agy if tool == "agy" else _claude)(_records(path))
    if open_turn and quiet >= QUIET_SEC["agy" if tool == "agy" else "claude"]:
        found.append(open_turn)
        open_turn = None
    turns = [t._replace(text=text) for t in found if (text := without_closing(t.text)).strip()]
    return Session(True, turns, busy or open_turn is not None, quiet, sent_back)


def activity(session_id: str) -> tuple[float, bool]:
    """When a session last wrote to its transcript or to one of its subagents', and whether it is in the middle of a turn. (0, False) without a transcript."""
    for tool, reader in (("claude", _claude), ("agy", _agy)):
        if path := transcript(tool, session_id):
            files = [path, *path.with_suffix("").glob("subagents/**/*.jsonl")]
            return max(f.stat().st_mtime for f in files), reader(iter(list(_records(path, TAIL_BYTES)) or _records(path)))[2]
    return 0.0, False


def _records(path: Path, tail: int = 0) -> Iterator[dict]:
    """The records of a transcript, or those in its last TAIL bytes."""
    with path.open(encoding="utf-8", errors="replace") as lines:
        if tail:
            lines.seek(max(0, path.stat().st_size - tail))
        for line in lines:
            try:
                rec = json.loads(line)
            except ValueError:  # the last line can be half written
                continue
            if isinstance(rec, dict):
                yield rec


def _when(stamp: str) -> float:
    try:
        return datetime.fromisoformat(str(stamp).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0


def _claude(records: Iterator[dict]) -> tuple[list[Turn], Turn | None, bool, float]:
    """Claude Code writes one record per block of a message, all with the same message id."""
    done: list[Turn] = []
    last: Turn | None = None
    ended = busy = False
    sent_back = 0.0
    for rec in records:
        if rec.get("isSidechain"):
            continue
        msg = rec.get("message") if isinstance(rec.get("message"), dict) else {}
        kind = rec.get("type")
        if kind == "assistant":
            if rec.get("isApiErrorMessage") or msg.get("model") == "<synthetic>":
                continue
            content = msg.get("content")
            blocks = [{"type": "text", "text": content}] if isinstance(content, str) else content or []
            text = "".join(b.get("text") or "" for b in blocks if isinstance(b, dict) and b.get("type") == "text")
            mid = str(msg.get("id") or rec.get("uuid") or "")
            if last and last.message_id == mid:
                text = last.text + text
            elif last and ended:
                done.append(last)
            last = Turn(mid, text, _when(rec.get("timestamp")))
            ended = msg.get("stop_reason") == "end_turn"
            busy = not ended
        elif kind == "user":
            content = msg.get("content")
            if isinstance(content, list):
                content = "".join(b.get("text") or "" for b in content if isinstance(b, dict))
            if last and ended:
                if str(content or "").startswith(SENT_BACK):
                    sent_back = last.ended_at
                else:
                    done.append(last)
            last, ended, busy = None, False, not str(content or "").startswith("[Request interrupted")
        elif kind == "system" and rec.get("subtype") == "stop_hook_summary" and last and ended:
            done.append(last)
            last, ended = None, False
    return done, last if ended else None, busy, sent_back


def _agy(records: Iterator[dict]) -> tuple[list[Turn], Turn | None, bool, float]:
    done: list[Turn] = []
    last: Turn | None = None
    busy = False
    sent_back = 0.0
    for rec in records:
        if rec.get("type") == "PLANNER_RESPONSE":
            if last:
                done.append(last)
            final = rec.get("status") == "DONE" and not rec.get("tool_calls") and rec.get("content")
            last = Turn(str(rec.get("step_index")), str(rec["content"]), _when(rec.get("created_at"))) if final else None
            busy = last is None
        else:
            if last and AGY_SENT_BACK.search(str(rec.get("content") or "")[:400]):
                sent_back = last.ended_at
            elif last:
                done.append(last)
            last, busy = None, True
    return done, last, busy, sent_back
