"""Check runs share the machine (a queue with a few slots), a run far past
its last duration is reported, and stale or redundant runs give up."""
import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from pathlib import Path
from types import SimpleNamespace

import pytest

from conftest import full_text, sh
from portable import hold
from brindle import agents, autopilot, cli, gates, workspaces
from brindle.config import load_repo_config
from brindle.db import DB, Agent


def add(db, ws, agent_id, mode, profile="developer", parent=None, status="idle", result=None, **kw):
    db.add_agent(Agent(agent_id, ws.id, profile, "claude", parent, mode, status, "@0", result,
                       time.time(), **kw))


def branch(db, repo, name):
    ws = workspaces.create(db, str(repo), name).workspace
    (Path(ws.path) / f"{name}.py").write_text("x = 1\n")
    sh("git add -A && git commit -qm work", Path(ws.path))
    return ws


def inbox(db, agent_id):
    return [full_text(db, agent_id, r["body"]) for r in db.conn.execute(
        "SELECT body FROM inbox WHERE agent_id=? AND COALESCE(held,0)=0 ORDER BY id", (agent_id,))]


def configure(repo, **values):
    (repo / ".brindle").mkdir(exist_ok=True)
    (repo / ".brindle" / "config.json").write_text(json.dumps(values))


@pytest.fixture
def session(db, repo, monkeypatch):
    """A busy supervisor in the checkout and a worker's branch with a commit."""
    root = workspaces.adopt_root(db, str(repo))
    add(db, root, "boss", "interactive", "supervisor", status="processing")
    ws = branch(db, repo, "feat")
    add(db, ws, "w1", "assign", parent="boss", status="done", result="did it")
    monkeypatch.setattr(agents, "is_alive", lambda a, panes=None: a.id == "boss")
    return root, ws


class Meter:
    """Counts how many bodies run at once."""

    def __init__(self, hold=0.15):
        self.hold, self.now, self.peak, self.lock = hold, 0, 0, threading.Lock()

    def __call__(self, *a, **kw):
        with self.lock:
            self.now += 1
            self.peak = max(self.peak, self.now)
        time.sleep(self.hold)
        with self.lock:
            self.now -= 1
        return True, "ok"


def in_threads(n, target):
    threads = [threading.Thread(target=target, args=(i,)) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    assert not any(t.is_alive() for t in threads)


# -- the queue ---------------------------------------------------------------------


@pytest.mark.parametrize("limit", [2])
def test_at_most_limit_runs_hold_a_slot_at_once(brindle_home, monkeypatch, limit):
    monkeypatch.setattr(gates, "SLOT_POLL", 0.01)
    meter = Meter(hold=0.1)

    def run(_i):
        with gates._check_slot(limit):
            meter()

    in_threads(4, run)
    assert meter.peak == limit


@pytest.mark.parametrize("second_scope", [
    "setup B",
    pytest.param(None, marks=pytest.mark.variant("an ordinary gate waits for an opted-in report check")),
])
def test_check_cache_scopes_share_the_command_lock(db, session, monkeypatch, second_scope):
    _, ws = session
    first_running = threading.Event()
    release_first = threading.Event()
    first_finished = threading.Event()
    second_started_before_finish = []
    monkeypatch.setattr(gates, "SLOT_POLL", 0)

    def run_command(db, ws, cmd, env, *args, **kwargs):
        if env["RUN"] == "first":
            first_running.set()
            assert release_first.wait(4)
            return False, "first failed"
        second_started_before_finish.append(not first_finished.is_set())
        return True, "second passed"

    monkeypatch.setattr(gates, "_run_queued", run_command)

    def first_check():
        local = DB(db.path)
        try:
            return gates.run_checked(local, ws, "suite", {"RUN": "first"}, 10, full=True, cache_scope="setup A")
        finally:
            local.conn.close()
            first_finished.set()

    with ThreadPoolExecutor(max_workers=1) as pool:
        first = pool.submit(copy_context().run, first_check)

        def wait_for_holder():
            release_first.set()
            assert first.result(4) == (False, "first failed")
            return False

        try:
            assert first_running.wait(4)
            second = gates.run_checked(db, ws, "suite", {"RUN": "second"}, 10, full=True,
                                       cache_scope=second_scope, cancel=wait_for_holder)
        finally:
            release_first.set()

    assert second == (True, "second passed")
    assert second_started_before_finish == [False]


@pytest.mark.variant("#186 starvation race: unlike slot-limit/shared-queue tests, a reported review must precede later arrivals")
def test_a_reported_branch_is_checked_in_turn_however_many_runs_arrive_after(db, session, repo,
                                                                            monkeypatch):
    # #186: with one slot, the review a report started waited 30 min on a
    # 3-second check while runs queued after it kept taking the slot.
    from test_reviewer_dedupe import run_helper

    root, ws = session
    configure(repo, checks=["suite"], check_concurrency=1, review_profile="reviewer")
    monkeypatch.setattr(gates, "SLOT_POLL", 0.2)
    helpers, order = [], []
    monkeypatch.setattr(agents, "_detach", helpers.append)
    monkeypatch.setattr(cli, "_helper_db", DB)
    monkeypatch.setattr(autopilot, "run_check", lambda *a, **kw: (order.append("review"), (True, ""))[1])
    monkeypatch.setattr(agents, "spawn", lambda db_, ws_, profile, **kw: Agent(
        "rev1", ws_.id, profile, "claude", "boss", "review", "starting", "@0", None, time.time()))
    polling, seen = threading.Condition(), set()

    def poll(seconds):   # a run waiting for a free slot: say which, then wait as before
        with polling:
            seen.add(threading.current_thread().name)
            polling.notify_all()
        threading.Event().wait(seconds)

    monkeypatch.setattr(gates, "time", SimpleNamespace(time=time.time, monotonic=time.monotonic, sleep=poll))

    def waiting(name):
        with polling:
            assert polling.wait_for(lambda: name in seen, timeout=10)

    def queued_after_the_report():
        with gates._check_slot(1):
            order.append("queued after the report")

    with gates._check_slot(1):   # another branch's checks hold the only slot
        agents.report_result(db, "w1", "done")
        other = threading.Thread(target=queued_after_the_report, name="other")
        other.start()
        waiting("other")
        [argv] = [a for a in helpers if "_review-after-checks" in a]
        review = threading.Thread(target=run_helper, args=(ws, argv), name="review")
        review.start()
        waiting("review")
    with gates._check_slot(1):   # a run that comes as the slot frees, while the others sleep
        order.append("arrived last")
    for t in (other, review):
        t.join(timeout=30)
    assert order == ["review", "queued after the report", "arrived last"]


@pytest.mark.variant("regression for #169: main's fixed default of 2 fails it")
def test_an_unset_check_concurrency_follows_the_host_size(repo, brindle_home, monkeypatch):
    # #169: with no check_concurrency in any config, a small host gets fewer slots than a big one
    from brindle import config

    def host(cores, gb):
        monkeypatch.setattr(config.os, "cpu_count", lambda: cores)
        monkeypatch.setattr(config, "_memory_gb", lambda: gb)     # Windows reads its memory another way
        return load_repo_config(str(repo)).check_concurrency

    assert host(2, 4) == 2
    assert host(16, 64) > host(2, 4)


def test_check_timeout_kills_group(monkeypatch):
    killed, kw = [], {}

    class Hung:
        stdin = stdout = stderr = None   # a real Popen's, with no pipes asked for (spawn.start reads stdin)

        def communicate(self, timeout=None):
            if not killed:
                raise autopilot.subprocess.TimeoutExpired("suite", timeout)
            return "", ""

    monkeypatch.setattr(autopilot.subprocess, "Popen", lambda cmd, **k: (kw.update(k), Hung())[1])
    monkeypatch.setattr(autopilot, "_kill_group", killed.append)
    assert not autopilot.run_check("suite", ".", {}, 5)[0]
    assert kw["start_new_session"] and len(killed) == 1


def test_a_timeout_reruns_once_then_reads_as_a_timeout_not_a_failure(db, repo, monkeypatch):
    ws = branch(db, repo, "one")
    runs = []

    def run(cmd, cwd, env, timeout, **kw):
        runs.append(cmd)
        return False, f"$ {cmd}\n(timed out after {timeout}s)"

    monkeypatch.setattr(autopilot, "run_check", run)
    configure(repo, pre_commit=False)
    cfg = load_repo_config(str(repo))
    cfg.checks = ["suite", "later"]
    summary = gates.check_summary(db, ws, cfg)
    assert len(runs) == 2   # the run, and its one rerun
    assert gates.summary_timed_out(summary) and not gates.summary_failed(summary)
    assert "SKIP `later`" in summary   # an unfinished check is never taken as a pass
    r = gates.run(db, ws, cfg, review_required=False)
    assert not r.ok
    results = iter([(False, "(timed out after 5s)"), (True, "ok")])   # room came back: the rerun passes
    monkeypatch.setattr(autopilot, "run_check", lambda *a, **k: next(results))
    assert gates._run_queued(db, ws, "suite", {}, 5) == (True, "ok")


def test_the_wait_for_room_is_bounded(db, repo, monkeypatch):
    from brindle import spawn

    ws = branch(db, repo, "one")
    monkeypatch.setattr(spawn, "check_no_room", lambda root=None: "load")
    monkeypatch.setattr(gates, "ROOM_WAIT_MAX", 0.0)
    with gates._room_for_check(ws):   # never has room, still returns
        pass


# -- a run far past its last duration ------------------------------------------------


def test_a_run_far_past_its_last_duration_is_reported_to_the_supervisor(db, session, monkeypatch):
    root, ws = session
    monkeypatch.setattr(gates, "SLOW_MIN_EXTRA", 0.0)
    db.set_check_duration(ws.repo_root, "suite", 0.05)
    monkeypatch.setattr(autopilot, "run_check", Meter(hold=0.6))
    gates.run_checked(db, ws, "suite", {}, 30)
    [msg] = inbox(db, "boss")
    assert "`suite` on `feat` has been running" in msg and "check_concurrency" in msg


def test_a_slow_milestone_check_in_the_supervisors_checkout_reaches_it(db, session):
    root, ws = session
    assert gates.supervisor_id(db, root) == "boss"
    assert gates.supervisor_id(db, ws) == "boss"


# -- stale and redundant runs ----------------------------------------------------------


def test_a_run_on_a_commit_the_branch_left_gives_up_and_frees_its_slot(db, repo, monkeypatch):
    configure(repo, check_concurrency=1)
    monkeypatch.setattr(autopilot, "CANCEL_POLL", 0.05)
    ws = branch(db, repo, "one")
    sha = gates.head(ws)
    (Path(ws.path) / "more.py").write_text("y = 1\n")
    sh("git add -A && git commit -qm more", Path(ws.path))   # the head moves on
    t0 = time.monotonic()
    with pytest.raises(gates.Abandoned):
        gates.run_checked(db, ws, hold(30), {}, 60, cancel=lambda: gates.head(ws) != sha)
    assert time.monotonic() - t0 < 10
    with gates._check_slot(1):   # would hang if the stale run still held the slot
        pass


def test_warm_checks_gives_up_when_the_head_moves(db, repo, monkeypatch):
    from brindle import cli

    ws = branch(db, repo, "one")
    seen = {}

    def fake_summary(db_, ws_, cfg, cancel=None):
        seen["before"] = cancel()
        (Path(ws.path) / "more.py").write_text("y = 1\n")
        sh("git add -A && git commit -qm more", Path(ws.path))
        seen["after"] = cancel()
        raise gates.Abandoned("x")

    monkeypatch.setattr(gates, "check_summary", fake_summary)
    monkeypatch.setattr(cli, "_helper_db", lambda: db)
    cli.warm_checks_cmd(ws.id)    # swallows Abandoned
    assert seen == {"before": False, "after": True}


def test_a_waiter_reuses_the_holders_failure_instead_of_rerunning(db, repo, monkeypatch):
    configure(repo, check_concurrency=0)
    ws = branch(db, repo, "one")
    calls, envs = [], []

    def failing(cmd, cwd, env, timeout, **kw):
        calls.append(cmd)
        envs.append(env)
        time.sleep(0.3)
        return passing, "ok" if passing else "boom (timed out)"

    passing = False
    monkeypatch.setattr(autopilot, "run_check", failing)
    monkeypatch.setattr(gates, "_concurrency", lambda ws: 4)
    monkeypatch.setattr(gates.os, "cpu_count", lambda: 10)
    results = []

    def run(i):
        time.sleep(0.05 * i)
        results.append(gates.run_checked(DB(), ws, "suite", {}, 30))

    in_threads(3, run)
    assert calls == ["suite"]
    assert results == [(False, "boom (timed out)")] * 3
    assert envs[0]["PYTEST_XDIST_AUTO_NUM_WORKERS"] == "2"   # 10 CPUs shared by 4 slots
    # a pass is cached by tree: another branch with the same tree (different head) doesn't rerun
    passing = True
    two = branch(db, repo, "one2")
    (Path(two.path) / "one.py").write_text("x = 1\n")
    (Path(two.path) / "one2.py").unlink()
    sh("git add -A && git commit -qm same-tree", Path(two.path))
    assert gates.run_checked(db, ws, "suite", {}, 30) == (True, "ok")
    assert gates.run_checked(db, two, "suite", {}, 30) == (True, "ok")
    assert gates.head(ws) != gates.head(two) and calls == ["suite", "suite"]
