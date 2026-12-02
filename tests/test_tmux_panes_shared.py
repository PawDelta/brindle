from subprocess import CompletedProcess
from types import SimpleNamespace

from brindle import tmux, watch


def test_pane_snapshot_expires_and_a_window_close_invalidates_it(monkeypatch):
    now = 100.0
    reads = 0
    panes = "$1\t%1\t0\t\t"
    server = f"{tmux.current_server()}-cache"
    other = f"{server}-other"

    def read(argv, **kwargs):
        nonlocal reads
        reads += 1
        output = "$2\t%2\t0\t\t" if other in argv else panes
        return CompletedProcess(argv, 0, output, "")

    def close(argv, **kwargs):
        nonlocal panes
        panes = ""
        return CompletedProcess(argv, 0, "", "")

    monkeypatch.setenv("BRINDLE_TMUX_SOCKET", server)
    monkeypatch.setattr(tmux, "time", SimpleNamespace(monotonic=lambda: now))
    monkeypatch.setattr(tmux.shutil, "which", lambda name: name)
    monkeypatch.setattr(tmux.spawn, "read", read)
    monkeypatch.setattr(tmux, "subprocess", SimpleNamespace(run=close))

    assert watch.TmuxLook().take(now) == {"$1": True, "%1": True}
    assert watch.TmuxLook().take(now) == {"$1": True, "%1": True}
    assert reads == 1

    assert tmux.shared_panes(other) == {"$2": True, "%2": True}
    assert tmux.shared_panes(server) == {"$1": True, "%1": True}
    assert reads == 2

    panes = "$1\t%1\t1\t0\t"
    assert tmux.list_panes() == {"$1": False, "%1": False}
    assert reads == 3

    now += 1.1
    assert watch.TmuxLook().take(now) == {"$1": False, "%1": False}
    assert reads == 4

    tmux.kill_window("$1")
    assert watch.TmuxLook().take(now) == {}
    assert watch.TmuxLook().take(now) == {}
    assert reads == 5
