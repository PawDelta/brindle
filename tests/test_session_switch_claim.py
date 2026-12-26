import base64
import json
import shutil
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from types import SimpleNamespace

import pytest

from brindle import (agents, autopilot, chat, config, connections, preflight, provider_switch, providers, session_switch,
                    sessions, tmux)
from brindle.daemon import routes_actions
from brindle.db import DB, Task
from brindle.service.errors import ServiceError
from test_provider_switch import _limited, _offer_row, _order, spawned  # noqa: F401
from test_session_switch import NOW, _send, _session, launch, move_paused_workers, setup, switch_environment, world  # noqa: F401


def open_pane(db, agent, ws, **kwargs):
    """``launch`` that records its pane, as a real one does."""
    launch(db, agent, ws)
    db.update_agent(agent.id, tmux_window=f"@{agent.id}")


@pytest.mark.parametrize("staged", [False, pytest.param(True, marks=pytest.mark.variant(
    "A staged supervisor has the handover prompt before it owns the session"))])
def test_switch_after_interrupted_pause(db, repo, world, monkeypatch, staged):
    from brindle import signin_pause

    _session(db, repo)
    monkeypatch.setattr(agents, "_launch", launch)
    owner = "company-a"
    signed_in = owner
    monkeypatch.setattr(signin_pause, "recorded_identity", lambda aid: owner if aid == "root" else None)
    monkeypatch.setattr(signin_pause, "check", lambda provider, *, cache:
                        (SimpleNamespace(kind="ok", ident=owner if cache else signed_in), None))

    def interrupt(*args, **kwargs):
        if staged:
            raise RuntimeError("interrupted handover")
        raise SystemExit

    with monkeypatch.context() as m:
        if staged:
            m.setattr(sessions, "_hand_over_rows", interrupt)
        else:
            m.setattr(session_switch, "_worker_routes", interrupt)
        with pytest.raises(RuntimeError if staged else SystemExit):
            session_switch.switch(db, "root", "codex", NOW)
    row = db.conn.execute("SELECT new_root_id FROM session_switches WHERE root_id='root'").fetchone()
    abandoned = row[0] if row else None
    if staged:
        assert abandoned or len(db.list_agents()) == 1
        if abandoned:
            with pytest.raises(agents.AgentError):
                agents.resume(db, abandoned)
        agents.resume(db, "root")
    monkeypatch.setattr(signin_pause, "recorded_identity", lambda aid: None)
    pause = agents.pause

    def change_during_pause(db, root_id):
        nonlocal signed_in
        pause(db, root_id)
        signed_in = "company-b"

    with monkeypatch.context() as m:
        m.setattr(agents, "pause", change_during_pause)
        with pytest.raises(agents.AgentError):
            session_switch.switch(db, "root", "codex", NOW)
    assert {a.id for a in db.list_agents()} <= {"root", abandoned}
    with pytest.raises(agents.AgentError):
        session_switch.switch(db, "root", "codex", NOW)
    signed_in = owner
    moved = session_switch.switch(db, "root", "codex", NOW)
    assert db.mark("root", sessions.TRANSFERRED_TO) == moved["root_id"] != abandoned
    if abandoned and db.get_agent(abandoned):
        with pytest.raises(agents.AgentError):
            agents.resume(db, abandoned)


@pytest.mark.parametrize("removal", [
    pytest.param(None, marks=pytest.mark.variant("Restoring the checkout must launch the skipped worker exactly once")),
    pytest.param("close", marks=pytest.mark.variant("A closed worker keeps its row but must stay dismissed")),
    pytest.param("close-during-launch", marks=pytest.mark.variant(
        "A worker can be dismissed after resume selects it but before the supervisor finishes launching")),
    pytest.param("kill", marks=pytest.mark.variant("A deleted worker cannot run and must not hold the receipt open")),
])
def test_missing_worker_checkout_keeps_resume_replayable(db, setup, world, monkeypatch, removal):
    from pathlib import Path
    from test_handover import REAL_SPAWN

    ws, _, _, _ = setup
    checkout = Path(ws.path)
    parked = checkout.with_name("temporarily-unmounted")
    launched = []

    def launch_member(db, agent, ws, **kwargs):
        launched.append(agent.id)
        launch(db, agent, ws, **kwargs)
        if len(launched) == 1:
            if removal == "close-during-launch":
                agents.close(db, "w1")
            else:
                checkout.rename(parked)

    monkeypatch.setattr(agents, "spawn", REAL_SPAWN)
    monkeypatch.setattr(agents, "_launch", launch_member)
    monkeypatch.setattr(agents, "settle_panes", lambda db, members: set(launched) & {a.id for a in members})
    if removal != "close-during-launch":
        with pytest.raises(agents.AgentError, match="w1"):
            session_switch.switch(db, "boss", "codex", NOW)
        if removal == "close":
            agents.close(db, "w1")
        elif removal == "kill":
            agents.kill(db, "w1")
        parked.rename(checkout)
    result = session_switch.switch(db, "boss", "codex", NOW)
    assert launched == [result["root_id"]] + ([] if removal else ["w1"])
    if removal in ("close", "close-during-launch"):
        assert db.get_agent("w1").dismissed_at is not None
    if removal:
        following = session_switch.switch(db, result["root_id"], "claude", NOW)
        assert launched == [result["root_id"], following["root_id"]]


def test_replay_respects_pause_after_ordinary_resume(db, repo, world, monkeypatch):
    _session(db, repo)
    with monkeypatch.context() as m:
        def interrupted(*args, **kwargs):
            raise SystemExit

        m.setattr(agents, "_launch", interrupted)
        with pytest.raises(SystemExit):
            session_switch.switch(db, "root", "codex", NOW)
    successor = db.mark("root", sessions.TRANSFERRED_TO)
    lock = agents.resume_lock
    monkeypatch.setattr(agents, "_launch", launch)

    def before_lock(aid):
        if aid == successor:
            monkeypatch.setattr(agents, "resume_lock", lock)
            agents.resume(db, successor)
            agents.pause(db, successor)
        return lock(aid)

    monkeypatch.setattr(agents, "resume_lock", before_lock)
    result = session_switch.switch(db, "root", "codex", NOW)
    assert result["root_id"] == successor and db.get_agent(successor).status == "paused"


@pytest.mark.variant("Billing can change between the preview the user confirmed and the POST")
def test_post_refuses_changed_billing(db, repo, world, monkeypatch):
    _session(db, repo)
    path = "/v1/sessions/root/switch-provider"
    status, preview = _send("GET", path)
    target = next(t for t in preview["targets"] if t["provider"] == "codex")
    assert status == 200 and target["per_token"] is False
    config.set_user(connections.KEY, {"codex": {"method": "api_key"}})
    monkeypatch.setenv("OPENAI_API_KEY", "fake-test-key")
    monkeypatch.setattr(providers, "codex_chatgpt_login", lambda: False)
    monkeypatch.setattr(agents, "_launch", launch)
    status, _ = _send("POST", path, {"provider": "codex", "per_token": target["per_token"]})
    assert 400 <= status < 500
    assert [a.id for a in db.list_agents()] == ["root"]
    _, preview = _send("GET", path)
    updated = next(t for t in preview["targets"] if t["provider"] == "codex")
    status, result = _send("POST", path, {"provider": "codex", "per_token": True,
                                          "billing_revision": updated["billing_revision"]})
    assert status == 200 and db.get_agent(result["root_id"]).provider == "codex"


@pytest.mark.variant("Launch preflight can reject a supervisor after the switch stages its ID")
def test_preflight_rejection_releases_staged_claim(db, repo, world, monkeypatch):
    _session(db, repo)
    with monkeypatch.context() as m:
        m.setattr(agents, "launch_blockers", lambda *args, **kwargs: [
            preflight.Item("signin", "codex.signin", "codex", "Sign in", "")])
        with pytest.raises(agents.PreflightBlocked):
            session_switch.switch(db, "root", "codex", NOW)
    monkeypatch.setattr(agents, "_launch", launch)
    result = session_switch.switch(db, "root", "codex", NOW)
    assert db.get_agent(result["root_id"]).provider == "codex"


@pytest.mark.variant("The transfer can commit just before the request process exits")
@pytest.mark.parametrize("during_resume", [False, pytest.param(True, marks=pytest.mark.variant(
    "A crash after recording a launch can leave a starting supervisor with no pane"))])
def test_replay_dispatches_after_transfer_commit(db, repo, world, monkeypatch, during_resume):
    _session(db, repo)
    attached = shutil.copytree(repo, repo.parent / "attached")
    db.conn.execute("INSERT INTO session_repos (root_id, alias, repo_root, added_at) VALUES (?,?,?,?)",
                    ("root", "attached", str(attached), NOW))
    db.add_task(Task("pending", str(attached), None, "root", "vanished", "developer-sonnet", "Fix", "assign",
                     1, None, None, None, None, "pending", NOW))
    db.add_agent(replace(db.get_agent("root"), id="worker", parent_id="root", mode="assign", status="processing"))
    monkeypatch.setattr(agents, "_launch", launch)
    with monkeypatch.context() as m:
        def interrupted(*args):
            raise SystemExit

        if during_resume:
            def interrupted_launch(db, agent, ws, **kw):
                db.set_status(agent.id, "starting")
                raise SystemExit

            m.setattr(agents, "_launch", interrupted_launch)
        else:
            m.setattr(sessions, "_repoint_orphaned_tasks", interrupted)
        with pytest.raises(SystemExit):
            session_switch.switch(db, "root", "codex", NOW)
    successor = db.get_agent("worker").parent_id
    assert successor != "root"
    assert session_switch.switch(db, "root", "codex", NOW) == {
        "root_id": successor, "workers_moved": 1}
    assert db.get_agent("worker").provider == "codex"
    assert db.get_agent(successor).status == "processing"
    task = db.get_task("pending")
    assert task.caller_id == successor
    assert db.get_workspace(task.caller_ws_id).repo_root == str(attached)


@pytest.mark.variant("Undelivered and held supervisor mail must follow the successor, not stay on the paused source")
def test_switch_moves_pending_supervisor_mail(db, repo, world, monkeypatch):
    _session(db, repo)
    monkeypatch.setattr(agents, "_launch", launch)
    delivered = db.enqueue("root", "Previously delivered context", None)
    db.mark_delivered(delivered)
    startup = db.enqueue("root", "Generated launch input for the old supervisor", None, generated_startup=True)
    queued = [db.enqueue("root", f"Pending instruction [{i}]", None) for i in range(12)]
    held = db.enqueue_held("root", "Held instruction", None)
    transfer = sessions._hand_over_rows

    def during_staging(db, old_id, *args):
        queued.append(db.enqueue(old_id, "Arrived during staging", None))
        return transfer(db, old_id, *args)

    monkeypatch.setattr(sessions, "_hand_over_rows", during_staging)
    successor = db.get_agent(session_switch.switch(db, "root", "codex", NOW)["root_id"])
    rows = db.conn.execute("SELECT id, agent_id, delivered_at, held, body FROM inbox WHERE id BETWEEN ? AND ?",
                           (delivered, queued[-1])).fetchall()
    mail = {row["id"]: row for row in rows}
    assert (mail[delivered]["agent_id"], mail[delivered]["delivered_at"]) == ("root", NOW)
    assert db.get_message(successor.id, startup) is None
    for message in [*queued, held]:
        row = mail[message]
        assert (row["agent_id"], row["delivered_at"], row["held"]) == (successor.id, None, 1 if message == held else None)
        assert row["body"] not in successor.task
    assert mail[delivered]["body"] in successor.task


@pytest.mark.variant("Nobody is at work during a manual switch, and the old session never comes back for its mail")
def test_message_to_a_manually_switched_session_reaches_its_successor(db, repo, world, monkeypatch):
    _session(db, repo)
    monkeypatch.setattr(agents, "_launch", open_pane)
    monkeypatch.setattr(agents, "is_alive", lambda a, panes=None: a.status not in ("paused", "done"))
    monkeypatch.setattr(agents, "reconcile", lambda *args: None)
    monkeypatch.setattr(agents, "flush", lambda *args: False)
    said = []

    def send(text):
        said.append(text)
        assert agents.send_message(db, "root", text, person=True) == "queued"
        assert routes_actions.chat_send(db, {"id": "root"}, {"text": text})["status"] == "queued"

    transfer, complete = sessions._hand_over_rows, session_switch._complete

    def before_transfer(*args):
        assert db.get_agent("root").status == "paused"
        send("Use the new port")
        return transfer(*args)

    def before_resume(*args):
        send("And keep the old one open")
        return complete(*args)

    monkeypatch.setattr(sessions, "_hand_over_rows", before_transfer)
    monkeypatch.setattr(session_switch, "_complete", before_resume)
    first = session_switch.switch(db, "root", "codex", NOW)["root_id"]
    send("Then ship it")
    second = session_switch.switch(db, first, "claude", NOW)["root_id"]    # sent by its first name, two moves on
    send("And tell me")
    waiting = [row["body"] for row in db.conn.execute(
        "SELECT body FROM inbox WHERE agent_id=? AND delivered_at IS NULL ORDER BY id", (second,))]
    assert [text for text in said if any(text in body for body in waiting)] == said
    assert [item.text for item in chat.queue_snapshot(db, second)] == said


@pytest.mark.variant("brindle writes some notices to an inbox itself, past the queue every other sender uses")
def test_notices_for_a_moved_supervisor_reach_its_successor(db, quota_move, monkeypatch):
    from brindle import jobs, plans, visual_offers

    root = db.get_agent("root")
    db.add_agent(replace(root, id="worker", mode="assign", parent_id="root", tmux_window="@worker"))
    report = db.outbox_receive("worker", "digest", "Finished the parser")["id"]
    db.outbox_accept(report, "worker", "Finished the parser")
    db.add_job(jobs.Job(id="job", owner_agent_id="root", workspace_id=root.workspace_id, repo_root="", request_key="r",
                        command_key="c", command_display="the long build", cwd=".", created_at=NOW, lifecycle="running"))
    db.register_job_wait("root", "job", NOW)
    monkeypatch.setenv("BRINDLE_VISUALS", "1")
    config.set_user("visuals", "on")
    offer = visual_offers.offer(db, root, "Which layout?", "layout")["id"]
    monkeypatch.setattr(agents, "is_alive", lambda a, panes=None: a.status not in ("paused", "done"))
    monkeypatch.setattr(agents, "reconcile", lambda *args: None)
    told = []
    monkeypatch.setattr(agents, "flush", lambda db, agent_id: told.append(agent_id))
    successor = quota_move().id
    told.clear()

    # Each began for the old supervisor, as its caller read it before the move.
    message = agents._report_message(db, root, "Finished the parser", "worker")
    assert db.outbox_deliver(report, message=message)
    agents._notify_supervisor(db, root)
    assert told == [successor]
    db.conn.execute("UPDATE jobs SET lifecycle='succeeded' WHERE id='job'")
    assert db.finish_job_wait("job", "The wait is over", NOW)
    with db.tx() as c:
        plans._queue_message(c, "root", "The plan is approved", plan_id=None)
    visual_offers.resolve(db, "root", offer, True)
    mail = " | ".join(row["body"] for row in db.conn.execute(
        "SELECT body FROM inbox WHERE agent_id=? AND delivered_at IS NULL", (successor,)))
    expected = ["Finished the parser", "the long build", "The plan is approved", "Which layout?"]
    assert [text for text in expected if text in mail] == expected


@pytest.mark.variant("After the source takes on a new goal and resumes, a second switch must move the new work")
def test_reclaimed_source_switches_new_goal(db, repo, world, monkeypatch):
    _session(db, repo)
    monkeypatch.setattr(agents, "_launch", launch)
    autopilot.set_goal(db, "root", "Original work", [("First milestone", None, None)])
    first = session_switch.switch(db, "root", "codex", NOW)
    assert session_switch.switch(db, "root", "codex", NOW) == first
    autopilot.set_goal(db, "root", "New work", [("New milestone", None, None)], replace=True)
    agents.resume(db, "root")
    following = session_switch.switch(db, "root", "antigravity", NOW)["root_id"]
    assert db.get_agent(following).provider == "antigravity"
    assert db.get_autopilot(following).goal == "New work"
    assert db.get_autopilot(first["root_id"]).goal == "Original work"


def test_successor_cannot_switch_during_transfer(db, repo, world, monkeypatch):
    _session(db, repo)
    db.add_agent(replace(db.get_agent("root"), id="worker", parent_id="root", mode="assign", status="processing"))
    monkeypatch.setattr(agents, "_launch", launch)
    transfer = sessions._hand_over_rows

    def while_transferring(db, old_id, new, dest, pages, *revision):
        if old_id == "root":
            with pytest.raises(agents.AgentError):
                session_switch.switch(db, new.id, "claude", NOW)
        return transfer(db, old_id, new, dest, pages, *revision)

    monkeypatch.setattr(sessions, "_hand_over_rows", while_transferring)
    result = session_switch.switch(db, "root", "codex", NOW)
    assert db.get_agent("worker").parent_id == result["root_id"]
    following = session_switch.switch(db, result["root_id"], "claude", NOW)
    assert db.get_agent("worker").parent_id == following["root_id"]


def test_branch_handover_moves_provider_pin(db, setup, monkeypatch):
    ws, _, task, _ = setup
    db.update_agent("boss", provider="codex")
    db.conn.execute("INSERT INTO session_provider_pins VALUES ('boss', 'codex')")
    db.update_agent("w1", provider="codex")
    db.add_agent(replace(db.get_agent("boss"), id="dest", workspace_id=ws.id))
    monkeypatch.setattr(agents, "send_message", lambda *args: None)
    successor = sessions.handover(db, "boss", ws, pause_old=False)
    agents.handle_hook(db, "w1", "stop", {})
    moved = db.get_agent(db.get_task(task.id).agent_id)
    assert (moved.provider, moved.parent_id) == ("codex", successor.id)
    assert session_switch.routing_pin(db, successor.id) == "codex"
    assert session_switch.routing_pin(db, "boss") is None
    with pytest.raises(agents.AgentError, match=successor.id):
        session_switch.switch(db, "boss", "claude", NOW)
    # A handover can leave its original chat running, with new workers of its own.
    fresh = replace(moved, id="fresh", parent_id="boss", status="starting")
    db.add_agent(fresh)
    session_switch.check_launch_owner(db, "boss", fresh)


def test_branch_handover_rechecks_destination_goal(db, setup, monkeypatch):
    dest, _, _, _ = setup
    source = db.get_agent("boss")
    db.add_agent(replace(source, id="dest", workspace_id=dest.id))
    db.add_agent(replace(db.get_agent("w1"), id="dest-worker", parent_id="dest"))
    autopilot.set_goal(db, source.id, "Source goal", [("Source milestone", None, None)])

    def goal_snapshot(root_id):
        return (db.get_autopilot(root_id), db.milestones(root_id),
                autopilot.session_goals_path(db, root_id).read_bytes())

    original = goal_snapshot(source.id)
    transfer = sessions._hand_over_rows
    destination = None

    def set_destination_goal(db, old_id, new, ws, pages, *revision):
        nonlocal destination
        assert new.id == "dest"
        autopilot.set_goal(db, new.id, "Destination goal", [("Destination milestone", None, None)])
        destination = goal_snapshot(new.id)
        return transfer(db, old_id, new, ws, pages, *revision)

    monkeypatch.setattr(sessions, "_hand_over_rows", set_destination_goal)
    monkeypatch.setattr(agents, "send_message", lambda *args: None)
    with pytest.raises(agents.AgentError):
        sessions.handover(db, source.id, dest, pause_old=False)
    assert goal_snapshot(source.id) == original
    assert goal_snapshot("dest") == destination
    assert (db.get_agent("w1").parent_id, db.get_agent("dest-worker").parent_id) == (source.id, "dest")


@pytest.mark.parametrize("failure, left", [
    pytest.param("unused_stop", "root", marks=pytest.mark.variant(
        "When the unused supervisor can't be stopped at once, the sweep must")),
    pytest.param("resumed", "both", marks=pytest.mark.variant(
        "A supervisor the person has resumed is theirs: the sweep must not stop it")),
    pytest.param("after_commit", "new", marks=pytest.mark.variant(
        "Once the work has moved, a later step's failure must not leave the old supervisor at it")),
    pytest.param("old_stop", "new", marks=pytest.mark.variant(
        "When the old supervisor can't be stopped at once, the sweep must")),
    pytest.param("own_turn", "both", marks=pytest.mark.variant(
        "A supervisor handing over its own session ends its turn itself: no sweep may stop it")),
])
def test_branch_handover_that_fails_partway_leaves_one_supervisor(db, repo, world, monkeypatch, failure, left):
    from brindle import workspaces

    _session(db, repo)
    db.add_agent(replace(db.get_agent("root"), id="worker", mode="assign", parent_id="root", tmux_window="@worker"))
    dest = workspaces.checkout_for(db, str(repo), branch="integration")
    monkeypatch.setattr(agents, "_launch", open_pane)
    monkeypatch.setattr(agents, "model_problem", lambda *args, **kwargs: None)
    monkeypatch.setattr("brindle.procs.stop", lambda *args, **kwargs: None)
    real = {name: getattr(agents, name) for name in ("kill", "pause")}
    refused = []

    def fail(*args, **kwargs):
        raise RuntimeError("interrupted")

    def refuse_once(name):
        def stop(*args, **kwargs):
            if not refused:
                refused.append(name)
                raise agents.AgentError("tmux didn't answer")
            return real[name](*args, **kwargs)
        monkeypatch.setattr(agents, name, stop)

    if failure in ("unused_stop", "resumed"):
        monkeypatch.setattr(sessions, "_hand_over_rows", fail)
    elif failure == "after_commit":
        monkeypatch.setattr(sessions, "_finish_goal_transfer", fail)
    if failure in ("unused_stop", "resumed", "old_stop"):
        refuse_once("pause" if failure == "old_stop" else "kill")

    def supervisors():
        return {a.id for a in db.list_agents() if a.parent_id is None and a.status not in ("paused", "done")}

    if failure in ("after_commit", "old_stop", "own_turn"):
        new = sessions.handover(db, "root", dest, pause_old=failure != "own_turn").id
        assert db.get_agent("worker").parent_id == new
    else:
        with pytest.raises((RuntimeError, agents.AgentError)):
            sessions.handover(db, "root", dest)
        assert db.get_agent("worker").parent_id == "root"
    if failure == "old_stop":
        db.set_status("root", "idle")       # its own Stop hook: it is still running
    elif failure == "resumed":
        [unused] = supervisors() - {"root"}
        agents.resume(db, unused)
    if failure in ("unused_stop", "resumed", "old_stop"):
        assert refused
    if failure != "after_commit":
        provider_switch.sweep(db, NOW + 1)
    assert len(supervisors()) == (2 if left == "both" else 1)
    assert left == "both" or ("root" in supervisors()) == (left == "root")


@pytest.mark.variant("The automatic quota sweep must not move a session pinned to the limited provider")
def test_automatic_quota_switch_respects_pin(db, repo, world, spawned):
    _session(db, repo)
    db.conn.execute("INSERT INTO session_provider_pins VALUES ('root', 'claude')")
    config.set_user("quota_switch", "auto")
    _order(repo, "claude", "codex")
    world["quotas"]["claude"] = _limited("claude", NOW + 3600)
    provider_switch.sweep(db, NOW)
    assert [a.id for a in db.list_agents()] == ["root"]


@pytest.fixture
def quota_move(db, repo, world, monkeypatch):
    """Accept a switch at Claude's confirmed limit, through the real spawn, transfer and pause."""
    _session(db, repo)
    config.set_user("quota_switch", "ask")
    monkeypatch.setattr(agents, "_launch", launch)
    monkeypatch.setattr(agents, "model_problem", lambda *args, **kwargs: None)
    world["quotas"]["claude"] = _limited("claude", NOW + 3600)
    _offer_row(db, "o1", "root", "switch", "claude", "codex", "open", limited_until=NOW + 3600)

    def move():
        return provider_switch.switch(db, "o1", NOW)

    move.stopped = []     # whose processes were really stopped, whatever the rows say
    monkeypatch.setattr("brindle.procs.stop", lambda ids, *args, **kwargs: move.stopped.extend(ids))
    return move


def _running(db):
    return [a.provider for a in db.list_agents() if a.parent_id is None and a.status not in ("paused", "done")]


@pytest.mark.parametrize("failure, left", [
    pytest.param("transfer", "claude", marks=pytest.mark.variant(
        "The new supervisor is already at work when the transfer is refused")),
    pytest.param("launch", "claude", marks=pytest.mark.variant(
        "A launch can fail after its pane opened, leaving a CLI that nothing owns")),
    pytest.param("stop", "claude", marks=pytest.mark.variant(
        "When the unused supervisor can't be stopped at once, a later sweep must")),
    pytest.param("after_commit", "codex", marks=pytest.mark.variant(
        "Once the work has moved, a later step's failure must not leave the old supervisor at it")),
    pytest.param("pause", "codex", marks=pytest.mark.variant(
        "When the old supervisor can't be stopped at once, a later sweep must")),
])
def test_quota_switch_that_fails_partway_leaves_one_supervisor(db, quota_move, monkeypatch, failure, left):
    real = {name: getattr(agents, name) for name in ("kill", "pause")}
    refused = []

    def fail(*args, **kwargs):
        raise RuntimeError("interrupted")

    def refuse_once(name):
        def stop(*args, **kwargs):
            if not refused:
                refused.append(name)
                raise agents.AgentError("tmux didn't answer")
            return real[name](*args, **kwargs)
        monkeypatch.setattr(agents, name, stop)

    def open_then_fail(db, agent, ws, **kwargs):
        launch(db, agent, ws)
        agent.tmux_window = "%new"
        db.update_agent(agent.id, tmux_window="%new")
        raise RuntimeError("the pane opened, then its setup failed")

    if failure == "launch":
        monkeypatch.setattr(agents, "_launch", open_then_fail)
    elif failure in ("transfer", "stop"):
        monkeypatch.setattr(sessions, "_hand_over_rows", fail)
    elif failure == "after_commit":
        monkeypatch.setattr(sessions, "_finish_goal_transfer", fail)
    if failure in ("stop", "pause"):
        refuse_once("kill" if failure == "stop" else "pause")

    if left == "claude":
        with pytest.raises((RuntimeError, agents.AgentError)):
            quota_move()
    else:
        assert quota_move().provider == "codex"
    if failure in ("stop", "pause"):
        assert refused and quota_move.stopped == []
        if failure == "pause":
            db.set_status("root", "idle")    # the old supervisor's own Stop hook: it is still running
        provider_switch.sweep(db, NOW + 1)
    assert _running(db) == [left]
    assert len(quota_move.stopped) == 1 and (quota_move.stopped == ["root"]) == (left == "codex")
    assert provider_switch.get(db, "o1").state == ("done" if left == "codex" else "failed")


@pytest.mark.variant("A session must not join a supervisor that another session's failing switch is about to stop")
def test_sessions_switching_together_do_not_share_an_unfinished_supervisor(db, quota_move, monkeypatch):
    db.add_agent(replace(db.get_agent("root"), id="second", tmux_window="@2"))
    db.add_autopilot("second")
    _offer_row(db, "o2", "second", "switch", "claude", "codex", "open", limited_until=NOW + 3600)
    monkeypatch.setattr(agents, "is_alive", lambda a, panes=None: a.status not in ("paused", "done"))
    monkeypatch.setattr(agents, "owns_pane", lambda *args: True)
    transfer, joined = sessions._hand_over_rows, []

    def second_switches_then_first_fails(db, old_id, *args):
        if old_id != "root":
            return transfer(db, old_id, *args)
        joined.append(provider_switch.switch(db, "o2", NOW).id)
        raise RuntimeError("interrupted")

    monkeypatch.setattr(sessions, "_hand_over_rows", second_switches_then_first_fails)
    with pytest.raises(RuntimeError):
        quota_move()
    assert sorted(a.id for a in db.list_agents() if a.status not in ("paused", "done")) == sorted(["root", *joined])
    assert provider_switch.get(db, "o2").state == "done"


@pytest.mark.variant("brindle can die between the launch and the transfer, or between the transfer and the pause")
@pytest.mark.parametrize("moved", [False, True])
def test_sweep_finishes_a_quota_switch_its_process_left(db, quota_move, monkeypatch, moved):
    class Died(BaseException):
        pass

    def die(*args, **kwargs):
        raise Died

    with monkeypatch.context() as m:
        # Nothing after the process's death runs, its own clean-up included.
        m.setattr(sessions, "_finish_goal_transfer" if moved else "_hand_over_rows", die)
        m.setattr(provider_switch, "settle", die, raising=False)
        with pytest.raises(Died):
            quota_move()
        if not moved:
            with db.tx() as c:
                c.execute("UPDATE provider_switches SET state='switching' WHERE id='o1'")
    provider_switch.sweep(db, NOW + 1)
    assert _running(db) == ["codex" if moved else "claude"]
    assert len(quota_move.stopped) == 1 and (quota_move.stopped == ["root"]) == moved


@pytest.mark.variant("The person can continue the old session while its stop is still owed: that is theirs to keep")
def test_sweep_leaves_a_source_the_person_resumed(db, quota_move, monkeypatch):
    with monkeypatch.context() as m:
        m.setattr(agents, "pause", lambda *a, **kw: (_ for _ in ()).throw(agents.AgentError("tmux didn't answer")))
        quota_move()
    db.update_agent("root", tmux_window="@resumed")     # as a resume records it
    db.set_status("root", "processing")
    provider_switch.sweep(db, NOW + 1)
    assert db.get_agent("root").status == "processing" and quota_move.stopped == []
    assert db.live_recipient("root") == "root"


@pytest.mark.variant("The person can continue the unused supervisor too, while its stop is still owed")
@pytest.mark.parametrize("resumed", [True, pytest.param(False, marks=pytest.mark.variant(
    "A daemon's restart must not bring back a supervisor that is only waiting to be stopped"))])
def test_unused_supervisor_is_stopped_unless_the_person_resumed_it(db, quota_move, monkeypatch, resumed):
    from brindle.daemon import lifecycle

    def refuse(*args, **kwargs):
        raise agents.AgentError("tmux didn't answer")

    monkeypatch.setattr(agents, "_launch", open_pane)
    with monkeypatch.context() as m:
        m.setattr(sessions, "_hand_over_rows", refuse)
        m.setattr(agents, "kill", refuse)
        with pytest.raises(agents.AgentError):
            quota_move()
    unused = provider_switch.get(db, "o1").new_root_id
    if resumed:
        db.update_agent(unused, tmux_window="@resumed")     # as a resume records it
    else:
        settled = []
        monkeypatch.setattr(agents, "resume", lambda *args, **kwargs: pytest.fail("brought back an unused supervisor"))
        lifecycle._resume_session(db, {"id": unused}, None, SimpleNamespace(settled=settled.append, launching=None), {})
        assert settled
    provider_switch.sweep(db, NOW + 1)
    assert (db.get_agent(unused) is not None) == resumed and quota_move.stopped == ([] if resumed else [unused])
    provider_switch.sweep(db, NOW + 2)      # and it stays theirs
    assert (db.get_agent(unused) is not None) == resumed


@pytest.mark.parametrize("fails", [pytest.param(False, marks=pytest.mark.variant(
    "Mail queued for the old supervisor mid-switch must reach the new one")), pytest.param(True, marks=pytest.mark.variant(
    "A failed switch leaves the old supervisor live, so its mail must stay with it and be deliverable"))])
def test_message_during_a_quota_switch_reaches_the_live_supervisor(db, quota_move, monkeypatch, fails):
    typed = []
    monkeypatch.setattr(agents, "is_alive", lambda a, panes=None: a.status not in ("paused", "done"))
    monkeypatch.setattr(agents, "reconcile", lambda *args: None)
    monkeypatch.setattr(agents, "flush", lambda db, agent_id: not db.queue_held(agent_id) and typed.append(agent_id))

    def send(text):
        agents.send_message(db, "root", text, person=True)

    transfer = sessions._hand_over_rows

    def while_launching(db, agent, ws, **kwargs):
        launch(db, agent, ws)
        send("Use the new port")
        # The old supervisor's own read must not take it either: it is about to stop.
        assert db.read_held("root") == []

    def commit(*args):
        if fails:
            raise RuntimeError("interrupted")
        moved = transfer(*args)
        send("And keep the old one open")       # between the commit and the old one's stop
        return moved

    monkeypatch.setattr(agents, "_launch", while_launching)
    monkeypatch.setattr(sessions, "_hand_over_rows", commit)
    if fails:
        with pytest.raises(RuntimeError):
            quota_move()
        live = "root"
    else:
        live = quota_move().id
        assert db.get_agent("root").status == "paused"
        send("Then ship it")
    waiting = [row["body"] for row in db.conn.execute(
        "SELECT body FROM inbox WHERE agent_id=? AND delivered_at IS NULL ORDER BY id", (live,))]
    said = ["Use the new port"] + ([] if fails else ["And keep the old one open", "Then ship it"])
    assert [text for text in said if any(text in body for body in waiting)] == said
    assert ("root" in typed) == fails and not db.queue_held(live)


@pytest.mark.variant("A message being sent as the switch commits reads as delivered, so the switch leaves it behind")
def test_message_whose_send_fails_after_a_quota_switch_goes_to_the_new_supervisor(db, quota_move, monkeypatch):
    root = db.get_agent("root")
    monkeypatch.setattr(agents, "is_alive", lambda a, panes=None: a.status not in ("paused", "done"))
    monkeypatch.setattr(agents, "reconcile", lambda *args: None)
    told = []
    monkeypatch.setattr(agents, "flush", lambda db, agent_id: told.append(agent_id))
    # Taken by a waiter, by one that then dies, by a pane delivery, and as an older handoff sent again.
    for text in ("From a waiter", "From a dead waiter", "Typed in"):
        db.enqueue("root", text, None)
    waiter = db.pop_pending("root")
    dead = db.pop_pending("root", waiter_pid=1)
    typed = db.pop_pending("root")
    handoff = db.get_message("root", db.enqueue_held("root", "The older handoff", None))
    resent = db.get_message("root", db.enqueue("root", "The older handoff, again", None))
    db.conn.execute("UPDATE inbox SET delivered_at=? WHERE id=?", (resent.created_at, handoff.id))

    def moved_meanwhile(db, agent, text, who):
        told.append(quota_move().id)
        return False

    monkeypatch.setattr("brindle.inbox.usable", lambda agent: True)
    monkeypatch.setattr(agents, "_send_to_inbox", moved_meanwhile)
    report = agents._message_text(db, root, "The parser is finished. " * 40, None, condensed=True)
    sent = db.enqueue("root", report, None)
    agents._hand_over(db, root, sent, report, None)
    successor = provider_switch.get(db, "o1").new_root_id
    db.release_pending(waiter.id, "root")
    [claim] = db.waiter_claims("root")
    assert db.reclaim_waiter_claim(claim["agent_id"], claim["kind"], claim["value"])
    db.requeue_claimed(typed.id, "root", (NOW, None))
    db.withdraw_resent(resent, handoff)

    waiting = {row["id"] for row in db.conn.execute(
        "SELECT id FROM inbox WHERE agent_id=? AND delivered_at IS NULL", (successor,))}
    assert {sent, waiter.id, dead.id, typed.id, handoff.id} <= waiting
    assert told[-1] == successor      # and is offered it at once
    full_text = int(report.rpartition("message_id=")[2].rstrip(")"))
    assert db.get_message(successor, full_text) is not None


@pytest.mark.variant("A teammate's message waits for its chat locks before it is queued, and the session can move meanwhile")
@pytest.mark.parametrize("refused", [False, pytest.param(True, marks=pytest.mark.variant(
    "A teammate's message the chat refuses leaves no copy with either supervisor"))])
def test_teammates_message_sent_as_a_quota_switch_commits_is_receipted_once(db, quota_move, monkeypatch, refused):
    monkeypatch.setattr(agents, "is_alive", lambda a, panes=None: a.status not in ("paused", "done"))
    monkeypatch.setattr(agents, "reconcile", lambda *args: None)
    offered = []
    monkeypatch.setattr(agents, "flush", lambda db, agent_id: offered.append(agent_id))
    receipts = []

    def receipt(state):
        receipts.append((state, db.conn.in_transaction))

    @contextmanager
    def dispatch():
        quota_move()        # done while this send waited for the locks
        if refused:
            raise agents.AgentError("the teammate left the channel")
        with db.tx():
            yield

    def send():
        return agents.send_message(db, "root", "The staging port moved to 8443. " * 40, sender_id="remote:person:maya",
                                   receipt=receipt, dispatch=dispatch)

    if refused:
        with pytest.raises(agents.AgentError):
            send()
    else:
        send()
    successor = provider_switch.get(db, "o1").new_root_id
    rows = db.conn.execute("SELECT id, agent_id, body, delivered_at FROM inbox WHERE sender_id='remote:person:maya'").fetchall()
    if refused:
        assert (rows, receipts) == ([], [])
        return
    assert receipts == [("sent", True)]
    assert {row["agent_id"] for row in rows} == {successor}
    assert offered[-1] == successor and "root" not in offered
    [notice] = [row for row in rows if row["delivered_at"] is None]
    [full] = [row for row in rows if row["delivered_at"] is not None]
    assert f"message_id={full['id']}" in notice["body"]


@pytest.mark.parametrize("outcome", [
    pytest.param("moves", marks=pytest.mark.variant(
        "The app's message box has a queue of its own, which must follow the session")),
    pytest.param("fails", marks=pytest.mark.variant(
        "A chat queued for an idle supervisor has no turn's end to release it when the switch fails")),
    pytest.param("joins", marks=pytest.mark.variant(
        "A live supervisor that takes the session over may be idle, where a new message is typed at once")),
])
def test_chat_during_a_quota_switch_reaches_the_live_supervisor(db, quota_move, monkeypatch, outcome):
    typed = []
    monkeypatch.setattr(tmux, "paste", lambda target, text, **kwargs: typed.append((target, text)))
    monkeypatch.setattr(tmux, "send_keys", lambda target, *keys, **kwargs: typed.append((target, keys)))
    monkeypatch.setattr(tmux, "pane_input", lambda *args, **kwargs: None)
    picture = {"name": "Screenshot.png", "data_base64": base64.b64encode(b"\x89PNG\r\n\x1a\npixels").decode()}

    def say(text, *attachments):
        reply = routes_actions.chat_send(db, {"id": "root"}, {"text": text, "attachments": list(attachments)})
        assert reply["status"] == "queued"
        return reply["message_id"]

    db.set_status("root", "processing")
    say("Look at this", picture)
    db.set_status("root", "idle")
    if outcome == "joins":
        db.add_agent(replace(db.get_agent("root"), id="live", provider="codex", tmux_window="@live"))
        monkeypatch.setattr(sessions, "_live_supervisor", lambda *args: db.get_agent("live"))
        monkeypatch.setattr(agents, "send_message", lambda *args, **kwargs: None)
    transfer, release = sessions._hand_over_rows, provider_switch.release_held

    def while_launching(db, agent, ws, **kwargs):
        open_pane(db, agent, ws)
        with pytest.raises(ServiceError):       # Esc would stop the turn of a supervisor about to go
            chat.send_now(db, "root", chat.queue_snapshot(db, "root")[0].id)

    def commit(*args):
        say("Use the new port")
        assert typed == []
        if outcome == "fails":
            raise RuntimeError("interrupted")
        moved = transfer(*args)
        say("Then ship it")
        return moved

    def after_failing(*args):       # the old supervisor is at work again, and idle
        if outcome == "fails":
            say("Then ship it")
        return release(*args)

    monkeypatch.setattr(agents, "_launch", while_launching)
    monkeypatch.setattr(sessions, "_hand_over_rows", commit)
    monkeypatch.setattr(provider_switch, "release_held", after_failing)
    if outcome == "fails":
        with pytest.raises(RuntimeError):
            quota_move()
        live = "root"
    else:
        live = quota_move().id
        assert chat.queue_snapshot(db, "root") == []
    items = json.loads(db.mark(live, "chat-queue"))
    if outcome == "moves":      # at work on its first turn
        assert typed == [] and items.pop(0)["attachments"] == [picture]
    else:
        [(pane, text)] = typed      # the oldest, once
        assert pane == db.get_agent(live).tmux_window and text.startswith("Look at this") and "Screenshot" in text
    assert [item["text"] for item in items] == ["Use the new port", "Then ship it"]


@pytest.mark.parametrize("ends", [pytest.param("failed", marks=pytest.mark.variant(
    "A switch that ended before it launched anything has no supervisor to stop, only a queue to release")),
    pytest.param("dismissed", marks=pytest.mark.variant("The person can answer the failed card before the sweep runs")),
    pytest.param("withdrawn", marks=pytest.mark.variant("An offer whose limit has gone holds the queue while it is read"))])
def test_sweep_releases_chat_a_dead_process_left_held(db, quota_move, world, monkeypatch, ends):
    class Died(BaseException):
        pass

    def die(*args):
        raise Died

    def read_source(*args, **kwargs):
        reply = routes_actions.chat_send(db, {"id": "root"}, {"text": "Use the new port", "attachments": []})
        assert reply["status"] == "queued"
        return source(*args, **kwargs)

    source, typed = provider_switch.switch_source, []
    monkeypatch.setattr(tmux, "paste", lambda target, text, **kwargs: typed.append((target, text)))
    monkeypatch.setattr(tmux, "send_keys", lambda *args, **kwargs: None)
    monkeypatch.setattr(tmux, "pane_input", lambda *args, **kwargs: None)
    db.set_status("root", "idle")
    if ends == "withdrawn":
        world["quotas"].clear()
    else:
        world["installed"] = {"claude"}
    with monkeypatch.context() as m:
        m.setattr(provider_switch, "switch_source", read_source)
        m.setattr(provider_switch, "release_held", die)
        with pytest.raises(Died):
            quota_move()
    if ends == "dismissed":
        provider_switch.dismiss(db, "o1", NOW)
    assert provider_switch.get(db, "o1").state == ends and typed == []
    provider_switch.sweep(db, NOW + 1)
    provider_switch.sweep(db, NOW + 2)
    assert [(pane, text.strip()) for pane, text in typed] == [(db.get_agent("root").tmux_window, "Use the new port")]


@pytest.mark.variant("A message part way into the old supervisor's pane must not also move to the new one")
@pytest.mark.parametrize("switch", ["quota", pytest.param("manual", marks=pytest.mark.variant(
    "The manual switch claims the session for itself"))])
def test_a_switch_waits_for_the_chat_message_being_typed(db, quota_move, monkeypatch, switch):
    monkeypatch.setattr(agents, "is_alive", lambda *args: True)
    monkeypatch.setattr(agents, "owns_pane", lambda *args: True)
    monkeypatch.setattr(tmux, "pane_input", lambda *args, **kwargs: None)
    db.update_agent("root", tmux_window="@1")
    db.set_status("root", "processing")
    for text in ("Look at this", "Then ship it"):
        routes_actions.chat_send(db, {"id": "root"}, {"text": text})
    db.set_status("root", "idle")
    typed, still_queued, switches = [], [], []
    typist, waits_or_went_on, lock = threading.current_thread(), threading.Event(), agents.delivery_lock

    def claimed(*args, **kwargs):
        still_queued.append([item.text for item in chat.queue_snapshot(db, "root")])
        waits_or_went_on.set()
        raise agents.AgentError("interrupted")

    def move():     # as another process would, on its own connection
        if switch == "quota":
            provider_switch.switch(DB(db.path), "o1", NOW)
        else:
            session_switch.switch(DB(db.path), "root", "codex", NOW)

    def delivery_lock(agent_id):
        if threading.current_thread() is not typist:
            waits_or_went_on.set()
        return lock(agent_id)

    def paste(target, text, **kwargs):
        typed.append(text)
        if len(typed) == 1:
            switches.append(other.submit(move))
            switches[0].add_done_callback(lambda _: waits_or_went_on.set())
            waits_or_went_on.wait()

    monkeypatch.setattr(agents, "_launch", claimed)
    monkeypatch.setattr(session_switch, "_pause_tree", claimed)
    monkeypatch.setattr(agents, "delivery_lock", delivery_lock)
    monkeypatch.setattr(tmux, "paste", paste)
    with ThreadPoolExecutor(1) as other:
        chat.on_turn_end(db, "root", "turn-1")
        with pytest.raises(agents.AgentError, match="interrupted"):
            switches[0].result()
    assert still_queued == [["Then ship it"]] and typed == ["Look at this"]


@pytest.mark.variant("A manual switch claims the session before it pauses it, and may die in between")
def test_chat_waits_for_a_manual_claim_only_while_its_switch_runs(db, repo, world, monkeypatch):
    _session(db, repo)
    db.update_agent("root", tmux_window="@1")
    db.set_status("root", "idle")
    typed = []
    monkeypatch.setattr(agents, "is_alive", lambda *args: True)
    monkeypatch.setattr(agents, "owns_pane", lambda *args: True)
    monkeypatch.setattr(tmux, "paste", lambda target, text, **kwargs: typed.append(text))
    monkeypatch.setattr(tmux, "send_keys", lambda *args, **kwargs: None)
    monkeypatch.setattr(tmux, "pane_input", lambda *args, **kwargs: None)

    def say(text):
        return routes_actions.chat_send(db, {"id": "root"}, {"text": text})["status"]

    def interrupted(*args):
        with ThreadPoolExecutor(1) as person:
            assert person.submit(say, "Use the new port").result() == "queued"
        assert typed == []
        raise agents.AgentError("Could not confirm pause")

    monkeypatch.setattr(session_switch, "_pause_tree", interrupted)
    with pytest.raises(agents.AgentError):
        session_switch.switch(db, "root", "codex", NOW)
    assert typed == ["Use the new port"] and chat.queue_snapshot(db, "root") == []
    db.conn.execute("INSERT OR REPLACE INTO session_switches (root_id, to_provider, state, created_at) "
                    "VALUES ('root', 'codex', 'switching', ?)", (NOW,))     # its process died here
    db.set_status("root", "idle")
    assert say("Then ship it") == "delivered"


@pytest.mark.variant("What the person agreed to be shown is spent once, by the supervisor that reads the request")
@pytest.mark.parametrize("asked", ["offer", pytest.param("typed", marks=pytest.mark.variant(
    "The session can move between finding whom a message is for and noting what it asks for"))])
def test_consent_given_during_a_quota_switch_moves_with_its_request(db, quota_move, monkeypatch, asked):
    from brindle import session_sync, visual_offers

    monkeypatch.setenv("BRINDLE_VISUALS", "1")
    config.set_user("visuals", "on")
    monkeypatch.setattr(agents, "flush", lambda *args: False)
    monkeypatch.setattr(agents, "is_alive", lambda a, panes=None: a.status not in ("paused", "done"))
    monkeypatch.setattr(agents, "reconcile", lambda *args: None)
    if asked == "offer":
        offer = visual_offers.offer(db, db.get_agent("root"), "Which layout?", "layout")["id"]

        def while_launching(db, agent, ws, **kwargs):
            launch(db, agent, ws)
            visual_offers.resolve(db, "root", offer, True)

        monkeypatch.setattr(agents, "_launch", while_launching)
        quota_move()
    else:
        monkeypatch.setattr(session_sync, "on_session_use", lambda db, agent_id: agent_id == "root" and quota_move())
        agents.send_message(db, "root", "Show me a diagram of the layout", person=True)
    live = provider_switch.get(db, "o1").new_root_id
    assert any("layout" in row["body"] for row in db.conn.execute(
        "SELECT body FROM inbox WHERE agent_id=? AND delivered_at IS NULL", (live,)))
    with db.tx() as c:
        visual_offers.consume(c, live)
        for spent in (live, "root"):
            with pytest.raises(ServiceError):
                visual_offers.consume(c, spent)


@pytest.mark.parametrize("order", [
    "switch_staged",
    pytest.param("switch_commits", marks=pytest.mark.variant("A branch transfer already past admission rechecks at commit")),
    pytest.param("branch_commits", marks=pytest.mark.variant("The branch can commit before the manual source claim")),
    pytest.param("destination_switching", marks=pytest.mark.variant("An unpinned branch targets a supervisor switching itself")),
])
def test_only_claimed_successor_takes_source(db, repo, world, monkeypatch, order):
    from brindle import workspaces

    _session(db, repo)
    old = db.get_agent("root")
    dest = workspaces.checkout_for(db, str(repo), branch="integration")
    db.add_agent(replace(old, id="dest", workspace_id=dest.id))
    db.add_autopilot("dest")
    db.add_agent(replace(old, id="worker", parent_id=old.id, mode="assign", status="processing"))
    autopilot.set_goal(db, old.id, "Finish work", [("Verify", None, None)])
    monkeypatch.setattr(agents, "is_alive", lambda agent, panes=None: agent.id == "dest")
    monkeypatch.setattr(agents, "owns_pane", lambda *args: True)
    monkeypatch.setattr(agents, "_launch", launch)
    monkeypatch.setattr(agents, "send_message", lambda *args: None)
    transfer = sessions._hand_over_rows

    def branch():
        sessions.handover(db, old.id, dest, pause_old=False)

    def switch():
        root_id = "dest" if order == "destination_switching" else old.id
        return session_switch.switch(db, root_id, "codex", NOW)

    def interleave(db, old_id, new, ws, pages, *revision):
        if order == "destination_switching" and new.id == "dest":
            def claimed(*args):
                with pytest.raises(agents.AgentError):
                    transfer(db, old_id, new, ws, pages, *revision)
                return transfer(*args)

            monkeypatch.setattr(sessions, "_hand_over_rows", claimed)
            switch()
        elif order == "switch_commits" and new.id == "dest":
            switch()
        elif order in ("switch_staged", "destination_switching") and new.id != "dest":
            with pytest.raises(agents.AgentError):
                branch()
        return transfer(db, old_id, new, ws, pages, *revision)

    monkeypatch.setattr(sessions, "_hand_over_rows", interleave)
    if order == "branch_commits":
        branch()
        with pytest.raises(agents.AgentError):
            switch()
        assert db.get_agent("worker").parent_id == "dest" and db.get_autopilot("dest").state == "running"
        autopilot.set_goal(db, old.id, "New work", [("New milestone", None, None)], replace=True)
        following = switch()["root_id"]
        assert db.get_autopilot(following).goal == "New work"
        assert db.get_autopilot("dest").goal == "Finish work"
        return
    if order in ("switch_commits", "destination_switching"):
        with pytest.raises(agents.AgentError):
            branch()
        if order == "destination_switching":
            assert db.get_agent("worker").parent_id == old.id
            assert db.get_autopilot(old.id).goal == "Finish work"
            return
    else:
        following = switch()["root_id"]
    successor = db.get_agent(db.get_agent("worker").parent_id)
    assert successor.provider == "codex" and db.get_autopilot(successor.id).state == "running"
    assert db.get_autopilot("dest").goal is None


def test_small_fix_merge_after_provider_switch(db, setup, monkeypatch):
    from brindle import tasks
    from test_handover import REAL_SPAWN

    ws, _, task, _ = setup
    monkeypatch.setattr(agents, "spawn", REAL_SPAWN)
    monkeypatch.setattr(agents, "_launch", launch)
    autopilot.set_goal(db, "boss", "Finish work", [("Verify", None, None)])
    title = db.add_small_fix("boss", "Fix parser")
    db.set_task_milestone(task.id, title)
    following = session_switch.switch(db, "boss", "codex", NOW)["root_id"]
    tasks.on_merged(db, ws)
    assert {m.title: m.status for m in db.milestones(following)} == {"Verify": "pending", title: "passed"}


def test_quota_inbox_preserves_pinned_pending_move(db, repo, world, monkeypatch):
    _session(db, repo)
    old = db.get_agent("root")
    db.add_agent(replace(old, id="worker", parent_id=old.id, mode="assign", status="processing"))
    monkeypatch.setattr(agents, "_launch", launch)
    pinned = session_switch.switch(db, old.id, "codex", NOW)["root_id"]
    _session(db, repo, "codex", "other")
    until = NOW + 3600
    world["quotas"]["codex"] = _limited("codex", until)
    other = provider_switch.maybe_offer(db, "other", NOW)
    _offer_row(db, "stale", pinned, "switch", "codex", other.to_provider, "open", limited_until=until)
    provider_switch.check_cards(db, NOW)
    code, _ = _send("POST", "/v1/sessions/other/provider-switch", {"offer": other.id, "accept": True})
    assert code == 200
    code, _ = _send("POST", f"/v1/sessions/{pinned}/provider-switch", {"offer": "stale", "accept": True})
    assert 400 <= code < 500
    worker = db.get_agent("worker")
    assert worker.parent_id == pinned and worker.provider == "codex"
    assert provider_switch.maybe_offer(db, pinned, NOW) is None


@pytest.mark.parametrize("resume", [False, pytest.param(True, marks=pytest.mark.variant(
    "A concurrent resume of newly claimed work must survive cleanup after the recorded pane exits"))])
def test_replay_closes_owned_pane_after_pause_recorded(db, repo, world, monkeypatch, resume):
    from brindle import procs, tmux

    _session(db, repo)
    panes = tmux.PaneSnapshot()
    panes["@1"] = True
    panes.tags["@1"] = {agents.AGENT_TAG: "root"}
    monkeypatch.setattr(tmux, "list_panes", lambda: panes)
    monkeypatch.setattr(tmux, "kill_window", panes.pop)
    monkeypatch.setattr(procs, "stop", lambda *args, **kwargs: None)
    monkeypatch.setattr(agents, "_sessions_in_use", lambda closing: closing.sessions)
    monkeypatch.setattr(agents, "_launch", lambda *args, **kwargs: None)
    old = db.get_agent("root")
    db.add_agent(replace(old, id="next", provider="codex", tmux_window=""))
    db.set_mark(old.id, sessions.TRANSFERRED_TO, "next")
    with db.tx() as c:
        c.execute("INSERT INTO session_switches(root_id,to_provider,new_root_id,state,created_at,pending_pause) "
                  "VALUES ('root','codex','next','done',?,?)",
                  (NOW, session_switch._pause_identity(old, db.get_workspace(old.workspace_id))))
    with monkeypatch.context() as m:
        def interrupt(step):
            if step.startswith(interrupt_at):
                raise SystemExit

        m.setattr(agents, "_exit_step", interrupt)
        interrupt_at = "pause.owners"
        with pytest.raises(SystemExit):
            session_switch.switch(db, "root", "codex", NOW)
        assert db.get_agent("root").status == "running" and panes["@1"]
        interrupt_at = "pause.recorded"
        with pytest.raises(SystemExit):
            session_switch.switch(db, "root", "codex", NOW)
    assert db.get_agent("root").status == "paused" and panes["@1"]
    if resume:
        panes.clear()
        panes.tags.clear()
        _resume_during_cleanup(db, panes, monkeypatch)
        return
    panes.tags["@1"] = {agents.AGENT_TAG: "another-session"}
    with pytest.raises(agents.AgentError):
        session_switch.switch(db, "root", "codex", NOW)
    assert panes["@1"]
    panes.tags["@1"] = {agents.AGENT_TAG: "root"}
    session_switch.switch(db, "root", "codex", NOW)
    assert "@1" not in panes


def _resume_during_cleanup(db, panes, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from brindle import procs, tmux
    from brindle.db import DB

    progressed = Event()
    start = Event()
    monkeypatch.setattr(tmux, "agent_panes", lambda: [])

    def launch(connection, agent, ws, **kwargs):
        connection.update_agent(agent.id, tmux_window="@new", status="running")
        panes["@new"] = True
        progressed.set()

    def resume():
        connection = DB(db.path)
        try:
            assert start.wait(5)
            try:
                with agents.resume_lock("root", wait=False):
                    pass
            except BlockingIOError:
                progressed.set()
            autopilot.set_goal(connection, "root", "New work", [("New milestone", None, None)], replace=True)
            return agents.resume(connection, "root")
        finally:
            progressed.set()
            connection.conn.close()

    def stop(agent_ids):
        start.set()
        # The real lock either held the resume back or allowed its pane to launch.
        assert progressed.wait(5)
        if "root" in agent_ids:
            panes.pop("@new", None)

    monkeypatch.setattr(agents, "_launch", launch)
    monkeypatch.setattr(procs, "stop", stop)
    with ThreadPoolExecutor(max_workers=1) as pool:
        resumed = pool.submit(resume)
        session_switch.switch(db, "root", "codex", NOW)
        assert [a.id for a in resumed.result()] == ["root"]
    assert "@new" in panes and db.get_agent("root").status == "running"


@pytest.mark.parametrize("departure", [
    pytest.param("pause", marks=pytest.mark.variant("A staged successor can leave paused before the queue transfer")),
    pytest.param("quota", marks=pytest.mark.variant("An unpinned handover destination can complete a quota switch first")),
])
def test_rejected_transfer_preserves_goal_and_worker(db, repo, world, monkeypatch, departure):
    from brindle import workspaces

    _session(db, repo)
    root = db.get_agent("root")
    db.add_agent(replace(root, id="worker", parent_id=root.id, mode="assign", status="processing"))
    autopilot.set_goal(db, root.id, "Ship the change", [("Verify", None, None)])
    original = db.get_autopilot(root.id)
    goal_file = autopilot.session_goals_path(db, root.id)
    contents = goal_file.read_bytes()
    monkeypatch.setattr(agents, "_launch", launch)
    if departure == "quota":
        config.set_user("quota_switch", "auto")
        _order(repo, "claude", "codex")
        dest = workspaces.checkout_for(db, str(repo), branch="integration")
        db.add_agent(replace(root, id="dest", workspace_id=dest.id))
        db.conn.execute("INSERT INTO session_provider_pins VALUES ('root', 'claude')")
        monkeypatch.setattr(agents, "is_alive", lambda agent, panes=None: agent.id == "dest")
        monkeypatch.setattr(agents, "owns_pane", lambda *args: True)
        world["quotas"]["claude"] = _limited("claude", NOW + 3600)
        offer = provider_switch.maybe_offer(db, "dest", NOW)
    transfer = sessions._hand_over_rows

    def depart(db, old_id, new, ws, pages, *revision):
        if old_id == root.id:
            if departure == "pause":
                db.set_status(new.id, "processing")
            else:
                provider_switch.switch(db, offer.id, NOW, automatic=True)
        return transfer(db, old_id, new, ws, pages, *revision)

    monkeypatch.setattr(sessions, "_hand_over_rows", depart)
    with pytest.raises(agents.AgentError):
        if departure == "pause":
            session_switch.switch(db, root.id, "codex", NOW)
        else:
            sessions.handover(db, root.id, dest)
    assert db.get_autopilot(root.id) == original and goal_file.read_bytes() == contents
    assert db.get_agent("worker").parent_id == root.id
    assert any(a.status == "paused" for a in db.list_agents())
    assert all(db.get_autopilot(a.id).goal is None for a in db.list_agents()
               if a.parent_id is None and a.id != root.id)
    if departure == "quota":
        switched = provider_switch.get(db, offer.id)
        assert switched.state == "done" and db.get_agent(switched.new_root_id).provider != root.provider
        assert session_switch.routing_pin(db, "worker") == "claude"


@pytest.mark.variant("A worker resolving conflicts still has its earlier successful report")
def test_reported_conflict_resolver_moves(db, setup, monkeypatch):
    _, _, task, _ = setup
    db.update_agent("w1", result="Initial work finished", pipeline="resolving")
    monkeypatch.setattr(agents, "_launch", launch)
    assert move_paused_workers(db)["workers_moved"] == 1
    successor = db.get_agent(db.get_task(task.id).agent_id)
    assert (successor.provider, successor.pipeline) == ("codex", "resolving")


@pytest.mark.variant("Workers on different providers need different preview counts")
def test_preview_counts_workers_for_each_target(db, repo, world, monkeypatch):
    from brindle import quota

    _session(db, repo)
    worker = replace(db.get_agent("root"), id="worker", parent_id="root", mode="assign", status="processing")
    db.add_agent(worker)
    db.add_agent(replace(worker, id="already-there", provider="codex"))
    status, preview = _send("GET", "/v1/sessions/root/switch-provider")
    assert status == 200
    counts = {t["provider"]: t["workers"] for t in preview["targets"]}
    assert (counts["codex"], counts["antigravity"]) == (1, 2)
    monkeypatch.setenv("CODEX_MODEL", "gpt-5")
    world["quotas"]["codex"] = quota.Quota("codex", [quota.Window(100, None, name="GPT")])
    choices = session_switch.targets(db, "root", NOW)
    assert not next(t for t in choices if t["provider"] == "codex")["available"]
    with pytest.raises(agents.AgentError):
        session_switch.switch(db, "root", "codex", NOW)
    assert db.get_agent("root").status == "running"


@pytest.mark.variant("A previous session pin can hide the locked reviewer's primary model on the next switch")
def test_second_switch_routes_active_reviewer_on_destination(db, repo, world, monkeypatch):
    _session(db, repo)
    db.conn.execute("INSERT INTO session_provider_pins VALUES ('root', 'claude')")
    reviewer = replace(db.get_agent("root"), id="review", profile="review.claude-sonnet.high",
                       parent_id="root", mode="review", agent="reviewer", status="processing")
    db.add_agent(reviewer)
    cfg = config.RepoConfig(reviewer="review.gpt", reviewer_fallbacks=[reviewer.profile],
                            routing_rules=False, routing_locked={"reviewer": True})
    monkeypatch.setattr(config, "load_repo_config", lambda *args, **kwargs: cfg)
    monkeypatch.setattr(agents, "_launch", launch)
    result = session_switch.switch(db, "root", "codex", NOW)
    moved = db.get_agent(reviewer.id)
    assert (moved.parent_id, moved.provider, moved.profile) == (result["root_id"], "codex", "review.gpt")


@pytest.mark.parametrize("how", [
    pytest.param("switched", marks=pytest.mark.variant("The person made the session private")),
    pytest.param("older", marks=pytest.mark.variant("It started before chat came on; its successor starts after")),
    pytest.param("shared", marks=pytest.mark.variant("A session that may be shown stays shown")),
    pytest.param("during", marks=pytest.mark.variant("Made private while its successor starts")),
    pytest.param("after", marks=pytest.mark.variant("The old session is made private once its work has moved")),
    pytest.param("refused", marks=pytest.mark.variant("Made private as the work moves: the move is refused, and its supervisor can't be stopped at once")),
])
def test_a_private_session_stays_out_of_team_chat_after_a_switch(db, quota_move, monkeypatch, how):
    from brindle import chat_cache
    from brindle.pro import session_log

    conv = "c" * 32
    chat_cache.save_bootstrap(db, "org_1", {"me": {"sub": "usr_me"}, "conversations": [
        {"conv": conv, "type": "channel", "links": ["github.com/acme/search"]}]})
    monkeypatch.setattr(chat_cache, "repo_address", lambda repo: "github.com/acme/search")
    db.conn.execute("UPDATE agents SET created_at=? WHERE id='root'", (NOW - 100,))
    chat_cache.set_person(db, "org_1", "on_since", NOW - (50 if how == "older" else 200))
    if how == "switched":
        session_log.set_private(db, "root", True)
    offered = []

    def launching(db, agent, ws, **kwargs):     # its supervisor runs before the work has moved
        offered.append(session_log._context(db, "org_1", agent.id, {}))
        launch(db, agent, ws)
        if how == "during":
            session_log.set_private(db, "root", True)

    monkeypatch.setattr(agents, "_launch", launching)
    if how == "refused":
        move_rows = sessions._hand_over_rows

        def moving(*args, **kwargs):
            session_log.set_private(db, "root", True)
            return move_rows(*args, **kwargs)

        def kill(*args, **kwargs):
            raise agents.AgentError("tmux didn't answer")

        monkeypatch.setattr(sessions, "_hand_over_rows", moving)
        monkeypatch.setattr(agents, "kill", kill)       # left for a later sweep, it still runs
        with pytest.raises(agents.AgentError):
            quota_move()
        new = next(a for a in db.list_agents() if a.id != "root")
    else:
        new = quota_move()
    if how == "after":
        session_log.set_private(db, "root", True)
    offered.append(session_log._context(db, "org_1", new.id, {}))
    assert offered == [conv if how in ("shared", "during", "after", "refused") else None, conv if how == "shared" else None]


@pytest.mark.variant("Work that moves on again during the switch left its second session public")
def test_private_follows_work_that_moves_again_meanwhile(db, quota_move, monkeypatch):
    from brindle.pro import session_log

    first = quota_move()
    db.add_agent(replace(first, id="second", tmux_window="@second"))
    switch = session_log._set_private

    def switching(db, root_id, *args):
        if root_id == first.id:     # moved on, still public, just before its own switch
            db.set_mark(first.id, sessions.TRANSFERRED_TO, "second")
        return switch(db, root_id, *args)

    monkeypatch.setattr(session_log, "_set_private", switching)
    session_log.set_private(db, "root", True)
    assert session_log.private_here(db, "second")


def _accepted_request(db, root_id):
    from brindle.pro import session_log

    session_log.record_request(db, root_id, "req_1", "c" * 32, "org_1", "restricted", 4, "usr_me", "agent")


@pytest.mark.parametrize("marked", [pytest.param(True, marks=pytest.mark.variant(
    "The request's mark alone keeps it, with no limits set")), pytest.param(False, marks=pytest.mark.variant(
    "It launches with its limits set, before the request's mark is written"))])
def test_a_session_from_an_accepted_request_stays_with_its_supervisor(db, repo, quota_move, monkeypatch, marked):
    """Its permission limits and the owner's Stop are held by the session that accepted it."""
    from brindle import permissions
    from brindle.service import sessions as service

    if marked:
        _accepted_request(db, "root")
    else:
        permissions.set_session_preset("root", permissions.RESTRICTED)
    ws = db.get_workspace(db.get_agent("root").workspace_id)
    monkeypatch.setattr(service, "session_root", lambda *args: "root")
    checkouts = db.conn.execute("SELECT COUNT(*) FROM workspaces").fetchone()[0]
    for move in (quota_move, lambda: session_switch.switch(db, "root", "codex", NOW),
                 lambda: session_switch.targets(db, "root", NOW), lambda: sessions.handover(db, "root", ws),
                 lambda: service.handover(db, str(repo), "feature-x")):
        with pytest.raises(agents.AgentError):
            move()
    assert [a.id for a in db.list_agents()] == ["root"] and _running(db) == ["claude"]
    assert db.conn.execute("SELECT COUNT(*) FROM workspaces").fetchone()[0] == checkouts       # refused before a checkout was made for it
    db.conn.execute("DELETE FROM provider_switches")
    assert provider_switch.maybe_offer(db, "root", NOW) is None      # and none is offered: it waits
    assert db.conn.execute("SELECT 1 FROM events WHERE kind='provider_switch.waiting' AND root_id='root'").fetchone()


def test_a_session_from_an_accepted_request_takes_no_other_sessions_work(db, quota_move, monkeypatch):
    db.add_agent(replace(db.get_agent("root"), id="request", provider="codex", tmux_window="@request"))
    _accepted_request(db, "request")
    monkeypatch.setattr(agents, "is_alive", lambda a, panes=None: a.status not in ("paused", "done"))
    monkeypatch.setattr(agents, "owns_pane", lambda *a: True)
    assert quota_move().id not in ("root", "request")
