"""When to ask which task a plan is, and the answer the app reads.

``task_plan_suggestions`` works a question out from the Library, which can be slow or away. So it is
worked out here off every reply, when a plan changed or a task became the person's, and kept
(``plan_task_questions``); a read (``state``) only looks at what is kept, on this machine. What is kept
counts only for the account and the plan revision it was worked out for.

``Watch`` runs in the daemon's background Library pass and works on what is new there: the event log's
plan changes, which any process may have written, and the Inbox feed's ``plan_assigned`` rows."""

from __future__ import annotations

import json
import logging

from brindle import bus, inbox_team, plan_ownership, plans
from brindle import task_plan_suggestions as suggestions
from brindle.db import DB
from brindle.pro import shared_docs
from brindle.service.dto import PlanTaskDTO, PlanTaskLinkDTO, PlanTaskQuestionDTO, PlanTaskStateDTO
from brindle.service.errors import ServiceError

log = logging.getLogger(__name__)

CHANGED = "task_suggestion.changed"
_PLAN_EVENTS = ("visual.published", "visual.plan_changed")
_PAGE = 500


def changed(db: DB, plan_id: str) -> None:
    """Tell the app to read the plan's question or link again."""
    row = db.conn.execute("SELECT root_id FROM plans WHERE id=?", (plan_id,)).fetchone()
    if row is not None:
        bus.publish_agent(db, CHANGED, row["root_id"], plan_id=plan_id)


def _read(db: DB, account: str, doc_id: str) -> dict | None:
    """The document as the Library shows it now, or None when this account can't read it; raises when
    the Library can't be asked. The person's list of tasks learns from it."""
    try:
        doc = plan_ownership.read_task(doc_id)
    except ServiceError as e:
        if e.http_status in (403, 404):
            return None
        raise
    if shared_docs.account() != account:        # whose answer it is can't be said
        raise RuntimeError("the signed-in account changed")
    suggestions.task_is_mine(db, account, doc)
    return doc


def state(db: DB, plan_id: str) -> PlanTaskStateDTO:
    """What plan ``plan_id`` is linked to, or what to ask about it, from this machine alone."""
    account = shared_docs.account()
    plan = account and suggestions._plan(db, plan_id)
    if not plan:
        return PlanTaskStateDTO()
    link = db.conn.execute(
        "SELECT l.*, m.title FROM plan_task_links l LEFT JOIN task_link_mine m"
        " ON m.account=l.account AND m.doc_id=l.task_doc WHERE l.plan_id=? AND l.account=?",
        (plan_id, account)).fetchone()
    if link is not None:
        task = PlanTaskDTO(doc=link["task_doc"], title=suggestions._safe(link["title"] or "") or "",
                           version=link["task_version"])
        return PlanTaskStateDTO(linked=PlanTaskLinkDTO(
            task=task, state=link["state"], because=link["because"],
            can_unlink=link["state"] == "paired" and not plan["shared"]))
    kept = db.conn.execute("SELECT tasks FROM plan_task_questions WHERE plan_id=? AND account=? AND rev=?",
                           (plan_id, account, plan["rev"])).fetchone()
    if kept is None or plan["phase"] != plans.P_DRAFT or not suggestions._open(db, plan_id, account):
        return PlanTaskStateDTO()
    mine = {r["doc_id"] for r in db.conn.execute("SELECT doc_id FROM task_link_mine WHERE account=?", (account,))}
    tasks = [PlanTaskDTO(**t) for t in json.loads(kept["tasks"])
             if t["doc"] in mine and not suggestions._taken(db, t["doc"])]
    if not tasks:
        return PlanTaskStateDTO()
    return PlanTaskStateDTO(suggestion=PlanTaskQuestionDTO(
        plan={"id": plan_id, "title": plan["title"], "rev": plan["rev"], "phase": plan["phase"],
              "shared": bool(plan["shared"])},
        tasks=tasks, effect="fold" if plan["shared"] else "pair"))


def none_of_these(db: DB, plan_id: str) -> None:
    """The person's "None of these": the plan is never asked about again."""
    if not shared_docs.account():
        raise ServiceError("signed_out", "You're signed out of brindle.", 409)
    if suggestions._plan(db, plan_id) is None:
        raise ServiceError("not_found", "no such plan", 404)
    suggestions.never_ask(db, plan_id)
    changed(db, plan_id)


def work_out(db: DB, plan_id: str) -> None:
    """Ask the Library what to ask about the plan now, keep it and tell the app if that changed. An answer
    the Library couldn't give, or one the account or the plan moved on from, is dropped."""
    account = shared_docs.account()
    plan = account and suggestions._plan(db, plan_id)
    if not plan:
        return
    docs: dict[str, dict | None] = {}
    away = False

    def read(doc_id: str) -> dict | None:
        nonlocal away
        try:
            docs[doc_id] = _read(db, account, doc_id)
        except Exception:
            away = True
            raise
        return docs[doc_id]

    was_linked = suggestions.link_of(db, plan_id)
    found = suggestions.check(db, plan_id, read_task=read)
    if away:
        return
    tasks = json.dumps([plan_ownership._task_view(t.doc_id, t.title, docs[t.doc_id]["version"], docs[t.doc_id])
                        for t in found])
    with db.tx() as c:
        now = shared_docs.account() == account and suggestions._plan(db, plan_id)
        if not now or now["rev"] != plan["rev"]:
            return
        kept = c.execute("SELECT account, rev, tasks FROM plan_task_questions WHERE plan_id=?", (plan_id,)).fetchone()
        if found:
            c.execute("INSERT OR REPLACE INTO plan_task_questions (plan_id, account, rev, tasks) VALUES (?,?,?,?)",
                      (plan_id, account, plan["rev"], tasks))
        else:
            c.execute("DELETE FROM plan_task_questions WHERE plan_id=?", (plan_id,))
    new = (account, plan["rev"], tasks) if found else None
    if (tuple(kept) if kept else None) != new or suggestions.link_of(db, plan_id) != was_linked:
        changed(db, plan_id)


def session_started(db: DB, root_id: str, account: str, task_doc: str, at: float) -> None:
    """Record that session ``root_id``, started at ``at`` by ``account``, was started from a task, once the
    Library says the task is theirs. With the Library away, the list of their tasks stands in: a plan is
    linked by this record only after the task was read again."""
    try:
        doc = _read(db, account, task_doc)
    except ServiceError:
        doc = {}
    if doc is None or shared_docs.account() != account or not db.conn.execute(
            "SELECT 1 FROM task_link_mine WHERE account=? AND doc_id=?", (account, task_doc)).fetchone():
        return
    suggestions.started_from_task(db, root_id, account, task_doc, at=at)
    # A plan proposed while the task was being read was judged without this record.
    for row in db.conn.execute("SELECT id FROM plans WHERE root_id=?", (root_id,)).fetchall():
        work_out(db, row["id"])


class Watch:
    """What the background pass has already acted on, for one signed-in account at a time."""

    def __init__(self) -> None:
        self.account: str | None = None
        self.last_event = 0
        self.assigned: set[tuple[str, int]] = set()

    def run(self, db: DB) -> None:
        account = shared_docs.account()
        if not account:
            return
        if account != self.account:     # the last account's work says nothing about this one's
            self.account, self.last_event, self.assigned = account, 0, set()
        due = dict.fromkeys(self._changed_plans(db))
        for row in inbox_team.assigned(account):
            seen = (row["key"], row["created_at"])
            if seen in self.assigned:
                continue
            try:
                _read(db, account, row["doc_id"])
            except Exception:  # noqa: BLE001 - not acted on yet: the row is still new to the next pass
                log.debug("brindle: couldn't read an assigned task yet", exc_info=True)
                continue
            self.assigned.add(seen)
            due.update(dict.fromkeys(suggestions.plans_matching(db, account, row["doc_id"])))
        for plan_id in due:
            try:
                work_out(db, plan_id)
            except Exception:  # noqa: BLE001 - one plan never holds up the rest
                log.debug("brindle: couldn't work out plan %s's task", plan_id, exc_info=True)

    def _changed_plans(self, db: DB) -> list[str]:
        newest = db.conn.execute("SELECT MAX(id) FROM events").fetchone()[0] or 0
        if self.last_event > newest:
            self.last_event = 0         # another database than last time
        found: list[str] = []
        while events := bus.tail(db, self.last_event, kinds=_PLAN_EVENTS, limit=_PAGE):
            self.last_event = events[-1]["id"]
            found += [e["payload"]["visual"] for e in events if e["payload"].get("visual")]
        return found
