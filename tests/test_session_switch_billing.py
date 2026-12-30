import json
import shutil
from dataclasses import replace

import pytest

from brindle import agents, handover, profiles, provider_switch, session_switch, workspaces
from test_session_switch import NOW, REAL_SPAWN, _send, launch, move_paused_workers, setup, world  # noqa: F401


@pytest.mark.parametrize("role", [
    "supervisor",
    pytest.param("ordinary-resume", marks=pytest.mark.variant(
        "Restoring the original credentials and resuming normally must settle the transfer receipt")),
    pytest.param("worker", marks=pytest.mark.variant(
        "A billing change after the worker probe could stop its old pane before the replacement was authorized")),
    pytest.param("worker-tmux", marks=pytest.mark.variant(
        "The replacement can inherit a billing key from tmux even when the daemon has no key")),
    pytest.param("worker-tmux-daemon-home", marks=pytest.mark.variant(
        "A ChatGPT login in the daemon's custom Codex home cannot authorize a key in a pane using its default home")),
])
def test_switch_refuses_changed_launch_billing(db, setup, world, monkeypatch, tmp_path, role):
    from brindle import config, connections, providers

    _, _, task, _ = setup
    if role == "worker-tmux-daemon-home":
        daemon_home = tmp_path / "daemon-codex"
        daemon_home.mkdir()
        (daemon_home / "auth.json").write_text('{"auth_mode":"chatgpt"}')
        monkeypatch.setenv("CODEX_HOME", str(daemon_home))
        assert providers.codex_chatgpt_login()
    else:
        monkeypatch.setattr(providers, "codex_chatgpt_login", lambda: False)
    monkeypatch.setattr(agents, "spawn", REAL_SPAWN)
    monkeypatch.setattr(agents, "_gate_commit", lambda *_: pytest.fail("unapproved launch reached commit"))
    stopped = []
    monkeypatch.setattr(agents, "_stop", lambda db, agent: stopped.append(agent.id))

    def change_connection():
        config.set_user(connections.KEY, {"codex": {"method": "api_key"}})
        monkeypatch.setenv("OPENAI_API_KEY", "fake-test-key")

    monkeypatch.setattr("brindle.procs.stop", lambda *a, **kw: None)
    if role in ("supervisor", "ordinary-resume"):
        def note(*args, **kwargs):
            change_connection()
            return "Continue the session"

        monkeypatch.setattr(provider_switch, "handoff_note", note)
        status, _ = _send("POST", "/v1/sessions/boss/switch-provider", {"provider": "codex", "per_token": False})
        assert 400 <= status < 500
        assert db.get_agent("boss").status == "paused"
        successor = db.get_agent("w1").parent_id
        path = "/v1/sessions/boss/switch-provider"
        status, preview = _send("GET", path)
        assert status == 200
        target = next(t for t in preview["targets"] if t["provider"] == "codex")
        assert target["per_token"] and target["available"]
        launched = []

        def approved_launch(db, agent, ws, **kw):
            assert json.loads(db.mark(agent.id, session_switch.LAUNCH_BILLING))["per_token"] == (role == "supervisor")
            launched.append(agent.id)
            launch(db, agent, ws, **kw)

        monkeypatch.setattr(agents, "_launch", approved_launch)
        if role == "ordinary-resume":
            config.set_user(connections.KEY, {})
            monkeypatch.delenv("OPENAI_API_KEY")
            agents.resume(db, successor)
        else:
            status, reply = _send("POST", path, {"provider": "codex", "per_token": True,
                                                 "billing_revision": target["billing_revision"]})
            assert status == 200 and reply["root_id"] == successor
        assert launched == [successor, "w1"]
        monkeypatch.setattr(agents, "_launch", launch)
        following = session_switch.switch(db, successor, "claude", NOW)
        assert db.get_agent("w1").parent_id == following["root_id"]
    else:
        probe = session_switch.worker_per_token

        def change_after_probe(*args):
            paid = probe(*args)
            assert not paid
            if role.startswith("worker-tmux"):
                monkeypatch.setattr("brindle.tmux.inherited_env", lambda _: {"OPENAI_API_KEY": "tmux-test-key"})
            else:
                change_connection()
            return paid

        monkeypatch.setattr(session_switch, "worker_per_token", change_after_probe)
        real_launch = agents._launch
        monkeypatch.setattr(agents, "_launch", lambda db, a, ws, **kw:
                            real_launch(db, a, ws, **kw) if a.parent_id else launch(db, a, ws, **kw))
        with pytest.raises(agents.AgentError):
            move_paused_workers(db)
        assert db.get_agent("w1").status == "paused"
    assert not stopped
    assert db.get_task(task.id).agent_id == "w1"



def test_worker_pane_keeps_billing_selectors_checked_before_stop(db, setup, world, monkeypatch):
    inherited = {"OPENAI_API_KEY": "approved-test-key"}
    monkeypatch.setattr("brindle.tmux.inherited_env", lambda _: dict(inherited))
    monkeypatch.setattr("brindle.providers.codex_chatgpt_login", lambda: False)
    monkeypatch.setattr(type(agents.get_provider("codex")), "command", lambda self, ctx: ["codex"])
    monkeypatch.setattr(agents, "spawn", REAL_SPAWN)

    def change_after_check(*args):
        inherited.update(OPENAI_API_KEY="changed-test-key", CODEX_API_KEY="new-test-key")

    pane = {}

    def open_window(db, agent, ws, *args, **kwargs):
        pane.update(agents._effective_window_env(agent, ws))
        raise agents.AgentError("end of simulated launch")

    monkeypatch.setattr(agents, "_gate_commit", change_after_check)
    real_launch = agents._launch
    monkeypatch.setattr(agents, "_launch", lambda db, a, ws, **kw:
                        real_launch(db, a, ws, **kw) if a.parent_id else launch(db, a, ws, **kw))
    monkeypatch.setattr(agents, "_open_window", open_window)
    db.set_status("w1", "idle")
    with pytest.raises(agents.AgentError):
        move_paused_workers(db, paid_workers={"w1"})
    assert inherited["OPENAI_API_KEY"] == "changed-test-key"
    assert pane["OPENAI_API_KEY"] == "approved-test-key" and "CODEX_API_KEY" not in pane


@pytest.mark.variant("The claim must not reuse profiles read for the preview, even inside a caller's read")
def test_a_profile_edit_after_the_preview_is_seen_at_the_claim(db, repo, setup, world):
    with profiles.reading():    # one request holding a read across the preview and the claim
        target = next(t for t in session_switch.targets(db, "boss", NOW) if t["provider"] == "codex")
        assert target["available"] and not target["per_token"]
        roles = repo / ".brindle" / "agents"
        roles.mkdir(parents=True, exist_ok=True)
        (roles / "supervisor.md").write_text("---\nname: supervisor\nauth: api_key\n---\nSupervise.\n")
        with pytest.raises(agents.AgentError):      # the supervisor now needs an API key
            session_switch.switch(db, "boss", "codex", NOW, expected_per_token=False,
                                  billing_revision=target["billing_revision"])
    assert not db.conn.execute("SELECT * FROM session_switches").fetchall()     # refused before any claim


@pytest.mark.variant("A worker in an attached repo can bill differently from the supervisor's checkout")
def test_switch_checks_worker_billing_at_preview_claim_and_stop(db, repo, setup, world, monkeypatch,
                                                               pane_env_without_probes):
    _, launches, task, _ = setup
    # git's background maintenance can drop its lock file mid-copy.
    attached = workspaces.adopt_root(db, str(shutil.copytree(
        repo, repo.parent / "attached", ignore=shutil.ignore_patterns("*.lock"))))
    db.add_agent(replace(db.get_agent("w1"), id="attached-worker", workspace_id=attached.id))
    paid_repos = {attached.repo_root}
    profile_for = agents._profile_for

    def profile(db, agent, ws, *args, **kwargs):
        result = profile_for(db, agent, ws, *args, **kwargs)
        if ws.repo_root in paid_repos and agent.parent_id and agent.provider == "codex":
            return replace(result, auth="api_key")
        return result

    monkeypatch.setattr(agents, "_profile_for", profile)
    target = next(t for t in session_switch.targets(db, "boss", NOW) if t["provider"] == "codex")
    assert target["per_token"]
    with pytest.raises(agents.AgentError):
        session_switch.switch(db, "boss", "codex", NOW, expected_per_token=False)

    with monkeypatch.context() as m:
        m.setattr(agents, "spawn", REAL_SPAWN)
        m.setattr(agents, "_launch", launch)
        m.setattr("brindle.procs.stop", lambda *args, **kwargs: None)
        path = "/v1/sessions/boss/switch-provider"
        body = {"provider": "codex", "per_token": True, "billing_revision": target.get("billing_revision")}
        paid_repos.add(str(repo))
        status, _ = _send("POST", path, body)
        assert 400 <= status < 500
        assert db.get_agent("w1").parent_id == "boss"
        paid_repos.remove(str(repo))
        assert _send("POST", path, body)[0] == 200
    assert db.get_agent("attached-worker").provider == "codex"
    assert db.get_agent(db.get_task(task.id).agent_id).provider == "codex"
