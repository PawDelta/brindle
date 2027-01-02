"""After an app restart the daemon brings its sessions back (resume_after_start)
while the app shows them as resuming. That took 28 s on a machine with six
sessions: four came back at a time, and a session's workers launched one
after another, so the session with three workers took 26 s by itself.
Launches that can overlap must overlap: recovery takes about one launch,
however many sessions or workers there are."""
import contextvars
import subprocess
import threading
import time
from concurrent.futures import Future

import pytest

from brindle import (agents, company_identity, company_login, debuglog, pipeline, procs, providers, spawn, tasks,
                     tmux, workspaces)
from brindle.daemon import lifecycle
from brindle.db import Agent, Workspace


@pytest.fixture(autouse=True)
def no_timing_backend(monkeypatch):
    monkeypatch.setattr(debuglog, "staff", lambda: False)
    monkeypatch.setattr(debuglog, "_publish_timings", debuglog._write_timings)


class Launches:
    """A fake launcher whose clock is the launches themselves: each takes one
    tick, and launches under way at once share it. A launch holds until
    ``width`` launches are under way together, then all of them end, so a
    recovery that overlaps them takes one tick and ``peak`` is ``width``; one
    that runs them in turn only ever has ``peak`` below it (each held launch
    gives up after a bound, so the shortfall shows instead of hanging)."""

    def __init__(self, width: int, chats_overlap: bool):
        self.width, self.chats_overlap = width, chats_overlap
        self.under_way = self.peak = 0
        self.launched: list[str] = []
        self.ticked = threading.Condition()

    def launch(self, db, agent, ws, **kw):
        with self.ticked:
            self.under_way += 1
            self.peak = max(self.peak, self.under_way)
            self.ticked.notify_all()
            if agent.parent_id is not None or self.chats_overlap:
                self.ticked.wait_for(lambda: self.peak >= self.width, 5.0)    # a busy Windows runner started 7 of 8 in 2 s
            self.under_way -= 1
            self.launched.append(agent.id)


def _add(db, tmp_path, aid, parent, here):
    path = tmp_path / aid
    path.mkdir()
    db.add_workspace(Workspace(id=f"ws-{aid}", repo_root=str(tmp_path), name=aid, kind="worktree", branch=aid,
                               base_branch="main", path=str(path), port_base=None, tmux_session=f"t-{aid}",
                               created_at=time.time()))
    mode = "assign" if parent else "interactive"
    db.add_agent(Agent(aid, f"ws-{aid}", "developer" if parent else "supervisor", "claude", parent, mode, "paused",
                       "", None, time.time(), time.time(), "t", tmux_server=here))


@pytest.mark.parametrize("sessions, workers", [
    pytest.param(8, 0, marks=pytest.mark.variant("Many sessions must recover in parallel, not one after another")),
    (1, 6),
], ids=["many sessions", "many workers"])
def test_recovery_time_does_not_grow_with_sessions_or_workers(db, tmp_path, monkeypatch, sessions, workers):
    here = tmux.current_server()
    roots = [f"s{n}" for n in range(sessions)]
    for root in roots:
        _add(db, tmp_path, root, None, here)
        for n in range(workers):
            _add(db, tmp_path, f"{root}-w{n}", root, here)
    lifecycle._record_resume([{"id": root, "server": here} for root in roots])
    monkeypatch.setattr(procs, "stop", lambda ids, *a, **kw: 0)
    monkeypatch.setattr(spawn, "wait_for_room", lambda *a, **kw: None)
    monkeypatch.setattr(agents, "settle_panes", lambda db_, candidates, **kw: set())
    monkeypatch.setattr(agents, "panes_match", lambda *a, **kw: True)
    monkeypatch.setattr(agents, "_fresh_start_prompt", lambda *a, **kw: None)
    monkeypatch.setattr(pipeline, "on_resumed", lambda *a, **kw: None)
    monkeypatch.setattr(tasks, "on_resumed", lambda *a, **kw: None)
    # Sessions overlap with each other; within one, the chat comes first and its workers overlap.
    launches = Launches(width=workers or sessions, chats_overlap=not workers)
    monkeypatch.setattr(agents, "_launch", launches.launch)

    assert sorted(lifecycle.resume_after_start()) == roots
    expected = roots + [f"{root}-w{n}" for root in roots for n in range(workers)]
    assert sorted(launches.launched) == sorted(expected)
    assert launches.peak == launches.width


def test_a_session_is_back_once_its_pane_runs_before_claude_draws_its_prompt(db, tmp_path, monkeypatch):
    """Recovery waited, per session, for Claude to load its conversation and
    draw its input box (6-7 s of a 17 s restart, more for a long transcript)
    before releasing it to the app, and behind all its workers' launches. A
    session is back once its chat's pane runs, its workers still coming; what
    needs the prompt (its queued mail) waits for it on the side."""
    here = tmux.current_server()
    _add(db, tmp_path, "s", None, here)
    _add(db, tmp_path, "w", "s", here)
    db.enqueue("s", "mail from a worker", None)
    lifecycle._record_resume([{"id": "s", "server": here}])
    monkeypatch.setattr(procs, "stop", lambda ids, *a, **kw: 0)
    monkeypatch.setattr(spawn, "wait_for_room", lambda *a, **kw: None)
    monkeypatch.setattr(agents, "settle_panes", lambda db_, candidates, **kw: set())
    monkeypatch.setattr(agents, "panes_match", lambda *a, **kw: True)
    monkeypatch.setattr(agents, "_fresh_start_prompt", lambda *a, **kw: None)
    monkeypatch.setattr(pipeline, "on_resumed", lambda *a, **kw: None)
    monkeypatch.setattr(tasks, "on_resumed", lambda *a, **kw: None)

    drawn, flushed, worker_up, worker_go = (threading.Event() for _ in range(4))

    def launch(db_, agent, ws, **kw):      # the pane runs; Claude is still loading in it
        if agent.parent_id:
            worker_up.set()
            worker_go.wait(5)       # a worker slow to launch, held until the chat is seen back
        db_.update_agent(agent.id, tmux_window=f"%{agent.id}")
        db_.set_status(agent.id, "starting")

    monkeypatch.setattr(agents, "_launch", launch)
    monkeypatch.setattr(tmux, "capture", lambda *a, **kw: "❯ \n? for shortcuts" if drawn.is_set() else "Resuming…")
    monkeypatch.setattr(agents, "flush", lambda db_, aid: flushed.set())

    recovery, back = lifecycle.Recovery(), []
    runner = threading.Thread(target=lambda: back.extend(lifecycle.resume_after_start(recovery)), daemon=True)
    runner.start()
    try:
        assert worker_up.wait(5)
        # The chat runs and its worker is still launching: shown back, though kept on the record.
        progress = recovery.progress()
        assert (not recovery.resuming() and progress["pending"] == []
                and progress["roots"] == {"s": "released"} and progress["finished"] == [])
        assert lifecycle._read_resume() == [{"id": "s", "server": here, "tries": 1}]
        assert not flushed.is_set()     # nothing typed before the prompt is up
        drawn.set()
        assert flushed.wait(5)      # its prompt is followed already, the worker not yet up
        assert not back
        worker_go.set()
        runner.join(5)
        assert back == ["s"] and lifecycle._read_resume() is None
    finally:
        worker_go.set()
        recovery.stopping.set()
        runner.join(5)


@pytest.mark.variant("regression: a follow-up left reading its pane past its test reads the next tests' faked panes")
def test_a_resumed_sessions_follow_up_ends_with_its_test(db, tmp_path, monkeypatch):
    """A resumed session's follow-up reads its pane on a thread of its own for up to
    RESUME_PROMPT_WAIT: it ends with the test that resumed the session, never reading a
    later test's faked panes (conftest's prompt_follow_ups_end_on_leaving)."""
    from conftest import prompt_follow_ups_end_on_leaving

    _add(db, tmp_path, "s", None, None)
    db.update_agent("s", tmux_window="%s")
    db.set_status("s", "starting")
    looked = threading.Event()
    monkeypatch.setattr(tmux, "capture", lambda *a, **kw: looked.set() or "Resuming…")    # its prompt never comes up
    with pytest.MonkeyPatch.context() as test:
        with prompt_follow_ups_end_on_leaving(test) as started:
            lifecycle._after_prompt("s", lifecycle.Recovery())
            assert looked.wait(5)       # it is reading the pane as the test ends
    [(thread, _)] = started
    assert not thread.is_alive()


@pytest.mark.variant("the session the person last had open must be recovered before any other")
@pytest.mark.parametrize("fail", [
    False,
    pytest.param(True, marks=pytest.mark.variant("a failed viewed chat must release the other recovery lanes")),
], ids=["back", "viewed-launch-fails"])
def test_the_session_the_person_had_open_comes_back_before_any_other_starts(db, tmp_path, monkeypatch, fail):
    """Five sessions came back side by side, the one on screen among them:
    its launch shared the machine with four others. It now launches alone
    and the other lanes wait for its chat or its failure during normal recovery."""
    here = tmux.current_server()
    roots = [f"s{n}" for n in range(5)]
    for root in roots:
        _add(db, tmp_path, root, None, here)
    lifecycle._record_resume([{"id": root, "server": here} for root in roots])
    lifecycle.record_viewed("s3")
    monkeypatch.setattr(procs, "stop", lambda ids, *a, **kw: 0)
    monkeypatch.setattr(spawn, "wait_for_room", lambda *a, **kw: None)
    monkeypatch.setattr(agents, "settle_panes", lambda db_, candidates, **kw: set())
    monkeypatch.setattr(agents, "panes_match", lambda *a, **kw: True)
    monkeypatch.setattr(agents, "_fresh_start_prompt", lambda *a, **kw: None)
    monkeypatch.setattr(pipeline, "on_resumed", lambda *a, **kw: None)
    monkeypatch.setattr(tasks, "on_resumed", lambda *a, **kw: None)
    events, parked = [], threading.Condition()
    recovery = lifecycle.Recovery()

    class Head(threading.Event):
        """The head start, noting each session thread that waits on it."""
        waiting = 0

        def wait(self, *a):
            with parked:
                Head.waiting += 1
                parked.notify_all()
            return super().wait(*a)

    recovery.head = Head()
    held_with = []

    def launch(db_, agent, ws, **kw):
        if agent.id == "s3":
            # Held until every other session's thread is parked behind it, as a launch on a
            # loaded machine might be held for any time (the bound only ends a broken run).
            with parked:
                parked.wait_for(lambda: Head.waiting >= 4, 5)
            held_with.append(len(events))
        events.append(("launch", agent.id))
        if fail and agent.id == "s3":
            raise agents.AgentError("viewed launch failed")

    monkeypatch.setattr(agents, "_launch", launch)
    release = getattr(recovery, "release", lambda root_id: True)

    def noted(root_id):
        if released := release(root_id):
            events.append(("back", root_id))
        return released

    monkeypatch.setattr(recovery, "release", noted, raising=False)

    peers = [r for r in roots if r != "s3"]
    assert sorted(lifecycle.resume_after_start(recovery)) == (peers if fail else roots)
    assert held_with == [0] and Head.waiting == 4      # nothing else launched while it was held
    first = [("launch", "s3")] if fail else [("launch", "s3"), ("back", "s3")]
    assert events[:len(first)] == first
    assert sorted(events[len(first):]) == sorted((step, root) for root in peers for step in ("launch", "back"))


def test_a_stalled_warmup_releases_other_recovery_lanes(db, tmp_path, monkeypatch):
    from types import SimpleNamespace

    here = tmux.current_server()
    viewed_repo = tmp_path / "viewed-repo"
    viewed_repo.mkdir()
    _add(db, viewed_repo, "viewed", None, here)
    roots = ["viewed", "peer-a", "peer-b"]
    for root in roots[1:]:
        _add(db, tmp_path, root, None, here)
    lifecycle._record_resume([{"id": root, "server": here} for root in roots])
    lifecycle.record_viewed("viewed")
    monkeypatch.setattr(procs, "stop", lambda *a, **kw: 0)
    monkeypatch.setattr(spawn, "wait_for_room", lambda *a, **kw: None)
    monkeypatch.setattr(agents, "settle_panes", lambda *a, **kw: set())
    monkeypatch.setattr(agents, "panes_match", lambda *a, **kw: True)
    monkeypatch.setattr(agents, "_fresh_start_prompt", lambda *a, **kw: None)
    monkeypatch.setattr(pipeline, "on_resumed", lambda *a, **kw: None)
    monkeypatch.setattr(tasks, "on_resumed", lambda *a, **kw: None)
    warming, lead_waiting, release = threading.Event(), threading.Event(), threading.Event()
    peers = threading.Barrier(2, action=release.set)
    launched, threads, warmers = [], [], []
    warm, join = agents.warm_launch_profiles, lifecycle._join
    main_thread = threading.current_thread()
    elapsed = 0.0
    join_ticks = None

    def warm_profiles(*args):
        warmers.extend(warm(*args))
        return warmers

    def managed(repo_root):
        if repo_root == str(viewed_repo):
            warming.set()
            assert release.wait(5)

    def launch(_db, agent, ws, **_kw):
        if agent.id == "viewed":
            assert warming.wait(5)
            lead_waiting.set()
        agents._shared_managed(ws.repo_root)
        launched.append(agent.id)
        if agent.id != "viewed":
            peers.wait(5)

    def monotonic():
        nonlocal elapsed
        if threading.current_thread() is main_thread and join_ticks is not None:
            elapsed = next(join_ticks, elapsed)
        return elapsed

    def join_at_stall(workers, *args):
        nonlocal join_ticks
        threads.extend(workers)
        assert lead_waiting.wait(5)
        join_ticks = iter((0.0, lifecycle.RESUME_STALL))
        return join(workers, *args)

    monkeypatch.setattr(lifecycle, "time", SimpleNamespace(monotonic=monotonic, time=time.time))
    monkeypatch.setattr(lifecycle, "_join", join_at_stall)
    monkeypatch.setattr(agents, "warm_launch_profiles", warm_profiles)
    monkeypatch.setattr(agents, "managed", managed)
    monkeypatch.setattr(agents, "_launch", launch)
    try:
        assert sorted(lifecycle.resume_after_start()) == sorted(roots)
        assert sorted(launched[:2]) == roots[1:] and launched[2:] == ["viewed"]
    finally:
        release.set()
        for thread in [*threads, *warmers]:
            thread.join(5)


@pytest.mark.variant("chats recovering together share an in-flight supervisor account probe")
def test_chats_coming_back_together_share_the_supervisor_account_probe(monkeypatch):
    """Chats resolving the same account during recovery share the probe in progress."""
    from types import SimpleNamespace

    calls, go, probing, peers_waiting = [], threading.Event(), threading.Event(), threading.Event()

    def probe(provider, env):
        calls.append(provider)
        if len(calls) > 1:
            peers_waiting.set()
        probing.set()
        go.wait(5)
        return None

    monkeypatch.setattr(agents, "unusable", probe)
    profile = SimpleNamespace(provider="claude", env={})
    with agents.shared_launch_checks():
        shared = agents._shared_checks.get()
        threads = [threading.Thread(target=contextvars.copy_context().run,
                                    args=(agents._shared_supervisor_account, profile))
                   for _ in range(5)]
        threads[0].start()
        try:
            assert probing.wait(5)
            (key, (in_flight, result)), = shared._results.items()
            blocked = threading.Barrier(len(threads) - 1, action=peers_waiting.set)

            class ObservedLock:
                def __enter__(self):
                    if not in_flight.acquire(blocking=False):
                        blocked.wait(5)
                        in_flight.acquire()

                def __exit__(self, *exc):
                    in_flight.release()

            shared._results[key] = (ObservedLock(), result)
            for thread in threads[1:]:
                thread.start()
            assert peers_waiting.wait(5)
        finally:
            go.set()
            for thread in threads:
                if thread.ident is not None:
                    thread.join(5)
    assert calls == ["claude"]
    assert all(not thread.is_alive() for thread in threads)


@pytest.mark.variant("the managed-models read must happen during warm-up, not inside the first launch")
def test_a_recovery_reads_managed_models_beside_key_loads_not_in_its_first_launch(db, tmp_path, monkeypatch):
    """The first launch per repo of a recovery read the org's managed models
    (and the supervisor choice) itself: ~2 s cold inside its profile step.
    Recovery now starts that read per repo as it begins, beside the sessions'
    key loads; the launch takes its result rather than read it again."""
    from types import SimpleNamespace

    from brindle import codemap, preflight, provider_homes, upgrade

    here = tmux.current_server()
    _add(db, tmp_path, "s", None, here)
    lifecycle._record_resume([{"id": "s", "server": here}])
    monkeypatch.setattr(procs, "stop", lambda ids, *a, **kw: 0)
    monkeypatch.setattr(spawn, "wait_for_room", lambda *a, **kw: None)
    monkeypatch.setattr(agents, "panes_match", lambda *a, **kw: True)
    monkeypatch.setattr(agents, "_fresh_start_prompt", lambda *a, **kw: None)
    monkeypatch.setattr(pipeline, "on_resumed", lambda *a, **kw: None)
    monkeypatch.setattr(tasks, "on_resumed", lambda *a, **kw: None)
    # The real launch up to its profile, on a provider that starts no process.
    monkeypatch.setattr(upgrade, "check_launch", lambda: None)
    monkeypatch.setattr(preflight, "turned_off", lambda provider: None)
    monkeypatch.setattr(provider_homes, "decide", lambda provider: None)
    monkeypatch.setattr(agents, "supervisor_choice", lambda repo_root: None)
    monkeypatch.setattr(agents, "_airgap_check", lambda profile, repo_root: None)
    monkeypatch.setattr(agents, "get_provider", lambda name: SimpleNamespace(name=name, launches_process=False))
    monkeypatch.setattr(agents, "_model_check_key", lambda *a: ("model",))
    monkeypatch.setattr(agents, "model_problem", lambda *a, **kw: None)

    reads, reading, read_go, overlapped = [], threading.Event(), threading.Event(), []

    def managed(repo_root):      # slow: held until the session's own work before its launch is done
        reads.append(repo_root)
        reading.set()
        read_go.wait(5)

    def settle(db_, candidates, **kw):      # the session's pre-launch work, after its key loads
        overlapped.append(reading.wait(2))
        read_go.set()
        return set()

    # The chat's repo map: a cold render, held until the launch is inside its own profile.
    maps, in_profile = [], threading.Event()
    kind_overrides = agents._with_kind_overrides

    def profile_begins(*a):
        in_profile.set()
        return kind_overrides(*a)

    graph = tmp_path / "graph.json"
    graph.write_text("{}")

    def supervisor_map(path):
        maps.append(threading.current_thread().name)
        in_profile.wait(5)
        return "Repo map"

    monkeypatch.setattr(agents, "managed", managed)
    monkeypatch.setattr(agents, "settle_panes", settle)
    monkeypatch.setattr(agents, "_with_kind_overrides", profile_begins)
    monkeypatch.setattr(codemap, "graph_path", lambda ws: graph)
    monkeypatch.setattr(codemap, "supervisor_map_at", supervisor_map)

    assert lifecycle.resume_after_start() == ["s"]
    assert overlapped == [True]          # under way while the session loaded its keys
    assert reads == [str(tmp_path)]      # and read once: the launch took the warm-up's result
    assert len(maps) == 1                # one render, the launch waiting for the one under way


class FakeTmux:
    """tmux as brindle's runner (tmux._start) sees it, one record per tmux
    process: a chain (``cmd ; cmd``) runs its commands in turn and stops at
    the first that fails, as tmux does; a command named in ``rejects`` fails
    (an option an older tmux lacks)."""

    def __init__(self, rejects: tuple[str, ...] = ()):
        self.rejects, self.runs = rejects, []
        self.sessions: dict[str, dict[str, str]] = {}
        self.windows: dict[str, list[str]] = {}
        self._lock = threading.Lock()

    def one(self, args: list[str]) -> tuple[int, str]:
        if any(r in args for r in self.rejects):
            return 1, ""
        if args[0] == "has-session":
            return (0 if args[-1].lstrip("=") in self.sessions else 1), ""
        if args[0] == "new-session":
            self.sessions[args[args.index("-s") + 1]] = {}
        elif args[0] == "set-environment":
            self.sessions[args[2].lstrip("=")][args[3]] = args[4]
        elif args[0] == "new-window":
            target = f"%{len(self.windows) + 1}"
            self.windows[target] = list(args)
            return 0, f"{target}\n"
        elif args[0] == "show-environment":
            return 0, "HOME=/h\n-UNSET\n"
        return 0, ""

    def start(self, base, args, input=None, **kw):
        with self._lock:
            self.runs.append(args)
            out, cmd = "", []
            for a in [*args, ";"]:
                if a != ";":
                    cmd.append(a)
                    continue
                rc, printed = self.one(cmd)
                out, cmd = out + printed, []
                if rc:
                    return subprocess.CompletedProcess([*base, *args], rc, out, "")
            return subprocess.CompletedProcess([*base, *args], 0, out, "")


@pytest.mark.variant("Recovery must batch each window's environment into a few tmux calls: a per-variable "
                     "regression runs the same lines (real incident: 110-150 tmux calls per session)")
def test_a_session_recovery_opens_its_windows_in_a_few_tmux_calls(db, tmp_path, monkeypatch):
    """A session's recovery made 110-150 tmux calls: one `set-environment` per
    variable at every window, and the inherited environment asked four times a
    window, each scope on its own. Three agents' windows in one session now
    take a handful of tmux processes each."""
    fake = FakeTmux()
    monkeypatch.setattr(tmux, "_start", fake.start)
    # FakeTmux answers as tmux, not as psmux, which runs a chain one command per process anyway
    monkeypatch.setattr(tmux, "DIALECT", tmux.Dialect())
    path = tmp_path / "s"
    path.mkdir()
    ws = Workspace(id="ws-s", repo_root=str(tmp_path), name="s", kind="worktree", branch="s", base_branch="main",
                   path=str(path), port_base=None, tmux_session="t-s", created_at=time.time())
    db.add_workspace(ws)
    size = agents._resume_window_size.set((200, 50))      # as a recovery opens them
    try:
        for n in range(3):
            agent = Agent(f"a{n}", ws.id, "developer", "claude", "a0" if n else None, "assign", "starting", "",
                          None, time.time())
            db.add_agent(agent)
            agents._open_window(db, agent, ws, agent.id, ["true"], watch_pane=False)
    finally:
        agents._resume_window_size.reset(size)
    assert len(fake.runs) <= 24     # 60 when every variable and scope was its own process
    assert fake.sessions["t-s"].keys() >= workspaces.workspace_env(ws).keys()


def test_an_older_tmux_still_gets_every_session_update_it_accepts(monkeypatch):
    """ensure_session chains its updates to a running session into one tmux
    call; tmux stops a chain at the first command it rejects, so the ones
    before and after it are applied on their own."""
    fake = FakeTmux(rejects=("REJECTED",))
    fake.sessions["t-s"] = {}
    monkeypatch.setattr(tmux, "_start", fake.start)
    tmux.ensure_session("t-s", "/", {"A": "1", "REJECTED": "2", "C": "3"})
    assert fake.sessions["t-s"] == {"A": "1", "C": "3"}


def _ask_sign_in(monkeypatch, fake):
    for name in providers._ENV_AUTH["claude"]:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(providers, "_SIGNED_IN", {})
    monkeypatch.setattr(providers, "_auth_probe", lambda argv, env=None: fake())
    return lambda: providers.signed_out("claude")


def _ask_identity(monkeypatch, fake):
    monkeypatch.setattr(company_identity, "_cache", {})
    monkeypatch.setattr(company_login, "which", lambda name: name)
    monkeypatch.setattr(company_login, "run_cmd", lambda argv, *a, **kw: fake())
    return lambda: company_identity._probe(["claude", "auth", "status"])


SIGNED_IN = (0, '{"loggedIn": true}')


def _v(ask, answer, runs, id, why):
    return pytest.param(ask, answer, runs, id=id, marks=pytest.mark.variant(why))


@pytest.mark.parametrize("ask, answer, runs", [
    _v(_ask_sign_in, SIGNED_IN, 1, "sign-in signed in", "Concurrent sign-in checks share one CLI probe"),
    _v(_ask_sign_in, (1, "unreadable"), 1, "sign-in unknown", "An unreadable sign-in answer is shared, not re-probed"),
    _v(_ask_sign_in, None, 1, "sign-in timeout", "A timed-out sign-in probe is shared, not re-probed"),
    _v(_ask_identity, SIGNED_IN, 1, "identity signed in", "Concurrent identity checks share one CLI probe"),
    _v(_ask_identity, (127, ""), 1, "identity unknown", "An identity CLI that cannot run is shared, not re-probed"),
    _v(_ask_identity, (124, ""), 2, "identity timeout", "An identity timeout retries once longer, still shared"),
])
def test_launches_side_by_side_ask_the_cli_once(monkeypatch, ask, answer, runs):
    """The same restart ran `claude auth status` twenty times for nine agents
    signed in alike: each launch beside the others found the cache empty and
    started a CLI of its own. The first asks; the rest take its answer, an
    unknown one or a timeout too (neither is cached for later callers)."""
    width, lock = 6, threading.Condition()
    asked, answers, joined = [], [], []
    real_result = Future.result

    def result(self, *a, **kw):     # a caller taking the answer of the probe under way
        with lock:
            joined.append(1)
            lock.notify_all()
        return real_result(self, *a, **kw)

    def fake():
        with lock:
            asked.append(1)
            lock.notify_all()
            # Answers once every caller has either asked too or is waiting for this answer;
            # the bound only ends a broken run (callers queued behind a plain lock count as neither).
            lock.wait_for(lambda: len(asked) + len(joined) >= width, 5)
        return answer

    monkeypatch.setattr(Future, "result", result)
    probe = ask(monkeypatch, fake)
    threads = [threading.Thread(target=lambda: answers.append(probe())) for _ in range(width)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len(asked) == runs
    assert len(answers) == width and len(set(answers)) == 1


def _window_command_text(args: list[str]) -> str:
    """The real command text opened in a FakeTmux new-window call, reading the
    private launch script when tmux._short wrapped it."""
    from pathlib import Path

    if len(args) >= 2 and args[-2] == "/bin/sh" and Path(args[-1]).is_file():
        return Path(args[-1]).read_text(encoding="utf-8")
    return " ".join(args)


def test_resume_shared_catalog_coalesces_codex_discovery(db, tmp_path, monkeypatch):
    """Concurrent Codex workers entering _with_newest_model with matching catalog
    identity must share one in-flight discovery, while a worker with a different
    project catalog context runs its own discovery and is rejected when its
    catalog excludes both the pinned model and its upgrade candidates."""
    from brindle import (guardrails, keystore, model_availability, preflight,
                         provider_homes, upgrade)
    from brindle.profiles import Profile

    here = tmux.current_server()
    _add(db, tmp_path, "s", None, here)
    db.update_agent("s", status="idle", tmux_window="%0")
    worker_tasks = {"w1": "worker-one-prompt", "w2": "worker-two-prompt", "w3": "worker-three-prompt"}
    for wid, task_text in worker_tasks.items():
        path = tmp_path / wid
        path.mkdir()
        if wid == "w3":
            (path / ".codex").mkdir()
            (path / ".codex" / "config.toml").write_text('model_provider = "other"\n', encoding="utf-8")
        db.add_workspace(Workspace(
            id=f"ws-{wid}", repo_root=str(tmp_path), name=wid, kind="worktree", branch=wid,
            base_branch="main", path=str(path), port_base=None, tmux_session=f"t-{wid}",
            created_at=time.time(),
        ))
        db.add_agent(Agent(
            wid, f"ws-{wid}", "developer", "codex", "s", "assign", "paused",
            "", None, time.time(), time.time(), task_text, tmux_server=here, config_home="",
        ))

    lifecycle._record_resume([{"id": "s", "server": here}])
    fake_tmux = FakeTmux()
    monkeypatch.setattr(tmux, "_start", fake_tmux.start)
    monkeypatch.setattr(tmux, "DIALECT", tmux.Dialect())    # FakeTmux answers as tmux, not as psmux
    monkeypatch.setattr(procs, "stop", lambda ids, *a, **kw: 0)
    monkeypatch.setattr(spawn, "wait_for_room", lambda *a, **kw: None)
    monkeypatch.setattr(agents, "settle_panes", lambda db_, candidates, **kw: {"s"})
    monkeypatch.setattr(agents, "is_alive", lambda a: a.id == "s")
    monkeypatch.setattr(agents, "panes_match", lambda *a, **kw: True)
    monkeypatch.setattr(pipeline, "on_resumed", lambda *a, **kw: None)
    monkeypatch.setattr(tasks, "on_resumed", lambda *a, **kw: None)
    monkeypatch.setattr(upgrade, "check_launch", lambda: None)
    monkeypatch.setattr(preflight, "turned_off", lambda provider: None)
    monkeypatch.setattr(provider_homes, "decide", lambda provider: "")
    monkeypatch.setattr(agents, "managed", lambda repo_root: None)
    monkeypatch.setattr(agents, "load_profile", lambda name, repo_root=None: Profile(
        name, "", "codex", "Base prompt", model="gpt-6-sol",
    ))
    # A recovery's launches read their profile through the shared preparation, not load_profile.
    monkeypatch.setattr(agents, "_named_launch_profile", lambda agent, ws, name: agents.load_profile(
        name, ws.repo_root if ws else None))
    monkeypatch.setattr(guardrails, "effective", lambda p: p)
    monkeypatch.setattr(company_identity, "launch_check", lambda *a, **kw: (None, None, None))
    monkeypatch.setattr(agents, "launch_blockers", lambda *a, **kw: [])
    monkeypatch.setattr(agents, "_detach", lambda *a, **kw: None)
    monkeypatch.setattr(spawn, "start", lambda *a, **kw: None)
    monkeypatch.setattr(keystore, "known_among", lambda *a, **kw: [])
    monkeypatch.setattr(keystore, "pane_keys", lambda *a, **kw: {})
    monkeypatch.setattr(providers, "codex_binary", lambda: str(tmp_path / "fake-codex"))

    now = [100.0]
    cond = threading.Condition()
    release = threading.Event()
    matching_discoveries: list[str] = []
    other_discoveries: list[str] = []
    matching_joined: list[int] = []
    other_cwd = str(tmp_path / "w3")

    def fake_discover(request, timeout):
        if request.cwd == other_cwd:
            with cond:
                other_discoveries.append(request.cwd)
                cond.notify_all()
            return model_availability.Catalog(
                frozenset({"gpt-5.4"}), "codex", complete=True, authoritative=True,
            )
        with cond:
            matching_discoveries.append(request.cwd)
            cond.notify_all()
        assert release.wait(5)
        return model_availability.Catalog(
            frozenset({"gpt-6.2-sol", "gpt-6-sol"}), "codex", complete=True, authoritative=True,
        )

    checker = model_availability.ModelAvailabilityChecker(discover=fake_discover, clock=lambda: now[0])
    monkeypatch.setattr(agents, "_model_checker", checker)

    real_result = Future.result

    def traced_result(self, *a, **kw):
        in_flight = getattr(checker, "_in_flight", None)
        if isinstance(in_flight, dict):
            with checker._lock:
                matched = self in in_flight.values()
            if matched:
                with cond:
                    matching_joined.append(1)
                    cond.notify_all()
        return real_result(self, *a, **kw)

    monkeypatch.setattr(Future, "result", traced_result)

    resumed: list[str] = []
    runner = threading.Thread(target=lambda: resumed.extend(lifecycle.resume_after_start()), daemon=True)
    runner.start()
    try:
        with cond:
            assert cond.wait_for(lambda: len(matching_discoveries) + len(matching_joined) >= 2, 5)
        now[0] += 5.0
        release.set()
        runner.join(5)
        assert not runner.is_alive()
    finally:
        release.set()
        runner.join(5)

    assert resumed == ["s"]
    assert len(matching_discoveries) == 1
    assert len(other_discoveries) == 1
    assert len(fake_tmux.windows) == 2

    a1, a2, a3 = db.get_agent("w1"), db.get_agent("w2"), db.get_agent("w3")
    assert a1 is not None and a2 is not None and a3 is not None
    assert a1.tmux_window in fake_tmux.windows
    assert a2.tmux_window in fake_tmux.windows
    assert a1.tmux_window != a2.tmux_window
    assert not a3.tmux_window
    assert a3.status == "failed"

    cmd1 = _window_command_text(fake_tmux.windows[a1.tmux_window])
    cmd2 = _window_command_text(fake_tmux.windows[a2.tmux_window])
    assert "worker-one-prompt" in cmd1 and "worker-two-prompt" not in cmd1
    assert "worker-two-prompt" in cmd2 and "worker-one-prompt" not in cmd2
    assert "gpt-6.2-sol" in cmd1 and "gpt-6.2-sol" in cmd2
