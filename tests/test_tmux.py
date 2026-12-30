"""A tmux server whose working directory was deleted (and made again at the
same path) starts every new window in the dead copy, whatever ``-c`` says
(tmux 3.8), and Claude Code exits at once there. brindle's panes change
directory themselves, so an agent still runs in its worktree on that server;
`brindle doctor` says the server should be restarted."""

import os
import shlex
import shutil
import socket
import subprocess
import sys
from types import SimpleNamespace

import pytest

from brindle import doctor, tmux, updates


def test_dead_pane_exits_are_read_as_tmux_prints_them(monkeypatch):
    """#{pane_dead_status} is only set for a program that exited, and
    #{pane_dead_signal} only for one a signal killed: tmux's sig2name prints
    sys_signame's "term" on macOS, the number where there are no names."""
    out = "\n".join([
        "@1\t%1\t1\t143\t\t\t\t",      # a wrapper shell that exited 128 + SIGTERM
        "@2\t%2\t1\t\tterm\t\t\t",     # the CLI itself, killed: macOS
        "@3\t%3\t1\t\t15\t\t\t",       # the same on Linux
        "@4\t%4\t1\t\tzzz\t\t\t",      # a name Python doesn't know
        "@5\t%5\t0\t\t\tabc\t\t1700000000",      # alive, an agent's, its window's last output
    ]) + "\n"
    monkeypatch.setattr(tmux, "_tmux", lambda *a, **k: SimpleNamespace(returncode=0, stdout=out))
    panes = tmux.list_panes()
    assert panes.exits == {"%1": (143, None), "%2": (None, 15), "%3": (None, 15),
                           "%4": (None, "zzz")}
    assert panes["%5"] and not panes["%1"] and panes.tags == {"%5": {tmux.AGENT_TAG: "abc"}}
    # psmux's window_activity never moves, so it isn't read there (list_panes).
    assert panes.activity == ({} if isinstance(tmux.DIALECT, tmux.Psmux) else {"%5": 1700000000.0})


def test_a_strict_listing_keeps_a_dead_pane_tmux_gives_no_pid_for(monkeypatch):
    """tmux prints an empty #{pane_pid} and path for a dead pane; a live pane
    without a pid, or a row cut short, still means the listing is incomplete."""
    live = "brindle_a\t0\t1\t2\t%1\t11\t0\t3\tzsh\t/w\t"
    dead = "brindle_a\t0\t1\t2\t%2\t\t1\t3\tclaude\t\tclaude"
    out = [f"{live}\n{dead}\n"]
    monkeypatch.setattr(tmux, "_tmux", lambda *a, **k: SimpleNamespace(returncode=0, stdout=out[0], stderr=""))
    monkeypatch.setattr(tmux, "_SESSION_HOMES", {})

    [s] = tmux.session_infos(strict=True)
    assert [(p.id, p.pid, p.dead) for p in s.panes] == [("%1", 11, False), ("%2", 0, True)]

    for broken in (dead.replace("\t\t1\t", "\t\t0\t"), dead.rsplit("\t", 2)[0]):
        out[0] = f"{live}\n{broken}\n"
        with pytest.raises(tmux.TmuxError):
            tmux.session_infos(strict=True)


def test_a_failed_commands_error_names_the_variables_it_set_but_not_their_values(monkeypatch):
    """A variable of a workspace's services can hold a password, and the
    error is logged and shown."""
    monkeypatch.setattr(tmux, "_start", lambda base, args, *a, **k: subprocess.CompletedProcess(args, 1, "", "no"))
    chain = tmux._chain([["new-session", "-d", "-e", "FIRST_KEY=first=secret", "--", "cat"],
                         ["set-environment", "-t", "=s_t", "SECOND_KEY", "-second secret"],
                         ["set-environment", "-g", "THIRD_KEY", "third-secret"]])
    with pytest.raises(tmux.TmuxError) as error:
        tmux._tmux(*chain)
    text = str(error.value)
    assert all(name in text for name in ("FIRST_KEY", "SECOND_KEY", "THIRD_KEY"))
    assert "secret" not in text


PANE_FOLDER = """\
import os, socket, sys
try:
    here = os.getcwd()
except OSError as e:     # a folder deleted under it: say so rather than never answer
    here = repr(e)
socket.create_connection(("127.0.0.1", int(sys.argv[1]))).sendall(here.encode())
"""


def pane_folder(session, start, worktree):
    """The folder a pane brindle opens in ``worktree`` runs in, its session started in
    ``start``, as the pane's own process reads it: sent back on a local socket (psmux
    has no sh or pwd)."""
    tmux.ensure_session(session, str(start), {})
    with socket.create_server(("127.0.0.1", 0)) as server:
        server.settimeout(30)
        tmux.new_window(session, "w", str(worktree),
                        [sys.executable, "-c", PANE_FOLDER, str(server.getsockname()[1])], {})
        conn, _ = server.accept()
        with conn:
            return b"".join(iter(lambda: conn.recv(65536), b"")).decode()


def same_folder(a, b):
    """Whether ``a`` and ``b`` are one folder (Windows: whatever the case, or a short 8.3 name)."""
    return os.path.normcase(os.path.realpath(a)) == os.path.normcase(os.path.realpath(b))


def start_persons_server(here, monkeypatch):
    """The person's tmux server, started from the folder ``here``: a server takes the folder
    of the client that starts it, and brindle's own starts it from the home folder."""
    tmux.kill_server()
    with monkeypatch.context() as m:
        m.chdir(here)
        m.setenv("HOME", str(here))
        m.setenv("USERPROFILE", str(here))
        tmux.ensure_session("persons", str(here), {})


def server_folder():
    """The working folder of the tmux server's own process."""
    pid = tmux.server_pid()
    if os.path.isdir(f"/proc/{pid}"):
        return os.readlink(f"/proc/{pid}/cwd")
    out = subprocess.run(["lsof", "-a", "-p", str(pid), "-d", "cwd", "-Fn"], capture_output=True, text=True).stdout
    return next(line[1:] for line in out.splitlines() if line.startswith("n"))


@pytest.mark.skipif(sys.platform == "win32", reason="psmux runs a server per session, with no pid to ask")
@pytest.mark.variant("regression: the tmux server started in its first caller's worktree; failed on base")
def test_brindles_server_never_starts_in_the_folder_it_was_called_from(tmp_path, monkeypatch):
    """A server stays in the folder it started in: started from a worktree, it kept that
    worktree in use, and every unforced removal of it (a Release, a Stop) was refused."""
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    tmux.ensure_session("brindle_earlier", str(tmp_path), {})   # the suite's own keeper session comes up first
    tmux.kill_server()
    monkeypatch.chdir(worktree)
    tmux.ensure_session("brindle_first", str(worktree), {})     # brindle's call starts the server
    assert not same_folder(server_folder(), worktree)


@pytest.mark.variant("every platform, psmux too: the POSIX test below reaches the same lines")
def test_a_pane_runs_in_its_worktree_not_where_the_server_started(tmp_path, monkeypatch):
    started, worktree = tmp_path / "started-here", tmp_path / "worktree"
    started.mkdir()
    worktree.mkdir()
    start_persons_server(started, monkeypatch)
    # psmux runs a server per session: the pane's own session starts elsewhere too.
    assert same_folder(pane_folder("brindle_elsewhere", started, worktree), worktree)


@pytest.mark.skipif(sys.platform == "win32", reason="Windows refuses to remove a folder a live process "
                    "sits in, so a server's start folder can't be deleted under it there")
def test_a_pane_runs_in_its_worktree_on_a_server_whose_directory_was_deleted(tmp_path, monkeypatch):
    doomed, worktree = tmp_path / "started-here", tmp_path / "worktree"
    doomed.mkdir()
    worktree.mkdir()
    # The person's server, started from a directory that is then replaced.
    start_persons_server(doomed, monkeypatch)
    shutil.rmtree(doomed)
    doomed.mkdir()

    assert same_folder(pane_folder("brindle_dead_cwd", tmp_path, worktree), worktree)
    assert tmux.has_session("persons")
    [check] = doctor.tmux_cwd_checks()
    assert check.level == doctor.WARN


@pytest.mark.variant("other tests run this session setup; only this one asks how many lines a pane keeps")
def test_an_agents_window_keeps_the_long_history(tmp_path):
    """The Windows app's view scrolls all of a pane's history: 2,000 lines was tmux's default."""
    tmux.ensure_session("brindle_history", str(tmp_path), {})
    pane = tmux.new_window("brindle_history", "w", str(tmp_path), ["cat"], {})
    limit = tmux._tmux("display-message", "-p", "-t", pane, "#{history_limit}").stdout.strip()
    assert int(limit) >= 50_000


NO_WINDOW_STYLES = pytest.mark.skipif(
    sys.platform == "win32", reason="psmux is sent no window styles (tmux.Psmux.STYLES): there is no "
    "pane background to set or re-theme")


@NO_WINDOW_STYLES
@pytest.mark.variant("regression: light mode black-on-black came from a fixed window-style bg; failed on base")
def test_theme_leaves_the_pane_background_to_the_terminal(tmp_path):
    """A fixed pane bg painted over the app's light palette: black text on black."""
    tmux.ensure_session("brindle_theme_bg", str(tmp_path), {})
    # a session styled by an older brindle keeps the old fixed colour until re-themed
    tmux._tmux("set-option", "-w", "-t", "brindle_theme_bg:", "window-style", "bg=#0d0d0f")
    tmux.apply_theme("brindle_theme_bg")
    for opt in ("window-style", "window-active-style"):
        out = tmux._tmux("show-options", "-wv", "-t", "brindle_theme_bg:", opt).stdout.strip()
        assert out in {"fg=terminal,bg=terminal", "bg=default"}


@pytest.mark.variant("pins both palette paths whatever tmux CI has: the real-tmux test only reaches one")
@pytest.mark.parametrize("reject_terminal_style", [False, True])
def test_theme_uses_client_palette_with_fallback_for_older_tmux(monkeypatch, reject_terminal_style):
    options = {("@1", "window-style"): "bg=black", ("@1", "window-active-style"): "bg=black"}

    def run_commands(*args, **kwargs):
        if args[0] == "list-windows":
            return SimpleNamespace(returncode=0, stdout="@1\n")
        commands = [[]]
        for arg in args:
            if arg == ";":
                commands.append([])
            else:
                commands[-1].append(arg)
        for command in commands:
            if command[:3] != ["set-option", "-w", "-t"]:
                continue
            _, _, _, target, name, value = command
            if reject_terminal_style and value == "fg=terminal,bg=terminal":
                return SimpleNamespace(returncode=1)
            options[target, name] = value
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(tmux, "_tmux", run_commands)
    monkeypatch.setattr(updates, "notice", lambda **kwargs: None)
    tmux.apply_theme("agents")

    styles = {"window-style", "window-active-style"}
    assert {options["@1", name] for name in styles} == {
        "bg=default" if reject_terminal_style else "fg=terminal,bg=terminal"
    }
    assert ("@1", "pane-border-style") in options


@NO_WINDOW_STYLES
def test_daemon_start_rethemes_running_brindle_sessions_only(tmp_path, monkeypatch):
    """An update leaves running panes with the old dark window-style: the
    daemon's start (serve) re-themes brindle's sessions, not the person's own."""
    import asyncio
    import threading

    from brindle import debuglog, login_shell_env, upgrade
    from brindle.daemon import app as daemon_app, events, lifecycle

    old = "bg=#0d0d0f"
    for name in ("brindle_retheme", "persons_plain"):
        tmux.ensure_session(name, str(tmp_path), {})
        tmux._tmux("set-option", "-w", "-t", f"{name}:", "window-style", old)

    swept = threading.Event()
    real_sweep = getattr(lifecycle, "_retheme_sessions", lambda: None)

    def sweep():
        real_sweep()
        swept.set()

    class Server:
        started = False

        async def serve(self, sockets=None):
            await asyncio.to_thread(swept.wait, 5)     # startup maintenance finished (or never ran)

    async def idle(*a, **k):
        return None

    # serve() with everything but the startup sweeps stubbed out
    monkeypatch.setattr(lifecycle, "_retheme_sessions", sweep, raising=False)
    for fn in ("_raise_file_limit", "_reset_window_sizes", "_upgrade_sweep", "_keep_codex_hook",
               "done_pausing", "cleanup", "tune_gc"):
        monkeypatch.setattr(lifecycle, fn, lambda *a, **k: None)
    monkeypatch.setattr(lifecycle, "_app_parent", lambda: None)
    monkeypatch.setattr(lifecycle, "prepare", lambda *a, **k: ([], {"port": 0}))
    monkeypatch.setattr(lifecycle, "_watch", idle)
    monkeypatch.setattr(lifecycle, "start_live_docs", lambda state: None)
    monkeypatch.setattr(lifecycle, "stop_live_docs", idle)
    monkeypatch.setattr(lifecycle, "make_server", lambda app: Server())
    monkeypatch.setattr(lifecycle, "Activity", lambda app: SimpleNamespace(state=SimpleNamespace()))
    monkeypatch.setattr(lifecycle.signal, "signal", lambda *a: None)
    monkeypatch.setattr(lifecycle.spawn, "enable", lambda: None)
    monkeypatch.setattr(login_shell_env, "load_in_background", lambda: None)
    monkeypatch.setattr(events, "start_poller", lambda: None)
    monkeypatch.setattr(daemon_app, "build_app", lambda *a, **k: None)
    monkeypatch.setattr(debuglog, "Uploader", lambda: SimpleNamespace(start=lambda: None))
    # serve() installs the daemon's stale-install hook; restore it so later launches in this
    # worker aren't refused as "brindle was updated".
    monkeypatch.setattr(upgrade, "on_stale_launch", upgrade.on_stale_launch)
    lifecycle.serve()

    def style(name):
        return tmux._tmux("show-options", "-wv", "-t", f"{name}:", "window-style").stdout.strip()

    assert style("brindle_retheme") in {"fg=terminal,bg=terminal", "bg=default"}
    assert style("persons_plain") == old


def test_sidebar_stays_pinned_on_a_tmux_without_window_resized(monkeypatch):
    """tmux 3.2 (Ubuntu 22.04's) has no window-resized hook and rejects it, so
    the sidebar grew with every window resize. There the pin goes on
    window-layout-changed, and follows the sidebar to another window."""
    hooks: dict[tuple[str, str], str] = {}      # (window, hook) -> its command, as tmux 3.2 keeps them
    window = ["@1"]                             # where the sidebar pane %9 is

    def tmux_3_2(*args, **kwargs):
        if "window-resized" in args:
            return SimpleNamespace(returncode=1, stdout="", stderr="invalid option: window-resized")
        if args[0] == "join-pane":
            window[0] = args[-1]
        elif args[0] == "set-hook" and "-u" in args:
            hooks.pop((args[3], args[-1]), None)
        elif args[0] == "set-hook":
            hooks[(args[3], args[4])] = args[5]
        out = {"split-window": "%9\n", "display-message": window[0]}.get(args[0], "")
        return SimpleNamespace(returncode=0, stdout=out, stderr="")

    monkeypatch.setattr(tmux, "DIALECT", tmux.Dialect())
    monkeypatch.setattr(tmux, "_tmux", tmux_3_2)
    assert tmux.split_left("@1", "/", ["cat"], {}) == "%9"
    [(pinned, command)] = hooks.items()
    assert pinned == ("@1", "window-layout-changed") and "resize-pane -t %9 -x 30" in command
    # Zooming changes the layout too, and resize-pane would undo the zoom that hides the sidebar.
    assert "window_zoomed_flag" in command
    tmux.move_pane("%9", "@2")
    assert hooks == {("@2", "window-layout-changed"): command}


@pytest.mark.variant("real incident 2026-11-12: the hook script's shell behaviour, which Python coverage can't see")
def test_sidebar_hook_stays_silent_when_its_respawn_fails(tmp_path, monkeypatch):
    """A failed restart (the pane already gone) once exited 1, and tmux showed
    "'...' returned 1" over whatever pane the person was looking at."""
    from conftest import sh

    fake = tmp_path / "tmux"
    fake.write_text('#!/bin/sh\ncase "$*" in *respawn-pane*) echo "no pane" >&2; exit 1;; esac\n')
    fake.chmod(0o755)
    monkeypatch.setenv("BRINDLE_TMUX_BIN", str(fake))
    log = tmp_path / "sidebar.log"
    script = tmux.sidebar_respawn_script("%8", str(tmp_path), {}, log)
    assert sh(f"/bin/sh -c {shlex.quote(script)} brindle-sidebar 143", tmp_path) == ""
    assert "no pane" in log.read_text() and "restarting it failed" in log.read_text()


TMUX_WINDOW_TITLES = pytest.mark.skipif(
    sys.platform == "win32", reason="psmux windows aren't retitled by design (it can't check pane ownership in "
    "the same command); test_window_title_is_left_alone_on_psmux covers that path")


@TMUX_WINDOW_TITLES
@pytest.mark.variant("launch tests run these lines but none reads the window name back; only this asserts the title")
def test_window_title_follows_the_session_name_and_its_rename(tmp_path, db, repo, monkeypatch):
    """The chat window reads `<id> · <name>` like its sidebar row; renaming or clearing retitles it."""
    from brindle import autopilot, sessions, workspaces
    from brindle.db import Agent

    tmux.ensure_session("brindle_title", str(tmp_path), {})
    pane = tmux.new_window("brindle_title", "supervisor-sess", str(tmp_path), ["cat"], {},
                           tag=(tmux.AGENT_TAG, "sess1234"))
    ws = workspaces.adopt_root(db, str(repo))
    db.add_agent(Agent("sess1234", ws.id, "supervisor", "claude", None, "interactive", "idle", pane, None, 1))
    # A paused session whose stored pane id tmux has since handed to this one.
    db.add_agent(Agent("old98765", ws.id, "supervisor", "claude", None, "interactive", "paused", pane, None, 0))
    server = tmux.current_server()
    assert server   # the suite's private server
    for ident in ("sess1234", "old98765"):
        db.update_agent(ident, tmux_server=server)

    def title():
        return tmux._tmux("display-message", "-p", "-t", pane, "#{window_name}").stdout.strip()

    sessions.rename(db, "sess1234", "Mine")
    sessions.rename(db, "old98765", "Not mine")
    assert title() == "sess · Mine"
    # Called from a process on another tmux server: the session's own server is still the one retitled.
    monkeypatch.setenv("BRINDLE_TMUX_SOCKET", f"{server}-elsewhere")
    sessions.rename(db, "sess1234", "Fix;")
    monkeypatch.setenv("BRINDLE_TMUX_SOCKET", server)
    assert title() == "sess · Fix;"
    # A name is text: tmux format syntax in it isn't expanded (nor would a #(...) job run).
    sessions.rename(db, "sess1234", "#{pane_id} x")
    assert title() == "sess · #{pane_id} x"

    sessions.rename(db, "sess1234", "Early name")
    sessions.rename(db, "sess1234", "")   # cleared before any goal: the sidebar's fallback, not the stale name
    assert title() == "sess · Supervisor"
    autopilot.set_goal(db, "sess1234", "Build the settings page", [("Do it", None, None)], summary="Settings page")
    assert title() == "sess · Settings page"
    # Another set_goal titled the window between this one's read and its write of the same summary.
    tmux.set_window_title(pane, "sess1234", "sess · Other goal")
    autopilot.set_goal(db, "sess1234", "Build the settings page", [("Do it", None, None)], summary="Settings page")
    assert title() == "sess · Settings page"
    sessions.rename(db, "sess1234", "Account tools")
    assert title() == "sess · Account tools"
    autopilot.set_goal(db, "sess1234", "Build sign-in", [("Do it", None, None)], summary="Sign-in", replace=True)
    assert title() == "sess · Account tools"
    sessions.rename(db, "sess1234", "")
    assert title() == "sess · Sign-in"

    # Renames keep committing while a goal change writes its older title: the newest name still wins.
    real = tmux.set_window_title
    burst = ["Renamed meanwhile", "First rename", "Second rename", "Third rename"]   # popped from the end

    def rename_lands_meanwhile(*args, **kwargs):
        if burst:
            db.update_agent("sess1234", name=burst.pop())
        return real(*args, **kwargs)

    monkeypatch.setattr(tmux, "set_window_title", rename_lands_meanwhile)
    autopilot.set_goal(db, "sess1234", "Build sign-up", [("Do it", None, None)], summary="Sign-up", replace=True)
    assert title() == "sess · Renamed meanwhile"

    # The pane passes the ownership look-up, then another session takes it over before the write.
    def taken_over_meanwhile(*args, **kwargs):
        tmux.set_pane_tag(pane, tmux.AGENT_TAG, "new55555")
        return real(*args, **kwargs)

    monkeypatch.setattr(tmux, "set_window_title", taken_over_meanwhile)
    sessions.rename(db, "sess1234", "Too late")
    assert title() == "sess · Renamed meanwhile"


def test_window_title_is_left_alone_on_psmux(monkeypatch):
    """psmux can't check pane ownership in the same command, so a reused pane id must not be retitled."""
    sent = []
    monkeypatch.setattr(tmux, "DIALECT", tmux.Psmux())
    monkeypatch.setattr(tmux, "_tmux", lambda *args, **kwargs: sent.append(args))
    assert not tmux.set_window_title("%1", "sess1234", "sess · Name") and sent == []


@TMUX_WINDOW_TITLES
@pytest.mark.variant("the daemon start tests run this route but none reads the window title; failed before the fix")
def test_window_title_takes_the_name_the_app_saves_after_launch(tmp_path, db, repo, monkeypatch):
    """The app saves a new session's name after its launch thread may already have titled the window."""
    from brindle import sessions, workspaces
    from brindle.daemon import routes_actions
    from brindle.db import Agent
    from brindle.service import sessions as svc

    tmux.ensure_session("brindle_app_title", str(tmp_path), {})
    pane = tmux.new_window("brindle_app_title", "supervisor-sess", str(tmp_path), ["cat"], {},
                           tag=(tmux.AGENT_TAG, "sess1234"))
    ws = workspaces.adopt_root(db, str(repo))
    db.add_agent(Agent("sess1234", ws.id, "supervisor", "claude", None, "interactive", "idle", pane, None, 1))
    db.update_agent("sess1234", tmux_server=tmux.current_server())
    sessions.refresh_window_title(db, "sess1234")   # the launch thread, before the name is saved
    monkeypatch.setattr(routes_actions.git, "missing_user_identity", lambda path: [])
    monkeypatch.setattr(svc, "supervisor_provider", lambda repo_root, provider: "claude")
    monkeypatch.setattr(routes_actions, "session_blockers", lambda db_, repo_, provider: None)
    monkeypatch.setattr(svc, "start", lambda db_, repo_, **k: svc.Started(db_.get_agent("sess1234"), ws, False))

    routes_actions.start_session(db, {}, {"repo": str(repo), "name": "Cache work"})
    window = tmux._tmux("display-message", "-p", "-t", pane, "#{window_name}").stdout.strip()
    assert window == "sess · Cache work"
