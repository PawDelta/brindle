"""The native loop leading a session (docs/native-supervisor.md).

One test per part, each xfail until its worker fills the part in
(brindle.native.supervisor): the worker drops the marker with the stub."""

import time
from dataclasses import replace

import pytest

from brindle import autopilot, workspaces
from brindle.db import Agent
from brindle.native import runner, supervisor
from brindle.profiles import SUBSCRIPTION_TOKEN, load_profile
from brindle.providers import DELIVERY_NOTE

STUB = dict(strict=True, raises=NotImplementedError)


@pytest.fixture
def root(db, repo):
    """A native supervisor, "boss", leading an autopilot session."""
    ws = workspaces.adopt_root(db, str(repo))
    db.add_agent(Agent("boss", ws.id, "supervisor", "native", None, "interactive", "idle", "@0", None,
                       time.time(), headless=1))
    db.add_autopilot("boss")
    return ws


@pytest.mark.xfail(reason="tools part", **STUB)
def test_supervisor_tools_lists_and_calls_brindle_tools(db, root, monkeypatch):
    from brindle import mcp_server

    monkeypatch.setenv("BRINDLE_AGENT_ID", "boss")
    with supervisor.SupervisorTools("boss", server=mcp_server.mcp) as st:
        tools = {t.name: t for t in st.tools()}
        assert {"assign", "set_goal", "merge_workspace", "get_progress"} <= tools.keys()
        result = tools["get_progress"].run({})
    assert not result.is_error


@pytest.mark.xfail(reason="delivery part", **STUB)
def test_only_the_persons_message_unblocks_autopilot(db, root):
    autopilot.need_user(db, "boss", "Which database?", ask=True)
    db.enqueue("boss", "w1 finished: tests pass", "w1")
    db.enqueue("boss", "Use Postgres.", None)

    worker = supervisor.take_turn_input(db, "boss")
    assert worker is not None and not worker.person
    assert db.get_autopilot("boss").state == "blocked"
    person = supervisor.take_turn_input(db, "boss")
    assert person is not None and person.person and person.text.endswith("Use Postgres.")
    assert db.get_autopilot("boss").state == "running"
    assert supervisor.take_turn_input(db, "boss") is None


@pytest.mark.xfail(reason="turn end part", **STUB)
def test_turn_end_queues_one_nudge_while_the_goal_is_open(db, root, monkeypatch):
    autopilot.set_goal(db, "boss", "Settings page", [("API", "test -f api.txt", None)])
    monkeypatch.setattr(autopilot, "split_workers", lambda db, root_id, **kw: ([], []))

    reason = supervisor.end_turn(db, "boss")
    assert reason is not None
    assert db.pop_pending("boss").body == reason
    db.enqueue("boss", reason, None)          # still unread: never a second one on top
    assert supervisor.end_turn(db, "boss") is None


@pytest.mark.xfail(reason="prompt part", **STUB)
def test_system_prompt_is_the_supervisors_not_the_workers():
    prompt = supervisor.system_prompt("You lead this session.")
    assert prompt.startswith("You lead this session.")
    assert DELIVERY_NOTE in prompt
    assert runner.NATIVE_NOTE not in prompt


@pytest.mark.xfail(reason="permissions part", **STUB)
def test_supervisor_may_call_every_brindle_tool_but_not_everything():
    perms = supervisor.supervisor_permissions(None, ["Bash(git status:*)"], ["assign", "merge_workspace"])
    assert perms.decide("assign", {"task": "x"}) == "allow"
    assert perms.decide("Bash", {"command": "git status"}) == "allow"
    assert perms.decide("Bash", {"command": "rm -rf build"}) == "ask"


@pytest.mark.xfail(reason="launch part", **STUB)
def test_only_an_api_key_native_profile_can_lead(monkeypatch):
    monkeypatch.setenv("MY_KEY", "k")
    native = replace(load_profile("supervisor"), provider="native", base_url="http://h/v1", model="m",
                     api="openai", api_key_env="MY_KEY")
    assert supervisor.supervisor_problem(native) is None
    assert supervisor.supervisor_problem(replace(native, api_key_env=SUBSCRIPTION_TOKEN)) is not None
    assert supervisor.supervisor_problem(replace(native, base_url=None)) is not None
