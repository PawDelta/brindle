import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time

import pytest
from starlette.testclient import TestClient

from brindle import tmux
from brindle.daemon import pty_view as pv
from brindle.daemon.app import build_app
from brindle.db import Agent, Workspace

TOKEN = "t" * 43
WATCHDOG_SECONDS = 60.0
# list-panes rows (LAYOUT_FORMAT): sidebar, left, right, top, bottom, width, height, zoomed, active, cursor_x
def _openpty() -> tuple[int, int]:  # posix-only: only tests skipped on Windows call it
    """A person's terminal. Windows has no pty, so the module is imported here, not at its top."""
    import pty

    return pty.openpty()


LEFT = "s\t0\t19\t0\t23\t80\t24\t0\t0\t0\n\t21\t79\t0\t23\t80\t24\t0\t1\t50"
RIGHT = "\t0\t58\t0\t23\t80\t24\t0\t1\t0\ns\t60\t79\t0\t23\t80\t24\t0\t0\t0"


@pytest.mark.parametrize("call,args,want", [
    (pv.server_args, ("a;kill-server",), pv.ViewError),
    (pv.valid_target, ("-t",), False),
    (pv.check_version, ("tmux 3.1c", "x"), pv.ViewError),
    (pv.crop_of, (LEFT, 40, (60, 10)), pv.Crop(21, 20, None)),    # panned: the cursor kept in view
    (pv.sync_open_after, (False, b"\x1b[?20", b"26h"), True),     # a marker split between reads
])
def test_pure_parts(call, args, want):
    if want is pv.ViewError:
        with pytest.raises(pv.ViewError):
            call(*args)
    else:
        assert call(*args) == want


@pytest.mark.parametrize("server,admitted", [
    ("agent-srv", True),
    pytest.param("someone-else", False, marks=pytest.mark.variant("foreign server with valid name")),
    pytest.param(None, False, marks=pytest.mark.variant("no server must not mean the default one")),
])
def test_only_brindles_own_servers_are_shown(db, server, admitted):
    db.add_workspace(Workspace("ws", "/r", "root", "main", "main", None, "/r", None, "brindle-root", 1.0))
    db.add_agent(Agent("w1", "ws", "developer", "claude", None, "assign", "idle", "%1", None, 1.0,
                       tmux_server="agent-srv"))
    if admitted:
        assert pv.admit(server) == pv.server_args(server)
    else:
        with pytest.raises(pv.ViewError):
            pv.admit(server)


def test_a_view_that_cant_open_says_why_and_closes(db):
    ask = {"server": "someone-else", "target": "s:@1", "cols": 80, "rows": 24}
    with TestClient(build_app(TOKEN)) as client, client.websocket_connect("/v1/pty_view") as ws:
        ws.send_text(TOKEN)
        ws.send_json(ask)
        assert list(ws.receive_json()) == ["error"]
        assert ws.receive()["type"] == "websocket.close"


@pytest.mark.variant("the real-tmux test passes whenever something else sizes the window after the switch: this is the ordering it left to chance (a Linux CI flake)")
@pytest.mark.skipif(not shutil.which("tmux"), reason="needs tmux")
@pytest.mark.skipif(sys.platform == "win32", reason="a pty and SIGWINCH for a real tmux client: Windows has neither (and no pty_view)")
def test_taking_the_window_holds_when_the_terminal_speaks_right_after_the_switch(db, monkeypatch):
    # The window is sized to tmux's latest client, and any message from a client (a resize, a
    # key) makes it latest. The person's terminal sending one right after take()'s switch (the
    # interleaving behind a Linux CI flake) took the window back, and nothing took it again:
    # take() ends by making the view's client speak, so it is latest last. No websocket or
    # crop looks here: nothing else sizes the window.
    def switch_then_terminal_speaks(server, *args, **kw):
        out = real(server, *args, **kw)
        if args[:1] == ("switch-client",):
            os.kill(other.pid, signal.SIGWINCH)     # its client tells tmux its size
            _wait(window, lambda: _size(window) == "100x29")
        return out

    real = pv._tmux
    monkeypatch.setattr(pv, "_tmux", switch_then_terminal_speaks)

    tmux._tmux("new-session", "-d", "-s", "agent", "-x", "80", "-y", "24", "cat")
    window = tmux._tmux("display-message", "-p", "-t", "=agent:", "#{window_id}").stdout.strip()
    view = pv.PtyView.open(tmux.current_server(), window, 60, 20)
    view.start_reading(lambda data: None)       # drained, as the route does
    master, slave = _openpty()
    pv._set_size(slave, (100, 30), pv.Crop())
    env = {k: v for k, v in os.environ.items() if k != "TMUX"} | {"TERM": "xterm-256color"}
    other = None
    try:
        _wait(window, lambda: _size(window) == "60x20")
        other = subprocess.Popen([*tmux._argv(tmux.current_server()), "attach", "-t", "=agent"],
                                 stdin=slave, stdout=slave, stderr=slave, env=env, start_new_session=True)
        os.write(master, b"typed-in-the-terminal")
        _wait(window, lambda: _size(window) == "100x29" and "typed-in-the-terminal" in _pane(window))
        view.take()
        _wait(window, lambda: _size(window) == "60x20")
    finally:
        if other is not None:
            other.kill()
            other.wait()
        view.close()
        os.close(master)
        os.close(slave)


def _wait(window: str, done) -> None:
    end = time.monotonic() + 10.0    # a deadline, not a poll count: a window that never resizes fails here
    while not done():
        assert time.monotonic() < end, (_size(window), _pane(window))


def _size(window: str) -> str:
    return tmux._tmux("display-message", "-p", "-t", window, "#{window_width}x#{window_height}").stdout.strip()


def _pane(window: str) -> str:
    return tmux._tmux("capture-pane", "-p", "-J", "-t", window).stdout     # -J: a wrapped line reads whole


def _views() -> list[str]:
    names = tmux._tmux("list-sessions", "-F", "#{session_name}").stdout.split()
    return [n for n in names if n.startswith(pv.VIEW_PREFIX)]


def _until(ws, done) -> bytes:
    """The view's bytes, frame by frame, until ``done(bytes so far)``: each
    change the test waits on is redrawn, so it comes with a frame."""
    seen = b""
    while not done(seen):
        frame = ws.receive()
        assert frame["type"] == "websocket.send" and "exit" not in (frame.get("text") or ""), frame
        seen += frame.get("bytes") or b""
    return seen


@pytest.mark.skipif(sys.platform == "win32", reason="the tmux client is found by a Unix socket's peer; Windows has "
                    "no AF_UNIX socket here and psmux's view (ControlView) needs no client binary")
@pytest.mark.parametrize("matches", [True, False])
def test_an_older_servers_client_is_the_executable_listening_on_its_socket(tmp_path, monkeypatch, matches):
    # The "server" is this test's own socket, so the kernel names this Python as its
    # peer: its executable is picked only if it says it is the server's version.
    monkeypatch.chdir(tmp_path)     # a short socket path (macOS caps them at 104 bytes)
    # Whether this host's Python sits in a folder only root or this user can write to
    # varies (a CI runner's toolcache may be group-writable); this test is about the peer lookup.
    monkeypatch.setattr(pv, "_trusted_exe", lambda exe: True)
    listening = socket.socket(socket.AF_UNIX)
    listening.bind("server")
    listening.listen()
    theirs = pv.client_version(sys.executable) if matches else "tmux 9.9"
    with listening:
        if matches:
            picked = pv.client_for("tmux", "tmux 3.8", pv.Path("server"), theirs)
            # This process's own executable (a framework Python runs Python.app's, not sys.executable).
            assert pv.Path(picked).resolve() == pv._exe_of(os.getpid()).resolve()
        else:
            with pytest.raises(pv.ViewError):
                pv.client_for("tmux", "tmux 3.8", pv.Path("server"), theirs)


@pytest.mark.skipif(not shutil.which("tmux"), reason="needs tmux")
@pytest.mark.skipif(sys.platform == "win32", reason="psmux's view is a control client on the agent's own session "
                    "(ControlView): no view session is made to be left behind")
def test_a_view_that_fails_once_its_session_is_made_leaves_no_session(db, monkeypatch):
    tmux._tmux("new-session", "-d", "-s", "agent", "cat")
    real = pv._tmux

    def prepared_then_hung(server, *args, **kw):
        out = real(server, *args, **kw)
        if "new-session" in args:   # the view session made, then tmux took too long to answer
            raise pv.ViewError("couldn't run tmux: timed out")
        return out

    monkeypatch.setattr(pv, "_tmux", prepared_then_hung)
    with pytest.raises(pv.ViewError):
        pv.PtyView.open(tmux.current_server(), "=agent:", 80, 24)
    assert _views() == []


@pytest.mark.skipif(not shutil.which("tmux"), reason="needs tmux")
@pytest.mark.skipif(sys.platform == "win32", reason="a pty for a real tmux client: Windows has no pty (and no pty_view)")
def test_a_view_shows_the_pane_types_into_it_and_goes_when_closed(db, monkeypatch):
    tmux._tmux("new-session", "-d", "-s", "agent", "-x", "80", "-y", "24", "cat")
    window = tmux._tmux("display-message", "-p", "-t", "=agent:", "#{window_id}").stdout.strip()
    tmux._tmux("set-hook", "-g", "session-closed", "wait-for -S view-closed")
    # A person's own terminal on the agent's session, 100x30.
    master, slave = _openpty()
    pv._set_size(slave, (100, 30), pv.Crop())
    env = {k: v for k, v in os.environ.items() if k != "TMUX"} | {"TERM": "xterm-256color"}
    other = None
    try:
        with TestClient(build_app(TOKEN)) as client:
            with client.websocket_connect("/v1/pty_view") as ws:
                ws.send_text(TOKEN)
                ws.send_json({"server": tmux.current_server(), "target": window, "cols": 60, "rows": 20})
                assert ws.receive_json() == {"crop": {"cols": 0, "left": 0, "width": None}}
                [view] = _views()
                # A view that stops drawing fails the test (its exit comes down) instead of hanging it.
                watchdog = threading.Timer(WATCHDOG_SECONDS, tmux._tmux, ("kill-session", "-t", f"={view}"))
                watchdog.start()
                try:
                    # Type only once tmux has drawn: before it has set the pty up, the kernel echoes
                    # what is typed (which looks drawn) and tmux then discards it.
                    _until(ws, lambda seen: bool(seen))
                    ws.send_json({"type": "input", "data": "typed-in-the-view\r"})
                    _until(ws, lambda seen: b"typed-in-the-view" in seen)
                    # A pane scrolled back (copy mode) swallows a bracketed paste whole unless it is left first.
                    tmux._tmux("copy-mode", "-t", window)
                    ws.send_json({"type": "input", "data": "\x1b[200~pasted-scrolled-back\x1b[201~"})
                    # From here the pane is asked directly: the view redraws what it likes, in pieces.
                    _wait(window, lambda: "pasted-scrolled-back" in _pane(window))
                    # A write failing part way: the app hears what was lost (never what it was), and what's next goes.
                    real_write = os.write

                    def fails_part_way(fd, data):
                        if not data.endswith(b"-the-way"):
                            return real_write(fd, data)
                        if data.startswith(b"lost"):
                            return real_write(fd, data[:5])
                        raise OSError("Input/output error")

                    with monkeypatch.context() as patched:
                        patched.setattr(pv.os, "write", fails_part_way)
                        ws.send_json({"type": "input", "data": "lost-on-the-way"})
                        said = ""
                        while "input_lost" not in said:
                            said = ws.receive().get("text") or ""
                    assert json.loads(said) == {"input_lost": {"bytes": 10, "reason": "Input/output error"}}
                    ws.send_json({"type": "input", "data": "typed-after-the-loss"})
                    _wait(window, lambda: "typed-after-the-loss" in _pane(window))

                    # The person's terminal typed in takes the window; the view focused takes it back.
                    other = subprocess.Popen([*tmux._argv(tmux.current_server()), "attach", "-t", "=agent"],
                                             stdin=slave, stdout=slave, stderr=slave, env=env,
                                             start_new_session=True)
                    # tmux can discard what is typed before its client has set the terminal up, so type once
                    # it has attached (the window takes its size, less a status line). The keystrokes
                    # must reach the pane before the focus, or one handled after it takes the window back.
                    _wait(window, lambda: _size(window) == "100x29")
                    os.write(master, b"typed-in-the-terminal")
                    _wait(window, lambda: "typed-in-the-terminal" in _pane(window))
                    ws.send_json({"type": "focus"})
                    _wait(window, lambda: _size(window) == "60x20")
                    ws.send_json({"type": "resize", "cols": 70, "rows": 22})
                    _wait(window, lambda: _size(window) == "70x22")
                finally:
                    watchdog.cancel()
            tmux._tmux("wait-for", "view-closed")
    finally:
        if other is not None:
            other.kill()
            other.wait()
        os.close(master)
        os.close(slave)
    assert _views() == []
    assert tmux._tmux("display-message", "-p", "-t", window, "#{window_id}").stdout.strip() == window
