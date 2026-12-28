from subprocess import CompletedProcess
from types import SimpleNamespace

import pytest

from brindle import tmux, watch
from brindle.daemon import routes_read


@pytest.fixture
def pane_server(monkeypatch):
    server = f"{tmux.current_server()}-cache"
    state = SimpleNamespace(now=100.0, reads=0, panes="$1\t%1\t0\t\t\t\t\t",
                            server=server, other=f"{server}-other")

    def read(argv, **kwargs):
        state.reads += 1
        output = "$2\t%2\t0\t\t\t\t\t" if state.other in argv else state.panes
        return CompletedProcess(argv, 0, output, "")

    def close(argv, **kwargs):
        state.panes = ""
        return CompletedProcess(argv, 0, "", "")

    clock = SimpleNamespace(monotonic=lambda: state.now)
    # These answers are tmux's: on Windows the default dialect is psmux (tests/test_mux_windows.py).
    monkeypatch.setattr(tmux, "DIALECT", tmux.Dialect())
    monkeypatch.setenv("BRINDLE_TMUX_SOCKET", server)
    monkeypatch.setattr(tmux, "time", clock)
    monkeypatch.setattr(routes_read, "time", clock)
    monkeypatch.setattr(tmux.shutil, "which", lambda name: name)
    monkeypatch.setattr(tmux.spawn, "read", read)
    monkeypatch.setattr(tmux, "subprocess", SimpleNamespace(run=close))
    return state


def test_pane_snapshot_expires_and_a_window_close_invalidates_it(pane_server):
    assert watch.TmuxLook().take(pane_server.now) == {"$1": True, "%1": True}
    assert watch.TmuxLook().take(pane_server.now) == {"$1": True, "%1": True}
    assert pane_server.reads == 1

    assert tmux.shared_panes(pane_server.other) == {"$2": True, "%2": True}
    assert tmux.shared_panes(pane_server.server) == {"$1": True, "%1": True}
    assert pane_server.reads == 2

    pane_server.panes = "$1\t%1\t1\t0\t\t\t\t"
    assert tmux.list_panes() == {"$1": False, "%1": False}
    assert pane_server.reads == 3

    pane_server.now += 1.1
    assert watch.TmuxLook().take(pane_server.now) == {"$1": False, "%1": False}
    assert pane_server.reads == 4

    tmux.kill_window("$1")
    assert watch.TmuxLook().take(pane_server.now) == {}
    assert watch.TmuxLook().take(pane_server.now) == {}
    assert pane_server.reads == 5


@pytest.mark.variant("sidebar invalidation must bypass a fresh shared pane snapshot after an external change")
def test_sidebar_invalidation_reads_external_pane_changes(pane_server):
    look = watch.TmuxLook()
    assert look.take(pane_server.now)["%1"]

    pane_server.now += 0.5
    pane_server.panes = ""
    look.invalidate()

    assert look.take(pane_server.now) == {}


@pytest.mark.variant("promoting a shared snapshot to the daemon cache must not restart its expiration clock")
def test_daemon_pane_view_expires_from_the_original_read(pane_server, db, monkeypatch):
    monkeypatch.setattr(routes_read, "PANE_VIEW_MAX_AGE", 2.0)
    assert tmux.shared_panes()["%1"]

    pane_server.now += 0.75
    panes, _ = routes_read._shared_panes(db)
    assert panes["%1"]
    assert pane_server.reads == 1

    pane_server.panes = ""
    pane_server.now += 1.5
    panes, _ = routes_read._shared_panes(db)
    assert panes == {}
