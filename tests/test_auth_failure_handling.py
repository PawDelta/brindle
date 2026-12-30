import functools
import hashlib
import json
import os
import sys
import time
import pytest

from brindle import agents, autopilot, private_file, prompt_answer
from brindle.db import DB, Workspace

pytestmark = pytest.mark.usefixtures("fake_agent_cli")


@pytest.fixture(autouse=True)
def back_to_back_screen_reads(monkeypatch):
    """send_message reconciles its target's status from two screen reads
    0.7s apart; here they're taken back to back (still two, still compared)."""
    monkeypatch.setattr(agents, "reconcile", functools.partial(agents.reconcile, gap=0))


@pytest.fixture
def no_pane(monkeypatch):
    """agents.spawn records the agent (profile, autopilot, config home) but
    opens no tmux pane, for tests of what happens to an agent once it runs.
    The tests that resume or relaunch agents keep the real launch."""
    monkeypatch.setattr(agents, "_launch", lambda db_, a, ws, **kw: db_.set_status(a.id, "processing"))


@pytest.mark.skipif(sys.platform == "win32", reason="tests the conftest's test-server keeper session, a POSIX tmux "
                    "one (/bin/sh); the Windows test run has no keeper, and psmux's server ends with its last session")
@pytest.mark.variant("#199: close the first session before adding a window on the test server")
def test_test_server_survives_closing_its_first_session(tmp_path):
    from brindle import tmux

    tmux.ensure_session("first", str(tmp_path), {})
    tmux.kill_session("first")
    pane = tmux._tmux("new-window", "-d", "-P", "-F", "#{pane_id}", "/bin/sh").stdout.strip()
    assert tmux.window_alive(pane)


def test_rate_limit_with_session_id_401_not_treated_as_auth_failure(db, repo):
    ws = db.get_workspace("main") or Workspace("ws-rl", str(repo), "main", "main", "main", "main", str(repo), 20000, "tmux-rl", 0)
    db.add_workspace(ws)
    worker = agents.spawn(db, ws, "developer", mode="assign")
    # The fake CLI's pane reads as ready, so the launch didn't sit out after_launch's 30s.
    assert prompt_answer.pending(db) == []

    # A rate limit payload containing '401' only in session_id or transcript path
    payload = {
        "error": "rate_limit_error: Rate limit exceeded (429)",
        "session_id": "session-401abc",
        "path": "/logs/transcript-401.jsonl",
    }
    agents.handle_hook(db, worker.id, "stop-failure", payload)
    w = db.get_agent(worker.id)
    # Must NOT become failed
    assert w.status != "failed"


def test_worker_records_the_milestone_current_when_assigned(db, repo, no_pane):
    from brindle import view

    ws = Workspace("ws-ms", str(repo), "main", "main", "main", "main", str(repo), 20000, "tmux-ms", 0)
    db.add_workspace(ws)
    supervisor = agents.spawn(db, ws, "developer", mode="interactive")
    db.set_milestones(supervisor.id, [("Parse flags", "true", None), ("Print JSON", "true", None)])
    db.record_check(db.milestones(supervisor.id)[0].id, True, "ok")
    worker = agents.spawn(db, ws, "developer", mode="assign", parent_id=supervisor.id)
    db.update_agent(worker.id, weight="heavy")
    entry = view.agent_entry(db, db.get_agent(worker.id))
    assert (entry["milestone"], entry["weight"], entry["model_display"]) == ("Print JSON", "heavy", "Claude")
    assert "milestone" not in view.agent_entry(db, db.get_agent(supervisor.id))


def test_selected_model_stop_failure_fails_the_worker_and_tells_its_parent(db, repo, monkeypatch, no_pane):
    ws = Workspace("ws-model", str(repo), "main", "main", "main", "main", str(repo), 20000, "tmux-model", 0)
    db.add_workspace(ws)
    supervisor = agents.spawn(db, ws, "developer", mode="interactive")
    worker = agents.spawn(db, ws, "developer", mode="assign", parent_id=supervisor.id)
    told = []
    monkeypatch.setattr(agents, "send_message", lambda db_, to, body, **k: told.append(to))
    agents.handle_hook(db, worker.id, "stop-failure", {
        "error": "invalid_request", "last_assistant_message": "There's an issue with the selected model "
        "(us.anthropic.claude-haiku-4-5-v1:0). It may not exist or you may not have access to it."})
    assert (db.get_agent(worker.id).status, told) == ("failed", [supervisor.id])


def test_overloaded_stop_failure_tells_the_supervisor_its_kind_once(db, repo, monkeypatch, no_pane):
    ws = Workspace("ws-529", str(repo), "main", "main", "main", "main", str(repo), 20000, "tmux-529", 0)
    db.add_workspace(ws)
    supervisor = agents.spawn(db, ws, "developer", mode="interactive")
    worker = agents.spawn(db, ws, "developer", mode="assign", parent_id=supervisor.id)
    db.add_autopilot(supervisor.id)
    # Claude's usage window is known: a usage limit would pause the session's workers.
    monkeypatch.setattr(autopilot, "usage", lambda: {"used": 10, "resets_at": time.time() + 3600})
    told = []
    monkeypatch.setattr(agents, "send_message", lambda db_, to, body, **k: told.append((to, body)))
    payload = {"error": "overloaded_error", "last_assistant_message":
               'API Error: 529 {"type":"error","error":{"type":"overloaded_error","message":"Overloaded"},'
               '"request_id":"req_011CUxyz"}'}
    agents.handle_hook(db, worker.id, "stop-failure", payload)
    agents.handle_hook(db, worker.id, "stop-failure", payload)   # the same stop, seen again
    assert db.get_agent(worker.id).status == "idle"            # not paused; still takes a message
    assert db.get_autopilot(supervisor.id).state != "usage_paused"
    assert [to for to, _ in told] == [supervisor.id]
    assert "overloaded (529)" in told[0][1] and "req_011CUxyz" not in told[0][1]


@pytest.mark.variant("credential recovery must use a freshly exported API key in the launch environment")
def test_fresh_exported_key_included_in_agent_env(db, repo, monkeypatch):
    from brindle.db import Workspace, Agent
    from brindle import agents, keystore
    import os
    from unittest.mock import patch

    ws = Workspace("ws-auth-rot", str(repo), "main", "main", "main", "main", str(repo), 20000, "tmux-rot", 0)
    db.add_workspace(ws)
    a = Agent(id="a", workspace_id=ws.id, profile="developer", provider="claude",
              parent_id=None, mode="assign", status="failed", tmux_window="", result=None, created_at=0)

    with patch.dict(os.environ, {"ANTHROPIC_API_KEY": "new-rotated-key"}), \
         patch.object(agents.company_login, "stored_env", return_value={}), \
         patch.object(agents.company_identity, "enforced_route_env", return_value=None), \
         patch.object(agents.providers, "claude_org_managed", return_value=False):
        env = agents.agent_env(ws, "a", a, m=None)
        env = {**keystore.pane_keys({"ANTHROPIC_API_KEY"}, env), **env}
        assert env.get("ANTHROPIC_API_KEY") == "new-rotated-key"

    # a worker's pytest-xdist is capped, unless the person set it
    monkeypatch.delenv("PYTEST_XDIST_AUTO_NUM_WORKERS", raising=False)
    assert agents.agent_env(ws, "a", a, m=None)["PYTEST_XDIST_AUTO_NUM_WORKERS"] == "2"
    monkeypatch.setenv("PYTEST_XDIST_AUTO_NUM_WORKERS", "8")
    assert agents.agent_env(ws, "a", a, m=None)["PYTEST_XDIST_AUTO_NUM_WORKERS"] == "8"

    # a Claude pane starts in the app's theme: its "auto" theme reads COLORFGBG until a client answers
    for theme in ("light", "dark"):
        monkeypatch.setattr(agents.providers, "app_theme", lambda theme=theme: theme)
        assert agents.agent_env(ws, "a", a, m=None)["COLORFGBG"] == agents.providers.CLAUDE_COLORFGBG[theme]


@pytest.mark.variant("ownership: recovery cannot kill a pane on a foreign tmux server")
def test_resume_failed_agent_does_not_kill_foreign_server_or_unowned_pane(db, repo, monkeypatch, no_pane):
    from brindle.db import Workspace
    ws = Workspace("ws-foreign", str(repo), "main", "main", "main", "main", str(repo), 20000, "tmux-foreign", 0)
    db.add_workspace(ws)
    supervisor = agents.spawn(db, ws, "developer", mode="interactive")
    worker = agents.spawn(db, ws, "developer", mode="assign", parent_id=supervisor.id)
    db.set_status(worker.id, "failed")
    db.update_agent(worker.id, tmux_window="%7", tmux_server="other-server")

    killed = []
    monkeypatch.setattr(agents.tmux, "kill_window", lambda win: killed.append(win))
    monkeypatch.setattr(agents, "_launch", lambda *args, **kwargs: None)

    agents.resume(db, supervisor.id)
    assert "%7" not in killed


@pytest.mark.variant("failure path: an exited authentication failure must stay failed and request credentials")
def test_dead_failed_agent_preserves_failed_status_in_view_and_watch(db, repo, no_pane):
    from brindle.db import Workspace
    from brindle import view, watch
    ws = Workspace("ws-dead", str(repo), "main", "main", "main", "main", str(repo), 20000, "tmux-dead", 0)
    db.add_workspace(ws)
    worker = agents.spawn(db, ws, "developer", mode="assign")
    db.update_agent(worker.id, failed_why="auth")
    db.set_status(worker.id, "failed")
    worker = db.get_agent(worker.id)

    # Worker process has exited (alive=False)
    entry = view.agent_entry(db, worker, panes={}, alive=False)
    assert entry["status"] == "failed"
    assert watch.needs_you(entry, {"autopilot": False}) == "credentials need attention"


def test_continue_cmd_reloads_fresh_window_for_failed_root_with_attach(db, repo, monkeypatch, no_pane):
    from brindle import cli, workspaces
    ws = Workspace("ws-failed-root", str(repo), "main", "main", "main", "main", str(repo), 20000, "tmux-failed-root", 0)
    db.add_workspace(ws)

    # Supervisor itself failed with old window %old
    live_sup = agents.spawn(db, ws, "developer", mode="interactive")
    db.set_status(live_sup.id, "failed")
    db.update_agent(live_sup.id, tmux_window="%old")
    db.add_autopilot(live_sup.id)
    db.update_autopilot(live_sup.id, state="blocked", note="Credentials need attention")

    def fake_resume(db_arg, root_id, **kwargs):
        # Resume updates live_sup in DB with %new
        db.update_agent(root_id, tmux_window="%new", status="idle")
        fresh = db.get_agent(root_id)
        return [fresh]

    attached_windows = []
    monkeypatch.setattr(agents, "resume", fake_resume)
    monkeypatch.setattr(cli, "_attach", lambda ws, win: attached_windows.append(win))
    monkeypatch.setattr(cli, "_run", lambda fn, *args, **kwargs: fn(*args, **kwargs))
    monkeypatch.setattr(workspaces, "adopt_root", lambda db, cwd: ws)
    monkeypatch.setattr(agents, "is_alive", lambda a: True)
    monkeypatch.chdir(repo)

    # continue_cmd with attach=True must attach to %new, not %old!
    cli.continue_cmd(session_id=None, attach=True)
    assert attached_windows == ["%new"]

    # Also test explicit session_id with attach=True
    attached_windows.clear()
    cli.continue_cmd(session_id=live_sup.id[:6], attach=True)
    assert attached_windows == ["%new"]


@pytest.mark.parametrize("payload, why", [
    ({"error": "oauth_org_not_allowed", "error_details": "Organization not authorized"}, "auth"),
    pytest.param({"last_assistant_message": "Account billing error: credit balance depleted"}, "auth",
                 marks=pytest.mark.variant("the refusal is only in the assistant's last words")),
    pytest.param({"error": "invalid_request", "last_assistant_message": "There's an issue with the selected model (x)."},
                 "model", marks=pytest.mark.variant("a refused model is recorded on its profile, not its provider")),
])
def test_worker_failure_is_the_supervisors_and_session_keeps_running(db, repo, monkeypatch, no_pane, payload, why):
    from brindle import keystore, launch_health, provider_health, provider_homes
    from brindle.config import RepoConfig

    ws = Workspace("ws-enums", str(repo), "main", "main", "main", "main", str(repo), 20000, "tmux-e", 0)
    db.add_workspace(ws)
    sup = agents.spawn(db, ws, "developer", mode="interactive", autopilot=True)
    worker = agents.spawn(db, ws, "developer", mode="assign", parent_id=sup.id)
    told = []
    monkeypatch.setattr(agents, "_retest_keys", lambda provider: None)

    def skipped():
        return autopilot._unavailable("developer", RepoConfig(), str(repo))

    # An idle supervisor can assign again as soon as it's told: the route is out by then.
    monkeypatch.setattr(agents, "send_message", lambda db_, to, body, **k: told.append((to, bool(skipped()))))

    assert skipped() is None
    # What a real launch records for its worker (no_pane skips it).
    fp = launch_health.fingerprint(agents.load_profile("developer", str(repo)),
                                   agents._effective_window_env(worker, ws, None))
    db.conn.execute("INSERT OR REPLACE INTO launch_health (agent_id, token, pane, fingerprint) VALUES (?, 't', '', ?)",
                    (worker.id, fp))
    agents.handle_hook(db, worker.id, "stop-failure", payload)
    failed = db.get_agent(worker.id)
    assert (failed.status, failed.failed_why, told) == ("failed", why, [(sup.id, True)])
    assert db.get_autopilot(sup.id).state == "running"
    # Routing goes elsewhere, for a reviewer and a supervisor (installed=False) too.
    assert skipped()
    if why == "auth":
        assert not provider_health.check("claude", installed=False).ok
        provider_homes.login_env("claude")      # the person cancels without changing credentials
        assert skipped()
        keystore.set_key("OPENAI_API_KEY", "unrelated-key")
        assert skipped()
        with provider_homes.using("claude", str(repo / "other-cli-home")):
            assert provider_health.check("claude", installed=False).ok
        assert provider_health.check("claude", env={"ANTHROPIC_BASE_URL": "https://gateway"}, installed=False).ok

    agents.handle_hook(db, sup.id, "stop-failure", payload)     # the session itself can't go on
    assert db.get_autopilot(sup.id).state == "blocked"


def test_replacing_stored_key_lifts_only_refusals_that_used_it(db, repo, monkeypatch, no_pane):
    from brindle import keystore, provider_health, provider_homes

    ws = Workspace("ws-key-repair", str(repo), "main", "main", "main", "main", str(repo), 20000, "tmux-key", 0)
    db.add_workspace(ws)
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "subscription-token")
    keystore.set_key("ANTHROPIC_API_KEY", "old-key")
    worker = agents.spawn(db, ws, "developer", mode="assign")
    monkeypatch.setattr(agents, "_retest_keys", lambda provider: None)
    agents._record_credential_launch(db, worker, ws, None)
    agents.handle_hook(db, worker.id, "stop-failure", {"error": "oauth_org_not_allowed"})
    other = str(repo / "other-cli-home")
    provider_health.record_credentials_refused("claude", config_home=other)

    keystore.set_key("ANTHROPIC_API_KEY", "old-key", status="verified")
    assert provider_health.check("claude", installed=False).state == provider_health.REFUSED
    keystore.set_key("ANTHROPIC_API_KEY", "new-key")
    assert provider_health.check("claude", installed=False).ok
    with provider_homes.using("claude", other):
        assert provider_health.check("claude", installed=False).state == provider_health.REFUSED


def test_a_refused_key_holds_only_launches_that_would_use_it(db, repo, monkeypatch, no_pane):
    from brindle.config import RepoConfig
    from brindle.service import inbox

    ws = Workspace("ws-env-key", str(repo), "main", "main", "main", "main", str(repo), 20000, "tmux-env", 0)
    db.add_workspace(ws)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    session_env = {"ANTHROPIC_API_KEY": "key-one"}
    monkeypatch.setattr(agents, "_inherited_environment", lambda _: dict(session_env))
    monkeypatch.setattr(agents, "_retest_keys", lambda provider: None)
    first = agents.spawn(db, ws, "developer", mode="assign")
    agents._record_credential_launch(db, first, ws, None)
    agents._keep_off_failed_route(db, first, is_auth=True)

    def skipped():
        return autopilot._unavailable("developer", RepoConfig(), str(repo))

    assert skipped()
    session_env["ANTHROPIC_API_KEY"] = "key-two"
    assert skipped() is None
    second = agents.spawn(db, ws, "developer", mode="assign")
    agents._record_credential_launch(db, second, ws, None)
    assert inbox._credential_route(db, first) != inbox._credential_route(db, second)


@pytest.mark.variant("two sessions with different stored keys: only the delegating one's refusal may hold")
def test_routing_resolves_the_stored_credential_of_the_session_delegating(db, repo, monkeypatch, no_pane):
    from brindle.config import RepoConfig

    ws = Workspace("ws-roots", str(repo), "main", "main", "main", "main", str(repo), 20000, "tmux-roots", 0)
    db.add_workspace(ws)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.setattr(agents, "_inherited_environment", lambda _: {})
    monkeypatch.setattr(agents, "_retest_keys", lambda provider: None)
    one, two = (agents.spawn(db, ws, "developer", mode="interactive") for _ in range(2))
    db.set_session_credential(one.id, "ANTHROPIC_API_KEY", "key-one")
    db.set_session_credential(two.id, "ANTHROPIC_API_KEY", "key-two")
    # A role whose own env setting is part of the route its workers are refused on.
    role = repo / ".brindle" / "agents" / "tuned.md"
    role.parent.mkdir(parents=True, exist_ok=True)
    role.write_text("---\nname: tuned\nextends: developer\nenv.MY_SETTING: on\n---\nWork.\n")
    (repo / ".brindle" / "config.json").write_text(json.dumps(
        {"exclude_providers": ["codex", "antigravity", "opencode", "native"]}))
    worker = agents.spawn(db, ws, "dev.claude-sonnet", mode="assign", parent_id=one.id, agent_name="tuned")
    agents._record_credential_launch(db, worker, ws, None)
    agents._keep_off_failed_route(db, worker, is_auth=True)

    def delegate(caller):
        return autopilot.choose_profile(db, caller, str(repo), task="work", weight="medium", agent="tuned")

    with pytest.raises(autopilot.AutopilotError):
        delegate(one.id)
    assert delegate(two.id)


@pytest.mark.parametrize("name,keyed", [
    pytest.param("developer", False, marks=pytest.mark.variant("a persisted three-element launch mark must still decode")),
    pytest.param("open-worker", False, marks=pytest.mark.variant("OpenCode's historical config-only route and login home")),
    pytest.param("open-worker", True, marks=pytest.mark.variant("a historical keyed route holds its key and no other")),
])
def test_a_refusal_from_an_older_launch_mark_still_holds_its_route(db, repo, monkeypatch, no_pane, name, keyed):
    from brindle import provider_health

    profile_file = repo / ".brindle" / "agents" / "open-worker.md"
    profile_file.parent.mkdir(parents=True, exist_ok=True)
    profile_file.write_text("---\nname: open-worker\nprovider: opencode\n---\nWork.\n")
    ws = Workspace("ws-legacy", str(repo), "main", "main", "main", "main", str(repo), 20000, "tmux-old", 0)
    db.add_workspace(ws)
    pane_env = {"ANTHROPIC_API_KEY": "some-key"}
    monkeypatch.setattr(agents, "_inherited_environment", lambda _: dict(pane_env))
    monkeypatch.setattr(agents, "_retest_keys", lambda provider: None)
    worker = agents.spawn(db, ws, name, mode="assign")
    profile = agents._guarded_profile(worker, ws)
    home = provider_health._config_home(worker.provider, profile.env, worker.config_home)

    # The mark as it was written then: the route hashed with the config home alone.
    def old(*keys):
        parts = [sorted(profile.env.items()), profile.auth or "auto", home, *keys]
        return hashlib.sha256(json.dumps(parts).encode()).hexdigest()

    fingerprints = [("ANTHROPIC_API_KEY", provider_health.key_fingerprint("some-key"))]
    mark = [old(fingerprints), {}, home, old()] if keyed else [old(), {}, home]
    db.set_mark(worker.id, "credential-launch", json.dumps(mark))
    agents._keep_off_failed_route(db, worker, is_auth=True)

    def state():
        return provider_health.check(
            worker.provider, installed=False, env=profile.env, auth=profile.auth, config_home=worker.config_home,
            credential=lambda: agents.launch_credential(name, worker.provider, ws)).state

    assert state() == provider_health.REFUSED
    if keyed:
        pane_env["ANTHROPIC_API_KEY"] = "another-key"
        assert state() == provider_health.OK
        # A check that can't resolve the key holds the route.
        assert provider_health.check(worker.provider, installed=False, env=profile.env, auth=profile.auth,
                                     config_home=worker.config_home).state == provider_health.REFUSED
        pane_env["ANTHROPIC_API_KEY"] = "some-key"
    signed_in = provider_health.credential_home(worker.provider, {}, worker.config_home)
    provider_health.login_completed(worker.provider, signed_in, began_at=time.time() + 1)
    # Which of OpenCode's upstream logins refused wasn't recorded, so no sign-in is known to repair it.
    assert state() == (provider_health.REFUSED if worker.provider == "opencode" else provider_health.OK)


def test_cli_credential_replacement_lifts_refusal_in_its_own_home(brindle_home, tmp_path):
    from brindle import provider_health

    first, second = tmp_path / "first", tmp_path / "second"
    first.mkdir()
    second.mkdir()
    for home in (first, second):
        (home / ".credentials.json").write_text("{}")
        provider_health.record_credentials_refused("claude", config_home=str(home),
                                                   login_home=provider_health.credential_home("claude", {}, str(home)),
                                                   now=100)
        os.utime(home / ".credentials.json", (99, 99))
    # Signing in to a folder whose name only starts like this one repairs nothing here.
    provider_health.login_completed("claude", f"{first}{os.pathsep}other", began_at=101)
    assert provider_health.check("claude", installed=False, config_home=str(first), now=101).state == provider_health.REFUSED
    (second / ".credentials.json").write_text('{"new": true}')
    os.utime(second / ".credentials.json", (101, 101))
    assert provider_health.check("claude", installed=False, config_home=str(first), now=101).state == provider_health.REFUSED
    assert provider_health.check("claude", installed=False, config_home=str(second), now=101).ok
    # The same settings, but the pane's own home is elsewhere (a company identity's): not this refusal's.
    provider_health.record_credentials_refused(
        "claude", config_home=str(first), now=101,
        base=provider_health.credential_route("claude", None, None, str(first)))
    elsewhere = provider_health.credential_home("claude", {}, str(tmp_path / "company"))
    assert provider_health.check("claude", installed=False, config_home=str(first), now=101,
                                 credential=lambda: ({}, None, {}, elsewhere)).ok


def test_picker_login_clears_only_the_completed_home(brindle_home, tmp_path, monkeypatch):
    from brindle import doctor, picker, provider_health

    first, second = tmp_path / "first", tmp_path / "second"
    monkeypatch.setenv("BRINDLE_CLAUDE_CONFIG_HOME", str(first))
    monkeypatch.setattr(doctor, "signin_providers", lambda: ["claude"])
    # Claude's status can say logged in throughout a refused or cancelled login.
    monkeypatch.setattr(doctor, "signed_in_providers", lambda: ["claude"])
    for home in (first, second):
        provider_health.record_credentials_refused("claude", config_home=str(home),
                                                   login_home=provider_health.credential_home("claude", {}, str(home)))
    picker.sign_in("claude", run=lambda *a, **kw: (1, ""), echo=lambda _: None)
    assert provider_health.check("claude", installed=False, config_home=str(first)).state == provider_health.REFUSED
    assert picker.sign_in("claude", run=lambda *a, **kw: (0, ""), echo=lambda _: None)
    assert provider_health.check("claude", installed=False, config_home=str(first)).ok
    assert provider_health.check("claude", installed=False, config_home=str(second)).state == provider_health.REFUSED


def test_antigravity_login_requires_evidence_beyond_a_clean_terminal_exit(brindle_home, monkeypatch):
    from threading import Event, current_thread
    from types import SimpleNamespace

    from brindle import picker, provider_health, providers

    started, signed_in, repaired = Event(), Event(), Event()
    caller = current_thread()

    def probe(*args, **kwargs):
        if started.is_set() and current_thread() is not caller:
            assert signed_in.wait(2)
        return SimpleNamespace(confirmed=signed_in.is_set(), reason=None if signed_in.is_set() else "signed out")

    repair = provider_health.login_completed

    def record_repair(*args, **kwargs):
        repair(*args, **kwargs)
        repaired.set()

    def complete_login(*args, **kwargs):
        signed_in.set()
        assert repaired.wait(2)
        assert provider_health.check("antigravity", installed=False).ok
        return 0, ""

    monkeypatch.setattr(providers, "_agy_probe", probe)
    monkeypatch.setattr(provider_health, "login_completed", record_repair)
    provider_health.record_credentials_refused("antigravity",
                                               login_home=provider_health.credential_home("antigravity", os.environ))
    picker.run_provider_login("antigravity", run=lambda *a, **kw: (0, ""))
    assert provider_health.check("antigravity", installed=False).state == provider_health.REFUSED
    started.set()
    picker.run_provider_login("antigravity", run=complete_login)
    assert provider_health.check("antigravity", installed=False).ok


def test_opencode_login_repairs_a_pane_with_unrelated_cloud_settings(db, repo, monkeypatch, no_pane):
    from brindle import picker, provider_health

    profile = repo / ".brindle" / "agents" / "open-worker.md"
    profile.parent.mkdir(parents=True, exist_ok=True)
    profile.write_text("---\nname: open-worker\nprovider: opencode\n---\nWork.\n")
    ws = Workspace("ws-opencode", str(repo), "main", "main", "main", "main", str(repo), 20000, "tmux-open", 0)
    db.add_workspace(ws)
    pane_env = {"AWS_REGION": "us-east-1", "XDG_DATA_HOME": str(repo / "data")}
    monkeypatch.setattr(agents, "_inherited_environment", lambda _: dict(pane_env))
    worker = agents.spawn(db, ws, "open-worker", mode="assign")
    agents._record_credential_launch(db, worker, ws, None)
    agents._keep_off_failed_route(db, worker, is_auth=True, upstream="anthropic")

    home = worker.config_home
    assert home
    assert provider_health.check("opencode", installed=False, config_home=home).state == provider_health.REFUSED
    # Another data folder under the same config home holds another auth.json: its own route.
    pane_env["XDG_DATA_HOME"] = str(repo / "other-data")
    other = agents.spawn(db, ws, "open-worker", mode="assign")
    agents._record_credential_launch(db, other, ws, None)
    assert agents.launched_credential_route(db, other) != agents.launched_credential_route(db, worker)
    auth_file = repo / "data" / "opencode" / "auth.json"

    def complete_login(*args, **kwargs):
        auth_file.parent.mkdir(parents=True)
        auth_file.write_text(json.dumps({"anthropic": {"type": "api", "key": "first-key"}}))
        return 0, ""

    picker.run_provider_login("opencode", run=complete_login,
                              env={**os.environ, "OPENCODE_CONFIG_DIR": home, "XDG_DATA_HOME": str(repo / "data")})
    assert provider_health.check("opencode", installed=False, config_home=home).ok


def test_opencode_login_repairs_only_the_upstream_it_changed(db, repo, monkeypatch, no_pane):
    """One auth.json holds every upstream's login: signing in to one lifted the others' refusals too."""
    from brindle import opencode, picker, provider_health

    profile = repo / ".brindle" / "agents" / "open-worker.md"
    profile.parent.mkdir(parents=True, exist_ok=True)
    profile.write_text("---\nname: open-worker\nprovider: opencode\n---\nWork.\n")
    ws = Workspace("ws-upstreams", str(repo), "main", "main", "main", "main", str(repo), 20000, "tmux-up", 0)
    db.add_workspace(ws)
    monkeypatch.setattr(agents, "_inherited_environment", lambda _: {"XDG_DATA_HOME": str(repo / "data")})
    monkeypatch.setattr(agents, "_retest_keys", lambda provider: None)
    monkeypatch.setattr(agents, "send_message", lambda *a, **k: None)
    # Refusals come a minute before the sign-ins and turns that follow, whatever the clock's resolution.
    monkeypatch.setattr(provider_health, "_clock", lambda: time.time() - 60)
    auth_file = repo / "data" / "opencode" / "auth.json"
    auth_file.parent.mkdir(parents=True)
    logins = {name: {"type": "api", "key": f"old-{name}-key"} for name in ("anthropic", "openai", "google")}
    auth_file.write_text(json.dumps(logins))
    sup = agents.spawn(db, ws, "developer", mode="interactive")
    worker = agents.spawn(db, ws, "open-worker", mode="assign", parent_id=sup.id)
    agents._record_credential_launch(db, worker, ws, None)

    def turn(upstream, error=""):
        db.set_status(worker.id, "processing")
        opencode.handle_hook(db, worker.id, "opencode-stop", {"error": error, "upstream": upstream})

    def sign_in(upstream):
        def complete_login(*args, **kwargs):
            logins[upstream] = {"type": "api", "key": f"new-{upstream}-key"}
            auth_file.write_text(json.dumps(logins, indent=2))
            return 0, ""

        picker.run_provider_login("opencode", run=complete_login, env={
            **os.environ, "OPENCODE_CONFIG_DIR": worker.config_home, "XDG_DATA_HOME": str(repo / "data")})

    def state():
        return provider_health.check("opencode", installed=False, config_home=worker.config_home).state

    # Both fail on the one route the profile and data folder give.
    turn("anthropic", "APIError: 401 Unauthorized")
    turn("openai", "APIError: 401 Unauthorized")
    assert "-key" not in provider_health.path().read_text()
    sign_in("google")
    sign_in("openai")
    turn("openai")      # a turn that works on one says nothing of the other
    assert state() == provider_health.REFUSED
    sign_in("anthropic")
    assert state() == provider_health.OK

    turn("anthropic", "APIError: 401 Unauthorized")
    turn("anthropic")
    assert state() == provider_health.OK
    turn(None, "APIError: 401 Unauthorized")
    sign_in("google")       # it changed nothing
    assert state() == provider_health.REFUSED
    turn("openai")          # which upstream refused isn't known, so any turn that works ends it
    assert state() == provider_health.OK

    logins["google"] = {"type": "api", "key": "old-google-key"}
    auth_file.write_text(json.dumps(logins))
    turn(None, "APIError: 401 Unauthorized")
    sign_in("google")       # and so may any login that changes
    assert state() == provider_health.OK


@pytest.mark.parametrize("configured, chosen", [
    pytest.param("anthropic/sonnet", False, id="refused-upstream"),
    pytest.param(None, False, marks=pytest.mark.variant("OpenCode's config couldn't be read"), id="unknown"),
    pytest.param("openai/gpt-5", True, marks=pytest.mark.variant("another upstream is configured"), id="healthy"),
])
def test_an_unpinned_opencode_launch_is_judged_by_its_configured_model(db, repo, monkeypatch, no_pane,
                                                                       configured, chosen):
    """MODEL in the environment isn't what OpenCode launches on."""
    from brindle import opencode

    profile = repo / ".brindle" / "agents" / "open-worker.md"
    profile.parent.mkdir(parents=True, exist_ok=True)
    profile.write_text("---\nname: open-worker\nprovider: opencode\n---\nWork.\n")
    (repo / ".brindle" / "config.json").write_text('{"supervisor_profile": "open-worker"}')
    ws = Workspace("ws-unpinned", str(repo), "main", "main", "main", "main", str(repo), 20000, "tmux-un", 0)
    db.add_workspace(ws)
    monkeypatch.setenv("MODEL", "google/other")
    monkeypatch.setattr(agents, "_inherited_environment", lambda _: dict(os.environ))
    monkeypatch.setattr(agents, "unusable", lambda *a, **k: None)
    monkeypatch.setattr(opencode, "configured_model", lambda cwd, env: configured)
    worker = agents.spawn(db, ws, "open-worker", mode="assign")
    agents._record_credential_launch(db, worker, ws, None)
    agents._keep_off_failed_route(db, worker, is_auth=True, upstream="anthropic")

    choice = agents.supervisor_choice(str(repo))
    assert (choice is not None and choice.name == "open-worker") is chosen


def test_an_opencode_refusal_holds_only_its_own_upstream_while_it_lasts(tmp_path):
    """The route's newest refusal kept every upstream on it refused."""
    from brindle import provider_health

    home, span = str(tmp_path), provider_health.REFUSED_SECONDS
    for upstream, at in (("anthropic", 1000.0), ("openai", 1000.0 + span / 2)):
        provider_health.record_credentials_refused("opencode", config_home=home, upstream=upstream, now=at)

    def state(model, after):
        return provider_health.check("opencode", model=model, config_home=home,
                                     installed=False, now=1000.0 + after).state

    assert state("google/m", 1) == provider_health.OK
    assert state("anthropic/m", 1) == provider_health.REFUSED
    assert state("anthropic/m", span + 1) == provider_health.OK
    assert state("sonnet", span + 1) == provider_health.OK   # launches as anthropic/sonnet
    assert state("openai/m", span + 1) == provider_health.REFUSED


def test_paused_session_continue_clears_credential_block_and_resumes_autopilot_drive(db, repo, monkeypatch, no_pane):
    from brindle import cli, workspaces, sessions
    ws = Workspace("ws-paused-rec", str(repo), "main", "main", "main", "main", str(repo), 20000, "tmux-pr", 0)
    db.add_workspace(ws)
    sup = agents.spawn(db, ws, "developer", mode="interactive", autopilot=True)
    autopilot.set_goal(db, sup.id, "My Goal", [("Milestone 1", "true", "")])

    # Session encountered auth failure and blocked
    db.update_autopilot(sup.id, state="blocked", note="Credentials need attention: revoked API key")
    # User paused/stopped the session
    db.set_status(sup.id, "paused")

    resumed_ids = []
    def fake_resume(db_arg, root_id, **kwargs):
        resumed_ids.append(root_id)
        db.set_status(root_id, "idle")
        return [db.get_agent(root_id)]

    monkeypatch.setattr(agents, "resume", fake_resume)
    monkeypatch.setattr(cli, "_attach", lambda ws, win: None)
    monkeypatch.setattr(cli, "_run", lambda fn, *args, **kwargs: fn(*args, **kwargs))
    monkeypatch.setattr(workspaces, "adopt_root", lambda db, cwd: ws)
    monkeypatch.setattr(sessions, "paused", lambda db, root: [sessions.Session(db.get_agent(sup.id), ws, [db.get_agent(sup.id)], [ws.branch])])
    monkeypatch.setattr(agents, "is_alive", lambda a: False)
    monkeypatch.chdir(repo)

    # Continue the paused session
    cli.continue_cmd(session_id=sup.id[:6], attach=False)
    assert resumed_ids == [sup.id]

    # Verify credentials block was cleared
    ap = db.get_autopilot(sup.id)
    assert ap.state == "running"
    assert ap.note is None

    # Verify autopilot can drive again via on_stop
    sup_agent = db.get_agent(sup.id)
    decision = autopilot.on_stop(db, sup_agent, {})
    assert decision is not None
    assert decision.get("decision") == "block"


@pytest.mark.variant("security: opening the database and saving credentials must repair loose file permissions")
def test_set_session_credential_enforces_0600_permissions(tmp_path):
    db_file = tmp_path / "test.db"
    db_file.write_text("")

    def private():
        if sys.platform == "win32":     # no modes there: the file's ACL names this user alone
            fd = os.open(db_file, os.O_RDONLY)
            try:
                private_file.check_file(fd)
            finally:
                os.close(fd)
        else:
            assert (db_file.stat().st_mode & 0o777) == 0o600

    if sys.platform != "win32":
        db_file.chmod(0o666)
        assert (db_file.stat().st_mode & 0o777) != 0o600

    db = DB(str(db_file))
    private()

    if sys.platform != "win32":
        db_file.chmod(0o644)
    db.set_session_credential("ws-1", "ANTHROPIC_API_KEY", "secret-key")
    private()


def test_fresher_keystore_takes_precedence_over_older_session_credential(db, repo, monkeypatch, no_pane):
    from brindle import keystore, agents
    from brindle.db import Workspace

    ws = Workspace("ws-time-cred", str(repo), "main", "main", "main", "main", str(repo), 20000, "tmux-tc", 0)
    db.add_workspace(ws)
    worker = agents.spawn(db, ws, "developer", mode="assign")

    # Set session credential at t=100
    monkeypatch.setattr(time, "time", lambda: 100.0)
    db.set_session_credential(worker.id, "ANTHROPIC_API_KEY", "older-session-key")

    # Keystore updated at t=200
    monkeypatch.setattr(time, "time", lambda: 200.0)
    keystore.set_key("ANTHROPIC_API_KEY", "fresh-keystore-key")

    env = agents.agent_env(ws, worker.id, worker)
    assert env.get("ANTHROPIC_API_KEY") == "fresh-keystore-key"

    # Now simulate a fresher session credential at t=300
    monkeypatch.setattr(time, "time", lambda: 300.0)
    db.set_session_credential(worker.id, "ANTHROPIC_API_KEY", "freshest-session-key")

    env2 = agents.agent_env(ws, worker.id, worker)
    assert env2.get("ANTHROPIC_API_KEY") == "freshest-session-key"


def test_launch_resolves_effective_credentials_before_signed_out_probe(db, repo, monkeypatch):
    from brindle import keystore, providers
    from brindle.db import Workspace
    ws = Workspace("ws-launch-eff", str(repo), "main", "main", "main", "main", str(repo), 20000, "tmux-le", 0)
    db.add_workspace(ws)
    worker = agents.spawn(db, ws, "developer", mode="assign")

    # Set key in keystore (no key in os.environ)
    keystore.set_key("ANTHROPIC_API_KEY", "dummy-replacement-key-555")
    providers.approve_api_key("dummy-replacement-key-555")     # Claude Code's question answered
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)

    # Fake signed_out probe: if ANTHROPIC_API_KEY is not in full_env, reports loggedIn=False
    def fake_auth_probe(argv, env=None):
        if env and env.get("ANTHROPIC_API_KEY") == "dummy-replacement-key-555":
            return 0, '{"loggedIn": true}'
        return 1, '{"loggedIn": false}'

    monkeypatch.setattr(providers, "_auth_probe", fake_auth_probe)
    monkeypatch.setattr(providers, "_SIGNED_IN", {})
    opened = []
    monkeypatch.setattr(agents, "_open_window", lambda *args, **kwargs: opened.append(True))
    # On the class: undoing a patch of the shared provider instance leaves its
    # bound method behind as an instance attribute, shadowing later class patches.
    monkeypatch.setattr(type(agents.get_provider("claude")), "after_launch", lambda self, target: None)

    agents._launch(db, worker, ws, prompt="Task", resume=None, watch_pane=False)
    assert len(opened) == 1

    # With auth: subscription, API key is denied and probe fails with AgentError
    from brindle.profiles import Profile
    sub_prof = Profile("sub-worker", "developer", "claude", "Prompt", auth="subscription")
    monkeypatch.setattr(agents, "_profile_for", lambda *args, **kwargs: sub_prof)
    with pytest.raises(agents.AgentError) as exc:
        agents._launch(db, worker, ws, prompt="Task", resume=None, watch_pane=False)
    assert "signed in" in str(exc.value).lower()


def test_continue_cmd_does_not_clear_blocked_state_when_resume_fails_or_owner_block(db, repo, monkeypatch, no_pane):
    from brindle import cli, procs, workspaces
    ws = Workspace("ws-cli-block", str(repo), "main", "main", "main", "main", str(repo), 20000, "tmux-cb", 0)
    db.add_workspace(ws)

    sup = agents.spawn(db, ws, "developer", mode="interactive", autopilot=True)
    worker = agents.spawn(db, ws, "developer", mode="assign", parent_id=sup.id)
    db.set_status(worker.id, "failed")
    db.set_status(sup.id, "idle")
    db.update_autopilot(sup.id, state="blocked", note="Credentials need attention")

    # 1. Procs.stop fails so resume cannot restart the worker
    monkeypatch.setattr(procs, "stop", lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("shutdown error")))
    monkeypatch.setattr(cli, "_attach", lambda ws, win: None)
    monkeypatch.setattr(cli, "_run", lambda fn, *args, **kwargs: fn(*args, **kwargs))
    monkeypatch.setattr(workspaces, "adopt_root", lambda db, cwd: ws)
    monkeypatch.setattr(agents, "is_alive", lambda a: True)
    monkeypatch.chdir(repo)

    cli.continue_cmd(session_id=None, attach=False)
    # Autopilot MUST remain blocked because worker is still failed
    assert db.get_agent(worker.id).status == "failed"
    ap = db.get_autopilot(sup.id)
    assert ap.state == "blocked"
    assert "Credentials need attention" in (ap.note or "")

    # 2. When worker successfully restarts, if the block was an owner decision (not credentials), it is not cleared
    db.set_status(worker.id, "failed")
    db.update_autopilot(sup.id, state="blocked", note="Need user decision on database migration")
    monkeypatch.setattr(procs, "stop", lambda *args, **kwargs: 1)
    monkeypatch.setattr(agents, "_launch", lambda db_arg, a_arg, ws_arg, **kwargs: db_arg.set_status(a_arg.id, "idle"))
    cli.continue_cmd(session_id=None, attach=False)
    assert db.get_agent(worker.id).status == "idle"
    ap2 = db.get_autopilot(sup.id)
    assert ap2.state == "blocked"
    assert "Need user decision on database migration" in (ap2.note or "")


def test_resume_fresh_exported_key_wins_over_stale_keystore_key(db, repo, monkeypatch, no_pane):
    from brindle.keystore import _key_store
    from brindle.db import Workspace
    ws = Workspace("ws-stale-ks", str(repo), "main", "main", "main", "main", str(repo), 20000, "tmux-sks", 0)
    db.add_workspace(ws)

    supervisor = agents.spawn(db, ws, "developer", mode="interactive")
    worker = agents.spawn(db, ws, "developer", mode="assign", parent_id=supervisor.id)
    db.set_status(worker.id, "failed")

    # Keystore has an old stale key (from before session started)
    _key_store("ANTHROPIC_API_KEY").save({"value": "stale-revoked-key", "updated_at": 10.0})
    db.set_session_credential(supervisor.id, "ANTHROPIC_API_KEY", "stale-revoked-key")

    # Recovery process provides a fresh exported key
    monkeypatch.setenv("ANTHROPIC_API_KEY", "fresh-replacement-key-999")
    monkeypatch.setattr(agents, "_launch", lambda *args, **kwargs: None)

    agents.resume(db, supervisor.id)

    # Session credentials must have the fresh exported replacement, NOT the stale keystore key!
    sess_creds = db.get_session_credentials(supervisor.id)
    assert sess_creds.get("ANTHROPIC_API_KEY") == "fresh-replacement-key-999"

    # Subsequent worker delegated by supervisor gets the fresh replacement
    delegated_env = {}
    def capture_launch(db_arg, agent_arg, ws_arg, **kwargs):
        delegated_env.update(agents.agent_env(ws_arg, agent_arg.id, agent_arg))

    monkeypatch.setattr(agents, "_launch", capture_launch)
    worker2, _ = agents.delegate(db, supervisor, ws, "developer", "Next task", "assign")
    assert delegated_env.get("ANTHROPIC_API_KEY") == "fresh-replacement-key-999"


@pytest.mark.variant("credential rotation: resume must prefer the newer stored key over the stale shell key")
def test_resume_store_rotation_wins_over_stale_inherited_shell_env(db, repo, monkeypatch, no_pane):
    from brindle.db import Workspace
    from brindle import keystore, identity_lock
    ws = Workspace("ws-rot", str(repo), "main", "main", "main", "main", str(repo), 20000, "tmux-rot", 0)
    db.add_workspace(ws)

    sup = agents.spawn(db, ws, "developer", mode="interactive")
    db.set_status(sup.id, "paused")
    db.set_session_credential(sup.id, "ANTHROPIC_API_KEY", "stale-inherited-value", updated_at=10.0)
    # Keystore has a freshly rotated key with recent timestamp
    monkeypatch.setattr(keystore, "known_among", lambda *args, **kw: ["ANTHROPIC_API_KEY"])
    monkeypatch.setattr(keystore, "get_key_info", lambda name: ("fresh-store-value", 100.0))
    monkeypatch.setattr(agents, "_launch", lambda db_arg, a_arg, ws_arg, **kwargs: db_arg.set_status(a_arg.id, "idle"))
    monkeypatch.setattr(identity_lock, "ensure", lambda a: None)

    # Shell retains stale inherited value
    agents.resume(db, sup.id, recovery_env={"ANTHROPIC_API_KEY": "stale-inherited-value"})
    resolved = agents.agent_env(ws, sup.id, sup, m=None)
    assert resolved.get("ANTHROPIC_API_KEY") == "fresh-store-value"


def test_unavailable_keystore_does_not_abort_launch_or_resume(db, repo, monkeypatch, no_pane):
    from brindle.db import Workspace
    from brindle import keystore, identity_lock
    ws = Workspace("ws-unavail", str(repo), "main", "main", "main", "main", str(repo), 20000, "tmux-unavail", 0)
    db.add_workspace(ws)

    sup = agents.spawn(db, ws, "developer", mode="interactive")
    db.set_status(sup.id, "paused")
    # Simulate unavailable keychain / Secret Service
    monkeypatch.setattr(keystore, "known_among", lambda *args, **kw: ["ANTHROPIC_API_KEY"])
    def fail_keystore(name):
        raise keystore.CredentialError("keychain locked")
    monkeypatch.setattr(keystore, "get_key_info", fail_keystore)
    monkeypatch.setattr(agents, "_launch", lambda db_arg, a_arg, ws_arg, **kwargs: db_arg.set_status(a_arg.id, "idle"))
    monkeypatch.setattr(identity_lock, "ensure", lambda a: None)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "valid-exported-key")

    # Resume must succeed despite unavailable keystore
    resumed = agents.resume(db, sup.id)
    assert len(resumed) == 1

    # agent_env must succeed and select ambient valid exported key
    env = agents.agent_env(ws, sup.id, sup, m=None)
    assert env.get("ANTHROPIC_API_KEY") == "valid-exported-key"
    assert len(resumed) == 1

    # agent_env must succeed and select ambient valid exported key
    env = agents.agent_env(ws, sup.id, sup, m=None)
    assert env.get("ANTHROPIC_API_KEY") == "valid-exported-key"


