"""The device cache of Team chat (docs/design/team-chat/spec.md, sections 5.1, 5.4 and 5.15).

This module alone names the cache tables (``chat_convs``, ``chat_messages``,
``chat_person``, ``chat_files``; c1's ``chat_fts``), as ``knowledge.py`` and
``kb.py`` alone write theirs. The tables are in ``db.SCHEMA`` under
``-- team chat: f3``. Card f3 builds it.

Removal is deletion, and it comes first: a conversation the person left or was removed
from has its rows and its file folder deleted in the transaction that records the removal,
before anything is fetched for it again (5.15). A network error or a server error is not
removal: nothing here is called for one.
"""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import sqlite3
from pathlib import Path
from typing import Any

from brindle.chat_stub import NotBuilt
from brindle.db import DB

DAY = 86400.0
# A repository address the server accepts (server.md, "Settle 2"): host/owner/name, lower case.
ADDRESS = re.compile(r"^[a-z0-9.-]+(/[a-z0-9._-]+){2,4}$")
ADDRESS_MAX = 200
_ID = re.compile(r"^[A-Za-z0-9_-]{1,128}$")      # an org or conversation id, as a folder name


# -- identity (section 5.1) ------------------------------------------------------------------------


def device_id(home: Path | None = None) -> str:
    """The first 32 hex characters of the SHA-256 of the install's Ed25519 public key (D-33)."""
    from brindle.pro import audit_chain

    public = audit_chain.public_key_hex(home)
    if not public:
        raise RuntimeError("this install has no signing key")
    return hashlib.sha256(bytes.fromhex(public)).hexdigest()[:32]


def repo_address(repo_root: str) -> str | None:
    """The origin remote as ``host/owner/name`` in lower case, or None: a repository with no remote,
    or one whose address the server would not accept, has no address and sends nothing to chat."""
    from brindle import git
    from brindle.pro.orgkey import normalize_remote

    try:
        proc = git.run(["remote", "get-url", "origin"], repo_root, check=False)
    except OSError:
        return None
    address = (normalize_remote(proc.stdout.strip()) or "").lower() if proc.returncode == 0 else ""
    return address if address and len(address) <= ADDRESS_MAX and ADDRESS.match(address) else None


# -- the folder of a conversation's files ------------------------------------------------------------


def files_dir(org: str, conv: str | None = None) -> Path | None:
    """``chat/files/<org>/<conv>/`` in brindle's state folder (None for an id that is not a plain
    name, which is never made into a path)."""
    from brindle import config

    if not _ID.match(org) or (conv is not None and not _ID.match(conv)):
        return None
    base = config.brindle_home() / "chat" / "files" / org
    return base / conv if conv is not None else base


def _remove(folder: Path | None) -> None:
    if folder is not None:
        shutil.rmtree(folder, ignore_errors=True)


def _unlink(paths: list[str]) -> None:
    for path in paths:
        if path:
            Path(path).unlink(missing_ok=True)


# -- the tables --------------------------------------------------------------------------------------


def conv_row(db: DB, org: str, conv: str) -> dict[str, Any] | None:
    row = db.conn.execute("SELECT * FROM chat_convs WHERE org=? AND conv=?", (org, conv)).fetchone()
    return dict(row) if row else None


def convs(db: DB, org: str) -> list[dict[str, Any]]:
    """Every cached conversation of ``org``, the newest event first."""
    return [dict(r) for r in db.conn.execute("SELECT * FROM chat_convs WHERE org=? ORDER BY head DESC, conv",
                                             (org,))]


def orgs(db: DB) -> list[str]:
    """Every organization the cache holds anything for."""
    rows = db.conn.execute("SELECT org FROM chat_convs UNION SELECT org FROM chat_person "
                           "UNION SELECT org FROM chat_messages UNION SELECT org FROM chat_files")
    return sorted(r[0] for r in rows)


def note_head(db: DB, org: str, conv: str, seq: int) -> int:
    """A thin event says the conversation reaches ``seq``: raise ``head``, never lower it. The new head."""
    with db.tx() as c:
        c.execute("INSERT INTO chat_convs (org, conv, head) VALUES (?, ?, ?) "
                  "ON CONFLICT (org, conv) DO UPDATE SET head = MAX(head, excluded.head)", (org, conv, int(seq)))
        return int(c.execute("SELECT head FROM chat_convs WHERE org=? AND conv=?", (org, conv)).fetchone()[0])


def _floor(c: sqlite3.Connection, org: str, conv: str, floor: int) -> list[str]:
    """Rows below ``floor`` deleted, ``have`` at least ``floor - 1``. The file paths to unlink."""
    floor = int(floor or 0)
    row = c.execute("SELECT floor FROM chat_convs WHERE org=? AND conv=?", (org, conv)).fetchone()
    if row is None or floor <= int(row[0]):
        return []
    paths = [r[0] for r in c.execute("SELECT path FROM chat_files WHERE org=? AND conv=? AND seq<?",
                                     (org, conv, floor))]
    c.execute("DELETE FROM chat_files WHERE org=? AND conv=? AND seq<?", (org, conv, floor))
    c.execute("DELETE FROM chat_messages WHERE org=? AND conv=? AND seq<?", (org, conv, floor))
    c.execute("UPDATE chat_convs SET floor=?, have=MAX(have, ?), head=MAX(head, ?) WHERE org=? AND conv=?",
              (floor, floor - 1, floor - 1, org, conv))
    return paths


def _delete(c: sqlite3.Connection, org: str, conv: str, seq: int) -> list[str]:
    """A deleted message keeps its row, empty, so the sequence has no hole. The file paths to unlink."""
    paths = [r[0] for r in c.execute("SELECT path FROM chat_files WHERE org=? AND conv=? AND seq=?",
                                     (org, conv, int(seq)))]
    c.execute("DELETE FROM chat_files WHERE org=? AND conv=? AND seq=?", (org, conv, int(seq)))
    c.execute("UPDATE chat_messages SET message='', deleted=1 WHERE org=? AND conv=? AND seq=?",
              (org, conv, int(seq)))
    return paths


def apply_events(db: DB, org: str, conv: str, events: list[dict], *, head: int | None = None,
                 floor: int | None = None) -> int:
    """One fetched page, in sequence order, in one transaction that also moves ``have``: an event at
    or below ``have`` is skipped, so one that arrives twice is applied once. Stops at a gap. Each
    event is kept as it came, whatever its kind (a type or kind this code does not know is kept the
    same way, 5.14); a ``delete`` empties the message it names. Returns how many were applied."""
    applied, paths = 0, []
    with db.tx() as c:
        c.execute("INSERT INTO chat_convs (org, conv) VALUES (?, ?) ON CONFLICT (org, conv) DO NOTHING", (org, conv))
        if floor:
            paths += _floor(c, org, conv, floor)
        have = int(c.execute("SELECT have FROM chat_convs WHERE org=? AND conv=?", (org, conv)).fetchone()[0])
        for event in sorted(events, key=lambda e: int(e["seq"])):
            seq = int(event["seq"])
            if seq <= have:
                continue
            if seq != have + 1:
                break
            by = event.get("by") if isinstance(event.get("by"), dict) else {}
            c.execute("INSERT INTO chat_messages (org, conv, seq, root, thread_seq, id, by_kind, by_sub, at, kind, "
                      "message, deleted) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                      (org, conv, seq, event.get("root"), event.get("thread_seq"), str(event.get("id") or ""),
                       str(by.get("kind") or ""), str(by.get("sub") or ""), int(event.get("at") or 0),
                       str(event.get("t") or ""), "" if event.get("deleted") else json.dumps(event),
                       1 if event.get("deleted") else 0))
            if event.get("t") == "delete" and isinstance(event.get("target"), int) and not event.get("root"):
                paths += _delete(c, org, conv, event["target"])
            have, applied = seq, applied + 1
        c.execute("UPDATE chat_convs SET have=?, head=MAX(head, ?, ?) WHERE org=? AND conv=?",
                  (have, have, int(head or 0), org, conv))
    _unlink(paths)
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
    """The bootstrap's settings, person, delivery and every ``ConvRow``, in one transaction that first
    deletes each cached conversation the bootstrap no longer lists, or lists as ended. Returns the
    conversations it deleted."""
    rows = [r for r in boot.get("conversations") or [] if isinstance(r, dict) and isinstance(r.get("conv"), str)]
    live = {r["conv"]: r for r in rows if not r.get("ended_at")}
    gone, paths = [], []
    with db.tx() as c:
        for (conv,) in c.execute("SELECT conv FROM chat_convs WHERE org=?", (org,)).fetchall():
            if conv not in live:
                _forget(c, org, conv)
                gone.append(conv)
        for conv, r in live.items():
            c.execute("INSERT INTO chat_convs (org, conv, type, row, head, read_seq, mentions, muted) "
                      "VALUES (?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT (org, conv) DO UPDATE SET type=excluded.type, "
                      "row=excluded.row, head=MAX(head, excluded.head), read_seq=MAX(read_seq, excluded.read_seq), "
                      "mentions=excluded.mentions, muted=excluded.muted, ended_at=NULL",
                      (org, conv, str(r.get("type") or ""), json.dumps(r), int(r.get("head") or 0),
                       int(r.get("read_seq") or 0), int(r.get("mentions") or 0), 1 if r.get("muted") else 0))
            paths += _floor(c, org, conv, int(r.get("floor") or 0))
        settings = boot.get("settings") if isinstance(boot.get("settings"), dict) else {}
        for name, value in (("me", boot.get("me")), ("settings", settings), ("delivery", boot.get("delivery")),
                            ("retention_days", settings.get("retention_days"))):
            _set(c, org, name, value)
    _unlink(paths)
    for conv in gone:
        _remove(files_dir(org, conv))
    return gone


def _set(c: sqlite3.Connection, org: str, name: str, value: Any) -> None:
    c.execute("INSERT INTO chat_person (org, name, value) VALUES (?, ?, ?) "
              "ON CONFLICT (org, name) DO UPDATE SET value=excluded.value", (org, name, json.dumps(value)))


def person(db: DB, org: str, name: str) -> Any:
    """One stored value of the person's (``cursor``, ``me``, ``settings``, ``delivery``,
    ``device_registered``, ``retention_days``), or None."""
    row = db.conn.execute("SELECT value FROM chat_person WHERE org=? AND name=?", (org, name)).fetchone()
    return json.loads(row[0]) if row and row[0] else None


def set_person(db: DB, org: str, name: str, value: Any) -> None:
    with db.tx() as c:
        _set(c, org, name, value)


def set_read(db: DB, org: str, conv: str, read_seq: int, mentions: int) -> bool:
    """Another device's read marker (a ``read`` person event): it only moves forward. Whether it moved."""
    with db.tx() as c:
        return c.execute("UPDATE chat_convs SET read_seq=?, mentions=? WHERE org=? AND conv=? AND read_seq<?",
                         (int(read_seq), int(mentions), org, conv, int(read_seq))).rowcount > 0


# -- retention and deletion (section 5.15) -----------------------------------------------------------


def _forget(c: sqlite3.Connection, org: str, conv: str) -> None:
    """A conversation's rows, inside the caller's transaction; its waiting outbox rows become refused."""
    from brindle import plan_outbox

    for table in ("chat_convs", "chat_messages", "chat_files"):
        c.execute(f"DELETE FROM {table} WHERE org=? AND conv=?", (org, conv))
    plan_outbox.refuse_chat(c, f"{org}/{conv}")


def forget_conv(db: DB, org: str, conv: str) -> None:
    """The person left or was removed: the conversation's rows and its file folder."""
    with db.tx() as c:
        _forget(c, org, conv)
    _remove(files_dir(org, conv))


def apply_floor(db: DB, org: str, conv: str, floor: int) -> None:
    with db.tx() as c:
        paths = _floor(c, org, conv, floor)
    _unlink(paths)


def apply_delete(db: DB, org: str, conv: str, seq: int) -> None:
    with db.tx() as c:
        paths = _delete(c, org, conv, seq)
    _unlink(paths)


def apply_retention(db: DB, org: str, days: int, now: float) -> int:
    """Everything older than the organization's retention, with no server call, so an offline machine
    still honours it. How many messages were deleted."""
    if not isinstance(days, (int, float)) or days <= 0:
        return 0
    before = int(now - float(days) * DAY)
    with db.tx() as c:
        old = "SELECT conv, seq FROM chat_messages WHERE org=? AND at>0 AND at<?"
        paths = [r[0] for r in c.execute(f"SELECT path FROM chat_files WHERE org=? AND (conv, seq) IN ({old})",
                                         (org, org, before))]
        c.execute(f"DELETE FROM chat_files WHERE org=? AND (conv, seq) IN ({old})", (org, org, before))
        gone = c.execute("DELETE FROM chat_messages WHERE org=? AND at>0 AND at<?", (org, before)).rowcount
    _unlink(paths)
    return gone


def forget_org(db: DB, org: str) -> None:
    """Team chat is off, the plan lost it, or the person left the organization: its whole cache."""
    from brindle import plan_outbox

    with db.tx() as c:
        for table in ("chat_convs", "chat_messages", "chat_files", "chat_person"):
            c.execute(f"DELETE FROM {table} WHERE org=?", (org,))
        plan_outbox.refuse_chat(c, f"{org}/", prefix=True)
    _remove(files_dir(org))


# -- search (c1, section 5.4) -------------------------------------------------------------------------


def search(db: DB, org: str, query: str, conv: str | None = None, sender: str | None = None,
           limit: int = 20) -> list[dict[str, Any]]:
    raise NotBuilt("c1", "chat_cache.search")
