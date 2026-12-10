"""One review of a whole session's combined diff before brindle lands its PR.

Each worker branch is reviewed on its own before it merges into the session
branch; what those reviews can't see is how the branches interact. So before
brindle opens or pushes a session PR itself (a goal phase's landing,
routes_actions.land_phase_pr) or prepares one for the person's approval
(routes_actions.prepare_pr), one reviewer reads the session's whole change,
merge base to the commit being landed. ``hold`` is the gate both call:

- one reviewer at a time per session head: everything that starts, replaces
  or gives up on a reviewer runs holding the session branch's dispatch lock
  (a file lock, so daemon and CLI exclude each other), reading the review's
  row and the accepted decisions afresh under it; any other trigger meanwhile
  waits for that review. Each attempt has a claim, named in its reviewer's
  brief (so on the reviewer's row from before it launches): a reviewer is
  found by its claim even when its launcher went away, and the writes that
  replace or give up on one match the reviewer they saw;
- the reviewer's verdict comes back through submit_review to
  ``record_verdict``, never the branch pipeline (the session checkout is no
  worker's branch), for any attempt's reviewer, current or replaced
  (``owns_verdict``); only the current attempt's settles the review. A clean
  verdict lets the landing go ahead, its minor findings in the PR's body
  (``pr_notes``, ``update_pr_body``);
  one with blockers holds it, and the supervisor is told (once) to assign fix
  tasks. The landing resumes by itself on the fixed commit: a new HEAD is
  reviewed afresh, and a held phase landing moves its pin to the commit the
  phase's checks pass on next;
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
import sqlite3
import subprocess
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass

from brindle import bus, filelock, gates, git
from brindle.config import workspace_config
from brindle.db import DB, Agent, Workspace
from brindle.review_verdict import BUG_CHECKLIST   # the branch reviewer's checklist: one copy

log = logging.getLogger(__name__)

# A reviewer may stop without a verdict: it is replaced once, then the landing goes ahead without it.
ATTEMPTS = 2
# A PR body gh couldn't edit is looked at again after this many seconds.
BODY_AGAIN_SECONDS = 60.0

_SECTION = r"^[#*_\s]*{}\b[^\n:]*:[*_]*"
_MINOR = re.compile(_SECTION.format("minor"), re.I | re.M)
_BLOCKERS = re.compile(_SECTION.format("blockers"), re.I | re.M)
_NOTHING = re.compile(r"^\W*(none|nothing|no (minor )?(issues|findings))\W*$", re.I)
# The PR body's session review block, replaced (never duplicated) when a later push brings new notes.
_OPEN, _CLOSE = "<!-- brindle:session-review -->", "<!-- /brindle:session-review -->"
_BLOCK = re.compile(r"\s*" + re.escape(_OPEN) + r".*?" + re.escape(_CLOSE), re.S)
# A session reviewer's brief opens with its attempt's claim: kept on its row from before it launches.
_MARK = re.compile(r"\[brindle session review attempt ([0-9a-f]{16})\]")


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


def _claim_of(agent: Agent) -> str | None:
    """The attempt a reviewer was started for, as its brief names it (on its row before it launches)."""
    found = _MARK.match(agent.task or "") if agent.mode == "review" else None
    return found.group(1) if found else None


def _attempt(db: DB, agent: Agent) -> sqlite3.Row | None:
    """The session review attempt ``agent`` reviews for (current or replaced), if any."""
    claim = _claim_of(agent)
    if claim is None:
        return None
    return db.conn.execute("SELECT * FROM session_review_attempts WHERE claim = ? AND root_id = ?",
                           (claim, agent.parent_id)).fetchone()


def owns_verdict(db: DB, agent: Agent) -> bool:
    """Whether ``agent`` is a session review's reviewer, from the moment its row
    exists, current or replaced: its submit_review is ``record_verdict``'s,
    and it is no worker the session waits on."""
    return _attempt(db, agent) is not None


def _new_attempt(db: DB, key: tuple) -> str:
    claim = secrets.token_hex(8)
    db.conn.execute("INSERT INTO session_review_attempts (claim, root_id, branch, sha) VALUES (?, ?, ?, ?)",
                    (claim, *key[:3]))
    return claim


def _reviewer_of(db: DB, ws: Workspace, claim: str) -> Agent | None:
    """The newest reviewer started for ``claim``, whether or not it was attached."""
    found = [a for a in db.list_agents(ws.id) if _claim_of(a) == claim]
    return max(found, key=lambda a: a.created_at) if found else None


def _dispatching(root_id: str, branch: str):
    """The session branch's dispatch lock (``_locked``)."""
    return _locked("session-review", f"{root_id}\0{branch}")


@contextmanager
def _locked(kind: str, key: str) -> Iterator[bool]:
    """Hold the lock ``kind`` on ``key``, never waiting: True when this caller
    holds it, False when another caller (in any process) does."""
    path = gates._marker_file(kind, key)
    with open(path, "w") as f:
        try:
            filelock.acquire(f, blocking=False)
        except BlockingIOError:
            mine = False
        else:
            mine = gates._still_ours(path, f)   # one culled meanwhile excludes nobody: the next look takes it
        yield mine


def hold(db: DB, root: Agent, ws: Workspace, sha: str, *, phase: str | None = None,
         start: bool = True) -> str | None:
    """Why the landing of ``sha`` on the session's PR must wait for the session
    review; None when it may go ahead (reviewed clean, the review turned off,
    or its reviewers stopped without a verdict). Starts the review of ``sha``
    the first time a landing asks for it; with ``start`` false, nothing is
    started and a commit due a review is None (a caller's cheap look before
    its own guards). ``phase``: the goal phase whose pinned landing asks; a
    blocked pin moves to the commit the phase's checks pass on next, when that
    commit comes after it."""
    if not workspace_config(ws, session=True).session_review:
        return None
    if not start:
        seen = _look(db, root, ws, sha, phase)
        return None if seen is _DUE else seen
    with _dispatching(root.id, ws.branch) as mine:
        if not mine:    # another trigger starts, replaces or gives up on a reviewer right now
            seen = _look(db, root, ws, sha, phase)
            return _waiting(sha) if seen is _DUE else seen
        return _dispatch(db, root, ws, sha, phase)


_DUE = object()      # due a review nobody started
_LOST = object()     # the reviewer's verdict changed the row first: read it again


def _look(db: DB, root: Agent, ws: Workspace, sha: str, phase: str | None):
    """``hold``'s answer from the row as it is, starting nothing: _DUE when ``sha`` needs a review started."""
    gate = _latest(db, root.id, ws.branch, sha)
    if gate is None:
        return _DUE
    if gate.state == "blocked":
        if gate.decisions != _decisions_key(accepted_decisions(db, root.id)):
            return _DUE
        return _on_blocked(db, root, ws, sha, phase)
    return _waiting(sha) if gate.state == "reviewing" else None


def _dispatch(db: DB, root: Agent, ws: Workspace, sha: str, phase: str | None) -> str | None:
    """``hold`` holding the dispatch lock: the row and decisions read afresh, a reviewer started,
    replaced or given up on as they say."""
    for _ in range(3):
        decisions = accepted_decisions(db, root.id)
        current = _decisions_key(decisions)
        gate = _latest(db, root.id, ws.branch, sha)
        if gate is None or (gate.state == "blocked" and gate.decisions != current):
            # Not reviewed yet, or blocked before a decision accepted some of it: review it now.
            if unreported := _unreported_worker(db, ws):
                # Its commits may still change the checkout, and its verdict is that worker's to give.
                return f"{unreported.id} works in the session's checkout and hasn't reported"
            key = (root.id, ws.branch, sha, current)
            claim = _new_attempt(db, key)
            db.conn.execute("INSERT OR IGNORE INTO session_review_gates (root_id, branch, sha, decisions,"
                            " state, claim, attempts, started_at) VALUES (?, ?, ?, ?, 'reviewing', ?, 1, ?)",
                            (*key, claim, time.time()))
            _start(db, root, ws, key, claim, decisions)
            return _waiting(sha)
        if gate.state == "reviewing":
            outcome = _follow(db, root, ws, gate, decisions)
            if outcome is _LOST:
                continue
            return outcome
        if gate.state == "blocked":
            return _on_blocked(db, root, ws, sha, phase)
        return None     # clean, or failed: the landing goes ahead
    return _waiting(sha)


def _on_blocked(db: DB, root: Agent, ws: Workspace, sha: str, phase: str | None) -> str:
    if phase and (moved := _repin(db, root, ws, phase, sha)):
        return f"its phase now lands at {moved[:12]}, after the fixes"
    return f"the session review of {sha[:12]} found blockers"


def _waiting(sha: str) -> str:
    return f"the session review of {sha[:12]} is under way"


def _unreported_worker(db: DB, ws: Workspace) -> Agent | None:
    from brindle import pipeline

    return next((a for a in db.list_agents(ws.id)
                 if a.mode in pipeline.WORKER_MODES and a.result is None and a.status != "done"), None)


def _start(db: DB, root: Agent, ws: Workspace, key: tuple, claim: str, decisions: list[str]) -> None:
    """Start the reviewer of the attempt ``claim`` holds (the dispatch lock
    held), and attach it. Its brief names ``claim``, which its row keeps from
    before it launches: a verdict it gives before it is attached, or after
    its launcher went away, is its attempt's all the same (``owns_verdict``),
    and ``_follow`` finds it by that claim. One that can't start counts as one
    that stopped."""
    from brindle import agents

    sha = key[2]
    try:
        cfg = workspace_config(ws, session=True)
        profile, _ = agents._review_choice(db, ws, None, cfg)
        reviewer = agents.spawn(db, ws, profile, prompt=brief(db, root, ws, sha, decisions, claim),
                                parent_id=root.id, mode="review", review_sha=sha, background_setup=True,
                                agent_name="reviewer")
    except Exception as e:  # noqa: BLE001 - the attempt is spent; _follow replaces it or gives up
        log.warning("brindle: couldn't start the session review of %s at %s: %s", root.id, sha[:12], e)
        db.conn.execute(f"UPDATE session_review_gates SET reviewer_id = '' WHERE {_WHERE} AND claim = ?"
                        " AND reviewer_id IS NULL", (*key, claim))
        return
    db.conn.execute(f"UPDATE session_review_gates SET reviewer_id = ? WHERE {_WHERE} AND claim = ?"
                    " AND reviewer_id IS NULL", (reviewer.id, *key, claim))
    bus.publish_agent(db, "session.review_started", root.id, reviewer_id=reviewer.id, sha=sha)


def _follow(db: DB, root: Agent, ws: Workspace, gate: Gate, decisions: list[str]):
    """The review under way (the dispatch lock held): its reviewer waited for
    while it runs, replaced once it stopped without a verdict, then given up
    on. ``_LOST`` when its verdict changed the row first."""
    from brindle import agents

    def running(a: Agent | None) -> bool:
        return a is not None and a.result is None and (a.status == "paused" or agents.alive_or_starting(a))

    if not gate.reviewer_id:
        # Its launcher went away before attaching it (or is still starting it): found by its claim.
        found = _reviewer_of(db, ws, gate.claim)
        if running(found):
            db.conn.execute(f"UPDATE session_review_gates SET reviewer_id = ? WHERE {_WHERE} AND claim = ?"
                            " AND reviewer_id IS ? AND state = 'reviewing'",
                            (found.id, *gate.key, gate.claim, gate.reviewer_id))
            return _waiting(gate.sha)
        if found is None and gate.reviewer_id is None and time.time() - gate.started_at < agents.LAUNCH_GRACE:
            return _waiting(gate.sha)     # no reviewer row yet: its launch is given its grace
    elif running(db.get_agent(gate.reviewer_id)):
        return _waiting(gate.sha)
    # Stopped without a verdict, or never started: only the reviewer seen here is replaced or given up on.
    seen = (*gate.key, gate.claim, gate.reviewer_id)
    if gate.attempts < ATTEMPTS:
        claim = _new_attempt(db, gate.key)
        if not db.conn.execute(f"UPDATE session_review_gates SET claim = ?, reviewer_id = NULL,"
                               f" attempts = attempts + 1, started_at = ? WHERE {_WHERE} AND claim = ?"
                               " AND reviewer_id IS ? AND state = 'reviewing'", (claim, time.time(), *seen)).rowcount:
            return _LOST
        _start(db, root, ws, gate.key, claim, decisions)
        return _waiting(gate.sha)
    if not db.conn.execute(f"UPDATE session_review_gates SET state = 'failed' WHERE {_WHERE} AND claim = ?"
                           " AND reviewer_id IS ? AND state = 'reviewing'", seen).rowcount:
        return _LOST
    gates.tell(db, root.id, f"[brindle PR] The session review of {gate.sha[:12]} stopped twice without a "
               "verdict, so the landing goes ahead with only the branch reviews; the PR says so.")
    return None


def record_verdict(db: DB, reviewer: Agent, approved: bool, summary: str, findings=None) -> str:
    """A session reviewer's submit_review (``owns_verdict``): settles the
    attempt its brief names, while that attempt is still the review's current
    one, whether or not it was attached (the branch reviews' rule on tagged
    findings applies); tells the supervisor of blockers, and returns the
    reviewer's reply. A replaced attempt's verdict changes nothing."""
    from brindle import review_verdict

    if (blocker := review_verdict.approval_blocker(findings or [])) is not None:
        if approved:
            summary = f"{blocker}\n\n{summary}"
        approved = False
    row = db.conn.execute("SELECT * FROM session_review_gates WHERE claim = ? AND state = 'reviewing'",
                          (_claim_of(reviewer),)).fetchone()
    if row is None or not db.conn.execute(
            f"UPDATE session_review_gates SET state = ?, summary = ?, reviewer_id = ? WHERE {_WHERE}"
            " AND claim = ? AND state = 'reviewing'",
            ("clean" if approved else "blocked", summary, reviewer.id, *Gate(**dict(row)).key,
             row["claim"])).rowcount:
        return "This session review was already settled or replaced. You're done."
    gate = Gate(**dict(row))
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


def brief(db: DB, root: Agent, ws: Workspace, sha: str, decisions: list[str], claim: str) -> str:
    """The session reviewer's prompt for ``sha``, opening with the attempt ``claim`` it reviews for."""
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
    return f"""[brindle session review attempt {claim}]
You are reviewing a whole session's combined change before brindle opens or pushes its PR.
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


# The body of an open PR a phase pushes to carries the session review's notes on the commit pushed.
# Its record is written with the push's own records (session_pr_pushes, then pushed_sha), in the
# same transactions, so a push the process didn't live to record still gets its notes once
# session_review._reconcile_push adopts it; gh edits the body after (``update_pr_body``).


def intend_pr_body(c: sqlite3.Connection, url: str, root_id: str, branch: str, sha: str) -> None:
    """A push of ``sha`` to the PR at ``url`` is about to start (in the transaction recording it)."""
    c.execute("INSERT INTO session_review_pr_bodies (url, root_id, branch, sha, intent_sha, due_at)"
              " VALUES (?, ?, ?, NULL, ?, 0) ON CONFLICT (url) DO UPDATE SET root_id = excluded.root_id,"
              " branch = excluded.branch, intent_sha = excluded.intent_sha", (url, root_id, branch, sha))


def pushed_pr_body(c: sqlite3.Connection, url: str) -> None:
    """The push ``intend_pr_body`` named got there (in the transaction recording that): its body is due."""
    c.execute("UPDATE session_review_pr_bodies SET sha = intent_sha, intent_sha = NULL, due_at = ?"
              " WHERE url = ? AND intent_sha IS NOT NULL", (time.time(), url))


def dropped_pr_body(c: sqlite3.Connection, url: str) -> None:
    """The push ``intend_pr_body`` named never got there: the body keeps what it is due, if anything."""
    c.execute("UPDATE session_review_pr_bodies SET intent_sha = NULL WHERE url = ?", (url,))
    c.execute("DELETE FROM session_review_pr_bodies WHERE url = ? AND sha IS NULL AND intent_sha IS NULL", (url,))


def due_pr_bodies(db: DB) -> list[str]:
    """The PRs whose body update is due now, each claimed until BODY_AGAIN_SECONDS from now."""
    now, due = time.time(), []
    for row in db.conn.execute("SELECT url FROM session_review_pr_bodies WHERE sha IS NOT NULL AND due_at <= ?",
                               (now,)).fetchall():
        if db.conn.execute("UPDATE session_review_pr_bodies SET due_at = ? WHERE url = ? AND due_at <= ?",
                           (now + BODY_AGAIN_SECONDS, row["url"], now)).rowcount:
            due.append(row["url"])
    return due


def update_pr_body(db: DB, url: str, cwd: str) -> bool:
    """Give the PR at ``url`` the session review's notes on the commit last
    pushed to it: its earlier block replaced, or removed when there is
    nothing to say, the rest of its description (the person's own words
    included) kept as it is. One update per PR at a time (in any process),
    reading what is due under that lock. True once done; False when another
    update holds the PR or gh couldn't read or edit the body (looked at again later)."""
    with _locked("session-review-body", url) as mine:
        if not mine:
            _put_off(db, url)
            return False
        return _update_pr_body(db, url, cwd)


def _update_pr_body(db: DB, url: str, cwd: str) -> bool:
    from brindle import spawn, workspaces

    row = db.conn.execute("SELECT * FROM session_review_pr_bodies WHERE url = ?", (url,)).fetchone()
    if row is None or row["sha"] is None:
        return True
    notes = pr_notes(db, row["root_id"], row["branch"], row["sha"]).strip()
    body: str | None = None
    if shutil.which("gh"):
        try:
            out = spawn.read(["gh", "pr", "view", url, "--json", "body"], cwd=cwd, text=True,
                             timeout=workspaces.PR_STATE_SECONDS)
            body = json.loads(out.stdout).get("body") if out.returncode == 0 else None
        except (OSError, subprocess.SubprocessError, spawn.Busy, ValueError, AttributeError):
            body = None
    if not isinstance(body, str):
        _put_off(db, url)
        return False
    kept = _BLOCK.sub("", body, count=1) if _BLOCK.search(body) else body.rstrip()
    new = f"{kept.rstrip()}\n\n{notes}" if notes else kept
    if new != body:
        try:
            edited = spawn.action(["gh", "pr", "edit", url, "--body", new], cwd=cwd).returncode == 0
        except (OSError, subprocess.SubprocessError, spawn.Busy):
            edited = False
        if not edited:
            log.warning("brindle: couldn't give %s the session review's notes; brindle tries again later", url)
            _put_off(db, url)
            return False
    # Done for the commit it read: a later push's record (or one under way) stays for its own update.
    with db.tx() as c:
        c.execute("UPDATE session_review_pr_bodies SET sha = NULL WHERE url = ? AND sha = ?", (url, row["sha"]))
        c.execute("DELETE FROM session_review_pr_bodies WHERE url = ? AND sha IS NULL AND intent_sha IS NULL", (url,))
    return True


def _put_off(db: DB, url: str) -> None:
    db.conn.execute("UPDATE session_review_pr_bodies SET due_at = ? WHERE url = ?",
                    (time.time() + BODY_AGAIN_SECONDS, url))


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
