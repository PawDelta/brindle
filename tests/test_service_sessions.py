"""brindle.service.sessions: the CLI's prompts come back as a Conflict the
caller answers, and the answer is what the next call does."""

import contextlib
import dataclasses
import shutil
import subprocess
import time

import pytest
from typer.testing import CliRunner

from brindle import agents, cli, codemap, doctor, identity_lock, procs, workspaces
from brindle import session_switch, sessions
from brindle.db import Agent
from brindle.service import sessions as svc


def add(db, ws, aid, status="idle", since=None):
    db.add_agent(Agent(aid, ws.id, "supervisor", "claude", None, "interactive", status, f"%{aid}",
                       None, time.time(), since))
    return db.get_agent(aid)


@pytest.fixture
def running(db, repo, monkeypatch):
    """sup1 runs in the checkout; pausing it is recorded, starting one is faked."""
    ws = workspaces.adopt_root(db, str(repo))
    add(db, ws, "sup1")
    paused = []
    monkeypatch.setattr(agents, "is_alive", lambda a, panes=None: a.id == "sup1" and not paused)
    monkeypatch.setattr(agents, "pause", lambda db_, aid, **kw: paused.append(aid))
    # Placement tests launch the fake Claude below regardless of provider discovery.
    monkeypatch.setattr(svc, "default_provider", lambda root: "claude")
    monkeypatch.setattr(doctor, "preflight", lambda name: [])
    monkeypatch.setattr(svc, "cull_detached", lambda *a: None)
    monkeypatch.setattr(agents, "spawn", lambda db_, ws_, profile, **kw: Agent(
        "sup2", ws_.id, profile, "claude", None, "interactive", "starting", "%6", None, time.time()))
    return paused


@pytest.mark.parametrize("choice, branch, paused", [
    ("o", None, []),
    ("p", "main", ["sup1"]),
])
def test_start_asks_about_a_running_session_then_does_what_was_chosen(db, repo, running, choice,
                                                                      branch, paused):
    db.update_agent("sup1", task="Build the screen.\nKeep every detail of this request.")
    asked = svc.place(db, workspaces.adopt_root(db, str(repo)))
    assert isinstance(asked, svc.Conflict)
    conflict = asked.to_json()["conflict"]
    assert [s["id"] for s in conflict["sessions"]] == ["sup1"] and conflict["default"] == 0
    assert conflict["sessions"][0]["request"] == db.get_agent("sup1").task
    got = svc.start(db, str(repo), choice=choice, session_id="sup1")
    if branch is None:
        assert isinstance(got, svc.Opened) and got.root.id == "sup1"
    else:
        assert got.workspace.branch == branch and got.to_json()["id"] == "sup2"
    assert running == paused


@pytest.mark.parametrize("start, branch, rebuild_fails", [
    ({"choice": "n", "session_id": "sup1"}, "brindle/session-2", False),
    # Options → Branch: a worktree checkout_for creates; a failed rebuild still leaves its setup to run.
    ({"branch": "feat/cache"}, "feat/cache", True),
])
def test_a_new_worktree_session_launches_before_its_setup_and_code_map_rebuild(db, repo, running, monkeypatch,
                                                                                start, branch, rebuild_fails):
    """Under load a new session's worktree setup (npm ci) and graphify's rebuild
    (every core) ran before its supervisor started: they now run after it."""
    order = []

    def rebuild(*a, **kw):
        order.append("rebuild")
        if rebuild_fails:
            raise OSError("graph lock unreadable")

    real_config = workspaces.load_repo_config
    monkeypatch.setattr(workspaces, "load_repo_config", lambda root, **kw: dataclasses.replace(
        real_config(root, **kw), setup=["npm ci"]))
    monkeypatch.setattr(workspaces, "run_setup_commands", lambda ws, cfg, **kw: order.append("setup"))
    monkeypatch.setattr(codemap, "seed_session", lambda checkout, repo_root=None: codemap.refresh_later(checkout, repo_root))
    monkeypatch.setattr(codemap, "_request_refresh", rebuild)
    monkeypatch.setattr(agents, "spawn", lambda db_, ws_, profile, **kw: order.append("launch") or Agent(
        "sup2", ws_.id, profile, "claude", None, "interactive", "starting", "%6", None, time.time()))
    monkeypatch.setattr(svc, "after_launch", lambda work: work())
    got = svc.start(db, str(repo), **start)
    assert got.workspace.branch == branch
    assert order == ["launch", "rebuild", "setup"]


@pytest.mark.variant("Send beside a paused session only: no running session to pick, and it must not start in the checkout")
def test_a_new_worktree_is_made_when_asked_with_only_a_paused_session_here(db, repo, running, monkeypatch):
    """The app's Send goes on a new branch beside a paused session too: no
    session runs, so none is picked, and it must not start in the checkout."""
    monkeypatch.setattr(agents, "is_alive", lambda a, panes=None: False)
    db.update_agent("sup1", status="paused")
    monkeypatch.setattr(svc, "after_launch", lambda work: None)
    got = svc.start(db, str(repo), choice="n")
    assert got.workspace.branch == "brindle/session-2"
    assert got.workspace.path != workspaces.adopt_root(db, str(repo)).path


@pytest.mark.parametrize("caller_id", [pytest.param("caller", id="concurrent_sessions",
    marks=pytest.mark.variant("Continuing another session must not pause the live session issuing the command"))])
def test_continue_refuses_to_pause_the_session_running_it(db, repo, monkeypatch, caller_id):
    ws = workspaces.adopt_root(db, str(repo))
    caller = add(db, ws, caller_id)
    add(db, ws, "other")
    add(db, ws, "target", status="paused")
    resumed, paused = [], []
    monkeypatch.setattr(agents, "is_alive",
                        lambda a, panes=None: a.id in (caller_id, "other") or bool(resumed))
    monkeypatch.setattr(agents, "pane_owners", lambda db_, panes=None: {})
    monkeypatch.setattr(agents, "pause", lambda db_, aid, **kw: paused.append(aid))
    monkeypatch.setattr(agents, "resume", lambda db_, rid, **kw: resumed.append(rid) or [db.get_agent(rid)])
    monkeypatch.setenv("BRINDLE_AGENT_ID", caller.id)
    got = svc.continue_(db, ws, "target")
    assert got.state == "resumed" and resumed == ["target"] and paused == []
    # Both now run here; a command from the caller's pane means the caller's session.
    assert svc.session_root(db, str(repo)) == caller_id


def test_continue_lists_the_paused_sessions_then_resumes_the_one_picked(db, repo, monkeypatch):
    ws = workspaces.adopt_root(db, str(repo))
    add(db, ws, "new", status="paused", since=200)
    add(db, ws, "old", status="paused", since=100)
    monkeypatch.setattr(agents, "is_alive", lambda a, panes=None: False)
    monkeypatch.setattr(agents, "resume", lambda db_, rid, **kw: [db.get_agent(rid)])
    asked = svc.continue_(db, ws, ask=True)
    assert [s.root.id for s in asked.sessions] == ["new", "old"]
    got = svc.continue_(db, ws, "old")
    assert got.to_json()["state"] == "resumed" and [s.root.id for s in got.others] == ["new"]


@pytest.mark.parametrize("status, pane_owner, state", [
    pytest.param("idle", "faraway", "running", marks=pytest.mark.variant(
        "With nothing to restart, a live session elsewhere stays running instead of reporting recovery")),
    pytest.param("failed", "faraway", "recovered", marks=pytest.mark.variant("A failed one is restarted")),
    pytest.param("idle", "newer", "resumed", marks=pytest.mark.variant("Its pane id was reused after a reboot")),
])
def test_continue_by_id_finds_a_session_in_another_workspace(db, repo, monkeypatch, status, pane_owner, state):
    ws = workspaces.adopt_root(db, str(repo))
    other = workspaces.checkout_for_target(db, str(repo), "feat/elsewhere")
    add(db, other, "faraway", status=status)
    pulled = []
    monkeypatch.setattr(agents, "is_alive", lambda a, panes=None: True)
    monkeypatch.setattr(agents, "pane_owners", lambda db_, panes=None, **kw: {"%faraway": pane_owner})
    monkeypatch.setattr(svc.tmux, "agent_panes", lambda: [])
    monkeypatch.setattr(agents, "resume", lambda *a, **kw: [])
    monkeypatch.setattr(svc, "pull_main", lambda db_, home: pulled.append(home.id) or [svc.Note("conflict", "warn")])
    got = svc.continue_(db, ws, "far")
    assert got.state == state and got.root.id == "faraway" and got.workspace.id == other.id
    if status == "failed":
        assert pulled == [other.id]
        assert svc.Note("conflict", "warn") in got.notes


@pytest.mark.parametrize("worker_status", [
    pytest.param("paused", marks=pytest.mark.variant(
        "A paused worker does not flag the session as failed and used to be skipped by the healthy-chat return")),
    pytest.param("failed", marks=pytest.mark.variant("A failed worker must not trigger a merge under its live supervisor")),
])
def test_continue_elsewhere_resumes_paused_worker(db, repo, monkeypatch, worker_status):
    ws = workspaces.adopt_root(db, str(repo))
    other = workspaces.checkout_for_target(db, str(repo), "feat/elsewhere")
    add(db, other, "faraway", status="idle")
    db.add_agent(Agent("worker", other.id, "developer", "claude", "faraway", "assign",
                       worker_status, "%worker", None, time.time(), time.time()))
    launched, pulled = [], []
    monkeypatch.setattr(agents, "is_alive", lambda a, panes=None: a.id == "faraway")
    monkeypatch.setattr(agents, "pane_owners", lambda db_, panes=None, **kw: {"%faraway": "faraway"})
    monkeypatch.setattr(agents, "settle_panes", lambda db_, group, **kw: set())
    monkeypatch.setattr(agents, "_launch", lambda db_, a, ws_, **kw: launched.append(a.id))
    monkeypatch.setattr(svc, "pull_main", lambda db_, ws_: pulled.append(ws_.id) or [])
    got = svc.continue_(db, ws, "far")
    assert got.state == "recovered" and got.restarted == 1
    assert got.root.id == "faraway" and got.workspace.id == other.id
    assert launched == ["worker"]
    assert pulled == []


@pytest.mark.parametrize("state", [
    "running",
    pytest.param("recovered", marks=pytest.mark.variant(
        "The separate recovered CLI branch must attach to the worker's session, not the caller's workspace")),
])
def test_continue_command_attaches_to_the_sessions_own_workspace(db, repo, monkeypatch, state):
    ws = workspaces.adopt_root(db, str(repo))
    other = workspaces.checkout_for_target(db, str(repo), "feat/elsewhere")
    root = add(db, other, "faraway")
    attached = []
    monkeypatch.setattr(svc, "continue_workspace", lambda *a: ws)
    monkeypatch.setattr(svc, "continue_", lambda *a, **kw: svc.Continued(state, root, other))
    monkeypatch.setattr(cli, "DB", lambda: db)
    monkeypatch.setattr(cli, "_check_updates", lambda *a: None)
    monkeypatch.setattr(cli, "_attach", lambda ws_, window=None: attached.append(ws_.id))
    monkeypatch.setattr(agents, "TERMINAL_LAUNCH", False)
    assert CliRunner().invoke(cli.app, ["continue", "far"]).exit_code == 0
    assert attached == [other.id]


@pytest.mark.parametrize("checkout_gone, state, tones", [
    pytest.param(False, "recovered", ["warn"], marks=pytest.mark.variant(
        "A launch failure only marks the worker failed, so it used to read as already running")),
    pytest.param(True, "running", [], marks=pytest.mark.variant("A removed checkout can't be retried")),
])
def test_continue_reports_a_worker_that_would_not_restart(db, repo, monkeypatch, checkout_gone, state, tones):
    ws = workspaces.adopt_root(db, str(repo))
    other = workspaces.checkout_for_target(db, str(repo), "feat/elsewhere")
    add(db, other, "faraway")
    db.add_agent(Agent("worker", other.id, "developer", "claude", "faraway", "assign",
                       "paused", "%worker", None, time.time(), time.time()))
    if checkout_gone:
        gone = workspaces.checkout_for_target(db, str(repo), "feat/gone")
        db.update_agent("worker", workspace_id=gone.id, status="failed")
        shutil.rmtree(gone.path)

    def launch(*a, **kw):
        raise agents.AgentError("no CLI")

    monkeypatch.setattr(agents, "is_alive", lambda a, panes=None: a.id == "faraway")
    monkeypatch.setattr(agents, "pane_owners", lambda db_, panes=None, **kw: {"%faraway": "faraway"})
    monkeypatch.setattr(agents, "settle_panes", lambda db_, group, **kw: set())
    monkeypatch.setattr(agents, "_launch", launch)
    monkeypatch.setattr(agents, "send_message", lambda *a, **kw: None)
    got = svc.continue_(db, ws, "far")
    assert got.state == state and got.restarted == 0
    assert [n.tone for n in got.notes] == tones


@pytest.mark.variant("Merging under a working chat in the caller's own workspace, not only elsewhere")
def test_continue_does_not_merge_under_a_healthy_chat_in_this_workspace(db, repo, monkeypatch):
    ws = workspaces.adopt_root(db, str(repo))
    add(db, ws, "nearby")
    pulled = []
    monkeypatch.setattr(agents, "is_alive", lambda a, panes=None: True)
    monkeypatch.setattr(agents, "pane_owners", lambda db_, panes=None, **kw: {"%nearby": "nearby"})
    monkeypatch.setattr(agents, "resume", lambda *a, **kw: [])
    monkeypatch.setattr(svc, "pull_main", lambda db_, home: pulled.append(home.id) or [])
    svc.continue_(db, ws, "near")
    assert pulled == []


@pytest.mark.parametrize("session_id", [
    pytest.param("old", marks=pytest.mark.variant("Named after a reboot: it was neither running nor listed as paused")),
    pytest.param(None, marks=pytest.mark.variant("A bare continue must not attach to the newer agent's pane")),
])
def test_continue_resumes_a_chat_whose_pane_id_was_reused(db, repo, monkeypatch, session_id):
    ws = workspaces.adopt_root(db, str(repo))
    add(db, ws, "old", status="idle")
    monkeypatch.setattr(agents, "is_alive", lambda a, panes=None: True)
    monkeypatch.setattr(agents, "pane_owners", lambda db_, panes=None, **kw: {"%old": "newer"})
    monkeypatch.setattr(svc.tmux, "agent_panes", lambda: [])
    monkeypatch.setattr(agents, "resume", lambda db_, rid, **kw: [db_.get_agent(rid)])
    got = svc.continue_(db, ws, session_id)
    assert got.state == "resumed" and got.root.id == "old"


@pytest.mark.variant("A worker whose worktree was deleted used to keep a live session recovering for good")
def test_a_worker_with_no_checkout_does_not_hide_paused_sessions(db, repo, monkeypatch):
    ws = workspaces.adopt_root(db, str(repo))
    add(db, ws, "live")
    add(db, ws, "waiting", status="paused")
    gone = workspaces.checkout_for_target(db, str(repo), "feat/gone")
    db.add_agent(Agent("worker", gone.id, "developer", "claude", "live", "assign",
                       "failed", "", None, time.time(), time.time()))
    shutil.rmtree(gone.path)
    monkeypatch.setattr(agents, "is_alive", lambda a, panes=None: a.id == "live")
    monkeypatch.setattr(agents, "pane_owners", lambda db_, panes=None, **kw: {"%live": "live"})
    monkeypatch.setattr(agents, "resume", lambda db_, rid, **kw: [db_.get_agent(rid)])
    got = svc.continue_(db, ws)
    assert got.state == "resumed" and got.root.id == "waiting"


@pytest.mark.parametrize("refusal", [
    pytest.param("preset", marks=pytest.mark.variant("A stopped restricted session must not have main merged first")),
    pytest.param("identity", marks=pytest.mark.variant("Another sign-in is refused by resume only after the merge")),
])
def test_continue_merges_nothing_for_a_relaunch_that_is_refused(db, repo, monkeypatch, refusal):
    ws = workspaces.adopt_root(db, str(repo))
    add(db, ws, "held", status="paused")
    pulled = []

    def ensure(a, fresh=False):
        if refusal == "identity":
            raise agents.AgentError("another identity")

    monkeypatch.setattr(agents, "is_alive", lambda a, panes=None: False)
    monkeypatch.setattr(agents, "preset_missing", lambda db_, aid: refusal == "preset")
    monkeypatch.setattr(identity_lock, "ensure", ensure)
    monkeypatch.setattr(agents, "resume", lambda *a, **kw: [])
    monkeypatch.setattr(svc, "pull_main", lambda db_, home: pulled.append(home.id) or [])
    with pytest.raises((svc.ServiceError, agents.AgentError)):
        svc.continue_(db, ws, "held")
    assert pulled == []


def test_continue_reports_an_ambiguous_prefix_when_one_chat_lost_its_pane(db, repo, monkeypatch):
    ws = workspaces.adopt_root(db, str(repo))
    add(db, ws, "ab1", status="idle")
    add(db, ws, "ab2", status="paused")
    monkeypatch.setattr(agents, "is_alive", lambda a, panes=None: a.id == "ab1")
    monkeypatch.setattr(agents, "pane_owners", lambda db_, panes=None, **kw: {"%ab1": "newer"})
    monkeypatch.setattr(svc.tmux, "agent_panes", lambda: [])
    with pytest.raises(svc.ServiceError):
        svc.continue_(db, ws, "ab")
    assert db.get_agent("ab2").status == "paused"


@pytest.mark.variant("Pausing the whole tree marked running workers paused, so resume relaunched them")
def test_gone_chat_leaves_its_running_workers_alone(db, repo, monkeypatch):
    ws = workspaces.adopt_root(db, str(repo))
    add(db, ws, "old")
    for worker in ("busy", "gone"):
        db.add_agent(Agent(worker, ws.id, "developer", "claude", "old", "assign",
                           "processing", f"%{worker}", None, time.time(), time.time()))
    db.add_agent(Agent("sub", ws.id, "developer", "subagent", "old", "assign",
                       "processing", "", None, time.time(), time.time()))
    monkeypatch.setattr(agents, "is_alive", lambda a, panes=None: a.id != "gone")
    monkeypatch.setattr(agents, "pane_owners", lambda db_, panes=None, **kw: {"%old": "newer"})
    monkeypatch.setattr(svc.tmux, "agent_panes", lambda: [])
    monkeypatch.setattr(agents, "resume", lambda db_, rid, **kw: [])
    stopped = []
    monkeypatch.setattr(procs, "stop", lambda ids, **kw: stopped.extend(ids))
    svc.continue_(db, ws, "old")
    assert sorted(stopped) == ["gone", "old", "sub"]    # what is left of the ended ones, never the running
    assert [db.get_agent(a).status for a in ("old", "busy", "gone", "sub")] == [
        "paused", "processing", "paused", "paused"]


@pytest.mark.variant("The row read before the lock is stale: settling from it pauses a chat just relaunched")
def test_gone_chat_is_read_again_once_a_resume_under_way_ends(db, repo, monkeypatch):
    ws = workspaces.adopt_root(db, str(repo))
    add(db, ws, "old")

    @contextlib.contextmanager
    def resume_lock(root_id, **kw):
        db.update_agent(root_id, tmux_window="%new")    # the other resume relaunched it
        yield

    monkeypatch.setattr(agents, "resume_lock", resume_lock)
    monkeypatch.setattr(agents, "is_alive", lambda a, panes=None: True)
    monkeypatch.setattr(agents, "pane_owners", lambda db_, panes=None, **kw: {"%old": "newer"})
    monkeypatch.setattr(svc.tmux, "agent_panes", lambda: [])
    monkeypatch.setattr(agents, "resume", lambda db_, rid, **kw: [])
    svc.continue_(db, ws, "old")
    assert db.get_agent("old").status == "idle"


@pytest.mark.variant("Another chat mid-resume must not stall or fail this continue")
def test_gone_chat_being_resumed_elsewhere_is_skipped(db, repo, monkeypatch):
    ws = workspaces.adopt_root(db, str(repo))
    add(db, ws, "old")
    add(db, ws, "waiting", status="paused")

    @contextlib.contextmanager
    def resume_lock(root_id, *, wait=True):
        if root_id == "old":
            assert not wait
            raise BlockingIOError
        yield

    monkeypatch.setattr(agents, "resume_lock", resume_lock)
    monkeypatch.setattr(agents, "is_alive", lambda a, panes=None: False)
    monkeypatch.setattr(agents, "pane_owners", lambda db_, panes=None, **kw: {"%old": "newer"})
    monkeypatch.setattr(svc.tmux, "agent_panes", lambda: [])
    monkeypatch.setattr(agents, "resume", lambda db_, rid, **kw: [])
    got = svc.continue_(db, ws)
    assert got.root.id == "waiting" and [n.tone for n in got.notes] == ["warn"]
    with pytest.raises(svc.ServiceError) as refused:
        svc.continue_(db, ws, "old")
    assert refused.value.code == "conflict"
    assert db.get_agent("old").status == "idle"


@pytest.mark.parametrize("status", [
    pytest.param("processing", marks=pytest.mark.variant("Left running under a chat that lost its pane")),
    pytest.param("failed", marks=pytest.mark.variant("failed also marks a live agent, after an auth error on one turn")),
])
def test_an_old_paused_session_with_a_working_worker_is_kept(db, repo, monkeypatch, status):
    ws = workspaces.adopt_root(db, str(repo))
    add(db, ws, "old", status="paused", since=1)
    db.add_agent(Agent("busy", ws.id, "developer", "claude", "old", "assign",
                       status, "%busy", None, 1.0, 1.0))
    monkeypatch.setattr(agents, "pane_owners", lambda db_, panes=None, **kw: {"%busy": "busy"})
    monkeypatch.setattr(agents, "is_alive", lambda a, panes=None: a.id == "busy")
    assert sessions.drop_expired(db, db.get_agent("old"), ws, time.time()) is False
    assert db.get_agent("busy")


@pytest.mark.variant("A closed agent a switch's resume skips was reported as failing to restart")
def test_continue_does_not_report_an_agent_it_never_tried_to_restart(db, repo, monkeypatch):
    ws = workspaces.adopt_root(db, str(repo))
    add(db, ws, "live")
    db.add_agent(Agent("closed", ws.id, "developer", "claude", "live", "assign",
                       "failed", "", None, time.time(), time.time()))
    db.update_agent("closed", dismissed_at=time.time())
    db.add_agent(Agent("tried", ws.id, "developer", "claude", "live", "assign",
                       "failed", "", None, time.time(), time.time()))
    db.set_mark("live", session_switch.RESUME_MEMBERS, "1")    # a switch's resume skips closed agents
    monkeypatch.setattr(agents, "is_alive", lambda a, panes=None: a.id == "live")
    monkeypatch.setattr(agents, "pane_owners", lambda db_, panes=None, **kw: {"%live": "live"})
    monkeypatch.setattr(agents, "resume", lambda *a, **kw: [])
    monkeypatch.setattr(session_switch, "check_ready_to_resume", lambda *a: None)
    [note] = svc.continue_(db, ws, "live").notes
    assert "tried" in note.text and "closed" not in note.text


@pytest.mark.variant("After a reboot, before any sweep, no newer agent has taken the dead chat's pane id")
def test_continue_resumes_a_chat_whose_pane_is_simply_gone(db, repo, monkeypatch):
    ws = workspaces.adopt_root(db, str(repo))
    add(db, ws, "old", status="idle", since=1)
    db.update_agent("old", created_at=1)
    monkeypatch.setattr(agents, "is_alive", lambda a, panes=None: False)
    monkeypatch.setattr(agents, "pane_owners", lambda db_, panes=None, **kw: {})
    monkeypatch.setattr(svc.tmux, "agent_panes", lambda: [])
    monkeypatch.setattr(agents, "resume", lambda db_, rid, **kw: [])
    assert svc.continue_(db, ws, "old").state == "resumed"


@pytest.mark.variant("A chat recorded paused with its CLI still up is kept, not relaunched: nothing to merge under it")
def test_continue_merges_nothing_under_a_paused_chat_still_in_its_pane(db, repo, monkeypatch):
    ws = workspaces.adopt_root(db, str(repo))
    add(db, ws, "old", status="paused")
    pulled = []
    monkeypatch.setattr(agents, "is_alive", lambda a, panes=None: True)
    monkeypatch.setattr(agents, "pane_owners", lambda db_, panes=None, **kw: {"%old": "old"})
    monkeypatch.setattr(svc.tmux, "agent_panes",
                        lambda: [svc.tmux.AgentPane("%old", "old", launched=True, alive=True)])
    monkeypatch.setattr(agents, "resume", lambda *a, **kw: [])
    monkeypatch.setattr(svc, "pull_main", lambda db_, home: pulled.append(home.id) or [])
    svc.continue_(db, ws, "old")
    assert pulled == []


@pytest.mark.parametrize("error", [
    pytest.param(procs.Unlisted("no process list"), marks=pytest.mark.variant(
        "Where processes can't be listed, a chat isn't relaunched beside what may still run")),
    pytest.param(subprocess.TimeoutExpired("ps", 30), marks=pytest.mark.variant(
        "A loaded machine's slow ps used to end the whole command with a traceback")),
])
def test_continue_leaves_a_gone_chat_it_cannot_check_and_says_so(db, repo, monkeypatch, error):
    ws = workspaces.adopt_root(db, str(repo))
    add(db, ws, "old")
    add(db, ws, "waiting", status="paused")

    def stop(ids, **kw):
        raise error

    live = isinstance(error, subprocess.TimeoutExpired)

    @contextlib.contextmanager
    def resume_lock(root_id, **kw):
        nonlocal live
        live = False  # the named chat can disappear while continue waits for the lock
        yield

    monkeypatch.setattr(agents, "resume_lock", resume_lock)
    monkeypatch.setattr(procs, "stop", stop)
    monkeypatch.setattr(agents, "is_alive", lambda a, panes=None: live and a.id == "old")
    monkeypatch.setattr(agents, "pane_owners", lambda db_, panes=None, **kw: {"%old": "old" if live else "newer"})
    monkeypatch.setattr(svc.tmux, "agent_panes", lambda: [])
    monkeypatch.setattr(agents, "resume", lambda db_, rid, **kw: [])
    with pytest.raises(svc.ServiceError) as refused:
        svc.continue_(db, ws, "old")
    assert refused.value.code == "conflict"
    got = svc.continue_(db, ws)
    assert got.root.id == "waiting" and [n.tone for n in got.notes] == ["warn"]
    assert db.get_agent("old").status == "idle"


@pytest.mark.variant("cull skips paused chats, so one paused but not relaunched left its workers running for good")
def test_continue_settles_only_the_gone_chat_it_resumes(db, repo, monkeypatch):
    ws = workspaces.adopt_root(db, str(repo))
    add(db, ws, "older", since=1)
    add(db, ws, "newer_one", since=2)
    db.update_agent("older", created_at=1)
    db.update_agent("newer_one", created_at=2)
    db.add_agent(Agent("busy", ws.id, "developer", "claude", "older", "assign",
                       "processing", "%busy", None, 1.0, 1.0))
    monkeypatch.setattr(agents, "is_alive", lambda a, panes=None: a.id == "busy")
    monkeypatch.setattr(agents, "pane_owners", lambda db_, panes=None, **kw: {"%busy": "busy"})
    monkeypatch.setattr(svc.tmux, "agent_panes", lambda: [])
    monkeypatch.setattr(agents, "resume", lambda db_, rid, **kw: [])
    stopped = []
    monkeypatch.setattr(procs, "stop", lambda ids, **kw: stopped.extend(ids))
    got = svc.continue_(db, ws)
    assert got.root.id == "newer_one" and stopped == ["newer_one"]
    assert [s.root.id for s in got.others] == ["older"]
    assert db.get_agent("older").status == "idle"     # still cull's to pause, with its workers


@pytest.mark.parametrize("session_id", [
    pytest.param("held", marks=pytest.mark.variant("A paused chat: main was merged, then the lock waited for")),
    pytest.param("near", marks=pytest.mark.variant("A failed live chat takes the other path to the merge")),
])
def test_continue_merges_nothing_under_a_chat_another_resume_brought_back(db, repo, monkeypatch, session_id):
    ws = workspaces.adopt_root(db, str(repo))
    aid, status = {"held": ("held", "paused"), "near": ("nearby", "failed")}[session_id]
    add(db, ws, aid, status=status)
    back, pulled = [], []

    @contextlib.contextmanager
    def resume_lock(root_id, **kw):
        db.update_agent(root_id, status="idle")    # the resume waited for relaunched it
        back.append(root_id)
        yield

    monkeypatch.setattr(agents, "resume_lock", resume_lock)
    monkeypatch.setattr(agents, "is_alive", lambda a, panes=None: bool(back) or a.status == "failed")
    monkeypatch.setattr(agents, "pane_owners", lambda db_, panes=None, **kw: {f"%{aid}": aid})
    monkeypatch.setattr(svc.tmux, "agent_panes", lambda: [])
    monkeypatch.setattr(agents, "resume", lambda *a, **kw: [])
    monkeypatch.setattr(svc, "pull_main", lambda db_, home: pulled.append(home.id) or [])
    svc.continue_(db, ws, session_id)
    assert back and pulled == []


@pytest.mark.variant("Resuming a paused session said nothing about a worker that failed to launch")
def test_continue_of_a_paused_session_reports_a_worker_that_would_not_restart(db, repo, monkeypatch):
    ws = workspaces.adopt_root(db, str(repo))
    add(db, ws, "held", status="paused")
    db.add_agent(Agent("worker", ws.id, "developer", "claude", "held", "assign",
                       "paused", "%worker", None, time.time(), time.time()))

    def resume(db_, rid, **kw):
        db_.update_agent("worker", status="failed")
        return [db_.get_agent(rid)]

    monkeypatch.setattr(agents, "is_alive", lambda a, panes=None: False)
    monkeypatch.setattr(svc.tmux, "agent_panes", lambda: [])
    monkeypatch.setattr(agents, "resume", resume)
    got = svc.continue_(db, ws, "held")
    assert got.state == "resumed"
    assert [n.tone for n in got.notes] == ["warn"] and "worker" in got.notes[0].text


@pytest.mark.variant("Refused only after the chat was stopped and paused would leave its workers running")
def test_continue_stops_nothing_for_a_gone_chat_whose_relaunch_is_refused(db, repo, monkeypatch):
    ws = workspaces.adopt_root(db, str(repo))
    add(db, ws, "old")
    db.set_mark("old", agents.LAUNCHED_MARK, "1")
    stopped = []

    def ensure(a, fresh=False):
        raise agents.AgentError("another identity")

    monkeypatch.setattr(identity_lock, "ensure", ensure)
    monkeypatch.setattr(procs, "stop", lambda ids, **kw: stopped.extend(ids))
    monkeypatch.setattr(agents, "is_alive", lambda a, panes=None: False)
    monkeypatch.setattr(agents, "pane_owners", lambda db_, panes=None, **kw: {"%old": "newer"})
    monkeypatch.setattr(svc.tmux, "agent_panes", lambda: [])
    with pytest.raises(agents.AgentError):
        svc.continue_(db, ws, "old")
    assert stopped == [] and db.get_agent("old").status == "idle"


@pytest.mark.parametrize("meanwhile", [
    pytest.param("removed", marks=pytest.mark.variant("Retention dropped it while the lock was waited for")),
    pytest.param("moved", marks=pytest.mark.variant("A handover moved its work while the lock was waited for")),
])
def test_continue_touches_nothing_of_a_chat_that_changed_before_the_lock(db, repo, monkeypatch, meanwhile):
    ws = workspaces.adopt_root(db, str(repo))
    add(db, ws, "old")
    pulled, stopped, resumed = [], [], []

    @contextlib.contextmanager
    def resume_lock(root_id, **kw):
        if meanwhile == "removed":
            db.delete_agent(root_id)
        else:
            db.set_mark(root_id, sessions.TRANSFERRED_TO, "successor")
        yield

    monkeypatch.setattr(agents, "resume_lock", resume_lock)
    monkeypatch.setattr(agents, "is_alive", lambda a, panes=None: False)
    monkeypatch.setattr(agents, "pane_owners", lambda db_, panes=None, **kw: {"%old": "newer"})
    monkeypatch.setattr(svc.tmux, "agent_panes", lambda: [])
    monkeypatch.setattr(procs, "stop", lambda ids, **kw: stopped.extend(ids))
    monkeypatch.setattr(agents, "resume", lambda db_, rid, **kw: resumed.append(rid) or [])
    monkeypatch.setattr(svc, "pull_main", lambda db_, home: pulled.append(home.id) or [])
    with pytest.raises((svc.ServiceError, agents.AgentError)):
        svc.continue_(db, ws, "old")
    assert (stopped, pulled, resumed) == ([], [], [])


@pytest.mark.parametrize("chat_status", [
    pytest.param("idle", marks=pytest.mark.variant("A gone chat: its failed worker is spared, then was relaunched")),
    pytest.param("paused", marks=pytest.mark.variant("A later try, after the chat was already recorded paused")),
])
def test_continue_does_not_relaunch_a_failed_worker_still_in_its_pane(db, repo, monkeypatch, chat_status):
    ws = workspaces.adopt_root(db, str(repo))
    add(db, ws, "old", status=chat_status, since=1)
    db.update_agent("old", created_at=1)
    db.add_agent(Agent("busy", ws.id, "developer", "claude", "old", "assign",
                       "failed", "%busy", None, 1.0, 1.0))
    if chat_status == "idle":
        db.set_mark("old", agents.LAUNCHED_MARK, "1")
    else:
        monkeypatch.setattr(identity_lock, "locked_by", lambda aid, **kw: "other" if aid == "busy" else None)
    launched, stopped, closed = [], [], []
    monkeypatch.setattr(agents, "is_alive", lambda a, panes=None: a.id == "busy")
    monkeypatch.setattr(agents, "pane_owners", lambda db_, panes=None, **kw: {"%busy": "busy", "%old": "newer"})
    monkeypatch.setattr(svc.tmux, "agent_panes", lambda: [])
    monkeypatch.setattr(agents.tmux, "kill_window", lambda target, **kw: closed.append(target))
    monkeypatch.setattr(agents, "settle_panes", lambda db_, group, **kw: set())

    def launch(db_, a, ws_, **kw):
        launched.append(a.id)
        db_.set_status(a.id, "idle")

    monkeypatch.setattr(agents, "_launch", launch)
    monkeypatch.setattr(procs, "stop", lambda ids, *args, **kw: stopped.extend(ids))
    monkeypatch.setattr(svc, "pull_main", lambda db_, home: [])
    got = svc.continue_(db, ws, "old")
    assert launched == ["old"] and "busy" not in stopped and closed == []
    assert got.notes == []
