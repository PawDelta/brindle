"""Launching never leaves an agent hung at startup, and one that is stuck on
a prompt is visible.

- A profile's permission_mode (and allowed_tools) reaches the CLI on every
  launch path: a fresh spawn, a handoff/assign worker, a resume via `brindle
  continue` (with and without a saved conversation), and a reviewer.
- The worktree a Claude worker starts in is pre-trusted, so Claude Code's
  first-run folder-trust dialog never waits on nobody.
- The foreground launch paths (`brindle start`, handoff/assign) never wait on
  slow work: retention, culling, pool refills and startup dialogs happen in
  detached helpers.
- A pane showing a permission or trust prompt reads as 'waiting', and a
  worker stuck like that is reported to its supervisor, once.
"""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import threading
import time
from types import SimpleNamespace

import pytest

from brindle import (agents, cli, cull, filelock, pool, procs, prompt_answer, providers, secrets, sessions, tmux,
                     workspaces)
from brindle.db import Agent
from brindle.providers import ClaudeCode, trust_folder

from test_reliability import CLAUDE_BUSY, CLAUDE_IDLE
from test_codex_notify import CODEX_EMPTY_PANE, CODEX_NARROW_PANE

TRUST_SCREEN = (
    " Do you trust the files in this folder?\n\n"
    " /Users/me/.brindle/worktrees/proj/feature\n\n"
    " ❯ 1. Yes, proceed\n   2. No, exit\n\n Enter to confirm · Esc to exit\n"
)


@pytest.fixture
def isolated_health_clock(monkeypatch):
    # Virtual health deadlines must not advance during subprocess.wait's
    # Linux polling sleeps (git and trust setup use real subprocesses).
    from brindle import launch_health, providers

    clock = SimpleNamespace(**{name: getattr(time, name) for name in dir(time)})
    monkeypatch.setattr(launch_health, "time", clock)
    monkeypatch.setattr(cli, "time", clock)
    monkeypatch.setattr(providers, "time", clock)


def flag(argv: list[str], name: str) -> str | None:
    return argv[argv.index(name) + 1] if name in argv else None


@pytest.fixture
def launches(monkeypatch):
    """Record each CLI command line brindle would run, without running it."""
    seen: list[list[str]] = []

    def fake_open(db, agent, ws, name, argv, watch_pane):
        seen.append(argv)
        target = f"%fake-{agent.id}"
        db.update_agent(agent.id, tmux_window=target)
        agent.tmux_window = target
        return target

    monkeypatch.setattr(agents, "_open_window", fake_open)
    monkeypatch.setattr(ClaudeCode, "after_launch", lambda self, target: None)
    return seen


@pytest.fixture
def detached(monkeypatch):
    """Record brindle's detached helpers (`brindle _after-launch`, `_cull`,
    `_pool-fill`) instead of starting them; every other process runs."""
    started: list[list[str]] = []
    real = subprocess.Popen
    # Run from a checkout nested in a brindle worktree dir, brindle_invocation
    # picks the installed `brindle` instead of this interpreter.
    monkeypatch.setattr(providers, "_in_worktree", lambda path: False)

    def popen(args, *a, **k):
        if isinstance(args, list) and args[1:4] == ["-P", "-m", "brindle"] and str(args[4]).startswith("_"):
            started.append([str(x) for x in args])
            from unittest.mock import MagicMock
            mock_proc = MagicMock()
            mock_proc.poll.return_value = 0
            mock_proc.wait.return_value = 0
            mock_proc.returncode = 0
            mock_proc.pid = 99999
            return mock_proc
        return real(args, *a, **k)

    monkeypatch.setattr(subprocess, "Popen", popen)
    return started


@pytest.fixture
def root(db, repo):
    ws = workspaces.adopt_root(db, str(repo))
    boss = Agent("boss", ws.id, "supervisor", "claude", None, "interactive",
                 "processing", "%boss", None, time.time())
    db.add_agent(boss)
    return boss, ws


@pytest.fixture
def claude_config(tmp_path, monkeypatch):
    """A Claude Code config dir with an existing global state file."""
    config = tmp_path / "claude-config"
    config.mkdir(exist_ok=True)
    (config / ".claude.json").write_text(json.dumps(
        {"numStartups": 3, "projects": {"/elsewhere": {"hasTrustDialogAccepted": True}}}))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config))
    return config


# -- permission mode survives every launch path ----------------------------------


def test_resume_keeps_permission_mode_with_and_without_a_saved_conversation(
        db, root, launches, detached, claude_config):
    boss, ws = root
    worker, _ = agents.delegate(db, boss, ws, "developer", "add a flag", "assign")
    for a in (boss, worker):
        db.set_status(a.id, "paused")
    # The worker has a saved conversation (resumed with --resume); the
    # supervisor never said anything (starts fresh on its task).
    db.update_agent(worker.id, session_ref="sess-1")
    saved = claude_config / "projects" / "p"
    saved.mkdir(parents=True)
    (saved / "sess-1.jsonl").write_text("{}\n")
    launches.clear()

    agents.resume(db, boss.id, watch_pane=False)

    by_resume = {flag(argv, "--resume"): argv for argv in launches}
    assert flag(by_resume["sess-1"], "--permission-mode") == "auto"
    assert "Bash(git commit:*)" in flag(by_resume["sess-1"], "--allowedTools")
    assert len(launches) == 2


@pytest.mark.variant("regression: copied profile identity on resume")
def test_profile_named_differently_inside_still_resumes_with_its_own_permissions(
        db, root, launches, detached):
    """A copied profile whose frontmatter `name:` wasn't changed: the agent
    must record the file it was started from, or a resume loads another
    profile (here the built-in developer) with other permissions."""
    boss, ws = root
    agents_dir = os.path.join(ws.repo_root, ".brindle", "agents")
    os.makedirs(agents_dir)
    with open(os.path.join(agents_dir, "careful.md"), "w") as f:
        f.write("---\nname: developer\nprovider: claude\npermission_mode: auto\n---\nBe careful.\n")
    worker, _ = agents.delegate(db, boss, ws, "careful", "add a flag", "assign")
    assert db.get_agent(worker.id).profile == "careful"
    db.set_status(boss.id, "paused")
    db.set_status(worker.id, "paused")
    launches.clear()

    agents.resume(db, boss.id, watch_pane=False)

    assert [flag(argv, "--permission-mode") for argv in launches].count("auto") == 1


# -- worktree pre-trust ------------------------------------------------------------


@pytest.mark.variant("race: concurrent folder trust writes")
def test_concurrent_trusts_all_land(tmp_path, claude_config, monkeypatch):
    """The second writer reaches the lock while the first is between its read and
    its write: only the lock keeps the first from overwriting the second's entry."""
    folders = [tmp_path / "wt-a", tmp_path / "wt-b"]
    for f in folders:
        f.mkdir()
    first_inside, second_waiting, second_writing = threading.Event(), threading.Event(), threading.Event()
    real_lock, real_replace = providers._config_lock, providers._replace_json
    contended = []

    def lock(*a, **k):
        if threading.current_thread().name == "second":
            second_waiting.set()        # about to contend for the lock
        return real_lock(*a, **k)

    def second_is_blocked():            # parked in the lock's flock (LockFileEx), not yet in the critical section
        frame = sys._current_frames().get(second.ident)
        return frame is not None and frame.f_code in (filelock.acquire.__code__, filelock._windows_call.__code__)

    def replace(config, data, mode):
        name = threading.current_thread().name
        if name == "first":
            first_inside.set()          # read done, write pending
            assert second_waiting.wait(10), "the second writer never reached the lock"
            deadline = time.monotonic() + 10
            # Hold the write until the second writer is stuck behind the lock, or (with no
            # working lock) has read the same file and is about to write it too.
            while not (second_writing.is_set() or second_is_blocked()):
                assert time.monotonic() < deadline, "the second writer neither waited nor wrote"
            contended.append(second_is_blocked())
        elif name == "second":
            second_writing.set()
        real_replace(config, data, mode)

    monkeypatch.setattr(providers, "_config_lock", lock)
    monkeypatch.setattr(providers, "_replace_json", replace)
    first = threading.Thread(target=trust_folder, args=(str(folders[0]),), name="first")
    second = threading.Thread(target=trust_folder, args=(str(folders[1]),), name="second")
    first.start()
    assert first_inside.wait(10)
    second.start()
    first.join()
    second.join()
    assert contended == [True]          # the second writer really waited on the lock
    projects = json.loads((claude_config / ".claude.json").read_text())["projects"]
    assert all(projects[os.path.realpath(f)]["hasTrustDialogAccepted"] is True for f in folders)
    assert sorted(p.name for p in claude_config.iterdir()) == [".claude.json"]


def test_a_folder_is_trusted_on_windows_where_no_directory_opens(tmp_path, claude_config, monkeypatch):
    """Windows refuses os.open on a directory: brindle's hold on Claude
    Code's lock failed, so no folder was ever marked trusted (a session in a
    freshly cloned repo sat on Claude Code's trust dialog) and the lock was
    left behind for Claude Code's own writers to wait out."""
    from brindle import pidctl

    real_open = os.open

    def windows_open(path, flags, *args, **kwargs):
        if os.path.isdir(path):
            raise PermissionError(13, "Permission denied", path)
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(pidctl, "WINDOWS", True)
    monkeypatch.setattr(os, "open", windows_open)
    assert trust_folder(str(tmp_path)) is True
    projects = json.loads((claude_config / ".claude.json").read_text())["projects"]
    assert projects[os.path.realpath(tmp_path)]["hasTrustDialogAccepted"] is True
    assert sorted(p.name for p in claude_config.iterdir()) == [".claude.json"]


@pytest.mark.parametrize("target, name", [
    pytest.param(os, "replace", id="write",
                 marks=pytest.mark.variant("failed trust write preserves config")),
    # Claude Code's lock directory is made, then can't be held: it must not stay for Claude Code to wait out.
    pytest.param(providers._ClaudeLock, "__init__", id="lock",
                 marks=pytest.mark.variant("failed hold on Claude Code's lock leaves no lock directory")),
])
def test_trust_cleans_up_what_it_made_when_it_fails(tmp_path, claude_config, monkeypatch, target, name):
    config = claude_config / ".claude.json"
    before = config.read_text()

    def fail(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(target, name, fail)
    assert trust_folder(str(tmp_path)) is False
    assert config.read_text() == before
    assert sorted(p.name for p in claude_config.iterdir()) == [".claude.json"]


# -- the foreground launch path never waits on slow work -------------------------

HANG_GUARD = 30.0  # seconds a background step waits for start to return: only a hang guard


@pytest.fixture
def background_steps(monkeypatch):
    """The slow background steps, each recording how it ran, instead of a
    wall-clock budget a loaded runner misses: on start's own thread (the
    foreground), or on another thread, where it goes on only once start has
    returned (``returned``); start waiting for it records it as waited on."""
    caller, returned, ran = threading.current_thread(), threading.Event(), []

    def step(name):
        def run(*a, **k):
            if threading.current_thread() is caller:
                ran.append((name, "on start's thread"))
            else:
                ran.append((name, "after start returned" if returned.wait(HANG_GUARD) else "start waited on it"))
        return run

    monkeypatch.setattr(sessions, "enforce", step("sessions.enforce"))
    monkeypatch.setattr(cull, "sweep", step("cull.sweep"))
    monkeypatch.setattr(pool, "fill_in_background", step("pool.fill_in_background"))
    monkeypatch.setattr(procs, "stop", step("procs.stop"))
    after_launch = step("ClaudeCode.after_launch")
    monkeypatch.setattr(ClaudeCode, "after_launch", lambda self, target: after_launch())
    yield SimpleNamespace(ran=ran, returned=returned)
    returned.set()


def test_brindle_start_returns_within_budget(db, repo, monkeypatch, detached, background_steps):
    monkeypatch.setattr(cli.git, "require_user_identity", lambda path: None)
    monkeypatch.chdir(repo)
    ws = workspaces.adopt_root(db, str(repo))
    # A session still running here, which keeps running alongside the new one.
    old = agents.spawn(db, ws, "supervisor", provider_name="shell")
    calls: list[list[str]] = []
    real = subprocess.run

    def counted(args, *a, **k):
        calls.append(list(args))
        return real(args, *a, **k)

    monkeypatch.setattr(subprocess, "run", counted)
    try:
        cli.start(prompt=None, provider="shell", attach=False,
                  watch=False, autopilot=False, branch=None, worktree=None)
        background_steps.returned.set()
    finally:
        tmux.kill_session(ws.tmux_session)
    # Each subprocess start waits on costs wall time: about 30 now, 83 before.
    assert len(calls) <= 40, calls
    # No slow step ran in the foreground: none on start's thread, none that start waited for.
    assert all(how == "after start returned" for _, how in background_steps.ran), background_steps.ran
    assert db.get_agent(old.id).status != "paused"
    # Retention and culling went to the detached helper instead.
    assert ["_cull", "--repo", ws.repo_root] in [argv[4:] for argv in detached]
    styled = [c for c in calls if "window-style" in " ".join(c)]
    # One batched tmux call; psmux takes a chain a command at a time and is sent no window styles.
    assert len(styled) == (0 if isinstance(tmux.DIALECT, tmux.Psmux) else 1)
    assert not any("ls-remote" in c for c in calls)     # no network probe for the default branch


@pytest.mark.variant("#198: old tmux rejects a batch option")
def test_tmux_batch_falls_back_to_one_by_one_when_a_command_is_rejected(monkeypatch):
    """An older tmux rejecting one option must not drop the ones after it."""
    seen = []

    def fake(*args, check=True):
        seen.append(list(args))
        return SimpleNamespace(returncode=1 if ";" in args else 0)

    monkeypatch.setattr(tmux, "_tmux", fake)
    tmux._tmux_batch([["set-option", "a", "1"], ["set-option", "b", "2"]])
    assert seen[1:] == [["set-option", "a", "1"], ["set-option", "b", "2"]]


# -- a prompt is visible: 'waiting', and its supervisor is told once -----------------


def worker_on(db, ws, status, since, parent="boss"):
    a = Agent("w1", ws.id, "developer", "claude", parent, "assign", status, "%w1", None,
              since, status_since=since)
    db.add_agent(a)
    return a


@pytest.fixture
def screens(monkeypatch):
    """What each pane shows; the supervisor's is busy, so messages queue."""
    shown = {"%boss": CLAUDE_BUSY}
    monkeypatch.setattr(tmux, "capture", lambda target, **k: shown.get(target, CLAUDE_IDLE))
    monkeypatch.setattr(tmux, "paste", lambda *a, **k: None)
    monkeypatch.setattr(agents, "is_alive", lambda a, panes=None: True)
    monkeypatch.setattr(time, "sleep", lambda s: None)
    return shown


@pytest.mark.parametrize("status,mode", [
    pytest.param("waiting", "assign", marks=pytest.mark.variant("worker stuck at trust dialog")),
])
def test_trust_dialog_nobody_answered_is_reported_by_the_sweep(db, root, screens, monkeypatch, status, mode):
    """The sweep reads only a waiting worker's pane, and forwards its live
    menu once; turn-end hooks and settle_startups own the others."""
    _, ws = root
    screens["%w1"] = TRUST_SCREEN
    worker_on(db, ws, status, time.time() - 600)
    db.update_agent("w1", mode=mode)
    now = time.time()
    if status != "waiting":
        monkeypatch.setattr(tmux, "capture", lambda *a, **k: pytest.fail("captured a pane"))
    assert (cull.note_stuck(db, now, {}) != []) == (status == "waiting")
    assert cull.note_stuck(db, now + cull.STUCK_AFTER + 1, {}) == []
    assert db.pending_count("boss") == (status == "waiting")


@pytest.mark.parametrize("status,provider", [
    ("unknown", "codex"),       # issue #42: no hooks, stuck on a startup error
])
def test_silent_codex_worker_is_reported_once(db, root, screens, monkeypatch, status, provider):
    _, ws = root
    screens["%w1"] = "■ unexpected status 403 Forbidden: your plan doesn't include Codex\n"
    now = time.time()
    a = worker_on(db, ws, status, now - 3600)
    db.update_agent(a.id, provider=provider)
    last = now - cull.SILENT_AFTER - 5
    monkeypatch.setattr(tmux, "window_activity", lambda target, **k: last)

    assert cull.note_silent(db, now, {}) != []
    assert cull.note_silent(db, now + 60, {}) == []  # same silence: not again
    from conftest import full_text

    body = full_text(db, "boss", db.pop_pending("boss").body)
    assert "w1" in body and "403" in body and "another profile" in body


@pytest.fixture
def health(db, root, monkeypatch):
    from brindle import launch_health as lh
    _, ws = root
    a = worker_on(db, ws, "processing", 100)
    db.update_agent(a.id, task="implement a feature", provider="codex")
    a = db.get_agent(a.id)
    now = [100.0]
    sleeps, started, reports = [], [], []
    monkeypatch.setattr(lh.time, "time", lambda: now[0])
    # time.sleep is patched process-wide, so other threads and Popen.wait's
    # timeout polling (on this thread too) get the real sleep and never show
    # up in the recorded delays.
    creator = threading.current_thread()
    real_sleep = time.sleep

    def sleep(delay):
        if (threading.current_thread() is not creator
                or sys._getframe(1).f_globals.get("__name__") == "subprocess"):
            real_sleep(delay)
            return
        sleeps.append(delay)
        now[0] += delay

    monkeypatch.setattr(lh.time, "sleep", sleep)
    monkeypatch.setattr(agents, "_detach", started.append)
    monkeypatch.setattr(agents, "same_server", lambda *a: True)
    monkeypatch.setattr(agents, "owns_pane", lambda *a: True)
    monkeypatch.setattr(agents, "is_alive", lambda a, panes=None: True)
    monkeypatch.setattr(lh, "capture", lambda a: "working")
    monkeypatch.setattr(agents, "send_message", lambda db, to, body, **kw: reports.append((to, body)))
    lh.prepare(db, a, "effective-account")
    lh.bind(db, a, a.tmux_window)
    return lh, a, now, sleeps, started, reports


@pytest.mark.parametrize("screen,cause,refused", [
    pytest.param("■ unexpected status 403 Forbidden: secret-token https://private", "launch_auth", "provider_403",
                 marks=pytest.mark.variant("provider 403 cooldown without secret leak")),
    ("● API Error: model use case details have not been submitted secret-token", "bedrock_use_case", None),
    ("⏺ The model claude-fable-5-1 is not available on your vertex deployment.", "launch_model", None),
])
def test_current_failures_report_safe_actions_and_effective_cooldown(db, health, monkeypatch, screen, cause, refused):
    from brindle import model_access
    from brindle.pro import route_health
    lh, a, _, _, _, reports = health
    # Only the actual provider's response marker can attest a current failure.
    provider = "claude" if screen.startswith(("●", "⏺")) else "native" if screen.startswith("──") else "codex"
    db.update_agent(a.id, provider=provider)
    monkeypatch.setattr(lh, "capture", lambda a: screen)
    monkeypatch.setattr(agents, "route_context", lambda db_, agent, ws: ("bedrock", "claude-opus-5-5"))
    monkeypatch.setattr(route_health, "reporting", lambda: True)
    route_health.reset()
    lh.delivered(db, a)
    assert lh.inspect(db, a.id) == "failed"
    assert db.conn.execute("SELECT outcome FROM launch_health WHERE agent_id=?", (a.id,)).fetchone()[0] == "failed"
    assert len(reports) == 1
    body = reports[0][1]
    assert "Fix:" in body and "secret-token" not in body and "https://private" not in body
    denied = model_access.refused(a.profile, fp="effective-account")
    assert denied.key == cause
    assert (db.get_agent(a.id).status == "failed") == (cause == "launch_model")
    assert db.get_agent(a.id).failed_why == ("model" if cause == "launch_model" else None)
    # a rejected sign-in is the provider's stop (the learner leaves it out); a rejected model is not
    assert db.stop_of(a.id, 200.0)[0] == ("signed_out" if cause == "launch_auth" else None)
    ws = db.get_workspace(a.workspace_id)
    assert route_health.pending() == ({(ws.repo_root, provider, "bedrock", "claude-opus-5-5", refused): 1}
                                      if refused else {})
    route_health.reset()
    assert model_access.refused(a.profile, fp="another-account") is None
    assert lh.inspect(db, a.id) is None and len(reports) == 1


@pytest.mark.parametrize("provider,banner,marker", [
    ("claude", " ▐▛███▜▌   Claude Code v2.1.0\n▝▜█████▛▘  Sonnet · Claude Pro\n  ▘▘ ▝▝    /workspace", "⏺ API Error: 401 invalid API key"),
    ("claude", "╭─── Claude Code v2.1.0 ───╮\n│ Welcome back!             │\n│ Sonnet · Claude Pro       │\n│ /workspace                │\n╰──────────────────────────╯", "● API Error: 401 invalid API key"),
])
def test_startup_chrome_and_native_turn_accept_current_auth_failure(db, health, monkeypatch, provider, banner, marker):
    from brindle import model_access
    lh, a, _, sleeps, _, reports = health
    db.update_agent(a.id, provider=provider)
    turn = f"❯ {a.task}" if provider == "claude" else f"── brindle: turn 1 ──\n{a.task}"
    baseline = f"{banner}\n{turn}\n"
    monkeypatch.setattr(lh, "capture", lambda a: baseline + marker)
    lh.delivered(db, a, baseline)
    assert lh.inspect(db, a.id) == "failed"
    assert sleeps == [5.0]
    assert db.conn.execute("SELECT outcome FROM launch_health WHERE agent_id=?", (a.id,)).fetchone()[0] == "failed"
    assert len(reports) == 1 and "Fix:" in reports[0][1]
    assert "secret-token" not in reports[0][1] and "https://private" not in reports[0][1]
    assert model_access.refused(a.profile, fp="effective-account").key == "launch_auth"


@pytest.mark.parametrize("provider,screen", [
    ("native", "brindle: native worker w1 on chosen at https://private\n── brindle: turn 1 ──\nimplement a feature\nHere is an example:\n── brindle: turn 2 ──\n── brindle: the model endpoint failed: 401; this worker has stopped ──"),
])
def test_quoted_startup_and_turn_chrome_remain_silent_pending(db, health, monkeypatch, provider, screen):
    from brindle import model_access
    lh, a, _, _, _, reports = health
    db.update_agent(a.id, provider=provider)
    monkeypatch.setattr(lh, "capture", lambda a: screen)
    lh.delivered(db, a)
    assert lh.inspect(db, a.id) == "pending"
    assert reports == [] and db.pending_count("boss") == 0
    assert model_access.refused(a.profile, fp="effective-account") is None


def test_early_exit_reports_without_claiming_access(db, health, monkeypatch):
    lh, a, _, _, _, reports = health
    monkeypatch.setattr(agents, "is_alive", lambda a: False)
    # agent_env_mode enforce kept a variable out of its pane: the report names it.
    secrets.record_env("/repo", a.id, "enforce", ["STRAY_SETTING"])
    lh.delivered(db, a)
    assert lh.inspect(db, a.id) == "exited"
    assert len(reports) == 1 and "exited" in reports[0][1] and "retry" in reports[0][1]
    assert "STRAY_SETTING" in reports[0][1]


@pytest.mark.parametrize("provider", ["claude"])
def test_argv_health_waits_for_delayed_readiness_then_observes_current_error(
        db, root, launches, detached, monkeypatch, provider):
    import time
    from brindle import launch_health as lh
    boss, ws = root
    now, sleeps, reports = [100.0], [], []
    monkeypatch.setattr(time, "time", lambda: now[0])
    # time.sleep is patched process-wide: other threads and subprocess's
    # timeout polling get the real sleep, and only this thread's health waits
    # move the fake clock (same guard as the `health` fixture, #123).
    creator, real_sleep = threading.current_thread(), time.sleep

    def sleep(delay):
        if (threading.current_thread() is not creator
                or sys._getframe(1).f_globals.get("__name__") == "subprocess"):
            real_sleep(delay)
        elif abs(delay - 5.0) < 0.01 or abs(delay - 3.0) < 0.01:
            sleeps.append(delay)
            now[0] += delay
    monkeypatch.setattr(time, "sleep", sleep)
    monkeypatch.setattr(cli, "_helper_db", lambda: db)
    monkeypatch.setattr(agents, "same_server", lambda *a: True)
    monkeypatch.setattr(agents, "owns_pane", lambda *a: True)
    monkeypatch.setattr(agents, "is_alive", lambda a: True)
    shown = ["Trust this folder?"]
    monkeypatch.setattr(lh, "capture", lambda a: shown[0])
    monkeypatch.setattr(agents, "send_message", lambda db, to, body: reports.append(body))
    monkeypatch.setattr(agents, "model_problem", lambda *a, **k: None)
    monkeypatch.setattr(providers, "signed_out", lambda *a, **k: None)
    a = agents.spawn(db, ws, "developer", provider_name=provider, prompt="real task", parent_id=boss.id,
                     mode="assign", background_setup=True)
    token = a._launch_health_token
    assert sum("real task" in arg for arg in launches[-1]) == 1
    assert sleeps == [] and db.pending_count(a.id) == 0
    cli.launch_health_cmd(a.id, startup=True, token=token)
    assert now[0] == 105 and reports == []
    assert db.conn.execute("SELECT outcome FROM launch_health WHERE agent_id=?", (a.id,)).fetchone()[0] is None

    def delayed_ready(self, target):
        assert target == a.tmux_window
        now[0] = 112.0  # trust/readiness takes longer than the initial five seconds
        shown[0] = "■ unexpected status 403 Forbidden" if provider == "codex" else "● API Error: 401 invalid API key"
        return True

    monkeypatch.setattr(type(agents.get_provider(provider)), "after_launch", delayed_ready)
    cli.after_launch_cmd(a.id, token=token)
    cli.launch_health_cmd(a.id, startup=False, token=token, verify=True)
    row = db.conn.execute("SELECT * FROM launch_health WHERE agent_id=?", (a.id,)).fetchone()
    assert row["delivered_at"] == 112 and row["outcome"] is None and reports == []
    followups = [cmd for cmd in detached if cmd[4] == "_launch-health" and "--startup" not in cmd and "--verify" not in cmd]
    assert len(followups) == 1
    now[0] = 114.0
    cli.launch_health_cmd(a.id, startup=False, token=token)
    assert sleeps == [5.0, 3.0] and now[0] == 117
    assert db.conn.execute("SELECT outcome FROM launch_health WHERE agent_id=?", (a.id,)).fetchone()[0] == "failed"
    assert len(reports) == 1 and "Fix:" in reports[0]
    assert db.pending_count(a.id) == 0 and sum("real task" in arg for arg in launches[-1]) == 1


@pytest.mark.parametrize("provider,ready_screen", [("claude", "❯"), ("codex", CODEX_NARROW_PANE)],
                         ids=["claude", "codex"])
def test_provider_readiness_returns_acceptance_only_after_current_prompt(monkeypatch, provider, ready_screen):
    now = [100.0]
    monkeypatch.setattr(time, "time", lambda: now[0])
    monkeypatch.setattr(time, "sleep", lambda delay: now.__setitem__(0, now[0] + delay))
    ready_at = 190 if provider == "codex" else 106
    loading = "✨ Update available! 0.162.1 -> 0.163.0\nloading" if provider == "codex" else "loading"
    # Like tmux, colours only for a reader that asks: a narrow Codex pane needs them.
    monkeypatch.setattr(tmux, "capture", lambda *a, **k: loading if now[0] < ready_at
                        else ready_screen if k.get("escapes") else prompt_answer.plain(ready_screen))
    assert agents.get_provider(provider).after_launch("%test") is True
    assert now[0] == ready_at
    monkeypatch.setattr(tmux, "capture", lambda *a, **k: "loading")
    assert agents.get_provider(provider).after_launch("%test") is False
    assert now[0] == ready_at + (150 if provider == "codex" else 30)


@pytest.mark.parametrize("provider,trust_screen,ready_screen", [
    # agy's newer wording, which brindle missed: the worker sat on it unanswered
    ("antigravity", "Antigravity CLI requires permission to read, edit, and execute files here.\n\n"
                    "> Yes, I trust this folder\n  No, exit", "? for shortcuts"),
])
def test_trust_confirmation_is_not_yet_task_acceptance(monkeypatch, provider, trust_screen, ready_screen):
    now, keys = [100.0], []
    monkeypatch.setattr(time, "time", lambda: now[0])
    monkeypatch.setattr(time, "sleep", lambda delay: now.__setitem__(0, now[0] + delay))
    screens = iter([trust_screen, "loading", ready_screen])
    monkeypatch.setattr(tmux, "capture", lambda *a, **k: next(screens))
    monkeypatch.setattr(tmux, "send_keys", lambda *a: keys.append(a))
    assert agents.get_provider(provider).after_launch("%test") is True
    assert now[0] == 101.5 and keys == [("%test", "Enter")]


@pytest.mark.parametrize("replacement_point", ["capture"])
def test_concurrent_resume_cannot_report_or_mutate_replacement_launch(db, health, monkeypatch, replacement_point):
    from brindle import model_access
    from brindle.db import DB
    lh, a, now, sleeps, _, reports = health
    original_token = a._launch_health_token
    lh.delivered(db, a)
    other = DB(db.path)

    def replace_launch():
        resumed = other.get_agent(a.id)
        # Deliberately reuse the pane ID: a pane-only outcome CAS is insufficient.
        lh.prepare(other, resumed, "resumed-account")
        lh.bind(other, resumed, resumed.tmux_window)
        lh.delivered(other, resumed)
        assert resumed._launch_health_token != original_token

    if replacement_point == "wait":
        def sleep(delay):
            sleeps.append(delay)
            now[0] += delay
            replace_launch()
        monkeypatch.setattr(lh.time, "sleep", sleep)
    else:
        def capture(agent):
            replace_launch()
            return "■ unexpected status 403 Forbidden"
        monkeypatch.setattr(lh, "capture", capture)

    try:
        assert lh.inspect(db, a.id, token=original_token) is None
        row = other.conn.execute("SELECT * FROM launch_health WHERE agent_id=?", (a.id,)).fetchone()
        assert row["fingerprint"] == "resumed-account" and row["outcome"] is None
        assert sleeps == [5.0] and reports == []
        assert model_access.refused(a.profile, fp="effective-account") is None
    finally:
        other.conn.close()


def test_old_helper_started_after_resume_does_not_observe_new_launch(db, health, monkeypatch):
    lh, a, _, sleeps, _, reports = health
    old_token = a._launch_health_token
    resumed = db.get_agent(a.id)
    lh.prepare(db, resumed, "resumed-account")
    lh.bind(db, resumed, resumed.tmux_window)
    lh.delivered(db, resumed)
    monkeypatch.setattr(cli, "_helper_db", lambda: db)
    assert lh.inspect(db, a.id, token=old_token) is None
    cli.launch_health_cmd(a.id, startup=True, token=old_token)
    cli.after_launch_cmd(a.id, token=old_token)
    assert sleeps == [] and reports == []
    assert db.conn.execute("SELECT outcome FROM launch_health WHERE agent_id=?", (a.id,)).fetchone()[0] is None


def test_health_never_captures_a_reassigned_pane(db, health, monkeypatch):
    lh, a, _, _, _, reports = health
    monkeypatch.setattr(agents, "owns_pane", lambda *a: False)
    monkeypatch.setattr(lh, "capture", lambda *a: pytest.fail("read someone else's pane"))
    lh.delivered(db, a)
    assert lh.inspect(db, a.id) is None and reports == []


@pytest.mark.variant("race: resume during delivery capture")
def test_delivery_capture_binds_launch_before_concurrent_resume(db, health, monkeypatch):
    lh, a, _, _, started, _ = health
    fresh = db.get_agent(a.id)  # flush/runner loads an Agent without an in-memory token

    def capture(agent):
        lh.prepare(db, db.get_agent(a.id), "replacement")
        return "old screen"

    monkeypatch.setattr(lh, "capture", capture)
    lh.delivered(db, fresh, lh.before_delivery(db, fresh))
    assert started == []
    assert db.conn.execute("SELECT delivered_at FROM launch_health WHERE agent_id=?", (a.id,)).fetchone()[0] is None


@pytest.mark.variant("stale token cannot bind replacement pane")
def test_old_launch_cannot_bind_replacement_pane(db, health):
    lh, old, _, _, started, _ = health
    replacement = db.get_agent(old.id)
    lh.prepare(db, replacement, "replacement")
    lh.bind(db, old, "%old")
    row = db.conn.execute("SELECT pane FROM launch_health WHERE agent_id=?", (old.id,)).fetchone()
    assert row["pane"] == "" and started == []


@pytest.mark.parametrize("replacement_point", ["readiness"])
def test_readiness_helper_cannot_arm_concurrently_replaced_argv_launch(db, health, monkeypatch, replacement_point):
    lh, a, _, _, started, reports = health
    lh.prepare(db, a, "old-account", argv_task=True)
    lh.bind(db, a, a.tmux_window)
    old_token = a._launch_health_token

    def replace():
        resumed = db.get_agent(a.id)
        lh.prepare(db, resumed, "new-account", argv_task=True)

    def readiness(self, target):
        if replacement_point == "readiness":
            replace()
        return True

    monkeypatch.setattr(type(agents.get_provider(a.provider)), "after_launch", readiness)
    monkeypatch.setattr(agents, "ready", lambda *args: replace() if replacement_point == "ready" else None)
    monkeypatch.setattr(cli, "_helper_db", lambda: db)
    cli.after_launch_cmd(a.id, token=old_token)
    row = db.conn.execute("SELECT * FROM launch_health WHERE agent_id=?", (a.id,)).fetchone()
    assert row["token"] != old_token and row["delivered_at"] is None and row["outcome"] is None
    assert started == [] and reports == []


def test_launch_health_schema_migrates_existing_rows(db, health):
    from brindle.db import DB
    _, a, _, _, _, _ = health
    db.conn.execute("DROP TABLE launch_health")
    db.conn.execute("CREATE TABLE launch_health (agent_id TEXT PRIMARY KEY, pane TEXT NOT NULL, "
                    "fingerprint TEXT NOT NULL, delivered_at REAL, baseline TEXT NOT NULL DEFAULT '', outcome TEXT)")
    db.conn.execute("INSERT INTO launch_health (agent_id,pane,fingerprint) VALUES (?,?,?)",
                    (a.id, a.tmux_window, "legacy"))
    migrated = DB(db.path)
    try:
        row = migrated.conn.execute("SELECT * FROM launch_health WHERE agent_id=?", (a.id,)).fetchone()
        assert row["fingerprint"] == "legacy" and row["token"] == ""
        assert row["argv_task"] == 0
        assert row["submitted_prompt"] == ""
    finally:
        migrated.conn.close()


@pytest.mark.parametrize("reply,cause", [
    ("Here is the fixture:\nAPI Error: 401 invalid x-api-key", None),
])
def test_headless_runner_context_preserves_errors_and_quoted_output(db, health, monkeypatch, reply, cause):
    from brindle import model_access
    lh, a, _, _, _, reports = health
    db.update_agent(a.id, provider="claude", headless=1)
    baseline = f"── brindle: turn 1 ──\n{a.task}\n"
    monkeypatch.setattr(lh, "capture", lambda a: baseline + reply)
    lh.delivered(db, a, baseline)
    assert lh.inspect(db, a.id) == ("failed" if cause else "pending")
    refusal = model_access.refused(a.profile, fp="effective-account")
    assert (refusal.key if refusal else None) == cause
    assert len(reports) == bool(cause)


@pytest.mark.parametrize("reply,cause", [
    ("■ unexpected status 403 Forbidden\nThe retry succeeded.", None),
])
def test_codex_progress_and_response_context(db, health, monkeypatch, reply, cause):
    from brindle import model_access
    lh, a, _, _, _, reports = health
    screen = f"OpenAI Codex\n› {a.task}\n{reply}\n› \n100% context left"
    monkeypatch.setattr(lh, "capture", lambda a: screen)
    lh.delivered(db, a)
    assert lh.inspect(db, a.id) == ("failed" if cause else "pending")
    refusal = model_access.refused(a.profile, fp="effective-account")
    assert (refusal.key if refusal else None) == cause
    assert len(reports) == bool(cause)


@pytest.mark.parametrize("mutation", ["owner"])
def test_health_capture_cannot_report_after_agent_changes(db, health, monkeypatch, mutation):
    from brindle import model_access
    lh, a, _, _, _, reports = health
    owns = [True]
    monkeypatch.setattr(agents, "owns_pane", lambda *a: owns[0])

    def capture(agent):
        if mutation == "result":
            db.update_agent(a.id, result="done")
        else:
            owns[0] = False
        return "■ unexpected status 403 Forbidden"

    monkeypatch.setattr(lh, "capture", capture)
    lh.delivered(db, a)
    assert lh.inspect(db, a.id) is None
    assert reports == []
    assert model_access.refused(a.profile, fp="effective-account") is None
    assert db.conn.execute("SELECT outcome FROM launch_health WHERE agent_id=?", (a.id,)).fetchone()[0] is None


@pytest.mark.parametrize("provider,screen,cause", [
    pytest.param("claude", "Claude Code v2.1.0\n● Example:\n  API Error: 400 The selected model\n  is not available for this account", None,
                 marks=pytest.mark.variant("quoted provider error in example")),
])
def test_wrapped_provider_blocks_require_provider_context(provider, screen, cause):
    from brindle import launch_health
    found = launch_health.failure(screen, provider=provider)
    assert (found.key if found else None) == cause


@pytest.mark.variant("race: concurrent refusals and notices")
def test_concurrent_refusals_and_notices_preserve_every_update(monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from brindle import model_access
    save = model_access._save
    barrier = threading.Barrier(8)

    def slow_save(data):
        time.sleep(0.01)  # force overlapping writers without the process lock
        save(data)

    monkeypatch.setattr(model_access, "_save", slow_save)

    def record(i):
        barrier.wait(timeout=5)
        model_access.refuse(f"worker-{i}", model_access.LAUNCH_AUTH, fp=f"identity-{i}")
        return model_access.first_time("same-notice")

    with ThreadPoolExecutor(max_workers=8) as executor:
        assert sum(executor.map(record, range(8))) == 1
    assert all(model_access.refused(f"worker-{i}", fp=f"identity-{i}") == model_access.LAUNCH_AUTH
               for i in range(8))


@pytest.mark.parametrize("lost", [
    pytest.param(False, marks=pytest.mark.variant("slow original turn under load must not be submitted twice")),
    True,
])
def test_real_codex_footer_arms_delivery_followup_without_notify(db, root, launches, detached, monkeypatch,
                                                               isolated_health_clock, lost):
    from brindle import launch_health as lh, model_access
    boss, ws = root
    now, sleeps, reports = [100.0], [], []
    def sleep(delay):
        sleeps.append(delay)
        now[0] += delay
    monkeypatch.setattr(lh.time, "time", lambda: now[0])
    monkeypatch.setattr(lh.time, "sleep", sleep)
    monkeypatch.setattr(agents, "same_server", lambda *a: True)
    monkeypatch.setattr(agents, "owns_pane", lambda *a: True)
    monkeypatch.setattr(agents, "is_alive", lambda *a: True)
    monkeypatch.setattr(agents, "send_message", lambda db, to, body: reports.append(body))
    monkeypatch.setattr(tmux, "capture", lambda *a, **k: CODEX_EMPTY_PANE +
                        ("\nesc to interrupt" if not lost and now[0] >= 145.5 else ""))
    monkeypatch.setattr(cli, "_helper_db", lambda: db)
    monkeypatch.setattr(agents, "model_problem", lambda *a, **k: None)
    pasted, cleared = [], []
    def screen_capture(*args, **kwargs):
        value = CODEX_EMPTY_PANE + ("\nesc to interrupt" if not lost and now[0] >= 145.5 else "")
        return value if kwargs.get("escapes") else providers.Codex.ANSI_SGR.sub("", value)
    monkeypatch.setattr(tmux, "capture", screen_capture)
    def paste(*args, **kwargs):
        pasted.append(args[1])
        submitted_at = now[0]
        def after_paste(*args, **kwargs):
            value = CODEX_EMPTY_PANE + ("\nesc to interrupt" if now[0] >= submitted_at + 45 else "")
            return value if kwargs.get("escapes") else providers.Codex.ANSI_SGR.sub("", value)
        monkeypatch.setattr(tmux, "capture", after_paste)
    monkeypatch.setattr(tmux, "paste", paste)
    monkeypatch.setattr(tmux, "send_keys", lambda *args, **kwargs: cleared.append(args[1:]))
    a = agents.spawn(db, ws, "developer", provider_name="codex", prompt="real task",
                     parent_id=boss.id, mode="assign", background_setup=True)
    cli.after_launch_cmd(a.id, token=a._launch_health_token)
    assert now[0] == 100.5  # readiness schedules observation without waiting
    cli.launch_health_cmd(a.id, startup=False, token=a._launch_health_token, verify=True)
    row = db.conn.execute("SELECT * FROM launch_health WHERE agent_id=?", (a.id,)).fetchone()
    assert row["delivered_at"] > 100.5 and row["outcome"] is None
    assert len(pasted) == int(lost) and not cleared
    assert len([cmd for cmd in detached if "_launch-health" in cmd and "--startup" not in cmd and "--verify" not in cmd]) == 1
    assert sum("real task" in arg for arg in launches[-1]) == 1
    monkeypatch.setattr(lh, "capture", lambda a: "■ unexpected status 403 Forbidden\n" + CODEX_EMPTY_PANE)
    assert lh.inspect(db, a.id, token=a._launch_health_token) == "failed"
    assert now[0] >= row["delivered_at"] + 5
    assert len(reports) == 1 and model_access.refused(a.profile, fp=row["fingerprint"]) == lh.AUTH


@pytest.mark.parametrize("output,stale,draft", [
    pytest.param("• Working (4m 15s • esc to interrupt)", False, False, marks=pytest.mark.variant("real Codex footer without notify")),
    ("• Ran uv run pytest tests/test_feature.py -q\n  └ 1 passed", True, False),
    pytest.param("• Ran uv run pytest tests/test_feature.py -q\n  └ 1 passed", False, True, marks=pytest.mark.variant("tool output below unsubmitted draft")),
    ("• Working (6m 26s • esc to interrupt)", False, "collapsed"),
])
def test_codex_turn_under_submitted_brief_confirms_delivery(db, health, monkeypatch, output, stale, draft):
    lh, a, _, _, _, reports = health
    if draft == "collapsed":
        a.task = "Implement the approved permission editor using the real backend and preserve all provider protections."
        db.update_agent(a.id, task=a.task)
    # #236: submitted brief and turn output above the captured Codex footer,
    # without a second › separating the transcript from the composer.
    screen = f"› {a.task}\n\n{output}\n\n" + CODEX_EMPTY_PANE.split("\n", 1)[1]
    if draft == "history":
        screen = f"› previous task\n\n{output}\n\n› {a.task}\n\n  90% context left\n"
    elif draft == "collapsed":
        screen = screen.replace(a.task, a.task[:64] + "…")
    elif draft == "styled-followup":
        screen = "› Supervisor follow-up…\n\n" + output + "\n\n" + CODEX_EMPTY_PANE
    elif draft:
        screen = screen.replace(a.task, "an unrelated draft quoting tool output")
    rejected = bool(stale or draft and draft not in ("collapsed", "styled-followup"))
    cleared = []
    monkeypatch.setattr(lh, "capture", lambda a: screen)
    monkeypatch.setattr(tmux, "paste", lambda *a, **k: pytest.fail("brief submitted twice"))
    monkeypatch.setattr(tmux, "send_keys", lambda *a, **k: cleared.append(a))
    lh.verify_delivery(db, a, a.task, baseline=screen if stale else "")
    lh.verify_pending(db, a.id, a._launch_health_token)
    row = db.conn.execute("SELECT * FROM launch_health WHERE agent_id=?", (a.id,)).fetchone()
    assert (row["delivered_at"] is not None) == (not rejected)
    assert (row["outcome"] == "delivery-failed") == rejected
    assert bool(reports) == rejected
    assert bool(cleared) == rejected


APPROVAL_PROMPT = """\
  Would you like to run the following command?

  $ uv run pytest tests/test_feature.py -q

› 1. Yes, proceed (y)
  2. Yes, and don't ask again for this command (p)
  3. No, and tell Codex what to do differently (esc)
"""


@pytest.mark.parametrize("brief_visible", [
    True, "hooks",
    pytest.param("error", marks=pytest.mark.variant(
        "a fresh tool error above an active approval is not a failed launch")),
])
def test_codex_at_an_approval_prompt_is_delivered_or_at_least_not_failed(db, health, monkeypatch, brief_visible):
    lh, a, now, _, _, reports = health
    if isinstance(brief_visible, str):
        screen = ("Hooks need review\n› 1. Enable hooks\n  2. Skip hooks\nEnter to confirm"
                  if brief_visible == "hooks" else "■ Error: model not found\n" + APPROVAL_PROMPT)
        delivered = brief_visible == "error"
        monkeypatch.setattr(tmux, "send_keys", lambda *a, **kw: None)
        monkeypatch.setattr(tmux, "paste", lambda *a, **kw: None)
        lh.verify_delivery(db, a, a.task)
        monkeypatch.setattr(lh, "capture", lambda a: screen)
        if delivered:
            lh.delivered(db, a)
            now[0] += lh.FOLLOWUP_SECONDS
            assert lh.inspect(db, a.id, wait=False) == "waiting"
        else:
            lh.verify_pending(db, a.id, a._launch_health_token)
        assert db.get_agent(a.id).status == "waiting"
        assert now[0] == 100.0 + (lh.FOLLOWUP_SECONDS if delivered else 0)
        assert len(reports) == 1
        lh.inspect(db, a.id, wait=False)
        assert db.get_agent(a.id).status == "waiting"
        assert len(reports) == 1
        return
    # #240: earlier tool output and analysis above an approval prompt, no Working row.
    head = (f"› {a.task}\n\n• Explored\n  └ Read feature.py\n\n• The change looks small; running its tests.\n\n"
            if brief_visible else "")
    screen = head + APPROVAL_PROMPT
    monkeypatch.setattr(lh, "capture", lambda a: screen)
    monkeypatch.setattr(tmux, "paste", lambda *a, **k: pytest.fail("brief submitted twice"))
    lh.verify_delivery(db, a, a.task)
    lh.verify_pending(db, a.id, a._launch_health_token)
    row = db.conn.execute("SELECT * FROM launch_health WHERE agent_id=?", (a.id,)).fetchone()
    assert db.get_agent(a.id).status != "failed"
    assert (row["delivered_at"] is not None) == brief_visible
    assert row["outcome"] == (None if brief_visible else "awaiting-approval")
    assert len(reports) == 1 and "uv run pytest tests/test_feature.py" in reports[0][1]
    assert db.get_agent(a.id).status == "waiting"
    assert now[0] == 100.0


@pytest.mark.parametrize("started,clears", [(True, True), (False, True),
    pytest.param(False, False, marks=pytest.mark.variant("partial brief never clears"))])
def test_partial_first_brief_is_retried_and_verified(db, health, monkeypatch, started, clears):
    from brindle import prompt_answer
    lh, a, now, _, _, reports = health
    brief = "Implement a feature with these constraints.\n" + "\n".join(
        f"Instruction {i}: preserve the surrounding implementation conventions." for i in range(70))
    brief += "\nWorker restrictions:\n1. Work only here and nowhere else."
    db.update_agent(a.id, provider="claude", status="idle",
                    task=brief)
    a = db.get_agent(a.id)
    db.enqueue(a.id, a.task, None)
    old_error = "\x1b[31m● API Error: 401 invalid API key\x1b[0m\n"
    draft = "❯ brindle delivered this message: " + brief.rsplit("\n", 1)[0]
    screen = old_error + (draft if started else "\n".join(draft.splitlines()[-60:]))
    monkeypatch.setattr(lh, "capture", lambda a: screen)
    monkeypatch.setattr(tmux, "capture", lambda *a, **k: screen)
    monkeypatch.setattr(agents, "_paste_blocked", lambda a: False)
    monkeypatch.setattr(agents, "is_alive", lambda *a: True)
    pastes, keys = [], []
    def paste(*args, **kwargs):
        pastes.append(args[1])
        if len(pastes) == 1:
            assert prompt_answer.Startup(a.tmux_window, ask=lambda _: pytest.fail("draft classified as prompt")).step(screen) == ""
            if started:
                assert agents.get_provider("claude").after_launch(a.tmux_window)
            else:
                prompt_answer.launched(db, a)
                assert cull.settle_startups(db, now[0] + 41, {})
        if len(pastes) == 2:
            # A second flush cannot replace or duplicate this delivery.
            lh.verify_delivery(db, a, a.task)
            cli.launch_health_cmd(a.id, startup=False, token=token, verify=True)
            db.enqueue(a.id, "followup", None)
            assert not agents.flush(db, a.id)
            if started:
                agents.handle_hook(db, a.id, "prompt-submit", {"prompt": a.task})
    monkeypatch.setattr(tmux, "paste", paste)
    def clear(*args, **kwargs):
        nonlocal screen
        keys.append(args[1:])
        if clears:
            screen = old_error + "❯\n? for shortcuts"
    monkeypatch.setattr(tmux, "send_keys", clear)
    monkeypatch.setattr(cli, "_helper_db", lambda: db)
    prompt_answer.bind(db, a)
    assert agents.flush(db, a.id)
    assert len(pastes) == 1 and not keys
    token = db.conn.execute("SELECT token FROM launch_health WHERE agent_id=?", (a.id,)).fetchone()[0]
    cli.launch_health_cmd(a.id, startup=False, token=token, verify=True)
    row = db.conn.execute("SELECT * FROM launch_health WHERE agent_id=?", (a.id,)).fetchone()
    assert len(pastes) == (2 if clears else 1) and keys
    assert (row["delivered_at"] is not None) == started
    assert (row["outcome"] == "delivery-failed") == (not started)
    assert len(reports) == (0 if started else 1)
    assert db.get_agent(a.id).status == ("processing" if started else "failed")
    assert db.get_agent(a.id).failed_why == (None if started else "delivery")   # no sign-in fixes it
    if started:
        assert lh.inspect(db, a.id) == "pending" and reports == []


def test_resumed_startup_failure_observes_new_pane_before_delivery(db, health, monkeypatch):
    lh, a, _, _, _, reports = health
    ws = db.get_workspace(a.workspace_id)
    db.update_agent(a.id, tmux_window="%old", headless=1)
    a = db.get_agent(a.id)
    monkeypatch.setattr(type(agents.get_provider(a.provider)), "after_launch", lambda *a: False)
    # A native runner uses the headless launch path without invoking a CLI.
    db.update_agent(a.id, provider="native")
    a.provider = "native"
    def open_window(db, agent, ws, name, argv, watch_pane):
        row = db.conn.execute("SELECT pane FROM launch_health WHERE agent_id=?", (a.id,)).fetchone()
        assert row["pane"] == ""  # prepare did not inherit %old
        db.update_agent(a.id, tmux_window="%new")
        agent.tmux_window = "%new"
        return "%new"
    monkeypatch.setattr(agents, "_open_window", open_window)
    monkeypatch.setattr(agents, "is_alive", lambda *a: False)
    seen = []
    monkeypatch.setattr(lh, "capture", lambda a: seen.append(a.tmux_window) or "Error: authentication failed")
    agents._launch(db, a, ws, prompt="real task", resume="saved", watch_pane=False)
    assert lh.inspect(db, a.id, wait=False, token=a._launch_health_token) == "failed"
    assert seen == ["%new"] and len(reports) == 1


def test_new_pane_publication_and_early_delivery_schedule_once(db, health, monkeypatch):
    lh, a, now, sleeps, started, reports = health
    db.update_agent(a.id, tmux_window="%old")
    a = db.get_agent(a.id)
    lh.prepare(db, a, "resumed-account", argv_task=True)
    monkeypatch.setenv("BRINDLE_AGENT_ID", a.id)
    # The pane this process runs in: TMUX_PANE alone on tmux, psmux also asks its session.
    monkeypatch.setattr(tmux.DIALECT, "own_pane", lambda: "%new")
    monkeypatch.setattr(tmux, "current_server", lambda: "new-server")
    seen = []
    monkeypatch.setattr(lh, "capture", lambda a: seen.append((a.tmux_window, a.tmux_server)) or "new baseline")
    lh.delivered(db, db.get_agent(a.id), lh.before_delivery(db, a))
    assert started == [] and lh.inspect(db, a.id, wait=False) is None
    now[0] += 2
    db.update_agent(a.id, tmux_window="%new", tmux_server="new-server")
    a.tmux_window = "%new"
    lh.bind(db, a, "%new")
    lh.bind(db, a, "%wrong")
    lh.delivered(db, a)
    assert len(started) == 1 and seen == [("%new", "new-server")]
    assert lh.inspect(db, a.id) == "pending"
    assert sleeps == [3.0] and reports == []
    row = db.conn.execute("SELECT * FROM launch_health WHERE agent_id=?", (a.id,)).fetchone()
    assert row["pane"] == "%new" and row["baseline"] == "new baseline"


@pytest.mark.variant("incident: retry inherits MCP_TIMEOUT from the failed Claude process under load")
@pytest.mark.parametrize("inherited,extended", [("120000", True)])
def test_mcp_retry_extends_inherited_startup_budget(db, root, launches, detached, monkeypatch,
                                                  inherited, extended):
    from brindle import launch_health

    boss, ws = root
    monkeypatch.setenv("MCP_TIMEOUT", inherited)
    monkeypatch.setattr(launch_health, "mcp_failed", lambda *a: True)
    monkeypatch.setattr(agents, "is_alive", lambda *a: True)
    monkeypatch.setattr(agents, "close", lambda db, aid: db.update_agent(aid, status="done"))
    first = agents.request_review(db, boss, ws, "reviewer")
    db.update_agent(first.id, session_ref="failed-session")
    retry = agents.request_review(db, boss, ws, "reviewer")
    budgets = [int(json.loads(flag(argv, "--settings"))["env"]["MCP_TIMEOUT"]) for argv in launches]
    assert retry.id != first.id
    assert budgets[-1] > budgets[0] if extended else budgets[-1] == budgets[0]


def _claude_cache(monkeypatch, home):
    """Moves Claude Code's cache folder into ``home`` (on Windows it is in
    %LOCALAPPDATA%, which HOME doesn't move) and gives it back: where Claude
    Code 2.1.337 (env-paths' ``claude-cli-nodejs``) writes its MCP logs."""
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("LOCALAPPDATA", str(home))
    monkeypatch.delenv("XDG_CACHE_HOME", raising=False)
    return {"darwin": home / "Library" / "Caches" / "claude-cli-nodejs",
            "win32": home / "claude-cli-nodejs" / "Cache"}.get(sys.platform, home / ".cache" / "claude-cli-nodejs")


@pytest.mark.parametrize("stamp,sid,outcome", [
    ("1970-01-01T00-01-40-800Z", "sess-1", "mcp-failed"),     # same second as the launch
    ("1970-01-01T00-01-40-800Z", "other-session", None),      # another session's failure
    ("1970-01-01T00-00-10-000Z", "sess-1", None),             # a log from before this launch
])
def test_failed_brindle_mcp_start_is_told_to_the_supervisor(db, health, monkeypatch, tmp_path,
                                                            stamp, sid, outcome):
    lh, a, now, _, _, reports = health
    now[0] = 100.5
    lh.prepare(db, a, "effective-account")      # launched at t=100.5s
    _claude_cache(monkeypatch, tmp_path)
    db.update_agent(a.id, provider="claude", session_ref="sess-1")
    logs = lh.mcp_log_dir(db.get_workspace(a.workspace_id).path)
    logs.mkdir(parents=True)
    (logs / f"{stamp}.jsonl").write_text(
        json.dumps({"debug": "Starting connection", "sessionId": sid}) + "\n"
        + json.dumps({"error": "Connection timeout triggered", "sessionId": sid}) + "\n")

    agents.handle_hook(db, a.id, "tool-done", {})
    agents.handle_hook(db, a.id, "tool-done", {})   # reported once

    assert db.conn.execute("SELECT outcome FROM launch_health WHERE agent_id=?",
                           (a.id,)).fetchone()[0] == outcome
    assert [to for to, _ in reports] == (["boss"] if outcome else [])


CONNECTED = {"debug": "Successfully connected (transport: stdio) in 2542ms", "sessionId": "sess-ok"}
TOOL_ERROR = {"error": "Error executing tool publish_visual: nothing shows the person asked for this.",
              "sessionId": "sess-ok"}
STDERR = {"error": "Server stderr: WARNING something was slow", "sessionId": "sess-ok"}
CONNECT_FAILED = {"error": "Connection failed (404): Error POSTing to endpoint: not found", "sessionId": "sess-ok"}


@pytest.mark.parametrize("files,failed", [
    pytest.param([[CONNECTED, TOOL_ERROR]], False,
                 marks=pytest.mark.variant("real incident: a rejected publish_visual reported a healthy worker as disconnected")),
    pytest.param([[CONNECT_FAILED], [CONNECTED]], False,
                 marks=pytest.mark.variant("a failed start in one log must not outvote a connection in a later one")),
    pytest.param([[STDERR]], False,
                 marks=pytest.mark.variant("warning-only server stderr has no connection marker and must not read as a failure")),
    pytest.param([[CONNECT_FAILED]], True,
                 marks=pytest.mark.variant("the real 'Connection failed' format, which the timeout test's row doesn't use, stays detected")),
])
def test_mcp_tool_error_is_not_a_failed_start(tmp_path, monkeypatch, files, failed):
    from brindle import launch_health

    _claude_cache(monkeypatch, tmp_path)
    worktree = str(tmp_path / "wt")
    logs = launch_health.mcp_log_dir(worktree)
    logs.mkdir(parents=True)
    for n, rows in enumerate(files):
        (logs / f"2026-11-09T17-50-{37 + n:02d}-437Z.jsonl").write_text(
            "".join(json.dumps(row) + "\n" for row in rows))

    assert launch_health.mcp_failed(worktree, "sess-ok", 0.0) is failed


@pytest.mark.variant("pins mcp_log_dir to where Claude Code writes a long worktree's logs (cut name, cache root): "
                     "the other log tests make the folder with mcp_log_dir itself, so a wrong folder passes them")
def test_a_long_worktrees_failed_mcp_start_is_read_where_claude_code_logs_it(tmp_path, monkeypatch):
    """Claude Code cuts a worktree's dashed name at 200 characters and adds a
    hash, as for its scratchpads; on Windows its cache is in %LOCALAPPDATA%,
    and a long name takes its logs past the 260-character limit, where Claude
    Code (Node) still writes them and brindle must still read them."""
    from pathlib import Path

    from brindle import launch_health, paths
    from test_permission_grants import LONG_NAME, LONG_START

    logs = Path(paths.extended(_claude_cache(monkeypatch, tmp_path) / LONG_NAME / "mcp-logs-brindle"))
    logs.mkdir(parents=True)
    (logs / "2026-11-09T17-50-37-437Z.jsonl").write_text(json.dumps(CONNECT_FAILED) + "\n")

    assert launch_health.mcp_failed(LONG_START, "sess-ok", 0.0)


@pytest.mark.variant("regression: a reviewer's launch-health helper sat in the worktree a release removes; "
                     "failed on base")
def test_a_helper_detached_from_a_worktree_does_not_sit_in_it(tmp_path, monkeypatch):
    """A launch-health helper waits before it looks. Started from inside a worktree (a
    reviewer launched by its worker's report), it kept that worktree in use, and a release
    that stopped the reviewer was refused because the worktree couldn't be removed."""
    worktree, said = tmp_path / "worktree", tmp_path / "folder"
    worktree.mkdir()
    started, real = [], agents.processes.detach      # the real start, its process kept to wait on
    monkeypatch.setattr(agents.processes, "detach", lambda *a, **k: started.append(real(*a, **k)))
    monkeypatch.chdir(worktree)
    agents._detach([sys.executable, "-c", "import os, sys; open(sys.argv[1], 'w').write(os.getcwd())",
                    str(said)])
    started[0].wait()
    assert os.path.realpath(said.read_text()) != os.path.realpath(worktree)
