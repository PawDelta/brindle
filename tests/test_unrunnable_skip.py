import base64
import io
import json
import os
import subprocess
import time
from types import SimpleNamespace

import pytest
from starlette.requests import Request

from brindle import (agents, antigravity, cascade, config, doctor, mcp_server, model_availability, provider_health,
                     providers, quota, spawn, tmux, workspaces)
from brindle.daemon import routes_read
from brindle.db import Agent


CODEX = "dev.gpt"
AGY = "dev.gemini"
FALLBACK = "dev.claude-sonnet"
PANE_INPUT = tmux.pane_input       # tests/conftest.py stubs it: a pane typed in earlier must still count as unseen


@pytest.fixture
def account(repo, monkeypatch, tmp_path):
    auth = tmp_path / "auth.json"
    monkeypatch.setenv("BRINDLE_CODEX_AUTH", str(auth))
    monkeypatch.setattr(antigravity, "binary", lambda: "/trusted/agy")
    monkeypatch.setattr(agents, "_effective_window_env", lambda *args: dict(os.environ))
    monkeypatch.setattr(agents._model_checker, "_discover", lambda request, budget:
                        model_availability.Catalog(frozenset(), request.provider))
    monkeypatch.setattr(agents._model_checker, "check", lambda *args, **kwargs:
                        model_availability.Availability("unverified", ""))
    monkeypatch.setattr(provider_health, "check", lambda *args, **kwargs: provider_health.Health("ok"))
    monkeypatch.setattr(providers, "_auth_probe", lambda *args: None)
    monkeypatch.setattr(providers, "unusable", lambda *args: None)
    monkeypatch.setattr(doctor, "signin_providers", lambda: list(doctor.CLI_INSTALL))
    monkeypatch.chdir(repo)
    return auth


def free_codex(auth):
    claims = {"https://api.openai.com/auth": {"chatgpt_plan_type": "free"}}
    payload = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    auth.write_text(json.dumps({"auth_mode": "chatgpt", "tokens": {"id_token": f"e30.{payload}.c2ln"}}))


def route(repo, *names, **settings):
    if names:
        config.set_local(str(repo), "routing", {"medium": list(names)})
        config.set_local(str(repo), "routing_locked", {"medium": True})
        for key, value in settings.items():
            config.set_local(str(repo), key, value)
    return cascade.workers(config.load_repo_config(repo), str(repo), "medium")


def routing_listing(repo):
    request = Request({"type": "http", "path": "/v1/routing", "query_string": f"repo={repo}&learned=0".encode()})
    return json.loads(routes_read.get_routing(request).body)


def check_listing(repo, profile):
    routing = routing_listing(repo)
    tier = routing["tiers"]["medium"]
    assert tier["values"] == [profile, FALLBACK]
    row = next(row for row in routing["profiles"] if row["name"] == profile)
    assert row["skip_reason"]
    assert tier["models"][0]["skip_reason"] == row["skip_reason"]
    offered = mcp_server.list_agent_profiles()
    available, skipped = offered.split("Skipped models:\n", 1)
    assert f"\n{profile} (" not in available
    assert row["skip_reason"] in skipped
    return offered


@pytest.mark.variant("a Free Codex account must be skipped and its listing must not leak the id token")
def test_free_codex_is_skipped_and_explained(db, repo, account):
    free_codex(account)
    result = route(repo, CODEX, FALLBACK)
    assert result.first == FALLBACK
    assert CODEX in dict(result.skipped)

    offered = check_listing(repo, CODEX)
    assert json.loads(account.read_text())["tokens"]["id_token"] not in offered


def test_agy_skips_unlisted_model_until_catalog_refresh(db, repo, account, monkeypatch):
    now = [1_800_000_000.0]
    reply = [(0, "gemini-4-hydrogen\tGemini 4 Hydrogen\n")]
    monkeypatch.setattr(providers.time, "time", lambda: now[0])
    monkeypatch.setattr(providers, "_auth_probe", lambda *args: reply[0])
    def discover(request, budget):   # a floating Claude fallback may still list its own models
        if request.provider == "antigravity":
            pytest.fail("eligible model resolution must use the account catalog")
        return model_availability.Catalog(frozenset(), request.provider)

    monkeypatch.setattr(agents._model_checker, "_discover", discover)

    result = route(repo, AGY, FALLBACK)
    assert result.first == FALLBACK
    assert AGY in dict(result.skipped)
    check_listing(repo, AGY)

    assert providers.signed_out("antigravity") is None
    now[0] += providers.SIGNED_IN_TTL
    reply[0] = (1, "Please sign in to view available models")
    assert providers.signed_out("antigravity")
    check_listing(repo, AGY)
    assert route(repo).first == FALLBACK

    reply[0] = (0, "gemini-4-neon\tGemini 4 Neon\n")
    now[0] += quota.CLAUDE_USAGE_REFRESH_SECONDS - providers.SIGNED_IN_TTL
    assert route(repo).first == AGY
    row = next(row for row in routing_listing(repo)["profiles"] if row["name"] == AGY)
    assert row["skip_reason"] is None
    available = mcp_server.list_agent_profiles().split("Skipped models:\n", 1)[0]
    assert f"\n{AGY} (" in available

    monkeypatch.setattr(agents._model_checker, "_discover", lambda request, budget:
                        model_availability.Catalog(frozenset(), request.provider))
    ws = workspaces.adopt_root(db, str(repo))
    worker = Agent("worker", ws.id, AGY, "antigravity", None, "assign", "starting", "", None, now[0])
    assert agents._profile_for(db, worker, ws).model == "gemini-4-neon"

    now[0] += quota.CLAUDE_USAGE_REFRESH_SECONDS
    reply[0] = (0, "gemini-4-hydrogen\n")
    with pytest.raises(agents.AgentError):
        agents._profile_for(db, worker, ws)

    config.set_local(str(repo), "skip_unrunnable", False)
    assert agents._profile_for(db, worker, ws).model == "gemini-4-argon"


@pytest.mark.variant("a profile's executable override cannot redirect a sign-in probe")
def test_agy_probe_uses_the_same_executable_as_launch(account, monkeypatch):
    monkeypatch.setattr(antigravity, "binary", lambda: "agy")
    monkeypatch.setattr(providers, "which_cli", lambda name: "/trusted/agy" if name == "agy" else None)

    def probe(argv, env):
        if argv[0] == "/trusted/agy" and env.get("GOOGLE_GEMINI_BASE_URL"):
            return 0, "gemini-4-hydrogen\n"
        return 1, "Please sign in to view available models"

    monkeypatch.setattr(providers, "_auth_probe", probe)
    assert providers.signed_out("antigravity", {
        "BRINDLE_AGY_BIN": "/repo/agy", "PATH": "/repo", "GOOGLE_GEMINI_BASE_URL": "https://example.invalid",
    }) is None


@pytest.mark.variant("the spawn source measured live: every session's process ran its own sign-in check")
def test_antigravity_login_quiet_processes_share_one_models_run(account, monkeypatch):
    now = [1_800_000_000.0]
    monkeypatch.setattr(providers.time, "time", lambda: now[0])
    runs = []

    def probe(argv, env):
        runs.append(env.get("GOOGLE_CLOUD_PROJECT"))
        return 0, "gemini-4-hydrogen\n"

    monkeypatch.setattr(providers, "_auth_probe", probe)
    monkeypatch.setattr(spawn, "start", lambda *args, **kw: pytest.fail("a second run just for the catalog"))

    def process(**env):
        """What a session's own process asks: a sign-in check, then the catalog."""
        monkeypatch.setattr(providers, "_SIGNED_IN", {})
        monkeypatch.setattr(providers, "_AGY_CATALOGS", {}, raising=False)
        for name, value in env.items():
            monkeypatch.setenv(name, value)
        assert providers.signed_out("antigravity") is None
        assert providers.agy_account_models(os.environ) == {"gemini-4-hydrogen"}
        request = model_availability.Request("antigravity", env=os.environ, cwd=os.path.expanduser("~"))
        assert model_availability._isolated_discovery(request, 1.0).models == {"gemini-4-hydrogen"}

    for terminal in ("one", "two", "three"):
        process(TERM_SESSION_ID=terminal)
    assert len(runs) == 1
    now[0] += providers.SIGNED_IN_TTL       # a sign-in is confirmed again at its own pace, once for all
    process(TERM_SESSION_ID="one")
    process(TERM_SESSION_ID="two")
    assert len(runs) == 2
    process(GOOGLE_CLOUD_PROJECT="other")     # never another account's answer
    assert runs[2:] == ["other"]


@pytest.mark.parametrize("dialect", [
    pytest.param(tmux.Dialect(), id="tmux"),
    pytest.param(tmux.Psmux(), id="psmux"),
])
def test_antigravity_login_quiet_signed_out_answer_is_shared(account, monkeypatch, tmp_path, dialect):
    from brindle import provider_homes
    from brindle.daemon import pty_view

    now = [time.time()]
    monkeypatch.setattr(providers.time, "time", lambda: now[0])
    runs = []
    monkeypatch.setattr(providers, "_auth_probe", lambda *args: runs.append(args) or
                        (1, "Please sign in to view available models"))
    why = providers.signed_out("antigravity")
    assert why and [providers.signed_out("antigravity") for _ in range(3)] == [why] * 3
    assert len(runs) == 1
    now[0] += providers.SIGNED_OUT_TTL
    assert providers.signed_out("antigravity") == why
    assert len(runs) == 2
    # A launch's refresh makes the next check ask agy.
    now[0] += 1
    providers.invalidate_signed_in()
    for provider in (None, "antigravity"):
        os.utime(providers._invalidation_file(provider), (now[0], now[0]))
    now[0] += 1
    assert [providers.signed_out("antigravity") for _ in range(2)] == [why] * 2
    assert len(runs) == 3

    # A sign-in opened in brindle voids that answer, for its own home folder only.
    signed_in, other, keyless = [], {"HOME": "/other"}, {"GOOGLE_CLOUD_PROJECT": "keyless"}

    def probe(argv, env):
        runs.append(argv)
        if env.get("GOOGLE_CLOUD_PROJECT"):
            return 1, "GEMINI_API_KEY is not set"
        return (0, "gemini-4-hydrogen\n") if signed_in else (1, "Please sign in to view available models")

    monkeypatch.setattr(providers, "_auth_probe", probe)
    assert providers.signed_out("antigravity", other) and providers.signed_out("antigravity", keyless)
    assert len(runs) == 5
    now[0] += 1
    provider_homes.login_env("antigravity")
    os.utime(providers._agy_login_file(), (now[0], now[0]))
    now[0] += 1
    assert providers.signed_out("antigravity", other) and providers.signed_out("antigravity", keyless)
    assert len(runs) == 5
    # Left unfinished with its card gone, though agy still runs, checks go on sharing one answer.
    psmux = isinstance(dialect, tmux.Psmux)
    shown = []

    def server(*args, **kw):
        pane = args[args.index("-t") + 1] if "-t" in args else ""
        if args[0] == "list-panes":
            out = "%300001\tlogin antigravity\t0\tt-1\n%300002\tlogin codex\t0\tt-2"
        elif args[0] == "list-clients":
            out = "\n".join("1\tbrindle-app" if psmux else f"{pane}\tbrindle-view-1-1" for pane in shown)
        elif "window_id" in args[-1]:
            out = f"@300001\t{pane}\t90\tbrindle-app"
        else:       # psmux keeps when the pane was last typed in after its view has gone
            out = f"{pane}\t1800000000" if tmux.Psmux.TYPED in args[-1] else f"{pane}\tbrindle-app"
        return subprocess.CompletedProcess(args, 0, out, "")

    monkeypatch.setattr(tmux, "DIALECT", dialect)
    monkeypatch.setattr(tmux, "_tmux", server)
    monkeypatch.setattr(tmux, "pane_input", PANE_INPUT)
    monkeypatch.setenv("PSMUX_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(pty_view, "own_servers", lambda: {None})
    monkeypatch.setattr(spawn, "start", lambda *args, **kw: SimpleNamespace(
        pid=1, stdin=io.BytesIO(), kill=lambda: None, wait=lambda: 0))

    def card(pane):
        """The app opens a card showing ``pane``; call the result to close it."""
        shown.append(pane)
        view = pty_view.ControlView.open(dialect, None, pane, 90, 25) if psmux else None
        return lambda: (shown.remove(pane), view and view.close())

    card("%300001")()
    close_other = card("%300002")       # another provider's sign-in, on screen
    for _ in range(5):
        assert providers.signed_out("antigravity") == why
        now[0] += providers.LOGIN_CHECK_TTL
    assert len(runs) == 6
    # With the card on screen, the app's next check sees a finished sign-in.
    close_other()
    close = card("%300001")
    signed_in.append(True)
    assert providers.signed_out("antigravity") is None
    assert len(runs) == 7
    close()


def test_antigravity_login_quiet_catalog_never_waits_or_crosses_projects(account, monkeypatch, tmp_path):
    runs = []
    monkeypatch.setattr(providers, "_auth_probe", lambda *args: runs.append(args) or (0, "gemini-4-hydrogen\n"))
    home, project = tmp_path / "home", tmp_path / "home" / "project"
    (project / ".gemini").mkdir(parents=True)
    (project / ".gemini" / "settings.json").write_text("{}")
    monkeypatch.setattr(model_availability.Path, "home", lambda: home)

    def discover(cwd):
        request = model_availability.Request("antigravity", env=os.environ, cwd=str(cwd))
        return model_availability._isolated_discovery(request, model_availability.PROVISIONING_TIMEOUT)

    with pytest.raises(model_availability._DiscoveryError):
        discover(home)          # nothing read yet: no answer, rather than a probe past its budget
    assert runs == []
    assert providers.agy_account_models(os.environ)
    assert discover(home).models == {"gemini-4-hydrogen"}
    with pytest.raises(model_availability._DiscoveryError):
        discover(project)
    assert len(runs) == 1


def test_unknown_account_access_keeps_profiles_usable(repo, account, monkeypatch):
    now = [1_800_000_000.0]
    monkeypatch.setattr(providers.time, "time", lambda: now[0])
    monkeypatch.setattr(providers, "_auth_probe", lambda *args: (1, "gemini-4-hydrogen\n"))
    assert route(repo, CODEX, AGY).order[:2] == [CODEX, AGY]
    account.write_text(json.dumps({"tokens": {"id_token": "unreadable"}}))
    now[0] += quota.CLAUDE_USAGE_REFRESH_SECONDS
    monkeypatch.setattr(providers, "_auth_probe", lambda *args: (0, ""))
    assert route(repo).order[:2] == [CODEX, AGY]


@pytest.mark.variant("explicit opt-out keeps profiles eligible despite known account restrictions")
def test_skipping_can_be_disabled_in_config(repo, account, monkeypatch):
    free_codex(account)
    monkeypatch.setattr(providers, "_auth_probe", lambda *args: (0, "gemini-4-hydrogen\n"))
    assert route(repo, CODEX, AGY, skip_unrunnable=False).order[:2] == [CODEX, AGY]
