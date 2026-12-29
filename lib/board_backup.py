"""Online SQLite backup without opening the board's migration path."""
from contextlib import closing
import os
from pathlib import Path
import sqlite3
import tempfile


def _reader(path: Path):
    return sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)


def check(path: Path) -> None:
    with closing(_reader(path)) as db:
        result = db.execute("PRAGMA integrity_check").fetchall()
        if result != [("ok",)]:
            raise ValueError(f"integrity check failed: {result[:3]}")
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not {"posts", "boards"} <= tables:
            raise ValueError(f"not a Jolly board: {path}")


def backup(source: Path, destination: Path) -> None:
    """Publish a verified snapshot atomically without replacing any existing file."""
    for suffix in ("", "-wal", "-shm", "-journal"):
        if os.path.lexists(str(destination) + suffix):
            raise FileExistsError(f"destination or SQLite sidecar exists: {destination}{suffix}")
    with tempfile.TemporaryDirectory(dir=destination.parent) as stage:
        path = Path(stage) / "board.db"
        with closing(_reader(source)) as live, closing(sqlite3.connect(path)) as copy:
            live.backup(copy)
            copy.execute("PRAGMA journal_mode=DELETE")
        check(path)
        path.chmod(0o600)
        os.link(path, destination)
