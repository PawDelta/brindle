"""Media's own storage: a SQLite file beside brindle's database
(``<brindle home>/media.db``), with its own tables created on first use.

Media never touches ``brindle/db.py``: Dev's schema and migrations stay Dev's.
The file is only created when something is written. The on/off switch is a
marker file beside it (``MediaStore.switched_on``), so while Media is off the
database is never opened and nothing on disk changes.

Each part reads and writes its own tables through ``conn``; add a table here
with ``CREATE TABLE IF NOT EXISTS`` (and a column with a guarded ALTER) rather
than a schema version, so the parts can land in any order.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from threading import RLock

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
    timezone TEXT,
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
    updated_at TEXT NOT NULL,
    warm INTEGER NOT NULL DEFAULT 0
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
    permalink TEXT,
    sent_at TEXT,
    text TEXT,
    pacing_json TEXT,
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
    created_at TEXT NOT NULL,
    delivered_at TEXT
);
"""


def media_db_path() -> Path:
    return brindle_home() / "media.db"


class MediaStore:
    """Media's SQLite file. Opened, and its tables created, on first use.

    The on/off switch is not in the database but in a marker file beside it
    (``media.db.on``): whether Media is on is a file's existence, so checking
    it never opens SQLite and a switched-off Media never touches its database,
    whatever journal mode or leftover -wal/-shm files that database has.
    """

    def __init__(self, path: str | Path | None = None) -> None:
        self.path = Path(path) if path is not None else media_db_path()
        self.switch_path = self.path.with_name(self.path.name + ".on")
        self._conn: sqlite3.Connection | None = None
        self.queue_lock = RLock()

    def switched_on(self) -> bool:
        """Whether the person turned Media on. Reads nothing but the marker's existence."""
        return self.switch_path.exists()

    def set_switch(self, on: bool) -> None:
        """Turn Media on (write the marker, whole, through a temporary file) or off
        (remove it). Never opens the database."""
        from brindle import private_file
        if on:
            self.switch_path.parent.mkdir(parents=True, exist_ok=True)
            private_file.write_text(self.switch_path, "on\n")
        else:
            self.switch_path.unlink(missing_ok=True)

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
            conn.executescript(SCHEMA)
            # Media's first schema already has these tables in existing stores.
            conn.execute("BEGIN IMMEDIATE")
            try:
                for table, columns in (
                    ("media_accounts", {"timezone": "TEXT"}),
                    ("media_drafts", {"warm": "INTEGER NOT NULL DEFAULT 0"}),
                    ("media_digests", {"delivered_at": "TEXT"}),
                    ("media_deliveries", {
                        "permalink": "TEXT", "text": "TEXT", "pacing_json": "TEXT",
                    }),
                ):
                    existing = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}
                    for name, definition in columns.items():
                        if name not in existing:
                            conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {definition}")
                conn.commit()
            except BaseException:
                conn.close()
                raise
            from brindle import private_file
            private_file.restrict_file(str(self.path))
            self._conn = conn
        return self._conn

    def read_setting(self, key: str) -> str | None:
        """A stored setting, or None. Opens (and sets up) the store: call it only
        while Media is on (``switched_on``)."""
        row = self.conn.execute("SELECT value FROM media_settings WHERE key = ?", (key,)).fetchone()
        return None if row is None else row["value"]

    def write_setting(self, key: str, value: str) -> None:
        self.conn.execute(
            "INSERT INTO media_settings (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value", (key, value))

    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None
