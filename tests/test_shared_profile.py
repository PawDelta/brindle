from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from contextvars import ContextVar, copy_context
from dataclasses import replace
from threading import Event
from types import SimpleNamespace

from brindle import agents, login_shell_env, procs, profiles, prompt_answer, signin_pause, wake
from brindle.db import Agent, DB, Workspace


def test_shared_profile_composes_once_per_recovery_identity(db, tmp_path, monkeypatch):
    root = str(tmp_path)
    ws = Workspace("w", root, "test", "root", "main", None, root, None, "test", 1)
    db.add_workspace(ws)
    source = tmp_path / ".brindle" / "agents" / "shared.md"
    source.parent.mkdir(parents=True)
    (source.parent.parent / "config.json").write_text('{"prompt_cache_prefix": false}')
    source.write_text("---\nextends: developer\nrules: [shared]\n---\nShared role guidance.\n")
    named = source.with_name("selected.md")
    named.write_text("---\nextends: dev.gpt-sol\n---\nNamed profile guidance.\n")
    rule = source.parent.parent / "rules" / "shared.md"
    rule.parent.mkdir()
    rule.write_text("Shared rule guidance.\n")
    first = Agent("first", ws.id, "selected", "codex", None, "assign", "starting", "",
                  None, 1, agent="shared", config_home="/account-a", weight="medium")
    for pane in (first, replace(first, id="second"), replace(first, id="other", config_home="/account-b")):
        db.add_agent(pane)

    entered, peer_started, release = Event(), Event(), Event()
    compositions = []
    named_loads = []
    rule_reads = []
    prompts = {}
    build = profiles._build
    read_pack = profiles.load_rule_pack
    step = agents._launch_step

    def counted(meta, body, name):
        if name == first.profile and "Shared role guidance." in body:
            compositions.append(body)
            if len(compositions) == 1:
                entered.set()
                assert release.wait(5)
            else:
                peer_started.set()   # the base implementation reaches composition again
        elif name == first.profile and "Named profile guidance." in body:
            named_loads.append(body)
        return build(meta, body, name)

    monkeypatch.setattr(profiles, "_build", counted)

    def counted_pack(name, repo):
        if name == "shared":
            rule_reads.append(name)
        return read_pack(name, repo)

    monkeypatch.setattr(profiles, "load_rule_pack", counted_pack)

    @contextmanager
    def observed_step(name):
        with step(name):
            if name == "profile_compose_wait_s":
                peer_started.set()
            yield

    monkeypatch.setattr(agents, "_launch_step", observed_step)
    clock = ContextVar("clock", default=0)

    def tick():
        clock.set(clock.get() + 1)
        return clock.get()

    monkeypatch.setattr(agents, "time", SimpleNamespace(monotonic=tick))
    monkeypatch.setattr(agents, "_shared_managed", lambda repo: None)

    def record_profile(profile, ws, *, agent, m):
        prompts[agent.id] = profile.prompt
        return profile

    monkeypatch.setattr(agents, "_with_newest_model", record_profile)
    monkeypatch.setattr(agents, "_check_launch_model", lambda *args: None)
    provider = SimpleNamespace(name="codex", launches_process=True, prompt_after_ready=False,
                               uses_hooks=True, startup_prompts=False,
                               command=lambda ctx: ["codex", "resume", ctx.resume, ctx.initial_prompt])
    monkeypatch.setattr(agents, "get_provider", lambda name: provider)
    monkeypatch.setattr(agents.company_identity, "launch_check", lambda *a, **kw: (None, None, None))
    monkeypatch.setattr(signin_pause, "record_launch", lambda agent: None)
    monkeypatch.setattr(agents, "launch_blockers", lambda *a, **kw: [])
    monkeypatch.setattr(agents.providers, "trust_codex_project", lambda repo: None)
    monkeypatch.setattr(wake, "applies_poke", lambda *a: False)
    monkeypatch.setattr(login_shell_env, "asks_daemon", lambda: False)
    monkeypatch.setattr(procs, "agent_panes_changed", lambda: None)
    monkeypatch.setattr(prompt_answer, "finish_launch", lambda *a: None)
    monkeypatch.setattr(agents.tmux, "ensure_session", lambda *a, **kw: None)
    monkeypatch.setattr(agents.tmux, "apply_theme", lambda session: None)
    monkeypatch.setattr(agents.tmux, "mark_launched", lambda target: None)
    monkeypatch.setattr(agents.tmux, "inherited_names", lambda session: set())
    panes = {}

    def new_window(session, name, path, argv, env, *, tag, **policy):
        pane_id = tag[1]
        target = f"%{pane_id}"
        panes[pane_id] = target, argv[-4:]
        return target

    monkeypatch.setattr(agents.tmux, "new_window", new_window)

    def launch(pane_id):
        own = DB(db.path)
        try:
            pane = own.get_agent(pane_id)
            token = agents._launch_steps.set({})
            try:
                agents._launch_resolved(own, pane, ws, prompt=f"task for {pane_id}", resume=f"ref-{pane_id}",
                                        watch_pane=False, model_checked=True)
                return agents._launch_steps.get()
            finally:
                agents._launch_steps.reset(token)
        finally:
            own.conn.close()

    with agents.shared_launch_checks(), ThreadPoolExecutor(2) as pool:
        lead = pool.submit(copy_context().run, launch, "first")
        try:
            assert entered.wait(5)
            peer = pool.submit(copy_context().run, launch, "second")
            assert peer_started.wait(5)
        finally:
            release.set()
        lead.result(5)
        peer_steps = peer.result(5)
        launch("other")
        assert len(compositions) == 2
        assert len(named_loads) == 2
        assert len(rule_reads) == 2
        assert peer_steps["profile_compose_wait_s"] > 0
        # The launch profile, the pane's env and its guardrails (twice) all read
        # the composed role: one shared composition, four hits.
        assert peer_steps["profile_compose_hits"] == 4
        assert peer_steps["profile_compose_validate_s"] > 0

        source.write_text(source.read_text() + "Revised while recovering.\n")
        launch("first")
        assert "Revised while recovering." in prompts["first"]
        assert len(compositions) == 3
        assert len(rule_reads) == 2

        rule.write_text("Revised rule during recovery.\n")
        launch("second")
        assert "Revised rule during recovery." in prompts["second"]
        assert len(compositions) == 3
        assert len(rule_reads) == 3

        named.write_text(named.read_text() + "Revised named profile.\n")
        launch("first")
        assert len(named_loads) == 3
        assert "Revised named profile." in named_loads[-1]

    assert panes == {
        pane_id: (f"%{pane_id}", ["codex", "resume", f"ref-{pane_id}", f"task for {pane_id}"])
        for pane_id in ("first", "second", "other")
    }
    assert {db.get_agent(pane_id).tmux_window for pane_id in panes} == {"%first", "%second", "%other"}
