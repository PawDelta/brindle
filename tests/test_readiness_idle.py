from collections import Counter
from dataclasses import replace
from types import SimpleNamespace

import pytest

from brindle.daemon import routes_actions, session_review as review
from brindle.db import Agent, Task, Workspace


def read_result(argv, output, kwargs):
    """What ``spawn.read`` returns: bytes when asked with ``text=False``, as git.run does on Windows."""
    encode = str.encode if kwargs.get("text") is False else str
    return SimpleNamespace(args=argv, returncode=0, stdout=encode(output), stderr=encode(""))


@pytest.fixture
def settled_sync(monkeypatch):
    inputs = SimpleNamespace(now=100.0, origin="origin-first")

    def clock():
        return inputs.now

    monkeypatch.setattr(review, "time", SimpleNamespace(monotonic=clock))
    monkeypatch.setattr(review.session_sync, "time", SimpleNamespace(monotonic=clock, time=clock))
    monkeypatch.setattr(review.spawn, "room", lambda: 1)
    monkeypatch.setattr(review.session_sync, "_remote_default", lambda _: "main")
    monkeypatch.setattr(review.session_sync, "_refs", lambda *_: ("session-head", inputs.origin))
    monkeypatch.setattr(review.session_sync, "_quiet", lambda *_, **__: True)
    monkeypatch.setattr(review.session_sync, "sync", lambda *_, **__: review.session_sync.Outcome(
        "up_to_date", checked=("session-head", inputs.origin)))
    monkeypatch.setattr(review.spawn, "read", lambda argv, **kwargs: read_result(argv, "100", kwargs))
    monkeypatch.setattr(review.git, "paths", lambda *_: [])
    monkeypatch.setattr(review.session_sync, "fetch", lambda *_: True)
    return inputs


def add_root(db, path, now):
    db.add_workspace(Workspace("ws", str(path), "session", "worktree", "session", "main",
                               str(path), None, "brindle-session", now))
    db.add_agent(Agent("root", "ws", "lead", "codex", None, "session", "idle", "", None, now))


@pytest.fixture
def sweep_calls(monkeypatch):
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
    return calls


def test_idle_readiness_only_runs_when_an_input_changes(db, tmp_path, settled_sync, sweep_calls, monkeypatch):
    monkeypatch.setattr(review.git, "fetch_refused", lambda _: False)
    add_root(db, tmp_path, settled_sync.now)
    calls = sweep_calls
    watch = review.ReadinessWatch()
    watch.sweep_safely()
    assert len(calls) == 5
    first = calls.copy()

    settled_sync.now += 5
    watch.sweep_safely()
    assert calls == first

    db.set_status("root", "processing")
    settled_sync.now += 5
    watch.sweep_safely()
    assert calls == first + first

    settled_sync.origin = "origin-next"
    settled_sync.now += 5
    watch.sweep_safely()
    assert calls == first + first + first

    settled_sync.now += review.session_sync.IDLE_FETCH_SECONDS
    watch.sweep_safely()
    assert calls == first + first + first + first


@pytest.mark.variant("an idle completed goal must skip settled sync and still recheck a later working tree edit")
def test_completed_goal_checks_checkout_without_repeating_settled_sync(
        db, tmp_path, settled_sync, sweep_calls, monkeypatch):
    monkeypatch.setattr(review.git, "fetch_refused", lambda _: False)
    add_root(db, tmp_path, settled_sync.now)
    db.add_autopilot("root")
    db.update_autopilot("root", state="done")
    watch = review.ReadinessWatch()
    fingerprint = SimpleNamespace(index=0)
    working = ("clean",)
    judged = []
    prepared = []
    monkeypatch.setattr(review, "_fingerprint", lambda *_: fingerprint)
    monkeypatch.setattr(watch, "_working_tree", lambda *_: working)
    monkeypatch.setattr(review, "session", lambda *_: (db.get_agent("root"), db.get_workspace("ws")))
    monkeypatch.setattr(review, "reasons",
                        lambda *_, **__: judged.append(working) or ([] if working == ("clean",) else ["blocked"]))
    monkeypatch.setattr(routes_actions, "prepare_pr", lambda _, root_id: prepared.append(root_id))

    watch.sweep_safely()
    first = sweep_calls.copy()
    assert judged == [("clean",)]

    settled_sync.now += 5
    watch.sweep_safely()
    assert sweep_calls["refresh_idle_sessions"] == first["refresh_idle_sessions"]
    assert sweep_calls["refresh_drift_flags"] == first["refresh_drift_flags"]
    assert sweep_calls["tell_refused_fetches"] == first["tell_refused_fetches"]
    assert sweep_calls["refresh_pr_states"] == first["refresh_pr_states"] == 0
    assert judged == [("clean",)]
    assert prepared == ["root"]

    monkeypatch.setattr(review, "_head_cache", {("old-head", str(tmp_path)): (0, None)})
    working = ("edited",)
    settled_sync.now += 5
    watch.sweep_safely()
    assert judged == [("clean",), ("edited",)]
    assert sweep_calls["refresh_pr_states"] == 1


def test_idle_linked_checkout_reads_shared_refusal_marker_without_git(db, tmp_path, settled_sync, monkeypatch):
    common = tmp_path / "git-common"
    own = common / "worktrees" / "linked"
    own.mkdir(parents=True)
    (common / "refs").mkdir()
    (own / "commondir").write_text("../..\n")
    checkout = tmp_path / "linked"
    checkout.mkdir()
    (checkout / ".git").write_text("gitdir: ../git-common/worktrees/linked\n")
    add_root(db, checkout, settled_sync.now)
    commands = []
    told = []

    def read_process(argv, **kwargs):
        commands.append(argv)
        return read_result(argv, str(common) if argv[1] == "rev-parse" else "100", kwargs)

    monkeypatch.setattr(review.spawn, "read", read_process)
    monkeypatch.setattr(review.agents, "send_message", lambda _, agent_id, *_a: told.append(agent_id))
    watch = review.ReadinessWatch()
    watch.sweep_safely()
    commands.clear()
    settled_sync.now += 5
    watch.sweep_safely()
    assert commands == []

    marker = common / "brindle-fetch-refused"
    marker.touch()
    settled_sync.now += 5
    watch.sweep_safely()
    assert told == ["root"]
    marker.unlink()
    settled_sync.now += 5
    watch.sweep_safely()
    assert db.conn.execute("SELECT 1 FROM fetch_refused_notices").fetchone() is None
    assert commands == []


@pytest.fixture
def ready_checkout(monkeypatch):
    monkeypatch.setattr(review.git, "fetch_refused", lambda _: False)
    monkeypatch.setattr(review, "_fingerprint", lambda *_: SimpleNamespace(index=0))
    monkeypatch.setattr(review.ReadinessWatch, "_working_tree", lambda *_: ("clean",))
    monkeypatch.setattr(review.workspaces, "refresh_branch", lambda _, ws: ws)
    monkeypatch.setattr(review.status_cache, "tracked_dirty", lambda _: [])
    monkeypatch.setattr(review, "has_pr_target", lambda _: True)
    monkeypatch.setattr(review.session_sync, "pr_block", lambda _: None)
    monkeypatch.setattr(review, "_pr_open_state", lambda *_: False)
    monkeypatch.setattr(routes_actions, "prepare_pr", lambda *_: None)


def test_transient_merge_failure_rechecks_unchanged_session(db, tmp_path, settled_sync, ready_checkout, monkeypatch):
    add_root(db, tmp_path, settled_sync.now)
    db.add_autopilot("root")
    db.update_autopilot("root", state="done")
    db.conn.execute("INSERT INTO session_prs (root_id, branch, url, pushed_sha, opened_at, merged_at)"
                    " VALUES ('root', 'session', 'url', 'pushed', 1, 2)")
    monkeypatch.setattr(review.git, "resolve", lambda *_: None)
    busy = True

    def read(argv, **kwargs):
        nonlocal busy
        if "rev-list" in argv and busy:
            busy = False
            raise review.spawn.Busy("busy")
        return read_result(argv, "1", kwargs)

    monkeypatch.setattr(review.spawn, "read", read)
    watch = review.ReadinessWatch()
    watch.sweep(db, sync_pending=False)
    assert not busy and watch.ready == {"root": False}
    assert watch.sweep(db, sync_pending=False) == ["root"]


def test_sweep_counts_worker_launched_after_shared_pane_listing(db, tmp_path, settled_sync, ready_checkout, monkeypatch):
    from brindle import tmux

    add_root(db, tmp_path, settled_sync.now)
    db.add_agent(replace(db.get_agent("root"), id="second"))
    for root_id in ("root", "second"):
        db.add_autopilot(root_id)
        db.update_autopilot(root_id, state="done")
    worker = replace(db.get_agent("root"), id="worker", parent_id="root", mode="assign",
                     status="processing", tmux_window="%1", tmux_server="readiness")
    db.add_agent(worker)
    listings = []

    def list_panes(server):
        listings.append(None)
        snapshot = tmux.PaneSnapshot(server)
        snapshot.outcome = {"exit": 0}
        snapshot["%1"] = True
        db.add_agent(replace(worker, id="new-worker", parent_id="second", tmux_window="%2"))
        return snapshot

    monkeypatch.setattr(tmux, "DIALECT", SimpleNamespace())
    monkeypatch.setattr(tmux, "list_panes", list_panes)
    monkeypatch.setattr(tmux, "window_alive", lambda target, **_: target == "%2")
    watch = review.ReadinessWatch()
    watch.sweep(db, sync_pending=False)
    assert listings == [None]
    assert watch.ready == {"root": False, "second": False}


@pytest.mark.variant("held and pending tasks invalidate only the owning session's sweep result")
def test_queued_work_only_invalidates_its_own_session(db, tmp_path, settled_sync, ready_checkout, monkeypatch):
    add_root(db, tmp_path, settled_sync.now)
    db.add_workspace(replace(db.get_workspace("ws"), id="other-ws", name="other", branch="other"))
    db.add_agent(replace(db.get_agent("root"), id="other", workspace_id="other-ws"))
    for root_id in ("root", "other"):
        db.add_autopilot(root_id)
        db.update_autopilot(root_id, state="done")
    held = Task("held", str(tmp_path), None, "root", "ws", "developer", "work", "assign",
                1, None, None, None, None, "held", settled_sync.now)
    db.add_task(held)
    db.add_task(replace(held, id="pending", caller_id="other", caller_ws_id="other-ws", state="pending"))

    judged = []
    reasons = review.reasons

    def count_read(db, root, ws, **kwargs):
        judged.append(root.id)
        return reasons(db, root, ws, **kwargs)

    monkeypatch.setattr(review, "reasons", count_read)
    watch = review.ReadinessWatch()
    watch.sweep_safely()
    assert watch.ready == {"root": False, "other": False}
    assert sorted(judged) == ["other", "root"]

    judged.clear()
    db.update_task("held", state="cancelled")
    settled_sync.now += 5
    watch.sweep_safely()
    assert watch.ready == {"root": True, "other": False}
    assert judged == ["root"]
