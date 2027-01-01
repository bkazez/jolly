"""What Mix CI builds for a recording: `mix-ci.toml` at the top of the recording's own repository, one table per CI project.

    [nphu.clip]
    mix = [{ sequence = "RECORD", region = "Gebt mir meinen Jesum wieder", from = 30, to = 60 }]
    [nphu.song]
    mix = [{ sequence = "RECORD", region = "Gebt mir meinen Jesum wieder" }]
    [nphu.full]
    mix = [{ sequence = "RECORD", region = "Gebt mir meinen Jesum wieder" }]
    deliver = ["Arias"]

A `mix` entry without `region` is the whole sequence. The first clip is mixed; the others are only rendered.
`deliver` names render sets of the project, each sent to its own destinations; `deliver_to` keeps to some kinds of them.
Nothing else sets a step: a step the file does not name does not exist.
"""
from __future__ import annotations

import contextlib
import shlex
import sqlite3
from collections.abc import Iterable
from pathlib import Path
from typing import Any

FILE = "mix-ci.toml"
STEP_OF_STAGE = {"a": "clip", "b": "song", "c": "full"}

Target = dict[str, Any]   # sequence, region ('' = the whole sequence), from_s, to_s


class StepsError(ValueError):
    """The file is missing, unreadable, or names something the project does not have."""


def _only(where: str, table: dict[str, Any], allowed: tuple[str, ...]) -> None:
    unknown = sorted(set(table) - set(allowed))
    if unknown:
        raise StepsError(f"{FILE} {where}: unknown {', '.join(unknown)} (it takes {', '.join(allowed)})")


def _names(where: str, value: Any) -> list[str]:
    if not isinstance(value, list) or not all(isinstance(v, str) and v for v in value):
        raise StepsError(f"{FILE} {where} is not a list of names")
    return value


def _target(where: str, entry: Any, regions: dict[str, set[str]]) -> Target:
    if not isinstance(entry, dict):
        raise StepsError(f"{FILE} {where}: each `mix` entry is {{ sequence = \"...\", region = \"...\" }}")
    _only(where, entry, ("sequence", "region", "from", "to"))
    seq, region = entry.get("sequence"), entry.get("region", "")
    if seq not in regions:
        raise StepsError(f"{FILE} {where}: the project has no sequence {seq!r}")
    if "region" in entry and region not in regions[seq]:
        raise StepsError(f"{FILE} {where}: sequence {seq!r} has no region {region!r}")
    times = [entry.get("from"), entry.get("to")]
    if any(t is not None and (isinstance(t, bool) or not isinstance(t, (int, float))) for t in times):
        raise StepsError(f"{FILE} {where}: `from` and `to` are seconds")
    if None not in times and times[0] >= times[1]:
        raise StepsError(f"{FILE} {where}: `from` {times[0]} is not before `to` {times[1]}")
    start, end = (None if t is None else float(t) for t in times)
    return {"sequence": seq, "region": region, "from_s": start, "to_s": end}


def repository_top(project: Path, project_file: str) -> Path:
    """The folder of a checkout that PROJECT, registered as PROJECT_FILE, was opened from."""
    levels = list(project.parents)[:max(1, len(Path(project_file).parts))]
    return next((d for d in levels if (d / ".git").exists()), levels[-1])


def _open(project: Path) -> sqlite3.Connection:
    return sqlite3.connect(f"{project.resolve().as_uri()}?mode=ro", uri=True, timeout=5)


def read(project: Path, project_file: str, slug: str) -> dict[str, Any]:
    """SLUG's steps, every name in them checked against PROJECT: clip, song, full, deliver, deliver_to, share."""
    try:
        import tomllib  # here, so that everything else still works in Apple's Python 3.9, which has no tomllib
    except ModuleNotFoundError:
        raise StepsError(f"reading {FILE} needs Python 3.11 or newer: brew install python3") from None
    path = repository_top(project, project_file) / FILE
    try:
        doc = tomllib.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise StepsError(f"no {FILE} at the top of the repository, so nothing says what to build") from None
    except (tomllib.TOMLDecodeError, UnicodeDecodeError) as exc:
        raise StepsError(f"{FILE} cannot be read: {exc}") from None
    table = doc.get(slug)
    if not isinstance(table, dict):
        raise StepsError(f"{FILE} has no [{slug}.clip]; it names {', '.join(sorted(doc)) or 'no project'}")
    _only(f"[{slug}]", table, tuple(STEP_OF_STAGE.values()))

    regions: dict[str, set[str]] = {}
    destinations: dict[str, list[tuple[str, str]]] = {}
    try:
        with contextlib.closing(_open(project)) as c:
            for seq, region in c.execute("SELECT s.name, r.name FROM sequence s LEFT JOIN region r ON r.sequence_id = s.id"):
                regions.setdefault(seq, set()).add(region)
            if c.execute("SELECT 1 FROM sqlite_master WHERE name = 'render_set'").fetchone():
                for name, kind, share in c.execute(
                        "SELECT s.name, d.kind, d.share FROM render_set s LEFT JOIN destination d ON d.render_set_id = s.id ORDER BY d.ord"):
                    destinations.setdefault(name, []).extend([(kind, share or "")] if kind else [])
    except sqlite3.Error as exc:
        raise StepsError(f"{project.name} cannot be read: {exc}") from None

    steps: dict[str, Any] = {"deliver": [], "deliver_to": [], "share": ""}
    for step in STEP_OF_STAGE.values():
        where, body = f"[{slug}.{step}]", table.get(step)
        steps[step] = []
        if body is None:
            continue
        if not isinstance(body, dict):
            raise StepsError(f"{FILE} {where} is not a table")
        _only(where, body, ("mix", "deliver", "deliver_to") if step == "full" else ("mix",))
        entries = body.get("mix")
        if not isinstance(entries, list) or not entries:
            raise StepsError(f"{FILE} {where} has no `mix` list")
        steps[step] = [_target(where, e, regions) for e in entries]
        if len({span_label(t) for t in steps[step]}) < len(entries):
            raise StepsError(f"{FILE} {where} names the same piece twice")
        steps["deliver"] = _names(f"{where} deliver", body.get("deliver", []))
        steps["deliver_to"] = _names(f"{where} deliver_to", body.get("deliver_to", []))
    if not steps["clip"]:
        raise StepsError(f"{FILE} has no [{slug}.clip]")
    for name in steps["deliver"]:
        if name not in destinations:
            raise StepsError(f"{FILE} [{slug}.full]: the project has no render set {name!r}")
        absent = sorted(set(steps["deliver_to"]) - {kind for kind, _ in destinations[name]})
        if absent:
            raise StepsError(f"{FILE} [{slug}.full]: render set {name!r} has no {', '.join(absent)} destination")
        steps["share"] = steps["share"] or next((share for kind, share in destinations[name] if kind == "continuo"), "")
    return steps


def targets(steps: dict[str, Any], stage: str, slug: str) -> list[Target]:
    """What STAGE mixes; a stage the file leaves out stops here."""
    step = STEP_OF_STAGE[stage]
    if not steps.get(step):
        raise StepsError(f"{FILE} has no [{slug}.{step}], so this round has nothing to build")
    return steps[step]


def pieces(project: Path, names: Iterable[Iterable[str]]) -> list[Target]:
    """Whole regions of PROJECT from (sequence, region) pairs."""
    there = {(seq, region) for seq, region, *_ in regions(project)}
    out = []
    for seq, region in names:
        if (seq, region) not in there:
            raise StepsError(f"{project.name}: sequence {seq!r} has no region {region!r}")
        out.append({"sequence": seq, "region": region, "from_s": None, "to_s": None})
    return out


def round_of(proj: dict[str, Any], stage: str) -> list[Target]:
    """What STAGE mixed at the last reading of the file."""
    return (proj.get("steps") or {}).get(STEP_OF_STAGE[stage]) or []


def has_round(proj: dict[str, Any], stage: str) -> bool:
    """Whether STAGE can be entered: only a reading of the file can say that it has no such step."""
    return not proj.get("steps") or bool(round_of(proj, stage))


def main_clip(proj: dict[str, Any]) -> Target:
    """The clip Mix CI mixes, by the last reading of the file; empty fields before the first reading."""
    clips = round_of(proj, "a")
    return clips[0] if clips else {"sequence": "", "region": "", "from_s": None, "to_s": None}


def clip_seconds(proj: dict[str, Any]) -> float:
    clip = main_clip(proj)
    return clip["to_s"] - (clip["from_s"] or 0.0) if clip["to_s"] is not None else 30.0


def share(proj: dict[str, Any]) -> str:
    return (proj.get("steps") or {}).get("share") or ""


def deliver_sets(proj: dict[str, Any]) -> list[str]:
    return (proj.get("steps") or {}).get("deliver") or []


def one_sequence(chosen: list[Target]) -> str:
    """The sequence all of CHOSEN is in, or '' when it is in several."""
    names = {t["sequence"] for t in chosen}
    return names.pop() if len(names) == 1 else ""


def span_args(target: Target) -> list[str]:
    out = ["--sequence", target["sequence"]]
    if target["region"]:
        out += ["--region", target["region"]]
    if target["from_s"] is not None:
        out += ["--from", str(target["from_s"])]
    if target["to_s"] is not None:
        out += ["--to", str(target["to_s"])]
    return out


def span_label(target: Target) -> str:
    label = " · ".join(x for x in (target["sequence"], target["region"]) if x)
    if target["from_s"] is None and target["to_s"] is None:
        return label
    return f"{label} [{target['from_s'] or 0:.0f}s..{'end' if target['to_s'] is None else format(target['to_s'], '.0f') + 's'}]"


def deliver_commands(cno_bin: str, project: Path, steps: dict[str, Any]) -> list[tuple[str, list[str]]]:
    """(render set, command) for each push the file asks for."""
    return [(name, [cno_bin, "deliver", str(project), "--set", name, *(["--only", kind] if kind else [])])
            for name in steps["deliver"] for kind in (steps["deliver_to"] or [""])]


def commands(cno_bin: str, project: Path, steps: dict[str, Any]) -> dict[str, list[str]]:
    """Every round's commands, as a person reads them."""
    p = str(project)
    out: dict[str, list[list[str]]] = {}
    first, *others = [span_args(t) for t in steps["clip"]]
    out["clip"] = [[cno_bin, "mix", p, *first], [cno_bin, "check", p, "--mix", *first],
                   *([cno_bin, "render", p, *o] for o in others)]
    for step in ("song", "full"):
        out[step] = [[cno_bin, verb, p, *flag, *span_args(t)]
                     for t in steps[step] for verb, flag in (("mix", ()), ("check", ("--mix",)))]
    out["deliver"] = [cmd for _, cmd in deliver_commands(cno_bin, project, steps)]
    return {k: [shlex.join(cmd) for cmd in v] for k, v in out.items()}


def regions(project: Path) -> list[tuple[Any, ...]]:
    """Every region of PROJECT with its place, to prove a run left them alone."""
    with contextlib.closing(_open(project)) as c:
        return c.execute("SELECT s.name, r.name, r.start, r.finish FROM region r JOIN sequence s ON s.id = r.sequence_id "
                         "ORDER BY s.name, r.start, r.finish, r.name").fetchall()


def region_changes(before: list[tuple[Any, ...]], after: list[tuple[Any, ...]]) -> str:
    """What differs between two readings of `regions`, or ''."""
    said = [f"{word} {r[0]} · {r[1]} ({r[2]}–{r[3]} s)"
            for word, some in (("lost", set(before) - set(after)), ("gained", set(after) - set(before))) for r in sorted(some, key=str)]
    return "; ".join(said[:6])
