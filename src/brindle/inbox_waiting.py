"""Plans awaiting a teammate's approval or revision for the signed-in person."""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from dataclasses import dataclass
from sqlite3 import Connection, Row

from brindle import bus, inbox_team, plan_docs, plans, visuals
from brindle.db import DB
from brindle.pro import auth, review_policies, review_queue, shared_docs, shared_reader
from brindle.redact import mask
from brindle.service.dto import InboxItemDTO, PersonDTO, WaitingApprovalDTO

REVISION_CHECK_INTERVAL = 5 * 60
REVISION_CHECK_LIMIT = 10


@dataclass(frozen=True)
class WaitingPlan:
    plan: str
    version: int
    waiting_on: list[PersonDTO]
    approved_by: list[PersonDTO]
    asked_at: float | None
    holding_up: str | None
    title: str
    doc_id: str
    root_id: str


def _remaining_requests(view: dict, sub: str, rev: int) -> dict[int, dict] | None:
    """This account's active requests on the reviewed version, even during an unasked draft."""
    if (view.get(review_policies.REFUSED) or view.get("archived") is True or view.get("archived_at") is not None
            or view.get("state") in ("archived", "withdrawn")):
        return {}
    versions = view.get("versions")
    reviewed = shared_docs.library_version(versions, rev)
    if reviewed and reviewed.get("state") == shared_docs.WITHDRAWN:
        return {}
    if isinstance(versions, list) and any(isinstance(v, dict) and type(v.get("rev")) is int and v["rev"] > rev
                                          for v in versions):
        return {}
    head = view.get("rev")
    if type(head) is not int:
        return None
    if head != rev:
        draft = view.get("draft")
        if isinstance(draft, dict) and type(draft.get("frozen")) is int and draft["frozen"] > rev:
            return {}
        if head < rev:
            return None
        if not isinstance(draft, dict) and reviewed is None:
            return {}
        # The canonical active list follows the head. For an unasked draft,
        # apply the Library compatibility check to the reviewed version instead.
        view = {k: v for k, v in view.items() if k != "active_change_requests"}
        view["rev"] = rev
    threads = view.get("threads")
    if not isinstance(threads, list):
        return None
    active = set(shared_docs.active_change_requests(view, plans._signed(view)))
    identified = {t["id"]: t for t in threads if isinstance(t, dict) and type(t.get("id")) is int
                  and t["id"] in active and isinstance(t.get("author"), str) and type(t.get("rev")) is int}
    if active != identified.keys():
        return None
    remaining = {id_: t for id_, t in identified.items() if t["author"] == sub and t["rev"] == rev}
    return remaining if all(type(t.get("at")) in (int, float) for t in remaining.values()) else None


def _newest_request(requests: dict[int, dict]) -> dict:
    return max(requests.values(), key=lambda t: (t["at"], t["id"]))


def _requested_text(thread: dict) -> str | None:
    note = thread.get("text")
    return mask(note) if isinstance(note, str) and note.strip() else None


def remember_revision(c: Connection, sub: str, doc: str, rev: int, view: dict, *,
                      org_id: str | None, thread_id: int | None, feed: dict, now: float) -> bool:
    """Record the review while committing its confirmed outbox receipt."""
    remaining = _remaining_requests(view, sub, rev)
    if not remaining:
        return False
    thread = _newest_request(remaining)
    queued = next((q for q in review_queue.waiting(sub) if q["doc_id"] == doc), {})
    history = shared_reader._history(view)
    author = inbox_team.person(history[0].get("author") if history else view.get("author") or queued.get("author"))
    if (thread_id is not None and thread_id != thread["id"]) or author is None or author.sub == sub:
        return False
    number = shared_docs.approval_number(view.get("versions"), rev)
    title = view.get("title") or feed.get("title") or queued.get("title")
    sender = feed.get("sender")
    name = author.name or shared_docs.written_name(view.get("author_name"))
    if not name and sender and sender.sub == author.sub:
        name = sender.name
    return bool(c.execute(
        "INSERT INTO inbox_revision_waits (owner, org_id, doc_id, title, author, author_name, rev, version, thread_id,"
        " sent_at, requested, checked_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
        " ON CONFLICT (owner, doc_id) DO UPDATE SET title=excluded.title, author=excluded.author,"
        " author_name=excluded.author_name, rev=excluded.rev, version=excluded.version, thread_id=excluded.thread_id,"
        " sent_at=excluded.sent_at, requested=excluded.requested, checked_at=excluded.checked_at"
        " WHERE org_id IS excluded.org_id"
        " AND (excluded.rev, excluded.sent_at, excluded.thread_id) > (rev, sent_at, thread_id)",
        (sub, org_id, doc, mask(title) if isinstance(title, str) else "Plan", author.sub,
         name, rev, number if number is not None else rev,
         thread["id"], thread["at"], _requested_text(thread), now),
    ).rowcount)


def _reconcile(c: Connection, row: Row, remaining: dict[int, dict] | None, now: float, view: dict) -> bool:
    # A response for an older request must never touch its replacement.
    where = " WHERE owner=? AND org_id IS ? AND doc_id=? AND thread_id=? AND checked_at=?"
    key = (row["owner"], row["org_id"], row["doc_id"], row["thread_id"], row["checked_at"])
    # Older Library replies had only a revision. Repair the stored label when
    # the same outstanding request can now be matched to an approval number.
    number = shared_docs.approval_number(view.get("versions"), row["rev"]) if remaining else None
    version = number or row["version"]
    if remaining is None or row["thread_id"] in remaining:
        updated = c.execute("UPDATE inbox_revision_waits SET version=?, checked_at=?" + where, (version, now, *key))
        return bool(updated.rowcount and version != row["version"])
    if not remaining:
        return bool(c.execute("DELETE FROM inbox_revision_waits" + where, key).rowcount)
    thread = _newest_request(remaining)
    return bool(c.execute(
        "UPDATE inbox_revision_waits SET thread_id=?, sent_at=?, requested=?, version=?, checked_at=?" + where,
        (thread["id"], thread["at"], _requested_text(thread), version, now, *key),
    ).rowcount)


def confirm_signoff(c: Connection, sub: str, doc: str, rev: int, view: dict, *, org_id: str | None) -> bool:
    row = c.execute("SELECT * FROM inbox_revision_waits WHERE owner=? AND org_id IS ? AND doc_id=? AND rev=?",
                    (sub, org_id, doc, rev)).fetchone()
    return row is not None and _reconcile(c, row, _remaining_requests(view, sub, rev), time.time(), view)


def refresh(db: DB, signed, *, org_id: str | None = None, changed: bool, now: float | None = None) -> None:
    """Recheck a bounded slice under the Library identity captured for this pass."""
    client, sub, token = signed
    now = time.time() if now is None else now
    rows = db.conn.execute(
        "SELECT * FROM inbox_revision_waits WHERE owner=? AND org_id IS ? AND (? OR checked_at<=?)"
        " ORDER BY checked_at, doc_id LIMIT ?",
        (sub, org_id, changed, now - REVISION_CHECK_INTERVAL, REVISION_CHECK_LIMIT),
    ).fetchall()
    shelf_changed = False
    for row in rows:
        try:
            status, view = shared_reader.read_captured(row["doc_id"], client, token)
        except (auth.AuthError, OSError):
            status, view = 0, {}
        code = view.get("error")
        lost = code != "key_unavailable" and (status == 404 or (status == 403 and code))
        remaining = None
        if status == 200:
            remaining = _remaining_requests(view, sub, row["rev"])
        elif lost:
            remaining = {}
        shelf_changed |= _reconcile(db.conn, row, remaining, now, view)
    if shelf_changed:
        bus.publish(db, inbox_team.CHANGED)


def revision_items(db: DB, sub: str | None, *, org_id: str | None = None) -> list[InboxItemDTO]:
    if not sub or not visuals.enabled():
        return []
    pending = {q["doc_id"] for q in review_queue.waiting(sub)}
    out = []
    for row in db.conn.execute("SELECT * FROM inbox_revision_waits WHERE owner=? AND org_id IS ? ORDER BY doc_id",
                               (sub, org_id)):
        doc = row["doc_id"]
        if doc in pending:
            continue
        out.append(InboxItemDTO(
            kind=inbox_team.WAITING_APPROVAL, reason="Changes requested", detail=row["title"], doc=doc, read=True,
            item_key=json.dumps([sub, doc, row["thread_id"]]),
            waiting_approval=WaitingApprovalDTO(
                plan=doc, version=row["version"], needs="revision", asked_at=row["sent_at"],
                waiting_on=[PersonDTO(sub=row["author"], name=row["author_name"])],
                approved_by=[], requested=row["requested"],
            ),
        ))
    return out


def _asked_at(row: Row, review: dict) -> float | None:
    # Prefer an action time from the Library or a locally confirmed freeze.
    # A sync that merely observed a freeze timestamps its observation instead.
    reopened = row["reopened_at"]
    frozen = shared_docs.library_version(review.get("versions"), row["library_rev"])
    at = frozen.get("frozen_at") if frozen else None
    if type(at) in (int, float) and (reopened is None or at > reopened):
        return float(at)
    at = row["freeze_at"]
    if at is not None and (reopened is None or at > reopened):
        return at
    # Re-asking can reuse a Library revision whose first freeze event was kept.
    if reopened is not None or isinstance(review.get("draft"), dict) or row["observed_freeze"]:
        return None
    # The migration also inserted Version 1 as asked by the person, using the
    # plan's last update time. Without a freeze record those rows are ambiguous.
    if row["version"] == 1 and row["asked_by"] == plan_docs.PERSON:
        return None
    return row["asked_at"]


def items(db: DB, sub: str | None, *, org_id: str | None = None,
          can_open_session: Callable[[str], bool]) -> list[WaitingPlan]:
    """Read pending reviews for verified account ``sub``, with no account yielding [].

    Supply the caller's read-access decision for local sessions (no provider
    probes). Known Library refusals are also excluded here. Read errors
    propagate so the Inbox can keep its previous result.
    """
    if not sub or not visuals.enabled():
        return []

    # The team feed can supply profile names, only for the exact Library
    # revision. The gate below is the source of who owes or has signed.
    feed_names: dict[tuple[str, int], dict[str, str]] = {}
    for item in inbox_team.items(sub):
        if item.signoff is not None and item.doc is not None:
            names = feed_names.setdefault((item.doc, item.signoff.rev), {})
            names.update((p.sub, p.name) for p in (item.from_person, *item.signoff.waiting) if p and p.name)

    out: list[WaitingPlan] = []
    with db.snapshot() as c:
        for row in c.execute(
            "SELECT p.id, p.root_id, p.rev, p.state, x.title, v.version, v.asked_at, v.asked_by,"
            " v.library_rev, s.doc_id, s.remote_rev, s.local_rev, s.review, s.unconfirmed,"
            " s.text_refused, e.observed AS observed_freeze, CASE WHEN e.observed=0 THEN e.at END AS freeze_at,"
            " reopened.at AS reopened_at"
            " FROM plans p JOIN plan_shares s ON s.plan_id=p.id JOIN visuals x ON x.id=p.id"
            " JOIN agents a ON a.id=p.root_id JOIN plan_versions v ON v.plan_id=p.id AND v.version=("
            " SELECT MAX(version) FROM plan_versions WHERE plan_id=p.id)"
            " LEFT JOIN plan_history_events e ON e.plan_id=p.id AND e.event_key='freeze:' || v.library_rev"
            " LEFT JOIN plan_history_events reopened ON reopened.plan_id=p.id"
            " AND reopened.event_key='reopen:' || v.library_rev"
            " WHERE s.owner=? AND (s.org_id IS NULL OR s.org_id=?)"
            " AND (p.owner IS NULL OR p.owner='' OR p.owner=?)"
            " AND s.doc_id IS NOT NULL AND s.access_refused IS NULL AND s.reviewers_wanted IS NULL"
            " AND p.state='open' AND v.state IN (?, ?) AND v.rev=p.rev"
            " AND a.dismissed_at IS NULL AND a.status!='done'"
            " ORDER BY p.id", (sub, org_id, sub, plans.V_ASKING, plans.V_APPROVED),
        ):
            if not can_open_session(row["root_id"]):
                continue
            try:
                review = json.loads(row["review"])
            except ValueError:
                continue        # one damaged row; the next sync writes it again
            if (not isinstance(review, dict) or review.get(review_policies.REFUSED)
                    or row["text_refused"] is not None
                    or row["unconfirmed"] in (plans.OTHER_ACCOUNT, plans.OTHER_ORG, plans.ACCESS_REFUSED)):
                continue
            # A closed build gate can still show reviewers while the Library
            # holds older text. Only the current version is an Inbox wait.
            if (row["local_rev"] != row["rev"] or row["remote_rev"] != review.get("rev")
                    or row["library_rev"] not in (None, row["remote_rev"])):
                continue
            # A failed sync can leave a usable cached review. The live gate
            # still resolves its reviewers and any confirmed Team lapse.
            gate = plans.gate(db, dict(row))
            if gate is None or gate["state"] != plans.WAITING:
                continue
            waiting = [r["sub"] for r in gate["reviewers"]
                       if r["required"] and r["status"] == plans.WAITING and r["sub"] and r["sub"] != sub]
            if not waiting:
                continue
            objectors = {r["sub"] for r in gate["reviewers"] if r["status"] == plans.CHANGES}
            # A policy signer can have a current sign-off without appearing
            # on the individual reviewer list.
            signed = [s for s in plans._signed(review) if s and s != sub and s not in objectors]
            names = {**feed_names.get((row["doc_id"], row["remote_rev"]), {}),
                     **plan_docs.teammate_names(db, row["id"])}
            for raw in review["reviewers"]:
                person = inbox_team.person(raw)
                if person and person.name:
                    names.setdefault(person.sub, person.name)
            queued = plans.holding_count(db, row["root_id"], row["id"])
            task_label = "task" if queued == 1 else "tasks"
            out.append(WaitingPlan(
                plan=row["id"], version=row["version"],
                waiting_on=[PersonDTO(sub=s, name=names.get(s)) for s in waiting],
                approved_by=[PersonDTO(sub=s, name=names.get(s)) for s in signed],
                asked_at=_asked_at(row, review),
                holding_up=f"{queued} queued {task_label}" if queued else None,
                title=row["title"], doc_id=row["doc_id"], root_id=row["root_id"],
            ))
    return out
