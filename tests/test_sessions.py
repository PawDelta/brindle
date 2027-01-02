import itertools
import json
import os
import re
import shlex
import shutil
import struct
import subprocess
import sys
import threading
import time
from dataclasses import replace
from pathlib import Path
from unittest import mock
from urllib.parse import quote

import conftest
import pytest

from brindle import (agents, company_identity, git, knowledge, login_shell_env, paths, pidctl, pipeline, procs,
                     providers, providers_install, sessions, signin_pause, spawn, tmux, workspaces)
from brindle.daemon import lifecycle
from brindle.db import DB, Agent
from git_snapshots import fast_host_tools, repo, workspaces_once  # noqa: F401  (fixtures)

# What a pane runs to stay open (cat reading its terminal): Windows has no cat for a pane's launcher to start.
STAY = [sys.executable, "-c", "import sys; sys.stdin.read()"] if pidctl.WINDOWS else ["cat"]


def add(db, ws, aid, mode="interactive", parent=None, status="paused", since=None, result=None):
    a = Agent(aid, ws.id, "supervisor" if mode == "interactive" else "developer", "claude", parent,
              mode, status, "", result, time.time(), since or time.time(), "task", f"sess-{aid}")
    db.add_agent(a)
    return a


@pytest.fixture
def root(db, repo):
    return workspaces.adopt_root(db, str(repo))


@pytest.fixture(autouse=True)
def no_timing_backend(monkeypatch):
    from brindle import debuglog

    monkeypatch.setattr(debuglog, "staff", lambda: False)
    monkeypatch.setattr(debuglog, "_publish_timings", debuglog._write_timings)


@pytest.mark.variant("The carried row, its target, snapshot and failure mark must appear in one commit, replacing a done goal")
def test_after_push_survives_handover(db, root, monkeypatch):
    from contextlib import contextmanager
    from dataclasses import replace

    from brindle import autopilot

    add(db, root, "old")
    db.add_autopilot("old")
    autopilot.set_goal(db, "old", "Ship", [("CI", "true", None, None, None, None, "733")])
    old, = db.milestones("old")
    assert autopilot.wait_for_push(db, old, "733", "abc", "before")
    old, = db.milestones("old")
    snapshot = db.mark("old", f"push_snapshot:{old.id}")
    db.set_mark("old", f"push_failure:{old.id}", "previous run")
    destination = add(db, root, "new", status="idle")
    monkeypatch.setattr(sessions, "_live_supervisor", lambda *args: destination)
    monkeypatch.setattr(agents, "send_message", lambda *args: None)
    db.add_autopilot("new")
    autopilot.set_goal(db, "new", "Prior goal", [("CI", "true", None)])
    prior, = db.milestones("new")
    db.record_check(prior.id, True, "Passed locally", "prior-sha")
    db.update_autopilot("new", state="done")

    reader = DB(db.path)
    transaction = db.tx
    observed = []

    @contextmanager
    def observe_commit():
        with transaction() as conn:
            yield conn
        current, = reader.milestones("new")
        if current.id != prior.id and not observed:
            observed.append((current, autopilot.push_target(reader, current),
                             reader.mark("new", f"push_snapshot:{current.id}"),
                             reader.mark("new", f"push_failure:{current.id}")))

    monkeypatch.setattr(db, "tx", observe_commit)
    try:
        new = sessions.handover(db, "old", root, pause_old=False)
    finally:
        reader.conn.close()
    carried, = db.milestones(new.id)
    expected = replace(old, id=carried.id, root_id=new.id)
    assert observed == [(expected, "733", snapshot, "previous run")]
    assert carried == expected
    assert autopilot.push_target(db, carried) == "733"
    assert db.mark(new.id, f"push_snapshot:{carried.id}") == snapshot
    assert db.mark(new.id, f"push_failure:{carried.id}") == "previous run"


@pytest.mark.variant("A same-title source edit must not replace the captured command's verdict or target")
def test_after_push_handover_snapshot(db, root, monkeypatch):
    from brindle import autopilot

    add(db, root, "old")
    db.add_autopilot("old")
    set_goal = autopilot.set_goal
    set_goal(db, "old", "Ship", [("CI", "gh pr checks 733", None, None, None, None, "733")])
    old, = db.milestones("old")
    db.record_check(old.id, True, "first verdict", "first-sha")
    destination = add(db, root, "new", status="idle")
    monkeypatch.setattr(sessions, "_live_supervisor", lambda *args: destination)
    monkeypatch.setattr(agents, "send_message", lambda *args: None)

    def edit_before_copy(*args, **kwargs):
        set_goal(db, "old", "Ship", [("CI", "gh pr checks 734", None, None, None, None, "734")])
        return set_goal(*args, **kwargs)

    monkeypatch.setattr(autopilot, "set_goal", edit_before_copy)
    new = sessions.handover(db, "old", root, pause_old=False)
    carried, = db.milestones(new.id)
    assert (carried.check_cmd, autopilot.push_target(db, carried), carried.passed_sha) == (
        old.check_cmd, "733", "first-sha")


@pytest.mark.variant("live legacy --no-autopilot sessions have no driver row")
def test_continue_backfills_a_live_legacy_root_without_enabling_workers(db, root, monkeypatch):
    from brindle import autopilot
    from brindle.service import sessions as service

    boss = add(db, root, "boss", status="idle")
    add(db, root, "w1", mode="assign", parent="boss", status="idle")
    monkeypatch.setattr(agents, "find_running", lambda *a, **k: boss)
    monkeypatch.setattr(agents, "is_alive", lambda a, panes=None: a.id == "boss")
    assert db.conn.execute("SELECT root_id FROM autopilot").fetchall() == []

    continued = service.continue_(db, root)

    assert continued.root.id == boss.id
    assert [r[0] for r in db.conn.execute("SELECT root_id FROM autopilot")] == [boss.id]
    assert db.get_autopilot(boss.id).state == "running"
    assert autopilot.goal_reminder(db, boss.id) is not None
    assert db.get_autopilot("w1") is None


@pytest.mark.parametrize("case", ["clean",
    pytest.param("dirty", marks=pytest.mark.variant("Forgetting a session must preserve its own dirty worktree as well as dirty child worktrees")),
    pytest.param("join-during-rescue", marks=pytest.mark.variant("A chat joining during sidebar rescue keeps the clean worktree")),
    pytest.param("join-before-cascade", marks=pytest.mark.variant("A chat joining after shared-workspace archival keeps its workspace record")),
])
def test_forget_removes_clean_worktrees_keeps_dirty_ones_and_all_branches_and_own_worktree(
    db, root, repo, case, tmp_path, tmp_path_factory, monkeypatch
):
    def build():
        made = tuple(workspaces.create(db, str(repo), b).workspace for b in ("brindle/session-1", "clean-work", "dirty-work"))
        open(os.path.join(made[1].path, "done.txt"), "w").write("x")
        git.commit_all(made[1].path, "finished")
        return made

    own, clean, dirty = workspaces_once("sessions:forget", db, tmp_path, tmp_path_factory, build)
    open(os.path.join(dirty.path, "wip.txt"), "w").write("x")  # uncommitted
    if case == "dirty":
        open(os.path.join(own.path, "wip.txt"), "w").write("x")
    add(db, own, "boss", since=1)
    add(db, clean, "w1", mode="assign", parent="boss", result="ok")
    add(db, dirty, "w2", mode="assign", parent="boss")
    joined = case in ("join-during-rescue", "join-before-cascade")
    if case == "join-during-rescue":
        rescue = workspaces._rescue_sidebar

        def rescue_and_join(db_, ws):
            rescue(db_, ws)
            if ws.id == clean.id:
                add(db, clean, "new")

        monkeypatch.setattr(workspaces, "_rescue_sidebar", rescue_and_join)
    if case == "join-before-cascade":
        db.add_workspace(replace(clean, id="proj/stale", name="stale", tmux_session="stale"))
        delete = db.delete_workspace

        def join_before_delete(ws_id, **kwargs):
            if ws_id == clean.id:
                add(db, clean, "new")
            return delete(ws_id, **kwargs)

        monkeypatch.setattr(db, "delete_workspace", join_before_delete)
    sessions.enforce(db, root.repo_root, now=8 * 86_400)
    assert db.get_agent("boss") is None and db.get_agent("w1") is None
    assert (db.get_agent("new") is not None) == joined
    assert (db.get_workspace(clean.id) is not None) == joined
    assert os.path.exists(clean.path) == joined and os.path.exists(dirty.path)
    assert os.path.exists(own.path) == (case == "dirty") and os.path.exists(root.path)
    assert git.branch_exists(str(repo), "clean-work") and git.branch_exists(str(repo), "dirty-work")
    assert git.branch_exists(str(repo), "brindle/session-1")
    assert git.out(["log", "-1", "--format=%s", "main"], str(repo)) == "init"  # nothing merged


def test_pause_then_resume_uses_the_saved_claude_session(db, root, monkeypatch, tmp_path, request):
    saved = tmp_path / "claude" / "projects" / "p"
    saved.mkdir(parents=True)
    (saved / "sess-boss.jsonl").write_text("{}")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    launched, real_launch = [], agents._launch
    monkeypatch.setattr(agents, "_launch", lambda db, a, ws, **kw: launched.append((a.id, kw)))
    add(db, root, "boss")
    add(db, root, "w1", mode="assign", parent="boss")
    add(db, root, "w2", mode="assign", parent="boss", status="done", result="ok")
    # A fix round the update's own pause left done (the old daemon's code) comes back; one someone closed doesn't.
    for aid, closed in (("w3", None), ("w4", time.time())):
        add(db, root, aid, mode="assign", parent="boss", status="done", result="ok")
        db.update_agent(aid, pipeline="fixing", dismissed_at=closed)
    agents.resume(db, "boss")
    assert db.get_autopilot("boss").enabled
    assert [a for a, _ in launched] == ["boss", "w1", "w3"]  # finished workers stay done
    assert launched[0][1]["resume"] == "sess-boss" and launched[0][1]["prompt"] is None
    assert launched[0][1]["watch_pane"] and not launched[1][1]["watch_pane"]
    # The app's daemon pauses what it runs as the app goes, and the next one resumes it.
    monkeypatch.setattr(agents, "_launch", real_launch)
    _the_app_daemon_pauses_on_its_way_out_and_the_next_start_resumes(db, root, monkeypatch, request)


DEAD_PID = 2**22 + 1    # above any pid_max: no process has it (an app that has gone)


def _the_app_daemon_pauses_on_its_way_out_and_the_next_start_resumes(db, root, monkeypatch, request):
    """The app's daemon (lifecycle.serve, --idle-exit) on the suite's private
    tmux server, stopped as the app stops it (SIGTERM) and left behind by an
    app that was force quit, pausing through the real agents.pause; then the
    next start (resume_after_start)."""
    import asyncio
    import dataclasses
    import signal
    import threading
    from concurrent.futures import ThreadPoolExecutor

    from brindle import company_identity, debuglog, procs, spawn, upgrade
    from brindle.daemon import lifecycle
    from brindle.service import sessions as svc

    here = tmux.current_server()
    monkeypatch.setattr(providers_install, "probe_version", lambda path: "2.1.139")    # Windows asks the CLI: none is run

    def window(session):
        return tmux._tmux("new-session", "-d", "-s", session, "-P", "-F", "#{window_id}", "cat").stdout.strip()

    def session(aid, ws, status, server=here, parent=None, win=""):
        db.add_agent(Agent(aid, ws.id, "supervisor", "claude", parent, "assign" if parent else "interactive",
                           status, win, None, 1000.0, task="t", tmux_server=server))

    session("chat", root, "idle", win=window(root.tmux_session))
    session("helper", root, "running", parent="chat")
    # Its sidebar, in whichever session it followed the person to.
    sidebar = tmux._tmux("new-session", "-d", "-s", "side", "-P", "-F", "#{pane_id}", "cat").stdout.strip()
    tmux.set_pane_tag(sidebar, tmux.SIDEBAR_TAG, "chat")
    db.set_sidebar_pane("chat", sidebar)
    # Another server's session (a demo's, another home's daemon's): its pane id names ours
    # here, and its workspace's tmux session name is a session on this server too.
    other = dataclasses.replace(root, id="ws-other", name="other", tmux_session="shared-name")
    db.add_workspace(other)
    window("shared-name")
    session("foreign", other, "idle", server="elsewhere", win=db.get_agent("chat").tmux_window)
    events, saying = [], []
    # The cull never runs; the daemon still says it's pausing when the pause is over and the cull starts.
    monkeypatch.setattr(svc, "cull_detached", lambda repo_root=None: saying.append(
        lifecycle._pausing_path().read_text()))
    monkeypatch.setattr(procs, "stop", lambda ids, *a, **kw: events.append(("stop", sorted(ids))) or 0)
    # Launches run for real up to their window, which is only counted (and their identity probe,
    # which can be held up below).
    probing, holding, go = [], [], threading.Event()

    def hold(reached):
        """Held in flight until the way out has written its record, or has to wait for this."""
        reached.set()
        go.wait(10)

    monkeypatch.setattr(agents, "_open_window", lambda db_, a, *args, **kw: events.append(("launch", a.id)) or "%0")
    monkeypatch.setattr(tmux, "capture", lambda *a, **kw: "❯ \n? for shortcuts")
    monkeypatch.setattr(agents, "_detach", lambda args: None)
    real_start = spawn.start
    monkeypatch.setattr(spawn, "start", lambda argv, **kw: None if "_after-launch" in argv else real_start(argv, **kw))

    def launch_check(provider, home=None):
        if probing:
            hold(probing.pop())
        return None, None, None

    monkeypatch.setattr(company_identity, "launch_check", launch_check)
    # What serve starts beside its watch, unrelated here; and its process-wide settings, restored after.
    monkeypatch.setattr(spawn, "_gated", spawn._gated)
    monkeypatch.setattr(upgrade, "on_stale_launch", upgrade.on_stale_launch)
    monkeypatch.setattr(debuglog.Uploader, "start", lambda self: None)
    # A sweep still at work in a thread when the app stops the daemon (a slow git on a busy machine).
    # It ends only when the test lets it go: ``swept`` is set when the daemon outwaited it instead.
    # Far longer than the way out takes on the slowest runner: at 5s a slow way out on Windows'
    # runner read as waiting, once in many runs (a daemon that waits fails every run).
    held, swept = threading.Event(), threading.Event()
    monkeypatch.setattr(lifecycle, "_upgrade_sweep", lambda: held.wait(60) or swept.set())
    monkeypatch.setattr(lifecycle, "_reset_window_sizes", lambda: None)
    hook_kept = threading.Event()
    monkeypatch.setattr(lifecycle, "_keep_codex_hook", lambda settle=0.0: hook_kept.set())
    monkeypatch.setattr(lifecycle, "WATCH_INTERVAL", 0.05)
    answer = threading.Event()      # the tmux server answering again, once it is held up below
    # serve leaves the threads asyncio.to_thread started to finish by themselves (lifecycle._run)
    # and their reads to the process's way out (lifecycle.leave): kept here, and drained as the
    # test ends, pass or fail, before its patches are undone.
    executors = []
    real_loop = asyncio.new_event_loop

    def new_event_loop():
        loop = real_loop()
        executors.append(ThreadPoolExecutor(thread_name_prefix="daemon-to-thread"))
        loop.set_default_executor(executors[-1])
        return loop

    def drain():
        """What the daemons left at work runs to its end, its held waits released, and its
        reads stopped as lifecycle.leave would: none of it counts in spawn.running() past
        this test."""
        for waiting in (held, go, answer):
            waiting.set()
        for executor in executors:
            drained = threading.Event()
            threading.Thread(target=lambda pool=executor: (pool.shutdown(wait=True), drained.set())).start()
            while not drained.wait(0.05):
                spawn._stop_reads_at_exit()
        assert spawn.running() == 0

    request.addfinalizer(drain)
    monkeypatch.setattr(lifecycle.asyncio, "new_event_loop", new_event_loop)
    monkeypatch.setattr(lifecycle, "tune_gc", lambda: None)    # leave this test process's collector be
    servers = []
    real_make = lifecycle.make_server
    monkeypatch.setattr(lifecycle, "make_server", lambda app: servers.append(real_make(app)) or servers[-1])

    def stop_the_daemon():
        """The app's stop (daemon.rs stop_daemon): SIGTERM, which reaches the daemon's handlers. On
        Windows no signal does (it would end this very process), and the daemon is asked over its API."""
        if pidctl.WINDOWS:
            info = lifecycle.read_info()
            return info is not None and lifecycle._ask_to_stop(info)
        return os.kill(os.getpid(), signal.SIGTERM)

    def serve(app_gone, after=None):
        """Run the app's daemon until the app stops it (SIGTERM, as daemon.rs
        stop_daemon does; once ``after`` is set) or, the app gone, the daemon
        notices by itself."""
        servers.clear()
        done, noticed = threading.Event(), [True]
        if app_gone:
            monkeypatch.setenv(lifecycle.APP_PID_ENV, str(DEAD_PID))

        def the_app():
            while not done.is_set() and not (servers and servers[0].started):
                done.wait(0.01)
            if after is not None:
                after.wait(10)
            if app_gone and done.wait(10):
                return
            noticed[0] = not app_gone       # a daemon that never noticed is stopped, and fails below
            if not done.is_set():
                stop_the_daemon()

        prev = signal.getsignal(signal.SIGTERM)
        app = threading.Thread(target=the_app)
        app.start()
        try:
            try:
                lifecycle.serve(unix=False, tcp=True, idle_exit=True)
            except SystemExit:      # serve's way out of a SIGTERM
                pass
        finally:
            signal.signal(signal.SIGTERM, signal.SIG_IGN)   # a SIGTERM sent late lands nowhere
            done.set()
            app.join()
            signal.signal(signal.SIGTERM, prev)
        assert noticed[0], "the daemon didn't notice the app had gone"

    # No record, no pause: sessions that couldn't be recorded for the next start keep running.
    lifecycle._resume_path().mkdir()
    assert lifecycle.pause_for_exit() == []
    assert db.get_agent("chat").status == "idle" and tmux.has_session(root.tmux_session)
    lifecycle._resume_path().rmdir()

    # The app's daemon is stopped: it pauses this server's session and records it; the other's is left.
    # Nothing else holds up its exit: not the sweep still running, and not a second stop while it
    # pauses (it outlives the app: the next app, `brindle daemon stop` or a logout can each stop it).
    real_close, stopped_again = agents.close_paused, []

    def close_paused(db_, closings):
        if not stopped_again:
            stopped_again.append(stop_the_daemon())
        real_close(db_, closings)

    monkeypatch.setattr(agents, "close_paused", close_paused)
    # Its start asks the person's login shell for their proxy settings, once (login_shell_env).
    # Only this first daemon's shell exports any: the launches further down run without them.
    mark = login_shell_env.MARK.encode() + b"\0"
    exported = [b"\0" + mark + b"HTTPS_PROXY=http://proxy.corp.example:8080\0" + mark]
    monkeypatch.setattr(login_shell_env, "_run", lambda argv, **kw: subprocess.CompletedProcess(
        argv, 0, exported.pop() if exported else b"", b""))
    serve(app_gone=False)
    if pidctl.WINDOWS:      # no login shell there to ask (login_shell_env._login_shell): nothing is read
        assert exported and login_shell_env.for_launch("codex", environ={}) == {}
    else:
        assert not exported and login_shell_env.for_launch("codex", environ={}) == {
            "HTTPS_PROXY": "http://proxy.corp.example:8080"}
    assert stopped_again and lifecycle.read_info() is None, "a second stop cut the way out short"
    assert not swept.is_set(), "the daemon waited for the sweep before it paused and exited"
    assert hook_kept.wait(5), "the Codex hook's trust wasn't looked at when the daemon started"
    held.set()
    assert [db.get_agent(a).status for a in ("chat", "helper", "foreign")] == ["paused", "paused", "idle"]
    assert not tmux.has_session(root.tmux_session) and tmux.has_session("shared-name")
    assert not tmux.has_session("side") and db.get_sidebar_pane("chat") is None
    assert lifecycle._read_resume() == [{"id": "chat", "server": here}]
    # It told the app to wait for its pause (daemon.rs stop_daemon), and not past it.
    assert saying == [f"{os.getpid()}\n"] and not lifecycle._pausing_path().exists()
    recoveries = []

    class Recovery(lifecycle.Recovery):
        def __init__(self):
            super().__init__()
            recoveries.append(self)

    real_record = lifecycle._record_resume

    def record(entries):
        written = real_record(entries)
        if recoveries[-1].stopping.is_set():    # the way out's, not the start's counting a try
            go.set()
        return written

    monkeypatch.setattr(lifecycle, "Recovery", Recovery)
    monkeypatch.setattr(lifecycle, "RESUME_WAIT", 0)
    monkeypatch.setattr(lifecycle, "_record_resume", record)
    # The next is stopped while it brings the session back (having stopped what the cull never
    # did), its launch held up in its identity probe: the way out records and pauses without
    # waiting for that probe, nothing is launched past its pause, and the session is recorded again.
    probed = threading.Event()
    probing.append(probed)
    serve(app_gone=False, after=probed)
    assert recoveries[-1].idle.wait(10), "the held resume never ended"
    assert events == [("stop", ["chat", "helper"])] and db.get_agent("chat").status == "paused"
    assert lifecycle._read_resume() == [{"id": "chat", "server": here, "tries": 1}]     # still under way when recorded
    # The start after that brings it back, once, having stopped what the cull never did first.
    events.clear()
    db.set_status("helper", "processing")   # launched past the pause (a queued task's helper): comes back too
    assert lifecycle.resume_after_start() == ["chat"]
    assert events == [("stop", ["chat", "helper"]), ("launch", "chat"), ("launch", "helper")]
    lifecycle._resume_path().unlink()       # these counted windows can't confirm it to tmux

    # The app is force quit, and the tmux server stops answering: the pause is cut short at its
    # budget (the server answers with a failure once the daemon has gone).
    events.clear()
    for aid in ("chat", "helper"):
        db.set_status(aid, "idle")
    db.update_agent("chat", tmux_window=window(root.tmux_session))
    tmux.set_pane_tag(db.get_agent("chat").tmux_window, tmux.AGENT_TAG, "chat")

    def close(**targets):
        answer.wait()
        raise tmux.TmuxError("tmux kill-window: server busy")

    monkeypatch.setattr(tmux, "close", close)
    monkeypatch.setattr(lifecycle, "PAUSE_BUDGET", 0.2)
    serve(app_gone=True)
    answer.set()
    assert [db.get_agent(a).status for a in ("chat", "helper", "foreign")] == ["paused", "paused", "idle"]
    assert tmux.has_session(root.tmux_session) and tmux.has_session("shared-name")
    assert lifecycle._read_resume() == [{"id": "chat", "server": here}]
    # The next start closes what that pause left and stops what is left first.
    assert lifecycle.resume_after_start() == ["chat"]
    assert not tmux.has_session(root.tmux_session)
    assert events == [("stop", ["chat", "helper"]), ("launch", "chat"), ("launch", "helper")]

    # A record made on another tmux server isn't resumed here.
    lifecycle._record_resume([{"id": "chat", "server": "elsewhere"}])
    assert lifecycle.resume_after_start() == [] and len(events) == 3


class _NoClientTmux:
    """A tmux server with no client attached, in place of tmux._tmux: each window
    keeps its size, and a new one takes its session's default-size, else 80x24."""

    def __init__(self):
        self.panes, self.default_size, self.ids = {}, {}, itertools.count(1)

    def open(self, session, name, size, agent=""):
        pane = f"%{next(self.ids)}"
        self.panes[pane] = {"#{pane_id}": pane, "#{window_id}": f"@{pane[1:]}", "#{session_name}": session,
                            "#{window_name}": name, "#{window_width}": str(size[0]), "#{window_height}": str(size[1]),
                            "#{pane_dead}": "0", f"#{{{tmux.AGENT_TAG}}}": agent}
        return pane

    def has(self, session):
        return any(p["#{session_name}"] == session for p in self.panes.values())

    def drop(self, session):
        self.panes = {k: p for k, p in self.panes.items() if p["#{session_name}"] != session}
        self.default_size.pop(session, None)

    def size(self, pane):
        return int(self.panes[pane]["#{window_width}"]), int(self.panes[pane]["#{window_height}"])

    def run(self, cmd):
        verb, flag = cmd[0], lambda f: cmd[cmd.index(f) + 1]
        if verb == "has-session":
            return "", 0 if self.has(flag("-t").removeprefix("=")) else 1
        if verb == "new-session":
            self.open(flag("-s"), "shell", (int(flag("-x")), int(flag("-y"))) if "-x" in cmd else (80, 24))
        elif verb == "set-option" and "default-size" in cmd:
            self.default_size[flag("-t")] = tuple(int(n) for n in cmd[cmd.index("default-size") + 1].split("x"))
        elif verb == "new-window":
            session = flag("-t").removeprefix("=").removesuffix(":")
            return self.open(session, flag("-n"), self.default_size.get(session, (80, 24))), 0
        elif verb == "list-panes" and "-a" in cmd:
            return "\n".join(re.sub(r"#\{[^}]+\}", lambda m: p.get(m.group(0), ""), flag("-F"))
                             for p in self.panes.values()), 0
        elif verb == "kill-window":
            self.panes = {k: p for k, p in self.panes.items() if flag("-t") not in (k, p["#{window_id}"])}
            self.default_size = {s: v for s, v in self.default_size.items() if self.has(s)}
        elif verb == "kill-session":
            self.drop(flag("-t").removeprefix("="))
        return "", 0

    def __call__(self, *args, **kw):
        out, code = "", 0
        for is_separator, cmd in itertools.groupby(args, lambda a: a == ";"):
            if not is_separator:
                out, code = self.run(list(cmd))
        return subprocess.CompletedProcess(args, code, out, "")


@pytest.mark.parametrize("session_survives", [
    pytest.param(True, marks=pytest.mark.variant(
        "a surviving tmux session keeps its stale default size: recovery must resize it before opening the resumed chat")),
    pytest.param(False, marks=pytest.mark.variant(
        "the update also takes the tmux session down: the windows must be rebuilt at the remembered size, not tmux's 80x24")),
])
def test_update_relaunch_recovered_windows_start_at_the_size_the_app_left_them(db, root, monkeypatch, session_survives):
    # The daemon has no terminal and no view is attached yet when it recovers, so each
    # window came back at tmux's 80x24 (a 49-column chat beside the sidebar) and the
    # resumed TUI drew there, to be resized under it when the app showed it.
    server = _NoClientTmux()
    monkeypatch.setattr(tmux, "_tmux", server)
    add(db, root, "chat", status="idle")
    server.open(root.tmux_session, "shell", (80, 24))
    pane = server.open(root.tmux_session, "chat", (171, 54), agent="chat")
    db.update_agent("chat", tmux_window=pane, tmux_server=tmux.current_server())
    # Bigger, but a terminal panel's and not an agent's: it says nothing about the chat's view.
    server.open("brindle-app", "shell", (300, 80))

    assert lifecycle.pause_for_exit() == ["chat"]
    assert pane not in server.panes
    server.drop(root.tmux_session)
    if session_survives:
        server.open(root.tmux_session, "shell", (80, 24))
    monkeypatch.setattr(agents, "_launch",
                        lambda db_, a, ws, **kw: agents._open_window(db_, a, ws, "chat", STAY, False))

    assert lifecycle.resume_after_start() == ["chat"]
    assert server.size(db.get_agent("chat").tmux_window) == (171, 54)


def _recorded_sessions(db, root, monkeypatch, sessions):
    """Paused sessions on the resume record, given as (id, tmux session) most
    recently active first. All paused at the same moment and recorded in the
    opposite order: only what they did before the pause tells them apart."""
    import dataclasses

    from brindle import procs
    from brindle.daemon import lifecycle

    here, paused_at = tmux.current_server(), time.time() + 1000
    for rank, (aid, session) in enumerate(sessions):
        if db.get_workspace(f"ws-{session}") is None:
            db.add_workspace(dataclasses.replace(root, id=f"ws-{session}", name=session, tmux_session=session))
        db.add_agent(Agent(aid, f"ws-{session}", "supervisor", "claude", None, "interactive", "paused", "", None,
                           time.time(), paused_at, "t", tmux_server=here))
        db.conn.execute("INSERT INTO events (ts, kind, root_id) VALUES (?, 'agent.status', ?)",
                        (paused_at - rank - 1, aid))
    lifecycle._record_resume([{"id": aid, "server": here} for aid, _ in reversed(sessions)])
    monkeypatch.setattr(procs, "stop", lambda ids, *a, **kw: 0)
    # These lifecycle tests launch stand-in programs that don't draw a CLI prompt.
    monkeypatch.setattr(tmux, "capture", lambda *a, **kw: "❯ \n? for shortcuts")


def test_recovery_lists_queued_sessions_as_resuming_and_failed_ones_as_paused(db, monkeypatch):
    from types import SimpleNamespace

    from starlette.requests import Request

    from brindle.daemon import routes_read
    from brindle.db import Workspace

    ws = Workspace("proj", "/proj", "proj", "root", "main", None, "/proj", None, "proj", 1)
    db.add_workspace(ws)
    for aid in ("first", "queued", "exhausted", "foreign", "manual"):
        add(db, ws, aid)
    db.update_agent("first", created_at=2, status_since=20)
    db.update_agent("queued", created_at=1, status_since=10)
    for aid, stopped in (("exhausted", 50), ("foreign", 40), ("manual", 30)):
        db.update_agent(aid, status_since=stopped)
    panes = tmux.PaneSnapshot()
    monkeypatch.setattr(tmux, "current_server", lambda: None)
    monkeypatch.setattr(tmux, "list_panes", lambda: panes)
    monkeypatch.setattr(agents, "same_server", lambda *a: True)
    monkeypatch.setattr(procs, "stop", lambda *a, **kw: 0)
    monkeypatch.setattr(spawn, "wait_for_room", lambda *a, **kw: None)
    monkeypatch.setattr(lifecycle, "RESUME_PARALLEL", 1)
    monkeypatch.setattr(lifecycle, "_read_viewed", lambda: "first")
    lifecycle._record_resume([{"id": "first", "server": None}, {"id": "queued", "server": None},
                              {"id": "exhausted", "server": None, "tries": lifecycle.RESUME_TRIES},
                              {"id": "foreign", "server": "elsewhere"}])
    recovery = lifecycle.Recovery()
    request = Request({"type": "http", "query_string": b"repo=" + quote(paths.native("/proj")).encode(),   # as stored
                       "app": SimpleNamespace(state=SimpleNamespace(recovery=recovery))})

    def statuses(db_):
        return {row["id"]: row["status"] for row in routes_read.list_sessions.__wrapped__(db_, request)}

    seen, launching, orders, progress_roots = [], [], [], []

    def resume(db_, root_id, **kw):
        seen.append(statuses(db_))
        progress_roots.append(recovery.progress()["roots"])
        transitions = [list(seen[-1])]
        # During launch it leaves both the paused list and the live-pane list.
        db_.set_status(root_id, "starting")
        starting = statuses(db_)
        launching.append((root_id, starting.get(root_id)))
        transitions.append(list(starting))
        # Its position stays the same when tmux can see the pane, too.
        pane = f"%{root_id}"
        db_.update_agent(root_id, tmux_window=pane)
        panes[pane] = True
        db_.set_status(root_id, "idle")
        transitions.append(list(statuses(db_)))
        orders.append(transitions)
        panes.pop(pane)
        db_.set_status(root_id, "paused")
        raise agents.AgentError("launch failed")

    monkeypatch.setattr(agents, "resume", resume)
    # The daemon's first answers, before its start has begun: decided from the record and the DB as it
    # starts, those it will bring back are resuming already and the rest paused, never one, then the other.
    lifecycle.expect_on_start(recovery)
    assert statuses(db) == {"first": "resuming", "queued": "resuming", "exhausted": "paused",
                            "foreign": "paused", "manual": "paused"}
    assert recovery.progress()["pending"] == ["first", "queued"]
    assert recovery.progress()["roots"] == {"first": "pending", "queued": "pending"}
    assert lifecycle.resume_after_start(recovery) == []
    assert seen[0] == {"first": "resuming", "queued": "resuming", "exhausted": "paused",
                       "foreign": "paused", "manual": "paused"}
    assert progress_roots == [
        {"exhausted": "failed", "first": "pending", "foreign": "skipped", "queued": "pending"},
        {"exhausted": "failed", "first": "failed", "foreign": "skipped", "queued": "pending"},
    ]
    assert seen[1]["first"] == "paused" and seen[1]["queued"] == "resuming"
    assert launching == [("first", "resuming"), ("queued", "resuming")]
    assert orders[0] == [["first", "queued", "exhausted", "foreign", "manual"]] * 3
    assert set(statuses(db).values()) == {"paused"}
    # Which sessions this start was about stays known after it has ended (the app's rows may predate it).
    assert recovery.brought() == ["first", "queued"]


def test_psmux_answers_a_window_kill_once_the_window_no_longer_lists(monkeypatch):
    """psmux answers a kill-window before the window is gone, so the pane a caller lists again
    right after (agents.settle_panes, on the way back from a pause that couldn't close it) was
    still there, and its session was never brought back."""
    dialect, looks = tmux.Psmux(), []
    monkeypatch.setattr(tmux.Psmux, "GATE_POLL", 0)
    monkeypatch.setattr(dialect, "_send", lambda base, cmd, *a: subprocess.CompletedProcess(cmd, 0, "", ""))

    def send(base, cmd, input, authorize):      # listed for two looks after the kill, then gone
        looks.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, "@300001\n" if len(looks) < 3 else "@400001\n", "")

    monkeypatch.setattr(dialect, "send", send)

    assert dialect._killed([], ("kill-window", "-t", "$3:@1"), "@300001", None, None).returncode == 0
    assert len(looks) == 3


@pytest.mark.variant("a staged file already under the process's name (the other writer's, open or mid-replace) must not lose the record")
def test_recording_the_resume_list_stages_it_under_a_name_nothing_else_uses(brindle_home):
    """The way out and the recovery thread both record it. A staged file under one name per
    process let the second writer find the first's (open, or mid-replace: Windows then refused
    the replace and the record was lost); each records under a name of its own."""
    path = lifecycle._resume_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    (path.parent / f"{path.name}.{os.getpid()}").mkdir()      # what the other writer's staged file would be

    assert lifecycle._record_resume([{"id": "chat", "server": "here"}])
    assert lifecycle._read_resume() == [{"id": "chat", "server": "here"}]


@pytest.mark.variant("concurrent recovery must overlap distinct tmux sessions while serializing chats sharing one session")
def test_a_start_brings_sessions_back_at_once_most_recently_active_first(db, root, monkeypatch):
    import threading

    from brindle.daemon import lifecycle

    # Two chats in one tmux session: one's pause would close the other's windows.
    _recorded_sessions(db, root, monkeypatch, [("recent", "a"), ("same-tmux", "a"), ("older", "b"), ("oldest", "c")])
    monkeypatch.setattr(lifecycle, "RESUME_PARALLEL", 2)
    together, began = threading.Barrier(2), []

    def resume(db_, root_id, *, gate, **kw):
        began.append(db_.get_agent(root_id).id)     # each thread on its own connection, or sqlite refuses
        with gate():                                # launches overlap too: the gate doesn't line them up
            together.wait(5)

    monkeypatch.setattr(agents, "resume", resume)
    assert sorted(lifecycle.resume_after_start()) == ["older", "oldest", "recent", "same-tmux"]
    assert set(began[:2]) == {"recent", "older"} and set(began[2:]) == {"same-tmux", "oldest"}


@pytest.mark.parametrize("case", [pytest.param("back", marks=pytest.mark.variant("The viewed session must recover ahead of more recently active sessions")), pytest.param("switched", marks=pytest.mark.variant("reported wait: a session opened during recovery waited behind those not yet begun")), pytest.param("unreadable", marks=pytest.mark.variant(
    "a viewed-session file that isn't UTF-8 raised past the OSError handler and stopped every session coming back"))])
def test_viewed_session_comes_back_first(db, root, monkeypatch, case):
    """The session the app showed last is taken first, though it was the
    least recently at work (the others come back beside it: see
    test_relaunch_parallel), and one the person opens meanwhile goes before
    those not yet begun. A record of it that can't be read loses nothing."""
    from brindle.daemon import lifecycle

    _recorded_sessions(db, root, monkeypatch, [("recent", "a"), ("older", "b"), ("viewed", "c")])
    lifecycle.record_viewed("viewed")
    if case == "unreadable":
        lifecycle._viewed_path().write_bytes(b"\xff\xfe")
    monkeypatch.setattr(lifecycle, "RESUME_PARALLEL", 1)     # one at a time: the order they're taken in shows
    recovery, began = lifecycle.Recovery(), []

    def resume(db_, root_id, **kw):
        began.append(root_id)
        if root_id == "viewed" and case == "switched":
            recovery.prioritize("older")

    monkeypatch.setattr(agents, "resume", resume)
    assert sorted(lifecycle.resume_after_start(recovery)) == ["older", "recent", "viewed"]
    assert began == {"back": ["viewed", "recent", "older"], "switched": ["viewed", "older", "recent"],
                     "unreadable": ["recent", "older", "viewed"]}[case]


@pytest.mark.variant("real incident: after an update the person's sessions each waited ~3 s for room on a busy CPU")
def test_on_a_busy_cpu_the_persons_sessions_come_back_viewed_first_without_waiting_for_room(db, monkeypatch):
    """Reported: after an update every session sat 3 s waiting for room on a
    loaded machine before it even began. The person's own sessions only wait
    for critical memory, all at once."""
    from brindle.daemon import lifecycle
    from brindle.db import Workspace

    ws = Workspace("proj", "/proj", "proj", "root", "main", None, "/proj", None, "proj", 1)
    _recorded_sessions(db, ws, monkeypatch, [("recent", "a"), ("older", "b"), ("viewed", "c")])
    lifecycle.record_viewed("viewed")
    recovery, checks = lifecycle.Recovery(), []
    monkeypatch.setattr(lifecycle, "RESUME_BUSY_WAIT", 60)
    monkeypatch.setattr(spawn, "POLL", 0)
    monkeypatch.setattr(spawn, "pressure", lambda: 1)

    def has_room(waits=True):   # never any room; a wait that goes round again would hold the session up
        checks.append(1)
        if len(checks) > 3:
            recovery.stopping.set()
        return False

    monkeypatch.setattr(spawn, "_has_room", has_room)
    monkeypatch.setattr(agents, "resume", lambda db_, root_id, **kw: None)
    monkeypatch.setattr(agents, "panes_match", lambda *a, **kw: True)
    assert sorted(lifecycle.resume_after_start(recovery)) == ["older", "recent", "viewed"]


@pytest.mark.variant("stop racing concurrent recovery must finish an in-flight launch and retain preflight and unstarted sessions")
def test_stopped_during_concurrent_recovery_a_launch_finishes_and_the_rest_stay_pending(db, root, monkeypatch, caplog):
    import re
    import threading

    from brindle.daemon import lifecycle

    from brindle import debuglog

    monkeypatch.setattr(debuglog, "staff", lambda: True)
    monkeypatch.setattr(debuglog, "_publish_timings", debuglog._write_timings)
    _recorded_sessions(db, root, monkeypatch, [("launching", "a"), ("preflight", "b"), ("unstarted", "c")])
    monkeypatch.setattr(lifecycle, "RESUME_PARALLEL", 2)
    monkeypatch.setattr(lifecycle, "RESUME_WAIT", 0)    # only the launch in flight holds stop up
    recovery = lifecycle.Recovery()
    under_way, finish, launched = threading.Barrier(3), threading.Event(), []

    def resume(db_, root_id, *, gate, **kw):
        if root_id == "launching":
            with gate():
                under_way.wait(5)
                finish.wait(5)
                launched.append(root_id)
        else:
            under_way.wait(5)
            recovery.stopping.wait(5)
            with gate():                # past the stop: agents.Cancelled, nothing launched
                launched.append(root_id)

    monkeypatch.setattr(agents, "resume", resume)
    result = []
    start = threading.Thread(target=lambda: result.extend(lifecycle.resume_after_start(recovery)))
    start.start()
    under_way.wait(5)
    stopped = []
    stop = threading.Thread(target=lambda: stopped.append((recovery.stop(), list(launched))))
    stop.start()
    assert recovery.stopping.wait(5)
    finish.set()
    stop.join(5)
    start.join(5)
    pending, seen = stopped[0]
    assert seen == ["launching"] and result == ["launching"]    # stop returned after the launch under way, none later
    assert {"preflight", "unstarted"} <= {e["id"] for e in pending}     # handed to the way out to record again
    assert sorted(e["id"] for e in recovery.pending) == ["preflight", "unstarted"]
    assert not any(e.get("tries") for e in recovery.pending)    # stopped: that's no failed try
    # The log says how long the step it was cancelled in took: that may be the slow one.
    assert re.search(r"session preflight recovery: .*resume \d+\.\d+s \(cancelled\)", caplog.text)


def test_recovery_progress_counts_sessions_as_they_finish(db, root, monkeypatch):
    from brindle import signin_pause
    from brindle.daemon import lifecycle

    _recorded_sessions(db, root, monkeypatch, [("back", "a"), ("held", "a"), ("bad", "a"), ("later", "a")])   # one lane, in turn
    recovery, seen = lifecycle.Recovery(), []
    held_now: list[str] = []
    monkeypatch.setattr(signin_pause, "paused_for_signin", lambda: list(held_now))

    def resume(db_, root_id, **kw):
        seen.append(recovery.progress())
        if root_id == "bad":
            raise agents.AgentError("no")
        if root_id == "back":
            _open_pane(db_, db_.get_agent(root_id))
            held_now.append("held")     # held for sign-in before its turn: reconciled with no chat release

    monkeypatch.setattr(agents, "resume", resume)
    lifecycle.resume_after_start(recovery)
    assert [(p["done"], p["total"]) for p in seen] == [(0, 4), (1, 4), (2, 4), (3, 4)]
    assert sorted(seen[3]["pending"]) == ["bad", "later"]   # confirmed back or settled: gone; failed: still to come
    assert [p["roots"] for p in seen] == [
        {"back": "pending", "bad": "pending", "held": "pending", "later": "pending"},
        {"back": "released", "bad": "pending", "held": "pending", "later": "pending"},
        {"back": "released", "bad": "pending", "held": "finished", "later": "pending"},
        {"back": "released", "bad": "failed", "held": "finished", "later": "pending"},
    ]
    assert [p["finished"] for p in seen] == [[], ["back"], ["back", "held"], ["back", "bad", "held"]]
    assert "held" not in recovery.released
    assert recovery.progress() is None      # over: the app's line goes


class Crash(BaseException):
    """The daemon dying at this point: nothing in brindle handles it."""


def _real_launches(monkeypatch):        # on the suite's tmux server, with a harmless program for the CLI
    monkeypatch.setattr(providers.ClaudeCode, "command",
                        lambda self, ctx: STAY if pidctl.WINDOWS else ["/bin/sh", "-c", "exec cat"])
    monkeypatch.setattr(providers.ClaudeCode, "can_resume", staticmethod(lambda ref: True))
    monkeypatch.setattr(company_identity, "launch_check", lambda provider, home=None: (None, None, None))
    monkeypatch.setattr(agents, "_detach", lambda args: None)
    monkeypatch.setattr(agents, "_ensure_sidebar", lambda *a, **kw: None)
    monkeypatch.setattr(spawn, "start", lambda argv, **kw: None)


# A psmux that holds a pane's own tag (its set-option) until the file ``held`` exists, then passes
# every command to the real one.
HOLDER = """import pathlib, subprocess, sys, threading
if {tag!r} in sys.argv:
    for _ in range(600):
        if pathlib.Path({held!r}).exists():
            break
        threading.Event().wait(0.05)
sys.exit(subprocess.call([{real!r}, *sys.argv[1:]]))
"""


def _live_windows(agent_id=None):
    return [p for p in tmux.agent_panes() if p.alive and agent_id in (None, p.agent)]


def _open_pane(db, a, launched=True):   # what a launch leaves in tmux
    ws = db.get_workspace(a.workspace_id)
    tmux.ensure_session(ws.tmux_session, ws.path, {})
    pane = tmux.new_window(ws.tmux_session, a.id, ws.path, STAY, {}, tag=(tmux.AGENT_TAG, a.id))
    if launched:
        tmux.mark_launched(pane)
    db.set_status(a.id, "starting")
    db.update_agent(a.id, tmux_window=pane, tmux_server=tmux.current_server())
    return pane


@pytest.mark.parametrize("step, who", [
    pytest.param("status", "w1", marks=pytest.mark.variant("worker launch dies before its status write, after its chat has launched")),
    pytest.param("session", "w1", marks=pytest.mark.variant("worker has a starting status but dies before ensuring its tmux session")),
    pytest.param("tag", "w1", marks=pytest.mark.variant("worker pane exists when the parent dies before writing its ownership tag")),
    pytest.param("self_tag", "w1", marks=pytest.mark.variant("untagged child wakes after recovery and must not become a second worker")),
    pytest.param("record", "w1", marks=pytest.mark.variant("owned worker pane exists before its window is recorded in the database")),
    pytest.param("helper", "w1", marks=pytest.mark.variant("worker window is recorded but its after-launch helper has not started")),
    pytest.param("mark", "w1", marks=pytest.mark.variant("worker helper started but the pane has no launch completion mark")),
    pytest.param("finished", "w1", marks=pytest.mark.variant("all launches finished before the crash so recovery must reuse their panes")),
    pytest.param("status", "chat", marks=pytest.mark.variant("root launch dies before its status write, leaving no live chat to recover around")),
    pytest.param("gate", "chat", marks=pytest.mark.variant("root pane exists but its child has not been released through the launch gate")),
])
def test_recovery_reconciles_from_tmux_after_a_crash_at_each_step_of_a_launch(db, root, monkeypatch, tmp_path, step, who):
    _recorded_sessions(db, root, monkeypatch, [("chat", "a")])
    add(db, root, "w1", mode="assign", parent="chat")
    _real_launches(monkeypatch)
    armed, current, real_launch, real_self_tag = [True], [None], agents._launch, tmux._tags_itself

    def crash_before(owner, attr, when=lambda *a, **kw: True):
        real = getattr(owner, attr)

        def wrapped(*a, **kw):
            if armed[0] and current[0] == who and when(*a, **kw):
                armed[0] = False
                raise Crash
            return real(*a, **kw)

        monkeypatch.setattr(owner, attr, wrapped)

    def held_self_tag(command, tag, launch):    # the pane's own tagging hasn't run when recovery looks
        wait = shlex.join([*tmux._base(), "wait-for", "held"])
        tagged = real_self_tag(command, tag, launch)
        return ["/bin/sh", "-c", f'{wait}; exec "$@"', "x", *tagged] if armed[0] else tagged

    monkeypatch.setattr(agents, "_launch", lambda db_, a, ws, **kw: current.__setitem__(0, a.id) or real_launch(db_, a, ws, **kw))
    held = tmp_path / "held"
    if step == "self_tag" and isinstance(tmux.DIALECT, tmux.Psmux):
        # psmux's pane tags itself in its launcher (Psmux.pane_main), through the psmux its launch
        # file names: here a stand-in that holds the tag's set-option until ``held`` exists.
        holder, real_pane_argv = conftest._windows_program(tmp_path / "psmux-held", HOLDER.format(
            tag=tmux.AGENT_TAG, held=str(held), real=shutil.which(tmux._bin()) or tmux._bin())), tmux.Psmux.pane_argv

        def held_pane_argv(self, *a, **kw):
            with monkeypatch.context() as launch:
                if armed[0]:
                    launch.setenv("BRINDLE_TMUX_BIN", str(holder))
                return real_pane_argv(self, *a, **kw)

        monkeypatch.setattr(tmux.Psmux, "pane_argv", held_pane_argv)
    elif step == "self_tag":
        monkeypatch.setattr(tmux, "_tags_itself", held_self_tag)
    agent_tag = (tmux, "_set_for_launch", lambda pane, launch, key, value: key == tmux.AGENT_TAG)
    points = {"status": (DB, "set_status", lambda s, aid, status, *a, **kw: status != "paused"),
              "session": (tmux, "ensure_session"), "tag": agent_tag, "self_tag": agent_tag,
              "record": (DB, "update_agent", lambda s, aid, **kw: "tmux_window" in kw), "gate": (tmux, "open_gate"),
              "helper": (spawn, "start", lambda argv, **kw: "_after-launch" in argv),
              "mark": (tmux, "mark_launched"),
              "finished": (knowledge, "note")}      # every launch done, the first thing after
    crash_before(*points[step])
    with pytest.raises(Crash):
        agents.resume(db, "chat", settle=True)
    assert lifecycle.resume_after_start() == ["chat"]
    if step == "self_tag" and isinstance(tmux.DIALECT, tmux.Psmux):
        held.touch()        # the old child, let go now: it must have been closed
    elif step == "self_tag":
        tmux._tmux("wait-for", "-S", "held")
    panes = _live_windows()
    assert sorted(p.agent for p in panes) == ["chat", "w1"] and all(p.launched for p in panes)
    assert sum("w1" in name for name in tmux.windows(root.tmux_session)) == 1 and lifecycle._read_resume() is None


@pytest.mark.parametrize("hangs_in", [
    pytest.param("commit", marks=pytest.mark.variant("committed launch wakes after shutdown before its starting status was written")),
    pytest.param("ensure_session", marks=pytest.mark.variant("launch wakes after shutdown while ensuring its tmux session, before any pane exists")),
    "new_window",
])
def test_recovery_reconciles_from_tmux_after_a_launch_the_way_out_gave_up_on(db, root, monkeypatch, hangs_in):
    from brindle.service import sessions as svc

    _recorded_sessions(db, root, monkeypatch, [("chat", "a")])
    _real_launches(monkeypatch)
    monkeypatch.setattr(lifecycle, "RESUME_WAIT", 0)
    monkeypatch.setattr(lifecycle, "LAUNCH_WAIT", 0)
    monkeypatch.setattr(svc, "cull_detached", lambda repo_root=None: None)
    inside, release, real_commit = threading.Event(), threading.Event(), agents._gate_commit

    def hang(step):
        if step == hangs_in and not inside.is_set():
            inside.set()
            release.wait(10)

    def held(owner, attr):
        real = getattr(owner, attr)
        monkeypatch.setattr(owner, attr, lambda *a, **kw: hang(attr) or real(*a, **kw))

    monkeypatch.setattr(agents, "_gate_commit", lambda hold: real_commit(hold) or hang("commit"))   # status not yet written
    held(tmux, "ensure_session")
    held(tmux, "new_window")
    recovery = lifecycle.Recovery()
    start = threading.Thread(target=lifecycle.resume_after_start, args=(recovery,))
    start.start()
    assert inside.wait(5)
    leaving = threading.Thread(target=lifecycle.pause_for_exit, args=(recovery,))
    leaving.start()
    leaving.join(10)
    assert not leaving.is_alive() and [e["id"] for e in lifecycle._read_resume()] == ["chat"]
    release.set()           # it wakes past the pause, and writes and opens what it likes
    start.join(10)
    assert lifecycle.resume_after_start() == ["chat"]
    assert len(_live_windows("chat")) == 1 and lifecycle._read_resume() is None


def test_a_resume_that_hangs_ends_the_start_and_stays_on_the_record(db, root, monkeypatch):
    _recorded_sessions(db, root, monkeypatch, [("hung", "a")])
    lifecycle.record_viewed("hung")
    monkeypatch.setattr(lifecycle, "RESUME_STALL", 0)
    recovery, release = lifecycle.Recovery(), threading.Event()
    monkeypatch.setattr(agents, "resume", lambda db_, root_id, **kw: release.wait(10))
    try:
        assert lifecycle.resume_after_start(recovery) == [] and recovery.progress() is None
        assert [e["id"] for e in lifecycle._read_resume()] == ["hung"]
        assert not recovery.head.is_set()
    finally:
        release.set()
        [t.join(5) for t in threading.enumerate() if t.name.startswith("brindle-resume-")]


@pytest.mark.parametrize("clean_stops", [
    pytest.param(False, marks=pytest.mark.variant("repeated daemon crashes must preserve the accumulated failed recovery attempts")),
    pytest.param(True, marks=pytest.mark.variant("clean shutdown between failed recoveries must not reset the attempt cap")),
])
def test_a_session_that_cant_come_back_is_tried_a_few_times_then_left_paused(db, root, monkeypatch, clean_stops):
    from brindle.service import sessions as svc

    _recorded_sessions(db, root, monkeypatch, [("chat", "a")])
    tried = []      # each try as a launch does it, the daemon dying before its window
    monkeypatch.setattr(agents, "resume", lambda db_, root_id, **kw: tried.append(root_id) or db_.set_status(root_id, "starting"))
    monkeypatch.setattr(svc, "cull_detached", lambda repo_root=None: None)
    for _ in range(lifecycle.RESUME_TRIES):
        lifecycle.resume_after_start()
        clean_stops and lifecycle.pause_for_exit()
        assert lifecycle._read_resume()
    assert lifecycle.resume_after_start() == [] and len(tried) == lifecycle.RESUME_TRIES
    assert db.get_agent("chat").status == "paused" and lifecycle._read_resume() is None


@pytest.mark.parametrize("tries, launched, chat_stays, status", [
    pytest.param(0, ["w1", "w2"], True, "idle", marks=pytest.mark.variant("live root is kept while missing workers return and the sign-in-held worker stays paused")),
    pytest.param(2, [], False, "idle", marks=pytest.mark.variant("exhausted recovery attempts must close a live root rather than leave a half-running session")),
    pytest.param(0, ["chat", "w1", "w2"], False, "failed", marks=pytest.mark.variant("failed root still owns an unfinished pane that must be replaced before the session returns")),
])
def test_recovery_of_a_half_running_session(db, root, monkeypatch, tries, launched, chat_stays, status):
    _recorded_sessions(db, root, monkeypatch, [("chat", "a")])
    add(db, root, "w1", mode="assign", parent="chat")
    add(db, root, "w2", mode="assign", parent="chat", status="starting")    # its launch died before its window
    add(db, root, "w3", mode="assign", parent="chat")       # held for sign-in: that sweep's to bring back
    state = signin_pause._load()
    state["paused"]["w3"] = {"provider": "claude", "reason": signin_pause.NO_IDENTITY, "identity": ""}
    signin_pause._save(state)
    chat = _open_pane(db, db.get_agent("chat"), launched=status != "failed")
    db.set_status("chat", status)
    lifecycle._record_resume([{"id": "chat", "server": tmux.current_server(), "tries": tries}])
    opened = []
    monkeypatch.setattr(agents, "_launch", lambda db_, a, ws, **kw: opened.append(a.id) or _open_pane(db_, a))
    lifecycle.resume_after_start()
    assert sorted(opened) == launched and tmux.window_alive(chat) == chat_stays
    assert db.get_agent("w2").status == ("starting" if launched else "paused") and lifecycle._read_resume() is None


@pytest.mark.parametrize("kill, stray, launches, status", [
    pytest.param("raises", "chat", [], "starting", marks=pytest.mark.variant("tmux refuses root-pane teardown, so recovery must retain the record even past the attempt cap")),
    pytest.param("does nothing", "chat", [], "starting", marks=pytest.mark.variant("tmux reports successful teardown but the root pane stays alive, so recovery must check liveness")),
    pytest.param("does nothing", "chat", [], "failed", marks=pytest.mark.variant("failed database status must not hide a root pane that survives teardown")),
    pytest.param("does nothing", "w1", ["w1"], "starting", marks=pytest.mark.variant("worker launch fails after opening a pane that survives cleanup while its root is already live")),
])
def test_a_pane_that_wont_close_holds_its_session_back_however_long_that_takes(db, root, monkeypatch, kill, stray, launches, status):
    _recorded_sessions(db, root, monkeypatch, [("chat", "a")])
    opened, real_kill = [], tmux.kill_window

    def launch(db_, a, ws, **kw):
        opened.append(a.id)
        _open_pane(db_, a, launched=False)
        raise agents.AgentError("no helper")

    if stray == "w1":
        add(db, root, "w1", mode="assign", parent="chat")
    _open_pane(db, db.get_agent("chat"), launched=stray == "w1")
    db.set_status("chat", status)
    monkeypatch.setattr(agents, "_launch", launch)
    monkeypatch.setattr(tmux, "kill_window", mock.Mock(side_effect=tmux.TmuxError("busy") if kill == "raises" else None))
    for _ in range(lifecycle.RESUME_TRIES + 1):      # past giving up on it, too
        lifecycle.resume_after_start()
        assert opened == launches and _live_windows(stray) and lifecycle._read_resume()
    monkeypatch.setattr(tmux, "kill_window", real_kill)
    assert lifecycle.resume_after_start() == [] and opened == launches
    assert not _live_windows() and lifecycle._read_resume() is None


@pytest.mark.variant("an old launch writes into a reused pane id; only the new launch token counts, and duplicate owned panes invalidate confirmation")
def test_only_one_pane_whose_own_launch_finished_confirms_a_session(db, root):
    add(db, root, "chat", status="idle")
    pane = _open_pane(db, db.get_agent("chat"), launched=False)
    older = tmux.NewPane(pane)      # an older launch, waking after a tmux restart gave this id to the new pane
    older.launch = "older"
    tmux.mark_launched(older)
    tmux._set_for_launch(pane, "older", tmux.AGENT_TAG, "someone-else")     # its ownership write, likewise refused
    assert tmux.get_pane_tag(pane, tmux.LAUNCHED_TAG) is None and tmux.get_pane_tag(pane, tmux.AGENT_TAG) == "chat"
    tmux.set_pane_tag(pane, tmux.LAUNCHED_TAG, "older")     # and should its mark land anyway, it counts for nothing
    tmux.set_pane_tag(pane, tmux.AGENT_TAG, "someone-else")     # nor does its claim to the pane
    assert not agents.panes_match(db, "chat", set()) and _live_windows("chat") and not _live_windows("someone-else")
    tmux.mark_launched(pane)
    assert agents.panes_match(db, "chat", set()) and agents.settle_panes(db, [db.get_agent("chat")]) == {"chat"}
    _open_pane(db, db.get_agent("chat"))
    assert not agents.panes_match(db, "chat", set())


def test_a_try_that_cant_be_counted_launches_nothing(db, root, monkeypatch):
    _recorded_sessions(db, root, monkeypatch, [("chat", "a")])
    real, tried = lifecycle._record_resume, []
    monkeypatch.setattr(lifecycle, "_record_resume", lambda entries: False)
    monkeypatch.setattr(agents, "resume", lambda db_, root_id, **kw: tried.append(root_id))
    lifecycle.resume_after_start()
    assert tried == [] and [e["id"] for e in lifecycle._read_resume()] == ["chat"]
    monkeypatch.setattr(lifecycle, "_record_resume", real)
    lifecycle.resume_after_start()
    assert tried == ["chat"]


def test_a_worker_the_sign_in_sweep_has_brought_back_is_left_to_it(db, root, monkeypatch):
    _recorded_sessions(db, root, monkeypatch, [("chat", "a")])
    add(db, root, "w1", mode="assign", parent="chat")
    state = signin_pause._load()
    state["paused"]["w1"] = {"provider": "claude", "reason": "signed out", "identity": "me"}
    signin_pause._save(state)
    stopped, launched, inside, release = [], [], threading.Event(), threading.Event()
    committed, real_held = threading.Event(), signin_pause.paused_for_signin
    monkeypatch.setattr(procs, "stop", lambda ids, *a, **kw: stopped.extend(ids) or 0)

    def launch(db_, a, ws, **kw):
        _open_pane(db_, a)
        launched.append(a.id)
        if a.id == "w1":
            inside.set()
            release.wait(10)

    def sweep():                # to its end: its record of the worker goes with it
        state, base = signin_pause._load(), signin_pause._load()
        signin_pause._resume(DB(), state, "claude", signin_pause.Check("ok", ident="me"))
        signin_pause._commit(state, base)
        committed.set()

    monkeypatch.setattr(agents, "_launch", launch)
    # What recovery reads, it reads once that record has gone.
    monkeypatch.setattr(signin_pause, "paused_for_signin", lambda: committed.wait(10) and real_held())
    sweeping = threading.Thread(target=sweep)
    sweeping.start()
    assert inside.wait(5)
    recovering = threading.Thread(target=lifecycle.resume_after_start)
    recovering.start()
    release.set()
    sweeping.join(10)
    recovering.join(10)
    assert launched == ["w1", "chat"] and "w1" not in stopped and len(_live_windows("w1")) == 1


@pytest.mark.parametrize("lookup_fails, status", [
    pytest.param(False, "idle", marks=pytest.mark.variant("pausing one live chat must preserve a second chat sharing its tmux session")),
    pytest.param(False, "failed", marks=pytest.mark.variant("a second chat marked failed still has a live pane that prevents shared-session teardown")),
    pytest.param(True, "failed", marks=pytest.mark.variant("failed pane-placement lookup must preserve the shared session even when its other chat is marked failed")),
])
def test_pausing_a_chat_leaves_another_chat_in_its_tmux_session_running(db, root, monkeypatch, lookup_fails, status):
    def chat(aid, *make):
        pane = tmux._tmux(*make, "-P", "-F", "#{pane_id}", "cat").stdout.strip()
        tmux.set_pane_tag(pane, tmux.AGENT_TAG, aid)
        add(db, root, aid, status=status)       # marked failed, its pane can still be alive
        db.update_agent(aid, tmux_window=pane, tmux_server=tmux.current_server())
        return pane

    mine = chat("one", "new-session", "-d", "-s", root.tmux_session)
    other = chat("two", "new-window", "-t", f"={root.tmux_session}:")
    if lookup_fails:
        monkeypatch.setattr(tmux, "pane_places", mock.Mock(side_effect=tmux.TmuxTimeout("no answer")))
    agents.pause(db, "one", stop_procs=False, stop_local_models=False)
    assert not tmux.window_alive(mine) and tmux.window_alive(other)


@pytest.mark.parametrize("failing, error, status, carries_on, live_chat, collected, opens", [
    pytest.param("boss", agents.AgentError, "paused", False, False, False, False, marks=pytest.mark.variant("root failure before a pane opens restores paused status and prevents worker launches")),
    pytest.param("boss", OSError, "paused", False, False, False, True, marks=pytest.mark.variant("root launch raises an operating-system error after opening its pane, which must be cleaned up")),
    pytest.param("w1", agents.AgentError, "failed", True, False, False, False, marks=pytest.mark.variant("worker failure after this resume launched its root must not prevent sibling workers returning")),
    pytest.param("w1", agents.LaunchTaken, "starting", True, False, False, False, marks=pytest.mark.variant("a competing path owns the worker launch, so this resume must not mark that worker failed")),
    pytest.param("w1", agents.AgentError, "failed", True, True, False, False, marks=pytest.mark.variant("worker-only resume against an already live root must mark the failed worker and continue its siblings")),
    pytest.param("w1", agents.AgentError, "paused", True, True, True, False, marks=pytest.mark.variant("caller collecting unstarted workers must receive the failed worker paused for a later attempt")),
])
def test_a_launch_that_fails_in_a_resume(db, root, monkeypatch, failing, error, status, carries_on, live_chat, collected, opens):
    add(db, root, "boss")
    add(db, root, "w1", mode="assign", parent="boss")
    add(db, root, "w2", mode="assign", parent="boss")
    launched = []
    monkeypatch.setattr(procs, "stop", lambda ids, *a, **kw: 0)

    def launch(db_, a, ws, **kw):
        db_.set_status(a.id, "starting")    # as a launch does before its window opens
        if a.id == failing:
            opens and _open_pane(db_, a, launched=False)
            raise error("no")
        launched.append(a.id)

    monkeypatch.setattr(agents, "_launch", launch)
    if live_chat:
        db.set_status("boss", "idle")
        monkeypatch.setattr(agents, "is_alive", lambda a, panes=None: a.id == "boss")
    kw = {"only": {"w1", "w2"}} if live_chat else {}
    left = set() if collected else None
    with mock.MagicMock() if carries_on else pytest.raises(error):
        agents.resume(db, "boss", unstarted=left, **kw)
    assert db.get_agent(failing).status == status and ("w2" in launched) == carries_on
    assert left == ({"w1"} if collected else None) and not _live_windows(failing)


@pytest.mark.variant("the 2026-11-11 incident: an update restart left resumed sessions paused")
def test_a_sidebar_drawn_during_recovery_leaves_an_older_resumed_session_running(db, root, monkeypatch):
    # The 15:06 restart: a sidebar listed the panes before an older session's
    # chat window opened, with a newer session live, and marked the older one
    # paused as a chat that had gone, after its resume had brought it back.
    from brindle import view

    _recorded_sessions(db, root, monkeypatch, [("older", "a")])
    here = tmux.current_server()
    db.add_agent(Agent("newer", "ws-a", "supervisor", "claude", None, "interactive", "idle", "%live", None,
                       time.time() + 10, time.time(), "t", tmux_server=here))
    panes = tmux.PaneSnapshot(here)     # listed before the older chat's window opened
    panes["%live"] = True

    def launch(db_, a, ws, **kw):
        db_.set_status(a.id, "starting")    # as a launch does before its window opens
        view.snapshot(db_, ws.repo_root, panes=panes)
        db_.update_agent(a.id, tmux_window="%older", tmux_server=here)

    monkeypatch.setattr(agents, "_launch", launch)
    assert lifecycle.resume_after_start() == ["older"]
    assert db.get_agent("older").status == "starting"


def test_a_second_resume_of_a_session_waits_and_never_launches_beside_the_first(db, root, monkeypatch):
    add(db, root, "boss")
    monkeypatch.setattr(agents, "RESUME_LOCK_WAIT", 0.01)
    launched = []
    monkeypatch.setattr(agents, "_launch", lambda db_, a, ws, **kw: launched.append(a.id))
    with pipeline._file_lock("resume-boss"):
        with pytest.raises(agents.AgentError, match="still being resumed"):
            agents.resume(db, "boss")
    assert launched == []


@pytest.mark.variant("critical pressure must override the real admission gate's zero-running-children escape")
def test_critical_memory_holds_a_recovery_even_with_nothing_running(monkeypatch):
    stop = threading.Event()
    monkeypatch.setattr(spawn, "_gated", True)
    monkeypatch.setattr(spawn, "_running", 0)
    monkeypatch.setattr(spawn, "pressure", lambda: stop.set() or spawn.PRESSURE_CRITICAL)
    spawn.wait_for_room(stop)
    assert stop.is_set()        # it looked at memory, though nothing runs, and held until told to stop


def test_resume_reads_only_needed_keys_and_key_timing(db, root, monkeypatch, caplog):
    from dataclasses import replace
    from brindle import autopilot, debuglog, identity_lock, keystore, profiles, tasks

    pending, checked, answer = [], [], [True]

    def staff():
        checked.append(answer[0])
        if isinstance(answer[0], Exception):
            raise answer[0]
        return answer[0]

    monkeypatch.setattr(debuglog, "staff", staff)
    monkeypatch.setattr(debuglog, "_publish_timings", pending.append, raising=False)
    now, names = [100.0], ["ANTHROPIC_API_KEY", "PROFILE_API_KEY", "GEMINI_API_KEY"]
    real_profile = profiles.load_profile
    monkeypatch.setattr(profiles, "load_profile", lambda name, repo_root=None:
                        replace(real_profile(name, repo_root), api_key_env=names[1]))

    def advance(seconds, result=None):
        now[0] += seconds
        return result

    clock = mock.Mock(wraps=time)
    clock.monotonic = lambda: now[0]
    for module in (agents, keystore, spawn):
        monkeypatch.setattr(module, "time", clock)
    monkeypatch.setattr(keystore, "_keychain_reads", {})
    stores = {name: keystore.KeychainStore("timing", name) for name in names}
    blob = keystore._encode({"value": "secret-timing-value", "updated_at": 7})
    stores[names[1]]._read.blob, stores[names[1]]._read.expires = blob, 1000.0

    class ReadLock:
        def __enter__(self):
            advance(2)

        def __exit__(self, *args):
            pass

    for name, store in stores.items():
        store._read.lock = ReadLock()
        monkeypatch.setenv(name, "")
    for name, value in zip(names, ("saved-session-value", "fresh-recovery-value")):
        db.set_session_credential("chat", name, "saved-session-value")
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(keystore, "_key_store", lambda name: stores[name])
    monkeypatch.setattr(keystore, "known_among", lambda wanted, *a, **kw: advance(1, [n for n in names if n in wanted]))
    monkeypatch.setattr(providers, "invalidate_signed_in", lambda: advance(0.5))
    real_admit = spawn._admit
    monkeypatch.setattr(spawn, "_admit", lambda *a, **kw: advance(0.5, real_admit(*a, **kw)))
    monkeypatch.setattr(spawn, "_run_read", lambda argv, *a: advance(3, subprocess.CompletedProcess(argv, 0, blob, "")))
    real_write = db.set_session_credential
    monkeypatch.setattr(db, "set_session_credential", lambda *a: advance(0.25, real_write(*a)))
    monkeypatch.setattr(identity_lock, "ensure", lambda a: advance(0.75))
    monkeypatch.setattr(agents, "settle_panes", lambda *a: set())
    monkeypatch.setattr(autopilot, "reload_goals_file", lambda *a: advance(0.5))
    monkeypatch.setattr(providers.ClaudeCode, "can_resume", staticmethod(lambda ref: advance(1, True)))
    monkeypatch.setattr(pipeline, "on_resumed", lambda *a: advance(1.25))

    def queued_tasks(*a):
        advance(1.5)
        agents._window_seconds.get().append(0.5)   # a queued launch's window belongs to tasks

    monkeypatch.setattr(tasks, "on_resumed", queued_tasks)

    def launch(*a, **kw):
        advance(7)
        agents._window_seconds.get().append(4)

    monkeypatch.setattr(agents, "_launch", launch)
    add(db, root, "chat")
    agents.resume(db, "chat", gate=lifecycle.Recovery().launching,
                  recovery_env={names[0]: "saved-session-value", names[1]: "fresh-recovery-value"})
    assert db.get_session_credentials("chat") == {
        names[0]: "secret-timing-value", names[1]: "fresh-recovery-value"}
    assert len(pending) == 1 and not checked and not caplog.records
    debuglog._write_timings(pending.pop())
    details = [r.args[1] for r in caplog.records if isinstance(r.args, tuple)
               and len(r.args) == 2 and isinstance(r.args[1], dict)]
    # Two `security` calls: the keychain listing (not understood here, so it rules nothing out), then the key.
    assert details == [{"invalidate_s": 0.5, "known_names_s": 1.0, "key_loads_s": 11.0,
                        "key_reads": 2, "key_cached": 1, "key_lock_s": 4.0, "security_s": 6.0,
                        "credential_writes_s": 0.5, "identity_s": 0.75, "settle_panes_s": 0.0,
                        "procs_stop_s": 0.0, "goals_s": 0.5,
                        "provider_prep_s": 1.0, "launch_s": 3.0, "pipeline_s": 1.25, "tasks_s": 1.5}]
    assert "secret-timing-value" not in caplog.text and all(name not in caplog.text for name in names)
    # Exercise both lifecycle timing lines through the real startup dispatcher.
    db.update_agent("chat", tmux_server=tmux.current_server())
    monkeypatch.setattr(lifecycle, "_read_resume", lambda: [{"id": "chat", "server": tmux.current_server()}])
    monkeypatch.setattr(lifecycle, "_record_resume", lambda entries: True)
    monkeypatch.setattr(agents, "panes_match", lambda *a: True)
    monkeypatch.setattr(procs, "stop", lambda *a, **kw: 0)
    caplog.clear()
    assert lifecycle.resume_after_start() == ["chat"]
    assert not caplog.records and len(pending) == 1
    debuglog._write_timings(pending.pop())
    assert len(caplog.records) == 5
    for value in (False, None, RuntimeError("offline")):
        answer[0] = value
        caplog.clear()
        before = len(checked)
        assert lifecycle.resume_after_start() == ["chat"]
        assert len(checked) == before and len(pending) == 1 and not caplog.records
        debuglog._write_timings(pending.pop())
        assert not caplog.records
    real_resume = agents.resume
    monkeypatch.setattr(agents, "resume", mock.Mock(side_effect=agents.AgentError("unavailable")))
    assert lifecycle.resume_after_start() == []
    debuglog._write_timings(pending.pop())
    assert len(caplog.records) == 1 and caplog.records[0].exc_info
    monkeypatch.setattr(agents, "resume", real_resume)
    answer[0] = True
    caplog.clear()
    agents.resume(db, "chat")
    assert not caplog.records


@pytest.mark.variant("each launch step is timed per agent and provider through the real launch path")
def test_resume_launch_step_timing(db, root, monkeypatch, caplog):
    """The real launch, its slow dependencies replaced by ones that move a fake clock."""
    from types import SimpleNamespace

    from brindle import company_identity, debuglog, launch_health, preflight, provider_homes, upgrade

    monkeypatch.setattr(debuglog, "staff", lambda: True)
    now = [100.0]
    clock = mock.Mock(wraps=time)
    clock.monotonic = lambda: now[0]
    monkeypatch.setattr(agents, "time", clock)

    def slow(module, name, seconds, result=None):
        def fn(*a, **kw):
            now[0] += seconds
            return result() if callable(result) else result
        monkeypatch.setattr(module, name, fn)

    monkeypatch.setattr(agents, "settle_panes", lambda *a, **kw: set())
    slow(agents, "_prepare_launch_health", 0.0)
    monkeypatch.setattr(agents, "_profile_for", lambda *a: SimpleNamespace(name="p", model="m", setting_sources=None))
    for module, name, result in ((upgrade, "check_launch", None), (preflight, "turned_off", None),
                                 (agents, "model_problem", None), (agents, "launch_blockers", []),
                                 (company_identity, "launch_check", (None, None, None)),
                                 (agents, "launch_identity", ({}, None, ())),
                                 (agents.pane_auth, "key_problem", None), (providers, "trust_folder", None),
                                 (providers, "claude_chrome_chosen", None), (agents, "_open_window", "%1"),
                                 (launch_health, "bind", None), (launch_health, "helper_token", ()),
                                 (spawn, "start", None), (tmux, "mark_launched", None)):
        slow(module, name, 0.0, result)
    slow(provider_homes, "decide", 0.0)
    slow(tmux, "mark_launched", 0.5)
    slow(providers.ClaudeCode, "command", 1.5, ["claude"])
    slow(providers, "trust_codex_project", 0.25)
    slow(providers.Codex, "command", 4.0, ["codex"])
    slow(company_identity, "launch_check", 0.75, (None, None, None))
    monkeypatch.setattr(agents, "managed", lambda root: None)
    monkeypatch.setattr(agents, "_add_dirs_warning", lambda *a: None)
    monkeypatch.setattr(agents, "_window_environment", lambda *a: ({}, [], None, [], {}))
    monkeypatch.setattr(signin_pause, "record_launch", lambda a: None)
    add(db, root, "chat")
    add(db, root, "w1", mode="assign", parent="chat")
    db.update_agent("w1", provider="codex")
    resumed = agents.resume(db, "chat", gate=lifecycle.Recovery().launching)
    assert {a.id for a in resumed} == {"chat", "w1"}      # both launches ran to the end
    details = [r.args[1] for r in caplog.records if isinstance(r.args, tuple)
               and len(r.args) == 2 and isinstance(r.args[1], dict)]
    steps = details[0]["launch_steps"]
    assert steps["w1"]["mark_launched_s"] == 0.5          # a step after the window opened
    assert {k: steps["chat"][k] for k in ("provider", "command_s", "company_identity_s")} == {
        "provider": "claude", "command_s": 1.5, "company_identity_s": 0.75}
    assert {k: steps["w1"][k] for k in ("provider", "command_s", "codex_trust_s")} == {
        "provider": "codex", "command_s": 4.0, "codex_trust_s": 0.25}


@pytest.mark.parametrize("early", [
    pytest.param(False, marks=pytest.mark.variant("Opening a session during another recovery must move it ahead of queued sessions")),
    True,
], ids=["while-busy", "before-ordered"])
def test_recovery_opened_session_first(db, root, monkeypatch, early):
    from starlette.applications import Starlette
    from starlette.routing import Route
    from starlette.testclient import TestClient

    from brindle.daemon.app import prioritize_recovery

    _recorded_sessions(db, root, monkeypatch, [("busy", "a"), ("second", "b"), ("opened", "c")])
    monkeypatch.setattr(lifecycle, "RESUME_PARALLEL", 1)
    recovery, inside, go, order = lifecycle.Recovery(), threading.Event(), threading.Event(), []
    if early:   # opened while the start still puts its sessions in order (the app already lists them pending)
        real_order = lifecycle._most_recent_first
        monkeypatch.setattr(lifecycle, "_most_recent_first",
                            lambda db_, entries: recovery.prioritize("opened") or real_order(db_, entries))
        go.set()

    def resume(db_, root_id, **kw):
        order.append(root_id)
        if root_id == "busy":
            inside.set()
            go.wait(10)

    monkeypatch.setattr(agents, "resume", resume)
    app = Starlette(routes=[Route("/p", prioritize_recovery, methods=["POST"])])
    app.state.recovery = recovery
    start = threading.Thread(target=lifecycle.resume_after_start, args=(recovery,))
    start.start()
    assert inside.wait(5)
    with TestClient(app) as client:
        for opened in ("opened", "busy", "nobody"):     # already launching, or none such: nothing happens
            assert client.post("/p", json={"root": opened}).status_code == 200
    go.set()
    start.join(10)
    assert order == (["opened", "busy", "second"] if early else ["busy", "opened", "second"])


@pytest.mark.variant("generated child shell must refuse to execute its payload when its tmux ownership write fails")
def test_a_pane_that_cant_say_whose_it_is_runs_nothing(tmp_path, monkeypatch):
    if isinstance(tmux.DIALECT, tmux.Psmux):    # psmux's panes tag themselves in brindle's own launcher
        argv = tmux.DIALECT.pane_argv(["prog"], str(tmp_path), {}, [], (tmux.AGENT_TAG, "chat"), "0123456789ab")
        children = []

        def start(base, args, input=None, **kwargs):    # every pane option set, but the tag refused
            return subprocess.CompletedProcess(args, 1 if tmux.AGENT_TAG in args else 0, "", "")

        monkeypatch.setattr(tmux, "_start", start)
        monkeypatch.setattr(tmux.Psmux, "own_pane", lambda self: "%300001")
        monkeypatch.setattr(tmux.Psmux, "run_child", lambda self, *a: children.append(a) or 0)
        for name in ("BRINDLE_TMUX_BIN", "BRINDLE_TMUX_SOCKET"):    # what pane_main sets for its pane
            monkeypatch.setenv(name, os.environ.get(name, ""))
        assert tmux.DIALECT.pane_main(argv[4:]) == 1 and children == []
    else:
        tmux._tmux("new-session", "-d", "-s", "own", "cat")
        ran, real_base = tmp_path / "ran", tmux._base
        monkeypatch.setattr(tmux, "_base", lambda: [real_base()[0], "-L", "no-such-server"])
        command = tmux._tags_itself(["/bin/sh", "-c", f"touch {ran}"], (tmux.AGENT_TAG, "chat"))
        monkeypatch.setattr(tmux, "_base", real_base)
        over = shlex.join([*real_base(), "wait-for", "-S", "over"])
        tmux._tmux("new-window", "-t", "=own:", "--", "/bin/sh", "-c", f'"$@"; {over}', "x", *command)
        tmux._tmux("wait-for", "over")
        assert not ran.exists()


@pytest.mark.parametrize("level, checks", [
    pytest.param(1, 1, marks=pytest.mark.variant("Busy CPU alone must not hold session recovery indefinitely")),
    (spawn.PRESSURE_CRITICAL, 2),
])
def test_a_recovery_wait_gives_up_on_busy_cpu_but_holds_for_critical_memory(monkeypatch, level, checks):
    import threading

    stop, seen = threading.Event(), []
    monkeypatch.setattr(spawn, "POLL", 0)
    monkeypatch.setattr(spawn, "_has_room", lambda waits=True: seen.append(1) and False)

    def pressure():         # the wait goes round again only for critical pressure: this ends it then
        stop.set()
        return level

    monkeypatch.setattr(spawn, "pressure", pressure)
    spawn.wait_for_room(stop, busy_limit=0)
    assert len(seen) == checks


def test_a_start_waits_for_room_and_a_stop_ends_the_wait(db, root, monkeypatch):
    from brindle import spawn
    from brindle.daemon import lifecycle

    _recorded_sessions(db, root, monkeypatch, [("chat", "a")])
    recovery, began = lifecycle.Recovery(), []
    monkeypatch.setattr(spawn, "_has_room", lambda waits=True: recovery.stopping.set())
    monkeypatch.setattr(agents, "resume", lambda db_, root_id, **kw: began.append(root_id))
    assert lifecycle.resume_after_start(recovery) == [] and began == []
    assert [e["id"] for e in recovery.stop()] == ["chat"]


@pytest.mark.variant("another session changing the process environment must not replace a failed agent's recovery credential")
@pytest.mark.parametrize("inherited", [None, "unrelated"])
def test_a_failed_agent_gets_its_own_sessions_key_while_another_session_resumes(db, root, monkeypatch, inherited):
    from brindle import procs

    name = "ANTHROPIC_API_KEY"
    if inherited is None:
        monkeypatch.delenv(name, raising=False)
    else:
        monkeypatch.setenv(name, inherited)
    monkeypatch.setattr(procs, "stop", lambda ids, *a, **kw: 0)
    add(db, root, "boss", status="failed")
    seen = []

    def launch(db_, a, ws, **kw):
        assert os.environ.get(name) == inherited  # the daemon still sees its original Claude login
        monkeypatch.setenv(name, "another-sessions-choice")
        seen.append(agents.agent_env(ws, a.id, a).get(name))

    monkeypatch.setattr(agents, "_launch", launch)
    agents.resume(db, "boss", recovery_env={name: "this-sessions-choice"})
    assert seen == ["this-sessions-choice"]


@pytest.mark.parametrize("mode, result, stage, session, plan, queued, status, says", [
    ("assign", "reported", "fixing", True, None, False, "processing", "continue your task"),    # agent 44196488's incident
    ("assign", "reported", "fixing", False, None, False, "processing", "missing check for None"),
    ("assign", "reported", "resolving", False, None, False, "processing", "conflicts with its base"),
    ("review", None, None, True, None, False, "processing", "continue your task"),
    ("assign", None, None, True, "proposed", False, "starting", None),      # its plan waits on its supervisor
    ("assign", None, None, True, None, True, "starting", None),     # a queued message starts its turn
    ("assign", "reported", "reviewing", True, None, False, "done", None),   # its report stands
    ("assign", "reported", "fixing", True, "merged", False, "done", None),  # merged by hand during the pause
])
def test_what_was_at_work_carries_on_after_a_pause_and_resume(
        db, root, monkeypatch, mode, result, stage, session, plan, queued, status, says):
    from brindle import company_identity, spawn
    monkeypatch.setattr(providers.ClaudeCode, "can_resume", staticmethod(lambda ref: True))
    monkeypatch.setattr(providers_install, "probe_version", lambda path: "2.1.139")    # Windows asks the CLI: none is run
    opened = {}     # launches run for real up to their window, whose command is only recorded
    monkeypatch.setattr(agents, "_open_window",
                        lambda db_, a, ws, name, argv, *args, **kw: opened.update({a.id: " ".join(argv)}) or "%0")
    monkeypatch.setattr(agents, "_detach", lambda args: None)
    monkeypatch.setattr(spawn, "start", lambda argv, **kw: None)
    monkeypatch.setattr(company_identity, "launch_check", lambda provider, home=None: (None, None, None))
    here = tmux.current_server()
    add(db, root, "boss", status="idle")
    add(db, root, "w1", mode=mode, parent="boss", status="processing", result=result)
    pane = tmux._tmux("new-session", "-d", "-s", "w1-pane", "-P", "-F", "#{pane_id}", "cat").stdout.strip()
    chat = tmux._tmux("new-session", "-d", "-s", root.tmux_session, "-P", "-F", "#{pane_id}", "cat").stdout.strip()
    db.update_agent("boss", tmux_window=chat, tmux_server=here)
    db.update_agent("w1", tmux_window=pane, tmux_server=here, pipeline=stage,
                    plan_state=plan if plan != "merged" else None, session_ref="sess-w1" if session else None)
    head = git.out(["rev-parse", "HEAD"], root.path)
    if stage == "fixing":
        db.add_review(root.id, head, "rev", False, "missing check for None")
    if queued:
        db.enqueue("w1", "the supervisor's follow-up", "boss")
    assert agents.is_alive(db.get_agent("w1"))
    agents.pause(db, "boss", stop_procs=False, stop_local_models=False)
    if plan == "merged":
        db.set_merged(root.id, head)
    agents.resume(db, "boss")
    assert db.get_agent("w1").status == status and ("w1" in opened) == (status != "done")
    if "w1" in opened:
        assert ("--resume" in opened["w1"]) == session
        assert says in opened["w1"] if says else agents.HEADLESS_CONTINUE not in opened["w1"]


@pytest.mark.variant("No start hook and mail waiting at once: each alone is covered, and together they left a real worker idle")
def test_a_codex_worker_with_mail_waiting_is_told_to_carry_on_as_it_launches(db, root, monkeypatch):
    # Worker 61c8e1fd: cut off mid-turn with its supervisor's message queued, it came back with no
    # prompt and sat at 'starting'. Codex has no start hook, so mail waits on its screen being read.
    monkeypatch.setattr(procs, "stop", lambda ids, *a, **kw: 0)
    monkeypatch.setattr(agents, "_codex_conversation", lambda db_, a, ws: ("sess-w1", None))
    add(db, root, "boss", status="idle")
    add(db, root, "w1", mode="assign", parent="boss", status="processing")
    db.update_agent("w1", provider="codex")
    db.enqueue("w1", "the supervisor's follow-up", "boss")
    agents.pause(db, "boss", stop_procs=False, stop_local_models=False)
    launched = {}
    monkeypatch.setattr(agents, "_launch", lambda db_, a, ws, *, prompt, resume, **kw: launched.update({a.id: (resume, prompt)}))
    agents.resume(db, "boss")
    assert launched["w1"] == ("sess-w1", agents.HEADLESS_CONTINUE)
    assert db.pending_count("w1") == 1      # its mail still follows

CUT_TOOL = {"type": "user", "message": {"role": "user", "content": [{"type": "tool_result", "content": "done"}]}}
CLAUDE_ESC = [{"type": "user", "message": {"role": "user", "content": [
                  {"type": "text", "text": "[Request interrupted by user]"}]}},
              {"type": "user", "message": {"role": "user", "content": "<command-name>/exit</command-name>"}}]
CODEX_ESC = [{"type": "event_msg", "payload": {"type": "task_started"}},
             {"type": "event_msg", "payload": {"type": "turn_aborted", "reason": "interrupted"}}]
CODEX_DONE = [*CODEX_ESC[:1], {"type": "event_msg", "payload": {"type": "task_complete"}}]


@pytest.mark.variant("each way a chat stops, and what it was doing, is a path that left a real one idle or would "
                     "restart work that had ended; they differ by stored state and the CLI's record, not by line")
@pytest.mark.parametrize("provider, status, cut, record, more, says", [
    ("claude", "processing", "pause", [CUT_TOOL], None, "middle of a turn"),    # it sat idle for hours
    ("claude", "processing", "crash", [CUT_TOOL], None, "middle of a turn"),    # no pause was recorded
    ("codex", "processing", "pause", CODEX_ESC[:1], None, "middle of a turn"),  # came back as a new, empty chat
    ("claude", "waiting", "pause", [CUT_TOOL], "background", "npm test"),   # its result would never arrive
    ("claude", "waiting", "pause", [CUT_TOOL], "job", None),        # brindle's own job outlives the restart
    ("claude", "processing", "died", [CUT_TOOL], None, "middle of a turn"),     # with its terminal, as in a reboot
    ("claude", "processing", "closed", [CUT_TOOL], None, "middle of a turn"),
    ("claude", "processing", "finished", [CUT_TOOL], None, None),   # its turn ended as the pause came
    ("claude", "processing", "pause", CLAUDE_ESC, None, None),      # Esc, then closed: theirs to restart
    ("codex", "processing", "pause", CODEX_ESC, None, None),
    ("codex", "processing", "pause", CODEX_DONE, None, None),   # stopped before its notify said so
    ("codex", "waiting", "pause", CODEX_DONE, "background", "npm test"),
])
def test_a_supervisor_stopped_at_work_carries_on(db, root, monkeypatch, tmp_path, provider, status, cut, record,
                                                 more, says):
    from brindle import view

    monkeypatch.setattr(providers.ClaudeCode, "can_resume", staticmethod(lambda ref: True))
    monkeypatch.setattr(procs, "stop", lambda ids, *a, **kw: 0)
    add(db, root, "boss", status=status)
    if provider == "claude":
        transcript = tmp_path / "sess-boss.jsonl"
        db.update_agent("boss", task="", transcript_path=str(transcript))
    else:   # still in its first turn, in a home its profile names, read from its own folder
        monkeypatch.setattr(agents, "_effective_window_env", lambda *a, **kw: {"CODEX_HOME": "profile-home"})
        transcript = Path(root.path) / "profile-home" / "sessions" / time.strftime("%Y/%m/%d") / "rollout-1-sess-boss.jsonl"
        transcript.parent.mkdir(parents=True)
        record = [{"type": "session_meta", "payload": {"id": "sess-boss", "source": "cli"}}, *record]
        db.update_agent("boss", provider=provider, task="", session_ref=None)
        agents._codex_pre_tool_hook(db, "boss", {"session_id": "sess-boss", "tool_name": "Bash",
                                                 "tool_input": {"command": "ls"}})
    transcript.write_text("".join(json.dumps(entry) + "\n" for entry in record))
    if more in ("background", "job"):
        with db.tx() as c:
            c.execute("INSERT INTO agent_waits (agent_id, kind, description, since, last_progress_at, last_output_at) "
                      "VALUES ('boss', ?, 'npm test', 1, 1, 1)", (more,))
    launched = []

    def launch(db_, a, ws, *, prompt, resume, **kw):
        launched.append((resume, prompt))
        db_.set_status(a.id, "starting")

    def pause():
        agents.pause(db, "boss", stop_procs=False, stop_local_models=False)

    monkeypatch.setattr(agents, "_launch", launch)
    if cut == "pause":
        pause()
        pause()     # again, as the app quits
    elif cut == "finished":
        with monkeypatch.context() as m:    # between the pause's read of it and its write
            m.setattr(db, "end_native_subagents", lambda agent_id: db.set_status(agent_id, "idle"))
            pause()
    elif cut == "died":
        view.record_stopped(db, [db.get_agent("boss")])
    elif cut == "closed":
        with monkeypatch.context() as m:
            m.setattr(agents, "is_alive", lambda *a, **kw: True)
            m.setattr(agents, "owns_pane", lambda *a, **kw: True)
            m.setattr(agents, "_stop", lambda *a, **kw: None)
            agents.close(db, "boss", panes={})
    agents.resume(db, "boss", settle=cut == "crash")
    (ref, prompt), = launched
    assert ref == "sess-boss" and (says in prompt if says else prompt is None)
    assert not prompt or agents._brindle_input(db, "boss", prompt)    # never taken for the person speaking
    pause()     # it exited as it came up, before it took that in
    agents.resume(db, "boss")
    assert launched[1] == launched[0]
    db.set_status("boss", "idle")
    pause()
    agents.resume(db, "boss")
    assert launched[2] == ("sess-boss", None)


@pytest.mark.skipif(sys.platform == "win32", reason="a pty (pty, termios, fcntl) holding a real tmux client: Windows has no pty")
def test_a_resumed_chat_is_shown_with_its_conversation_and_sidebar(db, root, monkeypatch, tmp_path):
    status, chat_rows = "on", 39
    # #264: the resumed conversation was drawn in a detached 80x24 window, then
    # resized by the sidebar's split and again by the terminal attaching, and
    # Claude Code, which wipes what it drew when resized, showed a black screen.
    # The stub draws a conversation, wipes it on a resize as Claude Code does,
    # and records the size it drew at.
    import fcntl
    import pty
    import termios    # the person's terminal is a pty: the tmux this runs on is POSIX's

    from brindle import cli

    saved = tmp_path / "claude-config" / "projects" / "p"
    saved.mkdir(parents=True)
    (saved / "sess-boss.jsonl").write_text("{}")
    drew, tmux_cmd = tmp_path / "drew", [shutil.which(tmux._bin()), *tmux._base()[1:]]
    stub = tmp_path / "claude-stub"
    stub.write_text("#!/bin/sh\n"
                    # The sidebar's `claude -p /usage` must not overwrite what the chat drew.
                    '[ "$1" = -p ] && exit 1\n'
                    "trap 'printf \"\\033[2J\\033[H> \"' WINCH\n"
                    f'echo "$(stty size) $*" > {drew}\n'
                    "printf 'you: where were we\\nclaude: the earlier conversation\\n> '\n"
                    f'{shlex.join([*tmux_cmd, "wait-for", "-S", "stub-drew"])}\n'
                    # A line typed in is answered once the pane's size (tmux sends a
                    # resize a moment later) has reached the stub, and so its wipe.
                    "while :; do read -r line\n"
                    f'  until [ "$(stty size)" = "$({shlex.join([*tmux_cmd, "display-message", "-p", "-t"])}'
                    ' "$TMUX_PANE" "#{pane_height} #{pane_width}")" ]; do :; done\n'
                    f'  {shlex.join([*tmux_cmd, "wait-for", "-S", "stub-read"])}\ndone\n')
    stub.chmod(0o755)
    monkeypatch.setenv("BRINDLE_CLAUDE_BIN", str(stub))
    for var in ("TMUX", "TMUX_PANE"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(os, "get_terminal_size", lambda fd=1: os.terminal_size((120, 40)))
    # The sidebar runs this checkout's `brindle watch`, not whichever one is installed.
    monkeypatch.setattr(providers, "_in_worktree", lambda path: False)
    tmux._tmux("set-option", "-g", "status", status)
    add(db, root, "boss")
    agents.resume(db, "boss")
    tmux._tmux("wait-for", "stub-drew")

    # The person's terminal, 120x40, attached by `brindle continue`'s own _attach.
    # CI runners set no TERM, and a tmux client without one exits at once.
    monkeypatch.setenv("TERM", "xterm-256color")
    terminal, tty = pty.openpty()
    fcntl.ioctl(tty, termios.TIOCSWINSZ, struct.pack("HHHH", 40, 120, 0, 0))
    clients, run = [], subprocess.run

    def attach(argv, *a, **kw):
        if "attach-session" not in argv:
            return run(argv, *a, **kw)
        clients.append(subprocess.Popen(argv, stdin=tty, stdout=tty, stderr=tty, start_new_session=True))
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(subprocess, "run", attach)
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(cli, "_after_detach", lambda ws: None)
    tmux._tmux("set-hook", "-t", root.tmux_session, "client-attached", "wait-for -S attached")
    cli._attach(root, db.get_agent("boss").tmux_window)
    try:
        tmux._tmux("wait-for", "attached")
        chat, sidebar = db.get_agent("boss").tmux_window, db.get_sidebar_pane("boss")
        tmux.send_keys(chat, "Enter")
        tmux._tmux("wait-for", "stub-read")
        client = tmux._tmux("list-clients", "-t", f"={root.tmux_session}", "-F", "#{client_name}").stdout.split()[0]
        showing = tmux._tmux("display-message", "-p", "-c", client, "#{window_id}").stdout.strip()
        assert tmux.pane_window(chat) == showing == tmux.pane_window(sidebar)
        assert tmux.window_alive(sidebar)
        on_screen = tmux._tmux("capture-pane", "-p", "-t", chat).stdout   # not the scrollback
        assert "claude: the earlier conversation" in on_screen
        rows, cols, *argv = drew.read_text().split()
        assert "--resume sess-boss" in " ".join(argv)
        shown = tmux._tmux("display-message", "-p", "-t", chat, "#{pane_height} #{pane_width}").stdout.split()
        assert [rows, cols] == shown == [str(chat_rows), str(120 - 30 - 1)]  # never resized once drawn
    finally:
        for c in clients:
            c.kill()
            c.wait()
        os.close(tty)
        os.close(terminal)


@pytest.mark.variant("A missing saved conversation must relaunch with the worker's finish line and reporting instructions")
def test_resume_rebuilds_worker_decoration_when_the_session_cant_be_resumed(db, root, monkeypatch, tmp_path):
    """a.task is stored raw (see agents.decorate_worker_prompt); a fresh
    restart needs the finish line, WORKER_FOOTER and /goal wrapper rebuilt,
    same as at the first launch."""
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))  # no saved session
    w1 = Agent("w1", root.id, "developer", "claude", "boss", "assign", "paused", "", None,
              time.time(), time.time(), "Add input validation.", "sess-w1",
              done_when="tests/test_x.py passes")
    db.add_agent(w1)
    launched = []
    monkeypatch.setattr(agents, "_launch", lambda db, a, ws, **kw: launched.append(kw))
    agents.resume(db, "w1")
    assert db.get_autopilot("w1") is None
    prompt = launched[0]["prompt"]
    assert prompt.startswith("/goal Finish line: tests/test_x.py passes")
    assert "report_result" in prompt  # WORKER_FOOTER
    assert prompt.endswith(agents.RESUME_NOTE)


# -- dropping a session must never touch a newer session's windows ----------------
#
# Regression: the first `brindle` after a tmux server restart (a reboot, or the
# previous session's end taking the server with it) got the chat's pane as %1
# and the sidebar as %2, the same ids every earlier session's chat had. The
# detached cull's retention then dropped the oldest paused session and closed
# its windows by those stored ids: the new chat and its sidebar vanished,
# leaving the person on the session's bare shell window.


def _live_pane(root, tag=None):
    tmux.ensure_session(root.tmux_session, root.path, {})
    return tmux.new_window(root.tmux_session, "chat", root.path, STAY, {}, tag=tag)


@pytest.mark.parametrize("tag, survives", [
    ((agents.AGENT_TAG, "launching"), True),   # its row isn't recorded yet
    ((agents.AGENT_TAG, "old"), False),        # its own leftover window
])
def test_dropping_a_session_spares_a_pane_that_now_belongs_to_a_launching_chat(db, root, tag, survives):
    pane = _live_pane(root, tag=tag)
    add(db, root, "old", since=1000)
    db.update_agent("old", tmux_window=pane)  # the same id, on the server that's gone
    assert sessions.enforce(db, root.repo_root, now=8 * 86_400) == 1
    assert db.get_agent("old") is None
    assert tmux.window_alive(pane) == survives


@pytest.mark.parametrize("setting, closed, expires", [
    (None, False, True),
    pytest.param('{"paused_session_retention": "30"}', False, False, marks=pytest.mark.variant("A longer choice keeps an eight-day-old session")),
    pytest.param('{"paused_session_retention": "forever"}', False, False, marks=pytest.mark.variant("Keeping paused sessions indefinitely disables their age cleanup")),
    pytest.param('{"paused_session_retention": "forever"}', "paused", True, marks=pytest.mark.variant("A closed transferred chat in the main checkout ignores the age limits")),
    pytest.param('{"paused_session_retention": "forever"}', "idle", True, marks=pytest.mark.variant("Closing a chat after its pane exits leaves an idle row for cleanup")),
    pytest.param('{"paused_session_retention": []}', False, False, marks=pytest.mark.variant("An invalid setting fails closed")),
    pytest.param('{', False, False, marks=pytest.mark.variant("Malformed config fails closed")),
])
def test_retention_uses_age_for_paused_and_moved_sessions(db, root, monkeypatch, setting, closed, expires):
    from brindle import config, pool

    now = 2_000_000.0
    for i in range(6):
        add(db, root, f"paused{i}", since=now - 100 - i)
        add(db, root, f"moved{i}", since=now - 10 - i)
        db.set_mark(f"moved{i}", sessions.TRANSFERRED_TO, "old")
    add(db, root, "old", status=closed or "paused", since=now - 8 * 86_400)
    if closed:
        db.update_agent("old", dismissed_at=now)
    db.set_mark("old", sessions.TRANSFERRED_TO, "paused0")
    monkeypatch.setattr(tmux, "list_panes", lambda: tmux.PaneSnapshot())
    monkeypatch.setattr(pool, "fill_in_background", lambda *_: None)
    if setting is not None:
        config.user_config_path().write_text(setting)
    if closed:
        monkeypatch.setenv("BRINDLE_SESSION_DAYS", "forever")

    assert sessions.enforce(db, root.repo_root, now=now) == int(expires)
    assert (db.get_agent("old") is None) == expires
    assert db.mark("moved0", sessions.TRANSFERRED_TO) == ("paused0" if expires else "old")
    assert {a.id for a in db.list_agents()} == {
        *(f"paused{i}" for i in range(6)), *(f"moved{i}" for i in range(6)),
        *([] if expires else ["old"]),
    }


def test_retention_spares_recent_and_recovery_held_scratch_sessions(db, root, monkeypatch):
    from dataclasses import replace

    from brindle import config

    now = time.time()
    old = now - 8 * 86_400
    add(db, root, "recent", since=now - 60)
    add(db, root, "restoring", since=old)
    assert lifecycle._record_resume([{"id": "restoring"}])
    monkeypatch.setattr(sessions.scratch, "sessions", lambda db: [replace(root, created_at=old)])
    monkeypatch.setattr(sessions.scratch, "commit_count", lambda ws: 0)
    monkeypatch.setattr(git, "dirty_files", lambda path: [])
    monkeypatch.setattr(sessions.disk, "live_in", lambda *a, **kw: False)
    monkeypatch.setattr(agents, "is_alive", lambda *a, **kw: False)
    monkeypatch.setattr(tmux, "list_panes", lambda: tmux.PaneSnapshot())
    monkeypatch.setattr(tmux, "kill_session", lambda name: None)

    assert sessions.prune_scratch(db, now=now) == 0
    assert {a.id for a in db.list_agents()} == {"recent", "restoring"}
    assert lifecycle._record_resume([])
    config.set_user("paused_session_retention", "forever")
    assert sessions.prune_scratch(db, now=now + 8 * 86_400) == 0
    config.set_user("paused_session_retention", "7")
    assert sessions.prune_scratch(db, now=now + 8 * 86_400) == 1
    assert db.get_workspace(root.id) is None


def test_retention_keeps_paused_chat_when_workspace_is_missing(db, root, monkeypatch):
    from brindle import config, cull

    now = time.time()
    add(db, root, "chat", since=now - 3600)
    add(db, root, "worker", mode="assign", parent="chat", since=now - 3600)
    db.conn.execute("UPDATE agents SET created_at = status_since")
    db.conn.execute("UPDATE workspaces SET path = ? WHERE id = ?", (root.path + "-gone", root.id))
    monkeypatch.setattr(tmux, "list_panes", lambda: tmux.PaneSnapshot())
    monkeypatch.setattr(procs, "stop", lambda *a, **kw: None)

    cull.prune_stale_agents(db, now=now)
    assert db.get_agent("chat").dismissed_at is None
    assert db.get_agent("worker").dismissed_at is not None
    cull.prune_retired(db, now=now)
    assert db.get_agent("chat") is not None
    config.set_user("paused_session_retention", "forever")
    monkeypatch.setenv("BRINDLE_SESSION_DAYS", "0.01")
    cull.prune_stale_agents(db, now=now)
    assert db.get_agent("chat") is None


@pytest.mark.variant("Holds saved before the pass starts must keep the session")
def test_retention_spares_restore_and_signin_holds(db, root, monkeypatch):
    from brindle import debuglog, pool

    monkeypatch.delenv("PGPASSWORD", raising=False)
    now = 2_000_000.0
    old = now - 8 * 86_400
    restoring = [f"restoring{i}" for i in range(6)]
    for i, aid in enumerate(restoring):
        add(db, root, aid, since=old if i == 0 else now - i)
    assert lifecycle._record_resume([{"id": aid, "server": tmux.current_server()} for aid in restoring])
    add(db, root, "signin", since=old)
    add(db, root, "worker", mode="assign", parent="signin")
    state = signin_pause._load()
    state["paused"]["worker"] = {"provider": "claude", "reason": "signed out"}
    signin_pause._save(state)
    for i in range(4):
        add(db, root, f"manual{i}", since=now - 100 - i)
    add(db, root, "old", since=old - 1)
    monkeypatch.setattr(tmux, "list_panes", lambda: tmux.PaneSnapshot())
    monkeypatch.setattr(pool, "fill_in_background", lambda *_: None)
    monkeypatch.setattr(debuglog, "enabled", lambda: True)

    assert sessions.enforce(db, root.repo_root, now=now) == 1
    assert {a.id for a in db.list_agents()} == {
        *restoring, "signin", "worker", *(f"manual{i}" for i in range(4)),
    }
    details = [entry["detail"] for line in debuglog.log_path().read_text().splitlines()
               if (entry := json.loads(line))["source"] == "sessions"]
    assert details == [
        {"root": "old", "reason": "age", "paused_seconds": now - old + 1},
    ]


@pytest.mark.parametrize("change", [
    pytest.param("restoring", marks=pytest.mark.variant("A restore hold can be written between drops")),
    pytest.param("signin", marks=pytest.mark.variant("The sign-in sweep may publish a new hold between drops")),
    pytest.param("running", marks=pytest.mark.variant("A candidate may resume after retention planned its drop")),
    pytest.param("locked", marks=pytest.mark.variant("An in-flight resume can still have a paused row")),
    pytest.param("unreadable", marks=pytest.mark.variant("An unreadable restore record stops the whole pass")),
    pytest.param("unreadable-signin", marks=pytest.mark.variant("A malformed sign-in record stops further drops")),
    pytest.param("retention-extended", marks=pytest.mark.variant("A longer retention setting can arrive between drops")),
    pytest.param("reopened", marks=pytest.mark.variant("A dismissed chat can reopen before its age drop is reached")),
])
def test_retention_rechecks_each_drop(db, root, monkeypatch, change):
    from contextlib import nullcontext

    from brindle import config, pool

    now = 2_000_000.0
    old = now - 8 * 86_400
    add(db, root, "first", since=old)
    add(db, root, "next", since=old - 1)
    if change == "reopened":
        db.update_agent("next", dismissed_at=now)
    monkeypatch.setattr(tmux, "list_panes", lambda: tmux.PaneSnapshot())
    monkeypatch.setattr(pool, "fill_in_background", lambda *_: None)
    forget = sessions._forget

    def drop(db_, session):
        result = forget(db_, session)
        if session.root.id == "first":
            if change == "restoring":
                assert lifecycle._record_resume([{"id": "next"}])
            elif change == "signin":
                state = signin_pause._load()
                state["paused"]["next"] = {"provider": "claude", "reason": "signed out"}
                signin_pause._save(state)
            elif change == "running":
                db.set_status("next", "idle")
            elif change == "unreadable":
                lifecycle._resume_path().write_text("[", encoding="utf-8")
            elif change == "unreadable-signin":
                signin_pause._path().write_text('{"paused": null}', encoding="utf-8")
            elif change == "retention-extended":
                config.set_user("paused_session_retention", "30")
            elif change == "reopened":
                db.update_agent("next", dismissed_at=None)
        return result

    monkeypatch.setattr(sessions, "_forget", drop)
    lock = pipeline._file_lock("resume-next", wait=False) if change == "locked" else nullcontext()
    with lock:
        assert sessions.enforce(db, root.repo_root, now=now) == 1
    assert db.get_agent("first") is None and db.get_agent("next") is not None


@pytest.mark.parametrize("failure", [
    pytest.param(None, marks=pytest.mark.variant("Retention can run while a sign-in pause is in progress")),
    pytest.param("save", marks=pytest.mark.variant("A failed hold write must leave the worker running")),
    pytest.param("pause", marks=pytest.mark.variant("A failed pause must remove the hold that preceded it")),
])
def test_retention_respects_the_signin_hold_during_pause(db, root, monkeypatch, failure):
    from concurrent.futures import ThreadPoolExecutor

    from brindle import pool

    now = 2_000_000.0
    add(db, root, "chat", since=now - 8 * 86_400)
    worker = add(db, root, "worker", mode="assign", parent="chat", status="idle")
    monkeypatch.setattr(tmux, "list_panes", lambda: tmux.PaneSnapshot())
    monkeypatch.setattr(pool, "fill_in_background", lambda *_: None)
    monkeypatch.setattr(signin_pause, "_expected", lambda: None)
    monkeypatch.setattr(signin_pause, "_running", lambda _: {})

    def concurrent_sweep():
        other = DB()
        try:
            signin_pause.run(other)
            return "worker" in signin_pause.paused_for_signin()
        finally:
            other.conn.close()

    def cull():
        other = DB()
        try:
            return sessions.enforce(other, root.repo_root, now=now)
        finally:
            other.conn.close()

    def pause_worker(db_, agent):
        with ThreadPoolExecutor(max_workers=1) as executor:
            holds.append(executor.submit(concurrent_sweep).result())
            if failure == "pause":
                raise agents.AgentError("pause failed")
            db_.set_status(agent.id, "paused")
            drops.append(executor.submit(cull).result())

    def fail_write(_path):
        raise OSError("could not create the sign-in state file")

    holds, drops = [], []
    monkeypatch.setattr(agents, "pause_worker", pause_worker)
    if failure == "save":
        monkeypatch.setattr(signin_pause.private_file, "create", fail_write)
    signin_pause._pause(db, signin_pause._load(), "claude", [worker], "signed out", "")

    if failure:
        assert db.get_agent("worker").status == "idle"
        assert "worker" not in signin_pause.paused_for_signin()
        assert holds == ([True] if failure == "pause" else [])
        return
    assert holds == [True]
    assert drops == [0]
    assert db.get_agent("chat") is not None and db.get_agent("worker") is not None
    assert "worker" in signin_pause.paused_for_signin()


@pytest.mark.parametrize("pane_state", [
    pytest.param("here", marks=pytest.mark.variant("Retention must not delete a live failed chat, its records, or its worktree")),
    pytest.param("elsewhere", marks=pytest.mark.variant("A pane id reused on another tmux server is not this chat")),
    pytest.param("dead", marks=pytest.mark.variant("A dead failed chat stays eligible for retention")),
    pytest.param("reappeared", marks=pytest.mark.variant("A failed chat's pane must be rechecked before dropping it")),
])
def test_retention_of_failed_sessions(db, tmp_path, monkeypatch, pane_state):
    """A chat marked "failed" (its brief's delivery unconfirmed, an auth
    error on a turn) keeps running. Retention once took it for a paused
    session eligible for cleanup: it closed the live chat's window, removed its worktree
    and deleted its records. ``elsewhere``: the chat runs on another tmux
    server, whose pane id this server has given to some other agent."""
    from contextlib import contextmanager

    from brindle import pool
    from brindle.db import Workspace

    repo = str(tmp_path / "proj")
    for wid, name, kind in [("proj/root", "root", "main"), ("proj/session-2", "session-2", "worktree")]:
        db.add_workspace(Workspace(wid, repo, name, kind, name, "main", f"{repo}/{name}", None,
                                   f"brindle-{name}", time.time()))
    root = db.get_workspace("proj/root")
    add(db, db.get_workspace("proj/session-2"), "live", status="failed", since=1000)
    here = tmux.current_server()
    elsewhere = pane_state == "elsewhere"
    server = "elsewhere" if elsewhere else here
    db.update_agent("live", tmux_window="%9", tmux_server=server)
    snaps = {}
    for srv, owner in [(here, "other" if elsewhere else "live"), (server, "live")]:
        snaps[srv] = tmux.PaneSnapshot(srv)
        if pane_state in ("here", "elsewhere"):
            snaps[srv]["%9"] = True
            snaps[srv].tags["%9"] = {agents.AGENT_TAG: owner}
    listings = []

    def list_panes(server=here):
        listings.append(server)
        return snaps[server]

    monkeypatch.setattr(tmux, "list_panes", list_panes)
    monkeypatch.setattr(tmux, "window_alive", lambda target, server=here: snaps[server].get(target, False))
    if elsewhere:
        add(db, root, "old", mode="assign", parent="live", status="processing")
        db.update_agent("old", tmux_window="%9", tmux_server=here)
        add(db, root, "worker", mode="assign", parent="live", status="processing")
        db.update_agent("worker", tmux_window="%10", tmux_server=server)
        snaps[server]["%10"] = True
        snaps[server].tags["%10"] = {agents.AGENT_TAG: "worker"}
        assert [(s.root.id, s.workers) for s in sessions.live(db, repo)] == [("live", 1)]
        assert len(listings) == 2  # one per server, shared by the supervisor and its worker
    killed, removed = [], []
    monkeypatch.setattr(tmux, "kill_window", killed.append)
    monkeypatch.setattr(workspaces, "remove", lambda db_, ws, **kw: removed.append(ws.id))
    monkeypatch.setattr(pool, "fill_in_background", lambda repo_root: None)

    if pane_state == "reappeared":
        resume_lock = agents.resume_lock

        @contextmanager
        def pane_returns(*args, **kwargs):
            with resume_lock(*args, **kwargs):
                snaps[server]["%9"] = True
                snaps[server].tags["%9"] = {agents.AGENT_TAG: "live"}
                yield

        monkeypatch.setattr(agents, "resume_lock", pane_returns)
    if pane_state == "dead":
        assert sessions.enforce(db, repo, now=8 * 86_400) == 1
        assert db.get_agent("live") is None and killed == []
    else:
        assert sessions.enforce(db, repo, now=8 * 86_400) == 0
        assert db.get_agent("live") is not None and killed == [] and removed == []


def test_sessions_cmd_lists_a_session_with_workers(db, root, repo, monkeypatch):
    # Issue #34: a paused session with workers crashed `brindle sessions`
    # (workspaces went into a set, and Workspace isn't hashable).
    from typer.testing import CliRunner

    from brindle.cli import app

    sup = add(db, root, "sup")
    ws = workspaces.create(db, str(repo), "feat/x").workspace
    add(db, ws, "w1", mode="assign", parent=sup.id)
    add(db, ws, "r1", mode="review", parent=sup.id)     # shares the worker's workspace
    monkeypatch.chdir(repo)
    res = CliRunner().invoke(app, ["sessions"])
    assert res.exit_code == 0, res.output
    assert "MB in worktrees" in res.output
