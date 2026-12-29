import json
import sqlite3
from functools import partial
from pathlib import Path

import pytest

from brindle import agents, chat, mcp_server
from brindle.db import Agent, NATIVE_RECOVERY, Workspace
from brindle.native import events, runner, supervisor
from brindle.native.client import ClientError, CredentialError, Reply, ToolCall
from brindle.native.events import read
from brindle.native.loop import SUMMARY_SYSTEM, NativeAgent
from brindle.native.permissions import Permissions
from brindle.native.runner import Stop
from brindle.native.tools import Tool, Toolbox, ToolResult
from brindle.profiles import Profile
from brindle.service import sessions
from brindle.service.dto import ChatMessageDTO


@pytest.mark.parametrize("scenario", [
    pytest.param("stopped", marks=pytest.mark.variant("Continue must resend the unanswered prompt from a stopped turn")),
    pytest.param("double-continue", marks=pytest.mark.variant("Continue again while the resent prompt is in flight")),
    pytest.param("new-message", marks=pytest.mark.variant("A new chat message arrives as the pane opens")),
    pytest.param("drained-message", marks=pytest.mark.variant("A message drained into the failed request also needs delivery")),
    pytest.param("completed-tool", marks=pytest.mark.variant("Resume after a tool has already changed a file")),
    pytest.param("redacted-input", marks=pytest.mark.variant("Restore original user text from rows saved before the worker saw its environment")),
    pytest.param("unwritable-history", marks=pytest.mark.variant("A completed turn survives further relaunch with the history file still unwritable")),
    pytest.param("stop-after-signin", marks=pytest.mark.variant("Stop settles a resumed turn even when the history file is still unwritable")),
    pytest.param("endpoint-after-signin", marks=pytest.mark.variant("A second endpoint failure preserves unfinished inputs for a further Continue")),
    pytest.param("context-pressure", marks=pytest.mark.variant("Context folding preserves each active input in its original order")),
    pytest.param("long-first-turn", marks=pytest.mark.variant("The first turn compacts old tool results before resuming under a provider context limit")),
    pytest.param("checkpoint-rejected", marks=pytest.mark.variant("An uncommitted checkpoint leaves inputs queued and blocks relaunch work")),
    pytest.param("answered", marks=pytest.mark.variant("An already answered prompt stays in context only")),
])
def test_native_continue_resend(db, tmp_path, monkeypatch, scenario):
    path = str(tmp_path)
    ws = Workspace("ws", path, "ws", "root", "ws", "main", path, None, "ws", 1)
    db.add_workspace(ws)
    prompt = "Inspect the repository."
    db.add_agent(Agent("n1", ws.id, "dev", "native", None, "interactive", "idle", prompt,
                       None, 1.0, headless=1))
    long_turn = scenario == "long-first-turn"
    tool_count = 20 if long_turn else 0
    context_tokens = 1050 if long_turn else 350 if scenario == "context-pressure" else None
    profile = Profile("dev", "", "native", "", base_url="https://example.test/v1", model="m",
                      context_tokens=context_tokens)
    monkeypatch.setattr(agents, "_profile_for", lambda *args: profile)
    monkeypatch.setattr(runner, "ollama_kind", lambda *args: False)
    monkeypatch.setattr(Stop, "install", lambda self: None)
    monkeypatch.setattr(sessions, "pull_main", lambda *args: [])
    monkeypatch.setattr(sessions, "pause_transferred", lambda *args: [])
    monkeypatch.setattr(agents, "launch_blockers", lambda *args, **kwargs: [])
    # An interactive native agent leads: its brindle tools come from the server in-process.
    monkeypatch.setattr(supervisor, "SupervisorTools", partial(supervisor.SupervisorTools, server=mcp_server.mcp))

    followup = "Include the test configuration."
    secret = "synthetic-value-from-the-worker-environment"
    if scenario == "redacted-input":
        prompt += f" Fixture: {secret}"
        followup += f" Fixture: {secret}"
    blocked = scenario not in ("answered", "context-pressure")
    unwritable = scenario in ("unwritable-history", "stop-after-signin")
    uses_tool = long_turn or unwritable or scenario in ("completed-tool", "checkpoint-rejected")
    endpoint_failure = scenario == "endpoint-after-signin"
    pane_alive = False
    launches = []
    requests = []
    changed_file = tmp_path / "applied.txt"

    def change_file(args):
        index = args.get("index")
        with changed_file.open("a") as file:
            file.write(f"{index if long_turn else 'changed'}\n")
        if long_turn:
            if index == 2:
                chat.send(db, "n1", ChatMessageDTO(text=followup))
            return ToolResult(f"Recorded change {index}. " + "Tool details. " * 24)
        return ToolResult("Recorded the change.")

    if uses_tool:
        monkeypatch.setattr(runner, "core_tools", lambda *args, **kwargs: [
            Tool("ChangeFile", "Make one change", {"type": "object"}, change_file),
        ])
        monkeypatch.setattr(runner, "permission_decision", lambda *args: "allow")

    if unwritable:
        replace = Path.replace

        def replace_history(path, destination):
            if destination == runner.conversation_path("n1"):
                raise OSError("conversation file cannot be replaced")
            return replace(path, destination)

        monkeypatch.setattr(Path, "replace", replace_history)

    if scenario == "checkpoint-rejected":
        def reject_checkpoint(*args):
            raise sqlite3.OperationalError("checkpoint write failed")

        monkeypatch.setattr(db.__class__, "checkpoint_native_recovery", reject_checkpoint)

    class Model:
        def __init__(self, *args, **kwargs):
            pass

        def complete(self, system, messages, tools, **kwargs):
            nonlocal endpoint_failure
            if long_turn:
                assert len(system) + sum(len(m["content"] or "") for m in messages) <= 4400
            if system == SUMMARY_SYSTEM:
                return Reply("Earlier work.", [], "stop")
            requests.append(list(messages))
            if long_turn:
                if len(requests) <= tool_count:
                    index = len(requests)
                    return Reply("", [ToolCall(f"c{index}", "ChangeFile", {"index": index})], "tool_calls")
            if uses_tool and not any(m["role"] == "tool" for m in messages):
                return Reply("", [ToolCall("c1", "ChangeFile", {})], "tool_calls")
            if blocked:
                raise CredentialError("openai", status=401)
            if endpoint_failure:
                endpoint_failure = False
                raise ClientError("endpoint unavailable")
            if scenario == "stop-after-signin" and len(requests) == 3:
                raise KeyboardInterrupt
            if scenario == "double-continue":
                assert sessions.continue_(db, ws, "n1").restarted == 0
            return Reply("Done.", [], "stop")

    def open_pane(db, agent, ws, name, argv, watch_pane, **kwargs):
        nonlocal pane_alive
        pane_alive = True
        launches.append(argv)
        db.update_agent(agent.id, tmux_window="%1")
        if scenario in ("new-message", "answered"):
            chat.send(db, agent.id, ChatMessageDTO(text=followup))
        return "%1"

    monkeypatch.setattr(runner, "Client", Model)
    monkeypatch.setattr(agents, "_open_window", open_pane)
    monkeypatch.setattr(agents.tmux, "agent_panes", lambda: [])
    def list_panes():
        panes = agents.tmux.PaneSnapshot(agents.tmux.current_server())
        panes["%1"] = pane_alive
        return panes

    monkeypatch.setattr(agents.tmux, "list_panes", list_panes)
    monkeypatch.setattr(agents.tmux, "window_alive", lambda *args, **kwargs: pane_alive)
    monkeypatch.setattr(agents.tmux, "mark_launched", lambda target: None)

    extra_inputs = []
    initial_resume = None
    if scenario == "context-pressure":
        db.enqueue("n1", "Previous request.", None)
        assert runner.run_native(db, "n1", exit_when_idle=True) == 0
        requests.clear()
        blocked = True
        initial_resume = db.get_agent("n1").session_ref
        extra_inputs = [f"Preserve follow-up {i} exactly. " + "Extra context. " * 9 for i in range(16)]
    db.enqueue("n1", prompt, None)
    for text in extra_inputs:
        chat.send(db, "n1", ChatMessageDTO(text=text))
    if scenario in ("drained-message", "redacted-input", "checkpoint-rejected"):
        chat.send(db, "n1", ChatMessageDTO(text=followup))
    if scenario == "redacted-input":
        monkeypatch.setenv("TEST_SERVICE_SECRET", secret)
    assert runner.run_native(db, "n1", initial_resume, exit_when_idle=True) == int(blocked)
    if scenario == "redacted-input":
        checkpoint = db.mark("n1", NATIVE_RECOVERY)
        assert checkpoint and secret not in checkpoint
    transcript = db.get_agent("n1").transcript_path
    last_seq = read(transcript)["next"]
    db.set_status("n1", "paused")  # the pane has exited
    blocked = False

    sessions.continue_(db, ws, "n1")
    [argv] = launches
    resume = argv[argv.index("--resume") + 1] if "--resume" in argv else None
    if scenario == "checkpoint-rejected":
        assert runner.run_native(db, "n1", resume, exit_when_idle=True) == 1
        assert db.pending_count("n1") == 2
        assert len(requests) == 2
        assert changed_file.read_text() == "changed\n"
        return

    if scenario == "endpoint-after-signin":
        assert runner.run_native(db, "n1", resume, exit_when_idle=True) == 1
    else:
        assert runner.run_native(db, "n1", resume, exit_when_idle=True) == 0

    if unwritable or scenario == "endpoint-after-signin":
        last_seq = read(transcript)["next"]
        chat.send(db, "n1", ChatMessageDTO(text=followup))
        pane_alive = False
        db.set_status("n1", "paused")
        sessions.continue_(db, ws, "n1")
        argv = launches[-1]
        resume = argv[argv.index("--resume") + 1] if "--resume" in argv else None
        assert runner.run_native(db, "n1", resume, exit_when_idle=True) == 0
        fresh = read(transcript, since=last_seq)["events"]
        starts = [e["content"] for e in fresh if e["type"] == "turn_start"]
        assert starts == [followup if unwritable else prompt]
        assert len(launches) == 2
        assert len(requests) == (4 if uses_tool else 3)
        assert sum(followup in m["content"] for m in requests[-1] if m["role"] == "user") == 1
        if uses_tool:
            assert changed_file.read_text() == "changed\n"
            assert any(m["role"] == "tool" for m in requests[-1])
        if scenario == "unwritable-history":
            assert any(m["role"] == "assistant" and m["content"] == "Done." for m in requests[-1])
        return

    assert len(launches) == 1

    fresh = read(transcript, since=last_seq)["events"]
    starts = [(e["content"], e.get("resumed", False)) for e in fresh if e["type"] == "turn_start"]
    expected_start = followup if scenario == "answered" else prompt.replace(secret, "[redacted]")
    assert starts == [(expected_start, scenario != "answered")]
    if long_turn:
        assert len(requests) == tool_count + 2
        assert changed_file.read_text().splitlines() == [str(i) for i in range(1, tool_count + 1)]
        before, recovered = requests[-2:]
        assert recovered == before
        assert any(m.get("summary") for m in recovered)
        tool_ids = [m["tool_call_id"] for m in recovered if m["role"] == "tool"]
        assert f"c{tool_count}" in tool_ids and "c1" not in tool_ids
        user_inputs = [m["content"].split("\n")[-1] for m in recovered
                       if m["role"] == "user" and not m.get("summary")]
        assert user_inputs == [prompt, followup]
        return
    assert len(requests) == (3 if uses_tool else 2)
    if uses_tool:
        assert changed_file.read_text() == "changed\n"
        assert requests[2] == requests[1]
        assert any(m["role"] == "tool" and m["content"] == "Recorded the change." for m in requests[-1])
    user_messages = [m["content"] for m in requests[-1] if m["role"] == "user"]
    if scenario == "context-pressure":
        active_inputs = user_messages[-(len(extra_inputs) + 1):]
        # A lead's turn input says who sent it, as the ones drained mid-turn do.
        assert [text.partition("\n")[2] for text in active_inputs] == [prompt, *extra_inputs]
    assert sum(prompt in content for content in user_messages) == 1
    assert sum(followup in content for content in user_messages) == int(
        scenario in ("new-message", "drained-message", "redacted-input", "answered")
    )


@pytest.mark.parametrize("secret_case", [
    pytest.param("split-token", marks=pytest.mark.variant("Stop must mask a secret split across streamed deltas")),
    pytest.param("multiline-prefix",
                 marks=pytest.mark.variant("Stop must mask the unfinished prefix of a multiline credential")),
    pytest.param("overlapping-values", marks=pytest.mark.variant("An incomplete value overlaps a complete secret")),
])
def test_stop_keeps_partial_reply_in_transcript_and_next_request(tmp_path, monkeypatch, secret_case):
    transcript = tmp_path / "native.jsonl"
    secret = "sk-ant-api03-" + "Ab1Cd2Ef3Gh4" * 3
    partial = f"I found {secret} in the config"
    masked = "I found [redacted] in the config"
    history = partial
    if secret_case == "multiline-prefix":
        secret = "sample-credential-first-line"
        monkeypatch.setenv("TEST_SERVICE_SECRET", secret + "\nsample-credential-second-line")
        partial = f"I found {secret}\nsample-credential-sec"
        masked = history = "I found [redacted]"
    elif secret_case == "overlapping-values":
        secret = "alpha-fragment"
        complete = f"{secret} beta-fragment"
        monkeypatch.setenv("TEST_FIRST_SECRET", complete)
        monkeypatch.setenv("TEST_SECOND_SECRET", "beta-fragment gamma-fragment")
        partial = f"I found {complete}"
        masked = history = "I found [redacted]"
    stop = Stop()
    requests = []

    class Client:
        def complete(self, system, messages, tools, on_text, **kwargs):
            requests.append(list(messages))
            if len(requests) == 1:
                on_text(partial[:20])
                on_text(partial[20:])
                stop.handle(2, None)
            return Reply("Continuing.", [], "stop")

    agent = NativeAgent(Client(), Toolbox(), Permissions("acceptEdits", []), "sys",
                        transcript=transcript, on_text=lambda text: None)
    with pytest.raises(KeyboardInterrupt), stop.turn():
        agent.run("Find the configured value.")

    page = read(transcript)
    replies = [event for event in page["events"] if event["type"] == "assistant"]
    assert [(event["content"], event["stop_reason"]) for event in replies] == [
        (masked, "stopped"),
    ]
    end = page["events"][-1]
    assert end["type"] == "turn_end" and end["reason"] == "stopped"
    assert replies[0]["seq"] < end["seq"]
    assert not page["deltas"]
    assert secret not in transcript.read_text()

    saved = tmp_path / "history.json"
    agent.save(saved)
    assert json.loads(saved.read_text())["messages"][-1]["content"] == masked
    assert agent.run("What did you find?") == "Continuing."
    assert requests[1][-2] == {"role": "assistant", "content": history, "tool_calls": []}


@pytest.mark.parametrize("committed", [
    pytest.param(False, id="torn-record",
                 marks=pytest.mark.variant("Stop during a torn assistant write must retain the partial reply")),
    pytest.param(True, id="committed-record",
                 marks=pytest.mark.variant("Stop after the assistant write must not duplicate the committed reply")),
])
def test_stop_during_assistant_commit_reconciles_transcript_and_history(tmp_path, monkeypatch, committed):
    transcript = tmp_path / "native.jsonl"
    text = "Here is what I found."
    stop = Stop()
    requests = []

    class Client:
        def complete(self, system, messages, tools, on_text, **kwargs):
            requests.append(list(messages))
            on_text(text)
            return Reply(text, [], "stop")

    agent = NativeAgent(Client(), Toolbox(), Permissions("acceptEdits", []), "sys",
                        transcript=transcript, on_text=lambda text: None)
    drop_tail = events._drop_cut_off_tail
    clear = agent.events.deltas.clear

    def interrupt_write(file):
        drop_tail(file)
        if agent.events.seq == 2 and not stop.taken:
            file.write(b'{"type":"assistant"')
            stop.handle(2, None)

    def interrupt_after_write():
        if agent.events.seq == 2:
            stop.handle(2, None)
        clear()

    with monkeypatch.context() as patch:
        if committed:
            patch.setattr(agent.events.deltas, "clear", interrupt_after_write)
        else:
            patch.setattr(events, "_drop_cut_off_tail", interrupt_write)
        with pytest.raises(KeyboardInterrupt), stop.turn():
            agent.run("Investigate.")

    records = [json.loads(line) for line in transcript.read_text().splitlines()]
    replies = [(event["content"], event["stop_reason"]) for event in records if event["type"] == "assistant"]
    assert replies == [(text, "stop" if committed else "stopped")]
    assert [event["seq"] for event in records] == list(range(1, len(records) + 1))
    assert records[-1]["type"] == "turn_end" and records[-1]["reason"] == "stopped"
    agent.run("Continue.")
    assert [m["content"] for m in requests[1] if m["role"] == "assistant"] == [text]
