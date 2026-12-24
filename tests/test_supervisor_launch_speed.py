import json
import os
import threading
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from brindle import config as config_module
from brindle import (
    agents, codemap, git, knowledge, profiles, prompt_answer, provider_health, provider_homes, signin_pause,
    status_cache, tmux, wake,
)
from brindle import db as db_module
from brindle.db import Agent, Task, Workspace
from brindle.pro import license, managed_models, team_policy
from brindle.service.routing import RoutingPolicy


@pytest.fixture
def supervisor_recovery(db, tmp_path, monkeypatch):
    root = str(tmp_path)
    ws = Workspace("w", root, "test", "root", "main", None, root, None, "test", 1)
    db.add_workspace(ws)
    chat = Agent("first", ws.id, "supervisor", "claude", None, "interactive", "paused", "",
                 None, 1, config_home=str(tmp_path / "claude-home"))
    panes = [chat, *(replace(chat, id=name) for name in ("second", "third", "fourth", "fifth"))]
    for pane in panes:
        db.add_agent(pane)

    library = tmp_path / ".brindle" / "agents"
    library.mkdir(parents=True)
    config = library.parent / "config.json"
    config.write_text('{"supervisor_profile": "new"}')
    (library / "supervisor.md").write_text("---\nprovider: claude\nmodel: haiku\n---\n")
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

    monkeypatch.setattr(agents, "time", SimpleNamespace(monotonic=lambda: clock, time=lambda: clock))
    monkeypatch.setattr(agents, "unusable", probe)
    monkeypatch.setattr(provider_health, "check", lambda provider, *, model, **kw:
                        SimpleNamespace(ok=model != "opus", reason="unavailable"))
    monkeypatch.setattr(agents, "_shared_managed", lambda *a: None)
    monkeypatch.setattr(agents, "_with_newest_model", lambda profile, *a, **kw: profile)
    monkeypatch.setattr(agents, "_with_default_model", lambda profile, *a: profile)
    monkeypatch.setattr(agents, "_airgap_check", lambda *a: None)
    monkeypatch.setattr(agents, "get_provider", lambda name: SimpleNamespace(
        name=name, launches_process=True, prompt_after_ready=False, uses_hooks=True, command=command,
        hooks_disabled=lambda *a: None))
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
    monkeypatch.setattr(knowledge, "repo_key", lambda *a, **kw: root)
    return ws, panes, config, selected, lambda: clock


def test_recovery_keeps_cascade_order_and_shares_account_probes(db, supervisor_recovery, monkeypatch):
    ws, panes, config, selected, clock = supervisor_recovery
    chat = panes[0]
    monkeypatch.setattr(RoutingPolicy, "load", lambda *a: SimpleNamespace(refusal=lambda p, **kw: None))
    monkeypatch.setattr(knowledge, "other_sessions_block", lambda *a: "")
    with agents.shared_launch_checks():
        warmers = agents.warm_launch_profiles(db, [chat.id])
        for thread in warmers:
            thread.join(5)
            assert not thread.is_alive()
        assert clock() == 7.786

        for pane in panes:
            if pane is panes[1]:
                config.write_text('{"supervisor_profile": "other", "supervisor_fallbacks": ["changed"]}')
            if pane is panes[2]:
                config.write_text('{"supervisor_profile": "chosen", "supervisor_fallbacks": ["changed"]}')
            if pane is panes[4]:
                config.write_text('{"supervisor_profile": "new"}')
            before = clock()
            with provider_homes.using(pane.provider, pane.config_home):
                agents._launch_resolved(db, pane, ws, prompt=None, resume="conversation",
                                        watch_pane=False, model_checked=True)
            if pane is panes[0]:
                assert clock() == before

    # The second runs on its backup's provider, so on its backup's model, not the supervisor file's own.
    assert selected == ["sonnet-4-6", "sonnet", "sonnet", "sonnet", "sonnet-4-6"]
    assert clock() == 2 * 7.786


def test_recovery_resolves_graph_once_per_profile_and_reads_edits(db, repo, monkeypatch):
    ws = Workspace("w", str(repo), "test", "root", "main", git.current_branch(repo),
                   str(repo), None, "test", 1)
    db.add_workspace(ws)
    chat = Agent("open", ws.id, "supervisor", "claude", None, "interactive", "paused", "", None, 1)
    db.add_agent(chat)
    graph = repo / codemap.GRAPH
    graph.parent.mkdir()

    def write_graph(path, hub):
        path.write_text(json.dumps({"nodes": [{"id": "n", "label": hub, "source_file": "src/a.py"}],
                                    "links": [{"source": "n", "target": "n"}]}))

    write_graph(graph, "InitialHub")
    foreign_root = repo.parent / "foreign"
    foreign_graph = foreign_root / codemap.GRAPH
    foreign_graph.parent.mkdir(parents=True)
    write_graph(foreign_graph, "ForeignHub")
    foreign_ws = replace(ws, id="foreign", repo_root=str(foreign_root), path=str(foreign_root), base_branch=None)
    db.add_workspace(foreign_ws)
    foreign_chat = replace(chat, id="foreign-chat", workspace_id=foreign_ws.id)
    db.add_agent(foreign_chat)
    stamp = graph.stat().st_mtime_ns
    render = codemap._render_map

    def replace_during_render(data):
        replacement = graph.with_suffix(".new")
        write_graph(replacement, "UpdatedHub")
        os.utime(replacement, ns=(stamp, stamp))
        replacement.replace(graph)
        monkeypatch.setattr(codemap, "_render_map", render)
        return render(data)

    monkeypatch.setattr(codemap, "_render_map", replace_during_render)
    monkeypatch.setattr(codemap.shutil, "which", lambda cmd: "/bin/true")
    monkeypatch.setattr(agents, "_with_newest_model", lambda profile, *a, **kw: profile)
    monkeypatch.setattr(agents, "_with_default_model", lambda profile, *a: profile)
    lookups, find = [], git.list_worktrees

    def list_worktrees(root):
        lookups.append(root)
        return find(root)

    monkeypatch.setattr(git, "list_worktrees", list_worktrees)
    with agents.shared_launch_checks():
        first = agents._profile_for(db, chat, ws, m=None).prompt
        second = agents._profile_for(db, chat, ws, m=None).prompt
        foreign = agents._profile_for(db, foreign_chat, foreign_ws, m=None).prompt
    assert "InitialHub src/a.py" in first and "UpdatedHub src/a.py" in second
    assert str(graph) in first and str(graph) in second
    assert "ForeignHub src/a.py" in foreign and str(foreign_graph) in foreign
    assert "UpdatedHub" not in foreign and "ForeignHub" not in second
    assert len(lookups) <= 2


@pytest.mark.parametrize("graph_text, map_label", [
    pytest.param('{"nodes": null}', None, id="malformed-structure",
                 marks=pytest.mark.variant("valid JSON with malformed graph data must not abort launch")),
    pytest.param('{"nodes": [{"label": "Labeled", "source_file": "src/a.py"}], "links": [{}]}',
                 "Labeled", id="labeled-without-id",
                 marks=pytest.mark.variant("a label must render without eagerly indexing a missing node id")),
    pytest.param(r'{"nodes": [{"id": "n", "label": "\ud800", "source_file": "src/a.py"}],'
                 r' "links": [{"source": "n", "target": "n"}]}', None, id="surrogate-label",
                 marks=pytest.mark.variant("a graph can parse successfully but produce a non-UTF-8 prompt")),
])
def test_recovery_launches_despite_bad_graph_data(db, supervisor_recovery, monkeypatch, caplog, graph_text, map_label):
    ws, panes, _, selected, _ = supervisor_recovery
    graph = Path(ws.path) / codemap.GRAPH
    graph.parent.mkdir()
    graph.write_text(graph_text, encoding="utf-8")
    monkeypatch.setattr(codemap.shutil, "which", lambda cmd: "/bin/true")
    with agents.shared_launch_checks():
        for pane in panes[:2]:
            agents._launch_resolved(db, pane, ws, prompt=None, resume="conversation",
                                    watch_pane=False, model_checked=True)
    assert len(selected) == 2
    summary = codemap.supervisor_map(ws)
    if map_label is None:
        assert summary is None
        assert len([record for record in caplog.records if record.name == codemap.__name__]) == 1
    else:
        assert map_label in summary


def test_recovery_summary_skips_historical_rows_and_reads_live_state(db, supervisor_recovery, monkeypatch):
    ws, sessions, *_ = supervisor_recovery
    chat, intent, tasked, old_claim = sessions[:4]
    db.update_agent(intent.id, status="idle", task="Current intent", tmux_window="%1")
    db.update_agent(old_claim.id, status="idle", task="Stale pane claim", tmux_window="%1", created_at=0)
    db.update_agent(tasked.id, task="Current worker")
    key = knowledge.repo_key(ws.repo_root)
    knowledge.append(db, key, knowledge.INTENT, {"paths": ["src/intent.py"]}, session=intent.id)
    knowledge.append(db, key, knowledge.INTENT, {}, session=old_claim.id)
    other_repo = str(Path(ws.repo_root) / "other")
    db.add_workspace(replace(ws, id="other-repo", repo_root=other_repo, path=other_repo))
    db.add_agent(replace(intent, id="foreign", workspace_id="other-repo", task="Different checkout",
                         status="idle", tmux_window="%2"))
    knowledge.append(db, key, knowledge.INTENT, {}, session="foreign")
    worker = replace(chat, id="active-worker", parent_id=tasked.id, mode="assign", status="processing")
    history = replace(worker, id="historical-worker", result="reported", status="done")
    for a in (worker, history):
        db.add_agent(a)
        db.add_task(Task(f"task-{a.id}", ws.repo_root, a.id, tasked.id, ws.id, "developer",
                         "task", "assign", True, None, None, '["src/work.py"]',
                         None, "started", 1, 1))
    panes = tmux.PaneSnapshot(tmux.current_server())
    panes.update({"%1": True, "%2": True})
    monkeypatch.setattr(tmux, "list_panes", lambda: panes)
    inspected, scans = [], []
    load_task, list_agents = db_module._load_task, db.list_agents

    def load(row):
        inspected.append(row["agent_id"])
        return load_task(row)

    def scan(*a):
        scans.append(a)
        return list_agents(*a)

    monkeypatch.setattr(db_module, "_load_task", load)
    monkeypatch.setattr(db, "list_agents", scan)
    with agents.shared_launch_checks():
        first = agents._profile_for(db, chat, ws, m=None).prompt
        db.set_status(intent.id, "paused")
        second = agents._profile_for(db, chat, ws, m=None).prompt
        db.update_agent(worker.id, result="reported")
        third = agents._profile_for(db, chat, ws, m=None).prompt
    assert "Current intent" in first and "Current intent" not in second
    assert all("Stale pane claim" not in prompt for prompt in (first, second, third))
    assert "Current worker" in first and "Current worker" in second
    assert "Different checkout" not in first and "Current worker" not in third
    assert history.id not in inspected and scans == []


@pytest.mark.variant("BRINDLE_HOME changes while a warm-up still runs: it must keep its own home, not create the next")
def test_a_warm_up_still_running_keeps_the_home_it_was_started_for(db, supervisor_recovery, tmp_path, monkeypatch):
    # A warm-up outlived its recovery and read BRINDLE_HOME only when it got there: on a
    # Windows runner one created the next test's fresh home (test_updates' FileExistsError).
    _, panes, *_ = supervisor_recovery
    home = config_module.brindle_home()
    moved_on = threading.Event()
    seen = []

    def managed(repo_root):
        moved_on.wait()
        seen.append(config_module.brindle_home())

    monkeypatch.setattr(agents, "_shared_managed", managed)
    try:
        with agents.shared_launch_checks():
            warmers = agents.warm_launch_profiles(db, [panes[0].id])
        monkeypatch.setenv("BRINDLE_HOME", str(tmp_path / "next-home"))     # the next test's
    finally:
        moved_on.set()
    for thread in warmers:
        thread.join()
    assert seen == [home]


def test_recovery_shares_policy_reads_and_sees_policy_edits(db, supervisor_recovery, monkeypatch):
    ws, panes, config, selected, _ = supervisor_recovery
    config.write_text('{"supervisor_profile": "new", "supervisor_fallbacks": ["changed"]}')
    (config.parent / "agents" / "new.md").write_text("---\nprovider: claude\n---\n")
    entitlement = SimpleNamespace(org_id="test-org", features={team_policy.FEATURE},
                                  policy_version=1, role="member", policy_role=None)
    monkeypatch.setattr(license, "current", lambda **kw: entitlement)
    monkeypatch.setattr(profiles, "_org_entitled", lambda: False)
    monkeypatch.setattr(managed_models, "current", lambda *a: None)

    parsed = []
    parse = team_policy.parse_policy

    def counted_parse(org_id, body, *args):
        parsed.append(body["policy"]["allowed_profiles"])
        return parse(org_id, body, *args)

    def save_profiles(names, models=None):
        team_policy.save_cached(team_policy.OrgPolicy(
            org_id=entitlement.org_id, version=1, allowed_profiles=tuple(names),
            allowed_models=models, cached_for=(entitlement.role, entitlement.policy_role)))

    defaults, pane_reads = [], []

    def default_model(profile, cwd, **kw):
        defaults.append(profile.name)
        return "sonnet-4-6"

    def list_panes():
        pane_reads.append(True)
        return agents.tmux.PaneSnapshot(agents.tmux.current_server())

    monkeypatch.setattr(team_policy, "parse_policy", counted_parse)
    monkeypatch.setattr(agents.providers, "default_launch_model", default_model)
    monkeypatch.setattr(agents.tmux, "list_panes", list_panes)
    save_profiles(["new", "changed"])
    with agents.shared_launch_checks():
        for i, pane in enumerate(panes[:3]):
            if i == 2:
                save_profiles(["changed"], ("sonnet",))
                knowledge.append(db, ws.repo_root, knowledge.INTENT, {"summary": "auth"},
                                 session=panes[0].id)
            with provider_homes.using(pane.provider, pane.config_home):
                agents._launch_resolved(db, pane, ws, prompt=None, resume="conversation",
                                        watch_pane=False, model_checked=True)

    assert selected == [None, None, "sonnet"]
    assert parsed == [["new", "changed"], ["changed"]]
    assert defaults == ["new"]
    assert len(pane_reads) == 1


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
        monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
        monkeypatch.setenv("GIT_CONFIG_KEY_0", "remote.origin.url")
        monkeypatch.setenv("GIT_CONFIG_VALUE_0", "https://github.com/test/override")
        assert agents._shared_guidance_repo_key(str(repo)) == "github.com/test/override"
        assert len(config_reads) == 3

        monkeypatch.delenv("GIT_CONFIG_COUNT")
        git.out(["remote", "remove", "origin"], repo)
        monkeypatch.setenv("GIT_CONFIG_GLOBAL", "extra.gitconfig")
        assert agents._shared_guidance_repo_key(str(repo)) == str(repo.resolve())
        (repo / "extra.gitconfig").write_text('[remote "origin"]\n\turl = https://github.com/test/relative\n')
        assert agents._shared_guidance_repo_key(str(repo)) == "github.com/test/relative"


@pytest.mark.variant("a config written in the clock's last tick must not read as changed while git read it")
def test_recovery_shares_the_repo_key_of_a_config_written_in_the_clocks_last_tick(repo, monkeypatch):
    """Windows' clock (Python 3.12 reads it every 15.6 ms) can read no later than the
    repo's config written just before git reads it: that config didn't change while
    git read it, so the next launch reuses the read."""
    import os
    import time

    git.out(["remote", "set-url", "origin", "https://github.com/test/first"], repo)
    written = os.stat(repo / ".git" / "config")

    class CoarseClock:
        def __getattr__(self, name):
            return getattr(time, name)

        def time_ns(self):
            return max(written.st_mtime_ns, written.st_ctime_ns)

    monkeypatch.setattr(status_cache, "time", CoarseClock())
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


@pytest.mark.variant("the fallback origin read must get only what is left of the git read budget, not a fresh full timeout")
def test_recovery_repo_key_fallback_uses_the_rest_of_the_read_budget(repo, monkeypatch):
    clock = 0.0

    def failed_listing(*a, **kw):
        nonlocal clock
        clock += kw.get("timeout", git.TIMEOUT) / 2
        return SimpleNamespace(returncode=1)

    def read_origin(*a, **kw):
        nonlocal clock
        clock += kw["timeout"]
        return SimpleNamespace(returncode=0, stdout="https://github.com/test/fallback\n")

    monkeypatch.setattr(agents, "time", SimpleNamespace(monotonic=lambda: clock))
    monkeypatch.setattr(status_cache, "time", SimpleNamespace(monotonic=lambda: clock, time_ns=lambda: 0))
    monkeypatch.setattr(git, "run", failed_listing)
    monkeypatch.setattr(knowledge.spawn, "read", read_origin)
    with agents.shared_launch_checks():
        assert agents._shared_guidance_repo_key(str(repo)) == "github.com/test/fallback"
    assert clock == knowledge.GIT_TIMEOUT
