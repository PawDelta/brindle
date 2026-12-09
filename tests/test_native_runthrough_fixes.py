"""Regressions from running through the drawn native session view."""

from io import BytesIO
from urllib.error import HTTPError

import pytest

from brindle import agents, pricing, view
from brindle.db import Agent, Workspace
from brindle.native import client, cloud, events, runner
from brindle.profiles import Profile


SECRET = "fixture-credential-that-the-provider-echoed"


@pytest.mark.parametrize(("api", "status", "source"), [
    pytest.param("bedrock", None, "aws", marks=pytest.mark.variant("missing AWS credentials need local recovery before sending")),
    pytest.param("vertex", 400, "google",
                 marks=pytest.mark.variant("an ADC refresh failure needs Google sign-in without echoing its credential")),
    pytest.param("openai", 401, "key",
                 marks=pytest.mark.variant("a rejected API key must be identified by name and masked in the transcript")),
    pytest.param("anthropic", 403, "key", marks=pytest.mark.variant("a forbidden response also needs new credentials")),
])
def test_runner_records_credential_failure_without_secrets(db, tmp_path, monkeypatch, capsys, api, status, source):
    requests = []

    class Opener:
        def open(self, request, **kwargs):
            requests.append(request)
            raise HTTPError(request.full_url, status, SECRET, {}, BytesIO(SECRET.encode()))

    monkeypatch.setattr(client, "_opener", Opener)
    monkeypatch.setattr(cloud, "_aws_paths", lambda: (tmp_path / "config", tmp_path / "credentials"))
    for name in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_PROFILE", "AWS_DEFAULT_PROFILE"):
        monkeypatch.delenv(name, raising=False)
    adc = tmp_path / "adc.json"
    adc.write_text('{"type":"authorized_user","refresh_token":"' + SECRET + '"}')
    monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", str(adc))
    monkeypatch.setenv("MY_MODEL_KEY", SECRET)
    key_env = "MY_MODEL_KEY" if source == "key" else None
    profile = Profile(
        "dev", "", "native", "", api=api, project="test-project",
        region="global" if api == "vertex" else "us-east-1",
        base_url="https://example.test/v1" if source == "key" else None,
        model="gemini-3.8-flash" if api == "vertex" else "m", api_key_env=key_env,
    )
    monkeypatch.setattr(agents, "_profile_for", lambda *args: profile)
    monkeypatch.setattr(runner, "ollama_kind", lambda *args: False)
    repo = str(tmp_path)
    db.add_workspace(Workspace("ws", repo, "ws", "worktree", "ws", "main", repo, None, "ws", 1))
    db.add_agent(Agent("n1", "ws", "dev", "native", None, "interactive", "idle", "", None, 1.0))
    db.enqueue("n1", "go", None)

    assert runner.run_native(db, "n1", exit_when_idle=True) == 1

    transcript = db.get_agent("n1").transcript_path
    [failure] = [e for e in events.read(transcript)["events"] if e["type"] == "error"]
    assert failure["kind"] == "CredentialError"
    assert failure["credential"] == source
    assert failure.get("key_env") == key_env
    assert SECRET not in str(failure)
    assert SECRET not in capsys.readouterr().out
    assert len(requests) == (0 if api == "bedrock" else 1)


@pytest.mark.variant("a Gemini reply on Vertex was missing its list-price estimate in the session view")
def test_vertex_gemini_usage_gets_a_cost(db, tmp_path, monkeypatch):
    from brindle import config

    repo = tmp_path / "repo"
    profiles = repo / ".brindle" / "agents"
    profiles.mkdir(parents=True)
    model = "gemini-3.8-flash"
    (profiles / "dev.md").write_text(
        f"---\nname: dev\nprovider: native\napi: vertex\nregion: global\nproject: test-project\nmodel: {model}\n---\n")
    monkeypatch.setattr(config, "user_settings", lambda: {"native_view": True})
    path = tmp_path / "transcript.jsonl"
    log = events.EventLog(path)
    log.record("assistant", content="", message={"id": "reply", "model": model,
                                                  "usage": {"input_tokens": 1_000_000, "output_tokens": 0}})
    log.record(
        "usage", kind="reply", model=model, input_tokens=1_000_000, output_tokens=0, cache_read_tokens=0,
        route={"api": "vertex", "region": "global"},
    )
    agent = Agent("n1", "ws", "dev", "native", None, "interactive", "processing", "", None, 1.0,
                  transcript_path=str(path))

    entry = view.agent_entry(db, agent, alive=True, read_screen=False, repo_root=str(repo))

    assert entry["tokens_total"] == 1_000_000
    assert entry["cost_usd"] == pytest.approx(pricing.price_for(model).input)
