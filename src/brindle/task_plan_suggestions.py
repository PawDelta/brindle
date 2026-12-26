"""Which of the person's assigned tasks a local plan may belong to.

Two strengths. Known: a recorded fact (the plan was written in a session started from the task),
which links them on this machine (``link_of``). Ask: ``check`` returns up to three tasks to ask
about, by word matching; asking changes nothing.

Nothing here reaches the network. The caller passes ``read_task``, its Library read of one
document: the document, or None when this account may not read it or it is gone; it raises when
the Library can't be asked. No task is linked or listed without that read.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Sequence

from brindle import plan_find, plans, task_plan_match
from brindle.db import DB
from brindle.inbox_related import _safe
from brindle.pro import shared_docs

ReadTask = Callable[[str], "dict | None"]

_FIRST_LINES = 240


def is_task(doc: dict) -> bool:
    """Whether the Board draws Library document ``doc`` as a task."""
    return doc.get("kind") == "backlog_item" and doc.get("stage") in (None, "drafting")


def _mine(doc: dict, account: str) -> bool:
    ownership = doc.get("ownership") or (doc.get("design") or {}).get("ownership") or {}
    return (is_task(doc) and (ownership.get("owner") or {}).get("id") == account
            and not (doc.get("superseded_by") or doc.get("archived") or doc.get("archived_at")))


def task_is_mine(db: DB, account: str, doc: dict) -> None:
    """Take note of a task document brindle has just read: listed while it is an active task
    of ``account``'s, forgotten once it isn't."""
    doc_id = doc.get("doc_id") or doc.get("id")
    if not account or not doc_id:
        return
    with db.tx() as c:
        if _mine(doc, account):
            c.execute("INSERT OR REPLACE INTO task_link_mine (account, doc_id, title) VALUES (?,?,?)",
                      (account, doc_id, doc.get("title") or ""))
        else:
            c.execute("DELETE FROM task_link_mine WHERE account=? AND doc_id=?", (account, doc_id))


def started_from_task(db: DB, root_id: str, account: str, task_doc: str, at: float | None = None) -> None:
    """Record that session ``root_id`` was started from a task, at ``at`` (now, unless given). The first
    record stands."""
    with db.tx() as c:
        c.execute("INSERT OR IGNORE INTO task_link_sessions (root_id, task_doc, account, at) VALUES (?,?,?,?)",
                  (root_id, task_doc, account, time.time() if at is None else at))


def link_of(db: DB, plan_id: str) -> dict | None:
    """The task plan ``plan_id`` is linked to under the signed-in account."""
    row = db.conn.execute("SELECT task_doc, state, because FROM plan_task_links WHERE plan_id=? AND account=?",
                          (plan_id, shared_docs.account())).fetchone()
    return dict(row) if row else None


def never_ask(db: DB, plan_id: str, tasks: Sequence[str] = ()) -> None:
    """"None of these" (and Unlink): this plan is not asked about, or linked by itself, again. ``tasks``:
    the ones it was shown with, each a no to that pair."""
    account = shared_docs.account()
    plan = account and _plan(db, plan_id)
    if not plan:
        return
    with db.tx() as c:
        note_never(c, account, plan, tasks)


def note_never(c, account: str, plan: dict, tasks: Sequence[str]) -> None:
    """``never_ask``, in the caller's transaction."""
    now = int(time.time())
    c.executemany("INSERT OR IGNORE INTO task_link_asked (account, plan_key, at) VALUES (?,?,?)",
                  [(account, key, now) for key in plan["keys"]])
    c.executemany("INSERT OR IGNORE INTO task_link_answers (account, plan_key, task_doc, at) VALUES (?,?,?,?)",
                  [(account, key, task, now) for key in plan["keys"] for task in tasks])


def _said_no(db: DB, account: str, plan: dict) -> set[str]:
    """The tasks the person said this plan is not. It holds for good; linking one by hand is still theirs to do."""
    marks = ",".join("?" * len(plan["keys"]))
    return {r["task_doc"] for r in db.conn.execute(
        f"SELECT task_doc FROM task_link_answers WHERE account=? AND plan_key IN ({marks})", (account, *plan["keys"]))}


def forget(db: DB, account: str, task_doc: str) -> bool:
    """The Library said ``account`` can't read this task: it is not listed, and so not shown, any more.
    True when it was."""
    with db.tx() as c:
        return c.execute("DELETE FROM task_link_mine WHERE account=? AND doc_id=?", (account, task_doc)).rowcount == 1


def _plan(db: DB, plan_id: str) -> dict | None:
    """The plan, when it is an active one of the signed-in person's."""
    row = db.conn.execute(
        "SELECT p.id, p.root_id, p.rev, p.markdown, p.owner, p.library_doc_id, p.created_at, v.title,"
        " s.owner AS shared_owner, s.doc_id AS shared_id, s.plan_id IS NOT NULL AS shared"
        " FROM plans p JOIN visuals v ON v.id=p.id LEFT JOIN plan_shares s ON s.plan_id=p.id"
        " WHERE p.id=? AND p.rev>0 AND p.state!=?"
        " AND p.id NOT IN (SELECT plan_id FROM plan_archives)", (plan_id, plans.CLOSED)).fetchone()
    if row is None or not plan_find._visible(db, [dict(row)], ask_library=False):
        return None
    phase = plans.phase(db, plan_id)
    if phase not in (plans.P_DRAFT, plans.P_ASKING, plans.P_APPROVED, plans.P_BUILDING):
        return None
    keys = {row["id"], row["library_doc_id"], row["shared_id"]} - {None, ""}
    return {**dict(row), "phase": phase, "keys": keys}


def _open(db: DB, plan_id: str, account: str) -> dict | None:
    """The plan while a task may still be matched to it: not linked and not answered."""
    plan = _plan(db, plan_id)
    if plan is None or db.conn.execute("SELECT 1 FROM plan_task_links WHERE plan_id=?", (plan_id,)).fetchone():
        return None
    marks = ",".join("?" * len(plan["keys"]))
    if db.conn.execute(f"SELECT 1 FROM task_link_asked WHERE account=? AND plan_key IN ({marks})",
                       (account, *plan["keys"])).fetchone():
        return None
    return plan


def _taken(db: DB, task_doc: str) -> bool:
    return db.conn.execute("SELECT 1 FROM plan_task_links WHERE task_doc=?", (task_doc,)).fetchone() is not None


def _fact(db: DB, plan: dict, account: str) -> str | None:
    """The task this plan's session was started from, if this is the first plan written there."""
    start = db.conn.execute("SELECT task_doc, at FROM task_link_sessions WHERE root_id=? AND account=?",
                            (plan["root_id"], account)).fetchone()
    if (start is None or plan["created_at"] < start["at"] or _taken(db, start["task_doc"])
            or start["task_doc"] in _said_no(db, account, plan)):
        return None
    first = db.conn.execute("SELECT id FROM plans WHERE root_id=? ORDER BY created_at, rowid LIMIT 1",
                            (plan["root_id"],)).fetchone()
    return start["task_doc"] if first["id"] == plan["id"] else None


def _confirmed(read_task: ReadTask, task_doc: str, account: str) -> task_plan_match.TaskText | None:
    """The task as the Library shows it now, with a title safe to draw."""
    doc = _confirmed_doc(read_task, task_doc, account)
    return task_plan_match.TaskText(task_doc, _safe(doc["title"])) if doc else None


def _confirmed_doc(read_task: ReadTask, task_doc: str, account: str) -> dict | None:
    doc = read_task(task_doc)
    return doc if doc is not None and _mine(doc, account) and _safe(doc.get("title") or "") else None


def _first_lines(markdown: str) -> str:
    """The plan's opening paragraph, headings left out."""
    lines: list[str] = []
    for line in map(str.strip, markdown.splitlines()):
        if line and not line.startswith("#"):
            lines.append(line)
        elif lines:
            break
    return " ".join(lines)[:_FIRST_LINES]


def _listed(db: DB, account: str) -> list[task_plan_match.TaskText]:
    return [task_plan_match.TaskText(r["doc_id"], r["title"]) for r in db.conn.execute(
        "SELECT doc_id, title FROM task_link_mine WHERE account=? ORDER BY doc_id", (account,))]


def _picked(db: DB, plan: dict, mine: list[task_plan_match.TaskText], account: str) -> list[str]:
    """The listed tasks whose words match the plan's, best first and three at most."""
    no = _said_no(db, account, plan)
    return [task.doc_id for task in task_plan_match.shortlist(
        task_plan_match.PlanText(plan["title"], _first_lines(plan["markdown"])),
        [task for task in mine if task.doc_id not in no and not _taken(db, task.doc_id)])]


def plans_matching(db: DB, account: str, task_doc: str) -> list[str]:
    """The open plans that ``check`` could ask about, or link, because ``task_doc`` is now listed as
    ``account``'s. Judged from this machine alone, so that ``check`` reads the Library for these only."""
    mine = _listed(db, account)
    if task_doc not in {task.doc_id for task in mine}:
        return []
    rows = db.conn.execute("SELECT id FROM plans WHERE rev>0 AND state!=? ORDER BY created_at", (plans.CLOSED,))
    return [row["id"] for row in rows.fetchall() if (plan := _open(db, row["id"], account))
            and (task_doc in _picked(db, plan, mine, account) or task_doc == _fact(db, plan, account))]


def check(db: DB, plan_id: str, *, read_task: ReadTask) -> list[task_plan_match.TaskText]:
    """The tasks to ask about for this plan, best first and three at most; [] to ask nothing.

    A plan not yet in the Library, written in a session started from a task, is linked here
    instead. "In the Library" means shared, or a share in flight: linking such a plan would
    change what teammates see, while a private automatic save changes nothing for them and
    doesn't count. A plan in the Library is never linked unasked; the task its session was
    started from leads the question whatever its score, being a fact and not a guess."""
    account = shared_docs.account()
    plan = account and _open(db, plan_id, account)
    if not plan:
        return []
    mine = _listed(db, account)
    fact = _fact(db, plan, account)
    if not (mine or fact):
        return []
    try:
        if _opened_from_a_task(plan, {task.doc_id for task in mine}, read_task):
            return []
        if fact and not plan["shared"] and (task := _confirmed_doc(read_task, fact, account)):
            _link_known(db, plan_id, account, fact, task.get("version"))
            return []
        if plan["phase"] != plans.P_DRAFT:
            return []
        picked = _picked(db, plan, mine, account)
        if fact and plan["shared"]:
            picked = [fact, *(doc_id for doc_id in picked if doc_id != fact)][:3]
        shown = [task for doc_id in picked if (task := _confirmed(read_task, doc_id, account))]
    except Exception:  # noqa: BLE001 - an optional question: say nothing, the next event asks again
        return []
    # The reads took time: the account, the plan or an answer may have changed under them.
    now = shared_docs.account() == account and _open(db, plan_id, account)
    if not now or (now["rev"], now["phase"]) != (plan["rev"], plans.P_DRAFT):
        return []
    return [task for task in shown if not _taken(db, task.doc_id)]


def _opened_from_a_task(plan: dict, listed: set[str], read_task: ReadTask) -> bool:
    """Whether the plan's own document may be a task, so the plan could be that task already.

    The local list or the Library saying so is enough, as each can miss it: the list may not
    hold it yet, and access may be gone. A shared document that can't be read counts too."""
    for doc_id in {plan["library_doc_id"], plan["shared_id"]} - {None, ""}:
        if doc_id in listed:
            return True
        doc = read_task(doc_id)
        if doc_id == plan["shared_id"] if doc is None else is_task(doc):
            return True
    return False


def _link_known(db: DB, plan_id: str, account: str, task_doc: str, version: int | None) -> None:
    with db.tx() as c:
        # Checked again inside the write: the Library read came between.
        plan = shared_docs.account() == account and _open(db, plan_id, account)
        if plan and not plan["shared"] and not _taken(db, task_doc):
            pair(c, plan_id, account, task_doc, "started_from_task", version)


def pair(c, plan_id: str, account: str, task_doc: str, because: str, version: int | None) -> None:
    """Record the link on this machine, in the caller's transaction, which has checked both sides."""
    c.execute("INSERT INTO plan_task_links (plan_id, task_doc, account, state, because, linked_at, task_version)"
              " VALUES (?,?,?,'paired',?,?,?)", (plan_id, task_doc, account, because, int(time.time()), version))
