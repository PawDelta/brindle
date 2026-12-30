"""Compare an approved plan with the code, review the differences, update the plan to as-built.

The person compares version N with the code, marks each difference ``fix`` or ``accept``, and,
once nothing is left to settle, gets version N+1: the plan as the code has it. Version N stays
readable in the history.

**Accepting a difference is the approval.** There is no second one: a text that changes only what
the person accepted becomes version N+1 as the session sends it.

The build never notices. ``plans.state`` and ``plans.rev`` don't move until version N+1 exists,
no draft opens (``plans.start_draft`` isn't called), nothing pauses, and finishing releases no work.

Whose turn it is (``plan_comparisons.state``), one row per version compared::

    (none) --compare--> comparing --report--> review --choose, a fix among them--> comparing
                                              review --choose, all accepted--> updating
                                              review --ask_for_update--> updating
    updating --report, the code moved: still settled--> updating, a new difference--> review
    updating --propose, only accepted sections' text changed--> done (version N+1 exists)
    updating --propose, anything else changed--> proposed --approve--> done
                                                 proposed --ask_for_update with a note--> updating
    review, updating, proposed, closed --compare--> comparing
    any but done --a new draft starts--> closed

With nothing accepted (none found, or all of them fixed) the code matches the plan: the comparison
stays in ``review`` with no difference ``open``, ``to_fix`` or ``accepted``, and there is nothing
to update (``nothing_to_update``).

========================  =====================================================================
Who                       Moves
========================  =====================================================================
the person, in the app    :func:`compare`, :func:`choose`, :func:`ask_for_update`,
                          :func:`approve`. Each takes ``approval``
                          (``approval_sources.PERSON_IN_APP``) and no MCP tool reaches one.
the plan's session        :func:`report`, :func:`propose`. Neither writes ``choice`` or
                          ``note``, or moves a difference to ``accepted`` or ``to_fix``.
========================  =====================================================================

A difference (``plan_differences.state``)::

    open --the person: accept--> accepted        open --the person: fix--> to_fix
    to_fix --the session: fixed--> fixed         to_fix --the session: still differs--> open
    accepted --the person: fix--> to_fix         fixed --the session: differs again--> open

``open`` and ``to_fix`` are unsettled: while one exists there is no update. One that comes back
``open`` keeps ``choice`` and ``note``, so the person sees what they had asked for. The session
names each difference with its own id and uses it again: an id reported twice is one difference,
and an unsettled one a report leaves out stays as it was.

**Tables.** ``plan_comparisons`` and ``plan_differences`` are new because nothing kept holds a
finding the session owns beside a choice the person owns: ``plan_threads`` are anchored to a
revision's text and close when it changes, ``plan_votes`` belong to the plan's decisions, and
``plan_history_events`` only grow. ``plan_versions.as_built_commit`` marks the result.

**The text while it waits** is a ``plan_revisions`` row (source ``as_built``, numbered by
``DB.next_plan_rev``) that ``plan_comparisons.as_built_rev`` names. It is not a ``plan_versions``
row and ``plans.rev`` doesn't name it: a version at another revision reads as an open draft
(``plans._draft_open``), which would show a building plan as a draft. Replacing or dropping the
text sets the row's ``discarded_at``. So a stored revision above ``plans.rev`` is new, and these
must not take one for a revision of the plan: ``plan_docs._history``, ``plan_docs.revision_dto``
and ``comparison``, ``shared_docs._written_past`` and the authors read in ``_carry_over``.

**Version N+1** takes version N's state as it is (approved, building or shipped, with
``built_at`` and ``shipped_at``) and its decisions and split unchanged, which keeps the board,
finished work and task links right (``plans.direct_completion_records``). As built and Shipped are
independent: an as-built version never makes a plan shipped, and a shipped version can be
compared and updated like a building one.

**When it finishes.** :func:`propose` finishes by itself when its text changes nothing but the
sections an accepted difference names (:func:`_only_accepted`, which compares the texts and takes
no word for them). Anything else (another section changed, added, removed or renamed, the lede and
so the title) stays ``proposed``, and the person reads it and uses :func:`approve`. Both go through
:func:`_finish`, so both check the same things in the same transaction. The automatic one also
records the history event ``as_built:<rev>``. No Build follows: the code is there already. From an
``approved`` version nobody built, N+1 is ``approved`` too, with no ``built_at``, and
``plans.build`` refuses it (``as_built``). Nothing can build it, so ``plans.state`` becomes
``approved`` (out of ``plans.HOLDING``) and no held work is released to build what exists: each
queued task stays, as a cancelled plan's do, until the session starts or cancels it. A draft on it
that is discarded leaves it the same way.

**What it was checked against.** The session names the commit it read the code at, and brindle
takes it only if it is its checkout's HEAD with no tracked file changed (:func:`_code_at`), so a
commit is never recorded for code nobody compared. Each report sets ``commit_sha`` and vouches for
the differences it leaves out too. If HEAD has moved when the as-built text is sent, the text is
refused (``code_moved``) and nothing recorded: the session checks again and reports at the new
commit, with an empty list if nothing else differs. That leaves it ``updating``, so the person is
asked again only about a new difference. Code that moves after the text is with the person refuses
the person nothing: the version says which commit it describes. A session that sends the text again
then gets the same ``code_moved``, and its report drops the text with the person. Version N+1 keeps that commit
(``as_built_commit``), the session that wrote the text (``as_built_by``) and ``approved_at``, the
time it finished; ``approved_by`` is the person, who accepted or approved.

**Old screens and double presses.** ``turn`` goes up on every move and every action sends the one
on its screen (0 before the first Compare): another is refused, 409 ``stale``. An action whose
result already stands answers ``changed: False`` and tells nobody twice: Compare while
``comparing``, Update while ``updating``, Approve once N+1 was made from this version. Checks are
made before a session is started and again in the write transaction.

**A session that ended.** ``plan_reattach.working_session`` alone says which session works on the
plan, continuing or replacing one that ended, for Send back and here. Nothing here reopens the
plan, so its session may have another open plan meanwhile. compare, choose and ask_for_update
reach it through :func:`_pass_to_session`, and report and propose check their caller with
``plan_reattach.builder_of``. If the session ended with its turn unfinished, pressing Compare or
Update again tells the new one (:func:`_message` writes what the current state asks for).

**A normal draft started meanwhile** pauses version N as it does today and closes the comparison
in the same transaction (:func:`close_for_draft`): its as-built text was written from a version
about to be replaced, so it is discarded. The differences and choices stay. If the draft is
discarded, Compare opens the comparison again with them; if it becomes the next version, that one
is compared afresh.

**The Library** shows version N as current until N+1 exists: nothing is sent for a held text.
An unshared plan's document follows by itself (``shared_docs.to_save`` reads the latest version),
and version N stays among the document's revisions. A shared plan's sync then sends N+1: as any
new revision, or through its live draft (:func:`freeze_in_library`). ``plan_versions.library_rev``
is set once the Library holds it; a call that fails leaves the version standing here, and a later
sync takes it up where the Library has it. A live draft takes section text only
(``plan_docs.supervise``): an as-built text that adds, removes or renames a section is refused
``live_sections`` there, by :func:`propose`, so the session writes it within the sections there are.

**Approvers are told, not asked.** Nobody signs an as-built version before it counts: its gate is
``closed`` with nothing required (``plans._gate``), so nothing waits for them, Shipped included.
On a plan others must approve, one comment on it says it was updated to match the code and what
changed (:func:`_tell_approvers`), once the Library holds the version. The version goes up marked
``as_built`` (``shared_docs.as_built_write``), so the Library asks nobody to sign it and puts a
``plan_as_built`` notice in its approvers' Inbox. A Library from before the mark takes it as any
other version: it asks every reviewer, lists their sign-offs as pending, and notifies nobody of the
comment. They can comment as on any version, and later versions need their sign-offs as ever.

**What the Library can't do**, and needs a server change:

* a revision has no field for the commit or the session (``shared_docs._content`` sends every field
  the API takes), so a teammate reading there sees none of them but what the comment says;
* before the as_built mark, freeze only the text brindle read: words a teammate types between that
  read and the freeze are frozen with the version (:func:`freeze_in_library`).
"""

from __future__ import annotations

import json
import logging
import sqlite3
import time
from collections.abc import Callable
from typing import Any

from brindle import bus, git, plan_ownership, plan_reattach, plan_revision_requests, plans, visuals
from brindle.db import DB, PERSON_SENDER, Agent, Workspace
from brindle.service.errors import ServiceError

log = logging.getLogger(__name__)

# plan_comparisons.state
COMPARING, REVIEW, UPDATING, PROPOSED = "comparing", "review", "updating", "proposed"
DONE, CLOSED = "done", "closed"
# plan_differences.state, and the two that keep the plan from being updated
OPEN, TO_FIX, ACCEPTED, FIXED = "open", "to_fix", "accepted", "fixed"
UNSETTLED = (OPEN, TO_FIX)
# plan_differences.kind: in the plan and not the code, in both but not the same, only in the code
KINDS = ("missing", "different", "extra")
FIX, ACCEPT = "fix", "accept"
# plan_revisions.source of an as-built text
AS_BUILT = "as_built"
# The version states that can be compared: there is code to compare, and no draft holds the plan.
COMPARABLE = (plans.V_APPROVED, plans.V_BUILDING, plans.V_SHIPPED)


# -- shared by every part ------------------------------------------------------------------


def _row(c: sqlite3.Connection, plan_id: str, version: int) -> dict | None:
    row = c.execute("SELECT * FROM plan_comparisons WHERE plan_id=? AND version=?", (plan_id, version)).fetchone()
    return dict(row) if row else None


def _differences(c: sqlite3.Connection, plan_id: str, version: int) -> list[dict]:
    """The version's differences in the order they were first reported."""
    return [{**dict(r), "refs": json.loads(r["refs"])} for r in c.execute(
        "SELECT * FROM plan_differences WHERE plan_id=? AND version=? ORDER BY rowid", (plan_id, version))]


def dto(db: DB, p: dict, versions: list[dict]) -> dict | None:
    """``PlanDTO.comparison``: the latest version's, or None. ``session_stopped``: the turn is the
    session's and the plan's session isn't running, so the person's Compare or Update starts one."""
    row = _row(db.conn, p["id"], versions[-1]["version"]) if versions else None
    if row is None:
        return None
    return {**{k: row[k] for k in ("version", "state", "turn", "asked_at", "reported_at", "commit_sha", "as_built_rev",
                                   "as_built_by")},
            "session_stopped": row["state"] in (COMPARING, UPDATING) and not plan_reattach.running(db, p),
            "differences": [{k: d[k] for k in ("id", "section", "kind", "plan_says", "code_does", "refs", "state",
                                               "choice", "note")}
                            for d in _differences(db.conn, p["id"], row["version"])]}


def _require_comparable(c: sqlite3.Connection, p: dict, n: int) -> dict:
    """Plan ``p``'s version ``n``, refused unless it is the latest (``not_latest``), no draft is
    open on it (``draft_open``), it was approved (``not_approved``) and nobody else took the plan
    (``taken``)."""
    v = plans._latest_of(c, p, n)
    if p["state"] == plan_ownership.TAKEN:
        raise ServiceError("taken", "Somebody else has this plan now, so it is theirs to compare with the code.", 409)
    if plans._draft_open(p, v):
        raise ServiceError("draft_open", f"A new draft is open on version {n}. Discard it, or approve the next "
                           "version, before comparing the plan with the code.", 409)
    if plan_revision_requests.unopened(c, plan_id=p["id"]) is not None:
        raise ServiceError("draft_open", f"The person accepted revising version {n}, and its draft is still being "
                           "opened. Wait for it before comparing the plan with the code.", 409)
    if v["state"] not in COMPARABLE:
        raise ServiceError("not_approved", f"Version {n} isn't approved yet.", 409)
    return v


def _require_turn(row: dict | None, turn: Any) -> None:
    """Refuse (``stale``) an action from a screen showing another turn; 0 is no comparison yet."""
    now = row["turn"] if row else 0
    if type(turn) is not int or turn != now:
        raise ServiceError("stale", "The comparison has moved on; read it again.", 409, turn=now)


def _move(c: sqlite3.Connection, row: dict, state: str, **columns: Any) -> None:
    """Move the comparison to ``state`` and end every screen that shows the turn before."""
    names = "".join(f", {k}=?" for k in columns)
    c.execute(f"UPDATE plan_comparisons SET state=?, turn=turn+1{names} WHERE plan_id=? AND version=?",
              (state, *columns.values(), row["plan_id"], row["version"]))


def _discard_text(c: sqlite3.Connection, row: dict, at: float) -> None:
    """Drop the comparison's held as-built text, if it has one."""
    c.execute("UPDATE plan_revisions SET discarded_at=? WHERE plan_id=? AND rev=?",
              (at, row["plan_id"], row["as_built_rev"]))


def _require_session(db: DB, caller: Agent | None, plan_id: str) -> tuple[dict, Workspace]:
    """The plan and the checkout of the session working on it: any other caller is refused
    (``forbidden``)."""
    visuals.require_enabled()
    root, ws = visuals._session(db, caller)
    p = plans._row(db, plan_id)
    if caller.id != root.id or plan_reattach.builder_of(db, p) != root.id:
        raise ServiceError("forbidden", "Only the session working on this plan compares it with the code.", 403)
    return p, ws


def _code_at(ws: Workspace, commit: Any) -> str:
    """The full sha of ``commit``, which must be what is in the session's checkout now: refused
    ``code_moved`` when HEAD is another commit, ``uncommitted`` when a tracked file differs from
    it, ``no_commit`` when git can't say."""
    if not isinstance(commit, str) or len(commit.strip()) < 7:
        raise ServiceError("invalid", "commit is the sha you read the code at, 7 characters or more.", 400)
    try:
        head, changed = git.head(ws.path), git.dirty_files(ws.path, tracked_only=True)
    except (git.GitError, OSError) as e:
        raise ServiceError("no_commit", "git couldn't say which commit this session's checkout is at.", 409) from e
    if not head.startswith(commit.strip().lower()):
        raise ServiceError("code_moved", f"The code is at {head[:12]} now, not {commit.strip()[:12]}. Check the plan "
                           "against it again and report with that commit; an empty list if nothing else differs.",
                           409, commit=head)
    if changed:
        raise ServiceError("uncommitted", "Commit the changes in this checkout first, so the comparison names the code "
                           f"it was made with: {', '.join(changed[:5])}", 409)
    return head


def _message(p: dict, row: dict, differences: list[dict]) -> str:
    """What the session is asked for in the comparison's state."""
    if row["state"] == UPDATING:
        return _update_message(p, row, differences)
    to_fix = [d for d in differences if d["state"] == TO_FIX]
    return _fix_message(p, row, to_fix) if to_fix else _compare_message(p, row, differences)


def owed_message(c: sqlite3.Connection, p: dict, version: int) -> str | None:
    """What the session holding plan ``p`` still owes the person on ``version``: its comparison or its
    update, as first asked. None when it isn't the session's turn. For a session the plan moves to."""
    row = _row(c, p["id"], version)
    if row is None or row["state"] not in (COMPARING, UPDATING):
        return None
    return _message(p, row, _differences(c, p["id"], version))


def _pass_to_session(db: DB, plan_id: str, version: Any, check: Callable[[sqlite3.Connection, dict, dict | None], bool],
                     move: Callable[[sqlite3.Connection, dict, dict | None, float], None], *, approval: Any,
                     now: float | None = None, by_supervisor: bool = False) -> dict:
    """The person's action that makes it the session's turn: the one way compare, choose and
    ask_for_update reach it.

    ``check(c, p, row)`` refuses the action (ServiceError), or answers False when its result
    already stands. It runs before a session is started, so a refused press starts nothing, and
    again under the write lock. ``move(c, p, row, at)`` writes the new state. The message is
    queued in that same transaction, and also when nothing moved but the session had ended and
    a new one must hear it. Returns ``{version, changed}``."""
    from brindle import agents, approval_sources, plan_docs

    plans._person_only(plan_id, approval, "compares a plan with the code")
    from_person = not by_supervisor and approval_sources.from_person(approval)
    n = plans._version_number(version)
    at = time.time() if now is None else now
    p = plans._row(db, plan_id)
    visuals._unlocked(p["root_id"])
    with plan_ownership._building(db, p["id"]):      # a second press finds the first one's session
        check(db.conn, p, _row(db.conn, p["id"], n))
        working = plan_reattach.working_session(db, p["id"], task="Compare", reopens=False)
        with plan_docs.revision_guard(db, p["id"]), db.tx() as c:
            p = plans._row(db, p["id"])
            row = _row(c, p["id"], n)
            changed = check(c, p, row)
            if changed:
                move(c, p, row, at)
            queued = None
            # A link may have moved the plan since: its new session is asked (what was owed already, the link told it).
            asked = plan_reattach.builder_of(db, p)
            if changed or working.how != plan_reattach.RUNNING and asked == working.root_id:
                sender_id = PERSON_SENDER if changed and from_person else None
                queued = plans._queue_message(c, asked, _message(p, _row(c, p["id"], n), _differences(c, p["id"], n)),
                                              plan_id=p["id"], sender_id=sender_id)
    if queued is not None:
        bus.publish_agent(db, "visual.plan_changed", asked, visual=p["id"], rev=p["rev"])
        bus.publish_agent(db, "message.queued", asked, message_id=queued, sender_id=sender_id)
        try:
            agents.flush(db, asked)
        except Exception:  # noqa: BLE001 - it stays queued: the session gets it at its next turn
            log.warning("brindle: couldn't tell %s about plan %s now; it stays queued", asked, p["id"],
                        exc_info=True)
    return {"version": n, "changed": changed}


# -- part 1: compare -----------------------------------------------------------------------


def compare(db: DB, plan_id: str, version: Any, turn: Any, *, approval: Any = None,
            supervisor: Agent | None = None, now: float | None = None) -> dict:
    """The person asks for version ``version`` to be compared with the code. Through
    :func:`_pass_to_session`; returns its ``{version, changed}``.

    ``supervisor``: a session's supervisor asking for the person, in place of ``approval``, as
    starting a check approves nothing. It must be in the plan's repository (``forbidden``). When
    it is itself the session working on the plan, nothing is queued: the caller tells it.

    Refusals: :func:`_require_comparable`, then :func:`_require_turn` unless the comparison is
    already ``comparing``, which is the double press (``changed: False``). Otherwise it makes the
    row, or moves the one there to ``comparing``, sets ``asked_at``, and discards a held as-built
    text. Differences already there keep their state and choice."""
    def check(c: sqlite3.Connection, p: dict, row: dict | None) -> bool:
        _require_comparable(c, p, version)
        if row is not None and row["state"] == COMPARING:
            return False
        _require_turn(row, turn)
        return True

    def move(c: sqlite3.Connection, p: dict, row: dict | None, at: float) -> None:
        if row is None:
            c.execute("INSERT INTO plan_comparisons (plan_id, version, state, turn, asked_at) VALUES (?,?,?,1,?)",
                      (p["id"], version, COMPARING, at))
            return
        _discard_text(c, row, at)
        _move(c, row, COMPARING, asked_at=at, as_built_rev=None, as_built_by=None)

    if supervisor is None:
        return _pass_to_session(db, plan_id, version, check, move, approval=approval, now=now)
    from brindle import approval_sources, plan_docs

    visuals.require_enabled()
    p = plans.get(db, plan_id)
    root_id = plans.require_repo_supervisor(db, supervisor, p)
    if plan_reattach.builder_of(db, p) != root_id:
        # The one place a supervisor's ask stands in for the person's: compare releases nothing.
        return _pass_to_session(db, plan_id, version, check, move, approval=approval_sources.PERSON_IN_APP,
                                now=now, by_supervisor=True)
    n = plans._version_number(version)
    visuals._unlocked(p["root_id"])
    at = time.time() if now is None else now
    with plan_docs.revision_guard(db, p["id"]), db.tx() as c:
        p = plans._row(db, p["id"])
        row = _row(c, p["id"], n)
        changed = check(c, p, row)
        if changed:
            move(c, p, row, at)
    if changed:
        bus.publish_agent(db, "visual.plan_changed", p["root_id"], visual=p["id"], rev=p["rev"])
    return {"version": n, "changed": changed}


def _compare_message(p: dict, row: dict, differences: list[dict]) -> str:
    """Ask the session to compare version ``row['version']`` (its text: read_plan) with the code
    on its branch and report with ``report_plan_differences``, whole plan, not only its own work.
    Lists the ids already reported, to be used again. Says to commit first and name the commit
    read, and not to change code or plan yet."""
    lines = [
        f"The person asked you to compare version {row['version']} of plan {p['id']} with the code on your branch. "
        f"Read its text with read_plan(plan_id=\"{p['id']}\") and check the whole plan, not only your own work.",
        "Commit first, then report with report_plan_differences("
        f"plan_id=\"{p['id']}\", version={row['version']}, commit=<the commit you read the code at>, "
        "differences=[...]); an empty list means the code matches the plan.",
        "Don't change the code or the plan yet: the person chooses what happens with each difference.",
    ]
    if differences:
        lines.append("Already reported. Use the same id for the same difference. One you leave out stays as it "
                     "was, and you say it still holds. Report a fixed one only if it differs again. An accepted one "
                     "can't take new text: a new finding goes under a new id.")
        lines += [f"- {d['id']} ({d['state']}): the plan says: {d['plan_says']} The code does: {d['code_does']}"
                  for d in differences]
    return "\n".join(lines)


def report(db: DB, caller: Agent | None, plan_id: str, version: Any, commit: Any, differences: Any,
           *, now: float | None = None) -> dict:
    """The session records what it found, for the version it was asked about, at ``commit``
    (:func:`_code_at`, before anything is written), kept as ``commit_sha``.

    ``differences``: ``[{id, kind, section, plan_says, code_does, refs, fixed}]``. ``id`` is 1-32
    letters, digits, _ or -, the same on every report. ``section`` names one of the version's
    sections (None only for ``extra``). ``refs`` are ``path`` or ``path:line``, inside the repo;
    at least one unless ``missing``. Text goes through ``visuals._refuse_secrets``. The whole
    report is refused (``invalid``) or recorded, never part of it. An empty list is a report: the
    code matches the plan.

    Refused ``not_comparing`` unless the comparison is ``comparing``, ``review``, ``updating``
    (the code moved before the text was sent) or ``proposed`` with HEAD past ``commit_sha`` (it
    moved while the text was with the person). The latter drops the held text, and goes on as one
    made while ``updating``. For each item:

    * a new id is added ``open``; ``fixed`` on one is ``invalid``;
    * ``open``: its text is replaced;
    * ``to_fix``: ``fixed: true`` makes it ``fixed``, otherwise its text is replaced and it is
      ``open`` again, ``choice`` and ``note`` kept;
    * ``fixed``: ``fixed: true`` changes nothing; otherwise it differs again and is ``open``,
      even in the same words;
    * ``accepted``: the same text changes nothing. Other text is refused (``already_accepted``),
      because the person accepted what they read, and is reported under a new id.

    An id left out is untouched. The turn passes to the person (``review``) once no ``to_fix`` is
    left; until then the comparison stays ``comparing``. One made while ``updating`` stays there
    unless it leaves a difference in ``UNSETTLED``, which goes to ``review``. A report during ``review`` that changes
    anything still ends the screen the person is choosing on. ``visual.plan_changed`` is published.
    Returns ``{state, unanswered, turn, note}``: the ``to_fix`` ids not yet reported on, the turn to
    send a text with (:func:`propose`), and what the person last asked for in it."""
    from brindle import plan_docs

    p, ws = _require_session(db, caller, plan_id)
    n = plans._version_number(version)

    def reportable(c: sqlite3.Connection, p: dict) -> tuple[dict, dict]:
        v = _require_comparable(c, p, n)
        row = _row(c, p["id"], n)
        if row is None or row["state"] not in (COMPARING, REVIEW, UPDATING, PROPOSED):
            raise ServiceError("not_comparing", f"You haven't been asked to compare version {n} with the code.", 409)
        return v, row

    def moved_under(row: dict, head: str) -> None:
        """A text with the person is dropped only for code that moved under it."""
        if row["state"] == PROPOSED and head == row["commit_sha"]:
            raise ServiceError("not_comparing", f"Version {n}'s as-built text is with the person, and the code "
                               "hasn't moved since you reported on it.", 409)

    v, row = reportable(db.conn, p)
    head = _code_at(ws, commit)
    moved_under(row, head)
    sections = {s["id"] for s in plan_docs.revision(db, p["id"], v["rev"])["sections"]}
    items = _check_report(differences, sections)
    at = time.time() if now is None else now
    with plan_docs.revision_guard(db, p["id"]), db.tx() as c:
        p, _ = _require_session(db, caller, plan_id)
        _, row = reportable(c, p)
        moved_under(row, head)
        have = {d["id"]: d for d in _differences(c, p["id"], n)}
        changed = False
        for found, fixed in items:
            old = have.get(found["id"])
            if old is None and fixed:
                raise ServiceError("invalid", f"{found['id']} is new, so it can't be fixed already.", 400)
            if old is not None and old["state"] == FIXED and fixed:
                continue
            if old is not None and old["state"] == ACCEPTED:
                if (old["plan_says"], old["code_does"]) == (found["plan_says"], found["code_does"]):
                    continue
                raise ServiceError("already_accepted", f"The person accepted {found['id']} as they read it. Report "
                                   "what you found now under a new id.", 409)
            if old is not None and old["state"] == TO_FIX and fixed:
                new = {**old, "state": FIXED}
            else:
                new = {**(old or {}), **found, "state": OPEN}
            if new == old:
                continue
            c.execute("INSERT INTO plan_differences (plan_id, version, id, section, kind, plan_says, code_does, refs,"
                      " state, reported_at) VALUES (?,?,?,?,?,?,?,?,?,?) ON CONFLICT(plan_id, version, id) DO UPDATE"
                      " SET section=excluded.section, kind=excluded.kind, plan_says=excluded.plan_says,"
                      " code_does=excluded.code_does, refs=excluded.refs, state=excluded.state,"
                      " reported_at=excluded.reported_at",
                      (p["id"], n, new["id"], new["section"], new["kind"], new["plan_says"], new["code_does"],
                       json.dumps(new["refs"]), new["state"], at))
            have[found["id"]] = new
            changed = True

        unanswered = [i for i, d in have.items() if d["state"] == TO_FIX]
        state, dropped = row["state"], {}
        if state == PROPOSED:       # the text with the person no longer describes the code
            _discard_text(c, row, at)
            state, dropped = UPDATING, {"as_built_rev": None, "as_built_by": None}
        if state == COMPARING and not unanswered:
            state = REVIEW
        elif state == UPDATING and any(d["state"] in UNSETTLED for d in have.values()):
            state = REVIEW
        c.execute("UPDATE plan_comparisons SET reported_at=?, commit_sha=? WHERE plan_id=? AND version=?",
                  (at, head, p["id"], n))
        if state != row["state"] or state == REVIEW and (changed or head != row["commit_sha"]):
            _move(c, row, state, **dropped)
        row = _row(c, p["id"], n)
    bus.publish_agent(db, "visual.plan_changed", p["root_id"], visual=p["id"], rev=p["rev"])
    return {"state": state, "unanswered": unanswered, "turn": row["turn"], "note": row["note"]}


def _check_report(differences: Any, sections: set[str]) -> list[tuple[dict, bool]]:
    """Each reported item as it is stored, with its ``fixed``; refused whole (``invalid``)."""
    def refuse(why: str) -> ServiceError:
        return ServiceError("invalid", why, 400)

    if not isinstance(differences, list):
        raise refuse("differences must be a list")
    items = []
    for raw in differences:
        if not isinstance(raw, dict):
            raise refuse("each difference is an object")
        id_, kind, section, fixed = raw.get("id"), raw.get("kind"), raw.get("section"), raw.get("fixed", False)
        if not isinstance(id_, str) or not visuals.OPTION_ID.fullmatch(id_):
            raise refuse("a difference's id is 1-32 letters, digits, _ or -")
        if kind not in KINDS:
            raise refuse(f"{id_}: kind is one of {', '.join(KINDS)}")
        if not (section is None and kind == "extra" or isinstance(section, str) and section in sections):
            raise refuse(f"{id_}: section is the id of one of this version's sections (only an extra has none)")
        if not isinstance(fixed, bool):
            raise refuse(f"{id_}: fixed is true or false")
        texts = {k: visuals._text(raw.get(k), f"{id_}: {k}", visuals.MAX_NOTE) or ""
                 for k in ("plan_says", "code_does")}
        refs = plans._strings(raw.get("refs"), f"{id_}: refs", plans.MAX_FILES, plans.MAX_PATH)
        if not refs and kind != "missing":
            raise refuse(f"{id_}: refs says where in the code this is")
        if not all(_inside_repo(ref) for ref in refs):
            raise refuse(f"{id_}: each ref is path or path:line, from the repo root")
        visuals._refuse_secrets([(f"{id_}: {k}", text) for k, text in [*texts.items(), ("refs", "\n".join(refs))]])
        items.append(({"id": id_, "section": section, "kind": kind, **texts, "refs": refs}, fixed))
    return items


def _inside_repo(ref: str) -> bool:
    """Whether ``ref`` is ``path`` or ``path:line`` with a path that stays inside the repo."""
    path, colon, line = ref.partition(":")
    if colon and not line.isdecimal():
        return False
    return bool(path) and not path.startswith(("/", "\\", "~")) and ".." not in path.replace("\\", "/").split("/")


# -- part 2: review ------------------------------------------------------------------------


def choose(db: DB, plan_id: str, version: Any, turn: Any, choices: Any, *, approval: Any,
           now: float | None = None) -> dict:
    """The person sends their choices: ``[{id, choice: fix | accept, note}]``, for every ``open``
    difference (else ``unreviewed``, naming the ids) and any ``accepted`` one they changed their
    mind about. Refused ``not_reviewing`` unless the comparison is in ``review``; a second press
    has the turn before, so it is ``stale``. All of it is recorded or none.

    It goes through :func:`_pass_to_session`: to ``comparing`` with a ``fix`` among them, so the
    session fixes and re-checks those, else to ``updating``, so the session writes the plan as the
    code has it. With nothing chosen and nothing accepted there is nothing to record
    (``changed: False``)."""
    plans._person_only(plan_id, approval, "reviews a comparison")
    n = plans._version_number(version)
    picked = _check_choices(choices)

    def check(c: sqlite3.Connection, p: dict, row: dict | None) -> bool:
        _require_comparable(c, p, n)
        _require_turn(row, turn)        # before the state: a second press has the turn before
        if row is None or row["state"] != REVIEW:
            raise ServiceError("not_reviewing", "There is nothing to review now.", 409)
        now_at = {d["id"]: d["state"] for d in _differences(c, p["id"], n)}
        other = [i for i in picked if now_at.get(i) not in (OPEN, ACCEPTED)]
        if other:
            raise ServiceError("invalid", f"these aren't differences to choose on: {', '.join(other)}", 400)
        left = [i for i, state in now_at.items() if state == OPEN and i not in picked]
        if left:
            raise ServiceError("unreviewed", f"Choose fix or accept for: {', '.join(left)}", 409, ids=left)
        return True

    def move(c: sqlite3.Connection, p: dict, row: dict | None, at: float) -> None:
        for id_, (choice, note) in picked.items():
            c.execute("UPDATE plan_differences SET state=?, choice=?, note=?, chosen_at=?"
                      " WHERE plan_id=? AND version=? AND id=?",
                      (TO_FIX if choice == FIX else ACCEPTED, choice, note, at, p["id"], n, id_))
        if any(d["state"] == TO_FIX for d in _differences(c, p["id"], n)):
            _move(c, row, COMPARING)
        else:
            _move(c, row, UPDATING, note=None)

    p = plans._row(db, plan_id)
    if not picked and not any(d["state"] == ACCEPTED for d in _differences(db.conn, p["id"], n)):
        visuals._unlocked(p["root_id"])
        check(db.conn, p, _row(db.conn, p["id"], n))
        return {"version": n, "changed": False}
    return _pass_to_session(db, plan_id, n, check, move, approval=approval, now=now)


def _check_choices(choices: Any) -> dict[str, tuple[str, str | None]]:
    """The person's choices as ``{id: (choice, note)}``."""
    if not isinstance(choices, list):
        raise ServiceError("invalid", "choices must be a list", 400)
    picked: dict[str, tuple[str, str | None]] = {}
    for item in choices:
        if not (isinstance(item, dict) and isinstance(item.get("id"), str) and item["id"] not in picked
                and item.get("choice") in (FIX, ACCEPT)):
            raise ServiceError("invalid", "each choice names one difference's id once, with fix or accept", 400)
        picked[item["id"]] = (item["choice"], visuals._text(item.get("note"), "note", visuals.MAX_NOTE))
    visuals._refuse_secrets([("your note", note) for _, note in picked.values()])
    return picked


def _fix_message(p: dict, row: dict, to_fix: list[dict]) -> str:
    """Ask the session to make the code match the plan for each of ``to_fix`` (id, both texts,
    refs, the person's note), commit, check each again and that the rest still hold, and report
    every one by its id, ``fixed`` or as it still differs, with the new commit. Accepted
    differences are to be left alone."""
    lines = [f"The person asked you to fix these differences between version {row['version']} of plan {p['id']} "
             "and the code. Change the code so it matches the plan for each one:"]
    for d in to_fix:
        lines.append(f"- {d['id']}\n  The plan says: {d['plan_says']}\n  The code does: {d['code_does']}")
        if d["refs"]:
            lines.append(f"  Where: {', '.join(d['refs'])}")
        if d["note"]:
            lines.append(f"  Their note: {d['note']}")
    lines.append("Leave the differences they accepted as they are. Then commit, check each of these again and that "
                 "the rest of the plan still holds, and report every one by its id with report_plan_differences("
                 f"plan_id=\"{p['id']}\", version={row['version']}, commit=<the new commit>, differences=[...]): "
                 "fixed=true, or as it still differs.")
    return "\n".join(lines)


# -- part 3: update ------------------------------------------------------------------------


def ask_for_update(db: DB, plan_id: str, version: Any, turn: Any, note: str | None = None, *, approval: Any,
                   now: float | None = None) -> dict:
    """The person asks for the plan to be updated to as-built: after a re-check left nothing
    unsettled, or to have a text they are reading rewritten. Through :func:`_pass_to_session`
    to ``updating``. From ``review``, refused (``unsettled``, naming the ids) while a difference is
    in ``UNSETTLED``, and ``nothing_to_update`` with none accepted. From ``proposed``, ``note``
    (required there) says what to write differently and the held text is discarded. While
    ``updating`` it is the double press. Any other state is refused ``not_reviewing``."""
    note = visuals._text(note, "note", visuals.MAX_NOTE)
    visuals._refuse_secrets([("your note", note)])

    def check(c: sqlite3.Connection, p: dict, row: dict | None) -> bool:
        _require_comparable(c, p, version)
        if row is not None and row["state"] == UPDATING:
            return False
        _require_turn(row, turn)
        if row is None or row["state"] not in (REVIEW, PROPOSED):
            raise ServiceError("not_reviewing", "The plan can't be updated to as-built now.", 409)
        if row["state"] == PROPOSED:
            if not note:
                raise ServiceError("invalid", "Say what to write differently.", 400)
            return True
        differences = _differences(c, p["id"], version)
        left = [d["id"] for d in differences if d["state"] in UNSETTLED]
        if left:
            raise ServiceError("unsettled", f"Settle these first: {', '.join(left)}", 409, ids=left)
        if not any(d["state"] == ACCEPTED for d in differences):
            raise ServiceError("nothing_to_update", "The code matches the plan: there is nothing to update.", 409)
        return True

    def move(c: sqlite3.Connection, p: dict, row: dict | None, at: float) -> None:
        _discard_text(c, row, at)
        # The note is kept: a session that replaces this one has to hear it too.
        _move(c, row, UPDATING, note=note, as_built_rev=None, as_built_by=None)

    return _pass_to_session(db, plan_id, version, check, move, approval=approval, now=now)


def _update_message(p: dict, row: dict, differences: list[dict]) -> str:
    """Ask the session to write the plan as the code has it, with ``propose_as_built``: the
    accepted differences and their notes, and that fixed ones already match. It changes the
    sections that differ and leaves the rest. Names ``commit_sha``, and says to report again
    first if the code has moved past it."""
    n = row["version"]
    lines = [
        f"The person asked you to update version {n} of plan {p['id']} to as-built: write the plan as the code has it "
        f"with propose_as_built(plan_id=\"{p['id']}\", version={n}, turn={row['turn']}, edits=[...]). The edits apply to version {n}'s own "
        "text: change the text of the sections that differ from the code and leave the rest."
    ]
    if row["note"]:
        lines.append(f"They asked for this in the text: {row['note']}")
    accepted = [d for d in differences if d["state"] == ACCEPTED]
    if accepted:
        lines.append("They accepted these differences, so the text should say what the code does:")
        for d in accepted:
            where = f" (section {d['section']})" if d["section"] else " (not in the plan)"
            lines.append(f"- {d['id']}{where}\n  The plan says: {d['plan_says']}\n  The code does: {d['code_does']}")
            if d["note"]:
                lines.append(f"  Their note: {d['note']}")
    fixed = [d["id"] for d in differences if d["state"] == FIXED]
    if fixed:
        lines.append(f"These were fixed, so the code already matches the plan there: {', '.join(fixed)}.")
    lines.append(f"The last report checked the code at commit {row['commit_sha'][:12]}. If the code has moved past it, "
                 "check again and call report_plan_differences first, with an empty list if nothing else differs.")
    return "\n".join(lines)


def propose(db: DB, caller: Agent | None, plan_id: str, version: Any, turn: Any, edits: Any, *,
            now: float | None = None) -> dict:
    """The session's as-built text, as ``edits`` (``plans._check_edits``, ``plans._apply_edits``)
    to version ``version``'s own text: always to that, so sending them again gives the same text.
    Refused ``not_updating`` unless the comparison is ``updating`` or ``proposed`` (which replaces
    the text and discards the one before), ``stale`` unless ``turn`` is the comparison's, so a text
    written before the person asked for something else can't land (the refusal says what they ask), ``code_moved`` or ``uncommitted`` unless the checkout is
    still at ``commit_sha`` (:func:`_code_at`), ``unchanged`` if it reads like the version, and
    ``live_sections`` as the module says. A refusal leaves a text already with the person there.
    Checked as ``plans.propose`` checks a revision's text (sections, visuals, secrets). Decisions,
    split and ask are the version's.

    Holds it as the module says, with ``as_built_by`` the caller. Stored with ``plan_docs.keep``
    (``stored`` False), the current revision kept first; not with ``plan_docs.insert_revision``,
    which withdraws the current version's sign-offs. A text that changes only accepted sections
    then becomes the next version in this transaction (:func:`_finish`); any other waits in
    ``proposed``, leaving ``plans``, ``visuals`` and the Library untouched. Returns
    ``{rev, version, turn}``, ``version`` None while it waits, ``turn`` to replace it with."""
    from brindle import plan_docs

    p, ws = _require_session(db, caller, plan_id)
    n = plans._version_number(version)
    plans._check_edits(edits)

    def writable(c: sqlite3.Connection, p: dict) -> tuple[dict, dict]:
        v = _require_comparable(c, p, n)
        row = _row(c, p["id"], n)
        if row is None or row["state"] not in (UPDATING, PROPOSED):
            raise ServiceError("not_updating", f"You haven't been asked to update version {n} to as-built.", 409)
        if type(turn) is not int or turn != row["turn"]:
            raise ServiceError("stale", "The comparison has moved on since you were given that turn. This is what the "
                               f"person asks now:\n{_update_message(p, row, _differences(c, p['id'], n))}", 409,
                               turn=row["turn"])
        return v, row

    v, row = writable(db.conn, p)
    head = _code_at(ws, row["commit_sha"])
    was = plan_docs.revision(db, p["id"], v["rev"])
    lede, parts = _as_built_text(p["id"], edits, was)
    markdown = plan_docs.render(lede, parts)
    if markdown == plan_docs.render(was["lede"], was["sections"]):
        raise ServiceError("unchanged", f"That reads like version {n}: change what differs from the code.", 400)
    # As plans.edit: a lede that leaves a heading names the plan.
    title = plans._title(lede) if lede != was["lede"] else None
    title = visuals._text(title, "title", visuals.MAX_TITLE) or was.get("title")
    visuals._refuse_secrets([("the plan", markdown), ("the title", title)])
    had = {s["id"]: s for s in was["sections"]}
    kept = {s["id"] for s in parts}
    changed = [s["id"] for s in parts if had.get(s["id"]) != s] + [sid for sid in had if sid not in kept]
    if lede != was["lede"]:
        changed.append(plan_docs.LEDE)
    at = time.time() if now is None else now
    with plan_docs.revision_guard(db, p["id"]), db.tx() as c:
        p, _ = _require_session(db, caller, plan_id)
        _, row = writable(c, p)
        if row["commit_sha"] != head:
            raise ServiceError("code_moved", "A newer report moved the commit; send the text again.", 409)
        if plans.sharing(db, p)["live"] and _shape(parts) != _shape(was["sections"]):
            raise ServiceError("live_sections", "This plan is co-edited in a live draft, which takes section text only: "
                               "keep the same sections, with their titles, kinds and captions, and change their text.",
                               409)
        plan_docs.keep(c, plan_docs.revision(db, p["id"]))      # the current revision, before one lands above it
        _discard_text(c, row, at)
        rev = db.next_plan_rev(c, p["id"])
        plan_docs.keep(c, {"plan_id": p["id"], "rev": rev, "author": plan_docs.SUPERVISOR, "source": AS_BUILT,
                           "lede": lede, "sections": parts, "markdown": markdown, "decisions": was["decisions"],
                           "split": was["split"], "ask": was["ask"], "changed": changed, "created_at": at,
                           "title": title, "stored": False})
        _move(c, row, PROPOSED, as_built_rev=rev, as_built_by=caller.id)
        made = queued = None
        if _only_accepted(was, lede, parts, _differences(c, p["id"], n)):
            made, queued = _finish(db, c, p, _row(c, p["id"], n), at)
            plan_docs.record_event(c, p["id"], f"as_built:{rev}", "sign_off", plan_docs.PERSON, at,
                                   rev=rev, version=made)
    bus.publish_agent(db, "visual.plan_changed", p["root_id"], visual=p["id"], rev=rev if made else p["rev"])
    if queued is not None:
        plans.push_queued(db, p["root_id"], queued)
    return {"rev": rev, "version": made, "turn": row["turn"] + 1}


def _only_accepted(was: dict, lede: str, parts: list[dict], differences: list[dict]) -> bool:
    """Whether the text ``lede`` and ``parts`` changes nothing from revision ``was`` but sections an
    accepted difference names, and only their text: the lede (and so the title) is the same, and so
    are the sections there are, their order, titles, kinds and captions. The texts are compared, never
    what the session says it changed. An accepted ``extra`` names no section, so it vouches for none."""
    named = {d["section"] for d in differences if d["state"] == ACCEPTED}
    return (lede == was["lede"] and _shape(parts) == _shape(was["sections"])
            and all(s["id"] in named or s["markdown"] == old["markdown"] for s, old in zip(parts, was["sections"])))


def _as_built_text(plan_id: str, edits: list[dict], was: dict) -> tuple[str, list[dict]]:
    """Revision ``was``'s lede and sections with ``edits`` applied, what they change checked as a
    revision's text is. What they leave alone stays exactly as ``was`` has it."""
    from brindle import plan_docs

    lede, parts = plans._apply_edits(plan_id, edits, was["lede"], was["sections"])
    if lede != was["lede"]:
        lede = plan_docs._body_text(lede, "markdown", plans.MAX_MARKDOWN).strip()
    if len(parts) > plan_docs.MAX_SECTIONS:
        raise ServiceError("invalid", f"a plan may have at most {plan_docs.MAX_SECTIONS} sections", 400)
    had = {s["id"]: s for s in was["sections"]}
    parts = [s if s == had.get(s["id"]) else plan_docs.parse_sections([s])[0] for s in parts]
    if len(plan_docs.render(lede, parts).encode("utf-8")) > plans.MAX_MARKDOWN:
        raise ServiceError("too_big", f"a plan may be at most {plans.MAX_MARKDOWN // 1024} KB of markdown", 400)
    return lede, parts


def _shape(sections: list[dict]) -> list[tuple]:
    """What a live draft, or accepting a difference, can't change: which sections there are, and all but their text."""
    return [(s["id"], s["title"], s["kind"], s.get("caption")) for s in sections]


def _held_text(c: sqlite3.Connection, row: dict | None) -> int | None:
    """The revision number of the text waiting for the person, or None. A draft that was opened
    over it without :func:`close_for_draft` and then discarded drops it too."""
    if row is None or row["state"] != PROPOSED:
        return None
    held = c.execute("SELECT rev FROM plan_revisions WHERE plan_id=? AND rev=? AND discarded_at IS NULL",
                     (row["plan_id"], row["as_built_rev"])).fetchone()
    return held["rev"] if held else None


def changes(db: DB, plan_id: str, version: Any) -> dict:
    """The held text against version ``version``: ``plan_docs.compare_revisions``, as the
    reader's "What changed" reads it. ``not_found`` when no text is held."""
    from brindle import plan_docs

    p = plans._row(db, plan_id)
    n = plans._version_number(version)
    held = _held_text(db.conn, _row(db.conn, p["id"], n))
    if held is None:
        raise ServiceError("not_found", "no as-built text is waiting on this version", 404)
    v = plans._version_row(db.conn, p["id"], n)
    return plan_docs.compare_revisions(plan_docs.detail(plan_docs.revision(db, p["id"], held)),
                                       plan_docs.detail(plan_docs.revision(db, p["id"], v["rev"])))


def approve(db: DB, plan_id: str, version: Any, turn: Any, *, approval: Any, now: float | None = None) -> dict:
    """Approve as built: the person read a text that changes more than what they accepted, and it
    becomes version N+1 (:func:`_finish`), with no Build after it. Once version N is archived and the
    next is as-built from it, a second press answers with that one.

    One transaction under ``plan_docs.revision_guard``: re-read; refuse ``not_proposed`` and
    ``stale``; then :func:`_finish`. Returns ``{version: N+1, changed}``."""
    from brindle import plan_docs

    plans._person_only(plan_id, approval, "approves a plan as built")
    n = plans._version_number(version)
    p = plans._row(db, plan_id)
    visuals._unlocked(p["root_id"])
    at = time.time() if now is None else now
    with plan_docs.revision_guard(db, p["id"]), db.tx() as c:
        p = plans._row(db, p["id"])
        row = _row(c, p["id"], n)
        if row is not None and row["state"] == DONE:      # a second press, before the turn: it has the one before
            made = c.execute("SELECT MIN(version) FROM plan_versions WHERE plan_id=? AND version>?"
                             " AND as_built_commit IS NOT NULL", (p["id"], n)).fetchone()[0]
            return {"version": made, "changed": False}
        if _held_text(c, row) is None:
            raise ServiceError("not_proposed", "There is no as-built text waiting to be approved.", 409)
        _require_turn(row, turn)
        new, queued = _finish(db, c, p, row, at)
    bus.publish_agent(db, "visual.plan_changed", p["root_id"], visual=p["id"], rev=row["as_built_rev"])
    if queued is not None:
        plans.push_queued(db, p["root_id"], queued)
    return {"version": new, "changed": True}


def _finish(db: DB, c: sqlite3.Connection, p: dict, row: dict, at: float) -> tuple[int, int | None]:
    """Make the held text of comparison ``row`` version N+1 and the plan of record, in the caller's
    transaction ``c`` under ``plan_docs.revision_guard``: insert it
    (``as_built_commit`` from ``commit_sha``, ``as_built_by``, ``approved_at``, N's state,
    ``built_at``, ``shipped_at`` and ``asked_by``), archive N and any version before it, move
    ``plans`` rev and markdown to the text (as ``plans.discard_draft`` moves it back), record the
    ``verdict:<rev>`` event, comparison ``done``.

    It never starts a build, claims it in the Library or dispatches approved tasks, and the
    session isn't told to start anything. ``plans.build`` refuses an as-built version that isn't
    building (``as_built``) before the Library claim. Every way to build goes through it. So if N
    was never built, the plan becomes ``approved``, holding nothing: the work queued behind it is
    held for the session to decide (``plans.hold_unbuildable``). Returns N+1 and the message naming
    that work, for ``plans.push_queued`` after the transaction."""
    from brindle import plan_docs
    from brindle.pro import shared_docs

    n, held = row["version"], row["as_built_rev"]
    built = _require_comparable(c, p, n)["built_at"] is not None
    new = plans._next_version(c, p["id"])
    c.execute("INSERT INTO plan_versions (plan_id, version, rev, state, asked_by, asked_at, approved_at, built_at,"
              " shipped_at, as_built_commit, as_built_by) SELECT plan_id, ?, ?, state, asked_by, ?, ?, built_at,"
              " shipped_at, ?, ? FROM plan_versions WHERE plan_id=? AND version=?",
              (new, held, at, at, row["commit_sha"], row["as_built_by"], p["id"], n))
    c.execute("UPDATE plan_versions SET state=?, archived_at=? WHERE plan_id=? AND version<? AND state<>?",
              (plans.V_ARCHIVED, at, p["id"], new, plans.V_ARCHIVED))
    queued = None
    state = c.execute("SELECT state FROM plans WHERE id=?", (p["id"],)).fetchone()["state"]
    if not built and state in (*plans.HOLDING, plans.CLOSED):
        if state != plans.CLOSED:       # a closed plan's work is held already
            queued = plans.hold_unbuildable(c, p, at)
        c.execute("UPDATE plans SET state='approved' WHERE id=?", (p["id"],))
    text = plan_docs.revision(db, p["id"], held)
    c.execute("UPDATE plans SET rev=?, markdown=?, updated_at=? WHERE id=?", (held, text["markdown"], at, p["id"]))
    if text["title"]:
        c.execute("UPDATE visuals SET title=? WHERE id=?", (text["title"], p["id"]))
    shared_docs.clear_refusal(c, p["id"])      # a new current text for the Library to judge
    plan_docs.record_event(c, p["id"], f"verdict:{held}", "sign_off", plan_docs.PERSON, at, rev=held)
    _move(c, row, DONE)
    return new, queued


def close_for_draft(c: sqlite3.Connection, plan_id: str, version: int, at: float) -> None:
    """In ``plans.start_draft``'s transaction, when it opens a draft on ``version``: close the
    comparison unless it is ``done``, and discard its held text."""
    row = _row(c, plan_id, version)
    if row is None or row["state"] == DONE:
        return
    _discard_text(c, row, at)
    _move(c, row, CLOSED, as_built_rev=None, as_built_by=None)


# -- the Library ----------------------------------------------------------------------------


def unsent_version(c: sqlite3.Connection, plan_id: str, rev: int) -> int | None:
    """The version made as built at the plan's current revision ``rev`` that the Library doesn't
    hold yet, or None."""
    row = c.execute("SELECT version FROM plan_versions WHERE plan_id=? AND rev=? AND as_built_commit IS NOT NULL"
                    " AND library_rev IS NULL", (plan_id, rev)).fetchone()
    return row["version"] if row else None


def reach_library(db: DB, p: dict, head: Any, drafting: bool) -> None:
    """In a shared plan's send (``shared_docs._send``), after its text and before its comments: once
    the Library holds an as-built version, record its ``library_rev`` and tell the approvers, once.

    Without a live draft the send has just posted the text. With one (``drafting``), text goes only
    into the draft (:func:`freeze_in_library`). Every step is decided from what the Library holds
    now, so a call that failed or lost its answer isn't repeated: a later sync goes on from there."""
    from brindle.pro import shared_docs

    n = unsent_version(db.conn, p["id"], p["rev"])
    if n is None:
        return
    share = shared_docs.link(db, p["id"])
    if share["local_rev"] != p["rev"]:
        if not drafting or not freeze_in_library(db, p, share, head):
            return
        share = shared_docs.link(db, p["id"])
    needs = plans.sharing(db, p)["needs_approvers"]
    with db.tx() as c:
        if c.execute("UPDATE plan_versions SET library_rev=? WHERE plan_id=? AND version=? AND library_rev IS NULL",
                     (share["remote_rev"], p["id"], n)).rowcount and needs:
            _tell_approvers(db, c, p)


def freeze_in_library(db: DB, p: dict, share: dict, head: Any) -> bool:
    """Bring the plan's current revision to the Library through its live draft: open a new draft on
    the version frozen there, write the sections the as-built text changed, and freeze it once the
    Library's draft reads as that text does (the relay carries the writing, so usually a sync later).
    Returns whether the Library now holds the version. Texts are compared, both sides, as an import
    keeps them (``shared_docs.kept_text``).

    Words someone else wrote into the draft, found when it is read, are never overwritten and stop
    the freeze: the version stands here and the Library keeps what it has. The freeze names the
    draft's ``seq`` as read, so the Library refuses it when a teammate typed since. A Library from
    before the as_built mark takes no ``seq`` and freezes those words with it. So
    ``plan_comparisons.library_rev`` keeps the revision the draft was at when
    the freeze was asked: a freeze made after it is taken as this version, extra words and all, even
    when its answer was lost, rather than tried again on every sync. A freeze the Library refused
    clears it. Those extra words are in the
    Library and not here, so a later update is compared with what the Library froze, and its change
    goes on top of them."""
    from brindle import plan_docs, plan_rebase
    from brindle.pro import analysis_docs as ad
    from brindle.pro import live_docs, shared_docs

    def call(method: str, tail: str, body: dict | None) -> tuple[int, dict]:
        return ad._call(method, shared_docs._path(head.doc_id, tail), body, client=head.client, store=head.store)

    def ask(method: str, tail: str, body: dict | None = None) -> dict | None:
        if tail == "/freeze":
            status, got = shared_docs.as_built_write(lambda b: call(method, tail, b), body, seq=draft["seq"])
        else:
            status, got = call(method, tail, body)
        if tail == "/freeze" and 400 <= status < 500:       # refused: a freeze made from here on isn't this one
            with db.tx() as c:
                c.execute("UPDATE plan_comparisons SET library_rev=NULL WHERE plan_id=? AND as_built_rev=?",
                          (p["id"], p["rev"]))
        if status != 200:
            log.info("plan %s: the Library refused the as-built text (%s), kept for the next sync", p["id"],
                     got.get("error"))
            return None
        return got

    def kept(sid: str, text: str) -> str:
        return shared_docs.kept_text("lede" if sid == plan_docs.LEDE else "markdown", text)

    def texts(revision: dict) -> dict[str, str]:
        out = {plan_docs.LEDE: revision["lede"], **{s["id"]: s["markdown"] for s in revision["sections"]}}
        return {sid: kept(sid, text) for sid, text in out.items()}

    def reads_as(draft: dict, want: dict[str, str]) -> bool:
        there = draft.get("texts") or {}       # an empty text has no container in the draft
        return all(kept(sid, there.get(sid, "")) == text for sid, text in want.items())

    target = texts(plan_docs.revision(db, p["id"]))
    previous = texts(plan_docs.revision(db, p["id"], share["local_rev"]))
    # What the Library froze as the version before, while that is still its head.
    froze = texts(head.view) if head.view.get("rev") == share["remote_rev"] else previous
    onto = {sid: plan_rebase.rebase(previous[sid], want, froze[sid])
            for sid, want in target.items() if sid in previous and sid in froze}
    if len(onto) == len(target) and not any(m.collisions for m in onto.values()):
        target, previous = {sid: m.text for sid, m in onto.items()}, froze
    # Else a teammate's words are where the change goes: the draft, once open, stops it below.
    asked = db.conn.execute("SELECT library_rev FROM plan_comparisons WHERE plan_id=? AND as_built_rev=?",
                            (p["id"], p["rev"])).fetchone()["library_rev"]
    draft = ask("GET", "/draft")
    if draft is None:
        return False
    if type(draft.get("frozen")) is int and not reads_as(draft, target) and reads_as(draft, froze):
        try:        # the version approved before is still frozen there
            opened = shared_docs.open_draft(db, p["id"], client=head.client, store=head.store, held=draft["frozen"])
        except (ServiceError, RuntimeError) as e:       # the rest of the send goes on
            log.info("plan %s: the Library didn't open a draft (%s), kept for the next sync", p["id"], e)
            return False
        draft = None if opened is None else ask("GET", "/draft")
        if draft is None:
            return False
    if type(draft.get("frozen")) is not int:
        replica = live_docs._replica(db, head.doc_id)
        if replica is None:
            return False
        here, edits = replica.sections(), []
        for sid, want in target.items():
            if sid not in previous:
                return False
            there = here.get(sid, "")       # an empty text has no container in the draft
            # Words there that the change doesn't account for are someone's. A write cut short
            # leaves part of the change, which this accounts for: the rest is applied, once.
            merged = plan_rebase.rebase(previous[sid], want, kept(sid, there))
            if merged.collisions or merged.text != want:
                return False
            if kept(sid, there) != want:
                applied = plan_rebase.rebase(there, want, there).applied
                edits += [(sid, h) for h in sorted(applied, key=lambda h: h.start, reverse=True)]
        if edits:
            live_docs.note_seed(db, head.doc_id, here, replica.version())      # so the daemon sends the edits
            for sid, h in edits:
                replica.replace(sid, h.start, h.end - h.start, h.text)
            return False
        if not reads_as(draft, target):
            return False
        asked = draft["rev"]        # kept before the call, whose answer can be lost
        with db.tx() as c:
            c.execute("UPDATE plan_comparisons SET library_rev=? WHERE plan_id=? AND as_built_rev=?",
                      (asked, p["id"], p["rev"]))
        if ask("POST", "/freeze", {"rev": asked}) is None:
            return False
        draft = ask("GET", "/draft")
    if draft is None or type(draft.get("frozen")) is not int:
        return False
    if not reads_as(draft, target):
        if asked is None or draft["frozen"] <= asked:
            return False        # frozen from other words, before this one was asked for
        log.warning("plan %s: the Library's version %s holds words typed as it was frozen", p["id"], draft["frozen"])
    view = ask("GET", "")
    if view is None:
        return False
    with db.tx() as c:
        shared_docs._set_head(c, p["id"], draft["frozen"], p["rev"])
        shared_docs._set_draft_frozen(c, p["id"], draft["frozen"])
    head.view = view
    return True


def _tell_approvers(db: DB, c: sqlite3.Connection, p: dict) -> None:
    """One comment on the plan, sent like any other, saying it was updated to match the code and
    what changed, which the Library's own notice doesn't (module docstring). It isn't feedback for
    the session, so it is marked sent to it."""
    from brindle import plan_docs

    cur = plan_docs.revision(db, p["id"])
    before = c.execute("SELECT rev FROM plan_versions WHERE plan_id=? AND rev<? AND state=? ORDER BY version DESC"
                       " LIMIT 1", (p["id"], p["rev"], plans.V_ARCHIVED)).fetchone()
    was = {s["id"]: s for s in plan_docs.revision(db, p["id"], before["rev"])["sections"]} if before else {}
    now = {s["id"]: s for s in cur["sections"]}
    changed = [(now.get(sid) or was[sid])["title"] for sid in dict.fromkeys([*was, *now]) if was.get(sid) != now.get(sid)]
    text = (f"This plan was updated to match the code. Changed: {', '.join(changed) or 'the overview'}. "
            "This version needs no approval; comment as on any other.")
    tid = plan_docs.file_thread(c, p["id"], p["rev"], "comment", {"kind": "section", "section": cur["sections"][0]["id"]},
                                plan_docs.PERSON, text[:visuals.MAX_NOTE])
    plan_docs.mark_sent(c, [tid], p["rev"])
