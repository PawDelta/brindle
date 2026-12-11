"""Agents start without brindle's secrets. A local worker's pane would
otherwise inherit the tmux server's whole environment (the Pro token, GitHub's
tokens); brindle CI scrubs the same names from the job before any agent
starts. Each provider's own sign-in still reaches it."""

import sys
import time

import pytest

from brindle import agents, secrets, tmux, workspaces
from brindle.db import Agent


# -- the shared module -----------------------------------------------------------------------


@pytest.mark.variant("bypass: api_key_env cannot relabel CI and account tokens as model credentials")
def test_a_profiles_api_key_env_naming_a_job_secret_is_not_a_credential():
    assert "BRINDLE_PRO_TOKEN" not in secrets.provider_credentials("native", "BRINDLE_PRO_TOKEN")
    assert "GH_TOKEN" not in secrets.provider_credentials("native", "GH_TOKEN")
    assert secrets.provider_credentials("native", "MY_MODEL_KEY") == {"MY_MODEL_KEY"}


# -- the federation proxy's token under deny_personal_keys --------------------------------------

PROXY = ("http://127.0.0.1:41999", "proxy-secret")


@pytest.fixture
def proxy(monkeypatch):
    monkeypatch.delenv("ANTHROPIC_BASE_URL", raising=False)
    monkeypatch.delenv("ANTHROPIC_AUTH_TOKEN", raising=False)
    secrets.register_proxy(*PROXY)
    yield
    secrets.clear_proxy()


def _proxy_env(**over):
    return {"ANTHROPIC_BASE_URL": PROXY[0], "ANTHROPIC_AUTH_TOKEN": PROXY[1], **over}


def test_a_personal_token_is_still_denied_unless_it_is_the_proxys(proxy):
    # no proxy running
    secrets.clear_proxy()
    assert "ANTHROPIC_AUTH_TOKEN" in secrets.pane_deny(secrets.PERSONAL_KEYS, _proxy_env())
    secrets.register_proxy(*PROXY)
    # loopback alone is not enough: another port, or a profile pointing elsewhere
    assert "ANTHROPIC_AUTH_TOKEN" in secrets.pane_deny(
        secrets.PERSONAL_KEYS, _proxy_env(ANTHROPIC_BASE_URL="http://127.0.0.1:9"))
    assert "ANTHROPIC_AUTH_TOKEN" in secrets.pane_deny(
        secrets.PERSONAL_KEYS, _proxy_env(ANTHROPIC_BASE_URL="https://evil.example"))
    # a different token (the person's own) next to the proxy's URL
    assert "ANTHROPIC_AUTH_TOKEN" in secrets.pane_deny(
        secrets.PERSONAL_KEYS, _proxy_env(ANTHROPIC_AUTH_TOKEN="sk-ant-oat01-mine"))
    # nothing set at all
    assert "ANTHROPIC_AUTH_TOKEN" in secrets.pane_deny(secrets.PERSONAL_KEYS, {})


@pytest.mark.brindle_ci
def test_federation_apply_registers_the_proxy_and_stop_clears_it():
    from brindle import ci_federation

    class P:
        base_url, secret = PROXY

        def stop(self):
            pass

    class R:
        def stop(self):
            pass

    fed = ci_federation.Federation(R(), P())
    env = {}
    fed.apply(env)
    try:
        assert secrets.proxy_exempt(env) == {"ANTHROPIC_BASE_URL": PROXY[0], "ANTHROPIC_AUTH_TOKEN": PROXY[1]}
    finally:
        fed.stop()
    assert secrets.proxy_exempt(env) == {}


# -- each provider's credentials get through --------------------------------------------------

def _unset_for(provider, api_key_env=None, present=()):
    keep = secrets.provider_credentials(provider, api_key_env)
    return secrets.pane_unset([*present, *keep, "GH_TOKEN", "BRINDLE_PRO_TOKEN"], keep=keep)


@pytest.mark.variant("bypass: native profile loading and pane scrubbing must reject job tokens claimed as API credentials")
def test_native_profiles_keep_their_api_key_env_but_never_a_job_secret(repo):
    # A profile can't claim a job secret (a GitHub Models profile needs its own, differently named, variable).
    assert "GITHUB_TOKEN" in _unset_for("native", "GITHUB_TOKEN")
    assert "GITHUB_TOKEN" in _unset_for("native", "MY_MODEL_KEY")
    assert "MY_MODEL_KEY" not in _unset_for("native", "MY_MODEL_KEY", present=["MY_MODEL_KEY"])
    d = repo / ".brindle" / "agents"
    d.mkdir(parents=True)
    (d / "ghm.md").write_text("---\nname: ghm\nprovider: native\napi: openai\n"
                              "base_url: https://models.github.ai/inference\nmodel: m\n"
                              "api_key_env: GITHUB_TOKEN\n---\nWork.\n")
    assert "GITHUB_TOKEN" not in secrets.agent_credentials("native", "ghm", str(repo))
    assert "GITHUB_TOKEN" not in secrets.agent_credentials("claude", "developer", str(repo))
    assert secrets.agent_credentials("native", "no-such-profile", str(repo)) == frozenset()


def test_native_pane_keeps_cloud_identity(db, repo, monkeypatch):
    from brindle.native import supervisor as native_supervisor
    from brindle.profiles import load_profile

    d = repo / ".brindle" / "agents"
    d.mkdir(parents=True)
    (d / "bed.md").write_text("---\nname: bed\nprovider: native\napi: bedrock\nregion: us-east-1\n"
                              "model: us.anthropic.claude-sonnet-4-5-20250929-v1:0\n---\nWork.\n")
    (d / "vtx.md").write_text("---\nname: vtx\nprovider: native\napi: vertex\nregion: us-east5\n"
                              "project: p1\nmodel: claude-sonnet-4-5\n---\nWork.\n")
    (d / "plain.md").write_text("---\nname: plain\nprovider: native\napi: anthropic\n"
                                "base_url: https://api.anthropic.com\nmodel: claude-sonnet-4-5\n"
                                "api_key_env: ANTHROPIC_API_KEY\n---\nWork.\n")

    aws_secrets = ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN",
                   "AWS_SHARED_CREDENTIALS_FILE")
    inherited = {
        "AWS_ACCESS_KEY_ID": "AKIAEXAMPLE000000000",
        "AWS_SECRET_ACCESS_KEY": "aws-example-secret",
        "AWS_SESSION_TOKEN": "aws-example-token",
        "AWS_SHARED_CREDENTIALS_FILE": str(repo / "aws-creds"),
        "AWS_CONFIG_FILE": str(repo / "aws-config"),
        "AWS_PROFILE": "work",
        "AWS_REGION": "us-east-1",
        "GOOGLE_APPLICATION_CREDENTIALS": str(repo / "gcp-adc.json"),
        "CLOUDSDK_CONFIG": str(repo / "gcloud"),
        "ANTHROPIC_API_KEY": "sk-ant-example",
        "GH_TOKEN": "gh-example-secret",
    }
    monkeypatch.setattr(tmux, "inherited_env", lambda _s: dict(inherited))
    ws = workspaces.adopt_root(db, str(repo))

    def pane_env(agent: Agent) -> dict[str, str]:
        return agents._effective_window_env(agent, ws, m=None)

    bed = Agent("w-bed", ws.id, "bed", "native", None, "assign", "starting", "", None, time.time())
    bed_env = pane_env(bed)
    for name in (*aws_secrets, "AWS_CONFIG_FILE", "AWS_PROFILE", "AWS_REGION"):
        assert bed_env.get(name) == inherited[name], f"Bedrock pane dropped {name}"
    assert "GOOGLE_APPLICATION_CREDENTIALS" not in bed_env
    assert "ANTHROPIC_API_KEY" not in bed_env
    assert "GH_TOKEN" not in bed_env

    vtx = Agent("w-vtx", ws.id, "vtx", "native", None, "assign", "starting", "", None, time.time())
    vtx_env = pane_env(vtx)
    assert vtx_env.get("GOOGLE_APPLICATION_CREDENTIALS") == inherited["GOOGLE_APPLICATION_CREDENTIALS"]
    assert vtx_env.get("CLOUDSDK_CONFIG") == inherited["CLOUDSDK_CONFIG"]
    for name in (*aws_secrets, "ANTHROPIC_API_KEY", "GH_TOKEN"):
        assert name not in vtx_env, f"Vertex pane leaked {name}"

    plain = Agent("w-plain", ws.id, "plain", "native", None, "assign", "starting", "", None, time.time())
    plain_env = pane_env(plain)
    assert plain_env.get("ANTHROPIC_API_KEY") == inherited["ANTHROPIC_API_KEY"]
    for name in (*aws_secrets, "GOOGLE_APPLICATION_CREDENTIALS", "GH_TOKEN"):
        assert name not in plain_env, f"Plain-key native pane leaked {name}"

    # Native supervisor started from New session: its recorded route (not the base
    # supervisor profile) decides which cloud identity reaches its pane.
    base_sup = load_profile("supervisor", str(repo))
    bed_boss = Agent("s-bed", ws.id, "supervisor", "native", None, "interactive", "starting", "", None,
                     time.time(), headless=1)
    db.add_agent(bed_boss)
    native_supervisor.record_choice(
        db, bed_boss.id, native_supervisor.supervisor_profile(base_sup, load_profile("bed", str(repo))))
    bed_boss_env = pane_env(bed_boss)
    for name in aws_secrets:
        assert bed_boss_env.get(name) == inherited[name], f"Bedrock lead pane dropped {name}"
    assert "GOOGLE_APPLICATION_CREDENTIALS" not in bed_boss_env
    assert "ANTHROPIC_API_KEY" not in bed_boss_env

    plain_boss = Agent("s-plain", ws.id, "supervisor", "native", None, "interactive", "starting", "", None,
                       time.time(), headless=1)
    db.add_agent(plain_boss)
    native_supervisor.record_choice(
        db, plain_boss.id, native_supervisor.supervisor_profile(base_sup, load_profile("plain", str(repo))))
    plain_boss_env = pane_env(plain_boss)
    assert plain_boss_env.get("ANTHROPIC_API_KEY") == inherited["ANTHROPIC_API_KEY"]
    for name in (*aws_secrets, "GOOGLE_APPLICATION_CREDENTIALS"):
        assert name not in plain_boss_env, f"Plain-key lead pane leaked {name}"


# -- the pane ----------------------------------------------------------------------------------

def test_scrubbed_command_runs_through_env_u():
    assert tmux.scrubbed(["claude", "--model", "x"], []) == ["claude", "--model", "x"]
    assert tmux.scrubbed(["claude"], ["GH_TOKEN", "GITHUB_TOKEN"]) == [
        "/usr/bin/env", "-u", "GH_TOKEN", "-u", "GITHUB_TOKEN", "--", "claude"]


@pytest.fixture
def session(tmp_path):
    name = "brindle_scrub"
    tmux.ensure_session(name, str(tmp_path), {})
    yield name
    tmux.kill_session(name)


# What a pane runs to write its environment to the file argv[1] names (psmux has no sh or env).
WRITE_ENV = "import os, sys; open(sys.argv[1], 'w').write(''.join(f'{k}={v}\\n' for k, v in os.environ.items()))"


def _pane_env(session, tmp_path, env, keep=(), name="w"):
    out = tmp_path / f"{name}.env"
    tmux.new_window(session, name, str(tmp_path), [sys.executable, "-c", WRITE_ENV, str(out)], env, keep=keep)
    deadline = time.time() + 10
    while time.time() < deadline and not out.exists():
        time.sleep(0.05)
    time.sleep(0.2)
    return dict(line.split("=", 1) for line in out.read_text().splitlines() if "=" in line)


def test_a_pane_starts_without_the_servers_secrets_but_with_its_credentials(session, tmp_path):
    # What the tmux server holds (its global environment, where a pane
    # inherits everything from) and what the session adds.
    tmux._tmux("set-environment", "-g", "GH_TOKEN", "gh-secret")
    tmux._tmux("set-environment", "-g", "BRINDLE_PRO_TOKEN", "pro-secret")
    tmux._tmux("set-environment", "-g", "ANTHROPIC_API_KEY", "sk-ant-ok")
    tmux._tmux("set-environment", "-g", "OPENAI_API_KEY", "sk-oa-ok")
    tmux._tmux("set-environment", "-g", "AWS_SESSION_TOKEN", "aws-ok")
    tmux._tmux("set-environment", "-t", f"={session}", "GH_ENTERPRISE_TOKEN", "ghe-secret")
    try:
        assert {"GH_TOKEN", "GH_ENTERPRISE_TOKEN", "BRINDLE_PRO_TOKEN"} <= tmux.inherited_names(session)
        got = _pane_env(session, tmp_path, {"BRINDLE_AGENT_ID": "a1"}, keep=secrets.provider_credentials("claude"))
        assert not {"GH_TOKEN", "GH_ENTERPRISE_TOKEN", "BRINDLE_PRO_TOKEN"} & set(got), sorted(got)
        assert got["ANTHROPIC_API_KEY"] == "sk-ant-ok" and got["AWS_SESSION_TOKEN"] == "aws-ok"
        assert "OPENAI_API_KEY" not in got, "another provider's key never reaches it"
        assert got["BRINDLE_AGENT_ID"] == "a1" and "TMUX_PANE" in got and "PATH" in got
        # Neither a profile's own -e value nor keep gets a job secret through.
        got = _pane_env(session, tmp_path, {"GH_TOKEN": "from-profile"}, keep=["BRINDLE_PRO_TOKEN"], name="p")
        assert "GH_TOKEN" not in got and "BRINDLE_PRO_TOKEN" not in got
        assert "GH_ENTERPRISE_TOKEN" not in got
    finally:
        for name in ("GH_TOKEN", "BRINDLE_PRO_TOKEN", "ANTHROPIC_API_KEY", "OPENAI_API_KEY", "AWS_SESSION_TOKEN"):
            tmux._tmux("set-environment", "-g", "-r", name, check=False)


def test_a_long_command_is_still_scrubbed(session, tmp_path):
    tmux._tmux("set-environment", "-t", f"={session}", "GH_TOKEN", "gh-secret")
    out = tmp_path / "long.env"
    tmux.new_window(session, "long", str(tmp_path),
                    [sys.executable, "-c", WRITE_ENV, str(out), "x" * 20_000], {})
    deadline = time.time() + 10
    while time.time() < deadline and not out.exists():
        time.sleep(0.05)
    time.sleep(0.2)
    text = out.read_text()
    assert "TMUX_PANE=" in text and "GH_TOKEN=" not in text


def _launch(db, repo, monkeypatch, *profiles, **kw):
    """Open a window per (agent_id, profile, provider); returns {name: (env, keep, kwargs)}."""
    ws = workspaces.create(db, str(repo), "keys").workspace
    seen = {}

    def fake_new_window(session, name, cwd, command, env, tag=None, keep=(), **kwargs):
        seen[name] = (dict(env), set(keep), kwargs, command)
        return "%1"
    monkeypatch.setattr(tmux, "new_window", fake_new_window)
    monkeypatch.setattr(tmux, "ensure_session", lambda *a, **k: None)
    monkeypatch.setattr(tmux, "apply_theme", lambda *a, **k: None)
    for agent_id, profile, provider in profiles:
        a = Agent(agent_id, ws.id, profile, provider, None, "assign", "starting", "", None, time.time())
        db.add_agent(a)
        agents._open_window(db, a, ws, agent_id, ["sleep", "1"], watch_pane=False, **kw)
    return seen
