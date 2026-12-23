"""Closing a session ends the idle terminals of its workspaces (brindle.session_terminals).
The multiplexer and the process table are faked; the DB is real."""

import time
from types import SimpleNamespace

import pytest
from test_reap_stale import OLD, SESSION_INFOS, add, fake_tmux, pane, session  # noqa: F401 - fake_tmux is a fixture

from brindle import procs, session_terminals, tmux
from brindle.config import brindle_home
from brindle.db import Workspace
from brindle.service import sessions

SHELL_PID = 4242


@pytest.fixture
def kept_worker(db, tmp_path, fake_tmux, monkeypatch):  # noqa: F811 - the imported fixture
    """A session whose worker's workspace is kept (its branch isn't merged),
    its terminal holding only the shell brindle opened for it."""
    main = Workspace("proj/main", str(tmp_path), "main", "main", "main", None, str(tmp_path), None,
                     "brindle_proj_main", OLD)
    feat = Workspace("proj/feat", str(tmp_path), "feat", "worktree", "feat", "main", str(tmp_path / "feat"),
                     None, "brindle_proj_feat", OLD, session_root="boss")
    db.add_workspace(main)
    db.add_workspace(feat)
    add(db, main, "boss", mode="interactive", profile="supervisor")
    add(db, feat, "w1", parent_id="boss", result="did it")
    fake_tmux.sessions = [session(feat.tmux_session, pane("%3", feat.path, pid=SHELL_PID, cmd="zsh"))]
    fake_tmux.table = {SHELL_PID: procs.Proc(SHELL_PID, 1, "-zsh", "-zsh")}
    monkeypatch.setattr(procs, "table", lambda: dict(fake_tmux.table))
    # Each pane's visible rows and cursor (x, y): the shell's prompt, the cursor just after it.
    fake_tmux.screens = {"%3": (["~/feat % ", ""], 9, 0)}
    monkeypatch.setattr(session_terminals, "_screen", lambda p: fake_tmux.screens.get(p), raising=False)
    return fake_tmux


@pytest.mark.parametrize("beside", [
    pytest.param(None, marks=pytest.mark.variant(
        "a kept workspace's terminal, ended on close: the daemon-stop test runs the same cleanup")),
    pytest.param("a dead pane with no pid", marks=pytest.mark.variant(
        "tmux's own rows: the ordinary listing leaves the dead one out, so the shell is still idle"))])
def test_closing_a_session_ends_the_idle_terminal_of_its_kept_workspace(db, kept_worker, monkeypatch, beside):
    if beside:
        [s] = kept_worker.sessions
        head = f"{s.name}\t0\t{OLD:.0f}\t{OLD:.0f}"
        rows = (f"{head}\t%3\t{SHELL_PID}\t0\t{OLD:.0f}\tzsh\t{s.panes[0].path}\t\n"
                f"{head}\t%4\t\t1\t{OLD:.0f}\tclaude\t\tclaude\n")
        monkeypatch.setattr(tmux, "_tmux", lambda *args, **k: SimpleNamespace(
            returncode=0, stdout=rows if args[0] == "list-panes" else f"BRINDLE_HOME={brindle_home()}\n"))
        monkeypatch.setattr(tmux, "DIALECT", tmux.Dialect())    # the rows are tmux's, not psmux's
        monkeypatch.setattr(tmux, "_SESSION_HOMES", {})
        monkeypatch.setattr(tmux, "session_infos", SESSION_INFOS)

    sessions.close_session(db, "boss")

    assert kept_worker.killed == ["brindle_proj_feat"]
    assert db.get_workspace("proj/feat") is not None    # the workspace itself stays


@pytest.mark.parametrize("use", [
    pytest.param("a command running",
                 marks=pytest.mark.variant("a command in front when the close plans, not only on the re-read")),
    "a background job", "a client attached"])
def test_closing_a_session_leaves_an_idle_terminal_in_use(db, kept_worker, use):
    [s] = kept_worker.sessions
    if use == "a command running":
        s.panes[0].command = "python"
    elif use == "a background job":     # started with `&`: the shell is still in front
        kept_worker.table[4243] = procs.Proc(4243, SHELL_PID, "npm run dev", "npm run dev")
    else:
        s.attached = True

    sessions.close_session(db, "boss")

    assert kept_worker.killed == []


def test_closing_a_session_leaves_an_idle_terminal_that_changed_since_planning(db, kept_worker, monkeypatch):
    [s] = kept_worker.sessions

    def listing(prefix="brindle_", fresh=False):
        if fresh:      # the re-read just before ending it: a command has started in the pane
            s.panes[0].command = "python"
        return kept_worker.sessions
    monkeypatch.setattr(tmux, "session_infos", listing)

    sessions.close_session(db, "boss")

    assert kept_worker.killed == []
    assert db.get_agent("w1").dismissed_at is not None    # the close itself went through


@pytest.mark.parametrize("output", [
    "its cursor below the prompt",
    # Its last output looks like a prompt, without a newline: the cursor sits just after it.
    "output that looks like a prompt"])
def test_long_cmdlet_not_idle_in_a_powershell_pane(db, kept_worker, monkeypatch, output):
    """``Get-Content -Wait`` runs within PowerShell's own process: the pane's command
    is still the shell and it has no child. It is writing output: in use."""
    monkeypatch.setattr(tmux, "DIALECT", tmux.Psmux())
    [s] = kept_worker.sessions
    s.panes[0].command = "pwsh"
    kept_worker.table[SHELL_PID] = procs.Proc(SHELL_PID, 1, "pwsh.exe", "pwsh.exe")
    if output == "its cursor below the prompt":
        kept_worker.screens["%3"] = (["PS C:\\w\\feat> Get-Content -Wait app.log", "started on 8080", ""], 0, 2)
    else:
        kept_worker.screens["%3"] = (["PS C:\\w\\feat> Get-Content -Wait app.log", "C:\\srv>", ""], 7, 1)
        s.panes[0].activity = time.time()

    sessions.close_session(db, "boss")

    assert kept_worker.killed == []


def test_ends_an_idle_terminal_at_daemon_stop_left_by_an_earlier_close(db, kept_worker, monkeypatch):
    """The close left the terminal (a command ran in it then). It is idle by the
    time the daemon stops, whose psmux server would outlive it: the stop ends it."""
    from brindle import debuglog, login_shell_env, spawn, upgrade
    from brindle.daemon import events, lifecycle
    from brindle.pro import warm_token

    monkeypatch.setattr(tmux, "DIALECT", tmux.Psmux())
    [s] = kept_worker.sessions
    s.panes[0].command = "python"
    sessions.close_session(db, "boss")
    assert kept_worker.killed == []
    s.panes[0].command = "zsh"      # the command has ended: the shell is back at its prompt

    def noop(*args, **kwargs):
        return None

    async def no_async(*args, **kwargs):
        return None

    async def serve_fake(*, sockets):
        return None

    for name in ("_app_parent", "_raise_file_limit", "_reset_window_sizes", "_upgrade_sweep", "_end_spares",
                 "_keep_codex_hook", "_retheme_sessions", "cleanup", "start_live_docs", "done_pausing",
                 "tune_gc"):
        monkeypatch.setattr(lifecycle, name, noop)
    for name in ("_recover_after_start", "_watch", "stop_live_docs"):
        monkeypatch.setattr(lifecycle, name, no_async)
    monkeypatch.setattr(lifecycle, "prepare", lambda *args, **kwargs: ([], {"port": None}))
    monkeypatch.setattr(lifecycle, "make_server", lambda activity: SimpleNamespace(serve=serve_fake, started=False))
    monkeypatch.setattr(lifecycle, "signal", SimpleNamespace(signal=noop, SIGTERM=0, SIG_IGN=0))
    monkeypatch.setattr(spawn, "enable", noop)
    monkeypatch.setattr(login_shell_env, "load_in_background", noop)
    monkeypatch.setattr(events, "start_poller", noop)
    monkeypatch.setattr(debuglog, "Uploader", lambda: SimpleNamespace(start=noop))
    monkeypatch.setattr(warm_token, "start", noop)
    monkeypatch.setattr(warm_token, "stop", noop)
    monkeypatch.setattr(upgrade, "on_stale_launch", None)

    lifecycle.serve()

    assert kept_worker.killed == ["brindle_proj_feat"]
