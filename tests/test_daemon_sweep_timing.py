import asyncio
from types import SimpleNamespace

from starlette.testclient import TestClient

from brindle import sweep_timing, upgrade
from brindle.daemon import lifecycle, session_review
from brindle.daemon.app import build_app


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
