from dataclasses import replace
from types import SimpleNamespace

from brindle import agents, codemap, git, knowledge, profiles, prompt_answer, provider_health, signin_pause, wake
from brindle.db import Agent, Workspace
from brindle.service.routing import RoutingPolicy


def test_recovery_keeps_cascade_order_and_shares_account_probes(db, tmp_path, monkeypatch):
    root = str(tmp_path)
    ws = Workspace("w", root, "test", "root", "main", None, root, None, "test", 1)
    db.add_workspace(ws)
    chat = Agent("first", ws.id, "supervisor", "claude", None, "interactive", "paused", "",
                 None, 1)
    panes = [chat, replace(chat, id="second"), replace(chat, id="third"), replace(chat, id="fourth")]
    for pane in panes:
        db.add_agent(pane)

    library = tmp_path / ".brindle" / "agents"
    library.mkdir(parents=True)
    config = library.parent / "config.json"
    config.write_text('{"supervisor_profile": "other", "supervisor_fallbacks": ["changed"]}')
    (library / "other.md").write_text("---\nprovider: codex\nmodel: gpt-5.3-codex\n---\n")
    (library / "chosen.md").write_text("---\nprovider: claude\nmodel: opus\n---\n")
    (library / "changed.md").write_text("---\nprovider: claude\nmodel: sonnet\n---\n")
    (library / "new.md").write_text("---\nprovider: claude\nmodel: sonnet-4-6\n---\n")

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
    monkeypatch.setattr(provider_health, "check", lambda provider, *, model, **kw:
                        SimpleNamespace(ok=model != "opus", reason="unavailable"))
    monkeypatch.setattr(RoutingPolicy, "load", lambda *a: SimpleNamespace(refusal=lambda p: None))
    monkeypatch.setattr(agents, "_base_launch_profile",
                        lambda *a: profiles.Profile("supervisor", "", "claude", "", model="haiku"))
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
            if pane is panes[1]:
                config.write_text('{"supervisor_profile": "chosen", "supervisor_fallbacks": ["changed"]}')
            if pane is panes[3]:
                config.write_text('{"supervisor_profile": "new"}')
            agents._launch_resolved(db, pane, ws, prompt=None, resume="conversation",
                                    watch_pane=False, model_checked=True)

    assert selected == ["haiku", "sonnet", "sonnet", "sonnet-4-6"]
    assert clock == 2 * 7.786


def test_recovery_guidance_refreshes_the_shared_repo_key_after_origin_changes(repo, monkeypatch):
    git.out(["remote", "set-url", "origin", "https://github.com/test/first"], repo)
    config_reads = []
    run = git.run

    def counted(args, path, *a, **kw):
        if args[:2] == ["config", "--list"]:
            config_reads.append(path)
        return run(args, path, *a, **kw)

    monkeypatch.setattr(git, "run", counted)
    with agents.shared_launch_checks():
        assert agents._shared_guidance_repo_key(str(repo)) == "github.com/test/first"
        assert agents._shared_guidance_repo_key(str(repo)) == "github.com/test/first"
        assert len(config_reads) == 1
        git.out(["remote", "set-url", "origin", "https://github.com/test/second"], repo)
        assert agents._shared_guidance_repo_key(str(repo)) == "github.com/test/second"
        assert len(config_reads) == 2
