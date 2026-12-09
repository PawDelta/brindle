"""The device cache of Team chat (docs/design/team-chat/spec.md, sections 5.1, 5.4 and 5.15).

This module alone names the cache tables (``chat_convs``, ``chat_messages``,
``chat_person``, ``chat_files``; c1's ``chat_fts``), as ``knowledge.py`` and
``kb.py`` alone write theirs. Card f3 builds it.

Built for Phase 0's thin slice (scripts/team_chat_e2e.py), and listed in
decisions.md: ``device_id``, ``ensure``, ``conv_row``, ``note_head``,
``apply_events`` and ``messages``. Until f3 adds the tables to ``SCHEMA`` in
``db.py`` (section 3.1: under ``-- team chat: f3``), ``ensure`` creates them;
nothing calls it but the chat link, and nothing starts the chat link but the
slice's driver.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

from brindle.chat_stub import NotBuilt
from brindle.db import DB

# f3 moves these into db.SCHEMA under `-- team chat: f3`, with the `kind` column of plan_outbox.
TABLES = """
CREATE TABLE IF NOT EXISTS chat_convs (
    org TEXT NOT NULL,
    conv TEXT NOT NULL,
    type TEXT NOT NULL DEFAULT '',
    row TEXT NOT NULL DEFAULT '{}',
    have INTEGER NOT NULL DEFAULT 0,
    head INTEGER NOT NULL DEFAULT 0,
    floor INTEGER NOT NULL DEFAULT 0,
    read_seq INTEGER NOT NULL DEFAULT 0,
    mentions INTEGER NOT NULL DEFAULT 0,
    muted INTEGER NOT NULL DEFAULT 0,
    follow TEXT NOT NULL DEFAULT '[]',
    ended_at INTEGER,
    PRIMARY KEY (org, conv)
);
CREATE TABLE IF NOT EXISTS chat_messages (
    org TEXT NOT NULL,
    conv TEXT NOT NULL,
    seq INTEGER NOT NULL,
    root INTEGER,
    thread_seq INTEGER,
    id TEXT NOT NULL DEFAULT '',
    by_kind TEXT NOT NULL DEFAULT '',
    by_sub TEXT NOT NULL DEFAULT '',
    at INTEGER NOT NULL DEFAULT 0,
    kind TEXT NOT NULL DEFAULT '',
    message TEXT NOT NULL DEFAULT '',
    deleted INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (org, conv, seq)
);
CREATE TABLE IF NOT EXISTS chat_person (
    org TEXT NOT NULL,
    name TEXT NOT NULL,
    value TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (org, name)
);
CREATE TABLE IF NOT EXISTS chat_files (
    org TEXT NOT NULL,
    conv TEXT NOT NULL,
    file TEXT NOT NULL,
    seq INTEGER NOT NULL DEFAULT 0,
    name TEXT NOT NULL DEFAULT '',
    type TEXT NOT NULL DEFAULT '',
    size INTEGER NOT NULL DEFAULT 0,
    sha256 TEXT NOT NULL DEFAULT '',
    path TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (org, file)
);
"""


# -- identity (section 5.1) ------------------------------------------------------------------------


def device_id(home: Path | None = None) -> str:
    """The first 32 hex characters of the SHA-256 of the install's Ed25519 public key (D-33)."""
    from brindle.pro import audit_chain

    public = audit_chain.public_key_hex(home)
    if not public:
        raise RuntimeError("this install has no signing key")
    return hashlib.sha256(bytes.fromhex(public)).hexdigest()[:32]


def repo_address(repo_root: str) -> str | None:
    raise NotBuilt("f3", "chat_cache.repo_address")


# -- the tables --------------------------------------------------------------------------------------


def ensure(db: DB) -> None:
    """The cache tables, until f3 puts them in ``db.SCHEMA``."""
    db.conn.executescript(TABLES)


def conv_row(db: DB, org: str, conv: str) -> dict[str, Any] | None:
    row = db.conn.execute("SELECT * FROM chat_convs WHERE org=? AND conv=?", (org, conv)).fetchone()
    return dict(row) if row else None


def note_head(db: DB, org: str, conv: str, seq: int) -> int:
    """A thin event says the conversation reaches ``seq``: raise ``head``, never lower it. The new head."""
    with db.tx() as c:
        c.execute("INSERT INTO chat_convs (org, conv, head) VALUES (?, ?, ?) "
                  "ON CONFLICT (org, conv) DO UPDATE SET head = MAX(head, excluded.head)", (org, conv, int(seq)))
        return int(c.execute("SELECT head FROM chat_convs WHERE org=? AND conv=?", (org, conv)).fetchone()[0])


def apply_events(db: DB, org: str, conv: str, events: list[dict], *, head: int | None = None) -> int:
    """One fetched page, in sequence order, in one transaction that also moves ``have``: an event at
    or below ``have`` is skipped, so one that arrives twice is applied once. Stops at a gap. Returns
    how many were applied."""
    applied = 0
    with db.tx() as c:
        c.execute("INSERT INTO chat_convs (org, conv) VALUES (?, ?) ON CONFLICT (org, conv) DO NOTHING", (org, conv))
        have = int(c.execute("SELECT have FROM chat_convs WHERE org=? AND conv=?", (org, conv)).fetchone()[0])
        for event in sorted(events, key=lambda e: int(e["seq"])):
            seq = int(event["seq"])
            if seq <= have:
                continue
            if seq != have + 1:
                break
            by = event.get("by") if isinstance(event.get("by"), dict) else {}
            message = event if event.get("t") == "message" else {}
            c.execute("INSERT INTO chat_messages (org, conv, seq, root, thread_seq, id, by_kind, by_sub, at, kind, "
                      "message, deleted) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                      (org, conv, seq, event.get("root"), event.get("thread_seq"), str(event.get("id") or ""),
                       str(by.get("kind") or ""), str(by.get("sub") or ""), int(event.get("at") or 0),
                       str(event.get("t") or ""), json.dumps(message) if message else "",
                       1 if event.get("deleted") else 0))
            have, applied = seq, applied + 1
        c.execute("UPDATE chat_convs SET have=?, head=MAX(head, ?, ?) WHERE org=? AND conv=?",
                  (have, have, int(head or 0), org, conv))
    return applied


def messages(db: DB, org: str, conv: str, after: int = 0, limit: int = 100) -> list[dict[str, Any]]:
    """The cached rows after ``after``, ascending, each with its ``Message`` opened."""
    rows = db.conn.execute("SELECT * FROM chat_messages WHERE org=? AND conv=? AND seq>? ORDER BY seq LIMIT ?",
                           (org, conv, int(after), int(limit))).fetchall()
    out = []
    for row in rows:
        item = dict(row)
        item["message"] = json.loads(item["message"]) if item["message"] else None
        out.append(item)
    return out


def save_bootstrap(db: DB, org: str, boot: dict) -> list[str]:
    raise NotBuilt("f3", "chat_cache.save_bootstrap")


def person(db: DB, org: str, name: str) -> Any:
    raise NotBuilt("f3", "chat_cache.person")


def set_person(db: DB, org: str, name: str, value: Any) -> None:
    raise NotBuilt("f3", "chat_cache.set_person")


# -- retention and deletion (section 5.15) -----------------------------------------------------------


def forget_conv(db: DB, org: str, conv: str) -> None:
    raise NotBuilt("f3", "chat_cache.forget_conv")


def apply_floor(db: DB, org: str, conv: str, floor: int) -> None:
    raise NotBuilt("f3", "chat_cache.apply_floor")


def apply_delete(db: DB, org: str, conv: str, seq: int) -> None:
    raise NotBuilt("f3", "chat_cache.apply_delete")


def apply_retention(db: DB, org: str, days: int, now: float) -> int:
    raise NotBuilt("f3", "chat_cache.apply_retention")


def forget_org(db: DB, org: str) -> None:
    raise NotBuilt("f3", "chat_cache.forget_org")


# -- search (c1, section 5.4) -------------------------------------------------------------------------


def search(db: DB, org: str, query: str, conv: str | None = None, sender: str | None = None,
           limit: int = 20) -> list[dict[str, Any]]:
    raise NotBuilt("c1", "chat_cache.search")
