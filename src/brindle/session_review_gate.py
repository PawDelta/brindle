"""One review of a whole session's combined diff before brindle lands its PR.

Each worker branch is reviewed on its own before it merges into the session
branch; what those reviews can't see is how the branches interact. So before
brindle opens or pushes a session PR itself (a goal phase's landing,
routes_actions.land_phase_pr) or prepares one for the person's approval
(routes_actions.prepare_pr), one reviewer reads the session's whole change,
merge base to the commit being landed. ``hold`` is the gate both call:

- once per session head: the claim on a head is a row of
  ``session_review_gates``, inserted by one caller only (daemon or CLI); any
  other trigger for that head finds it and waits for the same review, never
  starting or replacing one;
- a clean verdict lets the landing go ahead, its minor findings in the PR's
  body (``pr_notes``); one with blockers holds it, and the supervisor is told
  (once) to assign fix tasks. The landing resumes by itself on the fixed
  commit: a new HEAD is reviewed afresh, and a held phase landing moves its
  pin to the commit the phase's checks pass on next;
- a decision the supervisor records (record_audit_decision) lets the same
  head be reviewed again, the decision in the brief;
- a reviewer that stops without a verdict is replaced once; when the second
  one stops too the landing goes ahead without this review, which the PR's
  body and the supervisor are told.
"""

from __future__ import annotations

import hashlib
import logging
import re
import time
from dataclasses import dataclass

from brindle import bus, gates, git
from brindle.config import workspace_config
from brindle.db import DB, Agent, Workspace
from brindle.review_verdict import BUG_CHECKLIST   # the branch reviewer's checklist: one copy

log = logging.getLogger(__name__)

# A reviewer may stop without a verdict: it is replaced once, then the landing goes ahead without it.
ATTEMPTS = 2

_DECISION = "Accepted decision / scope exclusion:\n"
_DECISIONS = re.compile(re.escape(_DECISION) + r"(.*?)(?=\n\n(?:Accepted decision / scope exclusion:|Audit of )|\Z)",
                        re.S)
_SECTION = r"^[#*_\s]*{}\b[^\n:]*:[*_]*"
_MINOR = re.compile(_SECTION.format("minor"), re.I | re.M)
_BLOCKERS = re.compile(_SECTION.format("blockers"), re.I | re.M)
_NOTHING = re.compile(r"^\W*(none|nothing|no (minor )?(issues|findings))\W*$", re.I)


@dataclass
class Gate:
    root_id: str
    branch: str
    sha: str
    decisions: str
    state: str          # reviewing | clean | blocked | failed
    reviewer_id: str | None
    summary: str | None
    attempts: int
    started_at: float


def accepted_decisions(history: str | None) -> list[str]:
    """The decisions recorded with record_audit_decision, from ``audit_history``
    (whose audit reports, recorded on every audit, don't count)."""
    return [d.strip() for d in _DECISIONS.findall(history or "") if d.strip()]


def _decisions_key(decisions: list[str]) -> str:
    return hashlib.sha1("\n\0".join(decisions).encode()).hexdigest()[:16] if decisions else ""


def _row(db: DB, root_id: str, branch: str, sha: str, decisions: str) -> Gate | None:
    r = db.conn.execute("SELECT * FROM session_review_gates WHERE root_id = ? AND branch = ? AND sha = ?"
                        " AND decisions = ?", (root_id, branch, sha, decisions)).fetchone()
    return Gate(**dict(r)) if r else None


def is_reviewer(db: DB, agent_id: str) -> bool:
    """Whether ``agent_id`` is a session review's reviewer: not a worker the session waits on."""
    return db.conn.execute("SELECT 1 FROM session_review_gates WHERE reviewer_id = ?", (agent_id,)).fetchone() is not None


def hold(db: DB, root: Agent, ws: Workspace, sha: str, *, phase: str | None = None,
         start: bool = True) -> str | None:
    """Why the landing of ``sha`` on the session's PR must wait for the session
    review; None when it may go ahead (reviewed clean, the review turned off,
    or its reviewers stopped without a verdict). Starts the review of ``sha``
    the first time a landing asks for it; with ``start`` false, a commit not
    yet reviewed is None (a caller's cheap look before its own guards).
    ``phase``: the goal phase whose pinned landing asks; a blocked pin moves
    to the commit the phase's checks pass on next, when that commit comes
    after it."""
    if not workspace_config(ws, session=True).session_review:
        return None
    ap = db.get_autopilot(root.id)
    decisions = accepted_decisions(ap.audit_history if ap else None)
    key = (root.id, ws.branch, sha, _decisions_key(decisions))
    gate = _row(db, *key)
    if gate is None:
        if not start:
            return None
        if unreported := _unreported_worker(db, ws):
            # A verdict on the session checkout would be that worker's branch review (pipeline.on_review).
            return f"{unreported.id} works in the session's checkout and hasn't reported"
        with db.tx() as c:
            claimed = c.execute("INSERT OR IGNORE INTO session_review_gates (root_id, branch, sha, decisions,"
                                " state, attempts, started_at) VALUES (?, ?, ?, ?, 'reviewing', 1, ?)",
                                (*key, time.time())).rowcount
        if claimed:
            _start(db, root, ws, key, decisions)
        return _waiting(sha)
    if gate.state == "reviewing":
        return _follow(db, root, ws, gate, decisions)
    if gate.state == "blocked":
        if phase and (moved := _repin(db, root, ws, phase, sha)):
            return f"its phase now lands at {moved[:12]}, after the fixes"
        return f"the session review of {sha[:12]} found blockers"
    return None     # clean, or failed: the landing goes ahead


def _waiting(sha: str) -> str:
    return f"the session review of {sha[:12]} is under way"


def _unreported_worker(db: DB, ws: Workspace) -> Agent | None:
    from brindle import pipeline

    return next((a for a in db.list_agents(ws.id)
                 if a.mode in pipeline.WORKER_MODES and a.result is None and a.status != "done"), None)


def _start(db: DB, root: Agent, ws: Workspace, key: tuple, decisions: list[str]) -> None:
    """Start the reviewer of the claimed ``key``; a reviewer that can't start counts as one that stopped."""
    from brindle import agents

    sha = key[2]
    try:
        cfg = workspace_config(ws, session=True)
        profile, _ = agents._review_choice(db, ws, None, cfg)
        reviewer = agents.spawn(db, ws, profile, prompt=brief(db, root, ws, sha, decisions), parent_id=root.id,
                                mode="review", review_sha=sha, background_setup=True, agent_name="reviewer")
    except Exception as e:  # noqa: BLE001 - the attempt is spent; _follow replaces it or gives up
        log.warning("brindle: couldn't start the session review of %s at %s: %s", root.id, sha[:12], e)
        db.conn.execute("UPDATE session_review_gates SET reviewer_id = '' WHERE root_id = ? AND branch = ?"
                        " AND sha = ? AND decisions = ? AND reviewer_id IS NULL", key)
        return
    db.conn.execute("UPDATE session_review_gates SET reviewer_id = ? WHERE root_id = ? AND branch = ? AND sha = ?"
                    " AND decisions = ? AND reviewer_id IS NULL", (reviewer.id, *key))
    bus.publish_agent(db, "session.review_started", root.id, reviewer_id=reviewer.id, sha=sha)


def _follow(db: DB, root: Agent, ws: Workspace, gate: Gate, decisions: list[str]) -> str | None:
    """The review under way: its verdict settled once it is recorded, its
    reviewer replaced (or given up on) once it stopped without one."""
    from brindle import agents

    key = (gate.root_id, gate.branch, gate.sha, gate.decisions)
    where = "root_id = ? AND branch = ? AND sha = ? AND decisions = ? AND state = 'reviewing' AND reviewer_id IS ?"
    if gate.reviewer_id:
        review = next((r for r in reversed(db.workspace_reviews(ws.id))
                       if r.reviewer_id == gate.reviewer_id and r.sha == gate.sha), None)
        if review is not None:
            blocked = not review.approved
            settled = db.conn.execute(f"UPDATE session_review_gates SET state = ?, summary = ? WHERE {where}",
                                      ("blocked" if blocked else "clean", review.summary or "",
                                       *key, gate.reviewer_id)).rowcount
            if blocked:
                if settled:
                    _tell_blocked(db, root, ws, gate.sha, review.summary or "")
                return f"the session review of {gate.sha[:12]} found blockers"
            return None
    reviewer = db.get_agent(gate.reviewer_id) if gate.reviewer_id else None
    if gate.reviewer_id is None:
        if time.time() - gate.started_at < agents.LAUNCH_GRACE:
            return _waiting(gate.sha)     # its claimer is starting it
    elif reviewer is not None and (reviewer.status == "paused" or agents.alive_or_starting(reviewer)):
        return _waiting(gate.sha)
    # Stopped without a verdict (or never started): replaced once, then the landing goes on without it.
    if gate.attempts < ATTEMPTS:
        if db.conn.execute(f"UPDATE session_review_gates SET reviewer_id = NULL, attempts = attempts + 1,"
                           f" started_at = ? WHERE {where}", (time.time(), *key, gate.reviewer_id)).rowcount:
            _start(db, root, ws, key, decisions)
        return _waiting(gate.sha)
    if db.conn.execute(f"UPDATE session_review_gates SET state = 'failed' WHERE {where}",
                       (*key, gate.reviewer_id)).rowcount:
        gates.tell(db, root.id, f"[brindle PR] The session review of {gate.sha[:12]} stopped twice without a "
                   "verdict, so the landing goes ahead with only the branch reviews; the PR says so.")
    return None


def _rounds(db: DB, root_id: str, branch: str) -> int:
    return db.conn.execute("SELECT COUNT(*) FROM session_review_gates WHERE root_id = ? AND branch = ?"
                           " AND state = 'blocked'", (root_id, branch)).fetchone()[0]


def _tell_blocked(db: DB, root: Agent, ws: Workspace, sha: str, summary: str) -> None:
    """The supervisor, told once per blocked head (its own message, never the person's Inbox)."""
    rounds = _rounds(db, root.id, ws.branch)
    cap = workspace_config(ws, session=True).review_rounds
    person = (f" This is round {rounds}, past the suggested {cap}: this needs the person, to choose between "
              "fixing, accepting a finding (record_audit_decision) or redesigning." if rounds > cap else "")
    gates.tell(db, root.id,
               f"[brindle PR] The session review of {ws.branch} at {sha[:12]} found blockers, so brindle holds "
               "the session PR. Assign a fix task for each blocker below and merge the fixes; the landing "
               "resumes by itself on the fixed commit, reviewed again. A finding you accept as it is: record "
               f"it with record_audit_decision and the review runs again with it.{person}\n\n{summary.strip()}")


def _repin(db: DB, root: Agent, ws: Workspace, phase: str, sha: str) -> str | None:
    """Move the pending landing of ``phase`` from blocked ``sha`` to the commit
    its checks passed on since, when that commit comes after ``sha``."""
    from brindle import autopilot

    pin = autopilot.phase_commit(db.milestones(root.id), phase)
    if not pin or pin == sha or not git.is_ancestor(ws.path, sha, pin):
        return None
    moved = db.conn.execute("UPDATE phase_prs SET sha = ? WHERE root_id = ? AND phase = ? AND sha = ?"
                            " AND state = 'pending'", (pin, root.id, phase, sha)).rowcount
    return pin if moved else None


def _base_commit(ws: Workspace, sha: str) -> str:
    base = ws.base_branch or "HEAD"
    try:
        return git.out(["merge-base", git.pr_base_ref(ws.path, base), sha], ws.path) or base
    except git.GitError:
        return base


def brief(db: DB, root: Agent, ws: Workspace, sha: str, decisions: list[str]) -> str:
    """The session reviewer's prompt for ``sha``."""
    ap = db.get_autopilot(root.id)
    goal = (ap.goal or "").strip() if ap else ""
    start = _base_commit(ws, sha)
    earlier = db.conn.execute("SELECT sha, summary FROM session_review_gates WHERE root_id = ? AND branch = ?"
                              " AND state = 'blocked' AND sha != ? ORDER BY started_at DESC LIMIT 1",
                              (root.id, ws.branch, sha)).fetchone()
    prior = ""
    if earlier:
        prior += (f"\nAn earlier session review (of {earlier['sha'][:12]}) found these blockers; the commits "
                  f"since are meant to fix them. Check each is fixed:\n{(earlier['summary'] or '').strip()}\n")
    if decisions:
        prior += ("\nFindings the supervisor or owner accepted as they are: don't raise these again.\n"
                  + "\n".join(f"- {d}" for d in decisions) + "\n")
    return f"""You are reviewing a whole session's combined change before brindle opens or pushes its PR.
Every branch merged into the session was already reviewed on its own. Your job is what those reviews
could not see: how the branches interact once combined.

The session's goal: {goal or '(none recorded)'}

The change: run `git diff {start} {sha}` in this checkout; `git log --oneline {start}..{sha}` lists its
commits, and `git log --merges --oneline {start}..{sha}` the branches merged. Review exactly {sha[:12]},
not HEAD: the checkout may move on while you work.

Check, across the branches:
{BUG_CHECKLIST}
Look hardest where branches meet: a rule one branch changed that another branch's code relies on, two
branches changing the same flow, a caller one branch added for a function another branch changed.
{prior}
Don't edit files, create scratch files or run the test suite: the checks run separately.
Call submit_review once, with a summary in two sections:
"Blockers:" real bugs a user or the landing would hit, each with file:line, what goes wrong (a concrete
failing scenario) and what would fix it;
"Minor:" smaller findings worth noting on the PR.
Write "none" under an empty section. approved=false only when there is a blocker.
For each blocker that is one of the checklist's bugs, add a `findings` entry to submit_review: `kind`
`missed_copy`, `failure_path` or `unchecked_input`, and the affected file's repo-relative `path` (no line
number). A tagged product-code finding blocks approval, so don't tag minor findings."""


def pr_notes(db: DB, root_id: str, branch: str, sha: str) -> str:
    """What the session review of ``sha`` adds to the PR's body: its minor
    findings, or that it couldn't run; '' when there is nothing to add."""
    row = db.conn.execute("SELECT state, summary FROM session_review_gates WHERE root_id = ? AND branch = ?"
                          " AND sha = ? AND state IN ('clean', 'failed') ORDER BY started_at DESC LIMIT 1",
                          (root_id, branch, sha)).fetchone()
    if row is None:
        return ""
    if row["state"] == "failed":
        return (f"\n\nThe whole-session review couldn't run on {sha[:12]}: only each branch's own review "
                "checked this change.")
    minor = minor_findings(row["summary"] or "")
    return f"\n\nSession review, minor findings:\n{minor}" if minor else ""


def head_notes(db: DB, root_id: str, ws: Workspace) -> str:
    """``pr_notes`` for the session checkout's HEAD; git is asked only once a
    review of the branch has finished, and a HEAD git can't read adds nothing."""
    if not db.conn.execute("SELECT 1 FROM session_review_gates WHERE root_id = ? AND branch = ?"
                           " AND state IN ('clean', 'failed')", (root_id, ws.branch)).fetchone():
        return ""
    try:
        return pr_notes(db, root_id, ws.branch, git.head(ws.path))
    except (git.GitError, OSError):
        return ""


def minor_findings(summary: str) -> str:
    """The "Minor:" section of a clean review's summary ('' when it lists nothing)."""
    found = _MINOR.search(summary)
    if found is None:
        return ""
    text = summary[found.end():]
    if after := _BLOCKERS.search(text):     # a Blockers section written after it isn't minor
        text = text[:after.start()]
    text = text.strip()
    return "" if not text or _NOTHING.match(text) else text
