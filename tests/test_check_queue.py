"""Check runs share the machine (a queue with a few slots), a run far past
its last duration is reported, and stale or redundant runs give up."""
import json
import threading
import time
from contextlib import ExitStack, suppress
from pathlib import Path
from types import SimpleNamespace

import pytest

from conftest import full_text, sh
from portable import hold
from brindle import agents, autopilot, check_share, cli, config, duration_rerun, gates, workspaces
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


@pytest.mark.variant("a warm helper winning the shared command lock demotes automatic review checks")
def test_automatic_review_checks_run_at_review_priority(db, session, repo, monkeypatch):
    from test_reviewer_dedupe import run_helper

    _, ws = session
    configure(repo, checks=["suite"], review_profile="reviewer")
    helpers, kinds = [], []
    monkeypatch.setattr(agents, "_detach", helpers.append)
    monkeypatch.setattr(cli, "_helper_db", DB)
    monkeypatch.setattr(agents, "spawn", lambda db_, ws_, profile, **kw: Agent(
        "rev1", ws_.id, profile, "claude", "boss", "review", "starting", "@0", None, time.time()))

    def run(*args, **kwargs):
        kinds.extend(t.kind for t in check_share.running_tickets())
        return True, ""

    monkeypatch.setattr(autopilot, "run_check", run)
    agents.report_result(db, "w1", "done")
    for argv in helpers:
        if "_warm-checks" in argv:
            cli.warm_checks_cmd(ws.id)
        elif "_review-after-checks" in argv:
            run_helper(ws, argv)
    assert kinds == ["review"]


class Clock:
    """``gates``' clock, moved by hand; the rest is the real ``time`` module."""

    now = 1000.0

    def time(self):
        return self.now

    monotonic = time

    def __getattr__(self, name):
        return getattr(time, name)


class QueuedMilestone:
    """A milestone check of session boss that queues for the one slot; each
    ``look`` is one of its tries, and notes in ``order`` when it is let in."""

    def __init__(self, home, order):
        self.queue, self.order, self.ticket = home / "locks" / "check-queue", order, None

    def line_up(self, now):
        self.ticket = gates._enqueue(self.queue, now, 1, session_id="boss", kind="milestone")

    def look(self):
        if self.ticket is None:
            return
        gates._dequeue(self.ticket)
        self.ticket = None
        with suppress(gates.Abandoned), gates._check_slot(1, lambda: True, session_id="boss", kind="milestone"):
            self.order.append("milestone")


@pytest.fixture
def one_slot(monkeypatch):
    monkeypatch.setattr(config, "host_check_concurrency", lambda: 1)
    monkeypatch.setattr(gates, "SLOT_POLL", 0)


@pytest.mark.parametrize("before", [
    pytest.param([], id="first run",
                 marks=pytest.mark.variant("a gate queued for the slot doesn't want the warm run's tree lock")),
    pytest.param(["suite"], id="duration rerun",
                 marks=pytest.mark.variant("a rerun of over-limit tests waits for its slot and room in code of its own")),
])
def test_a_warm_run_waiting_for_room_yields_its_slot_to_a_milestone(db, session, brindle_home, one_slot,
                                                                    monkeypatch, before):
    from brindle import spawn

    _, ws = session
    clock, order = Clock(), []
    milestone = QueuedMilestone(brindle_home, order)
    monkeypatch.setattr(gates, "time", clock)
    monkeypatch.setattr(gates, "ROOM_WAIT_MAX", 5.0)
    monkeypatch.setattr(spawn, "check_no_room", lambda root=None: "load" if order == before else None)
    fake = FakePytest(monkeypatch, {SLOW: ("passed", 21.0 if before else 1.0)}, {SLOW: ("passed", 1.0)},
                      on_run=lambda n: order.append("suite"))
    monkeypatch.setattr(autopilot, "run_check", fake)

    def polled():   # the warm run is waiting: the milestone arrives, then tries for the slot
        if len(order) < len(before):
            return
        clock.now += 1
        if clock.now == Clock.now + 1:
            milestone.line_up(clock.now)
        else:
            milestone.look()

    assert gates.run_checked(db, ws, PYTEST, {}, 30, cancel=polled, full=True, kind="warm")[0]
    assert order == [*before, "milestone", "suite"]


@pytest.mark.parametrize("first, extra", [
    pytest.param(21.0, {}, id="duration rerun",
                 marks=pytest.mark.variant("a rerun of over-limit tests waits for a quiet machine in code of its own")),
    pytest.param(1.0, {"timed_out": 1}, id="timeout rerun",
                 marks=pytest.mark.variant("a timed-out run's second run is another caller of the waits")),
])
def test_a_warm_run_keeps_its_tree_lock_once_its_command_has_run(db, session, one_slot, monkeypatch, first, extra):
    from brindle import spawn

    _, ws = session
    at_lock, kinds, results, load = threading.Event(), [], [], [0.0]

    def first_run_leaves_the_machine_busy(n):
        kinds.extend(t.kind for t in check_share.running_tickets())
        load[0] = 1000.0 if n == 1 else 0.0

    fake = FakePytest(monkeypatch, {SLOW: ("passed", first)}, {SLOW: ("passed", 1.0)},
                      on_run=first_run_leaves_the_machine_busy, **extra)
    monkeypatch.setattr(autopilot, "run_check", fake)
    monkeypatch.setattr(gates, "SLOT_POLL", 0.01)
    monkeypatch.setattr(spawn, "_load", lambda: load[0])

    def check(conn, kind, cancel):
        results.append(gates.run_checked(conn, ws, PYTEST, {}, 30, cancel=cancel, full=True, kind=kind,
                                         session_id="boss")[0])

    milestone = threading.Thread(daemon=True, target=lambda: check(DB(db.path), "milestone", at_lock.set))

    def polled():   # the second run is waiting: the milestone wants the same result, then the machine is quiet
        if not fake.envs:
            return
        if milestone.ident is None:
            milestone.start()
            assert at_lock.wait(10)
        else:
            load[0] = 0.0

    check(db, "warm", polled)
    milestone.join(10)
    assert kinds == ["warm", "warm"]   # the warm run finished its own, and the milestone reused the pass
    assert results == [True, True]


@pytest.mark.variant("a gate, not only a review, must get the tree lock from a warm run")
def test_a_warm_run_waiting_for_a_slot_gives_its_tree_lock_to_a_milestone(db, session, one_slot, monkeypatch):
    _, ws = session
    at_lock, kinds, results = threading.Event(), [], []

    def run(*args, **kwargs):
        kinds.extend(t.kind for t in check_share.running_tickets())
        return True, "ok"

    monkeypatch.setattr(autopilot, "run_check", run)
    monkeypatch.setattr(gates, "SLOT_POLL", 0.01)
    milestone = threading.Thread(daemon=True, target=lambda: results.append(gates.run_checked(
        DB(db.path), ws, "suite", {}, 30, cancel=at_lock.set, kind="milestone", session_id="boss")))
    with ExitStack() as other_session:
        other_session.enter_context(gates._check_slot(1, session_id="other"))

        def polled():   # the warm run is waiting: the milestone wants the same result, then the slot frees
            if milestone.ident is None:
                milestone.start()
                assert at_lock.wait(10)
            else:
                other_session.close()

        results.append(gates.run_checked(db, ws, "suite", {}, 30, cancel=polled, kind="warm"))
    milestone.join(10)
    assert kinds == ["milestone"]   # it ran at its own priority, and the warm run reused the pass
    assert results == [(True, "ok")] * 2


@pytest.mark.parametrize("waits_for", [
    pytest.param("slot", marks=pytest.mark.variant("gates keep taking the slot: only the warm run can free the lock")),
    pytest.param("room", marks=pytest.mark.variant("a warm run that has its slot waits for room in code of its own")),
])
def test_a_warm_run_gives_its_tree_lock_to_a_review(db, session, brindle_home, one_slot, monkeypatch, waits_for):
    from brindle import spawn

    _, ws = session
    locks = brindle_home / "locks"
    at_lock, kinds, results, polls = threading.Event(), [], [], []
    gate = None
    if waits_for == "slot":
        (locks / "check-queue").mkdir(parents=True)
        gate = gates._enqueue(locks / "check-queue", time.time(), 1, session_id="boss", kind="merge_gate")
    room = [waits_for == "slot"]

    def run(*args, **kwargs):
        kinds.extend(t.kind for t in check_share.running_tickets())
        return True, "ok"

    monkeypatch.setattr(autopilot, "run_check", run)
    monkeypatch.setattr(gates, "SLOT_POLL", 0.01)
    monkeypatch.setattr(spawn, "check_no_room", lambda root=None: None if room[0] else "load")

    def review_polls():
        at_lock.set()
        queued = any('"review"' in metadata for _, metadata in check_share.live_waiters(locks))
        if queued or any(t.kind == "review" for t in check_share.running_tickets()):
            room[0] = True               # it has the tree lock: now let it run
            if gate is not None:
                gates._dequeue(gate)

    review = threading.Thread(daemon=True, target=lambda: results.append(gates.run_checked(
        DB(db.path), ws, "suite", {}, 30, cancel=review_polls, kind="review", session_id="boss")))

    def polled():   # the warm run is waiting: a review wants the same result
        polls.append(1)
        if review.ident is None:
            review.start()
            assert at_lock.wait(10)
        return len(polls) > 300          # it never gave way: end the wait instead of hanging

    try:
        results.append(gates.run_checked(db, ws, "suite", {}, 30, cancel=polled, kind="warm"))
    finally:
        review.join(10)
        if gate is not None:
            gates._dequeue(gate)
    assert kinds == ["review"]           # the review ran it, and the warm run reused the pass
    assert results == [(True, "ok")] * 2


@pytest.mark.variant("with no reviewer to run them, the checks must still be warmed for the supervisor's merge")
def test_a_report_no_reviewer_can_take_still_warms_the_checks(db, session, repo, monkeypatch):
    from brindle.pro import rollout

    configure(repo, checks=["suite"], review_profile="reviewer")
    helpers = []
    monkeypatch.setattr(agents, "_detach", helpers.append)
    monkeypatch.setattr(rollout, "kill_switch_reason", lambda repo_root: "switched off")
    agents.report_result(db, "w1", "done")
    assert len(inbox(db, "boss")) == 1   # handed over: no review will run them
    assert [argv[-2:] for argv in helpers] == [["_warm-checks", session[1].id]]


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


# -- a pytest run that failed only on test durations ------------------------------------

FAST, SLOW, OTHER = "tests/test_a.py::test_fast", "tests/test_a.py::test_slow", "tests/test_b.py::test_other"
PYTEST = "uv run python -m pytest -q -n auto"


class FakePytest:
    """``autopilot.run_check`` that runs tests/conftest.py's real hooks over fake
    tests, as one pytest process would: ``first`` and ``again`` give each test's
    (outcome, call seconds) in the check and in any later run. Records which
    tests each run ran and the xdist setting it ended with."""

    def __init__(self, monkeypatch, first, again, *, timed_out=0, crash=False, silent=False, on_run=None):
        self.mp, self.first, self.again, self.timed_out, self.on_run = monkeypatch, first, again, timed_out, on_run
        self.crash = crash   # the first process dies after pytest's last hook
        self.silent = silent   # the rerun exits 0 without reporting its session
        self.ran, self.workers, self.envs, self.calls = [], [], [], []
        monkeypatch.setenv("BRINDLE_TEST_DURATION_LIMIT", "10")   # Windows CI turns the guard off

    def __call__(self, cmd, cwd, env, timeout, cancel=None):
        import conftest

        self.envs.append(env)
        self.calls.append((timeout, cancel))
        if self.on_run:
            self.on_run(len(self.envs))
        if len(self.envs) <= self.timed_out:
            return False, f"$ {cmd}\n(timed out after {timeout}s)"
        with conftest.fresh_duration_state():
            return self._session(conftest, cmd, env)

    def _session(self, conftest, cmd, env):
        for key in (duration_rerun.REPORT_ENV, duration_rerun.RERUN_ENV):
            if key in env:
                self.mp.setenv(key, env[key])
            else:
                self.mp.delenv(key, raising=False)
        config = SimpleNamespace(option=SimpleNamespace(numprocesses="auto"),
                                 hook=SimpleNamespace(pytest_deselected=lambda items: None),
                                 get_terminal_writer=lambda: SimpleNamespace(line=lambda *a, **k: None))
        conftest.pytest_cmdline_main(config)
        outcomes = self.first if len(self.ran) == 0 else self.again
        items = [SimpleNamespace(nodeid=n, get_closest_marker=lambda name: None) for n in outcomes]
        conftest.pytest_collection_modifyitems(config, items)
        self.ran.append([i.nodeid for i in items])
        self.workers.append(config.option.numprocesses)
        for item in items:
            outcome, secs = outcomes[item.nodeid]
            conftest.pytest_runtest_logreport(SimpleNamespace(
                nodeid=item.nodeid, when="call", duration=secs, keywords={}, passed=outcome == "passed",
                failed=outcome == "failed", skipped=outcome == "skipped"))
        failed = any(outcomes[i.nodeid][0] == "failed" for i in items)
        session = SimpleNamespace(config=config, exitstatus=1 if failed else 0 if items else 5)
        if self.silent and len(self.ran) > 1:
            return True, f"$ {cmd}\n.."
        conftest.pytest_sessionfinish(session, session.exitstatus)
        code = 139 if self.crash and len(self.ran) == 1 else session.exitstatus
        return code == 0, f"$ {cmd}\n.." + (f"\n(exit {code})" if code else "")


@pytest.mark.variant("the conftest's selection of only the over-limit tests, which coverage does not measure")
def test_a_run_failed_only_on_durations_reruns_just_those_tests_alone(db, repo, monkeypatch):
    """The suite passed but one test ran past the limit under load: brindle
    runs that one test again, alone and without xdist, and passes it when it
    finishes in time. Neither the limit nor the other tests' runs change, and
    the rerun's few tests leave no coverage map behind."""
    from brindle import build_caches, check_scope, disk, filelock

    ws = branch(db, repo, "one")
    fake = FakePytest(monkeypatch, {FAST: ("passed", 0.2), SLOW: ("passed", 21.0), OTHER: ("passed", 3.0)},
                      {FAST: ("passed", 0.2), SLOW: ("passed", 1.2), OTHER: ("passed", 3.0)})
    cache = disk.cache_top() / "repo-0123456789ab"
    (cache / "cargo-target").mkdir(parents=True)
    leased = []
    tickets = []

    def run_check(*args, **kwargs):   # each run holds off the sweep's exclusive lease on its build cache
        tickets.append([(t.width, t.kind) for t in check_share.running_tickets()])
        try:
            with filelock.locked(build_caches.lease_path(cache), blocking=False):
                leased.append(False)
        except BlockingIOError:
            leased.append(True)
        return fake(*args, **kwargs)

    monkeypatch.setattr(autopilot, "run_check", run_check)
    saved = []
    rec = SimpleNamespace(command=PYTEST, env={}, save=lambda *a: saved.append(a), discard=lambda: None)
    monkeypatch.setattr(check_scope, "recording", lambda ws, run, cfg: rec)
    cancel = lambda: False   # noqa: E731

    env = {"KEEP": "1", "CARGO_TARGET_DIR": str(cache / "cargo-target")}
    ok, out = gates._run_recorded(db, ws, PYTEST, env, 30, cancel, gates.head(ws), kind="milestone")

    assert ok
    assert fake.ran == [[FAST, SLOW, OTHER], [SLOW]]
    assert leased == [True, True]
    # The rerun is one worker, counted in the CPU budget and session order as the same kind of check.
    assert [kind for _, kind in tickets[0]] == ["milestone"] and tickets[1] == [(1, "milestone")]
    assert fake.workers == ["auto", 0]
    assert fake.envs[1]["KEEP"] == "1" and fake.calls[1] == (30, cancel)   # the check's env, timeout, cancel
    assert "21.0s" in out and "1.2s" in out   # both timings reported
    assert saved == []


@pytest.mark.parametrize("first, again, extra, runs", [
    pytest.param({FAST: ("failed", 0.2), SLOW: ("passed", 21.0)}, {}, {}, 1,
                 id="a real failure is never rerun"),
    pytest.param({FAST: ("passed", 0.2), SLOW: ("passed", 21.0)}, {SLOW: ("passed", 12.0)}, {}, 2,
                 id="a second overrun fails"),
    pytest.param({SLOW: ("passed", 21.0)}, {SLOW: ("skipped", 0.01)}, {}, 2,
                 id="a skip on the rerun is no pass"),
    pytest.param({SLOW: ("passed", 21.0), OTHER: ("passed", 15.0)}, {SLOW: ("passed", 1.0)}, {}, 2,
                 id="a rerun that no longer finds one of the tests is no pass"),
    pytest.param({SLOW: ("passed", 21.0)}, {SLOW: ("passed", 1.0)}, {"silent": True}, 2,
                 id="a rerun that reports no results is no pass"),
    pytest.param({SLOW: ("passed", 21.0)}, {SLOW: ("passed", 1.0)}, {"timed_out": 1}, 2,
                 id="after a timeout's extra run there is no duration rerun",
                 marks=pytest.mark.variant("guards that reruns never multiply: a timeout's extra run is the last")),
    pytest.param({SLOW: ("passed", 21.0)}, {SLOW: ("passed", 1.0)}, {"crash": True}, 1,
                 id="a process that died after pytest finished is not a duration failure",
                 marks=pytest.mark.variant("an exit other than 1 after a duration-only session must not be rerun")),
    pytest.param({SLOW: ("passed", 21.0)}, {SLOW: ("passed", 1.0)}, {"cmd": "uv run python scripts/check.py"}, 1,
                 id="a script that runs pytest inside it is not rerun",
                 marks=pytest.mark.variant("a non-pytest check must get no report: its inner runs would trigger one")),
])
def test_a_duration_rerun_never_turns_a_real_failure_into_a_pass(db, repo, monkeypatch, first, again,
                                                                  extra, runs):
    ws = branch(db, repo, "one")
    extra = dict(extra)
    cmd = extra.pop("cmd", PYTEST)
    fake = FakePytest(monkeypatch, first, again, **extra)
    monkeypatch.setattr(autopilot, "run_check", fake)

    ok, _ = gates._run_queued(db, ws, cmd, {}, 30)

    assert not ok
    assert len(fake.envs) == runs


@pytest.mark.parametrize("cmd, pytest_run", [
    pytest.param("printf '%s\\n' 'brindle: ran x'; uv run python -m pytest -q 'tests/a.py' || exit $(( $? ))", True,
                 id="a scoped /bin/sh line"),
    pytest.param("echo brindle: ran this in full because there's no map& uv run python -m pytest -q", True,
                 id="a cmd.exe line whose note has an unclosed quote"),
    pytest.param(r"C:\proj\.venv\Scripts\pytest.exe -q", True, id="a Windows path to pytest"),
    pytest.param("uv run python scripts/check_new_tests.py --scoped", False, id="a script"),
])
@pytest.mark.variant("each command form is one regex input a matcher can get wrong; lines alone can't tell them apart")
def test_only_a_pytest_command_gets_a_duration_report(cmd, pytest_run):
    assert duration_rerun.runs_pytest(cmd) is pytest_run


@pytest.mark.parametrize("commit", [
    pytest.param(True, id="a commit",
                 marks=pytest.mark.variant("a new HEAD during the rerun, which the dirty-tree row does not move")),
    pytest.param(False, id="an uncommitted edit",
                 marks=pytest.mark.variant("a dirty tree during the rerun, which the HEAD comparison alone misses")),
])
def test_a_duration_rerun_needs_the_same_commit(db, repo, monkeypatch, commit):
    ws = branch(db, repo, "one")

    def commit_during_rerun(n):
        if n == 2:
            (Path(ws.path) / "late.py").write_text("x = 2\n")
            if commit:
                sh("git add -A && git commit -qm late", Path(ws.path))

    fake = FakePytest(monkeypatch, {SLOW: ("passed", 21.0)}, {SLOW: ("passed", 1.0)},
                      on_run=commit_during_rerun)
    monkeypatch.setattr(autopilot, "run_check", fake)

    assert not gates._run_queued(db, ws, PYTEST, {}, 30)[0]


def test_a_duration_rerun_waits_for_a_quiet_machine_but_not_forever(db, repo, monkeypatch):
    from brindle import spawn

    ws = branch(db, repo, "one")
    busy = []   # load readings still to come; quiet once they run out
    monkeypatch.setattr(spawn, "_cores", lambda: 8)
    monkeypatch.setattr(spawn, "_load", lambda: busy.pop() if busy else 1.0)
    monkeypatch.setattr(gates, "SLOT_POLL", 0)
    busy_at_rerun = []
    fake = FakePytest(monkeypatch, {SLOW: ("passed", 21.0)}, {SLOW: ("passed", 1.0)},
                      on_run=lambda n: busy.extend([8.0, 8.0]) if n == 1 else busy_at_rerun.append(bool(busy)))
    monkeypatch.setattr(autopilot, "run_check", fake)
    assert gates._run_queued(db, ws, PYTEST, {}, 30)[0]
    assert busy_at_rerun == [False]   # the machine got busy during the check: the rerun waited it out

    # Never quiet: past the bound it runs anyway, and still has to finish in time.
    monkeypatch.setattr(spawn, "_load", lambda: 8.0)
    monkeypatch.setattr(gates, "DURATION_RERUN_WAIT_MAX", 0.0)
    fake = FakePytest(monkeypatch, {SLOW: ("passed", 21.0)}, {SLOW: ("passed", 1.0)})
    monkeypatch.setattr(autopilot, "run_check", fake)
    assert gates._run_queued(db, ws, PYTEST, {}, 30)[0]
    # And a cancel while it waits gives the run up.
    monkeypatch.setattr(gates, "DURATION_RERUN_WAIT_MAX", 3600.0)
    fake = FakePytest(monkeypatch, {SLOW: ("passed", 21.0)}, {SLOW: ("passed", 1.0)})
    monkeypatch.setattr(autopilot, "run_check", fake)
    with pytest.raises(gates.Abandoned):
        gates._run_queued(db, ws, PYTEST, {}, 30, cancel=lambda: len(fake.envs) == 1)
    assert len(fake.envs) == 1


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

    def fake_summary(db_, ws_, cfg, cancel=None, **kw):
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
    arrived, all_here, real_head = set(), threading.Event(), gates.head

    def head(ws):       # the first thing a run asks for, once it counts as waiting
        arrived.add(threading.get_ident())
        if len(arrived) == 3:
            all_here.set()
        return real_head(ws)

    def failing(cmd, cwd, env, timeout, **kw):
        calls.append(cmd)
        envs.append(env)
        assert all_here.wait(20)
        return passing, "ok" if passing else "boom (timed out)"

    passing = False
    monkeypatch.setattr(autopilot, "run_check", failing)
    monkeypatch.setattr(gates, "head", head)
    monkeypatch.setattr(config, "host_check_concurrency", lambda: 4)
    monkeypatch.setattr(gates.os, "cpu_count", lambda: 10)
    results = []

    def run(i):
        results.append(gates.run_checked(DB(), ws, "suite", {}, 30))

    in_threads(3, run)
    assert calls == ["suite"]
    assert results == [(False, "boom (timed out)")] * 3
    assert envs[0]["PYTEST_XDIST_AUTO_NUM_WORKERS"] == "4"   # one run gets half the available CPU budget
    # a pass is cached by tree: another branch with the same tree (different head) doesn't rerun
    passing = True
    two = branch(db, repo, "one2")
    (Path(two.path) / "one.py").write_text("x = 1\n")
    (Path(two.path) / "one2.py").unlink()
    sh("git add -A && git commit -qm same-tree", Path(two.path))
    assert gates.run_checked(db, ws, "suite", {}, 30) == (True, "ok")
    assert gates.run_checked(db, two, "suite", {}, 30) == (True, "ok")
    assert gates.head(ws) != gates.head(two) and calls == ["suite", "suite"]
