"""The signed-in person's plans awaiting teammates' approval."""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass
from sqlite3 import Row

from brindle import inbox_team, plan_docs, plans, visuals
from brindle.db import DB
from brindle.pro import review_policies, shared_docs
from brindle.service.dto import PersonDTO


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


def items(db: DB, sub: str | None, *, can_open_session: Callable[[str], bool]) -> list[WaitingPlan]:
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
            " WHERE s.owner=? AND (p.owner IS NULL OR p.owner='' OR p.owner=?)"
            " AND s.doc_id IS NOT NULL AND s.access_refused IS NULL AND s.reviewers_wanted IS NULL"
            " AND p.state='open' AND v.state IN (?, ?) AND v.rev=p.rev"
            " AND a.dismissed_at IS NULL AND a.status!='done'"
            " ORDER BY p.id", (sub, sub, plans.V_ASKING, plans.V_APPROVED),
        ):
            if not can_open_session(row["root_id"]):
                continue
            review = json.loads(row["review"])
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
