"""Shared launch helpers for local, remote and context-aware workers."""
from __future__ import annotations

from pathlib import Path
import shlex

import trust


def validate_tool(tool: str) -> str:
    clean_tool = (tool or "agy").strip().lower()
    if clean_tool not in ("agy", "claude"):
        raise ValueError(f"invalid tool: {tool!r} (expected agy or claude)")
    return clean_tool


def combine_prompt(prompt: str = "", prompt_file: str = "") -> str:
    parts = []
    if prompt_file:
        pfile = Path(prompt_file).expanduser()
        if not pfile.is_file():
            raise ValueError(f"prompt file not found: {pfile}")
        parts.append(pfile.read_text())
    if prompt:
        parts.append(prompt)
    return "\n\n".join(p.strip() for p in parts if p and p.strip())


def _is_guarded_path(path: Path) -> bool:
    guarded = trust._guarded_names()
    parts = [p.lower() for p in path.resolve().parts]
    return any(part == g.lower() or part.startswith(g.lower() + "-") for part in parts for g in guarded)


def build_command(
    tool: str,
    work_dir: Path,
    *,
    direnv_prefix: str = "",
    has_prompt: bool = False,
    resume_session_id: str = "",
    custom_cmd: str = "",
) -> str:
    """Build the shell invocation line for a spawned or resumed tmux worker."""
    if custom_cmd:
        return f"{direnv_prefix}{custom_cmd}"
    rsid = (resume_session_id or "").strip()
    if tool == "claude":
        cli = ["claude", "--permission-mode", "auto"]
        if rsid:
            cli.extend(["--resume", shlex.quote(rsid)])
        return f'{direnv_prefix}{" ".join(cli)}' + (' "$PROMPT"' if has_prompt else "")
    cli = ["agy", "--mode", "auto"]
    if not _is_guarded_path(work_dir):
        cli.append("--dangerously-skip-permissions")
    if rsid:
        cli.extend(["--resume", shlex.quote(rsid)])
    return f'{direnv_prefix}{" ".join(cli)}' + (' -i "$PROMPT"' if has_prompt else "")
