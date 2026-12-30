"""Plans stop asking for approval when their session is closed."""

import asyncio
import os
import shutil
import threading
import time
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from brindle import (agents, cull, mcp_server, plan_docs, plan_find, plan_followup, plan_ownership, plan_reattach, plans, procs, providers, tasks, tmux, view,
                     visual_offers, visuals)
from brindle.approval_sources import PERSON_IN_APP
from brindle.daemon.app import build_app
from brindle.db import DB, Agent, Workspace
from brindle.pro import shared_docs
from brindle.service import inbox, sessions
from brindle.service.errors import ServiceError
from test_plan_versions import library  # noqa: F401 - a fixture
from test_plans import AUTH, PLAN, TOKEN, session, work  # noqa: F401 - session is a fixture
from plan_drafts import waiting_draft


@pytest.fixture
def proposed(db, tmp_path, monkeypatch):
    monkeypatch.setenv("BRINDLE_VISUALS", "1")
    monkeypatch.setattr(tmux, "list_panes", lambda: tmux.PaneSnapshot())
    monkeypatch.setattr(procs, "stop", lambda *args, **kwargs: None)
    now = time.time()
    ws = Workspace("ws", str(tmp_path), "main", "main", "main", None, str(tmp_path), None, "brindle-ws", now)
    db.add_workspace(ws)
    root = Agent("boss", ws.id, "supervisor", "claude", None, "interactive", "idle", "%1", None, now)
    db.add_agent(root)
    visual_offers.person_spoke(db, root, "Make a planning doc.")
    return plans.propose(db, root, "# Test plan\n\n## Goal\n\nKeep the document readable.", plan_id=waiting_draft(db))["id"]


@pytest.mark.variant("regression: a closed session's plan card must leave the Inbox")
def test_closing_session_removes_plan_inbox_card(db, proposed):
    assert proposed in {i.visual_id for i in inbox.items(db, None)}
    db.set_status("boss", "paused")
    assert plans.get(db, proposed)["state"] == "open"
    assert proposed in {v["id"] for v in visuals.inbox_pending(db, None)}
    assert proposed in {i.visual_id for i in inbox.items(db, None)}
    sessions.close_session(db, "boss")
    assert proposed not in {v["id"] for v in visuals.inbox_pending(db, None)}
    assert proposed not in {i.visual_id for i in inbox.items(db, None)}


@pytest.mark.parametrize("state", [
    pytest.param("open", marks=pytest.mark.variant("the common case: an open plan closes with its session")),
    pytest.param("redirected", marks=pytest.mark.variant("a plan awaiting revision must close too")),
])
def test_closing_session_closes_plan(db, proposed, state):
    db.conn.execute("UPDATE plans SET state=? WHERE id=?", (state, proposed))
    db.conn.execute("INSERT INTO plan_shares (plan_id, doc_id, owner) VALUES (?, 'shared-doc', 'owner')", (proposed,))
    db.conn.commit()
    shared = dict(db.conn.execute("SELECT * FROM plan_shares WHERE plan_id=?", (proposed,)).fetchone())
    sessions.close_session(db, "boss")
    sessions.close_session(db, "boss")
    plan = plans.get(db, proposed)
    assert plan["state"] == "closed"
    assert db.conn.execute("SELECT state FROM plans WHERE id=?", (proposed,)).fetchone()[0] == "closed"
    assert plans.to_dto(db, plan)["can_edit"] is False
    assert plan["decision"] is None
    assert plan["markdown"] and visuals.get(db, proposed)
    assert dict(db.conn.execute("SELECT * FROM plan_shares WHERE plan_id=?", (proposed,)).fetchone()) == shared
    with pytest.raises(ServiceError):
        plans.decide(db, proposed, plan["rev"], True, approval=PERSON_IN_APP)
    assert db.list_tasks() == []


@pytest.mark.parametrize("docs_at_close", [
    pytest.param("1", marks=pytest.mark.variant("the common case: the session closes with Docs on")),
    pytest.param("0", marks=pytest.mark.variant("review: Docs turned off before the close dropped the hold")),
])
def test_closing_session_holds_its_plans_queued_work_for_the_supervisor(db, session, monkeypatch,  # noqa: F811
                                                                        docs_at_close):
    boss, started = session
    monkeypatch.setattr(tmux, "list_panes", lambda: tmux.PaneSnapshot())
    monkeypatch.setattr(procs, "stop", lambda *args, **kwargs: None)
    visual_offers.person_spoke(db, boss, "Make a planning doc.")
    pid = mcp_server.propose_plan(PLAN, plan_id=waiting_draft(db)).split()[2]
    assert "behind plan" in asyncio.run(mcp_server.assign("developer", "build the preset schema", **work(db)))
    [task] = db.list_tasks(state="pending")

    monkeypatch.setenv("BRINDLE_VISUALS", docs_at_close)
    sessions.close_session(db, boss.id)
    monkeypatch.setenv("BRINDLE_VISUALS", "1")                # back on before the session continues
    assert plans.get(db, pid)["state"] == "closed" and db.cancelled_hold(task.id) == pid
    tasks.on_resumed(db, boss.id)                       # continuing the session starts none of it
    assert started == [] and db.get_task(task.id).state == "pending"


@pytest.mark.variant("race (review): a sweep between the supervisor's dismissal and the holds started plan work")
def test_a_sweep_during_session_close_never_sees_dismissal_without_holds(db, session, monkeypatch):  # noqa: F811
    boss, started = session
    monkeypatch.setattr(agents, "is_alive", lambda agent, panes=None: False)   # its pane is gone: it stays idle
    monkeypatch.setattr(procs, "stop", lambda *args, **kwargs: None)
    visual_offers.person_spoke(db, boss, "Make a planning doc.")
    mcp_server.propose_plan(PLAN, plan_id=waiting_draft(db))
    asyncio.run(mcp_server.assign("developer", "build the preset schema", **work(db)))
    close, swept = plans.close_with_session, []

    def sweep_first(*args, **kwargs):   # another process's sweep, at the moment the plans are closed
        swept.append(tasks.sweep(DB()))
        return close(*args, **kwargs)

    monkeypatch.setattr(plans, "close_with_session", sweep_first)
    sessions.close_session(db, boss.id)
    assert swept == [0] and started == []


def test_already_closed_session_open_plan_is_not_in_inbox(db, proposed):
    sessions.close_session(db, "boss")
    # An existing stale row from before session closing also closed plans.
    db.conn.execute("UPDATE plans SET state='open' WHERE id=?", (proposed,))
    db.conn.commit()
    assert proposed not in {v["id"] for v in visuals.inbox_pending(db, None)}
    assert proposed not in {i.visual_id for i in inbox.items(db, None)}
    assert plans.to_dto(db, plans.get(db, proposed))["state"] == "closed"


@pytest.fixture
def worktree_session(db, repo, monkeypatch):
    """A supervisor in its own worktree whose branch has nothing its base lacks yet (it has
    only planned so far), with an open draft plan. Its chat launches without a pane."""
    from conftest import sh

    monkeypatch.setenv("BRINDLE_VISUALS", "1")
    monkeypatch.setattr(tmux, "list_panes", lambda: tmux.PaneSnapshot())
    monkeypatch.setattr(procs, "stop", lambda *args, **kwargs: None)
    monkeypatch.setattr(agents, "_launch", lambda db_, a, ws, **kw: db_.set_status(a.id, "idle"))
    sh("git branch brindle/session", repo)
    now = time.time()
    folder = repo.parent / "session-worktree"
    folder.mkdir()
    ws = Workspace("ws", str(repo), "session", "worktree", "brindle/session", "main", str(folder), None,
                   "brindle-ws", now)
    db.add_workspace(ws)
    root = Agent("boss", ws.id, "supervisor", "claude", None, "interactive", "idle", "%1", None, now)
    db.add_agent(root)
    visual_offers.person_spoke(db, root, "Make a planning doc.")
    return root, plans.propose(db, root, "# Test plan\n\n## Goal\n\nKeep the draft.", plan_id=waiting_draft(db))["id"]


@pytest.mark.parametrize("worktree", [
    pytest.param("merged", marks=pytest.mark.variant("regression: a session that ended unclosed lost its draft plan")),
    pytest.param("missing", marks=pytest.mark.variant("review: prune still closed it when its worktree was gone")),
])
def test_a_draft_plan_survives_its_session_ending_and_can_be_revised(db, worktree_session, library,  # noqa: F811
                                                                      worktree):
    root, pid = worktree_session
    if worktree == "missing":
        os.rmdir(db.get_workspace(root.workspace_id).path)     # its worktree folder was removed
    later = time.time() + 2 * 3600
    # The machine shut down: tmux went with the chat, and the sweep records the session paused.
    assert view._stopped_root(db, db.get_agent(root.id), set(), later)
    assert db.get_agent(root.id).status == "paused"
    cull.prune_stale_agents(db, now=later)          # `brindle prune`: nothing unmerged on its branch, or no worktree
    assert plans.get(db, pid)["state"] == "open" and plans.phase(db, pid) == plans.P_DRAFT
    assert pid in {i.visual_id for i in inbox.items(db, None)}
    assert shared_docs.save_owed(db) == 1           # its Library document holds the draft
    agents.resume(db, root.id)                      # the session is continued
    revised = plans.propose(db, db.get_agent(root.id), "# Test plan\n\n## Goal\n\nKeep the draft, revised.",
                            plan_id=pid)
    assert (revised["rev"], revised["state"]) == (2, "open")
    assert shared_docs.save_owed(db) == 1 and [d["rev"] for d in library.docs.values()] == [2]


@pytest.mark.parametrize("state", [
    pytest.param("open", marks=pytest.mark.variant("the common case: an open draft reopens open")),
    pytest.param("redirected", marks=pytest.mark.variant("a sent-back draft must reopen sent back, not open")),
    pytest.param("writing", marks=pytest.mark.variant("a draft not yet written must reopen to be filled")),
])
def test_continuing_a_closed_session_reopens_its_draft_plan(db, session, monkeypatch, state):  # noqa: F811
    boss, started = session
    monkeypatch.setattr(tmux, "list_panes", lambda: tmux.PaneSnapshot())
    monkeypatch.setattr(procs, "stop", lambda *args, **kwargs: None)
    monkeypatch.setattr(agents, "_launch", lambda db_, a, ws, **kw: db_.set_status(a.id, "idle"))
    visual_offers.person_spoke(db, boss, "Make a planning doc.")
    if state == "writing":
        pid = plans.begin(db, boss.id)
    else:
        pid = mcp_server.propose_plan(PLAN, plan_id=waiting_draft(db)).split()[2]
    if state == "redirected":
        plans.decide(db, pid, 1, False, note="Shorter, please.", approval=PERSON_IN_APP)
    asyncio.run(mcp_server.assign("developer", "build the preset schema", **work(db)))
    [task] = db.list_tasks(state="pending")
    assert view._stopped_root(db, db.get_agent(boss.id), set(), time.time() + 3600)    # the session ended
    sessions.close_session(db, boss.id)                 # and the person closed it
    assert plans.get(db, pid)["state"] == "closed" and db.cancelled_hold(task.id) == pid

    agents.resume(db, boss.id)                          # continuing it shows it again
    assert plans.get(db, pid)["state"] == state
    assert started == [] and db.get_task(task.id).state == "pending" and db.cancelled_hold(task.id) == pid
    assert (pid in {i.visual_id for i in inbox.items(db, None)}) == (state != "redirected")  # sent back: off it
    assert f"plan {pid}" in mcp_server.propose_plan(PLAN + "\n\nRevised.", plan_id=pid)


@pytest.mark.variant("regression: a failed resume must not reopen the session's closed plan")
def test_failed_resume_keeps_session_plan_closed(db, session, monkeypatch):
    boss, _ = session
    monkeypatch.setattr(tmux, "list_panes", lambda: tmux.PaneSnapshot())
    monkeypatch.setattr(procs, "stop", lambda *args, **kwargs: None)

    visual_offers.person_spoke(db, boss, "Make a planning doc.")
    pid = mcp_server.propose_plan(PLAN, plan_id=waiting_draft(db)).split()[2]

    assert view._stopped_root(db, db.get_agent(boss.id), set(), time.time() + 3600)
    sessions.close_session(db, boss.id)

    assert plans.get(db, pid)["state"] == "closed"
    assert pid not in {i.visual_id for i in inbox.items(db, None)}

    def fail_launch(*args, **kwargs):
        raise agents.AgentError("simulated launch failure")

    monkeypatch.setattr(agents, "_launch", fail_launch)

    with pytest.raises(agents.AgentError, match="simulated launch failure"):
        agents.resume(db, boss.id)

    assert db.get_agent(boss.id).status == "paused"
    assert plans.get(db, pid)["state"] == "closed"
    assert pid not in {i.visual_id for i in inbox.items(db, None)}


@pytest.mark.variant("regression: a cancelled resume must not reopen the session's closed plan")
def test_cancelled_resume_keeps_session_plan_closed(db, session, monkeypatch):
    boss, _ = session
    monkeypatch.setattr(tmux, "list_panes", lambda: tmux.PaneSnapshot())
    monkeypatch.setattr(procs, "stop", lambda *args, **kwargs: None)

    visual_offers.person_spoke(db, boss, "Make a planning doc.")
    pid = mcp_server.propose_plan(PLAN, plan_id=waiting_draft(db)).split()[2]

    assert view._stopped_root(db, db.get_agent(boss.id), set(), time.time() + 3600)
    sessions.close_session(db, boss.id)

    assert plans.get(db, pid)["state"] == "closed"
    assert pid not in {i.visual_id for i in inbox.items(db, None)}

    def cancel_launch(*args, **kwargs):
        raise agents.Cancelled("simulated resume cancellation")

    monkeypatch.setattr(agents, "_launch", cancel_launch)

    with pytest.raises(agents.Cancelled, match="simulated resume cancellation"):
        agents.resume(db, boss.id)

    assert plans.get(db, pid)["state"] == "closed"
    assert pid not in {i.visual_id for i in inbox.items(db, None)}


@pytest.mark.parametrize("ended", [
    pytest.param("closed", marks=pytest.mark.variant("regression: Send back on a closed session's plan was refused")),
    pytest.param("removed", marks=pytest.mark.variant("regression: a plan with no session had nobody to revise it")),
    pytest.param("paused", marks=pytest.mark.variant("regression: the verdict waited for a chat nobody restarted")),
    pytest.param("approved", marks=pytest.mark.variant("an approved version takes no verdict: it needs a new draft")),
    pytest.param("sent", marks=pytest.mark.variant("already sent back, then stopped: pressed again with nothing new")),
    pytest.param("failed", marks=pytest.mark.variant("a crashed chat left the verdict waiting, as a paused one did")),
    pytest.param("shipped", marks=pytest.mark.variant("marked shipped before its Build: its frozen version takes no verdict")),
])
def test_send_back_reaches_a_running_supervisor_after_the_session_ended(db, worktree_session, monkeypatch, ended):
    root, pid = worktree_session
    new = []

    def start_session(db_, repo_root):
        db_.add_agent(Agent("fresh", root.workspace_id, "supervisor", "claude", None, "interactive", "idle", "%2",
                            None, time.time()))
        new.append(repo_root)
        return "fresh"

    monkeypatch.setattr(plan_ownership, "_start_session", start_session)
    monkeypatch.setattr(sessions, "pull_main", lambda *args: [])
    monkeypatch.setattr(agents, "flush", lambda *args: False)
    if ended in ("approved", "shipped"):
        plans.decide(db, pid, 1, True, approval=PERSON_IN_APP)
        if ended == "shipped":
            plan_ownership.ship(db, pid, "shipped")
    elif ended not in ("paused", "failed"):     # sent back before, and its session ended without revising it
        plan_docs.comment(db, pid, 1, {"kind": "section", "section": "lede"}, "Name the owner.")
        plans.decide(db, pid, 1, False, note="Shorter.", approval=PERSON_IN_APP)
    assert view._stopped_root(db, db.get_agent(root.id), set(), time.time() + 3600)
    if ended == "failed":
        db.set_status(root.id, "failed")
    elif ended not in ("paused", "sent"):
        sessions.close_session(db, root.id)
    if ended == "removed":
        db.conn.execute("DELETE FROM agents WHERE id=?", (root.id,))
        db.conn.commit()
    body = {"rev": 1, "approved": False, "picks": {}, "comments": [], "note": "Cover migration."}
    if ended == "sent":         # as the app sends it for a plan already sent back
        body |= {"note": "", "follow_up": True}
    with TestClient(build_app(TOKEN), headers=AUTH) as client:
        assert client.post(f"/v1/plans/{pid}/decide", json={**body, "rev": 9}).status_code == 409
        before = db.get_agent(root.id)
        assert new == [] and (before is None or before.status in ("paused", "failed"))  # a stale screen starts nothing
        sent = client.post(f"/v1/plans/{pid}/decide", json=body)
        assert sent.status_code == 200, sent.text
        if ended != "sent":
            assert client.post(f"/v1/plans/{pid}/decide", json=body).status_code == 409     # pressed twice: sent once
    owner = "fresh" if ended == "removed" else root.id
    assert len(new) == (ended == "removed")
    assert (sent.json()["state"], sent.json()["session"]) == ("redirected", owner)
    supervisor = db.get_agent(owner)
    assert supervisor.status == "idle" and supervisor.dismissed_at is None
    got = [r["body"] for r in db.conn.execute("SELECT body FROM inbox WHERE agent_id=?", (owner,))]
    if ended != "sent":
        assert sum("Cover migration." in m for m in got) == 1
    if ended in ("closed", "removed", "sent"):      # what it was sent before still reaches it, once
        assert plans.SENT_BACK_BLANK not in got[-1]
        for earlier in ("Name the owner.", "Shorter."):
            assert sum(earlier in m for m in got) == 1
    revised = plans.propose(db, supervisor, "# Test plan\n\n## Goal\n\nCover migration.", plan_id=pid)
    assert (revised["rev"], revised["state"]) == (sent.json()["rev"] + 1, "open")


@pytest.mark.variant("continuing a failed chat closes its window: one still running must be left alone")
def test_send_back_leaves_a_failed_chat_that_still_runs(db, worktree_session, monkeypatch):
    root, pid = worktree_session
    db.set_status(root.id, "failed")
    monkeypatch.setattr(plan_find, "_live", lambda db_, owner: True)
    body = {"rev": 1, "approved": False}
    assert plan_reattach.for_send_back(db, pid, body) == body
    db.conn.execute("UPDATE plans SET state='redirected' WHERE id=?", (pid,))
    db.conn.commit()
    with pytest.raises(ServiceError) as nothing:        # nothing would be sent, so it doesn't look sent
        plan_reattach.for_send_back(db, pid, {**body, "follow_up": True})
    assert nothing.value.code == "nothing_new"
    assert db.get_agent(root.id).status == "failed"


@pytest.mark.parametrize("refused", [
    pytest.param({}, marks=pytest.mark.variant("review: a window still showing it open started a session, then got 409")),
    pytest.param({"follow_up": True, "note": "x" * (visuals.MAX_NOTE + 1)},
                 marks=pytest.mark.variant("review: feedback refused after the session had already started")),
])
def test_a_refused_send_back_starts_no_session(db, worktree_session, monkeypatch, refused):
    root, pid = worktree_session
    monkeypatch.setattr(plan_ownership, "_start_session", lambda *args: pytest.fail("a session was started"))
    monkeypatch.setattr(agents, "flush", lambda *args: False)
    plans.decide(db, pid, 1, False, note="Shorter.", approval=PERSON_IN_APP)
    assert view._stopped_root(db, db.get_agent(root.id), set(), time.time() + 3600)
    os.rmdir(db.get_workspace(root.workspace_id).path)      # it can't be continued: only a new session could take it
    with TestClient(build_app(TOKEN), headers=AUTH) as client:
        got = client.post(f"/v1/plans/{pid}/decide", json={"rev": 1, "approved": False, **refused})
    assert got.status_code in (400, 409)
    assert (plans.get(db, pid)["root_id"], plans.get(db, pid)["state"]) == (root.id, "redirected")


@pytest.mark.parametrize("newer", [
    pytest.param("approved", marks=pytest.mark.variant("review: an older closed plan started a session on every press")),
    pytest.param("open", marks=pytest.mark.variant("a session never holds two unapproved plans: refused, none started")),
])
def test_send_back_on_a_running_sessions_older_closed_plan(db, worktree_session, monkeypatch, newer):
    root, pid = worktree_session
    monkeypatch.setattr(plan_ownership, "_start_session", lambda *args: pytest.fail("a session was started"))
    monkeypatch.setattr(agents, "flush", lambda *args: False)
    monkeypatch.setattr(plan_find, "_live", lambda db_, owner: True)
    db.conn.execute("UPDATE plans SET state='closed' WHERE id=?", (pid,))
    db.conn.commit()
    visual_offers.person_spoke(db, root, "Make a planning doc.")
    other = plans.propose(db, root, "# Newer plan\n\n## Goal\n\nSomething else.", plan_id=waiting_draft(db))["id"]
    if newer == "approved":
        plans.decide(db, other, 1, True, approval=PERSON_IN_APP, then_build=True)
    with TestClient(build_app(TOKEN), headers=AUTH) as client:
        got = client.post(f"/v1/plans/{pid}/decide", json={"rev": 1, "approved": False, "note": "Cover migration."})
    assert got.status_code == (200 if newer == "approved" else 409), got.text
    assert plans.get(db, pid)["root_id"] == root.id
    assert plans.get(db, pid)["state"] == ("redirected" if newer == "approved" else "closed")


@pytest.mark.variant("review: both plans passed the check for another open plan before either was open")
def test_two_closed_plans_of_one_session_sent_back_at_once(db, worktree_session, monkeypatch):
    root, pid = worktree_session
    monkeypatch.setattr(agents, "flush", lambda *args: False)
    monkeypatch.setattr(plan_find, "_live", lambda db_, owner: True)
    made = [pid]
    for title in ("Second", "Newest"):      # the newest is approved, so neither older one is refused for it
        db.conn.execute("UPDATE plans SET state='closed' WHERE id=?", (made[-1],))
        db.conn.commit()
        visual_offers.person_spoke(db, root, "Make a planning doc.")
        made.append(plans.propose(db, root, f"# {title} plan\n\n## Goal\n\nSomething else.", plan_id=waiting_draft(db))["id"])
    _, other, newest = made
    plans.decide(db, newest, 1, True, approval=PERSON_IN_APP, then_build=True)
    met, refused = threading.Event(), []        # met: the second is through, or waits for the first

    def second():
        try:
            plan_reattach.for_send_back(DB(db.path), pid, {"rev": 1, "approved": False})
        except ServiceError as e:
            refused.append(e.code)
        finally:
            met.set()

    thread = threading.Thread(target=second)
    owner, building = plan_reattach._owner, plan_ownership._building

    def checked(*args, **kwargs):
        how = owner(*args, **kwargs)
        if threading.current_thread() is not thread:
            thread.start()
            met.wait()
        return how

    def lock(db_, key):
        if threading.current_thread() is thread and key == root.id:
            met.set()
        return building(db_, key)

    monkeypatch.setattr(plan_reattach, "_owner", checked)
    monkeypatch.setattr(plan_ownership, "_building", lock)
    plan_reattach.for_send_back(db, other, {"rev": 1, "approved": False})
    thread.join()
    assert (plans.get(db, other)["state"], plans.get(db, pid)["state"]) == ("open", "closed")
    assert refused == ["plan_live"]


@pytest.fixture
def sent_back(db, worktree_session, monkeypatch):
    """A plan sent back ("Shorter.") to a session that read it, then stopped without revising it."""
    root, pid = worktree_session
    monkeypatch.setattr(sessions, "pull_main", lambda *args: [])
    monkeypatch.setattr(agents, "flush", lambda *args: False)
    plan_docs.comment(db, pid, 1, {"kind": "section", "section": "lede"}, "Name the owner.")
    plans.decide(db, pid, 1, False, note="Shorter.", approval=PERSON_IN_APP)
    db.conn.execute("UPDATE inbox SET delivered_at=1 WHERE agent_id=?", (root.id,))
    db.conn.commit()
    assert view._stopped_root(db, db.get_agent(root.id), set(), time.time() + 3600)
    return root, pid


def unread(db, agent_id):
    return [r["body"] for r in db.conn.execute(
        "SELECT body FROM inbox WHERE agent_id=? AND delivered_at IS NULL ORDER BY id", (agent_id,))]


@pytest.mark.variant("review: whichever of two send backs landed first lost what was asked before")
def test_two_send_backs_at_once_keep_the_earlier_feedback(db, sent_back):
    root, pid = sent_back
    first = plan_reattach.for_send_back(db, pid, {"rev": 1, "approved": False, "follow_up": True})
    second = plan_reattach.for_send_back(db, pid, {"rev": 1, "approved": False, "note": "Cover migration."})
    plans.decide(db, pid, second["rev"], False, note=second["note"], approval=PERSON_IN_APP)
    with pytest.raises(ServiceError) as late:
        plans.decide(db, pid, first["rev"], False, note=first.get("note"), approval=PERSON_IN_APP)
    assert late.value.code == "decided"
    [got] = unread(db, root.id)
    assert all(asked in got for asked in ("Shorter.", "Name the owner.", "Cover migration."))
    note = plans.get(db, pid)["decision"]["note"]
    assert "Shorter." in note and "Cover migration." in note


@pytest.mark.variant("a comment sent back twice before went missing the third time, after an edit moved the revision")
def test_every_send_back_nobody_acted_on_is_carried_after_the_plan_was_edited(db, sent_back):
    root, pid = sent_back
    with db.tx() as c:      # as brindle 0.6.4 recorded it
        c.execute("UPDATE plans SET decision=json_remove(decision, '$.attachments', '$.files', '$.answers') WHERE id=?",
                  (pid,))
    for turn, note in enumerate(("Second.", "Third.")):
        body = plan_reattach.for_send_back(db, pid, {"rev": plans.get(db, pid)["rev"], "approved": False,
                                                     "follow_up": True, "note": note})
        if turn == 0:
            plan_docs.edit(db, pid, body["rev"], "s1", 0, "Keep", "Drop")
        plans.decide(db, pid, plans.get(db, pid)["rev"], False, note=note, approval=PERSON_IN_APP)
        [got] = unread(db, root.id)
        db.conn.execute("UPDATE inbox SET delivered_at=1 WHERE agent_id=?", (root.id,))
        db.conn.execute("UPDATE agents SET status='paused' WHERE id=?", (root.id,))
        db.conn.commit()
    assert all(asked in got for asked in ("Shorter.", "Name the owner.", "Second.", "Third."))


@pytest.mark.variant("feedback the person moved on from by asking for approval came back with a later send back")
def test_asking_for_approval_leaves_earlier_feedback_behind(db, sent_back):
    root, pid = sent_back
    plan_reattach.for_send_back(db, pid, {"rev": 1, "approved": False, "follow_up": True})
    asked = plans.ask_for_approval(db, pid, 1, approval=PERSON_IN_APP)
    assert plans.get(db, pid)["decision"] is None

    plans.decide(db, pid, asked["rev"], True, approval=PERSON_IN_APP)       # an approval stays on record
    approved = plans.get(db, pid)["decision"]
    draft = plans.start_draft(db, pid, author=plan_docs.PERSON)["draft_rev"]
    plans.ask_for_approval(db, pid, draft, approval=PERSON_IN_APP)
    assert approved["approved"] and plans.get(db, pid)["decision"] == approved


@pytest.mark.variant("review: a follow-up nobody read was sent again beside the verdict that carries it")
def test_an_unread_follow_up_is_not_repeated(db, sent_back):
    root, pid = sent_back
    plan_docs.comment(db, pid, 1, {"kind": "section", "section": "lede"}, "Say when.")
    plan_followup.send(db, pid, {"rev": 1, "approved": False}, approval=PERSON_IN_APP)
    body = plan_reattach.for_send_back(db, pid, {"rev": 1, "approved": False, "follow_up": True})
    plans.decide(db, pid, body["rev"], False, approval=PERSON_IN_APP)
    [got] = unread(db, root.id)
    assert "Say when." in got and "Shorter." in got


@pytest.mark.variant("review: the plan moved to a new session, then the file was refused as another session's")
def test_a_file_attached_before_the_plan_moved_reaches_its_new_session(db, sent_back, monkeypatch, tmp_path):
    root, pid = sent_back
    folder = Path(db.get_workspace(root.workspace_id).path) / ".brindle" / "attachments"
    folder.mkdir(parents=True)
    (folder / "before.png").write_bytes(b"sent before")
    (folder / "gone.png").write_bytes(b"deleted since")
    again = plan_reattach.for_send_back(db, pid, {"rev": 1, "approved": False, "follow_up": True})
    plans.decide(db, pid, again["rev"], False, attachments=[str(folder / "before.png"), str(folder / "gone.png")],
                 approval=PERSON_IN_APP)
    (folder / "gone.png").unlink()          # it doesn't hold up the rest
    db.conn.execute("UPDATE agents SET status='paused' WHERE id=?", (root.id,))
    db.conn.commit()
    monkeypatch.setattr(plan_reattach, "_owner", lambda *args, **kwargs: "new")

    def start_session(db_, repo_root, **kwargs):
        folder = tmp_path / "fresh"
        shutil.copytree(repo_root, folder)
        db_.add_workspace(Workspace("ws2", repo_root, "fresh", "worktree", "brindle/fresh", "main", str(folder), None,
                                    "brindle-ws2", time.time()))
        db_.add_agent(Agent("fresh", "ws2", "supervisor", "claude", None, "interactive", "idle", "%2", None, time.time()))
        return "fresh"

    monkeypatch.setattr(plan_ownership, "_start_session", start_session)
    (folder / "shot.png").write_bytes(b"a picture")
    outside = tmp_path / "elsewhere.png"
    outside.write_bytes(b"not attached")
    body = {"rev": 1, "approved": False, "follow_up": True}
    with TestClient(build_app(TOKEN), headers=AUTH) as client:
        refused = client.post(f"/v1/plans/{pid}/decide", json={**body, "attachments": [str(outside)]})
        assert refused.status_code == 400 and plans.get(db, pid)["root_id"] == root.id
        got = client.post(f"/v1/plans/{pid}/decide", json={**body, "attachments": [str(folder / "shot.png")]})
    assert got.status_code == 200, got.text
    copied = list((tmp_path / "fresh" / ".brindle" / "attachments").iterdir())
    assert sorted(f.read_bytes() for f in copied) == [b"a picture", b"sent before"]
    said = providers.PROVIDERS["claude"].format_attachment      # the path as the CLI is told it
    assert all(said(str(f.resolve())) in unread(db, "fresh")[-1] for f in copied)


@pytest.mark.parametrize("bad", [{"note": 5}, {"note": False}, {"comments": 5}, {"comments": {}}, {"rev": True},
                                 {"follow_up": "yes"}, {"comments": [{"section": [], "text": "x"}]}], ids=str)
@pytest.mark.variant("review: merged with the earlier feedback before it was checked: 500, or taken as sent")
def test_a_malformed_send_back_is_refused_and_starts_nothing(db, sent_back, bad):
    root, pid = sent_back
    with TestClient(build_app(TOKEN), headers=AUTH, raise_server_exceptions=False) as client:
        got = client.post(f"/v1/plans/{pid}/decide", json={"rev": 1, "approved": False, "follow_up": True, **bad})
    assert got.status_code == 400, got.text
    assert db.get_agent(root.id).status == "paused" and plans.get(db, pid)["state"] == "redirected"


@pytest.mark.variant("review: a window that had just closed took the feedback and nobody read it")
def test_send_back_continues_a_session_whose_window_just_closed(db, worktree_session, monkeypatch):
    root, pid = worktree_session            # tmux lists no window, and nothing has recorded it stopped
    db.add_agent(Agent("helper", root.workspace_id, "developer", "subagent", root.id, "task", "working", "", None,
                       time.time()))        # ran inside that chat: no window of its own to look for
    resumed, recorded = [], []
    monkeypatch.setattr(sessions, "continue_", lambda db_, ws, root_id, _real=sessions.continue_, **kw: (
        recorded.extend((a.id, a.status) for a in agents.tree(db_, root_id)), _real(db_, ws, root_id, **kw))[1])
    monkeypatch.setattr(sessions, "pull_main", lambda *args: [])
    monkeypatch.setattr(agents, "flush", lambda *args: False)
    monkeypatch.setattr(agents, "_launch", lambda db_, a, ws, **kw: (resumed.append(a.id), db_.set_status(a.id, "idle")))
    with TestClient(build_app(TOKEN), headers=AUTH) as client:
        got = client.post(f"/v1/plans/{pid}/decide", json={"rev": 1, "approved": False, "note": "Shorter."})
    assert got.status_code == 200, got.text
    assert root.id in resumed and got.json()["session"] == root.id
    assert ("helper", "paused") in recorded
