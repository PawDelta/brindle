import time

import pytest

from brindle import agents, autopilot, cull, quota, subscription_usage, workspaces
from brindle.db import Agent

NOW = time.time()
# quota drops windows already past their reset, so RESET must stay ahead of
# the real clock for the whole run, however slow the suite is (a swapping
# machine once took it past an hour, failing every test here).
RESET = NOW + 30 * 86400


@pytest.fixture
def session(db, repo, monkeypatch):
    monkeypatch.setattr(subscription_usage, "identity", lambda: "test-subscription")
    ws = workspaces.adopt_root(db, str(repo))
    db.add_agent(Agent("boss", ws.id, "supervisor", "claude", None, "interactive",
                       "processing", "@0", None, time.time()))
    db.add_agent(Agent("w1", ws.id, "developer", "claude", "boss", "assign",
                       "processing", "@1", None, time.time()))
    db.add_autopilot("boss")
    autopilot.set_goal(db, "boss", "Goal", [("M1", "true", None)])
    stopped, resumed, sent = [], [], []
    monkeypatch.setattr(agents, "is_alive", lambda a, panes=None: a.status not in ("paused", "done"))
    monkeypatch.setattr(agents, "_stop", lambda db, a: stopped.append(a.id))

    def fake_resume(db, root_id, only=None, **kw):
        out = [a for a in agents.tree(db, root_id)
               if a.status == "paused" and (only is None or a.id in only)]
        for a in out:
            db.set_status(a.id, "processing")
        resumed.extend(a.id for a in out)
        return out

    monkeypatch.setattr(agents, "resume", fake_resume)
    monkeypatch.setattr(agents, "send_message", lambda db, to, body, sender_id=None: sent.append((to, body)))
    return SimpleSession(stopped, resumed, sent)


class SimpleSession:
    def __init__(self, stopped, resumed, sent):
        self.stopped, self.resumed, self.sent = stopped, resumed, sent


def use(percent, resets_at=RESET):
    autopilot.record_usage({"rate_limits": {"five_hour": {"used_percentage": percent, "resets_at": resets_at}}})


def limit(db):
    """w1's turn failed on Claude's usage limit, which lifts at RESET."""
    autopilot.limit_reached(db, db.get_agent("w1"), RESET)


def test_limit_pause_waits_for_the_reset_then_resumes_without_fresh_usage(db, session):
    limit(db)
    use(100)
    assert autopilot.usage_sweep(db, now=RESET + 1) == []  # fresh usage still at the limit
    assert db.get_autopilot("boss").state == "usage_paused"
    quota.path().unlink()
    autopilot.usage_sweep(db, now=RESET + 1)
    assert db.get_autopilot("boss").state == "running"


@pytest.mark.variant("a later limit replaced the list, so the first limit's workers were never resumed")
@pytest.mark.parametrize("stopped", [["w1"], pytest.param([], marks=pytest.mark.variant(
    "a first limit that stopped no worker lost its longer reset to a shorter one"))])
def test_a_second_limit_keeps_what_the_first_one_paused(db, session, stopped):
    if not stopped:
        db.set_status("w1", "done")
    limit(db)
    autopilot.limit_reached(db, db.get_agent("boss"), RESET - 3600)     # the supervisor meets a shorter one
    autopilot.usage_sweep(db, now=RESET - 1)
    assert session.resumed == [] and db.get_autopilot("boss").state == "usage_paused"   # the first still holds
    autopilot.usage_sweep(db, now=RESET + 1)
    assert session.resumed == stopped and db.get_autopilot("boss").state == "running"


@pytest.mark.variant("a list read before the write loses what another process records in between")
def test_limits_at_the_same_moment_keep_each_others_workers(db, session, monkeypatch):
    update = db.update_autopilot
    found = [[db.get_agent("w1")], []]      # the supervisor's cutoff finds w1 already stopped by the other one
    other = [lambda: autopilot.limit_reached(db, db.get_agent("w1"), RESET)]

    def write(root_id, **fields):
        if other and not db.conn.in_transaction:     # nothing holds the other cutoff's record off
            other.pop()()
        update(root_id, **fields)

    with monkeypatch.context() as racing:
        racing.setattr(autopilot, "active_workers", lambda *a, **kw: found.pop())
        racing.setattr(db, "update_autopilot", write)
        autopilot.limit_reached(db, db.get_agent("boss"), RESET)
        if other:
            other.pop()()
    autopilot.usage_sweep(db, now=RESET + 1)
    assert session.resumed == ["w1"]


@pytest.mark.parametrize("already_back", [pytest.param(False, marks=pytest.mark.variant(
    "a worker paused both before and after the resume reads as never resumed")), pytest.param(True, marks=pytest.mark.variant(
    "the worker paused again was running before this resume, so the resume didn't return it"))])
def test_a_limit_during_the_resume_is_not_erased(db, session, monkeypatch, already_back):
    if already_back:
        db.add_agent(Agent("w2", db.get_agent("w1").workspace_id, "developer", "claude", "boss", "assign",
                           "processing", "@2", None, time.time()))
    limit(db)
    if already_back:
        db.set_status("w1", "processing")
    resume = agents.resume

    def cut_off_again(db_, root_id, only=None, **kw):
        out = resume(db_, root_id, only=only, **kw)
        if already_back:
            db_.set_status("w2", "done")
        autopilot.limit_reached(db_, db_.get_agent("w1"), RESET)    # the same reset and workers: an identical record
        return out

    with monkeypatch.context() as again:
        again.setattr(agents, "resume", cut_off_again)
        autopilot.usage_sweep(db, now=RESET + 1)
    assert db.get_agent("w1").status == "paused"
    autopilot.usage_sweep(db, now=RESET + 2)
    assert db.get_agent("w1").status == "processing" and db.get_autopilot("boss").state == "running"


@pytest.mark.variant("a longer limit met as the resume starts pauses no worker, and its reset was cleared")
def test_a_longer_limit_as_the_resume_starts_keeps_its_reset(db, session, monkeypatch):
    limit(db)
    resume = agents.resume

    def limited_first(db_, root_id, only=None, **kw):
        autopilot.limit_reached(db_, db_.get_agent("boss"), RESET + 3600)
        return resume(db_, root_id, only=only, **kw)

    monkeypatch.setattr(agents, "resume", limited_first)
    autopilot.usage_sweep(db, now=RESET + 1)
    ap = db.get_autopilot("boss")
    assert (ap.state, ap.usage_resets_at) == ("usage_paused", RESET + 3600)


@pytest.mark.variant("waiting on every worker still paused would hold autopilot for good")
def test_a_worker_that_cannot_come_back_does_not_hold_autopilot(db, session, monkeypatch):
    limit(db)
    monkeypatch.setattr(agents, "resume", lambda *a, **kw: [])
    autopilot.usage_sweep(db, now=RESET + 1)
    assert db.get_autopilot("boss").state == "running"


@pytest.mark.variant("a goal edit sets autopilot running, and the resume looked only at paused ones")
def test_a_goal_edit_during_the_pause_still_resumes_its_workers(db, session):
    limit(db)
    autopilot.set_goal(db, "boss", "Goal", [("M1", "true", None), ("M2", "true", None)])
    assert db.get_autopilot("boss").state == "running"
    autopilot.usage_sweep(db, now=RESET + 1)
    assert session.resumed == ["w1"] and db.get_autopilot("boss").usage_resets_at is None


@pytest.mark.variant("the resume reopened a worker that was closed while it waited")
def test_a_worker_closed_during_the_pause_stays_closed(db, session):
    limit(db)
    db.update_agent("w1", dismissed_at=time.time())
    autopilot.usage_sweep(db, now=RESET + 1)
    assert session.resumed == [] and db.get_autopilot("boss").state == "running"


def test_cull_sweep_drives_it_and_keeps_paused_workers(db, session, monkeypatch):
    monkeypatch.setattr(cull.tmux, "list_panes", lambda: {})
    monkeypatch.setattr(cull.procs, "table", lambda: {})
    monkeypatch.setattr(cull.procs, "all_agent_ids", lambda t: [])
    monkeypatch.setattr(cull, "clean_locks", lambda db, now: 0)
    monkeypatch.setattr(cull, "note_stuck", lambda db, now, panes: [])
    monkeypatch.setattr(cull.agents, "pane_owners", lambda db, panes=None: {})
    limit(db)
    db.add_agent(Agent("w2", db.get_agent("w1").workspace_id, "developer", "codex", "boss", "assign",
                       "paused", "@2", "done", time.time()))      # no limit stopped it: nothing will resume it
    cull.sweep(db, now=time.time())
    assert db.get_autopilot("boss").state == "usage_paused"
    cull.sweep(db, now=time.time() + 10 * 3600)  # far past any idle limit
    assert not db.get_agent("w1").dismissed_at and db.get_agent("w2").dismissed_at
    use(5)
    cull.sweep(db, now=RESET + 1)
    assert db.get_autopilot("boss").state == "running"


def test_claude_limit_error_pauses_only_claude_workers(db, session):
    ws = db.get_workspace(db.get_agent("boss").workspace_id)
    db.add_agent(Agent("w2", ws.id, "developer", "antigravity", "boss", "assign",
                       "processing", "@2", None, time.time()))
    autopilot.limit_reached(db, db.get_agent("w1"), RESET)
    assert session.stopped == ["w1"]
    assert db.get_agent("w2").status == "processing"
    assert db.get_autopilot("boss").state == "usage_paused"


def test_paused_session_is_not_restarted_by_the_sweep(db, session):
    limit(db)
    db.set_status("boss", "paused")  # the person paused the whole session
    use(5)
    assert autopilot.usage_sweep(db, now=RESET + 1) == []
    assert autopilot.usage_resume(db, "boss", now=RESET + 1) is None
    assert session.resumed == [] and session.sent == []
    ap = db.get_autopilot("boss")
    assert ap.state == "usage_paused" and ap.usage_paused_ids
    # Once the session is continued, the next sweep finishes the job.
    db.set_status("boss", "processing")
    autopilot.usage_sweep(db, now=RESET + 1)
    assert db.get_autopilot("boss").state == "running"

