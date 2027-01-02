"""Whether this computer's agents load Ben's rules and skills (~/.claude/CLAUDE.md, ~/.claude/skills)."""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any


def collect(home: Path | None = None) -> dict[str, Any]:
    base = (home or Path(os.environ.get("CLAUDE_HOME") or Path.home() / ".claude"))
    rules = base / "CLAUDE.md"
    skills = base / "skills"
    try:
        has_rules = rules.stat().st_size > 0
    except OSError:
        has_rules = False
    try:
        n_skills = sum(1 for d in skills.iterdir() if (d / "SKILL.md").is_file())
    except OSError:
        n_skills = 0
    return {"rules": has_rules, "skills": n_skills}


def lacks(cfg: Any) -> list[str]:
    """What an agent there would not load; empty when fine or when the computer does not report."""
    if not isinstance(cfg, dict):
        return []
    out = []
    if not cfg.get("rules"):
        out.append("CLAUDE.md")
    if not cfg.get("skills"):
        out.append("skills")
    return out
