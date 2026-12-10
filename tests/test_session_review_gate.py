"""The whole-session review a session PR's landing waits on (brindle.session_review_gate)."""

import json
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_daemon_actions import _commit, lead, phase_pr_forge  # noqa: F401 - fixtures
from test_daemon_api import _repo_template, repo  # noqa: F401 - fixtures

from brindle import agents, autopilot, config, gates, review_verdict, session_review_gate, spawn
from brindle.config import RepoConfig
from brindle.daemon import routes_actions
from brindle.daemon import session_review as review
from brindle.db import Agent

BLOCKED = "Blockers:\n- a.py:1 drops the refusal: a refused push lands anyway\nMinor:\nnone"
CLEAN = "Blockers:\nnone\nMinor:\n- a.py:1 the name `x` says nothing"
CLEAN_LATER = "Blockers:\nnone\nMinor:\n- b.py:1 the name `y` says nothing"


@pytest.fixture
def reviewers(db, monkeypatch, real_session_review_gate):
    """Reviewer agents started by the gate, faked: each records the commit it reviews and its brief, and
    stays alive while its id is in ``alive``; ``verdict(n, ...)`` is the n-th one's real submit_review.
    ``during(n)`` runs while the n-th one starts. What the supervisor is told is in ``told``; the
    reviewers closed are in ``closed``."""
    started, alive, told, closed, during = [], set(), [], [], {}

    def start(db, ws, profile, *, prompt=None, parent_id=None, mode="interactive", review_sha=None, **kw):
        a = Agent(f"rev{len(started)}", ws.id, profile, "claude", parent_id, mode, "processing", "", None, time.time())
        db.add_agent(a)
        db.update_agent(a.id, review_sha=review_sha)
        started.append(SimpleNamespace(id=a.id, sha=review_sha, prompt=prompt, ws=ws.id))
        alive.add(a.id)
        during.pop(len(started) - 1, lambda: None)()
        return a

    def verdict(n: int, approved: bool, summary: str, findings=None) -> None:
        agents.submit_review(db, started[n].id, approved, summary, findings=findings)
        alive.discard(started[n].id)

    monkeypatch.setattr(agents, "spawn", start)
    monkeypatch.setattr(agents, "_review_choice", lambda *a, **kw: ("reviewer", None))
    monkeypatch.setattr(agents, "alive_or_starting", lambda a: a.id in alive)
    monkeypatch.setattr(agents, "close_later", closed.append)
    monkeypatch.setattr(agents, "close", lambda db, agent_id, *a: closed.append(agent_id))
    monkeypatch.setattr(gates, "tell", lambda db, to, text, sender_id=None: told.append(text))
    return SimpleNamespace(started=started, alive=alive, told=told, closed=closed, during=during, verdict=verdict)


def test_blocked_session_review_holds_the_phase_landing_until_its_fix_is_reviewed_clean(
        db, lead, phase_pr_forge, reviewers, monkeypatch):
    """A phase's landing waits for the review of its pin, and a blocker (here a tagged finding in an
    approval) holds it: nothing is pushed, the supervisor gets the findings once, and the session's
    branch gets no branch review from it. Once the fix's commit passes the phase's checks, the landing
    moves there, its review is briefed on the earlier blockers, and its clean verdict lands it with the
    minor findings in the PR's body. A later phase pushed to that PR replaces those notes with its own,
    keeping the rest of the description, mended on a later sweep when gh fails to edit it; a verdict
    given while its reviewer is still being started counts, and a clean one with nothing to note takes
    the old notes out."""
    forge, pr = phase_pr_forge, {"body": None, "edit_fails": False}
    fake_read, fake_action = spawn.read, spawn.action

    def read(argv, **kw):
        if argv[:3] == ["gh", "pr", "view"] and argv[-1] == "body":
            return SimpleNamespace(returncode=0, stdout=json.dumps({"body": pr["body"]}), stderr="")
        return fake_read(argv, **kw)

    def action(argv, **kw):
        if argv[:3] == ["gh", "pr", "edit"] and pr["edit_fails"]:
            return SimpleNamespace(returncode=1, stdout="", stderr="HTTP 502")
        if argv[:3] in (["gh", "pr", "create"], ["gh", "pr", "edit"]):
            pr["body"] = argv[argv.index("--body") + 1]
        return fake_action(argv, **kw)
    monkeypatch.setattr(spawn, "read", read)
    monkeypatch.setattr(spawn, "action", action)
    monkeypatch.setattr(session_review_gate, "BODY_AGAIN_SECONDS", 0.0, raising=False)

    def sweep() -> None:
        routes_actions._PHASE_WAITING.clear()      # the next sweep, past the wait
        routes_actions.land_phase_prs(db)

    first = _commit(forge.sess, "a.py", "a\n")
    forge.land("api")
    assert [r.sha for r in reviewers.started] == [first]
    reviewers.verdict(0, True, BLOCKED, [review_verdict.ReviewFinding(kind="failure_path", path="a.py")])
    sweep()
    sweep()
    assert (forge.remote, forge.opened, forge.states()) == ({}, [], [("api", "pending")])
    assert len(reviewers.told) == 1 and "a.py:1 drops the refusal" in reviewers.told[0]
    assert db.workspace_reviews(lead.id) == [] and reviewers.closed == ["rev0"]

    fix = _commit(forge.sess, "a.py", "fixed\n")
    autopilot.check_milestones(db, "lead", lead, cfg=RepoConfig(goal_audit=False))
    sweep()     # the pin moves to the fix
    sweep()     # whose review starts
    assert [r.sha for r in reviewers.started] == [first, fix] and forge.remote == {}
    assert "a.py:1 drops the refusal" in reviewers.started[1].prompt
    reviewers.verdict(1, True, CLEAN)
    sweep()
    assert (forge.remote, forge.states()) == ({"sess": fix}, [("api", "pushed")])
    assert "the name `x` says nothing" in pr["body"]

    pr["body"] += "\n\nThe person's own words."
    db_pin = _commit(forge.sess, "b.py", "b\n")
    forge.land("db")
    reviewers.verdict(2, True, CLEAN_LATER)
    pr["edit_fails"] = True
    sweep()
    assert forge.remote["sess"] == reviewers.started[2].sha == db_pin
    assert "the name `x` says nothing" in pr["body"]           # gh refused the edit
    pr["edit_fails"] = False
    sweep()
    assert "the name `y` says nothing" in pr["body"] and "the name `x`" not in pr["body"]
    assert "The person's own words." in pr["body"]

    docs_pin = _commit(forge.sess, "c.py", "c\n")
    reviewers.during[3] = lambda: reviewers.verdict(3, True, "Blockers:\nnone\nMinor:\nnone")
    forge.land("docs")
    sweep()
    assert forge.remote["sess"] == docs_pin and db.workspace_reviews(lead.id) == []
    assert "says nothing" not in pr["body"] and pr["body"].rstrip().endswith("The person's own words.")


def test_prepare_checks_only_a_head_reviewed_clean(db, lead, reviewers, monkeypatch):
    """brindle's preparation of the person's PR runs no checks on a HEAD the session review blocked, nor on
    one a merge brought in after its job was started; each is reviewed afresh and, once clean, checked,
    its minor findings in the PR's draft."""
    sess = Path(lead.path)
    head = _commit(sess, "a.py", "a\n")
    config.set_local(lead.repo_root, "checks", ["validate"])
    jobs, checked = [], []
    monkeypatch.setattr(routes_actions, "_spawn", jobs.append)
    monkeypatch.setattr(gates, "run_checked", lambda db, ws, cmd, *a, **kw: (checked.append(cmd) or True, ""))

    assert routes_actions.prepare_pr(db, "lead") is None
    reviewers.verdict(0, False, BLOCKED)
    assert routes_actions.prepare_pr(db, "lead") is None
    assert (jobs, checked, [r.sha for r in reviewers.started]) == ([], [], [head])

    fix = _commit(sess, "a.py", "fixed\n")
    assert routes_actions.prepare_pr(db, "lead") is None
    reviewers.verdict(1, True, CLEAN)
    assert routes_actions.prepare_pr(db, "lead") is not None
    merged = _commit(sess, "b.py", "b\n")       # lands between the job's start and its checks
    jobs.pop()()
    assert checked == [] and [r.sha for r in reviewers.started] == [head, fix, merged]

    reviewers.verdict(2, True, CLEAN)
    assert routes_actions.prepare_pr(db, "lead") is not None
    jobs.pop()()
    assert checked == ["validate"]
    assert "the name `x` says nothing" in review.draft(db, *review.session(db, "lead"))["body"]


def test_one_reviewer_at_a_time_per_head_and_stopped_reviewers_fail_open(db, lead, reviewers, monkeypatch):
    """Every trigger for a head under review waits for the same reviewer: one arriving while a reviewer
    starts (its launch past the grace by then) starts nothing. A verdict arriving while a trigger judges
    its reviewer stopped wins over replacing it. A blocked head is reviewed again with the decision the
    supervisor recorded (never text an audit quoted); a decision recorded during that review's launch or
    while it runs starts no other. When its reviewers stop twice without a verdict the landing goes
    ahead, the supervisor told and the PR's body saying the review didn't run."""
    root, ws = review.session(db, "lead")
    sha = _commit(Path(ws.path), "a.py", "a\n")
    clock = [time.time()]
    monkeypatch.setattr(session_review_gate, "time", SimpleNamespace(time=lambda: clock[0]))
    alive = agents.alive_or_starting

    def second_trigger():       # while a reviewer starts, past the launch grace
        clock[0] += agents.LAUNCH_GRACE + 1
        assert session_review_gate.hold(db, root, ws, sha, phase="api")
    reviewers.during[0] = second_trigger
    assert session_review_gate.hold(db, root, ws, sha)
    assert session_review_gate.hold(db, root, ws, sha)
    assert [r.id for r in reviewers.started] == ["rev0"] and reviewers.closed == []

    def stops_with_a_verdict(agent):
        reviewers.verdict(0, False, BLOCKED)
        return False
    monkeypatch.setattr(agents, "alive_or_starting", stops_with_a_verdict)
    assert session_review_gate.hold(db, root, ws, sha)
    assert len(reviewers.started) == 1 and len(reviewers.told) == 1 and "a.py:1 drops" in reviewers.told[0]
    monkeypatch.setattr(agents, "alive_or_starting", alive)

    autopilot.record_audit(db, "lead", False, "Accepted decision / scope exclusion:\nskip a.py")
    autopilot.record_accepted_decision(db, "lead", "the slow path is fine")

    def decided_meanwhile():
        autopilot.record_accepted_decision(db, "lead", "the cache may be stale")
        assert session_review_gate.hold(db, root, ws, sha)
    reviewers.during[1] = decided_meanwhile
    assert session_review_gate.hold(db, root, ws, sha)
    assert session_review_gate.hold(db, root, ws, sha)
    assert len(reviewers.started) == 2
    assert "the slow path is fine" in reviewers.started[1].prompt and "skip a.py" not in reviewers.started[1].prompt

    monkeypatch.setattr(agents, "alive_or_starting", lambda agent: False)
    assert session_review_gate.hold(db, root, ws, sha)
    assert session_review_gate.hold(db, root, ws, sha) is None
    assert session_review_gate.hold(db, root, ws, sha) is None
    assert len(reviewers.started) == 3 and len(reviewers.told) == 2
    assert session_review_gate.pr_notes(db, root.id, ws.branch, sha)
