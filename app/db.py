"""SQLite persistence for the ADR re-recording order system.

One connection per thread (FastAPI runs sync endpoints in a thread pool), WAL
mode, and a process-wide write lock so multi-statement deliveries are serialised
and committed atomically.  Read endpoints never see a half-applied delivery.
"""
from __future__ import annotations

import os
import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

DB_PATH = os.environ.get(
    "ADUB_DB",
    str(Path(__file__).resolve().parent.parent / "data" / "adub.sqlite3"),
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS recordings (
    id          TEXT PRIMARY KEY,
    title       TEXT NOT NULL DEFAULT '',
    characters  TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS segments (
    id              TEXT PRIMARY KEY,
    recording_id    TEXT NOT NULL REFERENCES recordings(id),
    seq             INTEGER NOT NULL,
    character       TEXT NOT NULL,
    line            TEXT NOT NULL,
    current_take_id TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_segments_recording ON segments(recording_id, seq);

CREATE TABLE IF NOT EXISTS takes (
    id           TEXT PRIMARY KEY,
    recording_id TEXT NOT NULL REFERENCES recordings(id),
    segment_id   TEXT NOT NULL REFERENCES segments(id),
    label        TEXT NOT NULL DEFAULT '',
    is_clean     INTEGER NOT NULL DEFAULT 0,
    origin       TEXT NOT NULL DEFAULT 'original',   -- original | redub
    is_replaced  INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_takes_segment ON takes(segment_id);

CREATE TABLE IF NOT EXISTS bleeding (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    segment_id     TEXT NOT NULL REFERENCES segments(id),
    source_take_id TEXT NOT NULL REFERENCES takes(id),
    UNIQUE(segment_id, source_take_id)
);
-- 预览沿串音逐条核对时要按“旧声来源”查关系；没有这个索引会扫描整张表。
CREATE INDEX IF NOT EXISTS idx_bleeding_source ON bleeding(source_take_id);

CREATE TABLE IF NOT EXISTS orders (
    id                TEXT PRIMARY KEY,
    status            TEXT NOT NULL DEFAULT 'recording',  -- recording | delivered
    note              TEXT NOT NULL DEFAULT '',
    selected_take_ids TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS order_items (
    id                TEXT PRIMARY KEY,
    order_id          TEXT NOT NULL REFERENCES orders(id),
    segment_id        TEXT NOT NULL REFERENCES segments(id),
    character         TEXT NOT NULL,
    line              TEXT NOT NULL,
    target_take_ids   TEXT NOT NULL DEFAULT '',
    delivered_take_id TEXT,
    superseded        INTEGER NOT NULL DEFAULT 0   -- 交付时按当前状态已无须重录
);
CREATE INDEX IF NOT EXISTS idx_takes_clean ON takes(is_clean);
CREATE INDEX IF NOT EXISTS idx_items_order ON order_items(order_id);
"""

_local = threading.local()
_write_lock = threading.RLock()
_initialised = False
_init_lock = threading.Lock()


def _connection() -> sqlite3.Connection:
    conn = getattr(_local, "conn", None)
    if conn is None:
        Path(DB_PATH).parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(DB_PATH, isolation_level=None, timeout=30)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA busy_timeout = 30000")
        _local.conn = conn
    return conn


MIGRATIONS = [
    # (table, column, definition) — applied to databases created by older builds
    ("order_items", "superseded", "INTEGER NOT NULL DEFAULT 0"),
    ("orders", "selected_take_ids", "TEXT NOT NULL DEFAULT ''"),
    ("segments", "current_take_id", "TEXT"),
    ("takes", "is_replaced", "INTEGER NOT NULL DEFAULT 0"),
]


def _migrate(conn: sqlite3.Connection) -> None:
    for table, column, definition in MIGRATIONS:
        exists = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
        ).fetchone()
        if not exists:
            continue
        cols = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
        if column not in cols:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")


def init_db() -> None:
    global _initialised
    with _init_lock:
        if _initialised:
            return
        conn = _connection()
        conn.executescript(SCHEMA)
        _migrate(conn)
        _initialised = True


def connect() -> sqlite3.Connection:
    init_db()
    return _connection()


@contextmanager
def tx() -> Iterator[sqlite3.Connection]:
    """Serialised all-or-nothing write transaction."""
    conn = connect()
    with _write_lock:
        conn.execute("BEGIN IMMEDIATE")
        try:
            yield conn
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise


@contextmanager
def snapshot() -> Iterator[sqlite3.Connection]:
    """Read transaction pinned to one committed database snapshot.

    WAL mode allows this reader to coexist with a writer on another connection:
    a preview can keep reading its snapshot while a delivery commits on another
    thread.  Every read inside the block sees the same committed state, so the
    result never mixes pre- and post-delivery rows.  The next preview starts its
    own snapshot and sees the updated recordings.
    """
    conn = connect()
    conn.execute("BEGIN")
    try:
        yield conn
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise


def rows(sql: str, params: tuple = (), conn: sqlite3.Connection | None = None) -> list[sqlite3.Row]:
    return (conn or connect()).execute(sql, params).fetchall()


def one(sql: str, params: tuple = (), conn: sqlite3.Connection | None = None) -> sqlite3.Row | None:
    return (conn or connect()).execute(sql, params).fetchone()
