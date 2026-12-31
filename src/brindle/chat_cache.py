"""The device cache of Team chat (docs/design/team-chat/spec.md, sections 5.1, 5.4 and 5.15).

This module alone names the cache tables (``chat_convs``, ``chat_messages``,
``chat_person``, ``chat_files``; c1's ``chat_fts``), as ``knowledge.py`` and
``kb.py`` alone write theirs. The tables are in ``db.SCHEMA`` under
``-- team chat: f3``. Card f3 builds it; c1 adds replies (the ``thread`` key) and search.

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
import time
import uuid
from pathlib import Path
from typing import Any, Iterator, Literal

from brindle import paths
from brindle.chat_storage import WAS_ON
from brindle.db import DB

DAY = 86400.0
# A repository address the server accepts (server.md, "Settle 2"): host/owner/name, lower case.
ADDRESS = re.compile(r"^[a-z0-9.-]+(/[a-z0-9._-]+){2,4}$")
ADDRESS_MAX = 200
CONV_REREAD = -1        # a ``chat_rereads`` root: the conversation itself is owed a read (a ``conv`` event)
_ID = re.compile(r"^[A-Za-z0-9_-]{1,128}$")      # an org or conversation id, as a folder name


# -- identity (section 5.1) ------------------------------------------------------------------------


def device_id(home: Path | None = None, *, create: bool = True) -> str:
    """The first 32 hex characters of the SHA-256 of the install's Ed25519 public key (D-33)."""
    from brindle.pro import audit_chain

    public = audit_chain.public_key_hex(home, create=create)
    if not public:
        raise RuntimeError("this install has no signing key")
    return hashlib.sha256(bytes.fromhex(public)).hexdigest()[:32]


def repo_address(repo_root: str) -> str | None:
    """The origin remote as ``host/owner/name`` in lower case, or None: a repository with no remote,
    or one whose address the server would not accept, has no address and sends nothing to chat."""
    return read_address(repo_root) or None


def read_address(repo_root: str) -> str | None:
    """``repo_address``, telling "it has none" (``""``) from "git couldn't say" (None)."""
    from brindle import git
    from brindle.pro.orgkey import normalize_remote

    try:
        proc = git.run(["remote", "get-url", "origin"], repo_root, check=False)
    except git.GitBusy:         # no room to ask: the request is refused, not answered without it
        raise
    except (OSError, git.GitError):      # one checkout gone from disk must not fail a list of them
        return None
    if proc.returncode == 2:    # git's "No such remote"
        return ""
    if proc.returncode != 0:
        return None
    address = (normalize_remote(proc.stdout.strip()) or "").lower()
    return address if address and len(address) <= ADDRESS_MAX and ADDRESS.match(address) else ""


# -- the folder of a conversation's files ------------------------------------------------------------


def files_dir(org: str, conv: str | None = None) -> Path | None:
    """``chat/files/<org>/<conv>/`` in brindle's state folder (None for an id that is not a plain
    name, which is never made into a path)."""
    from brindle import config

    if not _ID.match(org) or (conv is not None and not _ID.match(conv)):
        return None
    base = config.brindle_home() / "chat" / "files" / org
    return base / conv if conv is not None else base


def _same_location(candidate: Path, live: Path) -> bool:
    """Case sensitivity belongs to the volume. Let other stat errors defer cleanup in _clean."""
    if paths.same(candidate, live):
        return True
    try:
        return candidate.samefile(live)
    except FileNotFoundError:
        return False


def _held(c: sqlite3.Connection, path: str, folder: bool) -> bool:
    """Narrow to possible aliases, then verify ownership on the actual volume."""
    candidate = Path(path)
    if folder:
        # The trailing separator excludes sibling folders with a common prefix.
        match = "substr(path_key(path), 1, length(?1))=?1 COLLATE NOCASE"
        key = paths.key(path) + ("\\" if paths.windows() else "/")
    else:
        match, key = paths.sql_same("path") + " COLLATE NOCASE", paths.sql_arg(path)
    rows = c.execute("SELECT path FROM (SELECT path FROM chat_files UNION ALL "
                     "SELECT json_extract(payload, '$.path') AS path FROM plan_outbox "
                     f"WHERE kind='file' AND state='waiting') WHERE {match}", (key,))
    for (owned,) in rows:
        live = Path(owned)
        if folder:
            # Compare the directory at the same depth, whether removing an org or a conversation.
            live = Path(*live.parts[:len(candidate.parts)])
        if _same_location(candidate, live):
            return True
    return False


def _clean(c: sqlite3.Connection, org: str, path: str, folder: bool) -> None:
    """Hold the same write transaction as download placement through the ownership check and unlink."""
    try:
        if folder:
            root = Path(path)
            conv = None if paths.same(root, files_dir(org)) else root.name
            # Org and conversation IDs are the folder components. A rejoin may change their case.
            owners = c.execute("SELECT org, conv FROM chat_convs WHERE org=? COLLATE NOCASE "
                               "AND (? IS NULL OR conv=? COLLATE NOCASE)", (org, conv, conv))
            live = any(_same_location(root, owner) for o, name in owners
                       if (owner := files_dir(o, name if conv is not None else None)) is not None)
            if not live and paths.same(root, files_dir(org, conv)) and not _held(c, path, True):
                shutil.rmtree(root, ignore_errors=True)
                root.lstat()  # only absence confirms success, including after a partial tree removal
                return
        elif not _held(c, path, False):
            Path(path).unlink(missing_ok=True)
    except FileNotFoundError:
        pass
    except OSError:
        return
    c.execute("DELETE FROM chat_file_cleanup WHERE org=? AND path=?",
              (org, path))  # spelling-ok: the cleanup row's own primary key


def discard_download(db: DB, org: str, path: Path) -> None:
    """After rollback, remove the download unless another writer has since claimed it."""
    with db.tx() as c:
        c.execute("INSERT OR IGNORE INTO chat_file_cleanup(org, path) VALUES (?, ?)", (org, str(path)))
        _clean(c, org, str(path), False)


def pending_files(db: DB) -> bool:
    return db.conn.execute("SELECT 1 FROM chat_file_cleanup LIMIT 1").fetchone() is not None


def sweep_files(db: DB, org: str | None = None) -> bool:
    """Revisit failed deletions even without a retention policy or a remaining cache owner."""
    with db.tx() as c:
        rows = c.execute("SELECT org, path, folder FROM chat_file_cleanup WHERE ? IS NULL OR org=? "
                         "ORDER BY folder DESC", (org, org)).fetchall()
        for owner, path, folder in rows:
            _clean(c, owner, path, folder)
        return pending_files(db)


def _queue_folder(c: sqlite3.Connection, org: str, conv: str | None = None) -> None:
    """The chat_files delete trigger tracks individual files even if the folder is later reoccupied."""
    folder = files_dir(org, conv)
    if folder is not None:
        c.execute("INSERT OR IGNORE INTO chat_file_cleanup(org, path, folder) VALUES (?, ?, 1)", (org, str(folder)))
        # Staged copies have no chat_files row. Track them before refusing the outbox, since a
        # rejoin can reclaim the folder while individual old copies are still locked.
        prefix = f"{org}/"
        rows = c.execute("SELECT doc, json_extract(payload, '$.path') FROM plan_outbox "
                         "WHERE kind='file' AND state IN ('waiting','refused') AND substr(doc, 1, ?)=? "
                         "AND (? IS NULL OR doc=?)", (len(prefix), prefix, conv, f"{prefix}{conv}"))
        for doc, path in rows:
            if isinstance(path, str) and paths.same(Path(path).parent, files_dir(org, doc[len(prefix):])):
                c.execute("INSERT OR IGNORE INTO chat_file_cleanup(org, path) VALUES (?, ?)", (org, path))


# -- files (card l2) ---------------------------------------------------------------------------------


def keep_file(db: DB, org: str, conv: str, file: str, path: str, *, seq: int = 0, name: str = "",
              type: str = "", size: int = 0, sha256: str = "", thread: int | None = None,
              at: float | None = None) -> None:
    """A file whose bytes are in the conversation's folder at ``path``, under its server id. ``at`` (default
    now) is kept as when it was cached, so retention can expire it with no message or thread page naming it."""
    db.conn.execute("INSERT INTO chat_files(org, conv, file, seq, name, type, size, sha256, path, thread, at) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(org, file) DO UPDATE SET path=excluded.path, "
                    "thread=COALESCE(excluded.thread, thread), seq=CASE WHEN excluded.thread IS NULL THEN seq "
                    "ELSE excluded.seq END, at=CASE WHEN at>0 THEN at ELSE excluded.at END",
                    (org, conv, file, int(seq), name, type, int(size), sha256, path, thread,
                     int(time.time() if at is None else at)))


def bind_uploads(db: DB, org: str, conv: str, thread: int, seq: int, files: list[str]) -> None:
    """A sender may never open the thread. Keep the acknowledged identity even without a page."""
    paths = []
    with db.tx() as c:
        c.executemany("UPDATE chat_files SET thread=?, seq=? WHERE org=? AND conv=? AND file=? AND thread IS NULL",
                      [(thread, seq, org, conv, file) for file in files])
        # A delayed acknowledgment can arrive after the deletion or the retention floor.
        gone = c.execute("SELECT 1 FROM chat_messages WHERE org=? AND conv=? AND "
                         "((thread=? AND seq=? AND deleted=1) OR (kind='delete' AND COALESCE(root,0)=? "
                         "AND json_extract(NULLIF(message,''), '$.target')=?))",
                         (org, conv, thread, seq, thread, seq)).fetchone()
        row = conv_row(db, org, conv)
        if gone or (row and row["floor"] > (thread or seq)):
            paths = _drop_message_files(c, org, conv, thread, seq)
    if paths:
        sweep_files(db, org)


def cached_file(db: DB, org: str, file: str) -> dict[str, Any] | None:
    """The cached file with this server id, while its bytes are still in the folder."""
    row = db.conn.execute("SELECT * FROM chat_files WHERE org=? AND file=?", (org, file)).fetchone()
    return dict(row) if row and row["path"] and Path(row["path"]).is_file() else None


def file_message(db: DB, org: str, file: str) -> dict[str, Any] | None:
    """The cached message that carries the file with this server id: its ``conv``, ``thread``, ``seq`` and the
    file's own entry (``{"id", "name", "size", "type"}``), or None."""
    rows = db.conn.execute("SELECT conv, thread, seq, message FROM chat_messages "
                           "WHERE org=? AND deleted=0 AND instr(message, ?)>0",
                           (org, file)).fetchall()
    for row in rows:
        try:
            message = json.loads(row["message"] or "{}")
        except ValueError:
            continue
        for f in message.get("files") or []:
            if isinstance(f, dict) and file in (f.get("id"), f.get("file")):
                return {"conv": row["conv"], "thread": row["thread"], "seq": int(row["seq"]), "file": f}
    return None


# -- the tables --------------------------------------------------------------------------------------


def conv_row(db: DB, org: str, conv: str) -> dict[str, Any] | None:
    row = db.conn.execute("SELECT * FROM chat_convs WHERE org=? AND conv=?", (org, conv)).fetchone()
    return dict(row) if row else None


def convs(db: DB, org: str) -> list[dict[str, Any]]:
    """Every cached conversation of ``org``, the newest event first."""
    return [dict(r) for r in db.conn.execute("SELECT * FROM chat_convs WHERE org=? ORDER BY head DESC, conv",
                                             (org,))]


# json_valid guards a deleted row's empty text.
_TEAM_SUGGESTION = ("(CASE WHEN json_valid(message) THEN json_extract(message, '$.rule.suggestion') IS NOT NULL "
                    "AND json_extract(message, '$.rule.proposal') IS NULL ELSE 0 END)")


def unread_tail(db: DB, org: str, conv: str, after: int, head: int) -> tuple[bool, int]:
    """Whether the complete tail has a live message or thread reply by someone else, and how many live
    messages there are. While the cache is short of ``head`` that count is a minimum. Other events and
    brindle's own rule-suggestion cards are quiet: the Library decides them, not chat."""
    row = conv_row(db, org, conv)
    after = max(after, int(row["floor"]) - 1) if row else after
    me = person(db, org, "me")
    sub = me.get("sub") if isinstance(me, dict) else None
    quiet, messages = db.conn.execute(
        "SELECT COALESCE(SUM(kind NOT IN ('message', 'thread') OR deleted=1 OR by_sub=? "
        f"OR (kind='message' AND {_TEAM_SUGGESTION})), 0), "
        f"COALESCE(SUM(kind='message' AND deleted=0 AND by_sub!=? AND NOT {_TEAM_SUGGESTION}), 0) "
        "FROM chat_messages WHERE org=? AND conv=? AND thread=0 AND seq>? AND seq<=?",
        (sub, sub or "", org, conv, after, head)).fetchone()
    return quiet == head - after, int(messages) if sub else 0


def orgs(db: DB) -> list[str]:
    """Every organization the cache holds anything for, ``WAS_ON`` aside."""
    rows = db.conn.execute("SELECT org FROM chat_convs UNION SELECT org FROM chat_person WHERE name != ? "
                           "UNION SELECT org FROM chat_messages UNION SELECT org FROM chat_files", (WAS_ON,))
    return sorted(r[0] for r in rows)


def note_head(db: DB, org: str, conv: str, seq: int) -> int:
    """A thin event says the conversation reaches ``seq``: raise ``head``, never lower it. The new head."""
    with db.tx() as c:
        c.execute("INSERT INTO chat_convs (org, conv, head) VALUES (?, ?, ?) "
                  "ON CONFLICT (org, conv) DO UPDATE SET head = MAX(head, excluded.head)", (org, conv, int(seq)))
        return int(c.execute("SELECT head FROM chat_convs WHERE org=? AND conv=?", (org, conv)).fetchone()[0])


def _drop_files(c: sqlite3.Connection, org: str, where: str, args: tuple) -> list[str]:
    """Use the selected messages' server file ids. A seq is local to one log, and uploads
    can already be cached before the message has a sequence."""
    rows = c.execute(
        "DELETE FROM chat_files WHERE org=? AND (conv, file) IN ("
        "SELECT m.conv, COALESCE(json_extract(f.value, '$.id'), json_extract(f.value, '$.file')) "
        "FROM chat_messages m, json_each(NULLIF(m.message, ''), '$.files') f "
        f"WHERE m.org=? AND ({where}) AND f.type='object') RETURNING path",
        (org, org, *args))
    return [r[0] for r in rows]


def _floor(c: sqlite3.Connection, org: str, conv: str, floor: int) -> list[str]:
    """Rows below ``floor`` deleted (and the replies of a root below it), ``have`` at least
    ``floor - 1``. The file paths to unlink."""
    floor = int(floor or 0)
    row = c.execute("SELECT floor FROM chat_convs WHERE org=? AND conv=?", (org, conv)).fetchone()
    if row is None or floor <= int(row[0]):
        return []
    below = "conv=? AND ((thread=0 AND seq<?) OR (thread>0 AND thread<?))"
    paths = _drop_files(c, org, below, (conv, floor, floor))
    paths.extend(r[0] for r in c.execute(f"DELETE FROM chat_files WHERE org=? AND {below} RETURNING path",
                                         (org, conv, floor, floor)))
    c.execute(f"DELETE FROM chat_messages WHERE org=? AND {below}", (org, conv, floor, floor))
    c.execute("UPDATE chat_convs SET floor=?, have=MAX(have, ?), head=MAX(head, ?) WHERE org=? AND conv=?",
              (floor, floor - 1, floor - 1, org, conv))
    return paths


def _drop_message_files(c: sqlite3.Connection, org: str, conv: str, thread: int, seq: int) -> list[str]:
    from brindle import plan_outbox

    args = (conv, thread, seq)
    sent = c.execute("SELECT by_sub, json_extract(message, '$.client_id') FROM chat_messages WHERE org=? AND conv=? "
                     "AND thread=? AND seq=? AND kind='message' AND message!=''", (org, *args)).fetchone()
    if sent and sent[1]:        # its cached copy was all that said the sent row had arrived
        plan_outbox.clear_cached_messages(c, sent[0], f"{org}/{conv}", [sent[1]])
    paths = _drop_files(c, org, "conv=? AND thread=? AND seq=? AND kind='message'", args)
    paths.extend(r[0] for r in c.execute("DELETE FROM chat_files WHERE org=? AND conv=? AND thread=? AND seq=? "
                                         "RETURNING path", (org, *args)))
    return paths


def _delete(c: sqlite3.Connection, org: str, conv: str, seq: int, thread: int = 0) -> list[str]:
    """A deleted message keeps its row, empty, so the sequence has no hole. The file paths to unlink."""
    paths = _drop_message_files(c, org, conv, thread, seq)
    c.execute("UPDATE chat_messages SET message='', deleted=1 WHERE org=? AND conv=? AND thread=? AND seq=?",
              (org, conv, int(thread), int(seq)))
    return paths


def _replied(c: sqlite3.Connection, org: str, conv: str, root: int, thread_seq: int, at: int) -> None:
    """A ``thread`` pointer event: the root's reply count and latest reply, so the conversation shows
    "N replies" from the cache before the thread is opened. A thread's sequence counts every reply."""
    row = c.execute("SELECT message FROM chat_messages WHERE org=? AND conv=? AND thread=0 AND seq=?",
                    (org, conv, int(root))).fetchone()
    if row is None or not row[0]:
        return
    message = json.loads(row[0])
    message["replies"] = max(int(message.get("replies") or 0), int(thread_seq or 0))
    message["last_reply_at"] = max(int(message.get("last_reply_at") or 0), int(at or 0)) or None
    c.execute("UPDATE chat_messages SET message=? WHERE org=? AND conv=? AND thread=0 AND seq=?",
              (json.dumps(message), org, conv, int(root)))


def _forget_excerpts(db: DB, owner: str | None, org: str, conv: str, deleted: list[tuple[int, int]]) -> None:
    """After commit, invalidate the same person's Inbox even if the message was never cached."""
    if owner and deleted:
        from brindle import inbox_team

        for root, seq in deleted:
            inbox_team.forget_message(db, owner, org, conv, root, seq)


def apply_events(db: DB, org: str, conv: str, events: list[dict], *, head: int | None = None,
                 floor: int | None = None) -> int:
    """One fetched page, in sequence order, in one transaction that also moves ``have``: an event at
    or below ``have`` is skipped, so one that arrives twice is applied once. Stops at a gap. Each
    event is kept as it came, whatever its kind (a type or kind this code does not know is kept the
    same way, 5.14); a ``delete`` empties the message it names, and a ``thread`` pointer moves its
    root's reply count (the replies themselves come with the thread, ``apply_thread``). Returns how
    many were applied."""
    applied, paths = 0, []
    deleted = []
    request_changed = False
    with db.tx() as c:
        c.execute("INSERT INTO chat_convs (org, conv) VALUES (?, ?) ON CONFLICT (org, conv) DO NOTHING", (org, conv))
        if floor:
            paths += _floor(c, org, conv, floor)
        have = int(c.execute("SELECT have FROM chat_convs WHERE org=? AND conv=?", (org, conv)).fetchone()[0])
        me = person(db, org, "me")
        owner = me.get("sub") if isinstance(me, dict) else None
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
            pointer = event.get("t") == "thread" and isinstance(event.get("root"), int)
            if event.get("t") == "delete" and isinstance(event.get("target"), int):
                paths += _delete(c, org, conv, event["target"], int(event.get("root") or 0))
                deleted.append((int(event.get("root") or 0), event["target"]))
            elif event.get("t") == "message" and event.get("deleted"):
                deleted.append((0, seq))
            elif pointer:
                _replied(c, org, conv, event["root"], int(event.get("thread_seq") or 0), int(event.get("at") or 0))
            elif event.get("t") in ("edit", "reaction") and isinstance(event.get("target"), int):
                c.execute("INSERT OR IGNORE INTO chat_rereads (org, conv, root, target) VALUES (?, ?, ?, ?)",
                          (org, conv, event["root"] if isinstance(event.get("root"), int) else 0, event["target"]))
            elif event.get("t") == "conv":
                # The conversation itself changed (its links among what may have): read again, and until
                # then its cached fields are unknown (``CONV_REREAD``).
                c.execute("INSERT OR IGNORE INTO chat_rereads (org, conv, root, target) VALUES (?, ?, ?, ?)",
                          (org, conv, CONV_REREAD, seq))
            elif event.get("t") == "request" and not event.get("deleted"):
                request_changed = True
            have, applied = seq, applied + 1
        c.execute("UPDATE chat_convs SET have=?, head=MAX(head, ?, ?) WHERE org=? AND conv=?",
                  (have, have, int(head or 0), org, conv))
    _forget_excerpts(db, owner, org, conv, deleted)
    if owner and request_changed:
        # The feed may already have been read before this request event was cached.
        from brindle import bus, inbox_team

        bus.publish(db, inbox_team.CHANGED)
    if paths:
        sweep_files(db, org)
    return applied


def request_wait_endings(db: DB, org: str, owner: str, since: int) -> dict[tuple[str, str], int]:
    """The latest cached transition that ended each kind of wait, at or after ``since``."""
    me = person(db, org, "me")
    if not isinstance(me, dict) or me.get("sub") != owner:
        return {}
    out = {}
    for at, payload in db.conn.execute(
        "SELECT at, message FROM chat_messages WHERE org=? AND at>=? AND kind='request'"
        " AND thread=0 AND deleted=0 AND message<>'' ORDER BY at", (org, max(since, 1)),
    ):
        event = json.loads(payload)
        request = event.get("request")
        if not isinstance(request, str):
            continue
        state = event.get("state")
        terminal = state in ("canceled", "rejected", "completed", "failed")
        if terminal:
            out[request, "terminal"] = at
        if state in ("accepted", "working"):
            out[request, "work_request"] = at
        if event.get("action") == "answer":
            out[request, "question"] = at
    return out


def pending_rereads(db: DB, org: str, conv: str) -> list[tuple[int, int]]:
    """The ``(root, target)`` of each applied mutation whose message has not been read again yet; root 0 is a
    message of the conversation's own log. Root ``CONV_REREAD`` is a ``conv`` event (target: its seq)
    whose conversation has not been read again yet."""
    return [(int(r[0]), int(r[1])) for r in db.conn.execute(
        "SELECT root, target FROM chat_rereads WHERE org=? AND conv=? ORDER BY root, target", (org, conv))]


def settle_conv_rereads(c: sqlite3.Connection, org: str, conv: str, targets: list[int]) -> None:
    """Drop the owed reads of the conversation itself (``conv`` events at ``targets``), in the caller's
    write: the conversation was read again after they were applied."""
    c.executemany("DELETE FROM chat_rereads WHERE org=? AND conv=? AND root=? AND target=?",
                  [(org, conv, CONV_REREAD, int(t)) for t in targets])


def settle_reread(db: DB, org: str, conv: str, root: int, target: int, *, unless_held: bool = False) -> bool:
    """Drop the owed read. With ``unless_held``, only while the cache still holds no such message, in the
    same write: a thread page applied since the caller found it absent may hold the text from before the
    edit. Whether it was dropped."""
    with db.tx() as c:
        if unless_held and c.execute("SELECT 1 FROM chat_messages WHERE org=? AND conv=? AND thread=? AND seq=?",
                                     (org, conv, int(root), int(target))).fetchone():
            return False
        c.execute("DELETE FROM chat_rereads WHERE org=? AND conv=? AND root=? AND target=?",
                  (org, conv, int(root), int(target)))
    return True


def _opened(rows: list[sqlite3.Row]) -> list[dict[str, Any]]:
    out = []
    for row in rows:
        item = dict(row)
        item["message"] = json.loads(item["message"]) if item["message"] else None
        out.append(item)
    return out


def messages(db: DB, org: str, conv: str, after: int = 0, limit: int = 100, thread: int = 0) -> list[dict[str, Any]]:
    """The cached rows of the conversation's own log (or, with ``thread``, of that root's replies)
    after ``after``, ascending, each with its ``Message`` opened."""
    return _opened(db.conn.execute("SELECT * FROM chat_messages WHERE org=? AND conv=? AND thread=? AND seq>? "
                                   "ORDER BY seq LIMIT ?", (org, conv, int(thread), int(after), int(limit))).fetchall())


def window(db: DB, org: str, conv: str, *, before: int | None = None, after: int | None = None,
           limit: int = 50, thread: int = 0, since: int | None = None) -> tuple[list[dict[str, Any]], bool]:
    """The cached messages (kind ``message``) of a log, ascending: those after ``after``, else the
    newest ``limit`` below ``before`` (or the newest of all). And whether older ones are cached."""
    where = "org=? AND conv=? AND thread=? AND kind='message'"
    args: list[Any] = [org, conv, int(thread)]
    if since is not None:
        where += " AND (at<=0 OR at>=?)"
        args.append(since)
    if after is not None:
        rows = db.conn.execute(f"SELECT * FROM chat_messages WHERE {where} AND seq>? ORDER BY seq LIMIT ?",
                               (*args, int(after), int(limit))).fetchall()
    else:
        cap = "" if before is None else " AND seq<?"
        rows = db.conn.execute(f"SELECT * FROM chat_messages WHERE {where}{cap} ORDER BY seq DESC LIMIT ?",
                               (*args, *([] if before is None else [int(before)]), int(limit))).fetchall()[::-1]
    low = rows[0]["seq"] if rows else (int(before) if before is not None else None)
    more = low is not None and db.conn.execute(f"SELECT 1 FROM chat_messages WHERE {where} AND seq<? LIMIT 1",
                                               (*args, int(low))).fetchone() is not None
    return _opened(rows), more


def here_replies(db: DB, org: str, conv: str, root: int) -> set[int]:
    """The thread sequences of thread ``root``'s replies whose cached pointer says ``here``."""
    rows = db.conn.execute("SELECT thread_seq, message FROM chat_messages WHERE org=? AND conv=? AND thread=0 "
                           "AND kind='thread' AND root=?", (org, conv, int(root)))
    return {int(r[0]) for r in rows if r[1] and json.loads(r[1]).get("here") is True}


def thread_head(db: DB, org: str, conv: str, root: int, *, since: int | None = None) -> int:
    """The newest reply of thread ``root`` the cache holds (its thread sequence), 0 for none."""
    retention = "" if since is None else " AND (at<=0 OR at>=?)"
    args = (org, conv, int(root)) if since is None else (org, conv, int(root), since)
    row = db.conn.execute("SELECT MAX(seq) FROM chat_messages WHERE org=? AND conv=? AND thread=?" + retention,
                          args).fetchone()
    return int(row[0] or 0)


def _row_values(message: dict) -> tuple:
    by = message.get("by") if isinstance(message.get("by"), dict) else {}
    deleted = bool(message.get("deleted"))
    return (str(message.get("id") or ""), str(by.get("kind") or ""), str(by.get("sub") or ""),
            int(message.get("at") or 0), "" if deleted else json.dumps(message), 1 if deleted else 0)


def _reread_if_stale(c: sqlite3.Connection, org: str, conv: str, root: int, seq: int, asked: int) -> bool:
    """Queue a reread for mutations applied during a page request. Return whether reactions may be stale."""
    kinds = {row[0] for row in c.execute(
        "SELECT kind FROM chat_messages WHERE org=? AND conv=? AND thread=0 AND seq>? "
        "AND kind IN ('edit', 'reaction') AND COALESCE(root, 0)=? AND json_extract(message, '$.target')=?",
        (org, conv, asked, root, seq))}
    if kinds:
        c.execute("INSERT OR IGNORE INTO chat_rereads (org, conv, root, target) VALUES (?, ?, ?, ?)",
                  (org, conv, root, seq))
    return "reaction" in kinds


def _kept(c: sqlite3.Connection, org: str, conv: str, thread: int, message: dict, *,
          stale_reactions: bool = False) -> dict:
    """Merge a reread with the current row. Edits and thread pointers advance independently."""
    if message.get("deleted"):
        return message
    row = c.execute("SELECT message FROM chat_messages WHERE org=? AND conv=? AND thread=? AND seq=?",
                    (org, conv, int(thread), int(message["seq"]))).fetchone()
    if not row or not row[0]:
        return message
    old = json.loads(row[0])
    kept = dict(old if (old.get("edited_at") or 0) > (message.get("edited_at") or 0) else message)
    if stale_reactions:
        kept.pop("reactions", None)
        if "reactions" in old:
            kept["reactions"] = old["reactions"]
    # The server only echoes the idempotency key to the sender, and only where it kept it.
    client_id = message.get("client_id") or old.get("client_id")
    if client_id:
        kept["client_id"] = client_id
    if not thread:
        for key in ("replies", "last_reply_at"):
            latest = max(old.get(key) or 0, message.get(key) or 0)
            if latest:
                kept[key] = latest
    return kept


def replace_message(db: DB, org: str, conv: str, message: dict, *, asked: int | None = None) -> bool:
    """A message of the conversation's own log read again from the server (after an ``edit`` event):
    the cached row takes its text. Only a row the cache holds is replaced, so ``have`` stays true.
    Whether a row changed."""
    if not isinstance(message.get("seq"), int) or message.get("root"):
        return False
    with db.tx() as c:
        stale = asked is not None and _reread_if_stale(c, org, conv, 0, message["seq"], asked)
        message = _kept(c, org, conv, 0, message, stale_reactions=stale)
        paths = _drop_message_files(c, org, conv, 0, message["seq"]) if message.get("deleted") else []
        # A deleted row stays deleted: a copy read before the delete cannot give its text back.
        changed = c.execute("UPDATE chat_messages SET id=?, by_kind=?, by_sub=?, at=?, message=?, deleted=? "
                            "WHERE org=? AND conv=? AND thread=0 AND seq=? AND kind='message' AND (deleted=0 OR ?=1)",
                            (*_row_values(message), org, conv, message["seq"],
                             1 if message.get("deleted") else 0)).rowcount > 0
        deleted = [(0, message["seq"])] if message.get("deleted") else []
        owner = (person(db, org, "me") or {}).get("sub") if deleted else None
    _forget_excerpts(db, owner, org, conv, deleted)
    if paths:
        sweep_files(db, org)
    return changed


def _tombstoned(c: sqlite3.Connection, org: str, conv: str, root: int, seq: int) -> bool:
    """Whether the conversation's log, as applied, holds a ``delete`` event of reply ``seq`` of ``root``
    (the event stays as a row of its own, so it outlives a reply the cache never held)."""
    return c.execute("SELECT 1 FROM chat_messages WHERE org=? AND conv=? AND thread=0 AND kind='delete' "
                     "AND json_extract(message, '$.target')=? AND COALESCE(json_extract(message, '$.root'), 0)=? "
                     "LIMIT 1", (org, conv, int(seq), int(root))).fetchone() is not None


def apply_thread(db: DB, org: str, conv: str, root: int, page: dict, *, asked: int | None = None) -> int:
    """A thread read from the server (``{"root", "replies", ...}``): each reply kept under its root by
    its thread sequence, merging edits and reply counts with the cached copies.
    The page was read before this runs, so it may be older than what the cache has
    applied since: a deleted message stays deleted (a reply whose ``delete`` event is applied is kept
    emptied even if never cached), and neither a root below the floor nor a reply past the organization's
    retention (swept while the page was being read) is brought back. ``asked`` is the
    log's ``have`` when the page was asked for: a reply whose ``edit`` event was applied above it may
    carry the text from before that edit (its read was settled while the reply was not cached yet), so
    the read is owed again (``pending_rereads``). Returns how many replies were new to the cache."""
    replies = [m for m in page.get("replies") or [] if isinstance(m, dict) and isinstance(m.get("seq"), int)]
    new = 0
    paths = []
    deleted = []
    with db.tx() as c:
        have = c.execute("SELECT floor FROM chat_convs WHERE org=? AND conv=?", (org, conv)).fetchone()
        if have is None:
            return 0        # the conversation was removed while the thread was being read
        if int(root) < int(have[0]):
            return 0        # the log was cut above this root while the thread was being read
        # Read inside the write: a sweep on another connection, or its new policy, is wholly before or after it.
        before = retention_cutoff(person(db, org, "retention_days"), time.time()) or 0
        for reply in replies:
            if 0 < (reply.get("at") or 0) < before:
                continue
            if _tombstoned(c, org, conv, root, reply["seq"]):
                reply = {**reply, "deleted": True}
            if reply.get("deleted"):
                deleted.append((root, reply["seq"]))
                paths += _drop_message_files(c, org, conv, root, reply["seq"])
            stale = asked is not None and _reread_if_stale(c, org, conv, root, reply["seq"], asked)
            reply = _kept(c, org, conv, root, {**reply, "root": int(root)}, stale_reactions=stale)
            values = _row_values(reply)
            if c.execute("UPDATE chat_messages SET id=?, by_kind=?, by_sub=?, at=?, message=?, deleted=? "
                         "WHERE org=? AND conv=? AND thread=? AND seq=? AND (deleted=0 OR ?=1)",
                         (*values, org, conv, int(root), reply["seq"], values[-1])).rowcount:
                continue
            if c.execute("SELECT 1 FROM chat_messages WHERE org=? AND conv=? AND thread=? AND seq=?",
                         (org, conv, int(root), reply["seq"])).fetchone():
                continue        # emptied here already: the page predates its deletion
            c.execute("INSERT INTO chat_messages (org, conv, thread, seq, root, thread_seq, id, by_kind, by_sub, at, "
                      "kind, message, deleted) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'message', ?, ?)",
                      (org, conv, int(root), reply["seq"], int(root), reply["seq"], *values))
            new += 1
        owner = (person(db, org, "me") or {}).get("sub") if deleted else None
    _forget_excerpts(db, owner, org, conv, deleted)
    if paths:
        sweep_files(db, org)
    head = page.get("root")
    if isinstance(head, dict) and head.get("seq") == int(root):
        replace_message(db, org, conv, head, asked=asked)
    return new


def mine(db: DB, org: str, conv: str, sub: str, client_ids: list[str]) -> set[str]:
    """Which of ``client_ids`` a cached message of ``sub``'s carries: the server echoes a message's
    idempotency key to its sender, so the row that sent it is no longer pending."""
    if not sub or not client_ids:
        return set()
    marks = ",".join("?" * len(client_ids))
    rows = db.conn.execute(f"SELECT json_extract(message, '$.client_id') FROM chat_messages WHERE org=? AND conv=? "
                           f"AND by_sub=? AND kind='message' AND message!='' "
                           f"AND json_extract(message, '$.client_id') IN ({marks})", (org, conv, sub, *client_ids))
    return {r[0] for r in rows}


def removals(db: DB, org: str) -> int:
    """How many conversation removals the cache has applied for ``org``: read before a bootstrap is
    requested, and given to ``save_bootstrap`` as ``read_at``."""
    return int((person(db, org, "removed") or {}).get("gen") or 0)


def removed_since(db: DB, org: str, conv: str, read_at: int) -> bool:
    """Check a pending removal before the link has applied the bootstrap's membership changes."""
    marks = _removed(db.conn, org)
    return int((marks.get("convs") or {}).get(conv, 0)) > read_at


def _mute_receipts(c: sqlite3.Connection, org: str) -> dict[tuple[str, str], int]:
    """Last mute delivery per person and conversation. The bootstrap will identify the person."""
    prefix = f"{org}/"
    rows = c.execute("SELECT owner, doc, MAX(seq) FROM plan_outbox WHERE kind='chat' "
                     "AND tail='/prefs' AND state='sent' AND substr(doc, 1, ?)=? "
                     "AND json_extract(payload, '$.mute_changed') GROUP BY owner, doc", (len(prefix), prefix))
    return {(owner, doc[len(prefix):]): seq for owner, doc, seq in rows}


def bootstrap_base(db: DB, org: str) -> tuple[int, dict[str, int | None], dict[tuple[str, str], int],
                                              dict[str, int], int]:
    """Removal count, conversation versions, mute receipts, read state and local profile revision."""
    read_at = removals(db, org)
    rows = db.conn.execute("SELECT conv, json_extract(row, '$.version'), read_revision "
                           "FROM chat_convs WHERE org=?", (org,))
    versions, reads = {}, {}
    for conv, version, revision in rows:
        versions[conv] = version
        reads[conv] = revision
    return read_at, versions, _mute_receipts(db.conn, org), reads, person(db, org, "me_revision") or 0


def _removed(c: sqlite3.Connection, org: str) -> dict[str, Any]:
    row = c.execute("SELECT value FROM chat_person WHERE org=? AND name='removed'", (org,)).fetchone()
    marks = json.loads(row[0]) if row and row[0] else None
    return marks if isinstance(marks, dict) else {}


def _mark_removed(c: sqlite3.Connection, org: str, conv: str) -> None:
    """A removal marker for ``conv`` at the next removal count, so a bootstrap read before it cannot
    bring the conversation back."""
    marks = _removed(c, org)
    gen = int(marks.get("gen") or 0) + 1
    convs = marks.get("convs") if isinstance(marks.get("convs"), dict) else {}
    _set(c, org, "removed", {"gen": gen, "convs": {**convs, conv: gen}})


def _pending_mutes(c: sqlite3.Connection, org: str, owner: str | None) -> dict[str, bool]:
    """Reconnect saves the bootstrap before draining the outbox. Keep each conversation's
    last queued mute or unmute, even when a thread follow was queued after it."""
    if not owner:
        return {}
    prefix = f"{org}/"
    rows = c.execute("SELECT doc, json_extract(payload, '$.muted') FROM plan_outbox "
                     "WHERE owner=? AND kind='chat' AND state='waiting' AND tail='/prefs' "
                     "AND substr(doc, 1, ?)=? ORDER BY seq", (owner, len(prefix), prefix))
    return {doc[len(prefix):]: bool(muted) for doc, muted in rows if muted is not None}


def save_bootstrap(db: DB, org: str, boot: dict, *, read_at: int | None = None,
                   versions: dict[str, int | None] | None = None,
                   receipts: dict[tuple[str, str], int] | None = None,
                   reads: dict[str, int] | None = None, me_revision: int | None = None) -> tuple[list[str], set[str]]:
    """The bootstrap's settings, person, delivery and every ``ConvRow``, in one transaction that first
    drops ended conversations and omissions present at the start of the read. Returns the
    conversations to unsubscribe from and the resulting membership in the same transaction.

    ``read_at`` is ``removals`` as it stood before the bootstrap was requested: a conversation removed
    since then is not saved again, since the bootstrap was read before the removal. Without it every
    listed conversation is saved."""
    rows = [r for r in boot.get("conversations") or [] if isinstance(r, dict) and isinstance(r.get("conv"), str)]
    live = {r["conv"]: r for r in rows if not r.get("ended_at")}
    gone, paths = [], []
    addresses = _offered_addresses(db, org)
    with db.tx() as c:
        if read_at is not None:
            marks = _removed(c, org)
            later = {conv: gen for conv, gen in (marks.get("convs") or {}).items() if int(gen) > read_at}
            for conv in [conv for conv in live if conv in later]:
                del live[conv]
                gone.append(conv)
            # A marker this bootstrap was read after has done its work: the bootstrap is the newer word.
            _set(c, org, "removed", {"gen": int(marks.get("gen") or 0), "convs": later})
        cached = {row["conv"]: row for row in c.execute(
            "SELECT conv, row, muted, read_seq, mentions, read_revision FROM chat_convs WHERE org=?", (org,))}
        saved = set(live)
        listed = {r["conv"] for r in rows}
        for conv in cached:
            if conv not in live:
                # An omission cannot revoke a channel created after this read began.
                # Explicit endings and empty event placeholders still get removed.
                if (versions is not None and conv not in versions and conv not in listed
                        and json.loads(cached[conv]["row"]).get("conv") == conv):
                    saved.add(conv)
                    continue
                _forget(c, org, conv)
                gone.append(conv)
        me = boot.get("me")
        owner = me.get("sub") if isinstance(me, dict) else None
        pending_mutes = _pending_mutes(c, org, owner)
        delivered = set()
        if owner and receipts is not None:
            delivered = {conv for (sub, conv), seq in _mute_receipts(c, org).items()
                         if sub == owner and seq != receipts.get((sub, conv))}
        for conv, r in live.items():
            if conv in cached:
                # A mention and clear can return the count to its starting value at the same
                # marker. The revision still records that the snapshot was overtaken.
                marker, count = cached[conv]["read_seq"], cached[conv]["mentions"]
                incoming_marker = int(r.get("read_seq") or 0)
                if incoming_marker < marker or (incoming_marker == marker and reads is not None
                                                and reads.get(conv) != cached[conv]["read_revision"]):
                    r = {**r, "read_seq": marker, "mentions": count}
            if conv in pending_mutes:
                r = {**r, "muted": pending_mutes[conv]}
            elif conv in cached and conv in delivered:
                # Delivery cleared the waiting payload while the server snapshot was in flight.
                r = {**r, "muted": bool(cached[conv]["muted"])}
            current = json.loads(cached[conv]["row"]) if conv in cached else {}
            version, incoming = current.get("version"), r.get("version")
            if version is not None:
                # A versionless ConvRow is authoritative only if no edit landed during this read.
                # Keep the person's fresh counts even when the channel fields are stale.
                changed = versions is not None and versions.get(conv) != version
                if (incoming is None and changed) or (incoming is not None and incoming < version):
                    r = {k: v for k, v in r.items() if k not in CONV_FIELDS}
                    r.update({k: current[k] for k in _KEPT_FIELDS if k in current})
                elif incoming is None:
                    r = {**r, "version": version}
            c.execute("INSERT INTO chat_convs (org, conv, type, row, head, read_seq, mentions, muted) "
                      "VALUES (?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT (org, conv) DO UPDATE SET type=excluded.type, "
                      "row=excluded.row, head=MAX(head, excluded.head), "
                      "read_revision=read_revision+(read_seq!=excluded.read_seq OR mentions!=excluded.mentions), "
                      "read_seq=excluded.read_seq, "
                      "mentions=excluded.mentions, muted=excluded.muted, ended_at=NULL",
                      (org, conv, str(r.get("type") or ""), json.dumps(r), int(r.get("head") or 0),
                       int(r.get("read_seq") or 0), int(r.get("mentions") or 0), 1 if r.get("muted") else 0))
            paths += _floor(c, org, conv, int(r.get("floor") or 0))
        settings = boot.get("settings") if isinstance(boot.get("settings"), dict) else {}
        # A PUT confirmed after this read began owns the profile. Keep the bootstrap's person-log head.
        if me_revision is not None and me_revision != (person(db, org, "me_revision") or 0):
            current = person(db, org, "me") or {}
            if owner and current.get("sub") == owner:
                me = {**me, **{k: v for k, v in current.items() if k != "head"}}
        _owner_changes(c, db, org, me)
        features = boot.get("features") if isinstance(boot.get("features"), list) else []
        for name, value in (("me", me), ("settings", settings), ("delivery", boot.get("delivery")),
                            ("features", [f for f in features if isinstance(f, str)]),
                            ("retention_days", settings.get("retention_days"))):
            _set(c, org, name, value)
        retired = _retire_offers(c, org, addresses)
    _finish_retired(db, org, retired)
    if gone or paths:
        sweep_files(db, org)
    return gone, saved


def _offered_addresses(db: DB, org: str) -> dict[str, str | None]:
    """The repository address of each session offered in ``org`` now, read before a change to the cache
    and outside its transaction (git is asked), for :func:`_retire_offers`."""
    out: dict[str, str | None] = {}
    for (root_id,) in db.conn.execute("SELECT root_id FROM chat_sessions WHERE org=? AND conv!=''",
                                      (org,)).fetchall():
        root = db.get_agent(root_id)
        ws = db.get_workspace(root.workspace_id) if root else None
        out[root_id] = repo_address(ws.repo_root) if ws else None
    return out


def _retire_offers(c: sqlite3.Connection, org: str, addresses: dict[str, str | None],
                   conv: str | None = None) -> list[tuple[str, str]]:
    """Inside the transaction that changes ``org``'s cache (only channel ``conv``'s, when given): each session
    offered in a channel that, as the cache now stands, no longer lets it in (the person left or was removed,
    the channel ended or was archived, its links no longer name the session's repository, or no one is signed
    in) stops being offered in that same commit. Access that comes back before the uploader looks again is a
    new offer then, starting from the transcript's end, so nothing written meanwhile is shared.

    Only the channel is cleared: the session's privacy, organization, transcript position and the status it
    sent stay, so a delete of its uploaded log is still owed when it goes private. ``addresses``:
    :func:`_offered_addresses`, read before the transaction; a session offered since, whose address is not
    known here, is retired too. Returns ``(root_id, conv)`` of each session retired."""
    me = c.execute("SELECT value FROM chat_person WHERE org=? AND name='me'", (org,)).fetchone()
    try:
        signed_in = bool((json.loads(me[0]) or {}).get("sub")) if me and me[0] else False
    except (ValueError, AttributeError):
        signed_in = False
    retired = []
    for root_id, where in c.execute("SELECT root_id, conv FROM chat_sessions WHERE org=? AND conv!='' "
                                    "AND (? IS NULL OR conv=?)", (org, conv, conv)).fetchall():
        cached = c.execute("SELECT * FROM chat_convs WHERE org=? AND conv=?", (org, where)).fetchone()
        address = addresses.get(root_id)
        if signed_in and address and cached is not None and active_channel(dict(cached)):
            try:
                links = json.loads(cached["row"] or "{}").get("links") or []
            except (ValueError, AttributeError):
                links = []
            if isinstance(links, list) and address in links:
                continue
        c.execute("UPDATE chat_sessions SET conv='' WHERE root_id=? AND org=? AND conv=?", (root_id, org, where))
        retired.append((root_id, where))
    return retired


def _finish_retired(db: DB, org: str, retired: list[tuple[str, str]]) -> None:
    """After the commit that retired them, each offer's ``finish``, as the uploader would have sent it."""
    if retired:
        from brindle.pro import session_log

        session_log.finish_retired(db, org, retired)


def set_conv_version(db: DB, org: str, conv: str, version: int) -> None:
    """The ``version`` of a ``Conv`` the server answered, kept on the cached row (a ``ConvRow`` has none),
    so the app can name the version it was showing when it changes the conversation."""
    keep_conv(db, org, conv, {"version": int(version)})


# What a ``Conv`` the server answered says of the conversation itself (never the person's side of it).
CONV_FIELDS = ("name", "topic", "state", "visibility", "links", "slack", "slack_channel", "version")
# Kept like those, but apart from them: an older bootstrap row that names it is not stripped of it.
_KEPT_FIELDS = (*CONV_FIELDS, "company")


def keep_conv(db: DB, org: str, conv: str, got: dict, *, settles: list[int] | None = None) -> bool:
    """A ``Conv`` the server answered (after a ``conv`` event, or a Slack link changed, card b2), kept on
    the cached row. A field it names replaces the cached one, and a null one is removed. Returns
    whether the answer was applied to a cached conversation. If it names links, settle the supplied
    conversation reads in the same write."""
    fields = {k: got[k] for k in _KEPT_FIELDS if k in got}
    if not fields:
        return False
    version = got.get("version")
    addresses = _offered_addresses(db, org)
    with db.tx() as c:
        kept = c.execute("UPDATE chat_convs SET row=json_patch(CASE WHEN json_valid(row) THEN row ELSE '{}' END, ?) "
                         "WHERE org=? AND conv=? AND (? IS NULL OR json_extract(row, '$.version') IS NULL "
                         "OR json_extract(row, '$.version') <= ?)",
                         (json.dumps(fields), org, conv, version, version)).rowcount > 0
        if kept and settles and "links" in got:
            settle_conv_rereads(c, org, conv, settles)
        retired = _retire_offers(c, org, addresses, conv) if kept else []
    _finish_retired(db, org, retired)
    return kept


def keep_created(db: DB, org: str, conv: dict) -> bool:
    """Cache a newly created or joined conversation from the server's ``Conv`` before its member event.
    If the event arrived first, keep the row the bootstrap wrote."""
    if not isinstance(conv.get("conv"), str):
        return False
    return db.conn.execute("INSERT INTO chat_convs (org, conv, type, row, head, floor) VALUES (?, ?, ?, ?, ?, ?) "
                           "ON CONFLICT (org, conv) DO NOTHING",
                           (org, conv["conv"], str(conv.get("type") or ""), json.dumps(conv),
                            int(conv.get("head") or 0), int(conv.get("floor") or 0))).rowcount > 0


def _set(c: sqlite3.Connection, org: str, name: str, value: Any) -> None:
    c.execute("INSERT INTO chat_person (org, name, value) VALUES (?, ?, ?) "
              "ON CONFLICT (org, name) DO UPDATE SET value=excluded.value", (org, name, json.dumps(value)))


def person(db: DB, org: str, name: str) -> Any:
    """One stored value of the person's (``cursor``, ``me``, ``settings``, ``delivery``,
    ``device_registered``, ``retention_days``, ``removed``), or None."""
    row = db.conn.execute("SELECT value FROM chat_person WHERE org=? AND name=?", (org, name)).fetchone()
    return json.loads(row[0]) if row and row[0] else None


def chat_on_orgs(db: DB) -> set[str]:
    """The organizations Team chat has come on for here and not been switched off (``on_since`` is
    kept until ``forget_org``): a local read, so a caller outside the daemon can rule chat out before
    it reads the sign-in."""
    return {r[0] for r in db.conn.execute("SELECT org FROM chat_person WHERE name='on_since'")}


def active_channel(conv: dict[str, Any] | None) -> bool:
    """Whether a cached conversation row is a channel the person is still in and that is not archived: the
    only kind whose links authorize sharing and whose offer lets a lead in. A row that can't be read is no."""
    if not conv or conv.get("ended_at") or conv.get("type") != "channel":
        return False
    try:
        got = json.loads(conv.get("row") or "{}")
    except (ValueError, TypeError):
        return False
    return isinstance(got, dict) and got.get("state", "active") == "active"


def linked_channels(db: DB, org: str, address: str | None, *, company: bool = False) -> list[str]:
    """The active channels of ``org`` the person is in (:func:`active_channel`), as cached here, whose links
    name the repository at ``address`` (sorted). Empty for no address, or one that isn't a repository address.
    A channel owed a read since a ``conv`` event (``CONV_REREAD``) is left out: its links may have changed
    and the cached ones are unknown until the read succeeds, a restart included.

    The organization's company channel (``company`` on its row, everyone is in it) is left out, so no
    session's progress goes there; only :func:`repo_link_state` asks for it."""
    return sorted(conv for conv, owed in _matching_channels(db, org, address, company=company) if not owed)


def _matching_channels(db: DB, org: str, address: str | None, *, company: bool) -> Iterator[tuple[str, bool]]:
    if not address or not ADDRESS.match(address):
        return
    rows = db.conn.execute("SELECT c.*, EXISTS (SELECT 1 FROM chat_rereads r "
                           "WHERE r.org=c.org AND r.conv=c.conv AND r.root=?) AS owed "
                           "FROM chat_convs c WHERE c.org=?", (CONV_REREAD, org))
    for row in rows:
        conv = dict(row)
        if not active_channel(conv):
            continue
        try:
            got = json.loads(conv.get("row") or "{}")
            links = got.get("links") or []
        except (ValueError, AttributeError):
            continue
        if got.get("company") and not company:
            continue
        if isinstance(links, list) and address in links:
            yield conv["conv"], bool(conv["owed"])


def repo_linked(db: DB, org: str | None, address: str | None) -> bool:
    """Whether the repository at ``address`` may share with ``org`` and take the org's word on it (review
    findings, the rules index, team rules, decisions): only on an explicit, current link, Team chat on here
    for ``org`` and signed in as someone (``on_since`` and ``me``), and a live channel of ``org`` the person
    is in whose links name ``address``. A link in another org, a channel linking another repository, or
    anything unknown is no link. Local reads only: never asks the server or the sign-in."""
    return repo_link_state(db, org, address) == "linked"


def repo_link_state(db: DB, org: str | None, address: str | None, *,
                    owner: str | None = None) -> Literal["linked", "pending", "unlinked"]:
    """A matching cached channel with a conversation read owed is pending. A confirmed link in any
    matching channel takes precedence. If supplied, owner must match the cached account."""
    if not org:
        return "unlinked"
    try:
        sub = (person(db, org, "me") or {}).get("sub")
        if not sub or (owner is not None and owner != sub) or person(db, org, "on_since") is None:
            return "unlinked"
        state = "unlinked"
        for _, owed in _matching_channels(db, org, address, company=True):
            if not owed:
                return "linked"
            state = "pending"
        return state
    except (sqlite3.Error, ValueError, AttributeError):
        return "unlinked"


class _Reads:
    """What :func:`repo_linked` reads through: a connection, without a DB's set-up."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn


def repo_linked_here(org: str | None, address: str | None) -> bool:
    """:func:`repo_linked`, read from brindle's database file read-only, for a caller with no DB at hand
    (a profile lookup). No database, or one that can't be read, is no link."""
    from brindle.config import db_path

    path = db_path()
    if not org or not address or not path.exists():
        return False
    try:
        conn = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)
    except sqlite3.Error:
        return False
    try:
        conn.row_factory = sqlite3.Row
        return repo_linked(_Reads(conn), org, address)  # type: ignore[arg-type]
    finally:
        conn.close()


OWNER_TOKEN = "owner_token"     # a new random value each time another account signs in to the organization


def _owner_changes(c: sqlite3.Connection, db: DB, org: str, me: Any) -> None:
    """Before ``me`` is written, in its transaction: another account signed in gets a new ``OWNER_TOKEN``, in
    the database every process shares, so what was made for the account before (``session_log._account``)
    is known stale even once that account is back with the same channels.
    Random rather than counted: ``forget_org`` drops it, and a count started again could repeat."""
    try:
        before = person(db, org, "me")
    except ValueError:
        before = None
    old = before.get("sub") if isinstance(before, dict) else None
    new = me.get("sub") if isinstance(me, dict) else None
    if old != new:
        _set(c, org, OWNER_TOKEN, uuid.uuid4().hex)
    old_photo = before.get("photo") if isinstance(before, dict) else None
    new_photo = me.get("photo") if isinstance(me, dict) else None
    # A later removal can return to a null version. Do not revive an old refusal.
    if old != new or old_photo != new_photo:
        c.execute("DELETE FROM chat_person WHERE org=? AND name='photo_unshared'", (org,))


def owner_token(db: DB, org: str) -> str | None:
    """``org``'s ``OWNER_TOKEN``: None until another account first signs in after this was kept."""
    try:
        token = person(db, org, OWNER_TOKEN)
    except ValueError:
        return None
    return token if isinstance(token, str) else None


def set_person(db: DB, org: str, name: str, value: Any) -> None:
    with db.tx() as c:
        if name == "me":
            _owner_changes(c, db, org, value)
        _set(c, org, name, value)
        if name == "me":
            _set(c, org, "me_revision", (person(db, org, "me_revision") or 0) + 1)


def replace_pending_photo(db: DB, photo: str | None, account: tuple[str, str]) -> None:
    """A newer edit replaces the one account-scoped photo delivery in flight."""
    with db.tx() as c:
        c.execute("DELETE FROM chat_person WHERE name IN ('photo_pending', 'photo_unshared')")
        org, sub = account
        _set(c, org, "photo_pending", {"sub": sub, "image": photo})


def finish_photo(db: DB, org: str, me: dict | None = None, *, refused: dict | None = None) -> None:
    with db.tx() as c:
        if me is not None:
            _set(c, org, "me", me)
            _set(c, org, "me_revision", (person(db, org, "me_revision") or 0) + 1)
        c.execute("DELETE FROM chat_person WHERE org=? AND name='photo_pending'", (org,))
        if refused is not None:
            _set(c, org, "photo_unshared", refused)


def read_through(db: DB, org: str, conv: str, seq: int) -> int:
    """Trim trailing reaction events from a read marker while keeping the full sync cursor."""
    row = db.conn.execute("SELECT kind FROM chat_messages WHERE org=? AND conv=? AND thread=0 AND seq=?",
                          (org, conv, seq)).fetchone()
    if row is None or row["kind"] != "reaction":
        return seq
    return db.conn.execute(
        "SELECT COALESCE(MAX(seq), 0) FROM chat_messages WHERE org=? AND conv=? AND thread=0 "
        "AND seq<? AND kind!='reaction'", (org, conv, seq)).fetchone()[0]


def advance_local_read(db: DB, org: str, conv: str, seq: int) -> int | None:
    """Return the marker to queue if it advanced. Only reaching the current head proves
    there are no mentions left. At an unchanged marker keep the server's count."""
    conv_state = conv_row(db, org, conv)
    if not conv_state:
        return None
    head = int(conv_state["head"])
    seq = read_through(db, org, conv, min(seq, head))
    read_head = read_through(db, org, conv, head)
    row = db.conn.execute("UPDATE chat_convs SET read_seq=?, "
                          "mentions=CASE WHEN ?>=? THEN 0 ELSE mentions END, read_revision=read_revision+1 "
                          "WHERE org=? AND conv=? AND read_seq<? RETURNING read_seq",
                          (seq, seq, read_head, org, conv, seq)).fetchone()
    return row[0] if row else None


def set_read(db: DB, org: str, conv: str, read_seq: int, mentions: int) -> bool:
    """A server read marker and the mentions past it (a ``read`` person event): the
    marker only moves forward; at the same marker the count is the newer word (a mention since, c2).
    Whether anything changed."""
    with db.tx() as c:
        return c.execute("UPDATE chat_convs SET read_seq=?, mentions=?, read_revision=read_revision+1 "
                         "WHERE org=? AND conv=? "
                         "AND (read_seq<? OR (read_seq=? AND mentions!=?))",
                         (int(read_seq), int(mentions), org, conv, int(read_seq), int(read_seq),
                          int(mentions))).rowcount > 0


def set_muted(db: DB, org: str, conv: str, muted: bool) -> bool:
    """The person muted or unmuted a conversation (card c2). Whether it changed."""
    return db.conn.execute("UPDATE chat_convs SET muted=? WHERE org=? AND conv=? AND muted!=?",
                           (1 if muted else 0, org, conv, 1 if muted else 0)).rowcount > 0


# -- retention and deletion (section 5.15) -----------------------------------------------------------


def _forget(c: sqlite3.Connection, org: str, conv: str) -> None:
    """A conversation's rows, inside the caller's transaction; its waiting outbox rows become refused."""
    from brindle import plan_outbox

    _queue_folder(c, org, conv)
    for table in ("chat_convs", "chat_messages", "chat_files", "chat_rereads", "chat_owed_mail"):
        c.execute(f"DELETE FROM {table} WHERE org=? AND conv=?", (org, conv))
    plan_outbox.refuse_chat(c, f"{org}/{conv}")
    _mark_removed(c, org, conv)


def forget_conv(db: DB, org: str, conv: str) -> None:
    """The person left or was removed: the conversation's rows and its file folder, and any session's offer
    in it (:func:`_retire_offers`)."""
    with db.tx() as c:
        _forget(c, org, conv)
        retired = _retire_offers(c, org, {}, conv)
    _finish_retired(db, org, retired)
    sweep_files(db, org)


def apply_floor(db: DB, org: str, conv: str, floor: int) -> None:
    with db.tx() as c:
        paths = _floor(c, org, conv, floor)
    if paths:
        sweep_files(db, org)


def apply_delete(db: DB, org: str, conv: str, seq: int, thread: int = 0) -> None:
    with db.tx() as c:
        paths = _delete(c, org, conv, seq, thread)
        owner = (person(db, org, "me") or {}).get("sub")
    _forget_excerpts(db, owner, org, conv, [(thread, seq)])
    if paths:
        sweep_files(db, org)


def retention_cutoff(days: int | None, now: float) -> int | None:
    return int(now - days * DAY) if isinstance(days, (int, float)) and days > 0 else None


def apply_retention(db: DB, org: str, days: int, now: float) -> int:
    """Everything older than the organization's retention, with no server call, so an offline machine
    still honours it. How many messages were deleted."""
    from brindle import plan_outbox

    with db.tx() as c:
        # Delivered receipts nothing reads again hold no content: they go a day after sending, whatever
        # the policy (an organization with none would otherwise keep every automatic update for good).
        plan_outbox.prune_sent(c, f"{org}/", now - DAY, display_before=now - 120)
    before = retention_cutoff(days, now)
    if before is None:
        sweep_files(db, org)
        return 0
    with db.tx() as c:
        _drop_files(c, org, "at>0 AND at<?", (before,))
        # A file the message JSON never names (a sent upload whose thread was not fetched) expires by its own stamp.
        c.execute("DELETE FROM chat_files WHERE org=? AND at>0 AND at<?", (org, before))
        # A row from before the stamp existed (at=0) is dated by the thread pointer its upload is bound to
        # (read before the messages below go), else by its bytes' modification time.
        for file, conv, thread, seq, path in c.execute(
                "SELECT file, conv, thread, seq, path FROM chat_files WHERE org=? AND at=0 AND path!=''",
                (org,)).fetchall():
            stamp = None
            if thread:
                stamp = c.execute("SELECT MAX(at) FROM chat_messages WHERE org=? AND conv=? AND kind='thread' "
                                  "AND thread=0 AND root=? AND thread_seq=? AND at>0",
                                  (org, conv, thread, seq)).fetchone()[0]
            if stamp is None:
                try:
                    stamp = Path(path).stat().st_mtime
                except OSError:
                    continue
            if stamp < before:
                c.execute("DELETE FROM chat_files WHERE org=? AND file=?", (org, file))
        gone = c.execute("DELETE FROM chat_messages WHERE org=? AND at>0 AND at<?", (org, before)).rowcount
        # Staged copies no message will send (a post never sent, or a discarded one) expire with the rest.
        plan_outbox.sweep_abandoned_files(c, f"{org}/", before)
    sweep_files(db, org)
    return gone


def _keep_legacy_heads(db: DB, org: str) -> None:
    """An upgrade can go straight to sign-out before a single append records a device head."""
    # Once any device has a record, uploaded_seq is only a mirror and may belong to another device.
    legacy = db.conn.execute(
        "SELECT root_id, uploaded_seq FROM chat_sessions AS s WHERE org=? AND uploaded_seq>0 "
        "AND NOT EXISTS (SELECT 1 FROM chat_log_heads WHERE root_id=s.root_id)", (org,)).fetchall()
    if not legacy:
        return
    try:
        me = person(db, org, "me")
        marker = person(db, org, "device_registered")
    except (TypeError, ValueError):
        return  # An unreadable identity must not prevent cache removal.
    owner = me.get("sub") if isinstance(me, dict) else None
    if not isinstance(owner, str) or not owner:
        return
    if marker is None:
        # Registration is best effort. Use the same identity as authenticated requests,
        # without creating a new key or blocking sign-out if the old one is gone.
        from brindle.pro import audit_chain

        try:
            device = device_id(create=False)
        except (OSError, RuntimeError, audit_chain.AuditError):
            return
    else:
        registered, _, device = marker.rpartition(":") if isinstance(marker, str) else ("", "", "")
        if registered != owner or not re.fullmatch(r"[0-9a-f]{32}", device):
            return
    db.conn.executemany(
        "INSERT INTO chat_log_heads (root_id, org, owner, device, head) VALUES (?,?,?,?,?)",
        ((root, org, owner, device, head) for root, head in legacy))


def forget_org(db: DB, org: str) -> None:
    """Team chat is off, the plan lost it, or the person left the organization: its whole cache, but for
    the ``WAS_ON`` flag."""
    from brindle import plan_outbox

    with db.tx() as c:
        _keep_legacy_heads(db, org)
        _queue_folder(c, org)
        was_on = c.execute("SELECT 1 FROM chat_person WHERE org=? AND name IN ('on_since', ?)",
                           (org, WAS_ON)).fetchone()
        for table in ("chat_convs", "chat_messages", "chat_files", "chat_rereads", "chat_owed_mail", "chat_person"):
            c.execute(f"DELETE FROM {table} WHERE org=?", (org,))
        if was_on:
            _set(c, org, WAS_ON, True)
        plan_outbox.refuse_chat(c, f"{org}/", prefix=True)
        # The owner rows above are how the next sign-in discovers unfinished
        # cleanup. Clear session data in the same commit, keeping local privacy
        # and removing tags set before a session was offered to an organization.
        private = c.execute("SELECT root_id FROM chat_sessions WHERE org=? AND private=1", (org,)).fetchall()
        c.execute("DELETE FROM chat_sessions WHERE org=?", (org,))
        c.executemany("INSERT INTO chat_sessions (root_id, private) VALUES (?, 1)", private)
        c.execute("UPDATE chat_sessions SET tag='' WHERE org='' AND tag!=''")
    sweep_files(db, org)


# -- search (c1, section 5.4) -------------------------------------------------------------------------


SEARCH_THREAD = ("only", "none")     # replies in threads only; or messages that are not replies


def search(db: DB, org: str, query: str, conv: str | None = None, sender: str | None = None,
           limit: int = 20, *, after: int | None = None, before: int | None = None,
           thread: str | None = None) -> list[dict[str, Any]]:
    """The cached messages of ``org`` that match ``query`` (built as ``kb.search`` builds its own),
    newest first: what is in the cache and nothing else, so a message not yet fetched (or a reply of
    a thread never opened) is not found. The search bar's filters (UC-15): ``conv`` (the channel),
    ``sender`` (``by.sub``), ``after`` and ``before`` (epoch seconds, ``after`` inclusive) and
    ``thread`` (one of ``SEARCH_THREAD``). Each hit: ``conv``, ``seq`` (a reply's thread sequence),
    ``root`` (a reply's root, else None), ``snippet``, ``at``, ``by``."""
    from brindle import kb

    match = kb.match_expr(query)
    if not match or limit < 1:
        return []
    sql = ("SELECT m.conv, m.thread, m.seq, m.at, m.by_kind, m.by_sub, m.message, "
           "snippet(chat_fts, 0, '', '', '…', 12) AS snippet "
           "FROM chat_fts JOIN chat_messages m ON m.rowid = chat_fts.rowid WHERE chat_fts MATCH ? AND m.org = ? "
           f"AND NOT {_TEAM_SUGGESTION}")
    args: list[Any] = [match, org]
    if conv:
        sql += " AND m.conv = ?"
        args.append(conv)
    if sender:
        sql += " AND m.by_sub = ?"
        args.append(sender)
    if after is not None:
        sql += " AND m.at >= ?"
        args.append(int(after))
    if before is not None:
        sql += " AND m.at < ?"
        args.append(int(before))
    if thread == "only":
        sql += " AND m.thread != 0"
    elif thread == "none":
        sql += " AND m.thread = 0"
    try:
        rows = db.conn.execute(sql + " ORDER BY m.at DESC, m.seq DESC LIMIT ?", (*args, int(limit))).fetchall()
    except sqlite3.OperationalError:
        # A SQLite without FTS5 has no index: nothing is found. Any other failure (a locked or full
        # database) is an error, not an empty answer.
        if db.conn.execute("SELECT 1 FROM sqlite_master WHERE name='chat_fts'").fetchone() is None:
            return []
        raise
    hits = []
    for row in rows:
        by = (json.loads(row["message"]).get("by") if row["message"] else None) or \
            {"kind": row["by_kind"], "sub": row["by_sub"]}
        hits.append({"conv": row["conv"], "seq": row["seq"], "root": row["thread"] or None,
                     "snippet": row["snippet"], "at": row["at"], "by": by})
    return hits
