"""The team half of the Inbox (brindle Pro): what the Library's per-person
feed (``GET /me/inbox``, docs/shared-designs-api.md in the web repo) reports
for the signed-in person, with read state kept per person on the server.

The daemon's watch polls the feed next to the review queue (``poll``); the
Inbox shows sign-off progress, change requests and comment threads from it (``items``) and
takes each review request's sender and read state from it (``review_row``).
A row is marked read with ``POST /me/inbox/read`` (``mark_read``): the server
keeps that per account, so a row read on one machine is read on every other.
Nothing is stored here but the last feed read for each account (the pattern
of :mod:`brindle.pro.review_queue`): a failed poll keeps what was last read.

The server already makes one item per comment thread. Sign-offs come one per
signer; the Inbox shows one progress row per design, under a key of its own
(``signoffs:<doc_id>``) that ``mark_read`` expands to the sign-offs it covers.
Every change publishes ``inbox.changed``, so the app re-reads its Inbox."""

from __future__ import annotations

import json
import logging
import threading
from collections.abc import Callable
from contextlib import AbstractContextManager, nullcontext
from sqlite3 import Connection

from brindle import bus
from brindle.db import DB
from brindle.service.dto import ChatInboxDTO, ChatSenderDTO, InboxItemDTO, PersonDTO, SignoffDTO

log = logging.getLogger(__name__)

FEED = "/me/inbox"
READ = "/me/inbox/read"
CHANGED = "inbox.changed"
NEEDS_YOU, FROM_TEAM = "needs_you", "from_team"
REVIEW, SIGNED, COMMENT = "review_requested", "signed_off", "shared_doc_comment"   # the feed's kinds
CHANGES = "changes_requested"
SHARED, ACCESS = "shared_with_you", "access_requested"
PROGRESS = "signoff_progress"       # the Inbox's own kind for a design's sign-offs ("signed_off" is the
                                    # author's local card once every sign-off is in)
WAITING_APPROVAL = "waiting_approval"  # a local, quiet row for approval I asked for
# Plan ownership (the web repo's docs/design/plan-ownership/server.md 2.5): one row per person and plan
# (ownership:<doc_id>), a newer change replacing an older one, holding who did it ("by") and the owner now.
TAKEN, RELEASED = "plan_taken", "plan_released"
ASSIGNED, MOVED, ADMIN_RELEASED = "plan_assigned", "plan_moved", "plan_admin_released"
# The owner updated a plan this person approves to match the code (plan_as_built): told, not asked. Its row
# is like the ones above, with no owner; the feed names who did it "sender".
AS_BUILT = "plan_as_built"
# Parts of a plan (brindle.plan_parts): what this person's part waited on is merged, or someone moved a
# part they held. One row per person and part (part:<doc_id>:<part_id>), naming the part.
PART_READY, PART_MOVED = "part_ready", "part_moved"
OWNERSHIP = (TAKEN, RELEASED, ASSIGNED, MOVED, ADMIN_RELEASED, AS_BUILT, PART_READY, PART_MOVED)
OWNERSHIP_REASON = {TAKEN: "Took your plan", RELEASED: "Released the plan", ASSIGNED: "Assigned to you",
                    MOVED: "Moved the plan", ADMIN_RELEASED: "An admin released the plan",
                    AS_BUILT: "Updated the plan to match the code", PART_READY: "Your part is ready to start",
                    PART_MOVED: "Moved your part"}
FEED_KINDS = (REVIEW, SIGNED, COMMENT, CHANGES, SHARED, ACCESS, *OWNERSHIP)
# Team chat (docs/design/team-chat/spec.md 5.9, card c2): rows that point at no design, each holding the
# message's organization, conversation, sequence and sender. The server's kind -> the Inbox's.
CHAT_KINDS = {"mention": "chat_mention", "direct": "chat_direct", "thread_reply": "chat_thread_reply",
              "question": "chat_question", "answer": "chat_answer", "told": "chat_told",
              "work_request": "chat_work_request", "permission": "permission", "rule_suggestion": "chat_rule_suggestion"}
CHAT_REASON = {"mention": "Mentioned you", "direct": "Sent you a message", "thread_reply": "Replied in a thread",
               "question": "Asked you", "answer": "Answered", "told": "Sent you a request",
               "work_request": "Asked for work", "permission": "Asks permission", "rule_suggestion": "Suggests a rule"}
NEW_KINDS = (PROGRESS, COMMENT, SHARED, ACCESS, *OWNERSHIP)     # Inbox kinds that only exist with the team Inbox
# Rows that ask nothing of the person: a teammate's action, or an admin's notice
# (the owner-approved Inbox lists notices under From the team). Every other kind
# waits on them, a review request among them: the plan can't go on until they review it,
# and a plan assigned to them: it is theirs to build now.
TEAM_KINDS = (PROGRESS, WAITING_APPROVAL, COMMENT, SIGNED, SHARED, CHANGES, "org_notice", "plan_approved",
              "plan_compared", TAKEN, RELEASED, MOVED, ADMIN_RELEASED, AS_BUILT, PART_MOVED)
MAX_KEYS = 200                      # per POST /me/inbox/read

_lock = threading.Lock()
_seen: dict[str, list[dict]] = {}      # account sub -> the feed rows as last read
_expired_before: dict[tuple[str, str], int] = {}  # (account, org) -> last message retention cutoff
_deleted: set[tuple[str, str, str, int, int]] = set()  # account, org, conversation, thread, sequence
_thread_reads: dict[tuple[str, str, str, int], int] = {}  # (account, org, conv, root) -> highest read thread_seq
_read_versions: dict[str, int] = {}   # acknowledgements and removals since a feed request began
_polls_begun = 0                      # feed reads begun, in order (any account)
_polls_applied: dict[str, int] = {}   # account sub -> the newest begun read whose rows were kept


def group(kind: str, share_role: str | None = None, chat: ChatInboxDTO | None = None) -> str:
    """The Inbox group a row belongs in."""
    # A chat row waits on the person while its question, work request or permission is open; once it is
    # answered it is news from the team.
    if chat is not None:
        return NEEDS_YOU if chat.waiting else FROM_TEAM
    # The share panel uses Comment to invite feedback. Reviewers have their
    # own waiting row from the review queue, which clears when they act.
    if kind == SHARED and share_role == "comment":
        return NEEDS_YOU
    return FROM_TEAM if kind in TEAM_KINDS else NEEDS_YOU


def person(raw: object) -> PersonDTO | None:
    """A feed person (``{sub, name}``), or a bare account id."""
    if isinstance(raw, str) and raw:
        return PersonDTO(sub=raw)
    if isinstance(raw, dict) and isinstance(raw.get("sub"), str) and raw["sub"]:
        name = raw.get("name")
        return PersonDTO(sub=raw["sub"], name=name if isinstance(name, str) and name else None)
    return None


def _int(raw: object, default: int = 0) -> int:
    return raw if isinstance(raw, int) and not isinstance(raw, bool) else default


_unattributed: set[str] = set()     # chat rows already logged as having no organization


def _text(raw: object) -> str | None:
    return raw if isinstance(raw, str) and raw else None


def _chat_row(r: dict) -> dict | None:
    """A Team chat row: its key, organization and conversation, with the message's sequence, root and
    sender (the server's ``from``). A row naming no organization is dropped, never taken to be the
    current one's: a person can belong to more than one."""
    key, org, conv = _text(r.get("item_key")), _text(r.get("org")), _text(r.get("conv"))
    if key is None or conv is None:
        return None
    if org is None:
        if key not in _unattributed:
            _unattributed.add(key)
            log.warning("brindle: a Team chat Inbox row names no organization; not shown (%s)", key)
        return None
    request, session, perm = _text(r.get("request")), _text(r.get("session")), _text(r.get("id"))
    # Fallback, to remove once every server sends `request`, `session` and `id` (they arrived together):
    # read them from the key, chat-req:<request> and chat-perm:<session>:<id>.
    parts = key.split(":")
    if r["kind"] == "work_request" and request is None and parts[0] == "chat-req" and len(parts) == 2:
        request = parts[1]
    if r["kind"] == "permission" and parts[0] == "chat-perm" and len(parts) == 3:
        session, perm = session or parts[1], perm or parts[2]
    sender = r.get("from") if isinstance(r.get("from"), dict) else {}
    seq, root, reply = r.get("seq"), r.get("root"), r.get("thread_seq")
    role = r.get("request_role")
    chat = ChatInboxDTO(
        request_role=role if role in ("assignee", "sender") else None,
        key=key, org=org, conv=conv, conv_name=_text(r.get("conv_name")),
        seq=seq if _int(seq, -1) >= 0 else None, root=root if _int(root) > 0 else None,
        thread_seq=reply if _int(reply) > 0 else None,
        sender=ChatSenderDTO(kind=_text(sender.get("kind")) or "person", sub=_text(sender.get("sub")),
                             handle=_text(sender.get("handle")), tag=_text(sender.get("tag"))),
        sender_kind=_text(r.get("sender_kind")) or "person", count=max(_int(r.get("count"), 1), 1),
        waiting=r.get("waiting") is True, request=request,
        offer=r["offer"] if request and r.get("offer") in ("plan", "part") and not r.get("via") else None,
        via=_text(r.get("via")) if request or r["kind"] == "told" else None, session=session, id=perm,
        suggestion=_text(r.get("suggestion")))
    return {"kind": r["kind"], "key": key, "read": r.get("read") is True, "created_at": _int(r.get("created_at")),
            "at": _int(r.get("at")) or _int(r.get("created_at")),
            "excerpt": _text(r.get("excerpt")) or "", "chat": chat.model_dump()}


def _rows(raw: object) -> list[dict]:
    """The usable feed rows: a known kind, a key and the doc they are about (a Team chat row: the
    conversation it is in)."""
    rows = raw.get("items") if isinstance(raw, dict) else None
    out = []
    for r in rows if isinstance(rows, list) else []:
        if isinstance(r, dict) and r.get("kind") in CHAT_KINDS and r.get("conv") is not None:
            if (found := _chat_row(r)) is not None:
                out.append(found)
            continue
        if not isinstance(r, dict) or r.get("kind") not in FEED_KINDS:
            continue
        doc, key = r.get("doc_id"), r.get("item_key")
        if not isinstance(doc, str) or not doc or not isinstance(key, str) or not key:
            continue
        title = r.get("title")
        row = {"kind": r["kind"], "key": key, "doc_id": doc, "read": r.get("read") is True,
               "title": title if isinstance(title, str) and title else "Plan",
               "created_at": _int(r.get("created_at"))}
        if r["kind"] == ACCESS:
            if r.get("role") not in ("comment", "edit") or person(r.get("requester")) is None:
                continue
            row.update(requester=person(r["requester"]), role=r["role"])
        elif r["kind"] in OWNERSHIP:
            row.update(by=person(r.get("sender" if r["kind"] == AS_BUILT else "by")), owner=person(r.get("owner")))
            if r["kind"] in (PART_READY, PART_MOVED):
                row["part"] = _text(r.get("part"))
                if row["part"] is None:
                    continue
        elif r["kind"] in (REVIEW, SHARED):
            row["sender"] = person(r.get("sender"))
            count = r.get("decision_count")
            row["decision_count"] = count if type(count) is int and count >= 0 else None
            if r["kind"] == SHARED:
                role = r.get("role")
                row["share_role"] = role if role in ("view", "comment", "edit", "reviewer") else None
        elif r["kind"] == SIGNED:
            waiting = r.get("waiting")
            row.update(rev=_int(r.get("rev")), signer=person(r.get("signer")), signed=_int(r.get("signed")),
                       required=_int(r.get("required")),
                       waiting=[p for p in map(person, waiting if isinstance(waiting, list) else []) if p])
        else:
            if not isinstance(r.get("thread_id"), int):
                continue
            excerpt = r.get("excerpt")
            row.update(thread_id=r["thread_id"], suggestion=r.get("suggestion") is True,
                       author=person(r.get("author")), excerpt=excerpt if isinstance(excerpt, str) else "",
                       count=max(_int(r.get("count"), 1), 1))
        out.append(row)
    return out


def poll(db: DB, *, client=None, store=None, signed=None,
         guard: Callable[[], AbstractContextManager[bool]] | None = None) -> bool:
    """Read the signed-in account's feed (``review_queue.account``) and
    remember it under that account. True, with ``inbox.changed`` published,
    when it differs from the last read; a failed read keeps the last one. The
    chat link reads on the server's ``inbox`` event while the watch's own poll
    may be in flight: a read begun before one already kept is older than it,
    and dropped. ``guard`` is held while the answer is kept and published (never
    over the network); it yields False when the caller no longer wants it."""
    global _polls_begun
    from brindle import plan_outbox
    from brindle.pro import review_queue

    try:
        if signed is None:
            signed = review_queue.account(client, store)
        if signed is None:
            return False
        client, sub, token = signed
        with _lock:
            version = _read_versions.get(sub, 0)
            _polls_begun += 1
            ticket = _polls_begun
        status, body = client.call("GET", FEED, None, token=token)
    except Exception:  # noqa: BLE001 - offline or refused: keep what we have; the next pass tries again
        log.debug("brindle: couldn't read the team inbox", exc_info=True)
        return False
    if status != 200:
        return False
    rows = _rows(body)
    reopened = _resolved_offer_refusals(db, sub, rows, client, token)
    cleared = []
    with guard() if guard else nullcontext(True) as wanted:
        with _lock:
            # A late feed must not undo a read acknowledgement or restore a removed conversation.
            if not wanted or version != _read_versions.get(sub, 0) or ticket < _polls_applied.get(sub, 0):
                return False
            _polls_applied[sub] = ticket
            # Check at installation time, including for a feed already in flight when the sweep ran.
            rows = _retained(sub, rows)
            previous = _seen.get(sub)
            threads = _change_threads(rows)
            if threads and (previous is None or threads != _change_threads(previous)):
                with db.tx() as c:
                    # A recovered share can be linked after its objections have reached the feed.
                    c.executemany(
                        "INSERT OR IGNORE INTO inbox_team_changes (owner, doc_id, thread_id)"
                        " SELECT ?, ?, ? WHERE NOT EXISTS (SELECT 1 FROM inbox_dismissed WHERE key=?)",
                        ((sub, doc, thread, _handled_change_key(sub, doc, thread)) for doc, thread in threads))
            changed = previous != rows
            given = [(sub, r["doc_id"], r["created_at"]) for r in rows if r["kind"] == ASSIGNED and r["doc_id"]
                     and (r["owner"] is None or r["owner"].sub == sub)]
            if changed and given:
                with db.tx() as c:      # for task_plan_questions.drain: only a newer giving is new
                    c.executemany(
                        "INSERT INTO task_link_due (account, task_doc, given_at) VALUES (?,?,?) ON CONFLICT"
                        " (account, task_doc) DO UPDATE SET given_at=excluded.given_at, state='new'"
                        " WHERE excluded.given_at>given_at", given)
            _seen[sub] = rows
            for chat, receipt in reopened:
                if plan_outbox.clear_stopped_plan_offer(db, sub, receipt):
                    cleared.append(chat)
        for chat in cleared:
            bus.publish(db, "chat.changed", org=chat["org"], conv=chat["conv"], what="request",
                        request=chat["request"])
        changed = changed or bool(cleared)
        if changed:
            bus.publish(db, CHANGED)
    return changed


def _resolved_offer_refusals(db: DB, sub: str, rows: list[dict], client, token) -> list[tuple[dict, dict]]:
    """Recheck blocked offers on the existing Library refresh, under the feed's account."""
    from brindle import plan_outbox
    from brindle.pro import shared_docs

    availability = {}
    resolved = []
    for row in rows:
        if row["kind"] != "work_request" or not (chat := row.get("chat")) or not chat["request"] or chat["via"]:
            continue
        receipt = plan_outbox.refused_act(db, sub, f"{chat['org']}/{chat['conv']}", chat["request"])
        if not plan_outbox.stopped_plan_offer(receipt):
            continue
        if not chat["waiting"]:
            resolved.append((chat, receipt))
            continue
        plan = receipt["body"].get("plan")
        if not isinstance(plan, str) or not plan:
            continue
        key = chat["org"], plan
        if key not in availability:
            try:
                status, design = client.call("GET", shared_docs._path(plan), None, token=token)
            except Exception:  # noqa: BLE001 - keep the refusal when the Library couldn't be read
                status, design = None, {}
            block = design.get("ownership") if status == 200 and isinstance(design, dict) else None
            eligible_owner = None
            can = block.get("can") if isinstance(block, dict) else None
            owner = block.get("owner") if isinstance(block, dict) else None
            if isinstance(owner, dict) and not block.get("build") and not block.get("awaiting_owner_sync"):
                latest, rev = design.get("latest_version"), design.get("rev")
                versions = design.get("versions")
                # Ordinary Take covers unowned plans. For an owned plan, require the
                # current approved revision and the offer's own sender below.
                if (type(latest) is int and type(rev) is int and isinstance(versions, list)
                        and any(isinstance(version, dict) and version.get("version") == latest
                                and version.get("rev") == rev and version.get("state") == "approved"
                                for version in versions)):
                    eligible_owner = owner.get("id")
            can_take = isinstance(block, dict) and "owner" in block and owner is None and not block.get("build") \
                and isinstance(can, dict) and can.get("take") is True
            availability[key] = can_take, eligible_owner
        can_take, eligible_owner = availability[key]
        if can_take or (eligible_owner and eligible_owner == receipt["body"].get("sender")):
            resolved.append((chat, receipt))
    return resolved


def _message_chat(row: dict) -> dict | None:
    return None if row["kind"] in ("work_request", "permission") else row.get("chat")


def _retained(sub: str, rows: list[dict]) -> list[dict]:
    return [r for r in rows if not (chat := _message_chat(r))
            or (not 0 < r["at"] < _expired_before.get((sub, chat["org"]), 0)
                and (sub, chat["org"], chat["conv"], chat["root"] or 0, chat["seq"]) not in _deleted)]


def forget_message(db: DB, sub: str, org: str, conv: str, root: int, seq: int) -> None:
    """Fence even a first feed still in flight. The app may hold an older snapshot than ours."""
    key = sub, org, conv, root, seq
    with _lock:
        if key in _deleted:
            return
        _deleted.add(key)
        if sub in _seen:
            _seen[sub] = _retained(sub, _seen[sub])
    bus.publish(db, CHANGED, deleted_message={"sub": sub, "org": org, "conv": conv, "root": root, "seq": seq})


def expire_messages(db: DB, sub: str, org: str, before: int) -> None:
    """An excerpt can outlive its message or arrive without it, even after a sweep."""
    with _lock:
        _expired_before[sub, org] = max(before, _expired_before.get((sub, org), 0))
        rows = _seen.get(sub, [])
        kept = _retained(sub, rows)
        if len(kept) == len(rows):
            return
        _seen[sub] = kept
    bus.publish(db, CHANGED)


def forget_conv(db: DB, sub: str, org: str, conv: str | None) -> None:
    """Evict one conversation's excerpts, or the whole org's on reset.
    Work and permission requests have their own lifetimes."""
    with _lock:
        # Even the first poll for this account could be carrying a message from before removal.
        _read_versions[sub] = _read_versions.get(sub, 0) + 1
        for key in [k for k in _thread_reads if k[0] == sub and k[1] == org and (conv is None or k[2] == conv)]:
            del _thread_reads[key]
        rows = _seen.get(sub, [])
        kept = [r for r in rows if not (chat := _message_chat(r)) or chat["org"] != org
                or (conv is not None and chat["conv"] != conv)]
        if len(kept) == len(rows):
            return
        _seen[sub] = kept
    bus.publish(db, CHANGED)


def _conv_read_seqs(db: DB | None, sub: str, orgs: set[str]) -> dict[tuple[str, str], int]:
    """Cached conversation read positions for ``sub``'s organizations."""
    if db is None or not orgs:
        return {}
    from brindle import chat_cache

    out: dict[tuple[str, str], int] = {}
    for org in orgs:
        if (chat_cache.person(db, org, "me") or {}).get("sub") != sub:
            continue
        for row in db.conn.execute("SELECT conv, read_seq FROM chat_convs "
                                   "WHERE org=? AND ended_at IS NULL", (org,)):
            out[(org, row["conv"])] = int(row["read_seq"] or 0)
    return out


ThreadLookup = tuple[str, str, int, int, int, str, str]


def _thread_lookup_key(r: dict) -> ThreadLookup | None:
    if "chat" not in r or r["kind"] not in ("mention", "direct"):
        return None
    chat = r["chat"]
    if chat.get("waiting") or chat.get("root") is None or chat.get("thread_seq"):
        return None
    sender = chat.get("sender") if isinstance(chat.get("sender"), dict) else {}
    return (
        chat["org"], chat["conv"], int(chat.get("seq") or 0), int(chat["root"]),
        int(r.get("at") or 0), str(sender.get("sub") or ""), str(r.get("excerpt") or ""),
    )


def _resolve_thread_seqs(db: DB | None, sub: str,
                         lookups: set[ThreadLookup]) -> dict[ThreadLookup, int]:
    """Resolve an older server's thread mention to its reply ``thread_seq`` from cached
    conversation pointers (``thread=0``) or cached thread replies (``thread=root``)."""
    if db is None or not lookups:
        return {}
    from brindle import chat_cache

    owned = {item[0] for item in lookups if (chat_cache.person(db, item[0], "me") or {}).get("sub") == sub}
    if not owned:
        return {}
    out: dict[ThreadLookup, int] = {}
    for item in lookups:
        org, conv, seq, root, at, by_sub, excerpt = item
        if org not in owned:
            continue
        if seq > 0:
            row = db.conn.execute("SELECT thread_seq FROM chat_messages WHERE org=? AND conv=? AND thread=0 "
                                  "AND seq=? AND root=?", (org, conv, seq, root)).fetchone()
            if row and type(row["thread_seq"]) is int and row["thread_seq"] > 0:
                out[item] = row["thread_seq"]
                continue
        if at > 0 and by_sub:
            rows = db.conn.execute(
                "SELECT seq, message FROM chat_messages WHERE org=? AND conv=? AND thread=? "
                "AND deleted=0 AND at=? AND by_sub=?", (org, conv, root, at, by_sub)).fetchall()
            prefix = excerpt.rstrip("…")
            matches = []
            for row in rows:
                if prefix:
                    try:
                        text = json.loads(row["message"] or "{}").get("text") or ""
                    except ValueError:
                        text = ""
                    if not isinstance(text, str) or not text.startswith(prefix):
                        continue
                if type(row["seq"]) is int and row["seq"] > 0:
                    matches.append(row["seq"])
            if len(matches) == 1:
                out[item] = matches[0]
    return out


def has_unresolved_chat_read(sub: str | None, org: str, conv: str, root: int | None = None) -> bool:
    """Whether ``sub`` has an unread mention/DM in ``(org, conv, root)`` whose read state
    depends on the server's authoritative Inbox feed (sequence-less DM, or thread mention missing thread_seq)."""
    if not sub:
        return False
    with _lock:
        for r in _seen.get(sub, []):
            if r["read"] or r["kind"] not in ("mention", "direct"):
                continue
            chat = r.get("chat")
            if not chat or chat.get("waiting") or chat.get("org") != org or chat.get("conv") != conv:
                continue
            if root is not None:
                if chat.get("root") == root and not chat.get("thread_seq"):
                    return True
            elif chat.get("root") is None and r["kind"] == "direct" and not chat.get("seq"):
                return True
    return False


def note_conv_read(db: DB, sub: str, org: str, conv: str, read_seq: int) -> None:
    """Publish inbox.changed when a conversation's read marker covers a sequenced unread mention or DM.
    Sequence-less DMs wait on authoritative server feed refresh (``has_unresolved_chat_read``)."""
    with _lock:
        covered = any(
            not r["read"] and r["kind"] in ("mention", "direct")
            and (chat := r.get("chat")) and not chat.get("waiting")
            and chat.get("org") == org and chat.get("conv") == conv
            and chat.get("root") is None and chat.get("seq") and chat["seq"] <= read_seq
            for r in _seen.get(sub, [])
        )
    if covered:
        bus.publish(db, CHANGED)


def note_thread_read(db: DB, sub: str, org: str, conv: str, root: int, read_seq: int) -> None:
    """Record a thread read position and publish inbox.changed if it covers an unread mention."""
    key = (sub, org, conv, root)
    with _lock:
        prev = _thread_reads.get(key, 0)
        if read_seq <= prev:
            return
        _thread_reads[key] = read_seq
        explicit = []
        unresolved: set[ThreadLookup] = set()
        for r in _seen.get(sub, []):
            if r["read"] or r["kind"] not in ("mention", "direct"):
                continue
            chat = r.get("chat")
            if not chat or chat.get("waiting") or chat.get("org") != org or chat.get("conv") != conv:
                continue
            if chat.get("root") != root:
                continue
            if chat.get("thread_seq"):
                explicit.append(chat["thread_seq"])
            elif (lookup := _thread_lookup_key(r)) is not None:
                unresolved.add(lookup)
    covered = any(tseq <= read_seq for tseq in explicit)
    if not covered and unresolved:
        resolved = _resolve_thread_seqs(db, sub, unresolved)
        covered = any(tseq <= read_seq for tseq in resolved.values())
    if covered:
        bus.publish(db, CHANGED)


def _chat_read_in_conv(r: dict, chat: ChatInboxDTO, sub: str,
                       read_seqs: dict[tuple[str, str], int],
                       thread_reads: dict[tuple[str, str, str, int], int]) -> bool:
    if r["read"] or r["kind"] not in ("mention", "direct") or chat.waiting:
        return r["read"]
    if chat.root is not None:
        if not chat.thread_seq:
            return False
        return thread_reads.get((sub, chat.org, chat.conv, chat.root), 0) >= chat.thread_seq
    return bool(chat.seq and read_seqs.get((chat.org, chat.conv), 0) >= chat.seq)


def _change_threads(rows: list[dict]) -> set[tuple[str, int]]:
    return {(r["doc_id"], r["thread_id"]) for r in rows if r["kind"] == CHANGES}


def _handled_change_key(owner: str, doc_id: int | str | None, thread_id: int) -> str:
    return json.dumps(["handled_plan_change", owner, doc_id, thread_id])


def remember_handled_changes(c: Connection, plan_id: str) -> None:
    """Retire the objections seen before the plan was sent back or revised."""
    share = c.execute("SELECT owner, doc_id FROM plan_shares WHERE plan_id=? AND doc_id IS NOT NULL", (plan_id,)).fetchone()
    if share is None:
        return
    owner, doc = share["owner"], share["doc_id"]
    rows = c.execute("SELECT thread_id FROM inbox_team_changes WHERE owner=? AND doc_id=?", (owner, doc))
    c.executemany("INSERT OR IGNORE INTO inbox_dismissed (key) VALUES (?)",
                  ((_handled_change_key(owner, doc, r["thread_id"]),) for r in rows))
    c.execute("DELETE FROM inbox_team_changes WHERE owner=? AND doc_id=?", (owner, doc))


def change_was_handled(db: DB, owner: str, doc_id: int | str | None, thread_id: int | None) -> bool:
    return thread_id is not None and db.conn.execute(
        "SELECT 1 FROM inbox_dismissed WHERE key=?", (_handled_change_key(owner, doc_id, thread_id),)
    ).fetchone() is not None


def _signoffs(rows: list[dict]) -> dict[str, list[dict]]:
    """Each design's sign-off rows, newest first. Times are whole seconds and the
    Library orders a tie by key, not by when each was signed: within one
    revision and second, the one with more signatures is the later."""
    out: dict[str, list[dict]] = {}
    for r in rows:
        if r["kind"] == SIGNED:
            out.setdefault(r["doc_id"], []).append(r)
    for found in out.values():
        found.sort(key=lambda r: (-r["rev"], -r["created_at"], -r["signed"]))
    return out


def _progress_key(doc_id: str) -> str:
    return f"signoffs:{doc_id}"


def mark_read(db: DB, keys: list[str], *, expected_sub: str | None = None, client=None, store=None) -> list[str]:
    """Mark the Inbox rows ``keys`` (as ``items`` and ``review_row`` give them)
    read for the signed-in account, in the Library first: a progress row's key
    stands for every sign-off it covers. Returns the keys now read; the next
    read of the feed, on any machine, shows them read."""
    from brindle.pro import auth, review_queue
    from brindle.service.errors import ServiceError

    try:
        signed = review_queue.account(client, store)
    except Exception as e:  # noqa: BLE001 - a credential that can't be used is the person's to fix
        raise ServiceError("signed_out", "sign in to brindle Pro to mark Inbox rows read", 401) from e
    if signed is None:
        raise ServiceError("signed_out", "sign in to brindle Pro to mark Inbox rows read", 401)
    client, sub, token = signed
    if expected_sub is not None and expected_sub != sub:
        raise ServiceError("account_changed", "The Inbox is signed in as another account now", 409)
    with _lock:
        groups = {_progress_key(doc): [r["key"] for r in found]
                  for doc, found in _signoffs(_seen.get(sub, [])).items()}
    wanted = {k: groups.get(k, [k]) for k in dict.fromkeys(keys)}
    server = list(dict.fromkeys(s for found in wanted.values() for s in found))
    marked: set[str] = set()
    for i in range(0, len(server), MAX_KEYS):
        try:
            status, body = client.call("POST", READ, auth.JSONBody({"item_keys": server[i:i + MAX_KEYS]}), token=token)
        except Exception as e:  # noqa: BLE001 - offline: nothing is marked here either
            raise ServiceError("unavailable", "couldn't reach the Library to mark Inbox rows read", 503) from e
        if status != 200:
            raise ServiceError("unavailable", f"the Library didn't take the read marks ({status})", 502)
        read = body.get("read") if isinstance(body, dict) else None
        marked.update(k for k in (read if isinstance(read, list) else []) if isinstance(k, str))
    with _lock:
        _read_versions[sub] = _read_versions.get(sub, 0) + 1
        for r in _seen.get(sub, []):
            if r["key"] in marked:
                r["read"] = True
    bus.publish(db, CHANGED)
    return [k for k, found in wanted.items() if found and all(s in marked for s in found)]


def review_row(sub: str | None, doc_id: str) -> dict | None:
    """The feed's review request for ``doc_id``: its key, sender and read state."""
    with _lock:
        return next((dict(r) for r in _seen.get(sub or "", [])
                     if r["kind"] == REVIEW and r["doc_id"] == doc_id), None)


def _release_reason(db: DB | None, sub: str, row: dict) -> str | None:
    """An admin release's reason, from the plan's ownership block as last synced
    to one of ``sub``'s copies here (plan_shares.review's last_release): the feed
    row holds only ids. Require the same admin and release time. A nearby
    release can belong to a different assignment of the same plan."""
    by = row["by"].sub if row.get("by") else None
    if db is None or by is None:
        return None
    found: set[str] = set()
    for share in db.conn.execute("SELECT review FROM plan_shares WHERE doc_id=? AND owner=?", (row["doc_id"], sub)):
        try:
            review = json.loads(share["review"] or "{}")
        except ValueError:
            continue
        last = review.get("last_release") if isinstance(review, dict) else None
        if not isinstance(last, dict):
            continue
        who = last.get("by")
        who = who.get("id") if isinstance(who, dict) else who
        at, reason = last.get("at"), last.get("reason")
        if who == by and row["created_at"] > 0 and not isinstance(at, bool) and at == row["created_at"] \
                and isinstance(reason, str) and reason.strip():
            found.add(reason)
    return found.pop() if len(found) == 1 else None


def items(sub: str | None, db: DB | None = None) -> list[InboxItemDTO]:
    """Sign-off progress, change requests, comments and plan-ownership notices for
    ``sub``'s Inbox, from the last feed read, newest first. Nothing for no account,
    or one never read. With ``db``, an admin release carries its reason when the
    plan's ownership has synced here."""
    if not sub:
        return []
    with _lock:
        rows = [dict(r) for r in _seen.get(sub, [])]
        thread_reads = {k: v for k, v in _thread_reads.items() if k[0] == sub}
    chat_orgs = {r["chat"]["org"] for r in rows if "chat" in r and not r["read"]
                 and r["kind"] in ("mention", "direct") and not r["chat"].get("waiting")
                 and r["chat"].get("root") is None and r["chat"].get("seq")}
    read_seqs = _conv_read_seqs(db, sub, chat_orgs)
    thread_lookups = {k for r in rows if (k := _thread_lookup_key(r)) is not None}
    resolved_thread_seqs = _resolve_thread_seqs(db, sub, thread_lookups)
    out: list[tuple[int, InboxItemDTO]] = []
    for doc, found in _signoffs(rows).items():
        newest = found[0]
        created_at = max(r["created_at"] for r in found)
        out.append((created_at, InboxItemDTO(
            kind=PROGRESS, reason=f"{newest['signed']} of {newest['required']} signed off", inbox_group=FROM_TEAM,
            doc=doc, detail=newest["title"], from_person=newest["signer"], item_key=_progress_key(doc),
            read=all(r["read"] for r in found), created_at=created_at or None,
            signoff=SignoffDTO(rev=newest["rev"], signed=newest["signed"], required=newest["required"],
                               waiting=newest["waiting"]))))
    for r in rows:
        if "chat" in r:
            chat = ChatInboxDTO.model_validate(r["chat"])
            sender = chat.sender
            if (lookup := _thread_lookup_key(r)) is not None:
                if (resolved := resolved_thread_seqs.get(lookup)) is not None:
                    chat = chat.model_copy(update={"thread_seq": resolved})
            if r["kind"] == "work_request" and chat.request and db is not None and not chat.via:
                from brindle import plan_outbox

                refused = plan_outbox.refused_act(db, sub, f"{chat.org}/{chat.conv}", chat.request)
                if plan_outbox.stopped_plan_offer(refused):
                    chat = chat.model_copy(update={"offer": "plan", "waiting": False})
            if r["kind"] == "work_request" and chat.request and db is not None:
                # The original ask can survive a waiting-state change. Activity after the
                # local decision can still be unread news from the other participant. An accept
                # whose session hasn't started, or couldn't, stays in view with its card.
                receipt = db.conn.execute(
                    "SELECT COALESCE(json_extract(payload, '$.acted_at'), sent_at) AS acted_at FROM plan_outbox "
                    "WHERE owner=? AND doc=? AND kind='request' AND state='sent' "
                    "AND tail=? AND client_id IN (?, ?, ?) AND launch IS NULL "
                    "AND (json_extract(payload, '$.launch_recorded') IS NOT 1 "
                    "OR json_extract(payload, '$.launch_finished') = 1) ORDER BY seq DESC LIMIT 1",
                    (sub, f"{chat.org}/{chat.conv}", f"/requests/{chat.request}/act", f"act-accept-{chat.request}",
                     f"act-reject-{chat.request}", f"act-delete-{chat.request}"),
                ).fetchone()
                if receipt is not None:
                    acted_at = receipt["acted_at"]
                    created_at = r["created_at"]
                    # Both times are whole seconds: one still waiting at the act's own second is the ask itself.
                    older = (created_at < int(acted_at) + chat.waiting if created_at and acted_at
                             else not created_at and chat.waiting)
                    if chat.request_role != "sender" and older:
                        continue
                    if chat.waiting:
                        chat = chat.model_copy(update={"waiting": False})
            # Their own request waits on the person when a question about it is open: asked, not asked for work.
            said = "question" if chat.waiting and chat.request_role == "sender" else r["kind"]
            offered = chat.offer if chat.request_role != "sender" else None     # not their own offer
            out.append((r["created_at"], InboxItemDTO(
                kind=CHAT_KINDS[r["kind"]], reason=f"Asked you to take this {offered}" if offered else CHAT_REASON[said],
                inbox_group=group(r["kind"], chat=chat),
                from_person=PersonDTO(sub=sender.sub) if sender and sender.sub else None, item_key=r["key"],
                read=_chat_read_in_conv(r, chat, sub, read_seqs, thread_reads),
                excerpt=r["excerpt"], detail=chat.conv_name, chat=chat,
                created_at=(r["created_at"] if chat.request else r["at"]) or r["at"] or None)))
            continue
        if r["kind"] in (SHARED, ACCESS):
            access = r["kind"] == ACCESS
            share_role = r.get("share_role")
            out.append((r["created_at"], InboxItemDTO(
                kind=r["kind"], reason=f"Asked to {r['role']}" if access else "Shared with you",
                inbox_group=group(r["kind"], share_role), doc=r["doc_id"], detail=r["title"],
                from_person=r["requester"] if access else r["sender"], item_key=r["key"], read=r["read"],
                access_role=r["role"] if access else None, share_role=share_role, created_at=r["created_at"] or None)))
            continue
        if r["kind"] in OWNERSHIP:
            out.append((r["created_at"], InboxItemDTO(
                kind=r["kind"], reason=OWNERSHIP_REASON[r["kind"]], inbox_group=group(r["kind"]),
                doc=r["doc_id"], detail=r["title"], from_person=r["by"], to_person=r["owner"], part=r.get("part"),
                item_key=r["key"], read=r["read"], created_at=r["created_at"] or None,
                # One key for every change to the plan: its time tells a newer change from one cleared.
                request_id=str(r["created_at"]),
                excerpt=_release_reason(db, sub, r) if r["kind"] == ADMIN_RELEASED else None)))
            continue
        if r["kind"] not in (COMMENT, CHANGES):
            continue
        what = "Changes requested" if r["kind"] == CHANGES else "Suggested" if r["suggestion"] else "Commented"
        out.append((r["created_at"], InboxItemDTO(
            kind=r["kind"], reason=what if r["kind"] == CHANGES or r["count"] == 1 else f"{r['count']} comments",
            inbox_group=FROM_TEAM,
            doc=r["doc_id"], detail=r["title"], from_person=r["author"], item_key=r["key"], read=r["read"],
            thread_id=r["thread_id"], excerpt=r["excerpt"], created_at=r["created_at"] or None)))
    out.sort(key=lambda t: -t[0])
    return [i for _, i in out]


def clear() -> None:
    with _lock:
        _seen.clear()
        _expired_before.clear()
        _deleted.clear()
        _thread_reads.clear()
        _read_versions.clear()
        _polls_applied.clear()
        _unattributed.clear()
