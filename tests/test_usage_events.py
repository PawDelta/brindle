import json
import shutil
import threading
from contextlib import contextmanager
from datetime import timedelta

import pytest

from brindle import active_ping, config, usage_events
from test_active_ping import WAIT, _repo_config, ping, seen  # noqa: F401 - fixture

ROUTE = "/v1/active-ping"


@pytest.fixture
def usage(ping):
    """The ping fixture at noon (the local and UTC days agree), the notice
    seen, no staff answer kept (a batch goes without staff), and a command
    already pinged (a batch goes only for an id a ping claimed)."""
    ping.clock.seconds = 12 * 3600.0
    ping.app.post(ROUTE, json=seen())
    ping.command()
    ping.drain()
    ping.requests.clear()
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


@pytest.mark.variant("counted before consent, the two days summed wrongly, or app and CLI each sent a batch")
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


@pytest.mark.parametrize("scope", [
    pytest.param("repo", marks=pytest.mark.variant("a repo-level disable kept its counts, or purged another repo's")),
    pytest.param("user", marks=pytest.mark.variant("a user-level disable through config kept the spool"))])
def test_a_setting_written_off_through_config_purges_at_once(usage, tmp_path, scope):
    """`brindle config`'s setters (the daemon's settings route included) are
    disables too: the repo's entries, or the whole spool, go at the write."""
    a, b = _repo(tmp_path, "a"), _repo(tmp_path, "b")
    usage.app.post(ROUTE, json={"usage_stats": True})
    usage_events.count("worker_started", a)
    usage_events.count("worker_started", b)
    if scope == "repo":
        config.set_local(a, "usage_stats", False)
        assert list(_spool()[usage.clock.day.isoformat()]) == [str(b)]
    else:
        config.set_user("active_ping", False)
        assert not usage_events.spool_path().exists()


def test_a_repo_known_only_by_its_counts_keeps_its_air_gap_once_they_are_purged(usage, tmp_path):
    """Repo A is known to the daemon only because it counted; an air gap
    written to it purges its counts, and still turns every daemon send off:
    the app's ping, a funnel step, B's usage batch. Once A's air gap clears,
    the daemon's next send (the one a funnel step asks for) goes and retires
    A: an unrelated repo later air-gapped at A's path (outside the registry)
    no longer holds the daemon's sends."""
    a, b = _repo(tmp_path, "a"), _repo(tmp_path, "b")
    usage.app.post(ROUTE, json={"usage_stats": True})
    usage_events.count("worker_started", a)
    usage_events.count("worker_started", b)
    config.set_local(a, "airgap", True)
    assert list(_spool()[usage.clock.day.isoformat()]) == [str(b)]
    _next_day(usage)
    usage.app.post(ROUTE + "/send")
    usage.drain()
    assert usage.app.post(ROUTE + "/funnel", json={"step": "opened"}).json() == {"recorded": False}
    assert usage_events.flush(app=True) is False
    assert usage.requests == []

    config.set_local(a, "airgap", False)
    assert usage.app.post(ROUTE + "/funnel", json={"step": "opened"}).json() == {"recorded": True}
    usage.drain()       # the send the step asked for, a while later
    assert [path.rsplit("/", 1)[1] for _, _, path, _, _ in usage.requests] == ["active", "funnel", "usage"]
    assert usage_events.spool_roots() == set()
    _repo_config(a, "config.json", {"airgap": True})
    _next_day(usage)
    usage.app.post(ROUTE + "/send")
    usage.drain()
    assert [path.rsplit("/", 1)[1] for _, _, path, _, _ in usage.requests] == ["active", "funnel", "usage", "active"]


@pytest.mark.variant("every repo that ever counted stayed known to the daemon, so a later air gap at its path held every send")
def test_a_repo_whose_counts_were_sent_isnt_kept_as_known(usage, tmp_path):
    """C counts once and its batch is sent; an unrelated repo later at C's
    path is air-gapped (outside the daemon's registry): the daemon's sends
    still go, as C left nothing behind."""
    c = _repo(tmp_path, "c")
    usage.app.post(ROUTE, json={"usage_stats": True})
    usage_events.count("worker_started", c)
    _next_day(usage)
    assert usage_events.flush(app=True) is True
    _repo_config(c, "config.json", {"airgap": True})
    usage.app.post(ROUTE + "/send")
    usage.drain()
    assert [path.rsplit("/", 1)[1] for _, _, path, _, _ in usage.requests] == ["usage", "active"]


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


def test_turning_usage_off_waits_for_a_flush_in_flight_then_purges(usage, tmp_path, monkeypatch):
    """The disable asks for the state's lock while the batch's POST is held
    up: it waits (nothing written, nothing purged), and once the POST is done
    it turns usage off and purges the spool, in that order."""
    repo = _repo(tmp_path, "a")
    usage.command("usage-stats", "on")
    usage_events.count("milestone_checked", repo)
    _next_day(usage)
    usage_events.count("milestone_checked", repo)       # today's: waits in the spool
    order = []
    posting, release, asked = threading.Event(), threading.Event(), threading.Event()
    real_locked, real_purge = active_ping._locked, usage_events.purge_disabled_locked

    @contextmanager
    def locked(path, *, blocking=False):
        if blocking and threading.current_thread() is off:
            # The disable tries the real lock first without waiting: only a
            # lock the flush holds now (through its POST) counts as asked.
            held = real_locked(path)
            try:
                held.__enter__()
            except BlockingIOError:
                asked.set()
            else:
                order.append("lock was free")
                try:
                    yield
                finally:
                    held.__exit__(None, None, None)
                return
        with real_locked(path, blocking=blocking):
            yield

    def purge():
        order.append("purged")
        real_purge()

    def block():
        order.append("posted")
        posting.set()
        assert release.wait(WAIT), "the test never let the batch go"

    monkeypatch.setattr(active_ping, "_locked", locked)
    monkeypatch.setattr(usage_events, "purge_disabled_locked", purge)
    usage.hooks["request"] = block
    usage.hooks["response"] = lambda: order.append("responded")
    flush = threading.Thread(target=usage_events.flush)
    off = threading.Thread(target=usage_events.set_opt_in, args=(False,))
    flush.start()
    assert posting.wait(WAIT), "the flush never posted"
    off.start()
    assert asked.wait(WAIT), "the disable never asked for the lock"
    # The flush holds the lock through its POST: the disable can't have written or purged.
    assert off.is_alive() and usage_events.opted_in() and order == ["posted"]
    release.set()
    flush.join(WAIT)
    off.join(WAIT)
    assert not off.is_alive() and not flush.is_alive()
    usage.hooks.pop("request")
    usage.hooks.pop("response")
    assert order == ["posted", "responded", "purged"]
    assert not usage_events.spool_path().exists()
    assert usage.app.get(ROUTE).json()["usage_stats"] is False
    _next_day(usage)
    usage_events.count("milestone_checked", repo)
    _next_day(usage)
    assert usage_events.flush() is False
    assert len(_batches(usage)) == 1


def test_a_batch_waits_for_a_ping_of_its_id(usage, tmp_path):
    """`brindle privacy forget` gives the install a new id: its counts wait
    until a ping has claimed a send for that id, then go with it."""
    repo = _repo(tmp_path, "a")
    usage.command("usage-stats", "on")
    usage.command("privacy", "forget")
    usage_events.count("worker_started", repo)
    _next_day(usage)
    assert usage_events.flush() is False and _batches(usage) == []
    usage.command()
    usage.drain()
    [batch] = _batches(usage)
    assert batch["install"] == config._read_json(active_ping._state_path())["install"]


@pytest.mark.parametrize("disable", [
    pytest.param(("usage-stats", "off"), marks=pytest.mark.variant(
        "a usage disable kept the air-gapped repo roots")),
    pytest.param(("privacy", "off"), marks=pytest.mark.variant(
        "a ping disable kept the roots, and left usage_stats on for the next turn-on"))])
def test_a_disable_drops_the_kept_repo_roots_and_turns_usage_off(usage, tmp_path, disable):
    a = _repo(tmp_path, "a")
    usage.command("usage-stats", "on")
    usage_events.count("worker_started", a)
    config.set_local(a, "airgap", True)
    assert usage_events.spool_roots() == {str(a)}
    usage.command(*disable)
    assert usage_events.AIRGAP_ROOTS not in config._read_json(active_ping._state_path())
    assert config.user_settings()["usage_stats"] is False
