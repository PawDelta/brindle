import json
import shutil
import threading
from datetime import timedelta

import pytest

from brindle import active_ping, config, usage_events
from test_active_ping import WAIT, _repo_config, ping, seen  # noqa: F401 - fixture

ROUTE = "/v1/active-ping"


@pytest.fixture
def usage(ping):
    """The ping fixture at noon (the local and UTC days agree), the notice
    seen and the staff answer kept (not staff), as a trigger keeps it."""
    ping.clock.seconds = 12 * 3600.0
    ping.app.post(ROUTE, json=seen())
    active_ping.learn_staff()
    return ping


def _repo(tmp_path, name):
    root = tmp_path / name
    (root / ".git").mkdir(parents=True)
    return root


def _batches(ping):
    return [json.loads(body) for _, _, path, body, _ in ping.requests if path.endswith("/usage")]


def _spool():
    return config._read_json(usage_events.spool_path())


def _next_day(ping, days=1):
    ping.clock.day += timedelta(days=days)


def test_usage_counts_are_off_until_opted_in_then_go_one_batch_a_day(usage, tmp_path):
    repo = _repo(tmp_path, "a")
    usage_events.count("worker_started", repo)
    _next_day(usage)
    usage.app.post(ROUTE + "/send")
    usage.drain()
    assert not usage_events.spool_path().exists() and _batches(usage) == []
    assert usage.app.get(ROUTE).json()["usage_stats"] is False

    assert usage.app.post(ROUTE, json={"usage_stats": True}).json()["usage_stats"] is True
    days = []
    for events in (["worker_started", "worker_started", "branch_merged"], ["review_run"], ["plan_proposed"]):
        days.append(usage.clock.day.isoformat())
        for event in events:
            usage_events.count(event, repo)
        _next_day(usage)
    assert usage_events.flush() is True
    # The two oldest finished days, summed per (day, event): counts only, no repo.
    [batch] = _batches(usage)
    assert batch == {"install": config._read_json(active_ping._state_path())["install"],
                     "events": [{"event": "branch_merged", "count": 1, "day": days[0]},
                                {"event": "worker_started", "count": 2, "day": days[0]},
                                {"event": "review_run", "count": 1, "day": days[1]}]}
    assert str(repo) not in json.dumps(batch)
    assert list(_spool()) == [days[2]]
    # One batch per UTC day, whatever triggers it: the app's send, a command.
    usage.app.post(ROUTE + "/send")
    usage.command()
    usage.drain()
    assert len(_batches(usage)) == 1
    _next_day(usage)
    usage.command()
    usage.drain()
    assert _batches(usage)[1]["events"] == [{"event": "plan_proposed", "count": 1, "day": days[2]}]
    assert not usage_events.spool_path().exists()


@pytest.mark.parametrize("change", [
    pytest.param("repo usage_stats false", marks=pytest.mark.variant(
        "a repo's usage_stats false set by hand after counting was sent")),
    pytest.param("repo airgap", marks=pytest.mark.variant("a repo's air gap set by hand after counting")),
    pytest.param("repo unreadable", marks=pytest.mark.variant("a repo config that became unparsable fails closed")),
    pytest.param("repo gone", marks=pytest.mark.variant("a deleted repo root's counts were sent")),
    pytest.param("user active_ping false", marks=pytest.mark.variant(
        "the person's active_ping turned off by hand after counting")),
    pytest.param("DO_NOT_TRACK", marks=pytest.mark.variant("an environment opt-out seen at the flush")),
])
def test_an_opt_out_made_after_counting_wins_at_the_flush(usage, tmp_path, monkeypatch, change):
    repo = _repo(tmp_path, "a")
    usage.app.post(ROUTE, json={"usage_stats": True})
    usage_events.count("session_started", repo)
    assert list(_spool()[usage.clock.day.isoformat()]) == [str(repo)]
    if change == "repo usage_stats false":
        _repo_config(repo, "config.local.json", {"usage_stats": False})
    elif change == "repo airgap":
        _repo_config(repo, "config.json", {"airgap": True})
    elif change == "repo unreadable":
        _repo_config(repo, "config.json", {})
        (repo / ".brindle" / "config.json").write_text("{not json")
    elif change == "repo gone":
        shutil.rmtree(repo)
    elif change == "user active_ping false":
        config.set_user("active_ping", False)
    else:
        monkeypatch.setenv("DO_NOT_TRACK", "1")
    _next_day(usage)
    assert usage_events.flush() is False
    assert _batches(usage) == [] and not usage_events.spool_path().exists()


@pytest.mark.parametrize("settings", [
    pytest.param({"usage_stats": False}, marks=pytest.mark.variant(
        "the repo's config was checked only at the flush, not when counting")),
    pytest.param("{not json", marks=pytest.mark.variant("an unreadable repo config counted as on"))])
def test_a_repo_that_forces_usage_off_or_cant_be_read_isnt_counted(usage, tmp_path, settings):
    repo = _repo(tmp_path, "a")
    _repo_config(repo, "config.local.json", settings if isinstance(settings, dict) else {})
    if isinstance(settings, str):
        (repo / ".brindle" / "config.local.json").write_text(settings)
    usage.app.post(ROUTE, json={"usage_stats": True})
    usage_events.count("worker_started", repo)
    assert not usage_events.spool_path().exists()


def test_a_flush_from_one_repo_sends_its_counts_and_drops_a_repo_turned_off(usage, tmp_path, monkeypatch):
    """Counted in repo A and in a worktree of repo B (kept under B's root);
    A's local config then turns usage off by hand: a command in B sends B's
    counts only, and A's are deleted, not sent."""
    a, b = _repo(tmp_path, "a"), _repo(tmp_path, "b")
    gitdir = b / ".git" / "worktrees" / "tree"
    gitdir.mkdir(parents=True)
    (gitdir / "commondir").write_text("../..\n")
    tree = tmp_path / "tree"
    tree.mkdir()
    (tree / ".git").write_text(f"gitdir: {gitdir}\n")
    usage.command("privacy", "usage", "on")
    usage_events.count("worker_started", a)
    usage_events.count("worker_started", tree / "src")
    day = usage.clock.day.isoformat()
    assert set(_spool()[day]) == {str(a), str(b)}
    _repo_config(a, "config.local.json", {"usage_stats": False})
    _next_day(usage)
    monkeypatch.chdir(b)
    usage.command()
    usage.drain()
    assert [batch["events"] for batch in _batches(usage)] == [[{"event": "worker_started", "count": 1, "day": day}]]
    assert not usage_events.spool_path().exists()


def test_turning_usage_off_purges_the_spool_and_waits_for_a_flush_in_flight(usage, tmp_path):
    repo = _repo(tmp_path, "a")
    usage.command("usage-stats", "on")
    usage_events.count("milestone_checked", repo)
    _next_day(usage)
    usage_events.count("milestone_checked", repo)       # today's: waits in the spool
    posting, release = threading.Event(), threading.Event()

    def block():
        posting.set()
        assert release.wait(WAIT), "the test never let the batch go"

    usage.hooks["request"] = block
    flush = threading.Thread(target=usage_events.flush)
    flush.start()
    assert posting.wait(WAIT), "the flush never posted"
    off = threading.Thread(target=usage.command, args=("usage-stats", "off"))
    off.start()
    release.set()
    flush.join(WAIT)
    off.join(WAIT)
    assert not off.is_alive() and not flush.is_alive()
    usage.hooks.pop("request")
    assert not usage_events.spool_path().exists()
    assert usage.app.get(ROUTE).json()["usage_stats"] is False
    _next_day(usage)
    usage_events.count("milestone_checked", repo)
    _next_day(usage)
    assert usage_events.flush() is False
    assert len(_batches(usage)) == 1
