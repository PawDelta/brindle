from dataclasses import replace
from types import SimpleNamespace

from brindle import agents, codemap, knowledge, profiles, prompt_answer, signin_pause, wake
from brindle.db import Agent, Workspace
from brindle.service.routing import RoutingPolicy


def test_recovery_applies_current_supervisor_settings_without_routing_probes(db, tmp_path, monkeypatch):
    root = str(tmp_path)
    ws = Workspace("w", root, "test", "root", "main", None, root, None, "test", 1)
    db.add_workspace(ws)
    chat = Agent("first", ws.id, "supervisor", "claude", None, "interactive", "paused", "",
                 None, 1)
    panes = [chat, replace(chat, id="second"), replace(chat, id="third")]
    for pane in panes:
        db.add_agent(pane)

    library = tmp_path / ".brindle" / "agents"
    library.mkdir(parents=True)
    config = library.parent / "config.json"
    config.write_text('{"supervisor_profile": "chosen"}')
    (library / "chosen.md").write_text("---\nagent: claude\nmodel: opus\n---\n")
    (library / "changed.md").write_text("---\nagent: claude\nmodel: sonnet\n---\n")

    clock = 0.0
    selected = []

    def probe(provider, env):
        nonlocal clock
        clock += 7.786
        return None

    def command(ctx):
        selected.append(ctx.profile.model)
        return ["claude"]

    monkeypatch.setattr(agents, "time", SimpleNamespace(monotonic=lambda: clock))
    monkeypatch.setattr(agents, "unusable", probe)
    monkeypatch.setattr(RoutingPolicy, "load", lambda *a: SimpleNamespace(refusal=lambda p: None))
    monkeypatch.setattr(agents, "_base_launch_profile",
                        lambda *a: profiles.Profile("supervisor", "", "claude", ""))
    monkeypatch.setattr(agents, "_shared_managed", lambda *a: None)
    monkeypatch.setattr(agents, "_with_newest_model", lambda profile, *a, **kw: profile)
    monkeypatch.setattr(agents, "_with_default_model", lambda profile, *a: profile)
    monkeypatch.setattr(agents, "_airgap_check", lambda *a: None)
    monkeypatch.setattr(agents, "get_provider", lambda name: SimpleNamespace(
        name=name, launches_process=True, prompt_after_ready=False, uses_hooks=True, command=command))
    monkeypatch.setattr(agents.company_login, "claude_model", lambda model, path: model)
    monkeypatch.setattr(agents.company_identity, "launch_check", lambda *a, **kw: (None, None, None))
    monkeypatch.setattr(signin_pause, "record_launch", lambda *a: None)
    monkeypatch.setattr(agents, "launch_identity", lambda *a: ({}, False, ()))
    monkeypatch.setattr(agents, "launch_blockers", lambda *a, **kw: [])
    monkeypatch.setattr(agents, "_window_environment", lambda *a: ({}, None))
    monkeypatch.setattr(agents.providers, "trust_folder", lambda *a: None)
    monkeypatch.setattr(wake, "applies_poke", lambda *a: False)
    monkeypatch.setattr(agents, "_open_window", lambda *a, **kw: "%1")
    monkeypatch.setattr(prompt_answer, "finish_launch", lambda *a: None)
    monkeypatch.setattr(agents.tmux, "mark_launched", lambda *a: None)
    monkeypatch.setattr(codemap, "supervisor_map", lambda *a: None)
    monkeypatch.setattr(knowledge, "other_sessions_block", lambda *a: "")
    monkeypatch.setattr(knowledge, "repo_key", lambda *a: root)

    with agents.shared_launch_checks():
        for pane in panes:
            if pane is panes[-1]:
                config.write_text('{"supervisor_profile": "changed"}')
            agents._launch_resolved(db, pane, ws, prompt=None, resume="conversation",
                                    watch_pane=False, model_checked=True)

    assert clock == 0
    assert selected == ["opus", "opus", "sonnet"]
