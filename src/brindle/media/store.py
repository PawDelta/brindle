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
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from threading import RLock
from uuid import uuid4

from brindle.config import brindle_home
from brindle.media.clock import Clock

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
    disconnected INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS media_voice (
    version INTEGER PRIMARY KEY,
    data_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);
-- BEGIN Review tables. These drafts are also used by the Inbox and queue.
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
    warm INTEGER NOT NULL DEFAULT 0,
    media_json TEXT NOT NULL DEFAULT '[]',
    title TEXT,
    privacy TEXT,
    plan_json TEXT,
    topic_kind TEXT,
    topic_suggestion_id TEXT,
    person_hash TEXT                     -- content_hash of the text the person last saved themselves
);
CREATE TABLE IF NOT EXISTS media_draft_omissions (
    id TEXT PRIMARY KEY,
    account_id TEXT NOT NULL REFERENCES media_accounts(id) ON DELETE CASCADE,
    source_item_id TEXT NOT NULL REFERENCES media_source_items(id) ON DELETE CASCADE,
    fetched_at TEXT NOT NULL,
    topic_suggestion_id TEXT,
    reason TEXT NOT NULL,
    day TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS media_draft_omissions_day ON media_draft_omissions (day);
-- END Review tables.
CREATE TABLE IF NOT EXISTS media_post_approvals (
    id TEXT PRIMARY KEY,
    draft_id TEXT NOT NULL,
    revision INTEGER NOT NULL,
    text_sha256 TEXT NOT NULL,
    released_rule_json TEXT               -- source and exact rule explicitly released for this approval
);
CREATE INDEX IF NOT EXISTS media_post_approvals_revision ON media_post_approvals (draft_id, revision);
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
    blocked_at TEXT,
    text TEXT,
    pacing_json TEXT,
    created_at TEXT NOT NULL,
    approved_at TEXT,                   -- when the person approved the draft (created_at is when it was queued)
    pending_json TEXT,                  -- adapter state while the network is still processing the post
    approval_id TEXT REFERENCES media_post_approvals(id),
    hosted_scope TEXT,
    hosted_payload TEXT,                -- frozen request, kept until the server confirms the handoff
    hosted_changed TEXT,                -- latest server receipt stamp applied to this delivery
    hosted_problem TEXT,                -- upload refusal or cancellation initiated by the server
    UNIQUE (draft_id, revision)
);
CREATE TABLE IF NOT EXISTS media_pauses (
    account_id TEXT PRIMARY KEY REFERENCES media_accounts(id) ON DELETE CASCADE,
    kind TEXT NOT NULL,                 -- sign-in (the platform stopped accepting it) or manual
    reason TEXT NOT NULL,
    paused_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS media_team (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    note TEXT NOT NULL DEFAULT '',
    role TEXT NOT NULL,                 -- Owner, Approver, Outreach, Viewer
    away TEXT,                          -- "Thu 17 – Fri 18", while they are away
    invite TEXT,                        -- the address of a pending invite: no mail is sent
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS media_coverage (
    launch_id TEXT PRIMARY KEY,         -- the source whose embargoed posts wait for an approver
    choice TEXT NOT NULL,               -- approver, phone or hold
    person_id TEXT REFERENCES media_team(id) ON DELETE SET NULL,
    saved_at TEXT NOT NULL
);

-- BEGIN Calendar and Drafts tables.
CREATE TABLE IF NOT EXISTS media_calendar_posts (
    id TEXT PRIMARY KEY,
    launch_id TEXT REFERENCES media_sources(id) ON DELETE SET NULL,
    revision INTEGER NOT NULL DEFAULT 1,
    day TEXT NOT NULL,
    text TEXT NOT NULL,
    link TEXT,
    opening INTEGER,
    details_json TEXT NOT NULL DEFAULT '{}',
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS media_calendar_slots (
    post_id TEXT NOT NULL REFERENCES media_calendar_posts(id) ON DELETE CASCADE,
    account_id TEXT NOT NULL REFERENCES media_accounts(id),
    requested_at TEXT,
    draft_id TEXT UNIQUE REFERENCES media_drafts(id),
    PRIMARY KEY (post_id, account_id)
);
-- END Calendar and Drafts tables.

-- BEGIN Outreach, Replies and Automation tables.
CREATE TABLE IF NOT EXISTS media_outreach_targets (
    id TEXT PRIMARY KEY,
    account_id TEXT NOT NULL REFERENCES media_accounts(id),
    external_id TEXT NOT NULL,
    handle TEXT NOT NULL,
    text TEXT NOT NULL,
    channels_json TEXT NOT NULL,         -- which tabs found the target
    details_json TEXT NOT NULL DEFAULT '{}',
    draft_id TEXT UNIQUE REFERENCES media_drafts(id),
    disposition TEXT,                    -- approved, skipped or sent
    resolved_at TEXT,
    discovered_at TEXT NOT NULL,
    UNIQUE (account_id, external_id)
);
CREATE TABLE IF NOT EXISTS media_outreach_searches (
    id TEXT PRIMARY KEY,
    text TEXT NOT NULL,
    platforms_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS media_automation_rules (
    id TEXT PRIMARY KEY,
    account_id TEXT NOT NULL REFERENCES media_accounts(id),
    state TEXT NOT NULL,
    rule_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS media_automation_offers (
    id TEXT PRIMARY KEY,
    account_id TEXT NOT NULL REFERENCES media_accounts(id),
    offer_json TEXT NOT NULL,
    decision TEXT,
    decided_at TEXT
);
-- END Outreach, Replies and Automation tables.

-- BEGIN Launch and Results tables.
CREATE TABLE IF NOT EXISTS media_launch_checks (
    source_id TEXT PRIMARY KEY REFERENCES media_sources(id) ON DELETE CASCADE,
    checked_at TEXT NOT NULL,
    next_check_at TEXT,
    released_rule_json TEXT
);
CREATE TABLE IF NOT EXISTS media_metrics (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id TEXT NOT NULL,
    delivery_id TEXT,
    name TEXT NOT NULL,                 -- impressions, likes, replies, clicks, ...
    value REAL,                         -- NULL: the platform doesn't report it
    collected_at TEXT NOT NULL,
    first_24h INTEGER NOT NULL DEFAULT 0 -- provider explicitly measured the first 24 hours
);
CREATE TABLE IF NOT EXISTS media_digests (
    week TEXT PRIMARY KEY,              -- the Monday that starts it, ISO date
    body_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    delivered_at TEXT
);
CREATE TABLE IF NOT EXISTS media_digest_state (
    week TEXT PRIMARY KEY REFERENCES media_digests(week) ON DELETE CASCADE,
    read_at TEXT,
    decision TEXT
);
-- Launches the person makes (made_launches): a name, a day, a few lines, and how their posts wait.
CREATE TABLE IF NOT EXISTS media_launches (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    launch_at TEXT NOT NULL,            -- ISO time with its offset
    about TEXT NOT NULL DEFAULT '',
    page_url TEXT,                      -- the page that has to be live, when the hold waits for one
    hold TEXT NOT NULL,                 -- page, time or none
    hold_until TEXT,                    -- for a time hold
    page_live_at TEXT,                  -- when the page was seen live, or the person said so
    page_checked_at TEXT,
    networks_json TEXT NOT NULL DEFAULT '[]',
    state TEXT NOT NULL,                -- running or ended
    ended_at TEXT,
    origin TEXT NOT NULL,               -- made, offer or sentence
    revision INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS media_launch_posts (
    post_id TEXT PRIMARY KEY REFERENCES media_calendar_posts(id) ON DELETE CASCADE,
    launch_id TEXT NOT NULL REFERENCES media_launches(id) ON DELETE CASCADE,
    phase TEXT NOT NULL,                -- before, day or after
    planned_at TEXT NOT NULL,           -- when Media planned it, for a post with no account to send from yet
    approved_at TEXT,                   -- the person approved it; it goes out once the hold lets it
    released_at TEXT,                   -- the hold let it go (or the person sent it early)
    flags_json TEXT NOT NULL DEFAULT '[]'  -- lines a date move made wrong
);
CREATE TABLE IF NOT EXISTS media_launch_offers (
    item_id TEXT PRIMARY KEY REFERENCES media_source_items(id) ON DELETE CASCADE,
    decision TEXT NOT NULL,             -- setup or dismissed
    launch_id TEXT REFERENCES media_launches(id) ON DELETE SET NULL,
    decided_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS media_model_actions (
    id TEXT PRIMARY KEY,
    action TEXT NOT NULL,               -- metering.ACTIONS
    subject TEXT NOT NULL DEFAULT '',
    at TEXT NOT NULL
);
-- END Launch and Results tables.

-- BEGIN Growth tables.
CREATE TABLE IF NOT EXISTS media_topics (
    team_id TEXT NOT NULL,
    id TEXT NOT NULL,
    canonical_key TEXT NOT NULL,
    title TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('trending', 'evergreen')),
    tags_json TEXT NOT NULL,
    first_seen_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL,
    expires_at TEXT,
    PRIMARY KEY (team_id, id),
    UNIQUE (team_id, canonical_key)
);
CREATE TABLE IF NOT EXISTS media_topic_signals (
    team_id TEXT NOT NULL,
    topic_id TEXT NOT NULL,
    source TEXT NOT NULL,
    external_id TEXT NOT NULL,
    title TEXT NOT NULL,
    url TEXT,
    source_item_id TEXT REFERENCES media_source_items(id) ON DELETE CASCADE,
    published_at TEXT,
    fetched_at TEXT NOT NULL,
    expires_at TEXT,
    PRIMARY KEY (team_id, source, external_id),
    FOREIGN KEY (team_id, topic_id) REFERENCES media_topics(team_id, id) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS media_topic_signal_days (
    team_id TEXT NOT NULL,
    day TEXT NOT NULL,
    source TEXT NOT NULL,
    external_id TEXT NOT NULL,
    PRIMARY KEY (team_id, day, source, external_id),
    FOREIGN KEY (team_id, source, external_id)
        REFERENCES media_topic_signals(team_id, source, external_id) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS media_topic_suggestions (
    team_id TEXT NOT NULL,
    id TEXT NOT NULL,
    topic_id TEXT NOT NULL,
    batch_id TEXT NOT NULL,
    position INTEGER NOT NULL,
    choices_json TEXT NOT NULL,
    relevance REAL NOT NULL,
    score REAL NOT NULL,
    reason TEXT NOT NULL,
    suggested_at TEXT NOT NULL,
    shown_at TEXT,
    decision TEXT CHECK (decision IN ('accepted', 'dismissed')),
    decided_at TEXT,
    PRIMARY KEY (team_id, id),
    UNIQUE (team_id, batch_id, position),
    FOREIGN KEY (team_id, topic_id) REFERENCES media_topics(team_id, id) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS media_learning_choices (
    delivery_id TEXT PRIMARY KEY REFERENCES media_deliveries(id) ON DELETE CASCADE,
    team_id TEXT NOT NULL,
    suggestion_id TEXT,
    choices_json TEXT NOT NULL,
    FOREIGN KEY (team_id, suggestion_id) REFERENCES media_topic_suggestions(team_id, id)
);
CREATE TABLE IF NOT EXISTS media_learning_rewards (
    delivery_id TEXT PRIMARY KEY REFERENCES media_learning_choices(delivery_id) ON DELETE CASCADE,
    status TEXT NOT NULL CHECK (status IN ('pending', 'observed', 'missing')),
    measured_at TEXT,
    impressions INTEGER,
    baseline_impressions REAL,
    visibility_ratio REAL,
    engagement_rate REAL
);
CREATE TABLE IF NOT EXISTS media_learning_arms (
    team_id TEXT NOT NULL,
    feature TEXT NOT NULL,
    bucket TEXT NOT NULL,
    wins INTEGER NOT NULL,
    losses INTEGER NOT NULL,
    PRIMARY KEY (team_id, feature, bucket)
);
-- BEGIN Email tables. A connection to the customer's own email tool: its key lives in the keystore, and no
-- subscriber is ever stored here.
CREATE TABLE IF NOT EXISTS media_email_accounts (
    id TEXT PRIMARY KEY,
    provider TEXT NOT NULL,              -- providers.REGISTRY key
    connected INTEGER NOT NULL DEFAULT 1, -- 0 once the person disconnects it: the key is gone, its emails stay
    dry_run INTEGER NOT NULL DEFAULT 1,
    paused INTEGER NOT NULL DEFAULT 0,
    audience_id TEXT,                    -- the audience emails go to unless a draft says otherwise
    audience_name TEXT,
    sender_name TEXT NOT NULL DEFAULT '',
    sender_email TEXT NOT NULL DEFAULT '',
    reply_to TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS media_email_drafts (
    id TEXT PRIMARY KEY,
    account_id TEXT NOT NULL REFERENCES media_email_accounts(id),
    subject TEXT NOT NULL,
    preview_text TEXT NOT NULL DEFAULT '',
    blocks_json TEXT NOT NULL,
    source_item_ids_json TEXT NOT NULL DEFAULT '[]',
    state TEXT NOT NULL,                 -- types.DraftState
    revision INTEGER NOT NULL DEFAULT 1,
    content_hash TEXT NOT NULL,
    reasons_json TEXT NOT NULL DEFAULT '[]',
    audience_id TEXT,
    audience_name TEXT,
    segment_id TEXT,
    segment_name TEXT,
    plan_json TEXT,                      -- {"at": when the person chose it to go}
    campaign_json TEXT,                  -- providers.base.CampaignRef, once the tool holds a campaign
    delivery_state TEXT,                 -- sending, previewed, scheduled, sent
    delivery_note TEXT,                  -- a plain sentence about how the last try went
    attempt TEXT,                        -- who owns the current approval; every write of that approval checks it
    due_at TEXT,
    sent_at TEXT,
    stats_json TEXT,
    stats_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    person_hash TEXT,                    -- content_hash of the email the person last saved themselves
    post_id TEXT,
    story_id TEXT,
    post_context_json TEXT
);
-- END Email tables.
CREATE INDEX IF NOT EXISTS media_topic_suggestions_by_time ON media_topic_suggestions(team_id, suggested_at);
CREATE INDEX IF NOT EXISTS media_learning_choices_by_team ON media_learning_choices(team_id);
CREATE INDEX IF NOT EXISTS media_metrics_by_delivery ON media_metrics(delivery_id, account_id, name);
-- END Growth tables.
"""


def media_db_path() -> Path:
    return brindle_home() / "media.db"


class MediaStore:
    """Media's SQLite file. Opened, and its tables created, on first use.

    The on/off switch is not in the database but in a marker file beside it
    (``media.db.on``). It defaults to on for staff without a marker, so checking
    it never opens SQLite and a switched-off Media never touches its database,
    whatever journal mode or leftover -wal/-shm files that database has.
    """

    def __init__(self, path: str | Path | None = None) -> None:
        self.path = Path(path) if path is not None else media_db_path()
        self.switch_path = self.path.with_name(self.path.name + ".on")
        self._conn: sqlite3.Connection | None = None
        self.queue_lock = RLock()
        self.withdrawn: list | None = None      # hosted.withdrawal_transaction's list while one is open

    def switched_on(self) -> bool:
        """Whether the signed-in staff account has Media on."""
        from brindle.media import settings

        return (self.switch_allows_media() and not settings.server_session_path().exists()
                and settings.has_confirmed_staff())

    def switch_allows_media(self) -> bool:
        """Read the local preference, which defaults to on with no marker."""
        try:
            return self.switch_path.read_bytes().strip() == b"on"
        except FileNotFoundError:
            return True
        except OSError:
            return False

    def set_switch(self, on: bool) -> None:
        """Write the local preference atomically. Never opens the database."""
        from brindle import private_file

        self.switch_path.parent.mkdir(parents=True, exist_ok=True)
        private_file.write_text(self.switch_path, "on\n" if on else "off\n")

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
                    ("media_accounts", {"timezone": "TEXT", "disconnected": "INTEGER NOT NULL DEFAULT 0"}),
                    ("media_metrics", {"first_24h": "INTEGER NOT NULL DEFAULT 0"}),
                    ("media_drafts", {
                        "warm": "INTEGER NOT NULL DEFAULT 0", "media_json": "TEXT NOT NULL DEFAULT '[]'",
                        "title": "TEXT", "privacy": "TEXT", "plan_json": "TEXT",
                        "topic_kind": "TEXT", "topic_suggestion_id": "TEXT", "person_hash": "TEXT",
                    }),
                    ("media_email_drafts", {
                        "person_hash": "TEXT", "post_id": "TEXT", "story_id": "TEXT", "post_context_json": "TEXT",
                    }),
                    ("media_digests", {"delivered_at": "TEXT"}),
                    ("media_post_approvals", {"released_rule_json": "TEXT"}),
                    ("media_launch_checks", {"released_rule_json": "TEXT"}),
                    ("media_calendar_posts", {"details_json": "TEXT NOT NULL DEFAULT '{}'",
                                              "launch_id": "TEXT REFERENCES media_sources(id) ON DELETE SET NULL"}),
                    ("media_deliveries", {
                        "permalink": "TEXT", "text": "TEXT", "pacing_json": "TEXT", "approved_at": "TEXT",
                        "pending_json": "TEXT", "blocked_at": "TEXT",
                        "approval_id": "TEXT REFERENCES media_post_approvals(id)",
                        "hosted_scope": "TEXT", "hosted_payload": "TEXT", "hosted_changed": "TEXT",
                        "hosted_problem": "TEXT",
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

    # BEGIN Review methods.
    def review_data(self, clock: Clock) -> dict:
        from brindle.media.review import review_data

        return review_data(self, clock)

    def review_decide(self, draft_id: str, body: dict, clock: Clock) -> dict:
        from brindle.media.review import decide

        return decide(self, draft_id, body, clock)
    # END Review methods.

    # BEGIN Calendar and Drafts methods.
    def calendar_data(self, clock: Clock) -> dict:
        from brindle.media import calendar

        return calendar.read(self, clock)

    def calendar_save_draft(self, post_id: str | None, body: dict, clock: Clock) -> dict:
        from brindle.media import calendar

        return calendar.save(self, post_id, body, clock)

    def calendar_delete_draft(self, post_id: str, revision: object, clock: Clock | None = None) -> dict:
        from brindle.media import calendar

        return calendar.delete(self, post_id, revision, clock)
    # END Calendar and Drafts methods.

    @contextmanager
    def transaction(self, *, write: bool = True) -> Iterator[sqlite3.Connection]:
        with self.queue_lock:
            conn = self.conn
            if conn.in_transaction:
                # Inside a caller's transaction (a launch moving its posts): a savepoint, so the whole change commits
                # or rolls back together with the caller's.
                name = f"nested_{uuid4().hex}"
                conn.execute(f"SAVEPOINT {name}")
                try:
                    yield conn
                    conn.execute(f"RELEASE {name}")
                except BaseException:
                    conn.execute(f"ROLLBACK TO {name}")
                    conn.execute(f"RELEASE {name}")
                    raise
                return
            conn.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            try:
                yield conn
                conn.commit()
            except BaseException:
                conn.rollback()
                raise

    # BEGIN Outreach, Replies and Automation methods.
    def outreach_data(self, clock: Clock) -> dict:
        from brindle.media import outreach

        return outreach.outreach_data(self, clock)

    def outreach_decide(self, target_id: str, body: dict, clock: Clock) -> dict:
        from brindle.media import outreach

        return outreach.outreach_decide(self, target_id, body, clock)

    def automation_data(self, clock: Clock) -> dict:
        from brindle.media import outreach

        return outreach.automation_data(self)

    def automation_set_rule(self, rule_id: str, body: dict, clock: Clock) -> dict:
        from brindle.media import outreach

        return outreach.automation_set_rule(self, rule_id, body)

    def automation_decide_offer(self, offer_id: str, body: dict, clock: Clock) -> dict:
        from brindle.media import outreach

        return outreach.automation_decide_offer(self, offer_id, body, clock)
    # END Outreach, Replies and Automation methods.

    # BEGIN Launch and Results methods.
    def launch_data(self, clock: Clock) -> dict:
        from brindle.media import launches
        return launches.list_launches(self, clock)

    def launch_check(self, source_id: str, clock: Clock) -> dict:
        from brindle.media import launches
        return launches.update(self, source_id, clock)

    def launch_release(self, source_id: str, clock: Clock) -> dict:
        from brindle.media import launches
        return launches.update(self, source_id, clock, release=True)

    def results_data(self, week: str | None, clock: Clock, *, delivery_id: str | None = None) -> dict:
        from brindle.media import results
        return results.read(self, week, clock, delivery_id=delivery_id)

    def results_reconcile(self, delivery_id: str, body: dict, clock: Clock) -> dict:
        from brindle.media import results
        return results.reconcile(self, delivery_id, body, clock)

    def results_save_digest_state(self, week: str, body: dict, clock: Clock) -> dict:
        from brindle.media import results
        return results.save_digest_state(self, week, body, clock)
    # END Launch and Results methods.

    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None
