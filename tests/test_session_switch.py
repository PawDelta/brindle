"""Acceptance contracts for the manual switch milestones."""

import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest
from typer.testing import CliRunner

from brindle import agents, autopilot, cli, handover, session_switch
from brindle.db import DB
from test_daemon_actions import _send
from test_handover import REAL_SPAWN, setup  # noqa: F401 - worker worktree and fake launcher
from test_provider_switch import NOW, _session, spawned, world  # noqa: F401 - supervisor launch fakes
from test_shared_reader import backend, lib, pro_env, signing_key  # noqa: F401 - a shared design to answer


@pytest.fixture(autouse=True)
def switch_environment(monkeypatch):
    monkeypatch.setattr("time.time", lambda: NOW)
    # Worker routing probes the CLI separately from supervisor preflight.
    monkeypatch.setattr("brindle.providers.which_cli", lambda cli: cli)
    monkeypatch.setattr("brindle.providers.signed_out", lambda provider, env=None: None)


@pytest.mark.parametrize("survivor", ["pane", pytest.param("process", marks=pytest.mark.variant(
    "A worker process can outlive its pane")), pytest.param("external", marks=pytest.mark.variant(
    "An external subagent has no pane, even while its caller is still running its task"))])
def test_switch_refuses_worker_still_running_after_pause(db, repo, world, monkeypatch, survivor):
    from dataclasses import replace

    from brindle import tmux

    _session(db, repo)
    root = db.get_agent("root")
    worker = replace(root, id="worker", mode="assign", parent_id=root.id, tmux_window="@worker",
                     provider="subagent" if survivor == "external" else root.provider)
    db.add_agent(worker)

    def partial_pause(db, root_id, **kwargs):
        for agent in agents.tree(db, root_id):
            db.set_status(agent.id, "paused")

    monkeypatch.setattr(agents, "pause", partial_pause)
    panes = tmux.PaneSnapshot()
    if survivor == "pane":
        panes["@worker"] = True
        panes.tags["@worker"] = {tmux.AGENT_TAG: worker.id}
    monkeypatch.setattr(agents, "own_panes", lambda agent: panes)
    monkeypatch.setattr("brindle.procs.agent_pids", lambda ids, **kw: {worker.id: {1}} if survivor == "process" else {})
    monkeypatch.setattr(agents, "_launch", lambda *args, **kwargs: pytest.fail("launched with an old worker running"))
    with pytest.raises(agents.AgentError, match="worker"):
        session_switch.switch(db, root.id, "codex", NOW)
    assert db.get_agent(root.id).status == "paused"
    assert db.get_agent(worker.id).parent_id == root.id
    assert not db.conn.execute("SELECT 1 FROM session_switches").fetchone()
    assert not db.conn.execute("SELECT 1 FROM session_provider_pins").fetchone()


@pytest.mark.parametrize("scenario", [
    pytest.param("overlap", marks=pytest.mark.variant("Two overlapping switch requests could start two successors")),
    pytest.param("pin", marks=pytest.mark.variant("A supervisor can dispatch from its first turn")),
    "provisioning",
])
def test_supervisor_moves_in_place_once(db, repo, world, monkeypatch, scenario):
    from brindle import config, connections, providers
    from brindle.db import Agent

    ws = _session(db, repo)
    db.add_agent(Agent("worker", ws.id, "developer-sonnet", "claude", "root", "assign", "processing",
                       "@worker", None, NOW))
    config.set_user("quota_switch", "auto")
    config.set_user(connections.KEY, {"codex": {"method": "api_key"}})
    monkeypatch.setenv("OPENAI_API_KEY", "fake-test-key")
    monkeypatch.setattr(providers, "codex_chatgpt_login", lambda: False)
    choices = {item["provider"]: item for item in session_switch.targets(db, "root", NOW)}
    assert choices["codex"]["per_token"] and choices["codex"]["available"]
    assert choices["claude"]["current"] and not choices["claude"]["available"]
    assert not choices["opencode"]["installed"] and not choices["opencode"]["available"]
    with pytest.raises(agents.AgentError):
        session_switch.switch(db, "root", "opencode", NOW)

    monkeypatch.setattr(agents, "model_problem", lambda *args, **kwargs: None)
    monkeypatch.setattr("brindle.procs.stop", lambda *args, **kwargs: None)
    monkeypatch.setattr(agents, "_launch", launch)
    if scenario == "provisioning":
        with monkeypatch.context() as m:
            m.setattr(agents, "model_problem", lambda *args, **kwargs: "Model is unavailable")
            with pytest.raises(agents.AgentError):
                session_switch.switch(db, "root", "codex", NOW)
        assert {a.id for a in db.list_agents(ws.id)} == {"root", "worker"}
        assert db.get_agent("worker").parent_id == "root"
        agents.resume(db, "root")
        first = session_switch.switch(db, "root", "codex", NOW)
    elif scenario == "pin":
        report = "Finished the change\nDetails from the worker"
        pointer = agents._message_text(db, db.get_agent("root"), report, "worker", condensed=True)
        message_id = int(pointer.rsplit("message_id=", 1)[1].rstrip(")"))
        pointer_id = db.enqueue("root", pointer, "worker")

        def first_dispatch(connection, agent, workspace, **kwargs):
            if agent.parent_id:
                return
            other_connection = DB(db.path)
            try:
                assert other_connection.conn.execute(
                    "SELECT 1 FROM session_switches AS s JOIN session_provider_pins AS p ON p.agent_id=s.new_root_id "
                    "WHERE s.root_id='root' AND s.new_root_id=? AND p.provider='codex'", (agent.id,)).fetchone()
            finally:
                other_connection.conn.close()

        monkeypatch.setattr(agents, "_launch", first_dispatch)
        first = session_switch.switch(db, "root", "codex", NOW)
        assert db.get_message(first["root_id"], pointer_id).body == pointer
        assert report in agents.full_message(db, first["root_id"], message_id)
    else:
        db.add_agent(Agent("existing", ws.id, "supervisor", "codex", None, "interactive", "idle", "@existing", None, NOW))
        db.add_agent(Agent("unrelated", ws.id, "developer-sonnet", "claude", "existing", "assign", "running",
                           "@unrelated", None, NOW))
        monkeypatch.setattr(agents, "is_alive", lambda agent, panes=None: agent.id == "existing")
        monkeypatch.setattr(agents, "owns_pane", lambda *args, **kwargs: True)
        # Start the other request during launch. Each request opens its own connection.
        entered = Event()
        with ThreadPoolExecutor(max_workers=1) as executor:
            def second_request():
                connection = DB(db.path)
                try:
                    class RequestDB:
                        def __getattr__(self, name):
                            entered.set()
                            return getattr(connection, name)

                    return session_switch.switch(RequestDB(), "root", "codex", NOW + 1)
                finally:
                    connection.conn.close()

            other = None

            def overlapping_launch(*args, **kwargs):
                nonlocal other
                if other is None:
                    other = executor.submit(second_request)
                    assert entered.wait(5)

            monkeypatch.setattr(agents, "_launch", overlapping_launch)
            first = session_switch.switch(db, "root", "codex", NOW)
            assert first["root_id"] != "existing"
            assert other is not None and other.result() == first
        assert db.get_agent("unrelated").parent_id == "existing"
        assert db.get_agent("unrelated").provider == "claude"
    [successor] = [a for a in db.list_agents(ws.id) if a.id not in ("root", "existing") and a.parent_id is None]
    assert successor.provider == "codex"
    assert first == {"root_id": successor.id, "workers_moved": 1}
    row = db.conn.execute("SELECT workers_moved FROM session_switches WHERE root_id='root'").fetchone()
    assert row["workers_moved"] == 1
    assert db.get_agent("worker").provider == "codex"
    assert db.conn.execute("SELECT 1 FROM provider_switches").fetchone() is None


def launch(db, agent, ws, **kwargs):
    db.set_status(agent.id, "processing")


@pytest.mark.variant("A transfer preserves the senders and delivery order, and pending mail stays queued once")
def test_switch_replays_later_instructions_and_leaves_pending_mail_once(db, repo, world, monkeypatch):
    from dataclasses import replace

    _session(db, repo)
    worker = replace(db.get_agent("root"), id="worker", parent_id="root", mode="assign",
                     profile="developer-sonnet", tmux_window="@worker", task="Update the guide")
    db.add_agent(worker)
    supervisor = db.enqueue_held(worker.id, "Document the new flag", "root")

    def delivered(db, agent, message_id, text, sender_id):
        db.mark_delivered(message_id)
        return "delivered"

    with monkeypatch.context() as m:
        m.setattr(agents, "is_alive", lambda agent: agent.id == worker.id)
        m.setattr(agents, "_hand_over", delivered)
        agents.send_message(db, worker.id, "Include a usage example", person=True)
    with monkeypatch.context() as m:
        m.setattr("time.time", lambda: NOW + 1)
        assert [msg.id for msg in db.read_held(worker.id)] == [supervisor]
    pending = db.enqueue(worker.id, "Also update the reference", "root")
    prompts = {}

    def capture(db, agent, ws, **kwargs):
        prompts[agent.id] = kwargs["prompt"]
        launch(db, agent, ws, **kwargs)

    monkeypatch.setattr(agents, "_launch", capture)
    monkeypatch.setattr("brindle.procs.stop", lambda *args, **kwargs: None)
    session_switch.switch(db, "root", "codex", NOW)

    prompt = prompts[worker.id]
    supervisor_at = prompt.index("Document the new flag")
    person_at = prompt.index("Include a usage example")
    assert prompt.index("Update the guide") < person_at < supervisor_at
    assert "person" in prompt[:person_at] and "supervisor root" in prompt[person_at:supervisor_at]
    assert "Also update the reference" not in prompt
    assert db.pending_count(worker.id) == 1 and not db.message_delivered(pending)
    assert db.pop_pending(worker.id).id == pending
    assert db.pop_pending(worker.id) is None


@pytest.mark.parametrize("delivered", [True, pytest.param(False, marks=pytest.mark.variant(
    "a question still unread must move with its reminder, not be left on the old supervisor"))])
def test_switch_hands_open_design_questions_to_the_new_supervisor(db, repo, world, monkeypatch, lib, delivered):
    from brindle.pro import doc_questions
    from brindle.service.errors import ServiceError
    from test_shared_reader import DOC, SECTION

    _session(db, repo)
    lib.comment({"rev": 1, "anchor": SECTION, "text": "Why these workers?", "question": True}, {})
    question = lib.threads[-1]
    message = db.enqueue("root", "Answer the design question with reply_doc_question", None)
    if delivered:
        db.mark_delivered(message)
    with db.tx() as c:
        c.execute("INSERT INTO doc_questions (doc_id, thread_id, owner, agent_id, state, message_id)"
                  " VALUES (?,?,?,?,?,?)",
                  (DOC, question["id"], "user_1", "root", "sent" if delivered else "reminded", message))
    monkeypatch.setattr(agents, "_launch", launch)
    monkeypatch.setattr("brindle.procs.stop", lambda *args, **kwargs: None)
    new = db.get_agent(session_switch.switch(db, "root", "codex", NOW)["root_id"])

    if delivered:
        # The replacement ends a turn without posting: one reminder, linked.
        db.set_status(new.id, "idle")
        new = db.get_agent(new.id)
        for _ in range(2):
            doc_questions.turn_ended(db, new, ended_at=NOW + 10)
        row = db.conn.execute("SELECT state, message_id FROM doc_questions").fetchone()
        reminder = db.pop_pending(new.id)
        assert row["state"] == "reminded" and reminder.id == row["message_id"]
        assert db.pop_pending(new.id) is None

    with pytest.raises(ServiceError):
        doc_questions.reply(db, db.get_agent("root"), DOC, question["id"], "The old supervisor's answer")
    assert doc_questions.reply(db, new, DOC, question["id"], "They own the design.")
    with pytest.raises(ServiceError):
        doc_questions.reply(db, new, DOC, question["id"], "A second answer")
    assert [r["text"] for r in question["replies"]] == ["They own the design."]


@pytest.mark.variant("A large delivered instruction must reassemble across text pages while pending mail stays out")
def test_moved_worker_can_read_instructions_over_the_launch_budget(db, repo, world, monkeypatch):
    import re
    from dataclasses import replace

    from brindle import mcp_server

    _session(db, repo)
    worker = replace(db.get_agent("root"), id="worker", parent_id="root", mode="assign",
                     profile="developer-sonnet", tmux_window="@worker", task="Update the guide")
    db.add_agent(worker)
    older = "Original follow-up\n" + "界" * 90_000 + "\nKeep this final condition."
    held = db.enqueue_held(worker.id, older, "root")
    for i in range(26):
        db.mark_delivered(db.enqueue(worker.id, f"Earlier instruction {i}", "root"))
    another = db.enqueue(worker.id, "Review these sample strings\n" + "é" * 4200, "root")
    db.mark_delivered(another)
    with monkeypatch.context() as m:
        m.setattr("time.time", lambda: NOW + 1)
        assert [msg.id for msg in db.read_held(worker.id)] == [held]
    latest = "Cover the rewritten example.\n" + "é" * 300
    with monkeypatch.context() as m:
        m.setattr("time.time", lambda: NOW + 2)
        db.mark_delivered(db.enqueue(worker.id, latest, "person"))
    pending = db.enqueue(worker.id, "Send this through the normal queue", "root")
    prompts = {}

    def capture(db, agent, ws, **kwargs):
        prompts[agent.id] = kwargs["prompt"]
        launch(db, agent, ws, **kwargs)

    monkeypatch.setattr(agents, "_launch", capture)
    monkeypatch.setattr("brindle.procs.stop", lambda *args, **kwargs: None)
    session_switch.switch(db, "root", "codex", NOW)

    prompt = prompts[worker.id]
    assert len(prompt.encode()) <= session_switch.WORKER_PROMPT_BYTES
    assert latest in prompt
    guide = re.search(r"read_messages\(history_through=(\d+)\)", prompt)
    assert guide is not None
    assert db.pop_pending(worker.id).id == pending
    monkeypatch.setenv("BRINDLE_AGENT_ID", worker.id)
    through = int(guide[1])
    listing = mcp_server.read_messages(history_through=through)
    assert through == held and f"message_id={held}," not in listing
    next_page = re.search(r"read_messages\(history_through=(\d+), history_after=(\d+)\)", listing)
    assert next_page is not None
    later = mcp_server.read_messages(history_through=int(next_page[1]), history_after=int(next_page[2]))
    assert f"read_messages(message_id={another}, history_through={through})" in later
    assert later.index(f"message_id={another},") < later.index(f"message_id={held},")
    assert not re.search(rf"message_id={pending}\b", listing + later)
    parts = []
    offset = 0
    while offset < len(older):
        part = mcp_server.read_messages(message_id=held, history_through=through, history_offset=offset)
        continuation = re.search(r"\n\nContinue .* history_offset=(\d+)\)$", part)
        if continuation is None:
            parts.append(part)
            break
        parts.append(part[:continuation.start()])
        next_offset = int(continuation[1])
        assert next_offset > offset
        offset = next_offset
    assert "".join(parts) == older


def test_continue_interrupted_handover_requires_recovery_from_either_id(db, repo, world, monkeypatch):
    from brindle import config
    from brindle.profiles import load_profile

    _session(db, repo)
    monkeypatch.setattr(cli, "_outlive_terminal", lambda: None)
    monkeypatch.chdir(repo)
    monkeypatch.delenv("BRINDLE_AGENT_ID", raising=False)
    monkeypatch.setattr("brindle.procs.stop", lambda *args, **kwargs: None)
    launched = []

    def capture(db, agent, ws, **kwargs):
        launched.append(agent.id)
        launch(db, agent, ws, **kwargs)

    def interrupted(*args):
        raise KeyboardInterrupt

    monkeypatch.setattr(agents, "_launch", capture)
    with monkeypatch.context() as m:
        m.setattr(session_switch, "_complete", interrupted)
        with pytest.raises(KeyboardInterrupt):
            session_switch.switch(db, "root", "codex", NOW)
    claim = db.conn.execute("SELECT * FROM session_switches WHERE root_id='root'").fetchone()
    assert claim["state"] == "handed_over"
    successor = claim["new_root_id"]

    runner = CliRunner()
    results = [runner.invoke(cli.app, ["continue", root_id, "--no-attach"]) for root_id in ("root", successor)]
    assert not launched
    for result in results:
        assert result.exit_code != 0 and "brindle switch codex --session root" in result.output
    config.set_repo(str(repo), "exclude_providers", ["codex"])    # the person finishes the switch knowing this
    for seen in ("the original", session_switch.recovery_billing_revision(db, "root", "codex", NOW)):
        cli.switch_session_cmd("root", "codex", seen)    # an agent can't
    with pytest.raises(agents.AgentError, match="Review it"):    # nor an app form opened before it was excluded
        session_switch.switch(db, "root", "codex", NOW, expected_per_token=False, billing_revision="the original")
    probe = session_switch._targets

    def removed_meanwhile(*args, **kwargs):
        found = probe(*args, **kwargs)
        config.set_repo(str(repo), "exclude_providers", [])
        return found

    revision = session_switch.recovery_billing_revision(db, "root", "codex", NOW)
    with monkeypatch.context() as m:    # the person's approval is for what they saw
        m.setattr(session_switch, "_targets", removed_meanwhile)
        with pytest.raises(agents.AgentError, match="Review it"):
            session_switch.switch(db, "root", "codex", NOW, billing_revision=revision)
    assert not launched and not db.mark(successor, session_switch.EXCLUDED_CHOICE)
    config.set_repo(str(repo), "exclude_providers", ["codex"])
    result = runner.invoke(cli.app, ["switch", "codex", "--session", "root"])
    assert result.exit_code == 0, result.output
    assert launched == [successor]
    assert load_profile(autopilot.choose_profile(db, successor, str(repo), weight="medium")[0], str(repo)).provider == "codex"


def test_continue_only_resumes_the_session_that_owns_the_work(db, repo, world, monkeypatch):
    from urllib.parse import urlencode

    from brindle import sessions, tmux
    from brindle.daemon import lifecycle

    ws = _session(db, repo)
    db.set_status("root", "paused")
    db.update_autopilot("root", state="done")
    monkeypatch.chdir(repo)
    monkeypatch.delenv("BRINDLE_AGENT_ID", raising=False)
    monkeypatch.setattr(cli, "_local_models_detached", lambda *_: None)
    monkeypatch.setattr(agents, "_launch", launch)
    monkeypatch.setattr("brindle.procs.stop", lambda *args, **kwargs: None)
    runner = CliRunner()

    result = runner.invoke(cli.app, ["continue", "root", "--no-attach"])
    assert result.exit_code == 0, result.output
    successor = session_switch.switch(db, "root", "codex", NOW)["root_id"]
    monkeypatch.setattr(agents, "is_alive", lambda agent, *args: agent.id == successor and agent.status != "paused")

    result = runner.invoke(cli.app, ["continue", "--no-attach"])
    assert result.exit_code == 0 and successor in result.output
    assert db.get_agent("root").status == "paused"
    result = runner.invoke(cli.app, ["continue", "roo", "--no-attach"])
    assert result.exit_code != 0 and successor in result.output
    with pytest.raises(agents.AgentError, match=successor):
        agents.resume(db, "root")
    entry = {"id": "root", "server": tmux.current_server()}
    recovery = lifecycle.Recovery()
    assert lifecycle._record_resume([entry])
    lifecycle.expect_on_start(recovery)
    assert not recovery.resuming()
    recovery.record = [entry]
    assert not lifecycle._resume_session(db, entry, entry["server"], recovery, {})
    assert not lifecycle._read_resume()
    db.set_status(successor, "paused")
    assert [s.root.id for s in sessions.paused(db, ws.repo_root)] == [successor]
    status, error = _send("POST", "/v1/sessions/root/continue")
    assert status >= 400 and successor in json.dumps(error)
    status, listed = _send("GET", "/v1/sessions?" + urlencode({"repo": ws.repo_root}))
    assert status == 200 and [s["id"] for s in listed] == [successor]
    result = runner.invoke(cli.app, ["continue", "--no-attach"])
    assert result.exit_code == 0 and successor in result.output


def test_switch_refuses_a_finished_receipt_for_another_provider(db, repo, world, monkeypatch):
    _session(db, repo)
    monkeypatch.setattr(agents, "_launch", launch)
    monkeypatch.setattr("brindle.procs.stop", lambda *args, **kwargs: None)
    moved = session_switch.switch(db, "root", "codex", NOW)
    with pytest.raises(agents.AgentError):
        session_switch.switch(db, "root", "claude", NOW)
    assert session_switch.switch(db, "root", "codex", NOW) == moved


def test_switch_refuses_stale_finished_receipts_and_names_the_current_session(db, repo, world, monkeypatch):
    _session(db, repo)
    monkeypatch.setattr(agents, "_launch", launch)
    monkeypatch.setattr("brindle.procs.stop", lambda *args, **kwargs: None)
    first = session_switch.switch(db, "root", "codex", NOW)["root_id"]
    second = session_switch.switch(db, first, "claude", NOW)["root_id"]
    newest = session_switch.switch(db, second, "codex", NOW)

    assert session_switch.switch(db, second, "codex", NOW) == newest
    for provider in ("codex", "claude"):
        with pytest.raises(agents.AgentError, match=newest["root_id"]):
            session_switch.switch(db, "root", provider, NOW)
    autopilot.set_goal(db, first, "Independent work", [("New milestone", None, None)], replace=True)
    with pytest.raises(agents.AgentError, match=newest["root_id"]):
        session_switch.switch(db, "root", "codex", NOW)


def test_repeated_switches_keep_full_handoff_notes(db, repo, world, monkeypatch, tmp_path):
    import re

    from brindle import mcp_server, provider_switch, sessions

    ws = _session(db, repo)
    _session(db, repo, root_id="source")
    original = sessions.handover_prompt(db, db.get_agent("source"), "界" * 23_000 + "\nVerify the fallback examples.")
    correction = "That handover needs a correction:\n" + "é" * 800 + "\nUse the fallback port in production."
    turn = "I checked both examples.\n" + "界" * 800 + "\nThe second branch needs review."
    goal = "Improve the examples:\n" + "🚲" * 6000 + "\nKeep the older syntax working."
    detail = "Record each decision:\n" + "界" * 6000 + "\nInclude the reason for the default."
    transcript = tmp_path / "root.jsonl"
    transcript.write_text("".join(json.dumps({"type": role, "message": {
        "role": role, "content": [{"type": "text", "text": body}]}}) + "\n"
        for role, body in (("user", original), ("assistant", turn))))
    db.update_agent("root", task=original, transcript_path=str(transcript))
    db.update_autopilot("root", goal=goal, detail=detail, state="running")
    db.mark_delivered(db.enqueue("root", correction, "person"))
    monkeypatch.setattr("brindle.procs.stop", lambda *args, **kwargs: None)

    def first_launch(db, agent, ws, *, prompt, **kwargs):
        assert correction in prompt and turn in prompt
        assert len(original.encode()) > provider_switch._prompt_budget()
        assert original not in prompt and len(prompt.encode()) <= provider_switch._prompt_budget()
        assert "read_messages(handoff_offset=0)" in prompt
        assert db.mark("root", sessions.TRANSFERRED_TO) is None
        with monkeypatch.context() as m:
            m.setenv("BRINDLE_AGENT_ID", agent.id)
            assert db.get_agent("root").task[:200] in mcp_server.read_messages(handoff_offset=0)
        launch(db, agent, ws, **kwargs)

    with monkeypatch.context() as m:
        m.setattr(agents, "_launch", first_launch)
        first = provider_switch.handover_supervisor(db, db.get_agent("root"), ws, "codex", NOW).id
    db.mark_delivered(db.enqueue(first, db.get_agent(first).task, None, generated_startup=True))
    db.delete_agent("root")

    earlier = db.mark(first, provider_switch.HANDOFF_STARTUP)

    def second_launch(db, agent, ws, **kwargs):
        assert db.mark(first, sessions.TRANSFERRED_TO) is None
        assert db.mark(first, earlier) is not None
        current = db.mark(agent.id, db.mark(agent.id, provider_switch.HANDOFF_STARTUP))
        with monkeypatch.context() as m:
            m.setenv("BRINDLE_AGENT_ID", agent.id)
            assert mcp_server.read_messages(handoff_offset=len(current) + 2).startswith("Session root, recorded at")
        launch(db, agent, ws, **kwargs)

    monkeypatch.setattr(agents, "_launch", second_launch)
    second = provider_switch.handover_supervisor(db, db.get_agent(first), ws, "claude", NOW + 1, fresh=True).id
    assert db.mark(first, earlier) is None
    db.delete_agent(first)
    monkeypatch.setenv("BRINDLE_AGENT_ID", second)
    parts = []
    offset = 0
    while True:
        page = mcp_server.read_messages(handoff_offset=offset)
        continuation = re.search(r"\n\nContinue .* read_messages\(handoff_offset=(\d+)\)$", page)
        if continuation is None:
            parts.append(page)
            break
        parts.append(page[:continuation.start()])
        previous, offset = offset, int(continuation[1])
        assert offset > previous
    archive = "".join(parts)
    assert all(text in archive for text in (original, correction, turn, goal, detail))
    assert archive.count(correction) == archive.count(turn) == 1


@pytest.mark.parametrize("resume_first", [True, pytest.param(False, marks=pytest.mark.variant(
    "A direct switch from a paused legacy handoff must save the old prompt even if it was never resumed"))])
def test_oversized_legacy_handoff_can_resume_and_switch_from_paused(db, repo, world, monkeypatch, resume_first):
    from brindle import mcp_server, provider_switch, sessions

    _session(db, repo)
    db.update_agent("root", task="Preserve the original request", status="paused")
    monkeypatch.setattr("brindle.procs.stop", lambda *args, **kwargs: None)
    successor = "legacy"
    _session(db, repo, "codex", successor)
    excerpt = "Legacy transcript: the source verified the desktop fallback."
    legacy_task = sessions.handover_prompt(db, db.get_agent("root"),
                                           f"{excerpt}\n" + "🚲" * (provider_switch._prompt_budget() // 4 + 1000))
    db.update_agent(successor, task=legacy_task, status="paused")
    with db.tx() as c:
        c.execute("INSERT INTO agent_marks VALUES (?, ?, ?)", ("root", sessions.TRANSFERRED_TO, successor))
        c.execute("INSERT INTO session_switches (root_id, to_provider, new_root_id, state, created_at) "
                  "VALUES ('root', 'codex', ?, 'done', ?)", (successor, NOW))
    seen = []

    def capture(db, agent, ws, **kwargs):
        seen.append(kwargs["prompt"])
        launch(db, agent, ws, **kwargs)

    monkeypatch.setattr(agents, "_launch", capture)
    if resume_first:
        agents.resume(db, successor)
        assert excerpt not in seen[0]
        monkeypatch.setenv("BRINDLE_AGENT_ID", successor)
        assert excerpt in mcp_server.read_messages(handoff_offset=0)
        db.set_status(successor, "paused")
    following = session_switch.switch(db, successor, "claude", NOW)["root_id"]
    db.delete_agent(successor)
    monkeypatch.setenv("BRINDLE_AGENT_ID", following)
    assert excerpt in mcp_server.read_messages(handoff_offset=0)
    assert len(seen) == 1 + resume_first
    for prompt in seen:
        assert len(prompt.encode()) <= provider_switch._prompt_budget() + len(agents.RESUME_NOTE)
        assert "read_messages(handoff_offset=0)" in prompt


@pytest.mark.parametrize("handover", [
    pytest.param(False, marks=pytest.mark.variant("An ordinary restart must preserve a long typed request")),
    pytest.param(True, marks=pytest.mark.variant("A same-provider handover must preserve its long note on restart")),
])
def test_ordinary_fresh_supervisor_restart_preserves_long_request_and_resume_note(db, repo, world, monkeypatch, handover):
    from brindle import provider_switch, sessions

    ws = _session(db, repo, provider="codex")
    instruction = "Keep these examples verbatim:\n" + "🚲" * (provider_switch._prompt_budget() // 4 + 1000)
    instruction += "\nConfirm the last example."
    prompts = []

    def capture(db, agent, ws, **kwargs):
        prompts.append(kwargs["prompt"])
        launch(db, agent, ws, **kwargs)

    monkeypatch.setattr(agents, "_launch", capture)
    root_id = "root"
    if handover:
        db.update_agent(root_id, task="Prepare the examples.")
        monkeypatch.setattr(agents, "is_alive", lambda agent, panes=None: agent.id == "root")
        root_id = sessions.handover_to(db, "root", ws, instruction, pause_old=False).agent.id
        assert agents.is_alive(db.get_agent("root"))
    else:
        db.update_agent(root_id, task=instruction)
    saved = db.get_agent(root_id).task
    assert instruction in saved
    assert len(saved.encode()) > provider_switch._prompt_budget()
    db.set_status(root_id, "paused")
    agents.resume(db, root_id)
    assert prompts[-1] == saved + agents.RESUME_NOTE
    assert provider_switch.original_request(db, db.get_agent(root_id)) == saved


def test_pause_after_admission_keeps_task_pending(db, repo, world, monkeypatch):
    from brindle import tasks

    ws = _session(db, repo)
    task = tasks.enqueue(db, db.get_agent("root"), ws, "developer-sonnet", "Update files", "assign",
                         isolate=False, branch=None, done_when=None, files=None, depends_on=None)
    start = tasks.start_queued

    def pause_before_start(db, admitted):
        assert db.get_task(task.id).state == "starting"
        db.conn.execute("INSERT INTO session_switches (root_id, to_provider, state, created_at) "
                        "VALUES ('root', 'codex', 'switching', ?)", (NOW,))
        db.set_status("root", "paused")
        return start(db, admitted)

    monkeypatch.setattr(agents, "model_problem", lambda *args, **kwargs: "Source model unavailable")
    monkeypatch.setattr(tasks, "start_queued", pause_before_start)
    tasks.sweep(db)
    assert db.get_agent("root").status == "paused"
    assert db.get_task(task.id).state == "pending"


def move_paused_workers(db, *, paid_workers=()):
    from dataclasses import replace

    new = replace(db.get_agent("boss"), id="successor", provider="codex", status="paused", tmux_window="")
    db.add_agent(new)
    for agent in agents.tree(db, "boss"):
        db.set_status(agent.id, "paused")
    routes = session_switch._worker_routes(db, "boss", new.provider, set(paid_workers))
    with db.tx() as c:
        c.execute("INSERT INTO session_provider_pins VALUES (?, ?)", (new.id, new.provider))
        c.execute("INSERT INTO session_switches (root_id, to_provider, new_root_id, state, created_at, paid_workers) "
                  "VALUES ('boss', ?, ?, 'handed_over', ?, ?)", (new.provider, new.id, NOW, json.dumps(list(paid_workers))))
        session_switch.move_paused_workers(db, "boss", new.provider, routes)
        c.execute("UPDATE agents SET parent_id=? WHERE parent_id='boss'", (new.id,))
    return session_switch._complete(db, "boss", new)


@pytest.mark.variant("A named role worker must keep its role, role routing and milestone link after the move, not fall back to the default developer")
def test_named_worker_keeps_role_route_and_milestone(db, setup, repo, monkeypatch):
    ws, _, task, _ = setup
    roles = repo / ".brindle" / "agents"
    roles.mkdir(exist_ok=True)
    (roles / "auditor.md").write_text("---\nextends: reviewer\n---\nAudit the implementation.\n")
    (repo / ".brindle" / "config.local.json").write_text(json.dumps({
        "agent_models": {"auditor": {"medium": ["dev.gpt", "review.gpt"]}},
    }))
    autopilot.set_goal(db, "boss", "Ship", [("First", None, None), ("Second", None, None)])
    db.set_agent_milestone("w1", "Second")
    db.update_agent("w1", agent="auditor")
    db.set_status("w1", "idle")

    def model_problem(name, workspace, *, profile=None, **kwargs):
        if name == "dev.gpt" and profile and "Audit the implementation." in profile.prompt:
            return "unavailable for this role"

    monkeypatch.setattr(agents, "model_problem", model_problem)
    monkeypatch.setattr(agents, "spawn", REAL_SPAWN)
    monkeypatch.setattr(agents, "_launch", lambda db, a, ws, **kw: db.set_status(a.id, "processing"))
    move_paused_workers(db)
    fresh = db.get_agent(db.get_task(task.id).agent_id)
    assert fresh.id == "w1"
    assert (fresh.agent, fresh.profile, db.agent_milestone(fresh.id)) == ("auditor", "review.gpt", "Second")
    assert "Audit the implementation." in agents._profile_for(db, fresh, ws).prompt


@pytest.mark.variant("A quota replacement for a worker must stay on the session's pinned provider, not the profile's own")
def test_worker_quota_replacement_obeys_session_pin(db, setup, monkeypatch):
    from brindle.profiles import load_profile

    ws, _, _, _ = setup
    monkeypatch.setattr(session_switch, "PIN_ROUTING", True)
    monkeypatch.setattr(session_switch, "pinned_provider", lambda db, root: "codex" if root == "boss" else None)
    worker = db.get_agent("w1")
    pick = handover.replacement(db, worker, ws, [worker.profile])
    assert load_profile(pick, ws.repo_root).provider == "codex"


@pytest.mark.variant("An explicit profile on another provider could bypass the session pin during assignment")
def test_pin_refuses_explicit_profile_from_another_provider(db, repo):
    _session(db, repo, provider="codex")
    db.conn.execute("INSERT INTO session_provider_pins (agent_id, provider) VALUES ('root', 'codex')")
    with pytest.raises(autopilot.AutopilotError, match="codex"):
        autopilot.choose_profile(db, "root", str(repo), requested="developer-sonnet")


def test_pin_routes_both_review_slots_in_worker_workspace(db, setup):
    from brindle.config import RepoConfig
    from brindle.profiles import load_profile

    ws, _, _, _ = setup
    db.conn.execute("INSERT INTO session_provider_pins VALUES ('boss', 'codex')")
    db.set_mark("boss", session_switch.EXCLUDED_CHOICE, json.dumps([ws.repo_root]))
    cfg = RepoConfig(review_profile="review.claude-sonnet.high", reviewer_fallbacks=["review.gpt"],
                     exclude_providers=["codex"])
    primary = agents._review_slot_profile(db, ws, cfg, None, parent_id=None)
    second = agents._review_slot_profile(db, ws, cfg, "review.claude-sonnet.high",
                                         parent_id="w1", different_from=agents.ReviewIdentity(primary))
    assert [load_profile(name, ws.repo_root).provider for name in (primary, second)] == ["codex", "codex"]


@pytest.mark.variant("A provider excluded from automatic routing was missing from the switch list, and its session could start no workers")
def test_person_can_switch_to_a_provider_excluded_from_routing(db, repo, world, monkeypatch):
    from dataclasses import replace

    from brindle import config
    from brindle.db import Agent
    from brindle.profiles import load_profile

    ws = _session(db, repo)
    db.add_agent(Agent("worker", ws.id, "developer-sonnet", "claude", "root", "assign", "processing",
                       "@worker", None, NOW))
    db.add_agent(Agent("reviewer", ws.id, "review.claude-sonnet.high", "claude", "root", "review", "processing",
                       "@reviewer", None, NOW))
    monkeypatch.setattr(agents, "model_problem", lambda *args, **kwargs: None)
    monkeypatch.setattr(cli, "_outlive_terminal", lambda: None)
    command = session_switch.self_switch_command(db, "root", "codex", NOW)
    config.set_repo(str(repo), "exclude_providers", ["codex"])
    cli.switch_session_cmd(*command[-3:])    # excluded after the agent asked, before its helper ran
    assert db.get_agent("root").status != "paused"
    assert not db.conn.execute("SELECT 1 FROM session_switches").fetchone()
    monkeypatch.setattr("brindle.procs.stop", lambda *args, **kwargs: None)
    monkeypatch.setattr(agents, "_launch", launch)

    def routed(caller):
        return load_profile(autopilot.choose_profile(db, caller, str(repo), weight="medium")[0], str(repo)).provider

    assert routed("root") != "codex"
    assert {t["provider"]: t["available"] for t in session_switch.targets(db, "root", NOW)}.get("codex")
    with pytest.raises(agents.AgentError, match="excluded"):    # an agent can't make that choice
        session_switch.self_switch_command(db, "root", "codex", NOW)
    [current] = [t for t in session_switch.targets(db, "root", NOW) if t["provider"] == "codex"]
    cli.switch_session_cmd("root", "codex", current["billing_revision"])    # nor by calling the helper itself
    assert not db.conn.execute("SELECT 1 FROM session_switches").fetchone()
    # An app form opened on an older version can't show the exclusion, so it can't override it.
    for seen in ({}, {"billing_revision": current["billing_revision"]}):
        assert _send("POST", "/v1/sessions/root/switch-provider",
                     {"provider": "codex", "per_token": False, **seen})[0] == 409
    assert not db.conn.execute("SELECT 1 FROM session_switches").fetchone()
    status, moved = _send("POST", "/v1/sessions/root/switch-provider", {
        "provider": "codex", "per_token": False, "billing_revision": current["billing_revision"], "excluded": True})
    assert status == 200, moved
    assert {db.get_agent(name).provider for name in ("worker", "reviewer")} == {"codex"}
    assert routed(moved["root_id"]) == "codex"
    handed = replace(db.get_agent(moved["root_id"]), id="handed")    # the choice follows a later handover
    db.add_agent(handed)
    session_switch.transfer_pin(db, moved["root_id"], handed)
    assert routed("handed") == "codex"
    other = repo.parent / "other"    # the choice was about this repo's exclusion, not another's
    other.mkdir()
    config.set_repo(str(other), "exclude_providers", ["codex"])
    with pytest.raises(autopilot.AutopilotError):
        autopilot.choose_profile(db, "handed", str(other), weight="medium")


@pytest.mark.parametrize("moment", [
    pytest.param("claim", marks=pytest.mark.variant(
        "An agent's switch could move an attached repo's worker to a provider excluded while it waited to claim")),
    pytest.param("pause", marks=pytest.mark.variant(
        "An agent's switch could move an attached repo's worker to a provider excluded during the pause")),
    pytest.param("transfer", marks=pytest.mark.variant(
        "An agent's switch could move an attached repo's worker to a provider excluded while its successor started")),
])
def test_attached_repo_exclusion_needs_the_person(db, repo, world, tmp_path, monkeypatch, moment):
    from contextlib import contextmanager
    from dataclasses import replace

    from brindle import config, milestone_gate

    ws = _session(db, repo)
    attached = tmp_path / "attached"
    attached.mkdir()
    monkeypatch.setattr(agents, "model_problem", lambda *args, **kwargs: None)
    monkeypatch.setattr(cli, "_outlive_terminal", lambda: None)
    db.add_workspace(replace(ws, id="attached/w", repo_root=str(attached), path=str(attached)))
    db.add_agent(replace(db.get_agent("root"), id="worker", workspace_id="attached/w", profile="developer-sonnet",
                         parent_id="root", mode="assign", tmux_window="@worker"))
    command = session_switch.self_switch_command(db, "root", "codex", NOW)
    monkeypatch.setattr("brindle.procs.stop", lambda *args, **kwargs: None)
    monkeypatch.setattr(agents, "_launch", launch)
    lock, pause, landing = agents.delivery_lock, session_switch._pause_tree, milestone_gate.landing_owner_lock

    def exclude():
        config.set_repo(str(attached), "exclude_providers", ["codex"])

    @contextmanager
    def waited(agent_id):
        with lock(agent_id):
            exclude()
            yield

    @contextmanager
    def transferring(root_id):
        with landing(root_id):
            exclude()
            yield

    with monkeypatch.context() as m:
        if moment == "claim":
            m.setattr(agents, "delivery_lock", waited)
        elif moment == "pause":
            m.setattr(session_switch, "_pause_tree", lambda *args: (pause(*args), exclude()))
        else:
            m.setattr(milestone_gate, "landing_owner_lock", transferring)
        cli.switch_session_cmd(*command[-3:])
    assert (db.get_agent("root").status == "paused") == (moment != "claim")
    assert db.get_agent("worker").provider == "claude"
    assert db.get_agent("worker").parent_id == "root"
    assert not db.conn.execute("SELECT 1 FROM session_switches WHERE state!='failed'").fetchone()
    [codex] = [t for t in session_switch.targets(db, "root", NOW) if t["provider"] == "codex"]
    assert codex["available"] and codex["excluded"]
    with pytest.raises(agents.AgentError, match="excluded"):
        session_switch.self_switch_command(db, "root", "codex", NOW)


@pytest.mark.variant("An exclusion removed while the person's switch was checked became an override of a later exclusion")
def test_switch_approved_for_an_exclusion_since_removed_is_refused(db, repo, world, monkeypatch):
    from brindle import config

    _session(db, repo)
    monkeypatch.setattr(agents, "model_problem", lambda *args, **kwargs: None)
    config.set_repo(str(repo), "exclude_providers", ["codex"])
    check = session_switch._targets

    def removed_meanwhile(*args, **kwargs):
        found = check(*args, **kwargs)
        config.set_repo(str(repo), "exclude_providers", [])
        return found

    monkeypatch.setattr(session_switch, "_targets", removed_meanwhile)
    with pytest.raises(agents.AgentError, match="Review it"):
        session_switch.switch(db, "root", "codex", NOW)
    assert not db.conn.execute("SELECT 1 FROM session_switches").fetchone()


def test_route_lists_and_switches_to_selected_target(db, repo, monkeypatch):
    from dataclasses import replace

    _session(db, repo)
    root = db.get_agent("root")
    db.add_agent(replace(root, id="worker", parent_id=root.id, mode="assign", status="paused"))
    db.add_agent(replace(root, id="finished", parent_id=root.id, mode="assign", status="done"))
    monkeypatch.setattr(session_switch, "targets", lambda *_: [
        dict(provider="codex", installed=True, signed_in=True, percent_left=62,
             per_token=False, current=False, available=True),
    ])

    def move(db, root_id, provider, now, *, expected_per_token, billing_revision, shown_excluded):
        successor = replace(db.get_agent(root_id), id="successor", provider=provider)
        db.add_agent(successor)
        db.conn.execute("INSERT INTO session_switches (root_id, to_provider, state, new_root_id, workers_moved, "
                        "created_at) VALUES (?, ?, 'done', ?, ?, ?)",
                        (root_id, provider, successor.id, 1, now))
        return {"root_id": successor.id, "workers_moved": 1}

    monkeypatch.setattr(session_switch, "switch", move)
    path = "/v1/sessions/root/switch-provider"
    status, choices = _send("GET", path)
    assert status == 200
    assert choices["workers"] == 1
    target = next(t for t in choices["targets"] if t["provider"] == "codex")
    assert target["available"]
    assert _send("POST", path, {"provider": " "})[0] == 400
    assert _send("POST", "/v1/sessions/worker/switch-provider", {"provider": "codex"})[0] == 400
    status, result = _send("POST", path, {"provider": target["provider"], "per_token": target["per_token"]})
    assert status == 200
    assert result["workers_moved"] == 1 and db.get_agent(result["root_id"]).provider == "codex"
    transcript = f"/v1/agents/{result['root_id']}/transcript"
    status, history = _send("GET", transcript)
    assert status == 200 and history["provider_switch"] == {"provider": "codex", "workers_moved": 1}
    shown = _send("GET", f"/v1/agents/{result['root_id']}")[1]
    assert shown["provider_switch_done"]
    db.update_agent(result["root_id"], session_ref="resumed-in-the-same-pane")
    resumed = _send("GET", f"/v1/agents/{result['root_id']}")[1]
    assert resumed["conversation"] != shown.get("conversation")
    assert _send("GET", f"{transcript}?after={history['cursor']}")[1]["provider_switch"] == history["provider_switch"]


@pytest.mark.variant("The POST must reparent a live worker before its Stop and route the next assign and review")
@pytest.mark.slow("The feature's one end-to-end test drives real git worktrees and spawns (~250 subprocesses)")
def test_session_switch_round_trip(db, repo, setup, world, monkeypatch, pane_env_without_probes):
    from dataclasses import replace

    from brindle import mcp_server, procs, tasks, workspaces

    busy_ws, _, busy_task, _ = setup
    old = db.get_agent("boss")
    root_ws = db.get_workspace(old.workspace_id)
    idle_ws = workspaces.create(db, str(repo), "feat/usage").workspace
    idle = replace(db.get_agent("w1"), id="idle", workspace_id=idle_ws.id, tmux_window="@idle",
                   status="idle", task="Describe flag usage")
    db.add_agent(idle)
    idle_task = tasks.record_started(db, root_ws, idle, idle.profile, idle.task, "assign",
                                     isolate=True, branch=idle_ws.branch, done_when=None, files=None,
                                     depends_on=None, weight="medium")
    _session(db, repo, root_id="other")
    db.add_agent(replace(idle, id="other-idle", parent_id="other", workspace_id=root_ws.id, tmux_window="@other-idle"))
    db.add_agent(replace(idle, id="other-busy", parent_id="other", workspace_id=root_ws.id,
                         status="processing", tmux_window="@other-busy"))
    unrelated = agents.tree(db, "other")

    # Keep a Claude reviewer eligible so the review launch exercises the session pin.
    (repo / ".brindle" / "config.local.json").write_text(json.dumps({
        "review_profile": "review.claude-sonnet.high", "reviewer_fallbacks": ["review.gpt"],
    }))
    world["installed"] = {"claude", "codex"}
    monkeypatch.setattr(agents, "spawn", REAL_SPAWN)
    launched = []
    processes = {a.id: a.provider for a in agents.tree(db, old.id)}

    def launch(db, agent, ws, **kw):
        if not launched:
            assert not processes
            assert all(db.get_agent(a.id).status == "paused" for a in (old, idle, db.get_agent("w1")))
        launched.append(agent.provider)
        processes[agent.id] = agent.provider
        db.set_status(agent.id, "processing")

    def stop(ids, **kwargs):
        for agent_id in ids:
            processes.pop(agent_id, None)

    monkeypatch.setattr(agents, "_launch", launch)
    monkeypatch.setattr(procs, "stop", stop)
    monkeypatch.setattr(procs, "agent_pids", lambda ids, **kw: {aid: {1} for aid in ids if aid in processes})
    monkeypatch.setattr("brindle.quota.refresh_codex", lambda: False)

    def worker_for(task):
        return db.get_agent(db.get_task(task.id).agent_id)

    def assert_isolated():
        assert agents.tree(db, "other") == unrelated
        assert session_switch.routing_pin(db, "other") is None


    busy_id = worker_for(busy_task).id
    switch_path = f"/v1/sessions/{old.id}/switch-provider"
    body = {"provider": "codex", "per_token": False}
    status, result = _send("POST", switch_path, body)
    assert status == 200, result
    successor = db.get_agent(result["root_id"])
    assert successor.id != old.id and successor.parent_id is None
    assert (successor.provider, successor.workspace_id) == ("codex", root_ws.id)
    assert db.get_agent(old.id).status == "paused"
    assert result["workers_moved"] == 2
    assert launched == ["codex"] * 3

    moved_idle = worker_for(idle_task)
    assert moved_idle.id == idle.id
    assert (moved_idle.provider, moved_idle.parent_id, moved_idle.workspace_id) == ("codex", successor.id, idle_ws.id)
    moved_busy = worker_for(busy_task)
    assert moved_busy.id == busy_id
    assert (moved_busy.provider, moved_busy.parent_id, moved_busy.workspace_id) == ("codex", successor.id, busy_ws.id)

    transcript = f"/v1/agents/{successor.id}/transcript"
    status, history = _send("GET", transcript)
    assert status == 200 and history["provider_switch"] == {"provider": "codex", "workers_moved": 2}
    before_repeat = db.list_agents()
    assert _send("POST", switch_path, body) == (200, result)
    assert _send("GET", transcript) == (200, history)
    status, delta = _send("GET", f"{transcript}?after={history['cursor']}")
    assert status == 200 and delta["messages"] == [] and delta["cursor"] == history["cursor"]
    assert db.list_agents() == before_repeat

    monkeypatch.setenv("BRINDLE_AGENT_ID", successor.id)
    reply = asyncio.run(mcp_server.assign(task="Validate flag examples", branch="feat/examples", weight="medium"))
    [assigned] = [t for t in db.list_tasks(str(repo)) if t.branch == "feat/examples"]
    assert assigned.state == "started", reply
    assert (worker_for(assigned).provider, assigned.caller_id) == ("codex", successor.id)

    status, review = _send("POST", f"/v1/workspaces/{busy_ws.id}/review")
    assert status == 200, review
    reviewer = db.get_agent(review["reviewer"])
    assert (reviewer.provider, reviewer.workspace_id) == ("codex", busy_ws.id)

    db.set_status(moved_idle.id, "idle")
    db.set_status(worker_for(assigned).id, "idle")
    status, result = _send("POST", f"/v1/sessions/{successor.id}/switch-provider",
                           {"provider": "claude", "per_token": False})
    assert status == 200, result
    returned = db.get_agent(result["root_id"])
    assert returned.id not in (old.id, successor.id)
    assert (returned.provider, returned.workspace_id, result["workers_moved"]) == ("claude", root_ws.id, 3)
    assert db.get_agent(successor.id).status == "paused"
    for task in (idle_task, assigned):
        worker = worker_for(task)
        assert (worker.provider, worker.parent_id) == ("claude", returned.id)
    worker = worker_for(busy_task)
    assert (worker.provider, worker.parent_id, worker.workspace_id) == ("claude", returned.id, busy_ws.id)
    assert_isolated()


@pytest.mark.parametrize("inside", [True, False])
def test_cli_moves_the_current_session(db, repo, monkeypatch, inside):
    from dataclasses import replace

    ws = _session(db, repo)
    def move(db, root_id, provider, now, *, billing_revision=None, by_agent=False):
        old = db.get_agent(root_id)
        successor = replace(old, id=f"{old.id}-next", provider=provider)
        db.add_agent(successor)
        return {"root_id": successor.id, "workers_moved": 0}

    monkeypatch.setattr(session_switch, "switch", move)
    monkeypatch.chdir(repo)
    if inside:
        _session(db, repo, root_id="other")
        monkeypatch.setenv("BRINDLE_AGENT_ID", "root")
        monkeypatch.setattr(session_switch, "targets", lambda *args: [
            {"provider": "codex", "available": True, "billing_revision": "free"}])
        monkeypatch.setattr(cli, "_outlive_terminal", lambda: None)
        monkeypatch.setattr("brindle.spawn.orphan", lambda argv: cli.switch_session_cmd(*argv[-3:]) or 0)
    else:
        monkeypatch.delenv("BRINDLE_AGENT_ID", raising=False)
        monkeypatch.setattr(agents, "find_running", lambda db, ws, profile: db.get_agent("root"))
    result = CliRunner().invoke(cli.app, ["switch", "codex"])
    assert result.exit_code == 0, result.output
    assert {a.id: a.provider for a in db.list_agents(ws.id)} == {
        "root": "claude", **({"other": "claude"} if inside else {}), "root-next": "codex",
    }


@pytest.mark.variant("a move to another provider: the old launch record would hold limits on the old model")
def test_a_moved_worker_drops_the_model_its_old_provider_launched(db, setup, monkeypatch):
    db.set_status("w1", "idle")
    db.record_agent_launch_model("w1", "claude-sonnet-5-6")
    monkeypatch.setattr(agents, "model_problem", lambda *a, **k: None)
    monkeypatch.setattr(agents, "spawn", REAL_SPAWN)
    monkeypatch.setattr(agents, "_launch", lambda db, a, ws, **kw: db.set_status(a.id, "processing"))
    move_paused_workers(db)
    # Limits and health then read the new route's model, not the old provider's.
    assert db.get_agent("w1").provider == "codex" and db.agent_launch_model("w1") is None
