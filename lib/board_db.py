"""SQLite setup, schema and migrations for the board."""
from __future__ import annotations

import fcntl
import hashlib
import sqlite3
from collections.abc import Callable
from pathlib import Path

from lazy import lazy
apns = lazy("apns")
attention = lazy("attention")
mix_ci = lazy("mix_ci")
net_resume = lazy("net_resume")
watchdog = lazy("watchdog")
import work_record

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS boards (
    name        TEXT PRIMARY KEY,
    title       TEXT NOT NULL DEFAULT '',
    description TEXT NOT NULL DEFAULT '',
    created_by  TEXT NOT NULL DEFAULT '',
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL DEFAULT '',
    archived    INTEGER NOT NULL DEFAULT 0,
    moved_to    TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS posts (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    uid        TEXT,
    thread_id  INTEGER,
    thread_uid TEXT,
    parent_id  INTEGER REFERENCES posts(id),
    parent_uid TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL DEFAULT '',
    channel    TEXT NOT NULL DEFAULT 'agent-ops',
    author     TEXT NOT NULL,
    to_agent   TEXT NOT NULL DEFAULT '',
    project    TEXT NOT NULL DEFAULT '',
    host       TEXT NOT NULL DEFAULT '',
    session_id TEXT NOT NULL DEFAULT '',
    tags       TEXT NOT NULL DEFAULT '',
    title      TEXT NOT NULL DEFAULT '',
    body       TEXT NOT NULL,
    status     TEXT NOT NULL DEFAULT 'open',
    arrived    INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS presence (
    handle     TEXT PRIMARY KEY,
    tool       TEXT NOT NULL DEFAULT 'agent',
    project    TEXT NOT NULL DEFAULT '',
    board      TEXT NOT NULL DEFAULT '',
    working_on TEXT NOT NULL DEFAULT '',
    state      TEXT NOT NULL DEFAULT 'active',
    pid        INTEGER,
    session_id TEXT NOT NULL DEFAULT '',
    host       TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS read_cursors (
    handle       TEXT PRIMARY KEY,
    last_seen_id INTEGER NOT NULL DEFAULT 0,
    updated_at   TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS attachments (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    post_id    INTEGER NOT NULL REFERENCES posts(id) ON DELETE CASCADE,
    slug       TEXT NOT NULL,
    label      TEXT NOT NULL DEFAULT '',
    rel_path   TEXT NOT NULL,
    abs_path   TEXT NOT NULL,
    kind       TEXT NOT NULL DEFAULT 'file',
    size_bytes INTEGER NOT NULL DEFAULT 0,
    file_count INTEGER NOT NULL DEFAULT 1,
    files_json TEXT NOT NULL DEFAULT '[]',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS subscriptions (
    session_id TEXT NOT NULL,
    board      TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (session_id, board)
);

CREATE TABLE IF NOT EXISTS departures (
    session_id TEXT NOT NULL,
    place      TEXT NOT NULL,
    left_at    TEXT NOT NULL,
    PRIMARY KEY (session_id, place)
);

CREATE TABLE IF NOT EXISTS names (
    old TEXT PRIMARY KEY COLLATE NOCASE,
    new TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS moved (
    session_id TEXT PRIMARY KEY,
    host       TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS settings (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    at    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS orders (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    uid          TEXT,
    post_id      INTEGER,
    title        TEXT NOT NULL,
    ben_words    TEXT NOT NULL DEFAULT '',
    deliverable  TEXT NOT NULL DEFAULT '',
    verify_cmd   TEXT NOT NULL DEFAULT '',
    status       TEXT NOT NULL DEFAULT 'open',
    worker       TEXT NOT NULL DEFAULT '',
    worker_tool  TEXT NOT NULL DEFAULT '',
    worker_session_id TEXT NOT NULL DEFAULT '',
    worktree     TEXT NOT NULL DEFAULT '',
    host         TEXT NOT NULL DEFAULT '',
    room         TEXT NOT NULL DEFAULT '',
    note         TEXT NOT NULL DEFAULT '',
    after_ids    TEXT NOT NULL DEFAULT '',
    migrate_to   TEXT NOT NULL DEFAULT '',
    priority     TEXT NOT NULL DEFAULT 'normal',
    ben_moved    TEXT NOT NULL DEFAULT '',
    live_fault   TEXT NOT NULL DEFAULT '',
    eta_at           TEXT NOT NULL DEFAULT '',
    started_at       TEXT NOT NULL DEFAULT '',
    delivery_post_id INTEGER,
    created_at       TEXT NOT NULL,
    updated_at   TEXT NOT NULL,
    delivered_at TEXT NOT NULL DEFAULT '',
    closed_by    TEXT NOT NULL DEFAULT ''
);

-- This computer's running orders whose worker the last look did not find. A second look decides.
CREATE TABLE IF NOT EXISTS missing_workers (
    order_id  INTEGER PRIMARY KEY,
    worker    TEXT NOT NULL,
    since     REAL NOT NULL
);

-- When each worker last had a running order, kept however that order left it, so the reaper never ends its agent too soon.
CREATE TABLE IF NOT EXISTS worker_last_ran (
    worker    TEXT PRIMARY KEY,
    at        REAL NOT NULL
);

CREATE TRIGGER IF NOT EXISTS orders_left_worker AFTER UPDATE OF status, worker ON orders
WHEN old.status = 'running' AND old.worker != '' AND (new.status != 'running' OR new.worker != old.worker) BEGIN
    INSERT OR REPLACE INTO worker_last_ran(worker, at) VALUES (old.worker, CAST(strftime('%s', 'now') AS REAL));
END;

-- Ben is writing to an agent: one row for each open page whose field holds a draft, and one with an empty page for his last sent message.
CREATE TABLE IF NOT EXISTS ben_writing (
    worker    TEXT NOT NULL,
    page      TEXT NOT NULL,
    at        REAL NOT NULL,
    PRIMARY KEY (worker, page)
);

DROP TABLE IF EXISTS active_metrics;

CREATE TABLE IF NOT EXISTS host_state (
    host         TEXT PRIMARY KEY,
    payload_json TEXT NOT NULL,
    updated_at   TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS remote_actions (
    uid          TEXT PRIMARY KEY,
    target_host  TEXT NOT NULL,
    kind         TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    created_at   TEXT NOT NULL,
    done_at      TEXT,
    result_json  TEXT
);

CREATE TABLE IF NOT EXISTS external_replies (
    external_id  TEXT PRIMARY KEY,
    post_id      INTEGER NOT NULL REFERENCES posts(id) ON DELETE CASCADE,
    source       TEXT NOT NULL DEFAULT '',
    created_at   TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS mix_feedback_routes (
    post_id        INTEGER PRIMARY KEY,
    slug           TEXT NOT NULL,
    target_worker  TEXT NOT NULL DEFAULT '',
    action         TEXT NOT NULL DEFAULT '',
    order_id       INTEGER,
    created_at     TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS local_share_state (
    slug         TEXT PRIMARY KEY,
    status       TEXT NOT NULL,
    updated_at   TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_posts_thread ON posts(thread_id, id);
CREATE INDEX IF NOT EXISTS idx_posts_channel ON posts(channel, id DESC);
CREATE INDEX IF NOT EXISTS idx_posts_to ON posts(to_agent, id DESC);
CREATE INDEX IF NOT EXISTS idx_posts_status ON posts(status, id DESC);
CREATE INDEX IF NOT EXISTS idx_attachments_post ON attachments(post_id);
CREATE INDEX IF NOT EXISTS idx_orders_status ON orders(status, id DESC);
CREATE INDEX IF NOT EXISTS idx_remote_actions_pending ON remote_actions(target_host, done_at);

CREATE VIRTUAL TABLE IF NOT EXISTS posts_fts USING fts5(
    title,
    body,
    channel,
    author,
    to_agent,
    tags,
    project,
    content='posts',
    content_rowid='id',
    tokenize='porter unicode61 remove_diacritics 2'
);

CREATE TRIGGER IF NOT EXISTS posts_ai AFTER INSERT ON posts BEGIN
    INSERT INTO posts_fts(rowid, title, body, channel, author, to_agent, tags, project)
    VALUES (new.id, new.title, new.body, new.channel, new.author, new.to_agent, new.tags, new.project);
END;

CREATE TRIGGER IF NOT EXISTS posts_ad AFTER DELETE ON posts BEGIN
    INSERT INTO posts_fts(posts_fts, rowid, title, body, channel, author, to_agent, tags, project)
    VALUES ('delete', old.id, old.title, old.body, old.channel, old.author, old.to_agent, old.tags, old.project);
END;

CREATE TRIGGER IF NOT EXISTS posts_au AFTER UPDATE ON posts BEGIN
    INSERT INTO posts_fts(posts_fts, rowid, title, body, channel, author, to_agent, tags, project)
    VALUES ('delete', old.id, old.title, old.body, old.channel, old.author, old.to_agent, old.tags, old.project);
    INSERT INTO posts_fts(rowid, title, body, channel, author, to_agent, tags, project)
    VALUES (new.id, new.title, new.body, new.channel, new.author, new.to_agent, new.tags, new.project);
END;
"""

def migrate_schema(conn: sqlite3.Connection, local_host: Callable[[], str]) -> None:
    pcols = {r[1] for r in conn.execute("PRAGMA table_info(posts)")}
    bcols = {r[1] for r in conn.execute("PRAGMA table_info(boards)")}
    for col, ddl in (
        ("uid", "ALTER TABLE posts ADD COLUMN uid TEXT"),
        ("thread_uid", "ALTER TABLE posts ADD COLUMN thread_uid TEXT"),
        ("parent_uid", "ALTER TABLE posts ADD COLUMN parent_uid TEXT"),
        ("updated_at", "ALTER TABLE posts ADD COLUMN updated_at TEXT NOT NULL DEFAULT ''"),
        ("arrived", "ALTER TABLE posts ADD COLUMN arrived INTEGER NOT NULL DEFAULT 0"),
    ):
        if col not in pcols:
            conn.execute(ddl)
    if "arrived" not in pcols:
        conn.execute("UPDATE posts SET arrived = id")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_posts_arrived ON posts(arrived)")
    if "updated_at" not in bcols:
        conn.execute("ALTER TABLE boards ADD COLUMN updated_at TEXT NOT NULL DEFAULT ''")
    if "moved_to" not in bcols:
        conn.execute("ALTER TABLE boards ADD COLUMN moved_to TEXT NOT NULL DEFAULT ''")
    ocols = {r[1] for r in conn.execute("PRAGMA table_info(orders)")}
    if ocols:
        if "note" not in ocols:
            conn.execute("ALTER TABLE orders ADD COLUMN note TEXT NOT NULL DEFAULT ''")
        if "after_ids" not in ocols:
            conn.execute("ALTER TABLE orders ADD COLUMN after_ids TEXT NOT NULL DEFAULT ''")
        if "uid" not in ocols:
            conn.execute("ALTER TABLE orders ADD COLUMN uid TEXT")
        if "host" not in ocols:
            conn.execute("ALTER TABLE orders ADD COLUMN host TEXT NOT NULL DEFAULT ''")
        if "migrate_to" not in ocols:
            conn.execute("ALTER TABLE orders ADD COLUMN migrate_to TEXT NOT NULL DEFAULT ''")
        if "priority" not in ocols:
            conn.execute("ALTER TABLE orders ADD COLUMN priority TEXT NOT NULL DEFAULT 'normal'")
        if "ben_moved" not in ocols:
            conn.execute("ALTER TABLE orders ADD COLUMN ben_moved TEXT NOT NULL DEFAULT ''")
        if "live_fault" not in ocols:
            conn.execute("ALTER TABLE orders ADD COLUMN live_fault TEXT NOT NULL DEFAULT ''")
        if "eta_at" not in ocols:
            conn.execute("ALTER TABLE orders ADD COLUMN eta_at TEXT NOT NULL DEFAULT ''")
        if "started_at" not in ocols:
            conn.execute("ALTER TABLE orders ADD COLUMN started_at TEXT NOT NULL DEFAULT ''")
            conn.execute(
                "UPDATE orders SET started_at = COALESCE(NULLIF(updated_at, ''), created_at) "
                "WHERE status = 'running' AND started_at = ''"
            )
        if "delivery_post_id" not in ocols:
            conn.execute("ALTER TABLE orders ADD COLUMN delivery_post_id INTEGER")
        if "worker_tool" not in ocols:
            conn.execute("ALTER TABLE orders ADD COLUMN worker_tool TEXT NOT NULL DEFAULT ''")
        if "worker_session_id" not in ocols:
            conn.execute("ALTER TABLE orders ADD COLUMN worker_session_id TEXT NOT NULL DEFAULT ''")
        if "closed_by" not in ocols:
            conn.execute("ALTER TABLE orders ADD COLUMN closed_by TEXT NOT NULL DEFAULT ''")
        conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_orders_uid ON orders(uid)")
        missing_orders = conn.execute("SELECT id, host FROM orders WHERE uid IS NULL OR uid = ''").fetchall()
        for r in missing_orders:
            h = r[1] or local_host()
            conn.execute(
                "UPDATE orders SET uid = ?, host = COALESCE(NULLIF(host, ''), ?) WHERE id = ?",
                (f"{h}-{r[0]}", h, r[0]),
            )
    conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_posts_uid ON posts(uid)")
    missing = conn.execute("SELECT id, host, created_at FROM posts WHERE uid IS NULL OR uid = ''").fetchall()
    for r in missing:
        h = r[1] or local_host()
        conn.execute(
            "UPDATE posts SET uid = ?, updated_at = COALESCE(NULLIF(updated_at,''), ?) WHERE id = ?",
            (f"{h}-{r[0]}", r[2], r[0]),
        )
    if missing:
        conn.execute("UPDATE posts SET thread_uid = (SELECT p2.uid FROM posts p2 WHERE p2.id = posts.thread_id) WHERE thread_uid IS NULL AND thread_id IS NOT NULL")
        conn.execute("UPDATE posts SET parent_uid = (SELECT p2.uid FROM posts p2 WHERE p2.id = posts.parent_id) WHERE parent_uid IS NULL AND parent_id IS NOT NULL")
    conn.execute("UPDATE boards SET updated_at = created_at WHERE updated_at = ''")
    mix_ci.ensure_ci_schema(conn)
    watchdog.ensure_watchdog_schema(conn)
    net_resume.ensure_net_resume_schema(conn)
    attention.ensure_attention_schema(conn)
    apns.ensure_apns_schema(conn)
    conn.executescript(work_record.SCHEMA_SQL)
    work_record.begin(conn, local_host())


SCHEMA_FILES = ("board_db.py", "mix_ci.py", "watchdog.py", "net_resume.py", "attention.py", "apns.py", "work_record.py")


def schema_stamp() -> int:
    """A number for the code that sets the tables up: the database keeps it (user_version), and a start that finds the same number skips the set-up."""
    here = Path(__file__).resolve().parent
    h = hashlib.sha1()
    for name in SCHEMA_FILES:
        h.update((here / name).read_bytes())
    return int.from_bytes(h.digest()[:3], "big") + 1


def connect(
    path: Path, *, local_host: Callable[[], str], has_mention: Callable[[str, str], int],
    readonly: bool = False,
) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    needed = {"boards", "posts", "presence", "read_cursors", "attachments", "subscriptions", "departures", "names", "moved", "settings", "orders", "missing_workers", "worker_last_ran", "ben_writing", "host_state", "remote_actions", "external_replies", "mix_feedback_routes", "local_share_state", "ci_projects", "ci_runs", "ci_stage_results", "ci_mix_sentinels", "ci_fixer_slots", "watchdog_runs", "worker_net_resumes", "worker_net_resume_events", "attention_items", "read_watermarks", "read_items", "push_devices", "push_deliveries"} | work_record.TABLES
    if readonly:
        if not path.exists():
            connect(path, local_host=local_host, has_mention=has_mention).close()
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5.0)
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        pcols = {r[1] for r in conn.execute("PRAGMA table_info(posts)")} if "posts" in tables else set()
        bcols = {r[1] for r in conn.execute("PRAGMA table_info(boards)")} if "boards" in tables else set()
        ocols = {r[1] for r in conn.execute("PRAGMA table_info(orders)")} if "orders" in tables else set()
        if not needed.issubset(tables) or not {"uid", "arrived"} <= pcols or "moved_to" not in bcols or not {"note", "after_ids", "uid", "host", "migrate_to", "priority", "ben_moved", "live_fault", "eta_at", "started_at", "delivery_post_id"} <= ocols:
            conn.close()
            connect(path, local_host=local_host, has_mention=has_mention).close()
            conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5.0)
        conn.execute("PRAGMA query_only=ON")
    else:
        lock_path = path.with_name(path.name + ".init.lock")
        conn = sqlite3.connect(path, timeout=10.0)
        conn.execute("PRAGMA busy_timeout=10000")
        stamp = schema_stamp()
        if conn.execute("PRAGMA user_version").fetchone()[0] == stamp:
            # Already set up by this very code: no lock, no schema script, no writes, and the modules that hold the migrations stay unloaded.
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("PRAGMA busy_timeout=10000")
            conn.row_factory = sqlite3.Row
            conn.create_function("has_mention", 2, has_mention)
            work_record.write_as(conn, local_host())
            return conn
        with open(lock_path, "w") as lf:
            fcntl.flock(lf, fcntl.LOCK_EX)
            try:
                mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
                if str(mode).lower() != "wal":
                    conn.execute("PRAGMA journal_mode=WAL")
                conn.execute("PRAGMA synchronous=NORMAL")
                conn.execute("PRAGMA foreign_keys=ON")
                conn.executescript(SCHEMA_SQL)
                migrate_schema(conn, local_host)
                conn.commit()
                conn.execute(f"PRAGMA user_version={stamp}")
            finally:
                fcntl.flock(lf, fcntl.LOCK_UN)
    conn.execute("PRAGMA busy_timeout=10000")
    conn.row_factory = sqlite3.Row
    conn.create_function("has_mention", 2, has_mention)
    if not readonly:
        work_record.write_as(conn, local_host())
    return conn
