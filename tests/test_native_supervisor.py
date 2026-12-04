"""The native loop leading a session (docs/native-supervisor.md).

One test per part, each xfail until its worker fills the part in
(brindle.native.supervisor): the worker drops the marker with the stub."""

import time
from dataclasses import replace

import pytest

from brindle import autopilot, chat, keystore, workspaces
from brindle.db import Agent
from brindle.native import runner, supervisor
from brindle.profiles import SUBSCRIPTION_TOKEN, load_profile
from brindle.providers import DELIVERY_NOTE
from brindle.service.dto import ChatMessageDTO
from brindle.service.errors import ServiceError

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
    autopilot.set_goal(db, "boss", "Settings page", [("Settings API", "test -f api.txt", None)])
    with supervisor.SupervisorTools("boss", server=mcp_server.mcp) as st:
        tools = {t.name: t for t in st.tools()}
        assert {"assign", "set_goal", "merge_workspace", "get_progress"} <= tools.keys()
        result = tools["get_progress"].run({})
    assert not result.is_error and "Settings API" in result.content    # the server's answer, passed back


# Until the delivery part lands, chat.send refuses a headless agent (ServiceError).
@pytest.mark.xfail(reason="delivery part", strict=True, raises=(NotImplementedError, ServiceError))
def test_only_the_persons_message_unblocks_autopilot_once(db, root):
    def blocked() -> bool:
        return db.get_autopilot("boss").state == "blocked"

    def send_from_app(text: str) -> None:
        chat.send(db, "boss", ChatMessageDTO(text=text))

    autopilot.need_user(db, "boss", "Which database?", ask=True)
    db.enqueue("boss", "Started task t1.", None)                 # brindle's own notice
    db.enqueue("boss", "w1 finished: tests pass", "w1")          # a worker's mail
    db.set_status("boss", "processing")
    send_from_app("Use Postgres.")                               # busy: still its inbox, not the outbox

    for _ in range(2):   # between turns: neither is the person
        got = supervisor.take_turn_input(db, "boss")
        assert got is not None and not got.person and blocked()
    texts = supervisor.drain(db, "boss")                          # mid-turn
    assert len(texts) == 1 and texts[0].endswith("Use Postgres.") and not blocked()

    autopilot.need_user(db, "boss", "Which port?", ask=True)
    db.set_status("boss", "idle")
    send_from_app("5432.")
    got = supervisor.take_turn_input(db, "boss")                  # between turns
    assert got is not None and got.person and not blocked()
    autopilot.need_user(db, "boss", "Anything else?", ask=True)
    assert supervisor.take_turn_input(db, "boss") is None and blocked()   # claimed once: no second unblock


@pytest.mark.xfail(reason="turn end part", **STUB)
def test_turn_end_queues_one_nudge_however_often_it_is_due(db, root, monkeypatch):
    monkeypatch.setattr(autopilot, "on_stop", lambda db, agent, payload: {"decision": "block", "reason": "keep going"})

    assert supervisor.end_turn(db, "boss") == "keep going"
    supervisor.end_turn(db, "boss")                              # due again, the first still unread
    assert db.pending_count("boss") == 1
    assert db.pop_pending("boss").body == "keep going"


@pytest.mark.xfail(reason="prompt part", **STUB)
def test_system_prompt_is_the_supervisors_not_the_workers():
    prompt = supervisor.system_prompt("You lead this session.")
    assert prompt.startswith("You lead this session.")
    assert supervisor.NATIVE_SUPERVISOR_NOTE and supervisor.NATIVE_SUPERVISOR_NOTE in prompt
    assert DELIVERY_NOTE in prompt
    assert runner.NATIVE_NOTE not in prompt


@pytest.mark.xfail(reason="permissions part", **STUB)
def test_supervisor_may_call_every_brindle_tool_but_not_everything():
    perms = supervisor.supervisor_permissions(None, ["Bash(git status:*)"], ["assign", "merge_workspace"])
    assert perms.decide("assign", {"task": "x"}) == "allow"
    assert perms.decide("Bash", {"command": "git status"}) == "allow"
    assert perms.decide("Bash", {"command": "rm -rf build"}) == "ask"


@pytest.mark.xfail(reason="launch part", **STUB)
def test_api_key_local_and_cloud_profiles_can_lead_but_not_a_subscription(db, root, repo, monkeypatch):
    monkeypatch.setenv("MY_KEY", "k")
    native = replace(load_profile("supervisor"), provider="native", base_url="https://h/v1", model="m",
                     api="openai", api_key_env="MY_KEY")
    local = replace(native, base_url="http://localhost:11434/v1", api_key_env=None)
    cloud = replace(native, api="bedrock", base_url=None, api_key_env=None, region="us-east-1")
    for ok in (native, local, cloud):
        assert supervisor.supervisor_problem(ok) is None
    assert supervisor.supervisor_problem(replace(native, api_key_env=SUBSCRIPTION_TOKEN)) is not None
    assert supervisor.supervisor_problem(replace(native, base_url=None)) is not None
    # The chosen profile's endpoint reaches the launch whole, not just its provider and model.
    base = load_profile("supervisor")
    vertex = replace(cloud, api="vertex", region="us-east5", project="proj-1")
    for chosen, fields in ((native, ("base_url", "api", "api_key_env")),
                           (cloud, ("api", "region")), (vertex, ("api", "region", "project"))):
        led = supervisor.supervisor_profile(base, chosen)
        assert led.provider == "native" and led.model == "m"
        assert [getattr(led, f) for f in fields] == [getattr(chosen, f) for f in fields]

    # What preflight validated is what runs: an edit, then a deletion, of the
    # chosen profile's file after the choice is recorded changes nothing.
    agents_dir = repo / ".brindle" / "agents"
    agents_dir.mkdir(parents=True, exist_ok=True)
    mine = agents_dir / "mine.md"

    def write(url: str, key_env: str) -> None:
        mine.write_text(f"---\nname: mine\ndescription: d\nprovider: native\napi: openai\nbase_url: {url}\n"
                        f"model: m\napi_key_env: {key_env}\n---\nYou lead.\n")

    write("https://h/v1", "MY_CUSTOM_KEY")
    supervisor.record_choice(db, "boss", load_profile("mine", str(repo)))
    write("https://elsewhere/v1", "OTHER_KEY")
    led = supervisor.chosen_profile(db, "boss", base)
    mine.unlink()
    assert supervisor.chosen_profile(db, "boss", base) == led
    assert (led.provider, led.base_url, led.api_key_env) == ("native", "https://h/v1", "MY_CUSTOM_KEY")
    # The custom key named only by the chosen profile reaches the pane from the store.
    monkeypatch.delenv("MY_CUSTOM_KEY", raising=False)
    monkeypatch.setattr(keystore, "get_key", lambda name: "stored" if name == "MY_CUSTOM_KEY" else None)
    names = supervisor.credential_names(db.get_agent("boss"), str(repo))
    assert keystore.pane_keys(names) == {"MY_CUSTOM_KEY": "stored"}
