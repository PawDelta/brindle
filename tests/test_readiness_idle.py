from collections import Counter
from types import SimpleNamespace

from brindle.daemon import routes_actions, session_review as review
from brindle.db import Agent, Workspace


def test_idle_readiness_only_runs_when_an_input_changes(db, monkeypatch, tmp_path):
    now = 100.0
    origin = "origin-first"
    monkeypatch.setattr(review, "time", SimpleNamespace(monotonic=lambda: now))
    monkeypatch.setattr(review.session_sync, "time", SimpleNamespace(monotonic=lambda: now, time=lambda: now))
    monkeypatch.setattr(review.spawn, "room", lambda: 1)
    monkeypatch.setattr(review.session_sync, "_remote_default", lambda _: "main")
    monkeypatch.setattr(review.session_sync, "_refs", lambda *_: ("session-head", origin))
    monkeypatch.setattr(review.session_sync, "_quiet", lambda *_, **__: True)
    monkeypatch.setattr(review.session_sync, "sync", lambda *_, **__: review.session_sync.Outcome(
        "up_to_date", checked=("session-head", origin)))
    monkeypatch.setattr(review.git, "out", lambda *_: "100")
    monkeypatch.setattr(review.git, "paths", lambda *_: [])
    monkeypatch.setattr(review.git, "fetch_refused", lambda _: False)
    monkeypatch.setattr(review.session_sync, "fetch", lambda *_: True)
    db.add_workspace(Workspace("ws", str(tmp_path), "session", "worktree", "session", "main",
                               str(tmp_path), None, "brindle-session", now))
    db.add_agent(Agent("root", "ws", "lead", "codex", None, "session", "idle", "", None, now))

    calls = Counter()

    def count(owner, name):
        original = getattr(owner, name)

        def counted(*args):
            calls[name] += 1
            return original(*args)

        monkeypatch.setattr(owner, name, counted)

    count(review.session_sync, "refresh_idle_sessions")
    count(review.session_sync, "refresh_drift_flags")
    count(review, "poll_merged")
    count(review, "refresh_pr_states")
    count(review.session_sync, "tell_refused_fetches")
    count(routes_actions, "land_phase_prs")
    watch = review.ReadinessWatch()
    watch.sweep_safely()
    assert len(calls) == 6
    first = calls.copy()

    now += 5
    watch.sweep_safely()
    assert calls == first

    db.set_status("root", "processing")
    now += 5
    watch.sweep_safely()
    assert calls == first + first

    origin = "origin-next"
    now += 5
    watch.sweep_safely()
    assert calls == first + first + first

    now += review.session_sync.IDLE_FETCH_SECONDS
    watch.sweep_safely()
    assert calls == first + first + first + first
