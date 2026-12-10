"""The whole-session review a session PR's landing waits on (brindle.session_review_gate)."""

import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_daemon_actions import _commit, lead, phase_pr_forge  # noqa: F401 - fixtures
from test_daemon_api import _repo_template, repo  # noqa: F401 - fixtures

from brindle import agents, autopilot, config, gates, session_review_gate, spawn
from brindle.config import RepoConfig
from brindle.daemon import routes_actions
from brindle.daemon import session_review as review
from brindle.db import Agent

BLOCKED = "Blockers:\n- a.py:1 drops the refusal: a refused push lands anyway\nMinor:\nnone"
CLEAN = "Blockers:\nnone\nMinor:\n- a.py:1 the name `x` says nothing"


@pytest.fixture
def reviewers(db, monkeypatch, real_session_review_gate):
    """Reviewer agents started by the gate, faked: each records the commit it reviews and its brief, and
    stays alive while its id is in ``alive``; ``verdict(n, ...)`` is the n-th one's submit_review.
    What the supervisor is told is in ``told``."""
    started, alive, told = [], set(), []

    def start(db, ws, profile, *, prompt=None, parent_id=None, mode="interactive", review_sha=None, **kw):
        a = Agent(f"rev{len(started)}", ws.id, profile, "claude", parent_id, mode, "processing", "", None, time.time())
        db.add_agent(a)
        db.update_agent(a.id, review_sha=review_sha)
        started.append(SimpleNamespace(id=a.id, sha=review_sha, prompt=prompt, ws=ws.id))
        alive.add(a.id)
        return a

    def verdict(n: int, approved: bool, summary: str) -> None:
        r = started[n]
        db.add_review(r.ws, r.sha, r.id, approved, summary)
        db.set_result(r.id, summary)
        alive.discard(r.id)

    monkeypatch.setattr(agents, "spawn", start)
    monkeypatch.setattr(agents, "_review_choice", lambda *a, **kw: ("reviewer", None))
    monkeypatch.setattr(agents, "alive_or_starting", lambda a: a.id in alive)
    monkeypatch.setattr(gates, "tell", lambda db, to, text, sender_id=None: told.append(text))
    return SimpleNamespace(started=started, alive=alive, told=told, verdict=verdict)


def test_blocked_session_review_holds_the_phase_landing_until_its_fix_is_reviewed_clean(
        db, lead, phase_pr_forge, reviewers, monkeypatch):
    """A phase's landing waits for the review of its pin, and a blocker holds it: nothing is pushed, the
    supervisor gets the findings once. Once the fix's commit passes the phase's checks, the landing moves
    there, its review is briefed on the earlier blockers, and its clean verdict lands it with the minor
    findings in the PR's body."""
    forge, bodies = phase_pr_forge, []
    fake = spawn.action

    def action(argv, **kw):
        if argv[:3] == ["gh", "pr", "create"]:
            bodies.append(argv[argv.index("--body") + 1])
        return fake(argv, **kw)
    monkeypatch.setattr(spawn, "action", action)

    def sweep() -> None:
        routes_actions._PHASE_WAITING.clear()      # the next sweep, past the wait
        routes_actions.land_phase_prs(db)

    first = _commit(forge.sess, "a.py", "a\n")
    forge.land("api")
    assert [r.sha for r in reviewers.started] == [first]
    reviewers.verdict(0, False, BLOCKED)
    sweep()
    sweep()
    assert (forge.remote, forge.opened, forge.states()) == ({}, [], [("api", "pending")])
    assert len(reviewers.told) == 1 and "a.py:1 drops the refusal" in reviewers.told[0]

    fix = _commit(forge.sess, "a.py", "fixed\n")
    autopilot.check_milestones(db, "lead", lead, cfg=RepoConfig(goal_audit=False))
    sweep()     # the pin moves to the fix
    sweep()     # whose review starts
    assert [r.sha for r in reviewers.started] == [first, fix] and forge.remote == {}
    assert "a.py:1 drops the refusal" in reviewers.started[1].prompt
    reviewers.verdict(1, True, CLEAN)
    sweep()
    assert (forge.remote, forge.states()) == ({"sess": fix}, [("api", "pushed")])
    assert len(bodies) == 1 and "the name `x` says nothing" in bodies[0]


def test_prepare_never_checks_a_blocked_head_and_prepares_the_fixed_one(db, lead, reviewers, monkeypatch):
    """brindle's preparation of the person's PR runs no checks on a HEAD the session review blocked; the
    fixed HEAD is reviewed afresh and, once clean, checked, its minor findings in the PR's draft."""
    head = _commit(Path(lead.path), "a.py", "a\n")
    config.set_local(lead.repo_root, "checks", ["validate"])
    jobs, checked = [], []
    monkeypatch.setattr(routes_actions, "_spawn", jobs.append)
    monkeypatch.setattr(gates, "run_checked", lambda db, ws, cmd, *a, **kw: (checked.append(cmd) or True, ""))

    assert routes_actions.prepare_pr(db, "lead") is None
    reviewers.verdict(0, False, BLOCKED)
    assert routes_actions.prepare_pr(db, "lead") is None
    assert (jobs, checked, [r.sha for r in reviewers.started]) == ([], [], [head])

    fix = _commit(Path(lead.path), "a.py", "fixed\n")
    assert routes_actions.prepare_pr(db, "lead") is None
    reviewers.verdict(1, True, CLEAN)
    assert routes_actions.prepare_pr(db, "lead") is not None
    jobs.pop()()
    assert checked == ["validate"] and [r.sha for r in reviewers.started] == [head, fix]
    assert "the name `x` says nothing" in review.draft(db, *review.session(db, "lead"))["body"]


def test_one_review_per_head_whatever_triggers_it_and_stopped_reviewers_fail_open(db, lead, reviewers):
    """Every trigger for a head under review waits for the same reviewer, never starting or replacing one.
    A reviewer that stops without a verdict is replaced once; when that one stops too the landing goes ahead,
    the supervisor told once and the PR's body saying the review didn't run."""
    root, ws = review.session(db, "lead")
    sha = _commit(Path(ws.path), "a.py", "a\n")
    assert session_review_gate.hold(db, root, ws, sha)
    assert session_review_gate.hold(db, root, ws, sha, phase="api")
    assert [r.id for r in reviewers.started] == ["rev0"]

    reviewers.alive.discard("rev0")
    assert session_review_gate.hold(db, root, ws, sha)
    assert [r.id for r in reviewers.started] == ["rev0", "rev1"]
    reviewers.alive.discard("rev1")
    assert session_review_gate.hold(db, root, ws, sha) is None
    assert session_review_gate.hold(db, root, ws, sha) is None
    assert len(reviewers.started) == 2 and len(reviewers.told) == 1
    assert session_review_gate.pr_notes(db, root.id, ws.branch, sha)
