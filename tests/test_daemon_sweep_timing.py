import asyncio
import threading
from functools import partial
from types import SimpleNamespace

import pytest
from starlette.testclient import TestClient

from brindle import debuglog, login_shell_env, spawn, sweep_timing, upgrade
from brindle.daemon import events, lifecycle, routes_actions, routes_read, session_review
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


@pytest.mark.variant("other tests run the wrapped handlers; only this one sees a read or a partial action go uncounted")
def test_report_counts_requests_their_threads_and_the_cpu_nothing_timed(monkeypatch, db, caplog):
    clock = Clock()
    timings = clock.timings()
    monkeypatch.setattr(sweep_timing, "_timings", timings)

    def busy(*_args):
        clock.advance(cpu=40, process_cpu=40)
        return {}

    monkeypatch.setattr(routes_read, "DB", lambda: DB(db.path))
    monkeypatch.setattr(routes_actions, "DB", lambda: DB(db.path))
    routes_read._json(busy)(SimpleNamespace(url=SimpleNamespace(path="/v1/busy")))
    routes_actions._call(partial(busy), {}, {})
    clock.advance(cpu=5, process_cpu=30)        # the loop's own work, and 25 on a thread nothing times
    sweep_timing.report()
    assert {name: row["cpu_ms"] for name, row in timings.snapshot().items()} == {
        "read busy": 40, "action busy": 40, "event_loop": 5}
    assert "since_start_cpu_ms=110.0 since_start_untimed_cpu_ms=25.0" in caplog.messages[-1]

    clock.advance(cpu=7, process_cpu=7)         # counted once: a report takes only what came after the last
    sweep_timing.report()
    assert timings.snapshot()["event_loop"]["cpu_ms"] == 12
    assert "since_start_cpu_ms=117.0 since_start_untimed_cpu_ms=25.0" in caplog.messages[-1]


@pytest.mark.variant("other tests run work on the daemon's threads; only this one sees it go unnamed")
def test_daemon_times_a_routes_own_worker_apart_from_what_it_calls(monkeypatch):
    clock = Clock()
    monkeypatch.setattr(sweep_timing, "_timings", clock.timings())

    def own_worker():
        clock.advance(cpu=40)
        sweep_timing.run("inner", clock.advance, cpu=3)

    async def request():
        await asyncio.to_thread(own_worker)
        await asyncio.to_thread(sweep_timing.run, "named", clock.advance, cpu=2)

    lifecycle._run(request())
    assert {name: row["cpu_ms"] for name, row in sweep_timing.snapshot().items()} == {
        f"thread {own_worker.__qualname__}": 40, "inner": 3, "named": 2}


@pytest.mark.variant("a job that outlives the recent window and ends between two reports, on its own thread")
def test_report_never_credits_a_long_job_with_more_cpu_than_the_total(monkeypatch, db, caplog):
    clock = Clock()
    used = {}       # each thread's own CPU, as thread_time_ns counts it
    could_end_meanwhile = []

    def process_cpu():
        if threading.current_thread() is threading.main_thread():       # a report's sample
            could_end_meanwhile.append(not timings._lock.locked())
        return clock.process_cpu

    timings = sweep_timing.SweepTimings(wall=lambda: clock.wall, process_cpu=process_cpu,
                                        cpu=lambda: used.get(threading.get_ident(), 0))
    monkeypatch.setattr(sweep_timing, "_timings", timings)
    working, finish = threading.Event(), threading.Event()

    def work(_db, _job):
        used[threading.get_ident()] = 100_000_000
        clock.advance(process_cpu=100)
        working.set()
        finish.wait()

    workers = []

    def spawn_job(target):
        workers.append(threading.Thread(target=target, daemon=True))
        workers[0].start()

    monkeypatch.setattr(routes_actions, "DB", lambda: DB(db.path))
    monkeypatch.setattr(routes_actions, "_spawn", spawn_job)
    routes_actions.start_job("long", work)
    try:
        assert working.wait(10)
        sweep_timing.report()
        assert "job long" not in timings.snapshot()
        clock.advance(wall=600_000)     # the minute that CPU was used in has left the recent totals
    finally:
        finish.set()
        workers[0].join()
    sweep_timing.report()
    assert timings.snapshot()["job long"]["cpu_ms"] == 100
    assert ["since_start_cpu_ms=100.0 since_start_untimed_cpu_ms=100.0" in caplog.messages[0],
            "since_start_cpu_ms=100.0 since_start_untimed_cpu_ms=0.0" in caplog.messages[1]] == [True, True]
    assert could_end_meanwhile == [False, False]    # else its row could come with totals from before it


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
