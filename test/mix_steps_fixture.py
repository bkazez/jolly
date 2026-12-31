"""For tests: a small Continuo project and the `mix-ci.toml` that says what Mix CI builds from it."""
import contextlib
import json
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "lib"))
import mix_steps  # noqa: E402

CLIP = ("Main", "T1", 0.0, 30.0)


def _entry(target) -> str:
    sequence, region, start, end = (*target, *(None,) * (4 - len(target)))
    pairs = [("sequence", sequence), ("region", region or None), ("from", start), ("to", end)]
    return "{ " + ", ".join(f"{k} = {json.dumps(v, ensure_ascii=False)}" for k, v in pairs if v is not None) + " }"


def write_project(project: Path, sets=None, **by_slug) -> Path:
    """Make PROJECT and the file beside it.

    Each slug (`_` for `-`) takes clip, song and full as lists of (sequence, region, from, to), and deliver and
    deliver_to as lists of names. SETS is {render set: [(destination kind, share)]}. PROJECT gets every name used.
    """
    project.parent.mkdir(parents=True, exist_ok=True)
    text, wanted = [], []
    for name, steps in by_slug.items():
        for step in mix_steps.STEP_OF_STAGE.values():
            if not steps.get(step):
                continue
            wanted += steps[step]
            text.append(f"[{name.replace('_', '-')}.{step}]\nmix = [{', '.join(_entry(t) for t in steps[step])}]")
            if step == "full":
                text += [f"{k} = {json.dumps(steps[k], ensure_ascii=False)}" for k in ("deliver", "deliver_to") if steps.get(k)]
    (project.parent / mix_steps.FILE).write_text("\n".join(text) + "\n", encoding="utf-8")
    if project.exists() and not project.read_bytes().startswith(b"SQLite format 3"):
        project.unlink()
    with contextlib.closing(sqlite3.connect(project)) as c:
        c.executescript("""
            CREATE TABLE IF NOT EXISTS sequence (id INTEGER PRIMARY KEY, name TEXT, kind TEXT, ord INTEGER);
            CREATE TABLE IF NOT EXISTS region (id INTEGER PRIMARY KEY, sequence_id INTEGER, name TEXT, start REAL, finish REAL, ord INTEGER);
            CREATE TABLE IF NOT EXISTS render_set (id INTEGER PRIMARY KEY, name TEXT);
            CREATE TABLE IF NOT EXISTS destination (render_set_id INTEGER, kind TEXT, path TEXT, share TEXT, ord INTEGER);
        """)
        for sequence, region, *_ in ((*t, None) for t in wanted):
            row = c.execute("SELECT id FROM sequence WHERE name = ?", (sequence,)).fetchone()
            sid = row[0] if row else c.execute("INSERT INTO sequence (name, kind, ord) VALUES (?, 'mix', 0)", (sequence,)).lastrowid
            if region and not c.execute("SELECT 1 FROM region WHERE sequence_id = ? AND name = ?", (sid, region)).fetchone():
                at = 100.0 * c.execute("SELECT count(*) FROM region WHERE sequence_id = ?", (sid,)).fetchone()[0]
                c.execute("INSERT INTO region (sequence_id, name, start, finish, ord) VALUES (?, ?, ?, ?, 0)", (sid, region, at, at + 90.0))
        for name, places in (sets or {}).items():
            if not c.execute("SELECT 1 FROM render_set WHERE name = ?", (name,)).fetchone():
                rid = c.execute("INSERT INTO render_set (name) VALUES (?)", (name,)).lastrowid
                c.executemany("INSERT INTO destination VALUES (?, ?, '', ?, ?)", [(rid, kind, share, i) for i, (kind, share) in enumerate(places)])
        c.commit()
    return project


def steps_json(clip=(CLIP,), song=(), full=(), deliver=(), share="") -> str:
    """The `ci_projects.steps_json` that a reading of such a file leaves."""
    def said(targets):
        return [dict(zip(("sequence", "region", "from_s", "to_s"), (*t, *(None,) * (4 - len(t))))) for t in targets]
    return json.dumps({"clip": said(clip), "song": said(song), "full": said(full), "deliver": list(deliver), "deliver_to": [], "share": share})
