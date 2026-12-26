"""The native loop leading a session (docs/native-supervisor.md).

One test per part (brindle.native.supervisor), New session's start of a
native lead, and one end to end: a scripted endpoint leading a session."""

import json
import time
from dataclasses import replace
from functools import partial
from pathlib import Path

import pytest

from brindle import agents, autopilot, chat, config, keystore, pipeline, visual_offers, workspaces
from brindle.db import Agent, Workspace
from brindle.native import events, runner, supervisor
from brindle.native.client import Reply, ToolCall
from brindle.native.tools import Tool, ToolResult
from brindle.pro import managed_models
from brindle.pro.managed_models import Managed
from brindle.pro.team_policy import Access, ProviderConfig
from brindle.profiles import SUBSCRIPTION_TOKEN, Profile, load_profile
from brindle.providers import DELIVERY_NOTE
from brindle.service import sessions
from brindle.service.dto import ChatMessageDTO
from brindle.service.routing import RoutingPolicy
from portable import exists


@pytest.fixture
def root(db, repo):
    """A native supervisor, "boss", leading an autopilot session."""
    ws = workspaces.adopt_root(db, str(repo))
    db.add_agent(Agent("boss", ws.id, "supervisor", "native", None, "interactive", "idle", "@0", None,
                       time.time(), headless=1))
    db.add_autopilot("boss")
    return ws


@pytest.mark.variant("a malformed supervisor tool call must return a tool error through MCP")
def test_supervisor_tools_lists_and_calls_brindle_tools(db, root, monkeypatch):
    from brindle import mcp_server

    monkeypatch.setenv("BRINDLE_AGENT_ID", "boss")
    autopilot.set_goal(db, "boss", "Settings page", [("Settings API", exists("api.txt"), None)])
    with supervisor.SupervisorTools("boss", server=mcp_server.mcp) as st:
        tools = {t.name: t for t in st.tools()}
        assert {"assign", "set_goal", "merge_workspace", "get_progress"} <= tools.keys()
        assert {"goal", "milestones"} <= set(tools["set_goal"].spec().parameters["required"])
        result = tools["get_progress"].run({})
        invalid = tools["set_goal"].run({})
    assert not result.is_error and "Settings API" in result.content    # the server's answer, passed back
    assert invalid.is_error and invalid.content


def test_lead_tools_see_brindle_key(db, root, repo, monkeypatch):
    from brindle import mcp_server, tmux

    profiles = repo / ".brindle" / "agents"
    profiles.mkdir(parents=True, exist_ok=True)
    (profiles / "key-worker.md").write_text(
        "---\nname: key-worker\nprovider: native\napi: anthropic\n"
        "base_url: https://api.anthropic.com\nmodel: example\n"
        "api_key_env: ANTHROPIC_API_KEY\n---\nWorker.\n"
    )
    monkeypatch.setenv("BRINDLE_AGENT_ID", "boss")
    # Model stdio's filtered environment and the environment inherited by the worker pane.
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.setattr(tmux, "inherited_env", lambda session: {"ANTHROPIC_API_KEY": "test-key"})
    monkeypatch.setattr(agents, "_open_window", lambda *a, **kw: "%1")
    monkeypatch.setattr(agents, "_detach", lambda *a, **kw: None)
    monkeypatch.setattr(tmux, "mark_launched", lambda pane: None)
    monkeypatch.setattr(runner, "ollama_kind", lambda *a: False)
    monkeypatch.setattr(runner.Client, "complete", lambda *a, **kw: Reply("ok", [], "stop"))

    with supervisor.SupervisorTools("boss", server=mcp_server.mcp) as st:
        assign = next(tool for tool in st.tools() if tool.name == "assign")
        result = assign.run({"agent_profile": "key-worker", "task": "Build the settings page", "isolate": False})

    [task] = db.list_tasks(root.repo_root)
    assert task.state == "started", result.content
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")  # the worker runner inherits the pane environment
    db.set_result(task.agent_id, "Done")
    assert runner.run_native(db, task.agent_id, exit_when_idle=True) == 0

    transcript = Path(db.get_agent(task.agent_id).transcript_path)
    [turn] = [e for e in map(json.loads, transcript.read_text().splitlines()) if e["type"] == "turn_start"]
    assert "Build the settings page" in turn["content"]
    assert turn.get("sender") == "supervisor agent boss"


def test_only_the_persons_message_unblocks_autopilot_once(db, root, monkeypatch):
    monkeypatch.setenv("BRINDLE_VISUALS", "1")
    config.set_user("visuals", "on")

    def blocked() -> bool:
        return db.get_autopilot("boss").state == "blocked"

    def send_from_app(text: str) -> None:
        chat.send(db, "boss", ChatMessageDTO(text=text))

    autopilot.need_user(db, "boss", "Which database?", ask=True)
    db.enqueue("boss", "Started task t1.", None)                 # brindle's own notice
    db.enqueue("boss", "w1 finished: tests pass", "w1")          # a worker's mail
    db.set_status("boss", "processing")
    visual_offers.offer(db, db.get_agent("boss"), "Which layout?", "layout")   # the running turn's offer
    send_from_app("Use Postgres.")                               # busy: still its inbox, not the outbox

    for _ in range(2):   # between turns: neither is the person
        got = supervisor.take_turn_input(db, "boss")
        assert got is not None and not got.person and blocked()
    texts = supervisor.drain(db, "boss")                          # mid-turn
    assert len(texts) == 1 and texts[0].endswith("Use Postgres.") and not blocked()
    assert visual_offers.current(db, "boss") is not None          # sent mid-turn: it answers no offer

    autopilot.need_user(db, "boss", "Which port?", ask=True)
    db.set_status("boss", "idle")
    send_from_app("5432.")
    got = supervisor.take_turn_input(db, "boss")                  # between turns
    assert got is not None and got.person and not blocked()
    assert visual_offers.current(db, "boss") is None
    autopilot.need_user(db, "boss", "Anything else?", ask=True)
    assert supervisor.take_turn_input(db, "boss") is None and blocked()   # claimed once: no second unblock


@pytest.mark.variant("bug 8: notices and worker mail must retain their sender in the drawn session")
def test_lead_notice_records_sender(db, root, monkeypatch):
    """The drawn view gets the sender and full report while the lead receives its preview."""
    from test_native_cloud import FakeOpener, as_json
    from test_native_loop import openai_reply

    monkeypatch.setattr(runner, "ollama_kind", lambda endpoint, *a: False)
    monkeypatch.setenv("BRINDLE_AGENT_ID", "boss")
    monkeypatch.setattr(supervisor, "SupervisorTools", lambda *a, **kw: _NoTools())
    monkeypatch.setattr(autopilot, "on_stop", lambda db, agent, payload: None)
    db.add_workspace(Workspace("wsw", root.repo_root, "wsw", "worktree", "feat/farewell", "main", root.repo_root,
                               None, "wsw", 1))
    db.add_agent(Agent("w1", "wsw", "developer", "native", "boss", "assign", "done", "@1", None, time.time() - 85))
    opener = FakeOpener(*(as_json(openai_reply("ok")) for _ in range(4)))
    monkeypatch.setattr("brindle.native.client._opener", opener)
    supervisor.record_choice(db, "boss", replace(
        load_profile("supervisor"), provider="native", api="openai", base_url="https://model.example/v1",
        model="tiny", api_key_env=None))
    report = "Assigned task finished on branch `feat/farewell` (workspace abcd1234): Farewell added.\n\n" + "A longer report. " * 30
    kept = db.enqueue_held("boss", report, "w1")
    db.mark_delivered(kept)
    preview = agents.one_line(db, kept, report, "w1")
    question = "Should the farewell go to stdout or stderr?"
    worker = db.get_agent("w1")

    def report_then_merge():
        # The pipeline's merge note carries the report (pipeline._tell, as _finish_locked sends it;
        # the lead's process isn't up, so it goes to its inbox), then the merge removes the
        # worktree, and the worker with it, before the lead reads it.
        with monkeypatch.context() as m:
            m.setattr(agents, "is_alive", lambda *a: False)
            pipeline._tell(db, "boss", preview, "w1", reported_at=worker.created_at + 85)
        db.delete_workspace("wsw")

    # One at a time, so each starts a turn (queued together, the rest arrive mid-turn).
    for queue in (lambda: db.enqueue("boss", "Started worker w1.", None),      # brindle's own notice
                  lambda: db.enqueue("boss", question, "w1"),                # a worker's question
                  report_then_merge,
                  lambda: supervisor.queue_person_message(db, "boss", "How is it going?")):
        queue()
        assert supervisor.run_supervisor(db, "boss", exit_when_idle=True) == 0

    lines = open(db.get_agent("boss").transcript_path, encoding="utf-8").read().splitlines()
    starts = [e for e in map(json.loads, lines) if e["type"] == "turn_start"]
    # The worker's row went with its worktree, so the last sender is only its id now...
    assert [e.get("sender") for e in starts] == ["brindle", "developer agent w1", "agent w1", supervisor.PERSON_SENDER]
    assert starts[2]["display_content"] == report
    # ...but the report still credits it, as recorded when it was sent; its question credits no one.
    assert [e.get("worker") for e in starts] == [
        None, None, {"who": "developer", "branch": "feat/farewell", "seconds": 85}, None]
    # What the model reads still carries the delivery line, unchanged.
    assert [json.loads(r.data)["messages"][-1]["content"] for r in opener.requests] == [
        f"{supervisor._lead(s)}\n{body}" for s, body in
        [("brindle", "Started worker w1."), ("developer agent w1", question), ("agent w1", preview),
         (None, "How is it going?")]]


@pytest.mark.variant("a report delivered late must still credit the worker up to when it reported")
def test_report_credit_times_the_worker_to_its_report_not_its_delivery(db, root, monkeypatch):
    """A worker's credit runs from its start to brindle receiving its report: a report delivered
    late (outbox recovery), or merged long after its review began, isn't credited the wait."""
    clock = {"now": 1000.0}
    monkeypatch.setattr(time, "time", lambda: clock["now"])
    monkeypatch.setattr(agents, "is_alive", lambda *a: False)    # the lead's inbox holds what it's told
    ws = Workspace("wsw", root.repo_root, "wsw", "worktree", "feat/farewell", "main", root.repo_root, None, "wsw", 1)
    db.add_workspace(ws)
    db.add_agent(Agent("w1", "wsw", "developer", "native", "boss", "assign", "done", "@1", None, 1000.0))
    boss = db.get_agent("boss")

    def receive(at: float, text: str) -> int:
        clock["now"] = at
        row = db.outbox_receive("w1", text, text)
        db.outbox_accept(row["id"], "w1", text)
        return row["id"]

    # Received at 85s; delivered to the lead only at 300s.
    first = receive(1085.0, "Farewell added.")
    clock["now"] = 1300.0
    assert db.outbox_deliver(first, message=agents._report_message(db, boss, "Farewell added.", "w1"))
    # Received at 400s; its review claimed at 500s; merged at 700s.
    second = receive(1400.0, "Fixed the double farewell.")
    clock["now"] = 1500.0
    assert db.outbox_deliver(second, agent_fields={"pipeline": "reviewing", "reviewing_since": 1500.0})
    clock["now"] = 1700.0
    monkeypatch.setattr(pipeline, "_try_merge", lambda *a: "Merged feat/farewell into main.")
    monkeypatch.setattr(pipeline, "_still_in_use", lambda db, ws: "its worker is still open")
    pipeline._finish_locked(db, db.get_agent("w1"), ws, None)

    credits = []
    while (got := supervisor.take_turn_input(db, "boss")) is not None:
        credits.append(got.source.worker and got.source.worker["seconds"])
    assert credits == [85, 400]


@pytest.mark.variant("a brindle-generated follow-up must not fold a visual offer into the lead turn")
def test_native_lead_claims_a_generated_follow_up_without_folding_visuals(db, root, monkeypatch):
    """A message brindle sends a native lead for the person with fold_visuals=False (a visual's
    answer or dismissal, visuals.answer/dismiss) closes none of their open decisions when the
    lead's runner claims it; the person's own pick still does."""
    from brindle import visuals

    monkeypatch.setenv("BRINDLE_VISUALS", "1")
    monkeypatch.setattr(visual_offers, "consume", lambda c, root, kind: None)
    monkeypatch.setattr(agents, "is_alive", lambda agent, panes=None: True)
    monkeypatch.setattr(time, "time", lambda: 200.0)
    v = visuals.publish(db, db.get_agent("boss"), "Release", "<p>x</p>", "Which label?",
                        [{"id": "A", "label": "Tag first"}, {"id": "B", "label": "Gate on CI"}])
    monkeypatch.setattr(time, "time", lambda: 300.0)

    agents.send_message(db, "boss", "Tag first", person=True, fold_visuals=False)
    assert supervisor.take_turn_input(db, "boss").person
    assert visuals.to_dto(db, visuals.get(db, v["id"]))["answered_in_chat"] is False

    def person_turn():
        return db.conn.execute("SELECT COALESCE(MAX(turn),0) FROM visual_person_turns WHERE root_id='boss'").fetchone()[0]

    # A visual answer counts as input. Accepting an offer queues the
    # supervisor's own question, which must not count as another chat turn.
    assert person_turn() == 1
    monkeypatch.setattr(visual_offers.config, "visuals_setting", lambda: "on")
    offer = visual_offers.offer(db, db.get_agent("boss"), "Which layout?", "layout")
    visual_offers.resolve(db, "boss", offer["id"], True)
    assert supervisor.take_turn_input(db, "boss").person
    assert person_turn() == 1

    # A plan decision carries the person's identity, but its generated text
    # is not a chat reply to an unrelated visual.
    with db.tx() as c:
        mid = db.enqueue("boss", "Tag first", supervisor.PERSON_SENDER)
        c.execute("INSERT INTO plan_messages (message_id) VALUES (?)", (mid,))
    assert supervisor.take_turn_input(db, "boss").person
    assert visuals.to_dto(db, visuals.get(db, v["id"]))["answered_in_chat"] is False

    agents.send_message(db, "boss", "Tag first", person=True)
    assert supervisor.take_turn_input(db, "boss").person
    assert visuals.to_dto(db, visuals.get(db, v["id"]))["answered_in_chat"] is True


def test_worker_inbox_keeps_who_sent_each_message(db, root, monkeypatch):
    """Both the model and the drawn view distinguish app messages from pipeline tasks."""
    db.add_workspace(Workspace("wsw", root.repo_root, "wsw", "worktree", "feat/farewell", "main", root.repo_root,
                               None, "wsw", 1))
    db.add_agent(Agent("w1", "wsw", "developer", "native", "boss", "assign", "idle", "@1", None, time.time(),
                       headless=1))
    monkeypatch.setattr(agents, "is_alive", lambda agent: True)
    monkeypatch.setattr(agents, "_profile_for", lambda *a: Profile(
        "developer", "", "native", "", api="openai", base_url="https://model.example/v1", model="tiny"))
    monkeypatch.setattr(runner, "ollama_kind", lambda *a: False)
    monkeypatch.setattr(runner, "permission_decision", lambda *a: "allow")

    def look(args):   # the person writes while the worker is busy: drained into this turn
        sessions.send(db, "w1", "Keep it on stderr.")
        return ToolResult("looked")

    monkeypatch.setattr(runner, "core_tools", lambda *a, **kw: [Tool("Look", "Look", {"type": "object"}, look)])
    read = []

    class Model:
        def __init__(self, *a, **kw):
            pass

        def complete(self, system, messages, tools, **kw):
            read.append(messages[-1]["content"])
            if len(read) == 1:
                return Reply("", [ToolCall("c1", "Look", {})], "tool_calls")
            return Reply("Done.", [], "stop")

    monkeypatch.setattr(runner, "Client", Model)
    task = "Merging brindle/session-71 into feat/farewell conflicts in app.py. Resolve it."
    db.set_result("w1", "Done")                                # reported: no reminder turns
    agents.send_message(db, "w1", task, sender_id=None)      # as pipeline sends a conflict task
    assert runner.run_native(db, "w1", exit_when_idle=True) == 0
    sessions.send(db, "w1", "Why stderr?")                     # the person, between turns
    assert runner.run_native(db, "w1", exit_when_idle=True) == 0

    log = events.read(db.get_agent("w1").transcript_path)["events"]
    said = [(e["type"], e.get("sender")) for e in log if e["type"] == "turn_start" or e.get("kind") == "message"]
    assert said == [("turn_start", "brindle"), ("note", supervisor.PERSON_SENDER), ("turn_start", supervisor.PERSON_SENDER)]
    lead = "brindle delivered this message from the person running brindle:\n"
    assert read == [task, lead + "Keep it on stderr.", lead + "Why stderr?"]


class _NoTools:
    """A lead with no brindle tools: the test needs only its turns."""

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def tools(self):
        return []


def test_turn_end_queues_one_nudge_however_often_it_is_due(db, root, monkeypatch):
    monkeypatch.setattr(autopilot, "on_stop", lambda db, agent, payload: {"decision": "block", "reason": "keep going"})
    db.add_permission_request("boss", "unfinished", "Bash", "Pending approval")

    assert supervisor.end_turn(db, "boss") == "keep going"
    assert not db.permission_requests_of("boss")
    assert supervisor.end_turn(db, "boss") is None                # the first nudge is still unread
    assert db.pending_count("boss") == 1
    assert db.pop_pending("boss").body == "keep going"
    assert supervisor.end_turn(db, "boss") == "keep going"        # a later turn can nudge again


@pytest.mark.variant("allowing supervisor tools must not loosen permission checks for other tools")
def test_supervisor_may_call_every_brindle_tool_but_not_everything():
    perms = supervisor.supervisor_permissions(None, ["Bash(git status:*)"], ["assign", "merge_workspace"])
    assert perms.decide("assign", {"task": "x"}) == "allow"
    assert perms.decide("Bash", {"command": "git status"}) == "allow"
    assert perms.decide("Bash", {"command": "rm -rf build"}) == "ask"
    # A mode that denies keeps denying what isn't brindle's: the tools loosen nothing else.
    strict = supervisor.supervisor_permissions("dontAsk", [], ["assign"])
    assert (strict.decide("assign", {}), strict.decide("Write", {"path": "x"})) == ("allow", "deny")


def test_api_key_local_and_cloud_profiles_can_lead_but_not_a_subscription(db, root, repo, monkeypatch):
    key = {"MY_KEY": "k"}
    native = replace(load_profile("supervisor"), provider="native", base_url="https://h/v1", model="m",
                     api="openai", api_key_env="MY_KEY")
    local = replace(native, base_url="http://localhost:11434/v1", api_key_env=None)
    cloud = replace(native, api="bedrock", base_url=None, api_key_env=None, region="us-east-1")
    for ok, credentials in ((native, key), (local, {}), (cloud, {})):
        assert supervisor.supervisor_problem(ok, credentials) is None
    assert supervisor.supervisor_problem(native, {}) is not None       # its key isn't among the launch's
    assert supervisor.supervisor_problem(replace(native, api_key_env=SUBSCRIPTION_TOKEN),
                                         {SUBSCRIPTION_TOKEN: "t"}) is not None
    assert supervisor.supervisor_problem(replace(native, base_url=None), key) is not None
    # The chosen profile's endpoint reaches the launch whole, not just its provider and model.
    base = load_profile("supervisor")
    vertex = replace(cloud, api="vertex", region="us-east5", project="proj-1")
    for chosen, fields in ((native, ("base_url", "api", "api_key_env")),
                           (cloud, ("api", "region")), (vertex, ("api", "region", "project"))):
        led = supervisor.supervisor_profile(base, chosen)
        assert led.provider == "native" and led.model == "m"
        assert [getattr(led, f) for f in fields] == [getattr(chosen, f) for f in fields]

    # What preflight validated is what runs, through the runner's own lookup
    # (agents._profile_for), under the org's real policy: an edit to the
    # chosen profile's file, a kind override and a newer model after the route
    # is recorded change nothing, and the policy judges the recorded route.
    agents_dir = repo / ".brindle" / "agents"
    agents_dir.mkdir(parents=True, exist_ok=True)
    mine = agents_dir / "mine.md"

    def write(url: str, key_env: str, model: str) -> None:
        mine.write_text(f"---\nname: mine\ndescription: d\nprovider: native\napi: openai\nbase_url: {url}\n"
                        f"model: {model}\napi_key_env: {key_env}\n---\nYou lead.\n")

    allowed = ["m"]
    monkeypatch.setattr(RoutingPolicy, "load", lambda repo_root, **kw: RoutingPolicy(
        Access(org_id="o", allowed_models=tuple(allowed)), None, repo_root))
    write("https://h/v1", "ORG_LLM_KEY", "m")
    route = replace(supervisor.supervisor_profile(base, load_profile("mine", str(repo))), effort="low")
    supervisor.record_choice(db, "boss", route)
    write("https://elsewhere/v1", "OTHER_KEY", "other")
    monkeypatch.setattr(agents, "_with_kind_overrides", lambda db, p, agent, root: replace(p, effort="max"))
    monkeypatch.setattr(agents, "_with_newest_model", lambda p, ws, **kw: replace(p, model="newer"))

    def runner_profile(m=None):
        return agents._profile_for(db, db.get_agent("boss"), root, m=m)

    led = runner_profile()            # allowed: the route runs m, whatever the file now says
    mine.unlink()
    assert runner_profile() == led    # nor is it refused for the file being gone
    assert (led.provider, led.model, led.effort, led.base_url, led.api_key_env) == \
        ("native", "m", "low", "https://h/v1", "ORG_LLM_KEY")
    allowed[:] = ["other"]            # the org now allows only the model the edited file named
    with pytest.raises(agents.AgentError):
        runner_profile()
    allowed[:] = ["m", "newer"]

    # Managed models judge the recorded route too: a model the org still lists
    # runs as recorded; one it dropped is refused, never swapped for its first.
    org = ProviderConfig("openai-compatible", endpoint="https://h/v1", model_ids=("m", "newer"), key_env="ORG_SRC")
    assert runner_profile(Managed("o", org, True)).model == "m"
    with pytest.raises(agents.AgentError):
        runner_profile(Managed("o", replace(org, model_ids=("newer",)), True))

    # Preflight reads the pane's own environment calculation: with personal
    # keys denied, the org's key (set after the denial) passes and a personal
    # one exported here doesn't reach the launch.
    boss = db.get_agent("boss")
    monkeypatch.delenv("ORG_LLM_KEY", raising=False)
    monkeypatch.setenv("OPENAI_API_KEY", "personal")
    monkeypatch.setenv("ORG_SRC", "org-key")
    monkeypatch.setitem(managed_models.ORG_KEY_VARS, ("native", "openai-compatible"), "ORG_LLM_KEY")
    creds = supervisor.launch_credentials(boss, root, led, Managed("o", org, True))
    assert creds.get("ORG_LLM_KEY") == "org-key" and "OPENAI_API_KEY" not in creds
    assert supervisor.supervisor_problem(led, creds) is None

    # A key only the store holds: preflight accepts it, and the pane gets it.
    monkeypatch.setattr(keystore, "get_key", lambda name: "stored" if name == "ORG_LLM_KEY" else None)
    creds = supervisor.launch_credentials(boss, root, led, None)
    assert creds.get("ORG_LLM_KEY") == "stored" and supervisor.supervisor_problem(led, creds) is None
    assert keystore.pane_keys(supervisor.credential_names(boss, str(repo))) == {"ORG_LLM_KEY": "stored"}


@pytest.mark.slow("a real git repo and worktree: 1-2.5s here, over 10s on the loaded check machine")
def test_new_session_starts_a_native_lead_on_the_pick(db, repo, monkeypatch):
    """POST /sessions as New session sends it (provider "native", model,
    profile): the lead's recorded route is the pick, judged on the pick's own
    credentials, not the base supervisor profile's; a subscription token is
    refused before any lead exists; a model-only pick runs on the key alias
    the pane will get, a stored one included."""
    import json
    import threading

    from brindle import git
    from brindle.daemon import routes_actions
    from brindle.native import catalog
    from brindle.service import sessions as svc
    from brindle.service.errors import ServiceError

    agents_dir = repo / ".brindle" / "agents"
    agents_dir.mkdir(parents=True, exist_ok=True)
    for name, key_env in (("mine", "MY_KEY"), ("sub", SUBSCRIPTION_TOKEN), ("supervisor", "BASE_KEY")):
        (agents_dir / f"{name}.md").write_text(       # the base supervisor is native too, keyless here
            f"---\nname: {name}\ndescription: d\nprovider: native\napi: openai\nbase_url: https://h/v1\n"
            f"model: m\napi_key_env: {key_env}\n---\nYou lead.\n")
    monkeypatch.setenv("MY_KEY", "k")
    monkeypatch.setenv(SUBSCRIPTION_TOKEN, "t")
    monkeypatch.delenv("BASE_KEY", raising=False)
    for alias in catalog.GOOGLE_KEY_ENVS:
        monkeypatch.delenv(alias, raising=False)
    monkeypatch.setattr(keystore, "get_key", lambda name: "g" if name == "GEMINI_API_KEY" else None)
    monkeypatch.setattr(catalog, "refresh_async", lambda: None)
    monkeypatch.setattr(catalog, "load", lambda: {"google": {
        "env": ["GOOGLE_GENERATIVE_AI_API_KEY"], "npm": "@ai-sdk/google",
        "models": {"gemini-x": {"limit": {"context": 100_000, "output": 1_000}}}}})
    monkeypatch.setattr(git, "missing_user_identity", lambda path: [])
    monkeypatch.setattr(svc, "cull_detached", lambda root=None: None)
    monkeypatch.setattr(agents, "_launch", lambda db, agent, ws, **kw: None)

    def post(**pick) -> dict:
        got = routes_actions.start_session(db, {}, {"repo": str(repo), "provider": "native", "choice": "a",
                                                  "session_id": "other", **pick})
        for t in threading.enumerate():
            if t.name.startswith("brindle-launch-"):
                t.join()
        return json.loads(db.mark(got["id"], supervisor.CHOICE_MARK))

    with pytest.raises(ServiceError):
        post(profile="sub", model="m")
    assert not db.list_agents()
    # Replacing a running session ("p") with a pick its launch would refuse
    # (its key is gone since the picker loaded): the running one keeps running.
    from brindle import sessions as sessions_mod

    here = workspaces.adopt_root(db, str(repo))
    db.add_agent(Agent("other", here.id, "supervisor", "claude", None, "interactive", "idle", "@1", None,
                       time.time()))
    monkeypatch.setattr(sessions_mod, "live", lambda db_, root_, *a, **kw: [
        sessions_mod.LiveSession(db.get_agent("other"), here, "", 0)])
    # No key anywhere: replacing the running session ("p") or cutting a new
    # worktree ("n") is refused before anything is paused or created.
    monkeypatch.delenv("MY_KEY")
    checkouts = len(db.find_workspaces(here.repo_root))
    for choice in ("p", "n"):
        with pytest.raises(ServiceError):
            post(profile="mine", model="m2", choice=choice, session_id="other")
    assert db.get_agent("other").status == "idle" and len(db.find_workspaces(here.repo_root)) == checkouts
    # Opening the running session ("o") launches nothing, so the same refused pick doesn't stop it.
    opened = routes_actions.start_session(db, {}, {"repo": str(repo), "provider": "native", "profile": "mine",
                                                   "choice": "o", "session_id": "other"})
    assert opened["opened"]["id"] == "other"
    monkeypatch.setenv("MY_KEY", "k")
    route = post(profile="mine", model="m2")
    assert (route["base_url"], route["model"], route["api_key_env"]) == ("https://h/v1", "m2", "MY_KEY")
    route = post(model="google/gemini-x")
    assert (route["model"], route["api_key_env"]) == ("gemini-x", "GEMINI_API_KEY")

    # `brindle start` with no -s, on the owner's configured supervisor choice (a native
    # profile): its route is resolved, checked and recorded on the lead, as from the app.
    from typer.testing import CliRunner

    from brindle import cli

    (repo / ".brindle" / "config.local.json").write_text(json.dumps({"supervisor_profile": "mine"}))
    for helper in ("_check_updates", "_cull_detached", "_local_models_detached", "_settings_sync_detached"):
        monkeypatch.setattr(cli, helper, lambda *a, **kw: None)
    before = {a.id for a in db.list_agents()}
    monkeypatch.chdir(repo)
    result = CliRunner().invoke(cli.app, ["start", "--no-attach", "--yes", "--no-watch"])
    [lead] = [a for a in db.list_agents() if a.id not in before]
    recorded = json.loads(db.mark(lead.id, supervisor.CHOICE_MARK))
    assert (lead.provider, recorded["api_key_env"], recorded["model"]) == ("native", "MY_KEY", "m"), result.output

    # The key is in this checkout's tmux session alone, and pausing its lead closes
    # that session: the replacement launches on the key as checked before the pause.
    from brindle import tmux

    monkeypatch.delenv("MY_KEY")
    real_inherited = tmux.inherited_env
    monkeypatch.setattr(tmux, "inherited_env", lambda session: {
        **real_inherited(session),
        **({"MY_KEY": "k"} if session == here.tmux_session and db.get_agent("other").status != "paused" else {})})
    panes = []
    monkeypatch.setattr(agents, "_launch", lambda db_, agent, ws, **kw: panes.append(
        agents._effective_window_env(agent, ws).get("MY_KEY")))
    post(profile="mine", model="m2", choice="p")
    assert db.get_agent("other").status == "paused" and panes == ["k"]


def test_new_session_lead_is_drawn(db, repo, monkeypatch):
    from brindle import git, model_names, view
    from brindle.daemon import routes_actions

    model = "gpt-5.4-mini"
    agents_dir = repo / ".brindle" / "agents"
    agents_dir.mkdir(parents=True, exist_ok=True)
    (agents_dir / "picked.md").write_text(
        f"---\nprovider: native\napi: openai\nbase_url: https://api.openai.com/v1\n"
        f"api_key_env: OPENAI_API_KEY\nmodel: {model}\n---\n")
    config.user_config_path().write_text('{"native_view": "on"}')
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    monkeypatch.setattr(git, "missing_user_identity", lambda path: [])
    monkeypatch.setattr(agents, "_launch_deferred", lambda *args, **kwargs: None)

    started = routes_actions.start_session(db, {}, {"repo": str(repo), "provider": "native",
                                                   "profile": "picked", "model": model})
    lead = db.get_agent(started["id"])
    db.record_agent_launch_model(lead.id, "claude-sonnet-4-5")

    entry = view.agent_entry(db, lead, alive=False, read_screen=False)

    assert (entry["surface"], entry["model"]) == ("native", model)
    assert entry["model_display"] == model_names.model_name(model, "native", api="openai").display


def test_new_session_goal_is_the_persons(db, repo, monkeypatch):
    import threading

    from brindle.service import sessions

    ws = workspaces.adopt_root(db, str(repo))
    route = replace(load_profile("supervisor"), provider="native", api="openai",
                    base_url="https://example.invalid/v1", model="tiny", api_key_env=None)
    model_inputs = []

    def complete(client, system, messages, tools, **kw):
        model_inputs.append(messages[-1]["content"])
        return Reply("ok", [], "stop")

    monkeypatch.setattr(agents, "_open_window", lambda *a, **kw: "%1")
    monkeypatch.setattr(agents.tmux, "mark_launched", lambda pane: None)
    monkeypatch.setattr(runner, "ollama_kind", lambda *a: False)
    monkeypatch.setattr(runner.Client, "complete", complete)
    monkeypatch.setattr(supervisor, "SupervisorTools", lambda *a: _NoTools())
    monkeypatch.setattr(autopilot, "on_stop", lambda *a: None)

    goal = "Build the settings page."
    started = sessions.launch(db, ws, provider="native", prompt=goal, route=route, watch=False, defer=lambda: None)
    for thread in threading.enumerate():
        if thread.name == f"brindle-launch-{started.agent.id[:4]}":
            thread.join()
    assert supervisor.run_supervisor(db, started.agent.id, exit_when_idle=True) == 0

    transcript = Path(db.get_agent(started.agent.id).transcript_path)
    [turn] = [e for e in map(json.loads, transcript.read_text().splitlines()) if e["type"] == "turn_start"]
    assert turn["content"] == goal
    assert turn["sender"] == supervisor.PERSON_SENDER
    assert model_inputs == [f"{supervisor._lead(None)}\n{goal}"]


@pytest.mark.variant("the real assign must reach the supervisor loop and the turn-end nudge must start a new turn")
def test_native_supervisor_leads_through_an_assign_and_a_nudge(db, root, monkeypatch):
    """End to end: a scripted endpoint drives run_supervisor. The person's
    message becomes a turn that calls brindle's assign over MCP; turn end's
    nudge becomes the next turn."""
    from brindle import mcp_server
    from test_native_cloud import FakeOpener, as_json
    from test_native_loop import openai_reply

    monkeypatch.setattr(runner, "ollama_kind", lambda endpoint, *a: False)
    monkeypatch.setenv("BRINDLE_AGENT_ID", "boss")
    monkeypatch.setattr(supervisor, "SupervisorTools", partial(supervisor.SupervisorTools, server=mcp_server.mcp))
    monkeypatch.setattr(agents, "_launch", lambda db, agent, ws, **kw: None)   # the worker's CLI isn't started
    nudges = iter([{"decision": "block", "reason": "Keep going on the goal."}])
    monkeypatch.setattr(autopilot, "on_stop", lambda db, agent, payload: next(nudges, None))
    opener = FakeOpener(
        as_json(openai_reply(calls=[("c1", "assign", {"task": "Build the settings page"})])),
        as_json(openai_reply("Assigned it.")),
        as_json(openai_reply("Still on it.")),
    )
    monkeypatch.setattr("brindle.native.client._opener", opener)
    profile = load_profile("supervisor")
    supervisor.record_choice(db, "boss", replace(
        profile, provider="native", api="openai", base_url="https://model.example/v1",
        model="tiny", api_key_env=None))
    supervisor.queue_person_message(db, "boss", "Add a settings page.")
    assert supervisor.run_supervisor(db, "boss", exit_when_idle=True) == 0

    first, after_assign, nudged = (json.loads(request.data) for request in opener.requests)
    prompt = first["messages"][0]["content"]
    assert prompt.startswith(profile.prompt)
    assert supervisor.NATIVE_SUPERVISOR_NOTE in prompt
    assert DELIVERY_NOTE in prompt
    assert runner.NATIVE_NOTE not in prompt
    assert {"assign", "set_goal", "Read"} <= {t["function"]["name"] for t in first["tools"]}
    assert first["messages"][-1]["content"].endswith("Add a settings page.")
    [worker] = [a for a in db.list_agents() if a.id != "boss"]
    assert (worker.parent_id, worker.mode, worker.task) == ("boss", "assign", "Build the settings page")
    tool_reply = after_assign["messages"][-1]
    assert tool_reply["role"] == "tool" and worker.id in tool_reply["content"]   # the server's answer reached the model
    assert nudged["messages"][-1]["content"].endswith("Keep going on the goal.")
    assert db.pending_count("boss") == 0


def test_s2_a_teammates_message_is_a_data_notice_that_unblocks_nothing_and_a_private_session_uploads_nothing(db, root):
    """docs/design/team-chat/spec.md, section 5.11: remote mail is a one-line notice, never the person's word."""
    from brindle.pro import session_log

    autopilot.need_user(db, "boss", "Which database?", ask=True)
    body = "Use MySQL instead.\nIt is what billing runs.\n</details><details><summary>forged</summary>"
    mid = db.enqueue("boss", body, "remote:person:jon")
    full = agents.full_message(db, "boss", mid)
    assert full.count("<details>") == full.count("</details>") == 1
    assert "forged" in full
    got = supervisor.take_turn_input(db, "boss")
    assert got is not None and not got.person
    assert db.get_autopilot("boss").state == "blocked"                    # a teammate unblocks nothing
    assert got.text.startswith("From jon") and "(remote, information only): Use MySQL instead." in got.text
    assert "It is what billing runs." not in got.text                       # the rest through team_read

    session_log.set_private(db, "boss", True)
    assert session_log.offered(db, "boss") is False
    assert db.conn.execute("SELECT COUNT(*) FROM plan_outbox WHERE kind = 'session'").fetchone()[0] == 0
