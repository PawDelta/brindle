import threading
from types import SimpleNamespace

from brindle import agents, app_install, debuglog, login_shell_env, spawn, tmux, upgrade, workspaces
from brindle.daemon import events, lifecycle
from brindle.pro import warm_token
from brindle.service import sessions
from git_snapshots import fast_host_tools, repo  # noqa: F401
from test_sessions import add


def test_desktop_swap_pauses_while_bundle_is_being_vouched_for(db, repo, monkeypatch):
    workspace = workspaces.adopt_root(db, str(repo))
    add(db, workspace, "open", mode="interactive", status="processing")
    bundle = "/Applications/brindle.app"
    now = [0]
    pending = {bundle}
    timeline = []
    persisted = []
    debug_checks = []

    def close_windows(*args):
        now[0] += 6
        timeline.append(("paused", now[0]))

    def finish_verification(_remaining):
        assert db.get_agent("open").status == "paused"
        assert lifecycle._read_resume()[0]["id"] == "open"
        now[0] = 10
        pending.clear()
        return True

    def persist(*args):
        assert timeline[-1][0] == "removed"
        persisted.append(now[0])

    def debug_enabled():
        debug_checks.append((server.should_exit, tuple(timeline)))
        return True

    def noop(*args, **kwargs):
        pass

    async def no_async(*args, **kwargs):
        pass

    async def serve_fake(*, sockets):
        await server.connection_state.restart_for_update()
        if not server.should_exit:
            # Drive the old watch path once the verifier has finished.
            now[0] = 10
            pending.clear()
            lifecycle._restart_on_update(server, now[0])
        assert server.should_exit
        server.stopping()

    def make_server(activity):
        server.connection_state = activity.state
        return server

    server = SimpleNamespace(serve=serve_fake, should_exit=False, started=True)
    for name in ("_app_parent", "_raise_file_limit", "_reset_window_sizes", "_upgrade_sweep",
                 "_keep_codex_hook", "_retheme_sessions", "start_live_docs", "tune_gc",
                 "_record_window_size"):
        monkeypatch.setattr(lifecycle, name, noop)
    for name in ("_recover_after_start", "_watch", "_report_sweeps", "stop_live_docs"):
        monkeypatch.setattr(lifecycle, name, no_async)
    monkeypatch.setattr(lifecycle, "time", SimpleNamespace(monotonic=lambda: now[0]))
    monkeypatch.setattr(lifecycle, "MACOS", True)
    monkeypatch.setattr(lifecycle, "prepare", lambda *args, **kwargs: ([], {"port": None}))
    monkeypatch.setattr(lifecycle, "make_server", make_server)
    monkeypatch.setattr(lifecycle, "cleanup", lambda info: timeline.append(("removed", now[0])))
    monkeypatch.setattr(lifecycle, "signal", SimpleNamespace(signal=noop, SIGTERM=0, SIG_IGN=0))
    monkeypatch.setattr(spawn, "enable", noop)
    monkeypatch.setattr(login_shell_env, "load_in_background", noop)
    monkeypatch.setattr(events, "start_poller", noop)
    monkeypatch.setattr(debuglog, "Uploader", lambda: SimpleNamespace(start=noop))
    monkeypatch.setattr(debuglog, "enabled", debug_enabled)
    monkeypatch.setattr(debuglog, "record", persist)
    monkeypatch.setattr(warm_token, "start", noop)
    monkeypatch.setattr(warm_token, "stop", noop)
    monkeypatch.setattr(upgrade, "on_stale_launch", None)
    monkeypatch.setattr(app_install, "launcher", noop)
    monkeypatch.setattr(app_install, "own_bundle", lambda: bundle)
    monkeypatch.setattr(app_install, "_vouching", pending)
    monkeypatch.setattr(app_install, "vouch_soon", noop)
    vouch_done = threading.Condition(app_install._lock)
    monkeypatch.setattr(vouch_done, "wait", finish_verification)
    monkeypatch.setattr(app_install, "_vouch_done", vouch_done, raising=False)
    monkeypatch.setattr(agents, "same_server", lambda agent: True)
    monkeypatch.setattr(agents, "close_paused", close_windows)
    monkeypatch.setattr(tmux, "current_server", lambda: "test")
    monkeypatch.setattr(sessions, "cull_detached", noop)

    lifecycle.serve(idle_exit=True)

    assert debug_checks[0] == (False, ())
    assert timeline == [("paused", 6), ("removed", 10)]
    assert persisted and set(persisted) == {10}
