"""Explicit, local registration for bundled Jolly plugins. No checkout discovery."""
from __future__ import annotations

from dataclasses import dataclass, field
from functools import lru_cache
import importlib.util
import os
from pathlib import Path
import sys
from typing import Callable

import jolly_config

ROOT = Path(__file__).resolve().parents[1] / "plugins"
BUNDLED = ("project-focus", "session-profile")


@dataclass
class Registry:
    project_priority: list[Callable[[str, str], bool]] = field(default_factory=list)
    job_limits: list[Callable[[str], tuple[float, float] | None]] = field(default_factory=list)
    job_finished: list[Callable[[dict, int, float], None]] = field(default_factory=list)

    def focused(self, cwd, client: str) -> bool:
        return any(self.advisory(self.project_priority, cwd, client))

    def limits(self, label):
        for result in self.advisory(self.job_limits, label):
            if result is not None:
                try:
                    wait, run = result
                    if wait >= 0 and run >= 0:
                        return wait, run
                except (ValueError, TypeError):
                    pass
                print("jolly: ignoring invalid job limits", file=sys.stderr)
        return float("inf"), float("inf")

    def finished(self, job, code, ended):
        for _ in self.advisory(self.job_finished, job, code, ended):
            pass

    def advisory(self, hooks, *args):
        for hook in hooks:
            try:
                yield hook(*args)
            except Exception as exc:
                print(f"jolly: {hook.__module__}.{hook.__name__}: {exc}", file=sys.stderr)


def selection() -> list[str]:
    # Respect the board's config isolation, including temporary simq queues.
    if not os.getenv("SIMQ_DIR") or os.getenv("JOLLY_CONFIG_DIR"):
        jolly_config.load_local_env()
    raw = os.getenv("JOLLY_PLUGINS")
    if raw is None:
        return list(BUNDLED)
    names = [name.strip() for name in raw.split(",")] if raw.strip() else []
    if any(name not in BUNDLED for name in names) or len(set(names)) != len(names):
        raise SystemExit(f"JOLLY_PLUGINS requires unique bundled names from {BUNDLED}")
    return names


def load(names: list[str]) -> Registry:
    registry = Registry()
    for name in names:
        if name not in BUNDLED:
            raise SystemExit(f"jolly: unknown plugin {name}")
        file = ROOT / name / "plugin.py"
        try:
            spec = importlib.util.spec_from_file_location("jolly_" + name.replace("-", "_"), file)
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            module.register(registry)
        except Exception as exc:
            raise SystemExit(f"jolly: cannot load {file}: {exc}") from exc
    return registry


@lru_cache(maxsize=1)
def active() -> Registry:
    return load(selection())
