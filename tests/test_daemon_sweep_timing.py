import asyncio
import threading
from types import SimpleNamespace

from starlette.testclient import TestClient

from brindle import debuglog, login_shell_env, spawn, sweep_timing, upgrade
from brindle.daemon import events, lifecycle, session_review
from brindle.daemon.app import build_app
from brindle.db import DB
from brindle.pro import live_docs, warm_token


class Clock:
    wall = cpu = process_cpu = 0

    def advance(self, *, wall=0, cpu=0, process_cpu=0):
        self.wall += wall * 1_000_000
        self.cpu += cpu * 1_000_000
        self.process_cpu += process_cpu * 1_000_000

    def timings(self):
        return sweep_timing.SweepTimings(wall=lambda: self.wall, cpu=lambda: self.cpu,
                                        process_cpu=lambda: self.process_cpu)


def test_daemon_sweeps_log_slow_runs_and_rank_recent_cpu(monkeypatch, caplog):
    clock = Clock()
    timings = clock.timings()
    monkeypatch.setattr(sweep_timing, "_timings", timings)

    def snapshot():
        sweep_timing._audit("subprocess.Popen", ())
        clock.advance(wall=350, cpu=300, process_cpu=340)

    def readiness():
        sweep_timing.run("process_table", snapshot)
        clock.advance(wall=650, cpu=20, process_cpu=900)

    sweep_timing.run("readiness", readiness)
    assert len(caplog.messages) == 1
    assert "process_table cpu_ms=300.0" in caplog.messages[0]

    clock.advance(wall=60_000)
    sweep_timing.run("readiness", clock.advance, wall=30, cpu=10, process_cpu=15)
    sweep_timing.report()
    assert len(caplog.messages) == 2
    summary = caplog.messages[1]
    assert "process_table cpu_ms=300.0" in summary
    assert "readiness cpu_ms=30.0" in summary
    assert summary.index("process_table") < summary.index("readiness")
    assert timings.snapshot()["process_table"] == {
        "runs": 1, "cpu_ms": 300, "process_cpu_ms": 340, "wall_ms": 350, "subprocesses": 1,
    }
    assert timings.snapshot()["readiness"] == {
        "runs": 2, "cpu_ms": 30, "process_cpu_ms": 1255, "wall_ms": 1030, "subprocesses": 0,
    }

    clock.advance(wall=300_000)
    assert timings.snapshot() == {}


def test_watch_records_readiness_on_its_worker_and_meta_exposes_it(monkeypatch):
    clock = Clock()
    monkeypatch.setattr(sweep_timing, "_timings", clock.timings())

    def readiness(self):
        sweep_timing._audit("subprocess.Popen", ())
        clock.advance(wall=400, cpu=200, process_cpu=220)

    async def tick(_seconds):
        pass

    monkeypatch.setattr(session_review.ReadinessWatch, "sweep_safely", readiness)
    monkeypatch.setattr(lifecycle, "_purge_typed_words", lambda: None)
    monkeypatch.setattr(lifecycle, "_sync_shared_docs", lambda: None)
    monkeypatch.setattr(lifecycle, "_send_share_invites", lambda: None)
    monkeypatch.setattr(upgrade.InstallWatch, "changed", lambda self: True)
    server = SimpleNamespace(should_exit=False)
    app = build_app("token")
    asyncio.run(lifecycle._watch(server, lifecycle.Activity(app), False, wait=tick, clock=lambda: 0))

    with TestClient(app) as client:
        response = client.get("/v1/meta", headers={"Authorization": "Bearer token"})
    assert response.status_code == 200
    assert response.json()["sweep_timings"]["readiness"] == {
        "runs": 1, "cpu_ms": 200, "process_cpu_ms": 220, "wall_ms": 400, "subprocesses": 1,
    }


def test_daemon_reports_completed_work_while_readiness_is_pending(monkeypatch, caplog):
    clock = Clock()
    monkeypatch.setattr(sweep_timing, "_timings", clock.timings())
    ready_entered = asyncio.Event()
    report_due = asyncio.Event()
    release_readiness = threading.Event()
    loop = None

    def readiness(self):
        loop.call_soon_threadsafe(ready_entered.set)
        release_readiness.wait()

    async def serve_fake(*, sockets):
        nonlocal loop
        loop = asyncio.get_running_loop()
        try:
            await ready_entered.wait()
            await asyncio.to_thread(sweep_timing.run, "event_git_status", clock.advance, cpu=45)
            clock.advance(wall=60_000)
            report_due.set()
            # The reporter can run before this callback without releasing readiness.
            processed = loop.create_future()
            loop.call_soon(processed.set_result, None)
            await processed
            assert any("event_git_status cpu_ms=45.0" in message for message in caplog.messages)
        finally:
            release_readiness.set()

    async def report_wait(_seconds):
        await report_due.wait()
        report_due.clear()

    async def no_async(*args, **kwargs):
        pass

    def noop(*args, **kwargs):
        pass

    watch = lifecycle._watch

    async def start_watch(server, activity, idle_exit, *, parent):
        await watch(server, activity, idle_exit, parent=parent, wait=no_async)

    for name in ("_app_parent", "_raise_file_limit", "_reset_window_sizes", "_upgrade_sweep",
                 "_keep_codex_hook", "_retheme_sessions", "cleanup", "start_live_docs", "done_pausing",
                 "tune_gc"):
        monkeypatch.setattr(lifecycle, name, noop)
    monkeypatch.setattr(lifecycle, "_recover_after_start", no_async)
    monkeypatch.setattr(lifecycle, "stop_live_docs", no_async)
    monkeypatch.setattr(lifecycle, "_watch", start_watch)
    monkeypatch.setattr(lifecycle, "_elapse", report_wait)
    monkeypatch.setattr(lifecycle, "prepare", lambda *args, **kwargs: ([], {"port": None}))
    server = SimpleNamespace(serve=serve_fake, should_exit=False)
    monkeypatch.setattr(lifecycle, "make_server", lambda activity: server)
    monkeypatch.setattr(lifecycle, "signal", SimpleNamespace(signal=noop, SIGTERM=0, SIG_IGN=0))
    monkeypatch.setattr(spawn, "enable", noop)
    monkeypatch.setattr(login_shell_env, "load_in_background", noop)
    monkeypatch.setattr(events, "start_poller", noop)
    monkeypatch.setattr(debuglog, "Uploader", lambda: SimpleNamespace(start=noop))
    monkeypatch.setattr(warm_token, "start", noop)
    monkeypatch.setattr(warm_token, "stop", noop)
    monkeypatch.setattr(upgrade, "on_stale_launch", None)
    monkeypatch.setattr(session_review.ReadinessWatch, "sweep_safely", readiness)

    lifecycle.serve()


def test_live_doc_reconnect_times_failed_joins_and_outbox_checks(monkeypatch, db):
    clock = Clock()
    monkeypatch.setattr(sweep_timing, "_timings", clock.timings())
    checked = []
    read_outbox = live_docs.unsent
    join_numbers = live_docs._join_numbers

    def unsent(connection, doc_id):
        assert not read_outbox(connection, doc_id)
        clock.advance(wall=20, cpu=15, process_cpu=17)
        checked.append(doc_id)
        return len(checked) == 1

    def timed_join_numbers(*args):
        clock.advance(wall=10, cpu=5, process_cpu=7)
        return join_numbers(*args)

    async def refused(_doc_id):
        raise OSError("relay offline")

    async def prepared(_doc_id):
        return True

    async def next_attempt(seconds):
        clock.advance(wall=int(seconds * 1000))

    async def reconnect():
        manager = live_docs.Manager(SimpleNamespace(connect=refused), db_factory=lambda: DB(db.path),
                                    wait=next_attempt)
        monkeypatch.setattr(manager, "prepare", prepared)
        link = manager.link("doc")
        link._unsent = True
        try:
            await link.drive()
        finally:
            await manager.stop()

    monkeypatch.setattr(live_docs, "unsent", unsent)
    monkeypatch.setattr(live_docs, "_join_numbers", timed_join_numbers)
    asyncio.run(reconnect())
    assert checked == ["doc", "doc"]
    row = sweep_timing.snapshot().get("live_docs_reconnect", {})
    assert row.get("cpu_ms") == 40
    assert row["wall_ms"] == 60
