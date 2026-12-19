import time

from test_pipeline import _reported

from brindle import agents, cull, pipeline


def test_no_review_nudge_during_checks_or_queued_restart(db, repo, monkeypatch):
    now = time.time()
    monkeypatch.setattr(time, "time", lambda: now)
    since = now - cull.UNPICKED_AFTER - 1
    ws = _reported(db, repo, reviewing_since=since)
    launched, told = [], []
    monkeypatch.setattr(agents, "_detach", launched.append)
    monkeypatch.setattr(agents, "send_message", lambda *a, **kw: told.append(now))

    with pipeline.review_run(ws.id):
        cull.note_reported_stuck(db, now, {})
        assert not told and not launched

    # A dead helper gets one restart. Give its replacement time to launch.
    cull.note_reported_stuck(db, now, {})
    cull.note_reported_stuck(db, now, {})
    assert len(launched) == 1 and not told

    now += agents.LAUNCH_GRACE + 1
    cull.note_reported_stuck(db, now, {})
    assert len(told) == 1
