"""Media's own storage: a SQLite file beside brindle's database
(``<brindle home>/media.db``), with its own tables created on first use.

Media never touches ``brindle/db.py``: Dev's schema and migrations stay Dev's.
The file is only created when something is written, so while Media is off
nothing appears on disk (``exists`` and ``read_setting`` don't create it).

Each part reads and writes its own tables through ``conn``; add a table here
with ``CREATE TABLE IF NOT EXISTS`` (and a column with a guarded ALTER) rather
than a schema version, so the parts can land in any order.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

from brindle.config import brindle_home

_BUSY_WAIT_S = 30.0     # seconds a statement waits for another connection's lock

SCHEMA = """
CREATE TABLE IF NOT EXISTS media_settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS media_sources (
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,                 -- github, rss, website, ...
    name TEXT NOT NULL,
    config_json TEXT NOT NULL DEFAULT '{}',   -- never a token: credentials live in the keystore
    visibility TEXT NOT NULL DEFAULT 'public',
    rule_json TEXT,                     -- rules.QuoteRule, with the owner's own words
    paused INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS media_source_items (
    id TEXT PRIMARY KEY,
    source_id TEXT NOT NULL REFERENCES media_sources(id) ON DELETE CASCADE,
    external_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    title TEXT NOT NULL,
    text TEXT NOT NULL,
    link TEXT,
    author TEXT,
    visibility TEXT NOT NULL,
    published_at TEXT,
    fetched_at TEXT NOT NULL,
    UNIQUE (source_id, external_id)
);
CREATE TABLE IF NOT EXISTS media_events (
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,                 -- rules.EventKind
    source_id TEXT,
    ref TEXT NOT NULL,                  -- a version, a branch, a date
    happened_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS media_accounts (
    id TEXT PRIMARY KEY,
    platform TEXT NOT NULL,
    handle TEXT NOT NULL,
    dry_run INTEGER NOT NULL DEFAULT 1,
    paused INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS media_voice (
    version INTEGER PRIMARY KEY,
    data_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS media_batches (
    id TEXT PRIMARY KEY,
    day TEXT NOT NULL UNIQUE,           -- one batch a day
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS media_drafts (
    id TEXT PRIMARY KEY,
    account_id TEXT NOT NULL REFERENCES media_accounts(id),
    platform TEXT NOT NULL,
    kind TEXT NOT NULL,
    text TEXT NOT NULL,
    source_item_ids_json TEXT NOT NULL DEFAULT '[]',
    stakes TEXT NOT NULL,
    state TEXT NOT NULL,
    revision INTEGER NOT NULL DEFAULT 1,
    content_hash TEXT NOT NULL,
    reasons_json TEXT NOT NULL DEFAULT '[]',
    target TEXT,
    batch_id TEXT REFERENCES media_batches(id),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS media_deliveries (
    id TEXT PRIMARY KEY,
    draft_id TEXT NOT NULL REFERENCES media_drafts(id),
    revision INTEGER NOT NULL,
    account_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    due_at TEXT NOT NULL,
    state TEXT NOT NULL,                -- queue.DeliveryState
    dry_run INTEGER NOT NULL DEFAULT 1,
    remote_id TEXT,
    sent_at TEXT,
    created_at TEXT NOT NULL,
    UNIQUE (draft_id, revision)
);
CREATE TABLE IF NOT EXISTS media_metrics (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id TEXT NOT NULL,
    delivery_id TEXT,
    name TEXT NOT NULL,                 -- impressions, likes, replies, clicks, ...
    value REAL,                         -- NULL: the platform doesn't report it
    collected_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS media_digests (
    week TEXT PRIMARY KEY,              -- the Monday that starts it, ISO date
    body_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);
"""


def media_db_path() -> Path:
    return brindle_home() / "media.db"


def _is_wal_format(path: Path) -> bool:
    """Whether the file's header says WAL mode (bytes 18 and 19 are 2)."""
    with open(path, "rb") as f:
        header = f.read(20)
    return len(header) == 20 and header[18] == 2 and header[19] == 2


def _read_only(path: Path) -> sqlite3.Connection:
    """A connection that reads ``path`` without creating or changing any file.

    A rollback-journal store opens read-only and creates nothing. A WAL-format
    store would get a -shm file from a read-only open, so when it has no -wal
    file (every committed change is then in the main file) it is read as
    immutable, which opens no sidecar. When a -wal file exists, a writer has
    the store open or left changes in it: those are read through it with a
    read-only open, which uses the sidecars already there.
    """
    uri = path.resolve().as_uri()
    if _is_wal_format(path) and not Path(f"{path}-wal").exists():
        return sqlite3.connect(uri + "?immutable=1", uri=True)
    return sqlite3.connect(uri + "?mode=ro", uri=True, timeout=_BUSY_WAIT_S)


class MediaStore:
    """Media's SQLite file. Opened, and its tables created, on first use."""

    def __init__(self, path: str | Path | None = None) -> None:
        self.path = Path(path) if path is not None else media_db_path()
        self._conn: sqlite3.Connection | None = None

    def exists(self) -> bool:
        """Whether anything was ever written. Doesn't create the file."""
        return self._conn is not None or self.path.exists()

    @property
    def conn(self) -> sqlite3.Connection:
        if self._conn is None:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(str(self.path), timeout=_BUSY_WAIT_S, isolation_level=None,
                                   check_same_thread=False)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys=ON")
            # The rollback journal, not WAL: a read-only reader (read_setting) then leaves no
            # -wal/-shm files beside a store Media no longer uses. A store first made in WAL mode
            # (the earliest skeleton) is switched back here, at its next write.
            conn.execute("PRAGMA journal_mode=DELETE")
            conn.executescript(SCHEMA)
            from brindle import private_file
            private_file.restrict_file(str(self.path))
            self._conn = conn
        return self._conn

    def read_setting(self, key: str) -> str | None:
        """A stored setting, or None. Never creates or changes anything on disk: an
        unopened store is read through a read-only connection, without setting up
        the schema, so a switched-off Media leaves its file as it was."""
        if self._conn is not None:
            conn = self._conn
        elif self.path.exists():
            conn = _read_only(self.path)
        else:
            return None
        try:
            row = conn.execute("SELECT value FROM media_settings WHERE key = ?", (key,)).fetchone()
        except sqlite3.OperationalError:     # no settings table yet: nothing was ever set
            return None
        finally:
            if conn is not self._conn:
                conn.close()
        return None if row is None else row[0]

    def write_setting(self, key: str, value: str) -> None:
        self.conn.execute(
            "INSERT INTO media_settings (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value", (key, value))

    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None
