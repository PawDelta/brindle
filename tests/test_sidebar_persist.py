"""The one sidebar pane: following the person between brindle windows and
sessions, coming back after it disappears without the person asking it to,
and getting a stranded one back (see agents.sidebar_follow,
agents._ensure_sidebar, agents.dismiss_sidebar, agents._sidebar_lock,
tmux.move_pane, `brindle sidebar`).

Real tmux on the suite's private socket (see conftest.py), since the
behaviour under test is genuine tmux pane/hook plumbing.
"""

import sys
import threading
import time
from types import SimpleNamespace

import pytest

from brindle import agents, filelock, sidebar_follow, tmux, workspaces
from brindle.daemon import pty_view
from brindle.db import Agent, Workspace
from brindle.sidebar_follow import sidebar_here

# A test that moves the sidebar to another session.
BETWEEN_SESSIONS = pytest.mark.skipif(isinstance(tmux.DIALECT, tmux.Psmux), reason="psmux runs each session as a "
                                      "process of its own: no pane moves to another (Psmux.place_sidebar)")

ROOT_SESSION = "brindle_recovertest"
WORKER_SESSION = "brindle_recovertest_worker"


def make_workspace(db, tmp_path, name, session, repo_root=None):
    path = tmp_path / name
    path.mkdir()
    ws = Workspace(
        id=name, repo_root=repo_root or str(tmp_path), name=name, kind="worktree",
        branch=name, base_branch="main", path=str(path), port_base=None,
        tmux_session=session, created_at=time.time(),
    )
    db.add_workspace(ws)
    return ws


def fake_agent(db, ws, window, agent_id, parent=None, mode="interactive", status="idle"):
    a = Agent(agent_id, ws.id, "supervisor", "claude", parent, mode, status, window, None, time.time())
    db.add_agent(a)
    return a


def window_panes(session, window):
    return tmux._tmux("list-panes", "-t", f"{session}:{window}", "-F", "#{pane_id}").stdout.split()


def make_window(session, name):
    """A window with one plain shell pane, standing in for an agent's pane."""
    proc = tmux._tmux("new-window", "-d", "-P", "-F", "#{pane_id}", "-t", f"={session}:", "-n", name)
    return proc.stdout.strip()


@pytest.fixture(autouse=True)
def inert_sidebar(monkeypatch):
    """The sidebar pane runs a stand-in, not `brindle watch --sidebar`: the
    real dashboard's cull sweep runs outside this process's fakes, finds
    Claude signed out under the temporary config dir and pauses the fake
    workers, closing their windows (and a sidebar in one) mid-test."""
    from brindle import providers

    monkeypatch.setattr(providers, "brindle_invocation",
                        lambda: [sys.executable, "-c", "import threading; threading.Event().wait()"])
    monkeypatch.setattr(agents, "TERMINAL_LAUNCH", True)    # on psmux no other launch opens one


@pytest.fixture
def session(tmp_path):
    name = "brindle_persisttest"
    tmux.ensure_session(name, str(tmp_path), {})
    yield name
    tmux.kill_session(name)


def wait_dead(pane):
    deadline = time.time() + 5
    while time.time() < deadline and tmux.window_alive(pane):
        time.sleep(0.05)
    assert not tmux.window_alive(pane)


@BETWEEN_SESSIONS
def test_sidebar_killed_with_a_workers_session_comes_back_in_the_root_session(db, tmp_path):
    """The sidebar follows the person into a worker's session; closing that
    session (remove_workspace, a finished worker) takes the sidebar with it.
    Coming back to the supervisor's session must bring it back."""
    root_s, worker_s = "brindle_persist_root", "brindle_persist_worker"
    tmux.ensure_session(root_s, str(tmp_path), {})
    tmux.ensure_session(worker_s, str(tmp_path), {})
    try:
        root_pane = make_window(root_s, "supervisor")
        worker_pane = make_window(worker_s, "worker")
        root_ws = make_workspace(db, tmp_path, "rootws", root_s)
        worker_ws = make_workspace(db, tmp_path, "workerws", worker_s)
        fake_agent(db, root_ws, root_pane, "root1")
        fake_agent(db, worker_ws, worker_pane, "w1", parent="root1", mode="assign")
        tmux._tmux("select-window", "-t", f"{root_s}:supervisor")
        tmux._tmux("select-window", "-t", f"{worker_s}:worker")
        agents._ensure_sidebar(db, "root1", root_ws, root_pane)
        sidebar = db.get_sidebar_pane("root1")

        agents.sidebar_follow(db, worker_s)  # the person switched to the worker
        assert tmux.pane_window(sidebar) == tmux.pane_window(worker_pane)

        tmux.kill_session(worker_s)
        wait_dead(sidebar)
        agents.sidebar_follow(db, root_s)  # ...and back (or re-attached)

        new = db.get_sidebar_pane("root1")
        assert new != sidebar and tmux.window_alive(new)
        assert tmux.pane_window(new) == tmux.pane_window(root_pane)
    finally:
        tmux.kill_session(root_s)
        if tmux.has_session(worker_s):
            tmux.kill_session(worker_s)


def test_a_dismissed_sidebar_stays_gone_until_a_relaunch(db, tmp_path, session, monkeypatch):
    win_a = make_window(session, "winA")
    ws = make_workspace(db, tmp_path, "winA", session)
    fake_agent(db, ws, win_a, "root1")
    with monkeypatch.context() as patch:
        clock = iter((0.0, agents.SIDEBAR_LOCK_TIMEOUT))
        patch.setattr(sidebar_follow, "time", SimpleNamespace(monotonic=lambda: next(clock)))

        def contended(file, shared=False, blocking=True):
            assert not blocking
            raise BlockingIOError("sidebar lock held")

        patch.setattr(filelock, "acquire", contended)
        with pytest.raises(BlockingIOError):
            agents._ensure_sidebar(db, "root1", ws, win_a)
        assert list(clock) == []
        assert db.get_sidebar_pane("root1") is None
    agents._ensure_sidebar(db, "root1", ws, win_a)
    sidebar = db.get_sidebar_pane("root1")

    with monkeypatch.context() as patch:
        patch.setattr(tmux, "get_pane_tag", lambda pane, tag: "root1")
        agents.dismiss_sidebar(db, None)
        agents.dismiss_sidebar(db, "%replaced-sidebar")
        assert db.get_sidebar_pane("root1") == sidebar

    agents.dismiss_sidebar(db, sidebar)  # the person pressed q
    tmux.kill_pane(sidebar)
    wait_dead(sidebar)
    assert db.get_sidebar_pane("root1") == agents.SIDEBAR_DISMISSED

    tmux._tmux("select-window", "-t", f"{session}:winA")
    agents.sidebar_follow(db, session)
    assert window_panes(session, "winA") == [win_a]

    # `brindle` / `brindle continue` launches it again.
    agents._ensure_sidebar(db, "root1", ws, win_a)
    new = db.get_sidebar_pane("root1")
    assert new != agents.SIDEBAR_DISMISSED and tmux.window_alive(new)
    assert len(window_panes(session, "winA")) == 2


def test_follow_moves_a_sidebar_left_alone_in_its_window(db, tmp_path, session):
    """Whatever it sat beside exited (e.g. `exit` in the shell window), so
    the sidebar is the only pane there: switching away must still bring it
    along rather than leave it stranded out of sight."""
    win_a = make_window(session, "winA")
    win_b = make_window(session, "winB")
    ws = make_workspace(db, tmp_path, "winA", session)
    fake_agent(db, ws, win_a, "root1")
    fake_agent(db, ws, win_b, "w1", parent="root1", mode="assign")
    agents._ensure_sidebar(db, "root1", ws, win_a)
    sidebar = db.get_sidebar_pane("root1")
    tmux.kill_pane(win_a)
    wait_dead(win_a)

    tmux._tmux("select-window", "-t", f"{session}:winB")
    agents.sidebar_follow(db, session)

    assert db.get_sidebar_pane("root1") == sidebar  # the same process, moved
    assert tmux.pane_window(sidebar) == tmux.pane_window(win_b)
    assert "winA" not in tmux.windows(session)


# The real `brindle watch --sidebar`, less the sweeps that would act on the fake agents. It
# crashes once brindle's home has a file `crash`.
REAL_SIDEBAR = """
import os, pathlib, threading
from brindle import config, watch
def crash():
    while not (config.brindle_home() / "crash").exists():
        threading.Event().wait(0.1)
    os._exit(3)
threading.Thread(target=crash, daemon=True).start()
watch._cull_in_background = watch._start_status = lambda: None
watch.run(None, sidebar=True)
"""


@pytest.mark.skipif(tmux.DIALECT.hooks, reason="tmux's hooks keep the sidebar's place; its own loop does on psmux")
@pytest.mark.slow("the real sidebar in real psmux panes, which looks for the person every 2 s")
@pytest.mark.variant("psmux's own join-pane, percent resize and pane closing, which only Windows runs")
def test_on_psmux_the_sidebar_keeps_its_own_place(db, tmp_path, session, monkeypatch, brindle_home):
    from brindle import providers

    monkeypatch.setattr(providers, "brindle_invocation", lambda: [sys.executable, "-c", REAL_SIDEBAR])
    win_a, win_b = make_window(session, "winA"), make_window(session, "winB")
    ws = make_workspace(db, tmp_path, "winA", session)
    fake_agent(db, ws, win_a, "root1")
    fake_agent(db, ws, win_b, "w1", parent="root1", mode="assign")
    window_a, window_b = tmux.pane_window(win_a), tmux.pane_window(win_b)

    def geometry(pane):
        return tmux._tmux("display-message", "-p", "-t", pane, "#{window_id}\t#{pane_left}\t#{pane_width}\t"
                          "#{window_width}\t#{window_zoomed_flag}").stdout.split()

    def settles(what, *seen):
        end = time.monotonic() + 20
        while not what():
            assert time.monotonic() < end, (seen, [geometry(p) for p in (win_a, win_b, sidebar)],
                                            tmux.capture(sidebar), tmux.active_window(session))
            threading.Event().wait(0.1)

    def placed(window):
        at, left, width, _, _ = geometry(sidebar)
        return (at, left) == (window, "0") and 29 <= int(width) <= 31

    tmux._tmux("select-window", "-t", window_a)
    tmux._tmux("resize-window", "-t", window_a, "-x", "120", "-y", "40")
    tmux.unset_window_size(window_a)        # else no client could size it (Psmux._sized)
    # The app shows the chat meanwhile: the sidebar takes no columns from it there.
    monkeypatch.setattr(pty_view, "own_servers", lambda: {tmux.current_server()})
    view = pty_view.PtyView.open(tmux.current_server(), win_a, 90, 40)
    try:
        view.start_reading(lambda item: None)
        view.resize(100, 40)
        sidebar = win_b     # until there is one
        settles(lambda: geometry(win_a)[2] == "100", "the app's columns with no sidebar")

        def shown(columns):
            view.look()
            return geometry(win_a)[2] == str(columns) and placed(window_a)

        agents._ensure_sidebar(db, "root1", ws, win_a)
        sidebar = db.get_sidebar_pane("root1")
        settles(lambda: placed(window_a), "on the chat's left")
        assert tmux.agent_pane_in_window(window_a, None) == win_a       # the chat keeps the keys
        settles(lambda: "root1" in tmux.capture(sidebar), "the dashboard is drawn")
        settles(lambda: shown(100), "the app's columns beside a sidebar that opened")
        for columns in (150, 97):
            view.resize(columns, 40)
            settles(lambda: shown(columns), "the app's columns after a resize", columns)
        threading.Event().wait(5)       # two of the sidebar's looks: it leaves them as they are
        assert shown(97), (geometry(win_a), geometry(sidebar))
        tmux.toggle_sidebar(sidebar)
        settles(lambda: view.look() or geometry(win_a)[2:] == ["97", "97", "1"], "the app's columns, zoomed")
        view.take()
        tmux.toggle_sidebar(sidebar)
        settles(lambda: shown(97), "the app's columns once shown again")
    finally:
        view.close()

    tmux._tmux("resize-window", "-t", window_a, "-x", "200", "-y", "40")
    settles(lambda: geometry(sidebar)[3] == "200" and placed(window_a), "its width after a resize")

    tmux._tmux("select-window", "-t", window_b)
    settles(lambda: placed(window_b), "the window gone to")
    assert tmux.agent_pane_in_window(window_b, None) == win_b
    for window in (window_a, window_b, window_a):       # a quick next and previous
        tmux._tmux("select-window", "-t", window)
    settles(lambda: placed(window_a), "the last window gone to")

    tmux.toggle_sidebar(sidebar)
    assert geometry(win_a)[4] == "1"
    tmux._tmux("resize-window", "-t", window_a, "-x", "150", "-y", "40")
    threading.Event().wait(5)       # two of its looks
    assert geometry(win_a)[4] == "1"        # the width check leaves a zoomed chat zoomed
    tmux.toggle_sidebar(sidebar)
    settles(lambda: geometry(sidebar)[4] == "0" and placed(window_a), "its width once shown again")

    (brindle_home / "crash").touch()
    settles(lambda: tmux.pane_window(sidebar) is None, "a crashed sidebar's pane closes")
    # What is meant for a pane that has gone reaches no chat (its look at it can come too late).
    tmux.kill_pane(sidebar)
    tmux.set_pane_tag(sidebar, agents.SIDEBAR_TAG, "root1")
    assert window_panes(session, "winA") == [win_a] and tmux.window_alive(win_a)
    assert tmux.get_pane_tag(win_a, agents.SIDEBAR_TAG) is None
    assert "status 3" in (brindle_home / "sidebar.log").read_text(encoding="utf-8")


# -- following the person (serial: real hooks fire across sessions) ----------


@BETWEEN_SESSIONS
@pytest.mark.serial
def test_sidebar_follow_stays_with_the_person_when_an_unwatched_session_changes_window(
        db, tmp_path, session, monkeypatch):
    """A worker's session changes its own active window at launch (its
    placeholder shell window closes once the agent's window is up) and the
    follow hook fires with nobody attached to it. The sidebar must stay in
    the session the person is actually looking at."""
    worker_session = "brindle_worker_followtest"
    tmux.ensure_session(worker_session, str(tmp_path), {})
    try:
        root_win = make_window(session, "root")
        worker_win = make_window(worker_session, "worker")
        root_ws = make_workspace(db, tmp_path, "rootws", session)
        worker_ws = make_workspace(db, tmp_path, "workerws", worker_session)
        fake_agent(db, root_ws, root_win, "root1")
        fake_agent(db, worker_ws, worker_win, "w1", parent="root1", mode="assign")
        agents._ensure_sidebar(db, "root1", root_ws, root_win)
        sidebar = db.get_sidebar_pane("root1")

        attached = {session: True, worker_session: False}
        monkeypatch.setattr(tmux, "session_attached", lambda name: attached.get(name, False))
        tmux._tmux("select-window", "-t", f"{worker_session}:worker")
        agents.sidebar_follow(db, worker_session)
        assert tmux.pane_window(sidebar) == tmux.pane_window(root_win)

        # Once the person switches into the worker's session (leaving theirs), it follows.
        attached[session], attached[worker_session] = False, True
        agents.sidebar_follow(db, worker_session)
        assert tmux.pane_window(sidebar) == tmux.pane_window(worker_win)

        # With no client anywhere (tests, headless runs) it follows the windows as before.
        attached[session] = attached[worker_session] = False
        tmux._tmux("select-window", "-t", f"{session}:root")
        agents.sidebar_follow(db, session)
        assert tmux.pane_window(sidebar) == tmux.pane_window(root_win)
    finally:
        tmux.kill_session(worker_session)


@pytest.mark.serial
def test_second_supervisor_in_the_same_repo_gets_its_own_sidebar(db, tmp_path):
    """Keyed by session root, not repo_root: a second supervisor working in
    the same repo must not steal the first one's sidebar."""
    repo_root = str(tmp_path)
    session_a, session_b = "brindle_followtest_a", "brindle_followtest_b"
    tmux.ensure_session(session_a, str(tmp_path), {})
    tmux.ensure_session(session_b, str(tmp_path), {})
    try:
        win_a = make_window(session_a, "agentA")
        win_b = make_window(session_b, "agentB")
        ws_a = make_workspace(db, tmp_path, "wsA", session_a, repo_root=repo_root)
        ws_b = make_workspace(db, tmp_path, "wsB", session_b, repo_root=repo_root)
        fake_agent(db, ws_a, win_a, "rootA")
        fake_agent(db, ws_b, win_b, "rootB")

        agents._ensure_sidebar(db, "rootA", ws_a, win_a)
        agents._ensure_sidebar(db, "rootB", ws_b, win_b)

        sidebar_a = db.get_sidebar_pane("rootA")
        sidebar_b = db.get_sidebar_pane("rootB")
        assert sidebar_a is not None and sidebar_b is not None
        assert sidebar_a != sidebar_b
        assert len(window_panes(session_a, "agentA")) == 2
        assert len(window_panes(session_b, "agentB")) == 2

        agents.pause(db, "rootA")

        assert not tmux.window_alive(sidebar_a)
        assert db.get_sidebar_pane("rootA") is None
        # rootB's sidebar is untouched.
        assert tmux.window_alive(sidebar_b)
        assert db.get_sidebar_pane("rootB") == sidebar_b
    finally:
        tmux.kill_session(session_a)
        tmux.kill_session(session_b)


@pytest.mark.serial
@pytest.mark.variant("incident: a reused pane id must never be killed as the sidebar")
def test_pause_never_kills_an_untagged_pane_it_mistakes_for_the_sidebar(db, tmp_path):
    """A stale DB row can point at a pane id tmux has since reused for
    something else entirely (a tmux server restart starts pane ids over).
    Pausing must not kill that pane just because the DB row still names it.
    Put the imposter in a wholly separate session so pausing root1's own
    session (which always closes entirely) can't kill it for that reason
    instead of proving the tag check."""
    session_a, session_b = "brindle_followtest_pause_a", "brindle_followtest_pause_b"
    tmux.ensure_session(session_a, str(tmp_path), {})
    tmux.ensure_session(session_b, str(tmp_path), {})
    try:
        win_a = make_window(session_a, "winA")
        ws = make_workspace(db, tmp_path, "winA", session_a)
        fake_agent(db, ws, win_a, "root1")

        imposter = make_window(session_b, "imposter")
        db.set_sidebar_pane("root1", imposter)

        agents.pause(db, "root1")

        assert tmux.window_alive(imposter)  # never touched
        assert db.get_agent("root1").status == "paused"
        assert db.get_sidebar_pane("root1") == imposter  # untouched, stale row kept
    finally:
        if tmux.has_session(session_a):
            tmux.kill_session(session_a)
        tmux.kill_session(session_b)


@pytest.mark.serial
def test_follow_skips_a_paused_root(db, tmp_path, session):
    """The tombstone pause() sets (status="paused") before closing windows:
    a follow call that lands after that must not touch anything."""
    win_a = make_window(session, "winA")
    make_window(session, "winB")
    ws = make_workspace(db, tmp_path, "winA", session)
    fake_agent(db, ws, win_a, "root1", status="paused")

    tmux._tmux("select-window", "-t", f"{session}:winB")
    agents.sidebar_follow(db, session)

    assert db.get_sidebar_pane("root1") is None
    assert len(window_panes(session, "winB")) == 1


@pytest.mark.serial
@pytest.mark.variant("incident: tmux 3.7 answers nothing for a bare =name target")
def test_session_attached_reads_a_real_tmux_session(tmp_path, monkeypatch):
    """session_attached's own tmux call answers "0" for a detached session,
    not nothing: tmux 3.7 prints nothing for display-message on a bare
    "=name" target, so a session someone was attached to also read as
    unattached and the sidebar wandered off to any worker session that
    changed windows."""
    name = "brindle_attached_probe"
    tmux.ensure_session(name, str(tmp_path), {})
    real, answers = tmux._tmux, []

    def recording(*args, **kw):
        proc = real(*args, **kw)
        if args[0] == "display-message":
            answers.append(proc.stdout.strip())
        return proc

    monkeypatch.setattr(tmux, "_tmux", recording)
    try:
        assert tmux.session_attached(name) is False
        assert answers == ["0"]
        assert tmux.session_attached("brindle_no_such_session") is False
    finally:
        real("kill-session", "-t", f"={name}", check=False)


# -- getting a stranded sidebar back ------------------------------------------


@pytest.fixture
def stranded(db, tmp_path):
    """The root's sidebar sits in a worker's session, nobody attached."""
    tmux.ensure_session(ROOT_SESSION, str(tmp_path), {})
    tmux.ensure_session(WORKER_SESSION, str(tmp_path), {})
    root_win = make_window(ROOT_SESSION, "root")
    worker_win = make_window(WORKER_SESSION, "worker")
    root_ws = make_workspace(db, tmp_path, "rootws", ROOT_SESSION)
    worker_ws = make_workspace(db, tmp_path, "workerws", WORKER_SESSION)
    fake_agent(db, root_ws, root_win, "root1")
    fake_agent(db, worker_ws, worker_win, "w1", parent="root1")
    agents._ensure_sidebar(db, "root1", root_ws, worker_win)
    sidebar = db.get_sidebar_pane("root1")
    assert tmux.pane_session(sidebar) == WORKER_SESSION
    tmux._tmux("select-window", "-t", f"{ROOT_SESSION}:root")
    yield db, root_win, worker_ws, sidebar
    tmux.kill_session(ROOT_SESSION)
    tmux.kill_session(WORKER_SESSION)


@BETWEEN_SESSIONS
def test_sidebar_here_pulls_it_from_another_session(stranded):
    db, root_win, _, sidebar = stranded
    assert sidebar_here(db, ROOT_SESSION) == "sidebar brought here"
    assert tmux.pane_window(sidebar) == tmux.pane_window(root_win)
    assert db.get_sidebar_pane("root1") == sidebar
    assert sidebar_here(db, ROOT_SESSION) == "the sidebar is already here"


@BETWEEN_SESSIONS
def test_removing_a_workspace_rescues_the_sidebar(stranded):
    db, root_win, worker_ws, sidebar = stranded
    worker_ws.kind = "main"  # no real git repo here; this path kills the session just the same
    workspaces.remove(db, worker_ws, force=True)
    assert tmux.window_alive(sidebar)
    assert tmux.pane_session(sidebar) == ROOT_SESSION


@BETWEEN_SESSIONS
def test_a_stranded_sidebar_comes_home_to_the_attached_root_session(stranded, monkeypatch):
    """The hook that should have brought it back was missed: the sidebar's own
    loop moves it to the session the person is attached to, and only then."""
    db, root_win, _, sidebar = stranded
    attached = {ROOT_SESSION: False, WORKER_SESSION: False}
    monkeypatch.setattr(tmux, "session_attached", lambda name: attached.get(name, False))
    assert not agents.sidebar_come_home(db, "root1", sidebar)   # nobody anywhere: stay
    attached[WORKER_SESSION] = True
    assert not agents.sidebar_come_home(db, "root1", sidebar)   # the person is right here
    attached[WORKER_SESSION], attached[ROOT_SESSION] = False, True
    assert agents.sidebar_come_home(db, "root1", sidebar)
    assert tmux.pane_window(sidebar) == tmux.pane_window(root_win)
