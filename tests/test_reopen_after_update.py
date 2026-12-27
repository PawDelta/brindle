import asyncio
from types import SimpleNamespace

from brindle.daemon import lifecycle


def test_readiness_sweep_waits_until_session_recovery_finishes(monkeypatch):
    recovery = SimpleNamespace(progress=lambda: {"pending": 1})
    activity = lifecycle.Activity(SimpleNamespace(state=SimpleNamespace()))
    activity.state.recovery = recovery
    readiness_runs = []
    ticks = 0

    async def wait(_seconds):
        nonlocal ticks
        ticks += 1
        if ticks == 2:
            activity.state.recovery = None

    def readiness(self):
        readiness_runs.append(ticks)

    changed = iter((False, True))
    monkeypatch.setattr("brindle.daemon.session_review.ReadinessWatch.sweep_safely", readiness)
    monkeypatch.setattr(lifecycle, "_purge_typed_words", lambda: None)
    monkeypatch.setattr(lifecycle, "_sync_shared_docs", lambda: None)
    monkeypatch.setattr(lifecycle, "_send_share_invites", lambda: None)
    monkeypatch.setattr(lifecycle.upgrade.InstallWatch, "changed", lambda self: next(changed))
    server = SimpleNamespace(should_exit=False)
    monkeypatch.setattr(lifecycle, "_restart_on_update", lambda *args: setattr(server, "should_exit", True))
    asyncio.run(lifecycle._watch(server, activity, False, wait=wait, clock=lambda: 0))

    assert readiness_runs == [2]
