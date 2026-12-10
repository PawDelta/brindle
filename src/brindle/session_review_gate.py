"""One review of a whole session's combined diff before brindle lands its PR.

Each worker branch is reviewed on its own before it merges into the session
branch; what those reviews can't see is how the branches interact. So before
brindle opens or pushes a session PR itself (a goal phase's landing,
routes_actions.land_phase_pr) or prepares one for the person's approval
(routes_actions.prepare_pr), one reviewer reads the session's whole change,
merge base to the commit being landed. ``hold`` is the gate both call:

- once per session head: the review of a head is a row of
  ``session_review_gates``, inserted by one caller only (daemon or CLI), and
  each attempt at it holds a claim token: only the token's holder starts or
  attaches a reviewer, so any other trigger for that head waits for the same
  review, never starting or replacing one;
- the reviewer's verdict comes back through submit_review to
  ``record_verdict``, never the branch pipeline (the session checkout is no
  worker's branch). A clean verdict lets the landing go ahead, its minor
  findings in the PR's body (``pr_notes``, ``update_pr_body``); one with
  blockers holds it, and the supervisor is told (once) to assign fix tasks.
  The landing resumes by itself on the fixed commit: a new HEAD is reviewed
  afresh, and a held phase landing moves its pin to the commit the phase's
  checks pass on next;
- a finding the supervisor accepts (record_audit_decision, which records it
  here: ``record_decision``) lets a blocked head be reviewed again, the
  decision in the brief;
- a reviewer that stops without a verdict is replaced once; when the second
  one stops too the landing goes ahead without this review, which the PR's
  body and the supervisor are told.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import secrets
import shutil
import subprocess
import time
from dataclasses import dataclass

from brindle import bus, gates, git
from brindle.config import workspace_config
from brindle.db import DB, Agent, Workspace
from brindle.review_verdict import BUG_CHECKLIST   # the branch reviewer's checklist: one copy

log = logging.getLogger(__name__)

# A reviewer may stop without a verdict: it is replaced once, then the landing goes ahead without it.
ATTEMPTS = 2

_SECTION = r"^[#*_\s]*{}\b[^\n:]*:[*_]*"
_MINOR = re.compile(_SECTION.format("minor"), re.I | re.M)
_BLOCKERS = re.compile(_SECTION.format("blockers"), re.I | re.M)
_NOTHING = re.compile(r"^\W*(none|nothing|no (minor )?(issues|findings))\W*$", re.I)
# The PR body's session review block, replaced (never duplicated) when a later push brings new notes.
_OPEN, _CLOSE = "<!-- brindle:session-review -->", "<!-- /brindle:session-review -->"
_BLOCK = re.compile(re.escape(_OPEN) + r".*?" + re.escape(_CLOSE), re.S)


class Pending(Exception):
    """The commit about to be checked for the session's PR awaits (or failed) its session review."""


@dataclass
class Gate:
    root_id: str
    branch: str
    sha: str
    decisions: str
    state: str          # reviewing | clean | blocked | failed
    claim: str
    reviewer_id: str | None
    summary: str | None
    attempts: int
    started_at: float

    @property
    def key(self) -> tuple[str, str, str, str]:
        return self.root_id, self.branch, self.sha, self.decisions


_WHERE = "root_id = ? AND branch = ? AND sha = ? AND decisions = ?"


# -- accepted decisions --------------------------------------------------------


def record_decision(db: DB, root_id: str, decision: str) -> None:
    """A finding the supervisor or owner accepted (autopilot.record_accepted_decision)."""
    if decision.strip():
        db.conn.execute("INSERT INTO session_review_decisions (root_id, decision, created_at) VALUES (?, ?, ?)",
                        (root_id, decision.strip(), time.time()))


def accepted_decisions(db: DB, root_id: str) -> list[str]:
    return [r[0] for r in db.conn.execute(
        "SELECT decision FROM session_review_decisions WHERE root_id = ? ORDER BY id", (root_id,))]


def _decisions_key(decisions: list[str]) -> str:
    return hashlib.sha1("\n\0".join(decisions).encode()).hexdigest()[:16] if decisions else ""


# -- the gate -------------------------------------------------------------------


def _latest(db: DB, root_id: str, branch: str, sha: str) -> Gate | None:
    """The newest review of ``sha`` (whatever decisions it was briefed with)."""
    r = db.conn.execute("SELECT * FROM session_review_gates WHERE root_id = ? AND branch = ? AND sha = ?"
                        " ORDER BY started_at DESC, rowid DESC LIMIT 1", (root_id, branch, sha)).fetchone()
    return Gate(**dict(r)) if r else None


def is_reviewer(db: DB, agent_id: str) -> bool:
    """Whether ``agent_id`` was started by a session review (current or
    replaced): not a worker the session waits on, and not a branch's reviewer."""
    return db.conn.execute("SELECT 1 FROM session_reviewers WHERE agent_id = ?", (agent_id,)).fetchone() is not None


def hold(db: DB, root: Agent, ws: Workspace, sha: str, *, phase: str | None = None,
         start: bool = True) -> str | None:
    """Why the landing of ``sha`` on the session's PR must wait for the session
    review; None when it may go ahead (reviewed clean, the review turned off,
    or its reviewers stopped without a verdict). Starts the review of ``sha``
    the first time a landing asks for it; with ``start`` false, a commit due a
    review is None (a caller's cheap look before its own guards).
    ``phase``: the goal phase whose pinned landing asks; a blocked pin moves
    to the commit the phase's checks pass on next, when that commit comes
    after it."""
    if not workspace_config(ws, session=True).session_review:
        return None
    decisions = accepted_decisions(db, root.id)
    current = _decisions_key(decisions)
    # Each step that loses a race to another caller reads the row again and judges what it finds.
    for _ in range(3):
        gate = _latest(db, root.id, ws.branch, sha)
        if gate is None or (gate.state == "blocked" and gate.decisions != current):
            # Not reviewed yet, or blocked before a decision accepted some of it: review it now.
            if not start:
                return None
            if unreported := _unreported_worker(db, ws):
                # Its verdict is that worker's to give, and its commits may still change the checkout.
                return f"{unreported.id} works in the session's checkout and hasn't reported"
            claim = secrets.token_hex(8)
            with db.tx() as c:
                inserted = c.execute("INSERT OR IGNORE INTO session_review_gates (root_id, branch, sha, decisions,"
                                     " state, claim, attempts, started_at) VALUES (?, ?, ?, ?, 'reviewing', ?, 1, ?)",
                                     (root.id, ws.branch, sha, current, claim, time.time())).rowcount
            if inserted:
                _start(db, root, ws, (root.id, ws.branch, sha, current), claim, decisions)
                return _waiting(sha)
            continue
        if gate.state == "reviewing":
            outcome = _follow(db, root, ws, gate, decisions)
            if outcome is _LOST:
                continue
            return outcome
        if gate.state == "blocked":
            if phase and (moved := _repin(db, root, ws, phase, sha)):
                return f"its phase now lands at {moved[:12]}, after the fixes"
            return _blocked(sha)
        return None     # clean, or failed: the landing goes ahead
    return _waiting(sha)


_LOST = object()     # another caller changed the row first: read it again


def _waiting(sha: str) -> str:
    return f"the session review of {sha[:12]} is under way"


def _blocked(sha: str) -> str:
    return f"the session review of {sha[:12]} found blockers"


def _unreported_worker(db: DB, ws: Workspace) -> Agent | None:
    from brindle import pipeline

    return next((a for a in db.list_agents(ws.id)
                 if a.mode in pipeline.WORKER_MODES and a.result is None and a.status != "done"), None)


def _start(db: DB, root: Agent, ws: Workspace, key: tuple, claim: str, decisions: list[str]) -> None:
    """Start the reviewer of the attempt ``claim`` holds. A reviewer whose
    attempt was taken over while it started is closed again; one that can't
    start counts as one that stopped."""
    from brindle import agents

    sha = key[2]
    try:
        cfg = workspace_config(ws, session=True)
        profile, _ = agents._review_choice(db, ws, None, cfg)
        reviewer = agents.spawn(db, ws, profile, prompt=brief(db, root, ws, sha, decisions), parent_id=root.id,
                                mode="review", review_sha=sha, background_setup=True, agent_name="reviewer")
    except Exception as e:  # noqa: BLE001 - the attempt is spent; _follow replaces it or gives up
        log.warning("brindle: couldn't start the session review of %s at %s: %s", root.id, sha[:12], e)
        db.conn.execute(f"UPDATE session_review_gates SET reviewer_id = '' WHERE {_WHERE} AND claim = ?"
                        " AND reviewer_id IS NULL", (*key, claim))
        return
    db.conn.execute("INSERT OR IGNORE INTO session_reviewers (agent_id, root_id) VALUES (?, ?)",
                    (reviewer.id, root.id))
    attached = db.conn.execute(f"UPDATE session_review_gates SET reviewer_id = ? WHERE {_WHERE} AND claim = ?"
                               " AND state = 'reviewing' AND reviewer_id IS NULL", (reviewer.id, *key, claim)).rowcount
    if not attached:
        # Taken over while it started (another caller judged the launch dead): only one reviewer per attempt.
        try:
            agents.close(db, reviewer.id)
        except agents.AgentError:
            pass
        return
    bus.publish_agent(db, "session.review_started", root.id, reviewer_id=reviewer.id, sha=sha)


def _follow(db: DB, root: Agent, ws: Workspace, gate: Gate, decisions: list[str]):
    """The review under way: its reviewer waited for while it runs, replaced
    once it stopped without a verdict, then given up on. ``_LOST`` when another
    caller changed the row first."""
    from brindle import agents

    reviewer = db.get_agent(gate.reviewer_id) if gate.reviewer_id else None
    if gate.reviewer_id is None:
        if time.time() - gate.started_at < agents.LAUNCH_GRACE:
            return _waiting(gate.sha)     # its claim's holder is starting it
    elif reviewer is not None and reviewer.result is None and (
            reviewer.status == "paused" or agents.alive_or_starting(reviewer)):
        return _waiting(gate.sha)
    # Stopped without a verdict, or never started.
    if gate.attempts < ATTEMPTS:
        claim = secrets.token_hex(8)
        if not db.conn.execute(f"UPDATE session_review_gates SET claim = ?, reviewer_id = NULL,"
                               f" attempts = attempts + 1, started_at = ? WHERE {_WHERE} AND claim = ?"
                               " AND state = 'reviewing'", (claim, time.time(), *gate.key, gate.claim)).rowcount:
            return _LOST
        _start(db, root, ws, gate.key, claim, decisions)
        return _waiting(gate.sha)
    if not db.conn.execute(f"UPDATE session_review_gates SET state = 'failed' WHERE {_WHERE} AND claim = ?"
                           " AND state = 'reviewing'", (*gate.key, gate.claim)).rowcount:
        return _LOST
    gates.tell(db, root.id, f"[brindle PR] The session review of {gate.sha[:12]} stopped twice without a "
               "verdict, so the landing goes ahead with only the branch reviews; the PR says so.")
    return None


def record_verdict(db: DB, reviewer_id: str, approved: bool, summary: str, findings=None) -> str:
    """A session reviewer's submit_review: settles the review it is the
    current reviewer of (the branch reviews' rule on tagged findings applies),
    tells the supervisor of blockers, and returns the reviewer's reply."""
    from brindle import review_verdict

    if (blocker := review_verdict.approval_blocker(findings or [])) is not None:
        if approved:
            summary = f"{blocker}\n\n{summary}"
        approved = False
    row = db.conn.execute("SELECT * FROM session_review_gates WHERE reviewer_id = ? AND state = 'reviewing'",
                          (reviewer_id,)).fetchone()
    if row is None:
        return "This session review was already settled or replaced. You're done."
    gate = Gate(**dict(row))
    if not db.conn.execute(f"UPDATE session_review_gates SET state = ?, summary = ? WHERE {_WHERE} AND claim = ?"
                           " AND reviewer_id = ? AND state = 'reviewing'",
                           ("clean" if approved else "blocked", summary, *gate.key, gate.claim, reviewer_id)).rowcount:
        return "This session review was already settled or replaced. You're done."
    bus.publish_agent(db, "session.review_settled", gate.root_id, approved=approved, sha=gate.sha)
    root = db.get_agent(gate.root_id)
    ws = db.get_workspace(root.workspace_id) if root else None
    if not approved and root is not None and ws is not None:
        _tell_blocked(db, root, ws, gate.sha, summary)
    return f"Session review recorded ({'APPROVED' if approved else 'CHANGES REQUESTED'}); brindle takes it from here. You're done."


def _rounds(db: DB, root_id: str, branch: str) -> int:
    return db.conn.execute("SELECT COUNT(*) FROM session_review_gates WHERE root_id = ? AND branch = ?"
                           " AND state = 'blocked'", (root_id, branch)).fetchone()[0]


def _tell_blocked(db: DB, root: Agent, ws: Workspace, sha: str, summary: str) -> None:
    """The supervisor, told once per blocked review (its own message, never the person's Inbox)."""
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


# -- the reviewer's brief --------------------------------------------------------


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
                              " AND state = 'blocked' ORDER BY started_at DESC LIMIT 1",
                              (root.id, ws.branch)).fetchone()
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


# -- the PR's body ------------------------------------------------------------------


def pr_notes(db: DB, root_id: str, branch: str, sha: str) -> str:
    """What the session review of ``sha`` adds to the PR's body, as a marked
    block (``update_pr_body`` replaces it): its minor findings, or that it
    couldn't run; '' when there is nothing to add."""
    row = db.conn.execute("SELECT state, summary FROM session_review_gates WHERE root_id = ? AND branch = ?"
                          " AND sha = ? AND state IN ('clean', 'failed') ORDER BY started_at DESC LIMIT 1",
                          (root_id, branch, sha)).fetchone()
    if row is None:
        return ""
    if row["state"] == "failed":
        text = (f"The whole-session review couldn't run on {sha[:12]}: only each branch's own review "
                "checked this change.")
    elif minor := minor_findings(row["summary"] or ""):
        text = f"Session review of {sha[:12]}, minor findings:\n{minor}"
    else:
        return ""
    return f"\n\n{_OPEN}\n{text}\n{_CLOSE}"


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


def update_pr_body(db: DB, root_id: str, ws: Workspace, url: str, sha: str) -> None:
    """Give the open PR at ``url``, just pushed to ``sha``, the session
    review's notes on ``sha``: its earlier block replaced, the rest of its
    description (the person's own words included) kept as it is. Nothing when
    there is nothing new, or gh can't say or edit."""
    from brindle import spawn, workspaces

    notes = pr_notes(db, root_id, ws.branch, sha).strip()
    if not notes or not shutil.which("gh"):
        return
    try:
        out = spawn.read(["gh", "pr", "view", url, "--json", "body"], cwd=ws.path, text=True,
                         timeout=workspaces.PR_STATE_SECONDS)
        body = json.loads(out.stdout).get("body") if out.returncode == 0 else None
    except (OSError, subprocess.SubprocessError, spawn.Busy, ValueError, AttributeError):
        return
    if not isinstance(body, str):
        return
    new = _BLOCK.sub(lambda _: notes, body, count=1) if _BLOCK.search(body) else f"{body.rstrip()}\n\n{notes}"
    if new == body:
        return
    try:
        spawn.action(["gh", "pr", "edit", url, "--body", new], cwd=ws.path)
    except (OSError, subprocess.SubprocessError, spawn.Busy) as e:
        log.warning("brindle: couldn't add the session review's notes to %s: %s", url, e)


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
