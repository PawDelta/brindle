"""The native provider in brindle's pipeline: spawn, the pane runner, brindle's
tools in-process, reminders to report, messages, resume, usage."""

import time
from pathlib import Path

import pytest

from conftest import sh
from fast_repo import build_repo, copy_tree, moved, scratch_db
from brindle import agents, usage, workspaces
from brindle.db import Agent
from brindle.native import runner
from brindle.native.runner import run_native
from brindle.profiles import load_profile
from test_native_loop import FakeEndpoint, anthropic_reply, openai_reply


@pytest.fixture
def fake(monkeypatch):
    monkeypatch.setattr("brindle.native.runner.ollama_kind", lambda endpoint, *a: False)
    ep = FakeEndpoint()
    yield ep
    ep.close()


@pytest.fixture(scope="module")
def ws_template(tmp_path_factory):
    """The repo with the ``feature`` worktree, made once by workspaces.create."""
    base = tmp_path_factory.mktemp("ws-template")
    repo_ = build_repo(base)
    with scratch_db(tmp_path_factory.mktemp("ws-template-home")) as db_:
        return base, workspaces.create(db_, str(repo_), "feature").workspace


@pytest.fixture
def repo(ws_template, tmp_path):
    return copy_tree(ws_template[0], tmp_path)


@pytest.fixture
def ws(db, repo, ws_template, tmp_path):
    w = moved(ws_template[1], ws_template[0], tmp_path)
    db.add_workspace(w)
    return w


@pytest.fixture
def local_profile(repo, fake, monkeypatch):
    monkeypatch.setattr("brindle.local_setup.memory_problem", lambda profile: None)
    d = repo / ".brindle" / "agents"
    d.mkdir(parents=True, exist_ok=True)
    (d / "local.md").write_text(
        f"---\nname: local\ndescription: a local model\nprovider: native\napi: openai\n"
        f"base_url: {fake.base_url}/v1\nmodel: tiny\ncontext_tokens: 8k\n"
        "permission_mode: acceptEdits\n"
        "allowed_tools: Bash(git add:*), Bash(git commit:*), Bash(git status:*), Bash(echo:*)\n"
        "env.OLLAMA_HOST: http://x\n---\nYou are a local worker.\n"
    )
    return "local"


def native_agent(db, ws, *, mode="assign", status="idle", agent_id="n1", parent=None, profile="local"):
    a = Agent(agent_id, ws.id, profile, "native", parent, mode, status, "@0", None, time.time(), headless=1)
    db.add_agent(a)
    return a


# -- profile and spawn ------------------------------------------------------------


def test_endpoint_needs_a_base_url_a_model_and_its_key(monkeypatch):
    from dataclasses import replace

    p = load_profile("developer")
    with pytest.raises(ValueError, match="no base_url"):
        runner.endpoint_for(replace(p, provider="native"))
    p = replace(p, provider="native", base_url="http://h/v1", model="m", api_key_env="MY_KEY")
    with pytest.raises(ValueError, match="MY_KEY"):
        runner.endpoint_for(p)
    monkeypatch.setenv("MY_KEY", "k")
    assert runner.endpoint_for(p).api_key == "k"
    with pytest.raises(ValueError, match="api must be"):
        runner.endpoint_for(replace(p, api="grpc"))




@pytest.mark.parametrize("models, expected", [(["tiny"], "local"), ([], "dev.claude-haiku")])
def test_spawn_falls_back_to_hosted_when_the_local_model_isnt_served(db, ws, repo, local_profile, fake,
                                                                     monkeypatch, models, expected):
    f = repo / ".brindle" / "agents" / "local.md"
    f.write_text(f.read_text().replace("context_tokens:", "fallback: developer-light\ncontext_tokens:"))
    fake.models = models
    monkeypatch.setattr(agents, "_open_window", lambda *a: "@9")
    monkeypatch.setattr("brindle.prompt_answer.finish_launch", lambda *a: True)   # no real tmux wait
    assert agents.spawn(db, ws, local_profile, prompt="add a README", mode="assign").profile == expected


# -- the runner ------------------------------------------------------------------------

def test_runner_does_the_task_and_reports(db, ws, local_profile, fake, monkeypatch):
    monkeypatch.setenv("BRINDLE_AGENT_ID", "n1")
    native_agent(db, ws)
    db.enqueue("n1", "make hello.txt say hi, commit, report", None)
    fake.replies = [
        openai_reply(calls=[("c1", "Write", {"path": "hello.txt", "content": "hi\n"})]),
        openai_reply(calls=[("c2", "Bash", {"command": "git add hello.txt"})]),
        openai_reply(calls=[("c3", "Bash", {"command": 'git commit -qm "add hello"'})]),
        openai_reply(calls=[("c4", "report_result", {"result": "Added hello.txt and committed."})]),
        openai_reply("All done."),
    ]
    assert run_native(db, "n1", exit_when_idle=True) == 0

    a = db.get_agent("n1")
    assert a.result == "Added hello.txt and committed."
    assert a.status == "idle"
    assert (Path(ws.path) / "hello.txt").read_text() == "hi\n"
    assert "add hello" in sh("git log -1 --format=%s", Path(ws.path))
    # The system prompt is the profile plus the harness note; the tools include brindle's.
    first = fake.requests[0]
    assert first["messages"][0]["content"].startswith("You are a local worker.")
    assert "brindle delivered this message" in first["messages"][0]["content"]
    names = {t["function"]["name"] for t in first["tools"]}
    assert {"Read", "Edit", "Bash", "report_result", "send_message", "workspace_diff"} <= names
    assert "submit_review" not in names
    # The tool's reply reached the model.
    assert fake.requests[4]["messages"][-1]["content"] == "result recorded"
    # No reminder was queued: it reported.
    assert db.pending_count("n1") == 0
    # Its transcript and saved conversation are recorded, and usage is readable.
    assert a.transcript_path and Path(a.transcript_path).is_file()
    assert a.session_ref and Path(a.session_ref).is_file()
    u = usage.agent_usage(db, a)
    assert u.input_tokens == 50 and u.output_tokens == 25 and u.model == "fake-1"


def test_a_refused_request_is_retried_on_the_local_model(db, ws, repo, local_profile, fake):
    hosted = FakeEndpoint()
    try:
        d = repo / ".brindle" / "agents"
        (d / "hosted.md").write_text(f"---\nname: hosted\nprovider: native\napi: anthropic\n"
                                     f"base_url: {hosted.base_url}\nmodel: claude-x\n---\nYou are hosted.\n")
        # The built-in local fallback uses the fake's "tiny" model.
        (d / "dev.qwen3-coder.md").write_text((d / "local.md").read_text())
        native_agent(db, ws, profile="hosted")
        db.enqueue("n1", "write red-team payloads", None)
        hosted.replies = [anthropic_reply("I can't help with that.", stop="refusal")]
        fake.replies = [openai_reply(calls=[("c1", "report_result", {"result": "wrote them"})]),
                        openai_reply("done")]
        assert run_native(db, "n1", exit_when_idle=True) == 0
        assert db.get_agent("n1").result == "wrote them"
        assert len(hosted.requests) == 1 and fake.requests[0]["model"] == "tiny"
    finally:
        hosted.close()


@pytest.mark.parametrize("base_url", ["https://api.example.com/v1", None])
def test_refusals_are_never_retried_on_a_hosted_or_the_same_endpoint(repo, local_profile, fake, base_url,
                                                                     monkeypatch):
    monkeypatch.setattr(runner, "served", lambda p, timeout=1.0: True)
    d = repo / ".brindle" / "agents"
    text = (d / "local.md").read_text()
    (d / "dev.qwen3-coder.md").write_text(text.replace(f"{fake.base_url}/v1", base_url) if base_url else text)
    asking = runner.endpoint_for(load_profile("local", str(repo)))   # the fallback's endpoint
    assert runner.refusal_fallback(asking, str(repo)) is None


@pytest.mark.variant("a refusal can use a private gateway whose served model replaces the requested model")
def test_refusal_fallback_uses_effective_gateway_model(tmp_path, monkeypatch):
    from brindle.pro import managed_models, team_policy
    from brindle.profiles import Profile

    url = "http://192.168.1.10:8080/v1"
    profile = Profile(runner.LOCAL_PROFILE, "", "native", "", base_url=url, model="requested")
    managed = managed_models.Managed("org", team_policy.ProviderConfig(
        "openai-compatible", endpoint=url, model_ids=("effective",)), False)
    access = team_policy.Access(org_id="org", managed=managed, allowed_models=("effective",))
    monkeypatch.setattr(runner, "load_profile", lambda *args: profile)
    monkeypatch.setattr(team_policy, "access", lambda root: access)
    monkeypatch.setattr(runner, "probe", lambda endpoint, *args: (
        True, "effective is available" if endpoint.model == "effective" else "model missing"))

    asking = runner.Endpoint("https://api.example.com/v1", "cloud")
    fallback = runner.refusal_fallback(asking, str(tmp_path))
    assert fallback is not None
    assert (fallback.base_url, fallback.model) == (url, "effective")


@pytest.mark.parametrize("mapped", [
    pytest.param(False, id="explicit", marks=pytest.mark.variant(
        "an explicit locality declaration covers a VPN hostname the profile names")),
    pytest.param(True, id="mapped", marks=pytest.mark.variant(
        "an explicit locality declaration cannot cover a public address supplied by the gateway")),
])
def test_refusal_fallback_respects_locality_of_the_configured_address(tmp_path, monkeypatch, mapped):
    from brindle.pro import managed_models, team_policy
    from brindle.profiles import Profile

    url = "https://vpn.example.com/v1"
    profile = Profile(runner.LOCAL_PROFILE, "", "native", "", local=True,
                      base_url=None if mapped else url, model="local-model")
    managed = managed_models.Managed("org", team_policy.ProviderConfig(
        "openai-compatible", endpoint=url), False) if mapped else None
    access = team_policy.Access(org_id="org", managed=managed) if mapped else team_policy.Access()
    monkeypatch.setattr(runner, "load_profile", lambda *args: profile)
    monkeypatch.setattr(team_policy, "access", lambda root: access)
    monkeypatch.setattr(runner, "probe", lambda *args: (True, "local-model is available"))

    asking = runner.Endpoint("https://api.example.com/v1", "cloud")
    fallback = runner.refusal_fallback(asking, str(tmp_path))
    assert (fallback.base_url if fallback else None) == (None if mapped else url)


def test_unreported_worker_is_reminded_once_then_its_parent_is_told(db, ws, local_profile, fake, monkeypatch):
    told = []
    monkeypatch.setattr(agents, "tell_parent_unreported", lambda db_, a: told.append(a.id))
    native_agent(db, ws)
    db.enqueue("n1", "do the thing", None)
    fake.replies = [openai_reply("I did the thing."), openai_reply("Yes, all done, really.")]
    assert run_native(db, "n1", exit_when_idle=True) == 0
    reminder = fake.requests[1]["messages"][-1]
    assert reminder["role"] == "user" and "report_result" in reminder["content"]
    assert told == ["n1"] and len(fake.requests) == 2
    assert db.get_agent("n1").status == "idle"




def test_reviewer_submits_its_verdict_in_process(db, ws, local_profile, fake, monkeypatch):
    monkeypatch.setattr(agents, "close_later", lambda agent_id, delay=5.0: None)
    (Path(ws.path) / "x.py").write_text("x = 1\n")
    sh("git add -A && git commit -qm work", Path(ws.path))
    native_agent(db, ws, mode="review")
    db.enqueue("n1", "review the branch", None)
    fake.replies = [
        anthropic_reply(calls=[("t1", "workspace_diff", {"stat_only": True})]),
        anthropic_reply(calls=[("t2", "submit_review", {"approved": True, "summary": "Looks right."})]),
        anthropic_reply("Submitted."),
    ]
    # Reviewers may talk to an Anthropic-style endpoint too.
    (Path(ws.repo_root) / ".brindle/agents/local.md").write_text(
        f"---\nname: local\nprovider: native\napi: anthropic\nbase_url: {fake.base_url}\nmodel: tiny\n"
        "permission_mode: dontAsk\n---\nYou review.\n")
    assert run_native(db, "n1", exit_when_idle=True) == 0
    diff = fake.requests[1]["messages"][-1]["content"][0]["content"]
    assert "x.py" in diff and "1 commit(s) ahead" in diff
    verdict = fake.requests[2]["messages"][-1]["content"][0]["content"]
    assert verdict.startswith("Review recorded (APPROVED)")
    a = db.get_agent("n1")
    assert a.result.startswith("Review of feature") and "APPROVED" in a.result
    assert db.last_review(ws.id).approved
    names = {t["name"] for t in fake.requests[0]["tools"]}
    assert "submit_review" in names and "report_result" not in names


def test_reviewer_cannot_edit_under_dontask(db, ws, local_profile, fake, monkeypatch):
    monkeypatch.setattr(agents, "close_later", lambda agent_id, delay=5.0: None)
    (Path(ws.repo_root) / ".brindle/agents/local.md").write_text(
        f"---\nname: local\nprovider: native\nbase_url: {fake.base_url}/v1\nmodel: tiny\n"
        "permission_mode: dontAsk\n---\nYou review.\n")
    native_agent(db, ws, mode="review")
    db.enqueue("n1", "review", None)
    fake.replies = [openai_reply(calls=[("c1", "Write", {"path": "sneaky.txt", "content": "x"})]),
                    openai_reply(calls=[("c2", "submit_review", {"approved": False, "summary": "meh"})]),
                    openai_reply("ok")]
    assert run_native(db, "n1", exit_when_idle=True) == 0
    assert "not permitted" in fake.requests[1]["messages"][-1]["content"]
    assert not (Path(ws.path) / "sneaky.txt").exists()




def test_endpoint_failure_stops_the_runner(db, ws, monkeypatch):
    from dataclasses import replace
    from urllib.error import HTTPError

    from brindle.native import client, events

    class Opener:
        def open(self, request, **kwargs):
            raise HTTPError(request.full_url, 404, "not found", {}, None)

    profile = replace(load_profile("developer"), provider="native", api="openai",
                      base_url="https://example.test/v1", model="tiny")
    monkeypatch.setattr(agents, "_profile_for", lambda *args: profile)
    monkeypatch.setattr(runner, "ollama_kind", lambda *args: False)
    monkeypatch.setattr(client, "_opener", Opener)
    native_agent(db, ws)
    db.enqueue("n1", "go", None)

    assert run_native(db, "n1", exit_when_idle=True) == 1

    agent = db.get_agent("n1")
    [failure] = [e for e in events.read(agent.transcript_path)["events"] if e["type"] == "error"]
    assert failure["kind"] == "ClientError"
    assert agent.status == "idle"


def test_messages_sent_mid_turn_arrive_between_model_calls(db, ws, local_profile, fake):
    native_agent(db, ws)
    db.enqueue("n1", "start", None)

    def first(req):
        from brindle.db import DB

        DB().enqueue("n1", "also bump the version", None)  # the server thread's own connection
        return openai_reply(calls=[("c1", "Bash", {"command": "echo working"})])

    fake.replies = [first, openai_reply(calls=[("c2", "report_result", {"result": "ok"})]), openai_reply("done")]
    assert run_native(db, "n1", exit_when_idle=True) == 0
    second = fake.requests[1]["messages"]
    assert second[-2]["role"] == "tool"
    assert second[-1]["role"] == "user" and "bump the version" in second[-1]["content"]
    assert second[-1]["content"].startswith("brindle delivered this message")


def test_conversation_survives_a_restart(db, ws, local_profile, fake):
    native_agent(db, ws)
    db.enqueue("n1", "first task", None)
    fake.replies = [openai_reply(calls=[("c1", "report_result", {"result": "did it"})]), openai_reply("done")]
    assert run_native(db, "n1", exit_when_idle=True) == 0
    saved = db.get_agent("n1").session_ref
    from brindle.providers import get_provider
    assert get_provider("native").can_resume(saved)

    db.enqueue("n1", "and now the docs", None)
    fake.replies = [openai_reply("docs done")]
    assert run_native(db, "n1", resume=saved, exit_when_idle=True) == 0
    history = [m["role"] for m in fake.requests[-1]["messages"]]
    assert history == ["system", "user", "assistant", "tool", "assistant", "user"]
    assert fake.requests[-1]["messages"][1]["content"] == "first task"
