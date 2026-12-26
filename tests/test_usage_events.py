import json
import os
import shutil
import threading
from contextlib import contextmanager
from datetime import timedelta
from pathlib import Path

import pytest

from brindle import active_ping, agents, config, filelock, provider_switch, telemetry_region, usage_events
from brindle.db import Workspace
from test_active_ping import BASE, WAIT, _repo_config, ping, seen  # noqa: F401 - fixture
from test_provider_switch import HOUR, NOW, _limited, _order, _session, world  # noqa: F401 - fixture

ROUTE = "/v1/active-ping"


@pytest.fixture
def usage(ping):
    """The ping fixture at noon (the local and UTC days agree), the notice
    seen, no staff answer kept (a batch goes without staff), and a command
    already pinged (a batch goes only for an id whose ping was answered)."""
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


def _forgets(ping):
    return [json.loads(body) for _, _, path, body, _ in ping.requests if path.endswith("/forget")]


def _spool():
    return config._read_json(usage_events.spool_path())


def _next_day(ping, days=1):
    ping.clock.day += timedelta(days=days)


def test_session_and_worker_counts_keep_their_launch_surface(usage, db, tmp_path, monkeypatch):
    repo = _repo(tmp_path, "sessions")
    ws = Workspace("sessions", str(repo), "main", "main", "main", None, str(repo), None, "brindle", 0)
    db.add_workspace(ws)
    monkeypatch.setattr(agents, "_launch", lambda *args, **kwargs: None)
    monkeypatch.setattr(agents, "model_problem", lambda *args, **kwargs: None)

    with active_ping.app_session_launch():
        app = agents.spawn(db, ws, "supervisor", provider_name="codex", claim_goals=False)
    cli = agents.spawn(db, ws, "supervisor", provider_name="codex", claim_goals=False)
    for session in (app, cli):
        agents.spawn(db, ws, "developer", parent_id=session.id, mode="assign")

    _next_day(usage)
    assert usage_events.flush()
    [batch] = _batches(usage)
    assert {(item["event"], item.get("surface"), item["count"]) for item in batch["events"]} == {
        (event, surface, 1) for event in ("session_started", "worker_started") for surface in ("app", "cli")
    }


@pytest.mark.variant("a background provider switch must inherit the original app launch for later workers")
def test_automatic_provider_switch_preserves_usage_surface(usage, db, repo, world, monkeypatch):
    with active_ping.app_session_launch():
        ws = _session(db, repo)
    config.set_user("quota_switch", "auto")
    _order(repo, "claude", "codex")
    world["quotas"]["claude"] = _limited("claude", NOW + HOUR)
    monkeypatch.setattr(agents, "_launch", lambda *args, **kwargs: None)
    monkeypatch.setattr(agents, "model_problem", lambda *args, **kwargs: None)
    monkeypatch.setattr(agents, "pause", lambda *args, **kwargs: None)

    offer = provider_switch.maybe_offer(db, "root", NOW)
    assert offer is not None
    provider_switch.sweep(db, NOW)
    switched = provider_switch.get(db, offer.id)
    assert switched is not None and switched.new_root_id is not None
    agents.spawn(db, ws, "developer", parent_id=switched.new_root_id, mode="assign")

    _next_day(usage)
    assert usage_events.flush()
    [batch] = _batches(usage)
    assert [(item["event"], item.get("surface"), item["count"]) for item in batch["events"]] == [
        ("session_started", "app", 1), ("worker_started", "app", 1)
    ]


@pytest.mark.variant("a same-day upgrade must combine legacy counts with both tagged surfaces without inventing attribution")
def test_legacy_counts_keep_no_surface_when_new_counts_share_the_event(usage, tmp_path):
    day = usage.clock.day.isoformat()
    config._replace_json(usage_events.spool_path(), {day: {"": {"worker_started": 3, "review_run": 2}}})
    usage_events.count("worker_started")
    with active_ping.app_session_launch():
        usage_events.count("worker_started", _repo(tmp_path, "app"))

    _next_day(usage)
    assert usage_events.flush()
    [batch] = _batches(usage)
    assert batch["events"] == [{"event": "review_run", "day": day, "count": 2},
                               {"event": "worker_started", "day": day, "count": 5}]


def test_surface_counts_share_one_daily_cap_per_event(usage):
    day = usage.clock.day.isoformat()
    config._replace_json(usage_events.spool_path(), {day: {"": {
        "session_started": {"app": 600, "cli": 1},
        "worker_started": {"": 300, "app": 400, "cli": 200},
    }}})

    _next_day(usage)
    assert usage_events.flush()
    [batch] = _batches(usage)
    sessions = [item for item in batch["events"] if item["event"] == "session_started"]
    assert {item["surface"] for item in sessions} == {"app", "cli"}
    assert all(item["count"] > 0 for item in sessions)
    assert sum(item["count"] for item in sessions) == 500
    assert [item for item in batch["events"] if item["event"] == "worker_started"] == [
        {"event": "worker_started", "day": day, "count": 500}
    ]


@pytest.mark.variant("the fullest mixed-surface spool must still respect the server's item and day limits")
def test_surface_batch_stays_within_server_limits(usage):
    first = usage.clock.day
    for _ in range(3):
        day = usage.clock.day.isoformat()
        spool = _spool()
        spool[day] = {"": {"worker_started": 1}}
        config._replace_json(usage_events.spool_path(), spool)
        for event in usage_events.USAGE_EVENTS:
            usage_events.count(event)
            with active_ping.app_session_launch():
                usage_events.count(event)
        _next_day(usage)

    assert usage_events.flush()
    [batch] = _batches(usage)
    items = batch["events"]
    days = [first.isoformat(), (first + timedelta(days=1)).isoformat()]
    keys = [(item["day"], item["event"], item.get("surface")) for item in items]
    assert len(keys) == len(set(keys)) <= 64
    assert set(keys) == {(day, event, surface) for day in days for event in usage_events.USAGE_EVENTS
                         for surface in ((None,) if event == "worker_started" else ("app", "cli"))}
    assert list(_spool()) == [(first + timedelta(days=2)).isoformat()]


@pytest.mark.parametrize("region", [
    pytest.param("opt_in", marks=pytest.mark.variant(
        "counted before consent, the two days summed wrongly, or app and CLI each sent a batch")),
    pytest.param("default_on", marks=pytest.mark.variant("outside the opt-in region the counts weren't on by default")),
])
def test_usage_counts_follow_the_region_then_go_one_batch_a_day(usage, tmp_path, monkeypatch, region):
    """In a region that requires an opt-in (EU/EEA/UK) the counts are off
    until the person turns them on, apart from the ping's own opt-in;
    elsewhere they are on by default after the notice."""
    repo = _repo(tmp_path, "a")
    if region == "opt_in":
        monkeypatch.setattr(telemetry_region, "consent_required", lambda: True)
        assert usage.app.post(ROUTE, json={"enabled": True}).json()["enabled"] is True     # the ping's opt-in only
        usage_events.count("worker_started", repo)
        _next_day(usage)
        usage.app.post(ROUTE + "/send")
        usage.drain()
        assert not usage_events.spool_path().exists() and _batches(usage) == []
        assert usage.app.get(ROUTE).json()["usage_stats"] is False
        assert usage.app.post(ROUTE, json={"usage_stats": True}).json()["usage_stats"] is True
    else:
        assert usage.app.get(ROUTE).json()["usage_stats"] is True
    days = []
    for events in (["worker_started", "worker_started", "branch_merged"], ["review_run"], ["plan_proposed"]):
        days.append(usage.clock.day.isoformat())
        for event in events:
            usage_events.count(event, repo)
        _next_day(usage)
    assert usage_events.flush() is True
    # The two oldest finished days, summed per (day, event, surface) across repos.
    [batch] = _batches(usage)
    assert batch == {"install": config._read_json(active_ping._state_path())["install"],
                     "events": [{"event": "branch_merged", "count": 1, "day": days[0], "surface": "cli"},
                                {"event": "worker_started", "count": 2, "day": days[0], "surface": "cli"},
                                {"event": "review_run", "count": 1, "day": days[1], "surface": "cli"}]}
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
    assert _batches(usage)[1]["events"] == [{"event": "plan_proposed", "count": 1, "day": days[2], "surface": "cli"}]
    assert not usage_events.spool_path().exists()


def test_a_default_on_count_made_before_the_notice_is_never_sent(ping, tmp_path):
    """On by default, counts start with the notice that tells of them: one
    made before it is never in a later batch."""
    ping.clock.seconds = 12 * 3600.0
    repo = _repo(tmp_path, "a")
    usage_events.count("worker_started", repo)
    ping.app.post(ROUTE, json=seen())
    ping.command()
    ping.drain()
    usage_events.count("review_run", repo)
    _next_day(ping)
    ping.command()
    ping.drain()
    assert [event["event"] for batch in _batches(ping) for event in batch["events"]] == ["review_run"]


@pytest.mark.parametrize("consent_required, commands, on", [
    (True, [("privacy", "on"), ("usage-stats", "on")], True),
    pytest.param(False, [("usage-stats", "off")], False, marks=pytest.mark.variant(
        "the region's default overrode the person's own off")),
    pytest.param(False, [("privacy", "off"), ("privacy", "on")], False, marks=pytest.mark.variant(
        "turning the ping back on brought the counts' default back on")),
])
def test_an_explicit_usage_choice_wins_over_the_region_default(usage, monkeypatch, consent_required, commands, on):
    """The person's choice wins over the region's default either way; and
    turning the ping off turns the counts off, for good: turning the ping
    back on doesn't bring the default back."""
    monkeypatch.setattr(telemetry_region, "consent_required", lambda: consent_required)
    for args in commands:
        usage.command(*args)
    assert usage.app.get(ROUTE).json()["usage_stats"] is on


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
    pytest.param("{not json", marks=pytest.mark.variant("an unreadable repo config counted as on")),
    # Second reviewer (E): a CI job spooled counts that could never go.
    pytest.param("CI", marks=pytest.mark.variant("a CI job's count was spooled"))])
def test_a_repo_that_forces_usage_off_or_cant_be_read_isnt_counted(usage, tmp_path, monkeypatch, settings):
    repo = _repo(tmp_path, "a")
    _repo_config(repo, "config.local.json", settings if isinstance(settings, dict) else {})
    if settings == "CI":
        monkeypatch.setenv("CI", "true")
    elif isinstance(settings, str):
        (repo / ".brindle" / "config.local.json").write_text(settings)
    usage.app.post(ROUTE, json={"usage_stats": True})
    usage_events.count("worker_started", repo)
    assert not usage_events.spool_path().exists()


@pytest.mark.parametrize("scope", [
    pytest.param("repo", marks=pytest.mark.variant("a repo-level disable kept its counts, or purged another repo's")),
    pytest.param("user", marks=pytest.mark.variant("a user-level disable through config kept the spool")),
    pytest.param("repos, lock held", marks=pytest.mark.variant(
        "two air gaps written while the lock was held: one was lost, an unrelated repo's counts went with "
        "them, or the air gap of one whose volume went before the purge was dropped"))])
def test_a_setting_written_off_through_config_purges_at_once(usage, tmp_path, monkeypatch, scope):
    """`brindle config`'s setters (the daemon's settings route included) are
    disables too: the repo's entries, or the whole spool, go at the write."""
    a, b = _repo(tmp_path, "a"), _repo(tmp_path, "b")
    usage.app.post(ROUTE, json={"usage_stats": True})
    usage_events.count("worker_started", a)
    usage_events.count("worker_started", b)
    if scope == "repo":
        config.set_local(a, "usage_stats", False)
        assert list(_spool()[usage.clock.day.isoformat()]) == [str(b)]
    elif scope == "repos, lock held":
        from test_active_ping import under_held_state_lock

        c = _repo(tmp_path, "c")
        usage_events.count("worker_started", c)
        under_held_state_lock(monkeypatch, lambda: config.set_local(a, "airgap", True),
                              lambda: config.set_local(c, "airgap", True))
        shutil.move(a, tmp_path / "unmounted")      # A's volume goes before the purge is carried out
        active_ping.forget_repo_verdicts()
        usage.app.post(ROUTE + "/send")     # the next holder of the lock
        usage.drain()
        assert list(_spool()[usage.clock.day.isoformat()]) == [str(b)]
        assert sorted(usage_events._retained()) == [str(a), str(c)]
    else:
        config.set_user("active_ping", False)
        assert not usage_events.spool_path().exists()


def test_a_count_made_while_a_timed_out_disable_writes_its_switch_is_purged_with_it(usage, monkeypatch):
    """`brindle usage-stats off` misses the lock's deadline and queues its
    purge; before its switch-off reaches the settings file, another process
    takes the lock and counts (the switch still allows it). Once the switch
    is written, that count is purged as the rest: turned back on, the next
    day's batch carries nothing from before the disable."""
    usage.app.post(ROUTE, json={"usage_stats": True})
    disabler = threading.current_thread()
    paused, resume = threading.Event(), threading.Event()
    real = config.update_user

    def update_user(key, change, **kwargs):
        if key == "usage_stats" and threading.current_thread() is not disabler and not paused.is_set():
            paused.set()        # published its purge; its switch-off not written yet
            assert resume.wait(WAIT)
        return real(key, change, **kwargs)

    monkeypatch.setattr(config, "update_user", update_user)
    monkeypatch.setattr(active_ping, "DISABLE_WAIT", 0.0)
    worker = threading.Thread(target=lambda: usage.command("usage-stats", "off"), daemon=True)
    held = os.open(active_ping._state_path().with_suffix(".lock"), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        filelock.acquire(held)
        worker.start()
        reached = paused.wait(WAIT)
    finally:
        os.close(held)
    try:
        assert reached
        usage_events.count("worker_started")      # takes the lock while the switch still allows it
    finally:
        resume.set()
        worker.join(WAIT)
    assert not worker.is_alive() and config.user_settings()["usage_stats"] is False
    usage.command("usage-stats", "on")
    _next_day(usage)
    usage.app.post(ROUTE + "/send")
    usage.drain()
    assert _batches(usage) == []


@pytest.mark.variant("a turn-on that drained while a timed-out disable marked its purge ready missed it, "
                     "and a later holder carried it out over the turn-on")
def test_a_turn_on_while_a_timed_out_disable_finishes_carries_its_purge_out_once(usage, monkeypatch):
    """In a region that requires consent, `brindle privacy off` misses the
    lock's deadline; its switch-off is written, and it is marking its queued
    purge ready just as the app's Settings switch turns the ping back on,
    whose drain carries that purge out (the switch read off). Nothing of it
    is left to carry out again after the turn-on: the consent it gave stands
    and the next day's ping goes, under the id the one forget left."""
    monkeypatch.setattr(telemetry_region, "consent_required", lambda: True)
    assert usage.app.post(ROUTE, json={"enabled": True}).json()["enabled"] is True
    old = config._read_json(active_ping._state_path())["install"]
    paused, resume, advanced = threading.Event(), threading.Event(), threading.Event()
    real_update, real_read = config.update_user, config._read_json
    disabler: list[threading.Thread] = []
    raced: list[bool] = []

    def update_user(key, change, **kwargs):
        result = real_update(key, change, **kwargs)
        if key == "active_ping" and threading.current_thread() in disabler and not paused.is_set():
            paused.set()        # its switch-off written; its purge not yet marked ready
            assert resume.wait(WAIT)
        return result

    def read_json(path, *args, **kwargs):
        data = real_read(path, *args, **kwargs)
        if (Path(path).parent == active_ping._disables_dir() and paused.is_set() and not resume.is_set()
                and getattr(turning_on, "now", False) and active_ping._holding()):
            resume.set()        # the turn-on's drain has read the intent: publication moves on
            raced.append(advanced.wait(WAIT))
        return data

    turning_on, real_turn_on = threading.local(), active_ping.update

    def update(**kwargs):       # the turn-on's own write: its drain is the one raced
        turning_on.now = kwargs.get("enabled") is True
        try:
            return real_turn_on(**kwargs)
        finally:
            turning_on.now = False

    monkeypatch.setattr(config, "update_user", update_user)
    monkeypatch.setattr(config, "_read_json", read_json)
    monkeypatch.setattr(active_ping, "update", update)
    monkeypatch.setattr(active_ping, "DISABLE_WAIT", 0.0)
    real_replace, real_open = os.replace, os.open

    def published(path):        # the disable has marked its purge ready (however it does)
        if threading.current_thread() in disabler and paused.is_set() and \
                Path(path).parent == active_ping._disables_dir():
            advanced.set()

    def replace(src, dst, *args, **kwargs):
        real_replace(src, dst, *args, **kwargs)
        published(dst)

    def open_(path, *args, **kwargs):
        fd = real_open(path, *args, **kwargs)
        published(path)
        return fd

    monkeypatch.setattr(os, "replace", replace)
    monkeypatch.setattr(os, "open", open_)

    def disable():
        try:
            usage.command("privacy", "off")
        finally:
            advanced.set()

    worker = threading.Thread(target=disable, daemon=True)
    disabler.append(worker)
    held = os.open(active_ping._state_path().with_suffix(".lock"), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        filelock.acquire(held)
        worker.start()
        reached = paused.wait(WAIT)
    finally:
        os.close(held)
    try:
        assert reached
        assert usage.app.post(ROUTE, json={"enabled": True}).json()["enabled"] is True    # the Settings switch
    finally:
        resume.set()
        worker.join(WAIT)
    assert not worker.is_alive() and raced == [True]
    _next_day(usage)
    usage.app.post(ROUTE + "/send")
    usage.drain()
    new = config._read_json(active_ping._state_path())["install"]
    assert _forgets(usage) == [{"install": old}]
    assert [json.loads(body)["install"] for _, _, path, body, _ in usage.requests if path.endswith("/active")] == [new]


@pytest.mark.variant("purging an unregistered repo's counts must preserve its veto until a later send sees it clear")
def test_a_repo_known_only_by_its_counts_keeps_its_air_gap_once_they_are_purged(usage, tmp_path):
    """Repo A is known to the daemon only because it counted; an air gap
    written to it purges its counts, and still turns every daemon send off:
    the app's ping, a funnel step, B's usage batch. Once A's air gap clears,
    the daemon's next send (a funnel step's, a while later) goes and retires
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
    usage.drain()       # the step's send, a while later
    assert [path.rsplit("/", 1)[1] for _, _, path, _, _ in usage.requests] == ["funnel"]
    assert usage_events.spool_roots() == {str(b)}       # A retired; B's counts wait for the app's send
    _repo_config(a, "config.json", {"airgap": True})
    _next_day(usage)
    usage.app.post(ROUTE + "/send")
    usage.drain()
    assert [path.rsplit("/", 1)[1] for _, _, path, _, _ in usage.requests] == ["funnel", "active", "usage"]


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
    [batch] = _batches(usage)
    assert batch["events"] == [{"event": "worker_started", "count": 1, "day": day, "surface": "cli"}]
    assert not usage_events.spool_path().exists()


@pytest.mark.variant("the usage opt-out must persist immediately while the spool purge waits for the in-flight batch")
def test_turning_usage_off_waits_for_a_flush_in_flight_then_purges(usage, tmp_path, monkeypatch):
    """The disable asks for the dispatch lock while the batch's request is
    on its way: it waits (only its sticky opt-out written, nothing purged), and once the
    answer is in it turns usage off and purges the spool, in that order. The
    state's lock is free meanwhile: a count isn't held up."""
    repo = _repo(tmp_path, "a")
    usage.command("usage-stats", "on")
    usage_events.count("milestone_checked", repo)
    _next_day(usage)
    usage_events.count("milestone_checked", repo)       # today's: waits in the spool
    order = []
    posting, release, asked = threading.Event(), threading.Event(), threading.Event()
    real_locked, real_purge = active_ping._locked, usage_events.purge_disabled_locked

    @contextmanager
    def locked(path, *, blocking=False, until=None):
        if blocking and threading.current_thread() is off and path == active_ping._dispatch_path():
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
        with real_locked(path, blocking=blocking, until=until):
            yield

    def purge(**kwargs):
        order.append("purged")
        real_purge(**kwargs)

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
    # The flush holds the dispatch lock through its POST: the disable can't
    # have purged, though its sticky opt-out is on disk already (written
    # before it waits on any lock); a count isn't held up.
    usage_events.count("milestone_checked", repo)
    assert off.is_alive() and not usage_events.opted_in() and order == ["posted"]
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


@pytest.mark.parametrize("first", [
    pytest.param(None, marks=pytest.mark.variant("a batch went for an id no ping had claimed")),
    pytest.param(503, marks=pytest.mark.variant("a batch went once its id's ping was claimed, though it failed")),
    pytest.param(ConnectionResetError(), marks=pytest.mark.variant(
        "a batch went once its id's ping was claimed, though it was lost"))])
def test_a_batch_waits_for_an_answered_ping_of_its_id(usage, tmp_path, first):
    """`brindle privacy forget` gives the install a new id: its counts wait
    until a ping of that id is answered with a 2xx, then go with it; a ping
    that failed or was lost (its day claimed all the same) doesn't do."""
    repo = _repo(tmp_path, "a")
    usage.command("usage-stats", "on")
    usage.command("privacy", "forget")
    usage_events.count("worker_started", repo)
    _next_day(usage)
    assert usage_events.flush() is False and _batches(usage) == []
    if first is not None:
        usage.replies["/active"] = first
        usage.command()
        usage.drain()
        assert len(usage.requests) == 2 and _batches(usage) == []       # the forget, the failed ping
        assert usage_events.flush() is False
        usage.replies.pop("/active")
        _next_day(usage)
    usage.command()
    usage.drain()
    [batch] = _batches(usage)
    assert batch["install"] == config._read_json(active_ping._state_path())["install"]


def test_a_switch_off_forget_waits_while_a_repo_known_only_by_its_counts_is_air_gapped(usage, tmp_path):
    """A, outside the daemon's registry, is known only because its counts
    were purged when it was air-gapped (usage_airgap_roots). The app's
    switch-off purges that record with the spool, yet A's air gap still
    holds the forget request it sends, then and on each later day, until
    the air gap clears; then the request goes, and the air gap kept for it
    goes too."""
    a = _repo(tmp_path, "a")
    usage.app.post(ROUTE, json={"usage_stats": True})
    usage_events.count("worker_started", a)
    config.set_local(a, "airgap", True)
    old = config._read_json(active_ping._state_path())["install"]
    usage.app.post(ROUTE, json={"enabled": False})
    state = config._read_json(active_ping._state_path())
    assert usage_events.AIRGAP_ROOTS not in state and usage_events.spool_roots() == set()
    assert usage.requests == [] and state["forget_pending"] == [{"install": old, "base": BASE}]
    _next_day(usage)
    usage.app.post(ROUTE + "/send")
    usage.drain()
    assert usage.requests == []
    config.set_local(a, "airgap", False)
    _next_day(usage)
    usage.app.post(ROUTE + "/send")
    usage.drain()
    assert _forgets(usage) == [{"install": old}]
    assert not {"forget_pending", active_ping.FORGET_VETO} & set(config._read_json(active_ping._state_path()))


@pytest.mark.variant("finishing an older deletion must preserve the veto for the new deletion queued by switch-off")
def test_an_older_forget_finishing_during_a_switch_off_keeps_the_air_gap_kept_for_it(usage, tmp_path, monkeypatch):
    """An older id's forget dispatch has had its answer, and not yet written
    what is left, when the switch-off purges a repo known only by its counts
    (A, air-gapped) and queues the current id's forget. That older dispatch
    finishing after must not drop the air gap kept for the new request."""
    a = _repo(tmp_path, "a")
    usage.app.post(ROUTE, json={"usage_stats": True})
    first = config._read_json(active_ping._state_path())["install"]
    usage.replies["/forget"] = 503
    usage.command("privacy", "forget")          # the first id's forget waits
    usage.app.post(ROUTE + "/send")             # the new id's ping
    usage.drain()
    second = config._read_json(active_ping._state_path())["install"]
    _next_day(usage)
    usage.replies["/forget"] = 204
    answered, purged = threading.Event(), threading.Event()
    real_send, real_purge = active_ping._send_forget, active_ping._purge_usage

    def send(*args, **kwargs):
        status = real_send(*args, **kwargs)
        if threading.current_thread() is older:
            # Answered, before it writes what is left: the switch-off goes first.
            answered.set()
            assert purged.wait(WAIT), "the switch-off never purged"
        return status

    def purge(*args, **kwargs):
        real_purge(*args, **kwargs)
        if threading.current_thread().name == "switch-off":
            purged.set()

    monkeypatch.setattr(active_ping, "_send_forget", send)
    monkeypatch.setattr(active_ping, "_purge_usage", purge)
    older = threading.Thread(target=active_ping.send_forgets, kwargs={"app": True})
    older.start()
    assert answered.wait(WAIT), "the older forget never went"
    usage_events.count("worker_started", a)
    config.set_local(a, "airgap", True)
    off = threading.Thread(target=active_ping.forget, kwargs={"turn_off": True, "app": True}, name="switch-off")
    off.start()
    off.join(WAIT)
    older.join(WAIT)
    assert not off.is_alive() and not older.is_alive()
    state = config._read_json(active_ping._state_path())
    assert _forgets(usage) == [{"install": first}] * 2      # the 503, then the older dispatch's
    assert state["forget_pending"] == [{"install": second, "base": BASE}]
    assert state[active_ping.FORGET_VETO] == [str(a)]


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


def _lock_free() -> bool:
    """Whether another holder could take the state's lock now."""
    fd = os.open(active_ping._state_path().with_suffix(".lock"), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        filelock.acquire(fd, blocking=False)
    except BlockingIOError:
        return False
    else:
        filelock.release(fd)
        return True
    finally:
        os.close(fd)


@pytest.mark.parametrize("route", [
    pytest.param("/usage", marks=pytest.mark.variant("usage connect and response must leave the spool's state lock free")),
    pytest.param("/funnel", marks=pytest.mark.variant("the separate funnel sender must also leave the state lock free")),
])
def test_no_send_waits_on_the_network_holding_the_state_lock(usage, tmp_path, route):
    """A usage batch or a funnel step connects (the name lookup included)
    and waits for its answer with the state's lock let go: a count made
    while the backend is slow goes through at once, and a disable waits for
    that one request only, then goes."""
    frees, done = [], []
    usage.command("usage-stats", "on")
    if route == "/usage":
        usage_events.count("worker_started", _repo(tmp_path, "a"))
        _next_day(usage)
    else:
        usage.app.post(ROUTE + "/funnel", json={"step": "signed_in"})
        usage.clock.seconds += active_ping.APP_DELAY[1]

    def answer():
        frees.append(_lock_free())
        if done:
            return
        counting = threading.Thread(target=usage_events.count, args=("review_run",))
        counting.start()
        counting.join(WAIT)
        done.append(not counting.is_alive())
        turning_off.start()

    turning_off = threading.Thread(target=active_ping.update, kwargs={"usage_stats": False})
    usage.hooks["connect"] = lambda: frees.append(_lock_free())
    usage.hooks["response"] = answer
    if route == "/usage":
        assert usage_events.flush() is True
    else:
        assert active_ping.send_funnel() == 1
    assert [path.rsplit("/", 1)[1] for _, _, path, _, _ in usage.requests] == [route[1:]]
    turning_off.join(WAIT)
    assert frees == [True, True] and done == [True]
    assert not turning_off.is_alive() and usage_events.opted_in() is False


@pytest.mark.parametrize("unknown, off_reason", [
    ("doesn't answer", "repo_unreachable"),
    # Re-review 2, blocker 3: the reason travels with the repo's verdict.
    pytest.param("malformed settings", "repo_unreadable", marks=pytest.mark.variant(
        "a repo config that couldn't be parsed was reported as an air gap")),
])
def test_a_registered_repo_that_doesnt_answer_holds_every_app_send(usage, tmp_path, monkeypatch, unknown, off_reason):
    """A registered repo on a network mount that doesn't answer, or whose
    settings can't be parsed, is unknown: a read is given
    active_ping.REPO_READ_LIMIT, never waited on, and its air gap fails
    closed: the app's ping, usage batch and the forget its switch-off asks
    for all stay home, and the status says why."""
    from brindle.db import DB

    hung, other = _repo(tmp_path, "hung"), _repo(tmp_path, "other")
    usage.command("usage-stats", "on")
    for root in (hung, other):
        usage_events.count("worker_started", root)
    db = DB()
    db.conn.execute("PRAGMA foreign_keys = OFF")
    from test_active_ping import KNOWN_BY

    db.conn.execute(KNOWN_BY["workspaces"], (str(hung),))
    db.conn.commit()
    db.conn.close()
    unblock = threading.Event()
    real_settings = active_ping._folder_settings

    def settings(folder):
        if folder == hung:
            unblock.wait(WAIT)
        return real_settings(folder)

    if unknown == "doesn't answer":
        monkeypatch.setattr(active_ping, "_folder_settings", settings)
        # Short only where the read hangs: a broken file read on a slow runner must not time out too.
        monkeypatch.setattr(active_ping, "REPO_READ_LIMIT", 0.05)
    else:
        (hung / ".brindle").mkdir(exist_ok=True)
        (hung / ".brindle" / "config.local.json").write_text('{"airgap": fal')
    _next_day(usage)
    try:
        usage.app.post(ROUTE + "/send")
        usage.drain()
        status = usage.app.get(ROUTE).json()
        off = usage.app.post(ROUTE, json={"active_ping": False}).json()
    finally:
        unblock.set()
    assert usage.requests == []
    assert (status["enabled"], status["active_ping"], status["off_reason"]) == (False, True, off_reason)
    # Held by a repo whose air gap is unknown, not by an air gap it was read to have.
    assert (off["forget_pending"], off["forget_blocked"]) == (True, "repo_unreadable")
    assert config._read_json(active_ping._state_path())["forget_pending"]


@pytest.mark.parametrize("kept", [
    pytest.param("read", marks=pytest.mark.variant("a registered repo disappearing after a daemon read must retain its veto")),
    pytest.param("an older form", marks=pytest.mark.variant(
        "a verdict kept as a bare true (before reads carried their order) was taken for no air gap")),
    pytest.param("read over a clock-ordered no", marks=pytest.mark.variant(
        "a no kept under the wall clock's order outranked the newer read that saw the air gap")),
    pytest.param("read by a command", marks=pytest.mark.variant(
        "a repo only a command read (in its folder) before its volume went was taken for no air gap")),
    pytest.param("an empty mount point", marks=pytest.mark.variant(
        "the empty folder an unmounted volume leaves replaced the kept air gap with a no")),
])
def test_a_registered_repo_whose_folder_is_gone_keeps_its_last_air_gap(usage, tmp_path, monkeypatch, kept):
    """A registered repo read as air-gapped, by the daemon or by a command
    run in it, whose folder then goes away (an unmounted volume, or the
    empty mount point it leaves) still holds the app's sends: its last
    verdict is kept, in whichever form it was kept, never taken for "no air
    gap"."""
    from brindle.db import DB
    from test_active_ping import KNOWN_BY

    gapped = _repo(tmp_path, "gapped")
    db = DB()
    db.conn.execute("PRAGMA foreign_keys = OFF")
    db.conn.execute(KNOWN_BY["workspaces"], (str(gapped),))
    db.conn.commit()
    db.conn.close()
    if kept == "an older form":
        config._replace_json(active_ping._kept_airgaps_path(), {str(gapped): True})
    elif kept == "read by a command":
        _repo_config(gapped, "config.local.json", {"airgap": True})
        monkeypatch.chdir(gapped)
        _next_day(usage)        # a command with a ping due reads its folder's repo config
        usage.command()
        monkeypatch.chdir(tmp_path)
    else:
        if kept == "read over a clock-ordered no":      # kept by the earlier form, ordered by the wall clock's ns
            config._replace_json(active_ping._kept_airgaps_path(),
                                 {str(gapped): {"airgap": False, "read_at": 1_800_000_000_000_000_000}})
        _repo_config(gapped, "config.json", {"airgap": True})
        assert usage.app.get(ROUTE).json()["off_reason"] == "repo_airgap"
    shutil.move(gapped, tmp_path / "unmounted")
    if kept == "an empty mount point":
        gapped.mkdir()
    active_ping.forget_repo_verdicts()
    sent = len(usage.requests)
    usage.app.post(ROUTE + "/send")
    usage.drain()
    assert usage.requests[sent:] == []
    assert usage.app.get(ROUTE).json()["off_reason"] == "repo_airgap"


def test_an_older_read_finishing_late_never_replaces_the_kept_air_gap(usage, tmp_path, monkeypatch):
    """Two reads of a repo overlap: the older one saw no air gap but finishes
    only after a newer one saw the air gap set meanwhile. The verdict kept
    for when the folder is gone is the newer read's."""
    root = _repo(tmp_path, "repo")
    real = active_ping._folder_airgapped
    observed, finish = threading.Event(), threading.Event()

    def airgapped(folder):
        verdict = real(folder)
        if threading.current_thread() is older:
            observed.set()
            assert finish.wait(WAIT), "the test never let the older read finish"
        return verdict

    monkeypatch.setattr(active_ping, "_folder_airgapped", airgapped)
    older = threading.Thread(target=active_ping._root_airgapped, args=(root,))
    older.start()
    try:
        assert observed.wait(WAIT), "the older read never looked"
        _repo_config(root, "config.json", {"airgap": True})
        assert active_ping._root_airgapped(root) is True
    finally:
        finish.set()
        older.join(WAIT)
    shutil.move(root, tmp_path / "unmounted")
    assert active_ping._root_airgapped(root) is True


@pytest.mark.variant("wall-clock rollback must not make the older read override the newer air gap")
def test_a_read_after_the_clock_went_back_still_replaces_the_kept_air_gap(tmp_path, monkeypatch):
    """The wall clock goes back between two reads of a repo (an NTP step): the
    later read, which saw the air gap set, is still the one kept for when the
    folder is gone."""
    root = _repo(tmp_path, "repo")
    wall = iter([2_000_000_000_000_000_000] + [1_000_000_000_000_000_000] * 2)
    monkeypatch.setattr(active_ping.time, "time_ns", lambda: next(wall))
    assert active_ping._root_airgapped(root) is False
    _repo_config(root, "config.json", {"airgap": True})
    assert active_ping._root_airgapped(root) is True
    shutil.move(root, tmp_path / "unmounted")
    assert active_ping._root_airgapped(root) is True


@pytest.mark.parametrize("limit", [
    pytest.param("full", marks=pytest.mark.variant("a repo worker still running past the full read limit must be reused as unreachable")),
    pytest.param("the request's budget", marks=pytest.mark.variant(
        "a read cut short by its request's deadline wasn't stuck until the full limit, so another started")),
])
def test_a_repo_read_still_stuck_starts_no_other_for_that_repo(monkeypatch, limit):
    """A repo read past its limit (a mount that doesn't answer), the full one
    or what was left of its request's deadline, is left running; while it is,
    a later read of that repo is Unreachable at once, with no thread of its
    own: requests never pile up a thread each."""
    clock = _Clock(active_ping.time)
    monkeypatch.setattr(active_ping, "time", clock)
    if limit == "full":
        monkeypatch.setattr(active_ping, "REPO_READ_LIMIT", 0.05)
    calls, unblock = [], threading.Event()

    def read(root):
        calls.append(root)
        unblock.wait(WAIT)
        return False

    try:
        if limit != "full":
            active_ping._held.read_until = clock.monotonic() + 0.05
        try:
            with pytest.raises(active_ping.Unreachable):
                active_ping._read_repo(read, "/Volumes/gone")
        finally:
            active_ping._held.read_until = None
        clock.ahead += 0.5      # well within the full limit, well past the request's
        with pytest.raises(active_ping.Unreachable):
            active_ping._read_repo(read, "/Volumes/gone")
    finally:
        unblock.set()
        for thread in threading.enumerate():
            if thread.name == "brindle-repo-read":
                thread.join(WAIT)
    assert calls == ["/Volumes/gone"]


def _on_lock(monkeypatch, dispatch=None, state=None):
    """Run ``dispatch`` as the send asks for the dispatch lock, and ``state``
    as it asks for the state's lock while holding that one (never the
    claim's, taken before)."""
    real_locked = active_ping._locked
    holding = []

    @contextmanager
    def locked(path, **kwargs):
        if path == active_ping._dispatch_path():
            if dispatch is not None:
                dispatch()      # while this send waits for it
            holding.append(path)
        elif path == active_ping._state_path() and holding and state is not None:
            state()             # while this send, holding the dispatch lock, waits for it
        try:
            with real_locked(path, **kwargs):
                yield
        finally:
            if path == active_ping._dispatch_path():
                holding.pop()

    monkeypatch.setattr(active_ping, "_locked", locked)
    return holding


@pytest.mark.parametrize("when", [
    pytest.param("connect", marks=pytest.mark.variant("a repo opt-out during connect must veto the entire pending batch")),
    pytest.param("dispatch lock", marks=pytest.mark.variant(
        "a repo that turned usage off while the batch waited for the dispatch lock (after its last read)")),
    pytest.param("state lock", marks=pytest.mark.variant(
        "a repo that turned usage off while the batch waited for the state's lock (after the dispatch lock's read)")),
])
def test_a_repo_that_turns_usage_off_while_the_batch_goes_keeps_it_home(usage, tmp_path, monkeypatch, when):
    """Each repo the batch's counts came from is read again once connected,
    and once more holding the dispatch and the state's locks, just before the
    check: one whose config turned usage off meanwhile (while it connected,
    or while it waited behind another send for either lock) keeps the whole
    batch home."""
    repo = _repo(tmp_path, "a")
    usage.command("usage-stats", "on")
    usage_events.count("worker_started", repo)
    _next_day(usage)

    def opt_out():
        _repo_config(repo, "config.local.json", {"usage_stats": False})

    if when == "connect":
        usage.hooks["connect"] = opt_out
    elif when == "dispatch lock":
        _on_lock(monkeypatch, dispatch=opt_out)
    else:
        _on_lock(monkeypatch, state=opt_out)
    usage_events.flush()
    assert _batches(usage) == []


class _Clock:
    """The time module, with a monotonic clock a test can move on."""

    def __init__(self, real):
        self.real, self.ahead = real, 0.0

    def monotonic(self):
        return self.real.monotonic() + self.ahead

    def __getattr__(self, name):
        return getattr(self.real, name)


@pytest.mark.parametrize("first", [
    pytest.param("refuses", marks=pytest.mark.variant("a definite repo refusal must short-circuit without reading the rest of the batch")),
    pytest.param("spends the deadline", marks=pytest.mark.variant(
        "the last check gave each repo a full read limit past the request's own deadline")),
])
def test_the_batchs_last_check_stops_at_the_first_repo_that_refuses_or_runs_out_of_time(
        usage, tmp_path, monkeypatch, first):
    """Under the locks, the batch's repos are read in turn within what is
    left of the request's deadline: the first that refuses, or one read
    once that deadline is spent, holds the batch, and the rest are never
    read (no slow repo after another keeps a disable waiting)."""
    a, b = _repo(tmp_path, "a"), _repo(tmp_path, "b")
    usage.command("usage-stats", "on")
    usage_events.count("worker_started", a)
    usage_events.count("worker_started", b)
    _next_day(usage)
    clock = _Clock(active_ping.time)
    monkeypatch.setattr(active_ping, "time", clock)
    real_read = usage_events._repo_allows
    read_last = []

    def read(root):
        if holding:
            read_last.append(Path(root).name)
            if first == "spends the deadline":
                clock.ahead += 2 * active_ping.NETWORK_DEADLINE     # this one read took it all
        return real_read(root)

    monkeypatch.setattr(usage_events, "_repo_allows", read)

    def opt_out():
        if first == "refuses":
            _repo_config(a, "config.local.json", {"usage_stats": False})

    holding = _on_lock(monkeypatch, dispatch=opt_out)
    usage_events.flush()
    assert (_batches(usage), read_last) == ([], ["a"])


def test_a_count_under_a_repo_that_doesnt_answer_is_lost_not_waited_for(usage, tmp_path, monkeypatch):
    """Collecting a count finds the repo's main root and reads its config in
    one read given active_ping.REPO_READ_LIMIT: a lookup stalled on a mount
    that doesn't answer loses that count, and holds nothing up."""
    hung, other = _repo(tmp_path, "hung"), _repo(tmp_path, "other")
    usage.command("usage-stats", "on")
    unblock = threading.Event()
    real_root = usage_events.main_root

    def main_root(path):
        if Path(path) == hung:
            unblock.wait(WAIT)
        return real_root(path)

    monkeypatch.setattr(usage_events, "main_root", main_root)
    read_limit = active_ping.REPO_READ_LIMIT
    monkeypatch.setattr(active_ping, "REPO_READ_LIMIT", 0.05)
    try:
        counting = threading.Thread(target=usage_events.count, args=("worker_started", hung))
        counting.start()
        counting.join(WAIT / 2)
        assert not counting.is_alive()
        # The short limit is for the stalled repo only: under it a healthy repo read on a busy machine is lost too.
        monkeypatch.setattr(active_ping, "REPO_READ_LIMIT", read_limit)
        usage_events.count("worker_started", other)
    finally:
        unblock.set()
    assert usage_events.spool_roots() == {str(other)}


def test_a_kept_air_gapped_root_stalled_on_its_lookup_holds_no_count_up(usage, tmp_path, monkeypatch):
    """A root kept for its air gap is looked at again before each of the
    daemon's sends, to retire it once the air gap clears: that read is made
    holding no lock, so while it is stalled on a mount that doesn't answer a
    count goes through at once; the root stays kept until it is known clear."""
    kept, other = _repo(tmp_path, "kept"), _repo(tmp_path, "other")
    usage.command("usage-stats", "on")
    path = active_ping._state_path()
    config._replace_json(path, {**config._read_json(path), usage_events.AIRGAP_ROOTS: [str(kept)]})
    looking, unblock = threading.Event(), threading.Event()
    real_airgapped = active_ping._root_airgapped

    def airgapped(root):
        if Path(root) == kept:
            looking.set()
            unblock.wait(WAIT)
        return real_airgapped(root)

    monkeypatch.setattr(active_ping, "_root_airgapped", airgapped)
    monkeypatch.setattr(active_ping, "REPO_READ_LIMIT", WAIT)
    flushing = threading.Thread(target=usage_events.flush, kwargs={"app": True})
    flushing.start()
    try:
        assert looking.wait(WAIT), "the kept root was never looked at"
        counting = threading.Thread(target=usage_events.count, args=("worker_started", other))
        counting.start()
        counting.join(WAIT / 2)
        assert not counting.is_alive() and str(other) in usage_events.spool_roots()
    finally:
        unblock.set()
        flushing.join(WAIT)
    assert not flushing.is_alive()


@pytest.mark.variant("a prune's stale clear verdict must not retire an air gap renewed while it reads another repo")
def test_a_root_air_gapped_again_while_a_prune_reads_stays_kept(usage, tmp_path, monkeypatch):
    """A prune reads kept root A as cleared and is still reading B when A,
    counted meanwhile, is air-gapped again and its counts purged: A's veto
    is renewed then, and the prune, weighed on its earlier read, retires
    only the retention it saw, so A stays known to the daemon (its last
    record once its counts are gone) and its air gap keeps turning sends off."""
    a, b = _repo(tmp_path, "a"), _repo(tmp_path, "b")
    usage.command("usage-stats", "on")
    path = active_ping._state_path()
    config._replace_json(path, {**config._read_json(path), usage_events.AIRGAP_ROOTS: [str(a), str(b)],
                                "usage_airgap_kept": {str(a): "seen-a", str(b): "seen-b"}})     # AIRGAP_KEPT
    reading_b, unblock = threading.Event(), threading.Event()
    real_airgapped = active_ping._root_airgapped

    def airgapped(root):
        if Path(root) == b:
            reading_b.set()
            unblock.wait(WAIT)
        return real_airgapped(root)

    monkeypatch.setattr(active_ping, "_root_airgapped", airgapped)
    pruning = threading.Thread(target=usage_events.prune_retained)
    pruning.start()
    try:
        assert reading_b.wait(WAIT), "the prune never read B"
        usage_events.count("worker_started", a)     # A read as cleared: it counts
        config.set_local(a, "airgap", True)         # then air-gapped again: its counts purged
    finally:
        unblock.set()
        pruning.join(WAIT)
    assert not pruning.is_alive()
    assert str(a) in usage_events._retained() and str(a) in usage_events.spool_roots()


def test_a_repo_purge_stalled_on_its_lookup_holds_nothing_up(usage, tmp_path, monkeypatch):
    """A repo-level disable (its setting written) finds the repo's main root
    and its air gap before it takes any lock: while that lookup is stalled
    on a mount that doesn't answer, a count and a user-level disable go
    through at once."""
    hung, other = _repo(tmp_path, "hung"), _repo(tmp_path, "other")
    usage.command("usage-stats", "on")
    looking, unblock = threading.Event(), threading.Event()
    real_root = usage_events.main_root

    def main_root(path):
        if Path(path) == hung:
            looking.set()
            unblock.wait(WAIT)
        return real_root(path)

    monkeypatch.setattr(usage_events, "main_root", main_root)
    purging = threading.Thread(target=active_ping.purge_after_disable, args=("airgap", hung))
    purging.start()
    try:
        assert looking.wait(WAIT), "the purge never looked the repo up"
        counting = threading.Thread(target=usage_events.count, args=("worker_started", other))
        counting.start()
        counting.join(WAIT / 2)
        assert not counting.is_alive() and usage_events.spool_roots() == {str(other)}
        turning_off = threading.Thread(target=active_ping.update, kwargs={"usage_stats": False})
        turning_off.start()
        turning_off.join(WAIT / 2)
        assert not turning_off.is_alive() and not usage_events.spool_path().exists()
    finally:
        unblock.set()
        purging.join(WAIT)
    assert not purging.is_alive()
