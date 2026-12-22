"""The machine-wide worker limit shared fairly across sessions (brindle.fair_share),
as the start gate (tasks.task_wait) and the claim (tasks._claim_fair) apply it,
from database rows alone."""

import itertools
import json

import pytest

from brindle import agents, bus, config, fair_share, filelock, plans, policy, preflight, procs, spawn, tasks
from brindle.db import DB, Agent, Task, Workspace
from platform_marks import no_load_average

_ids = itertools.count()


@pytest.fixture
def rows(db, tmp_path, monkeypatch):
    """Two repos' workspaces, the person's limit of 4 workers, and a machine with room."""
    monkeypatch.setattr(spawn, "no_room", lambda repo_root=None: None)
    config.set_user("machine_max_workers", 4)
    for name in ("w", "w2"):
        (tmp_path / name).mkdir()
        path = str(tmp_path / name)
        db.add_workspace(Workspace(name, path, name, "worktree", "main", "main", path, None, f"s-{name}", 1.0))
    return db


def session(db, root, running=0):
    db.add_agent(Agent(root, "w", "supervisor", "claude", None, "interactive", "processing", "@0", None, 1.0))
    for _ in range(running):
        db.add_agent(Agent(f"{root}-w{next(_ids)}", "w", "developer", "claude", root, "assign", "processing",
                           "@1", None, 1.0))


def queued(db, root, at, ws="w", depends_on=None):
    t = Task(f"{root}-t{next(_ids)}", db.get_workspace(ws).repo_root, None, root, ws, "developer", "do",
             "assign", 1, None, None, None, json.dumps(depends_on) if depends_on else None, "pending", at)
    db.add_task(t)
    db.update_task(t.id, waiting="no room", waiting_since=at)
    return db.get_task(t.id)


@pytest.mark.parametrize("guard", [
    pytest.param(None, marks=pytest.mark.variant("an older launch reserves its slot until its claim ages out")),
    pytest.param("missing", marks=pytest.mark.variant(
        "a guard row without its file or a worker must also release the claim")),
])
def test_closed_session_slots_dead_launch_frees_slot(rows, guard, monkeypatch):
    config.set_user("machine_max_workers", 1)
    session(rows, "a")
    session(rows, "b")
    first = queued(rows, "a", at=1.0)
    now = 100.0
    monkeypatch.setattr(tasks.time, "time", lambda: now)
    assert rows.claim_task(first.id, guard=guard)
    theirs = queued(rows, "b", at=2.0)

    if guard is None:
        # An installed launcher can still be in preflight before registering its worker.
        assert fair_share.wait_reason(rows, theirs) is not None
        assert rows.get_task(first.id).state == "starting"
        assert tasks.launching_workers(rows, first.repo_root, []) == 1
        now += 3601

    assert fair_share.wait_reason(rows, theirs) is None
    assert rows.get_task(first.id).state == "interrupted"
    assert fair_share.running(rows) == {}
    assert tasks.launching_workers(rows, first.repo_root, []) == 0
    assert rows.pending_count("a") == 1


@pytest.mark.variant("a held guard protects a claim older than the legacy grace period")
def test_closed_session_slots_live_launch_keeps_slot(rows):
    session(rows, "a")
    first = queued(rows, "a", at=1.0)
    token = "live-claim"
    with filelock.locked(tasks._guard_path(rows, token)):
        assert rows.claim_task(first.id, guard=token)
        rows.update_task(first.id, started_at=1.0)
        assert fair_share.running(rows) == {"a": 1}
        assert rows.get_task(first.id).state == "starting"

    assert fair_share.running(rows) == {}


@pytest.mark.variant("a worker registered before its pane exists counts once against the repo's limit")
def test_closed_session_slots_registered_launch_keeps_repo_slot(rows, monkeypatch):
    session(rows, "a")
    task = queued(rows, "a", at=1.0)
    token = "registering"
    monkeypatch.setattr(procs, "agent_pids", lambda ids, **kwargs: {})

    with filelock.locked(tasks._guard_path(rows, token)):
        assert rows.claim_task(task.id, guard=token)
        worker = Agent("registering", "w", "developer", "claude", "a", "assign", "starting", "", None, 2.0)
        rows.add_agent(worker, task_id=task.id)
        assert policy.running_workers(rows, task.repo_root) == 1
        assert fair_share.running(rows) == {"a": 1}

    assert policy.running_workers(rows, task.repo_root) == 0
    assert fair_share.running(rows) == {}


def test_closed_session_slots_deleted_queue_takes_no_turn(rows):
    config.set_user("machine_max_workers", 1)
    session(rows, "b")
    orphan = queued(rows, "deleted", at=1.0)
    abandoned = queued(rows, "deleted", at=1.5)
    assert rows.claim_task(abandoned.id)
    theirs = queued(rows, "b", at=2.0)

    assert fair_share.order(rows) == [theirs.id]
    assert fair_share.wait_reason(rows, theirs) is None
    assert rows.get_task(orphan.id).state == "cancelled"
    assert rows.get_task(abandoned.id).state == "interrupted"


def test_closed_session_slots_rechecks_queue_ownership_before_cancelling(rows, monkeypatch):
    session(rows, "b")
    orphan = queued(rows, "deleted", at=1.0)
    settle = tasks.settle_orphaned_queue

    def transfer_then_settle(db, t):
        DB().update_task(t.id, caller_id="b")
        settle(db, t)

    monkeypatch.setattr(tasks, "settle_orphaned_queue", transfer_then_settle)
    fair_share.order(rows)
    transferred = rows.get_task(orphan.id)
    assert transferred.caller_id == "b" and transferred.state == "pending"
    assert fair_share.order(rows) == [orphan.id]


@pytest.mark.variant("a legacy registration with no pane counts only while its process lives")
def test_closed_session_slots_legacy_registration_requires_a_process(rows, monkeypatch):
    session(rows, "a")
    first = queued(rows, "a", at=1.0)
    assert rows.claim_task(first.id)
    worker = Agent("legacy", "w", "developer", "claude", "a", "assign", "starting", "@1", None, 2.0)
    rows.add_agent(worker, task_id=first.id)
    live = {worker.id}
    monkeypatch.setattr(agents, "is_alive", lambda agent: False)
    monkeypatch.setattr(procs, "agent_pids", lambda ids, **kwargs: {aid: {123} for aid in ids & live})

    assert fair_share.running(rows) == {"a": 1}
    assert rows.get_task(first.id).state == "starting"
    live.clear()
    assert fair_share.running(rows) == {}
    assert policy.running_workers(rows, first.repo_root) == 0
    assert rows.get_task(first.id).state == "interrupted"
    assert rows.get_agent(worker.id) is not None


@pytest.mark.parametrize("end", [
    pytest.param("close", marks=pytest.mark.variant("dismissing a session cancels its queue and frees a workerless claim")),
    pytest.param("delete", marks=pytest.mark.variant("deleting the owner cancels its descendants' queued work")),
    pytest.param("workspace", marks=pytest.mark.variant("workspace deletion also releases its running workers' slots")),
    pytest.param("pause", marks=pytest.mark.variant("pausing preserves a fresh claim and defers queued work until resume")),
], ids=str)
def test_closed_session_slots_settles_unstarted_queue(rows, end):
    session(rows, "a", running=1)
    worker = next(a for a in rows.list_agents() if a.parent_id == "a")
    first = queued(rows, worker.id, at=1.0, ws="w2")
    second = queued(rows, "a", at=2.0)
    assert rows.claim_task(second.id)
    if end == "close":
        plans.close_with_session(rows, "a", dismissed_at=3.0)
    elif end == "delete":
        rows.delete_agent("a")
    elif end == "workspace":
        rows.delete_workspace("w")
    else:
        rows.set_status("a", "paused")

    if end == "pause":
        assert fair_share.order(rows) == []
        assert rows.get_task(first.id).state == "pending"
        assert rows.get_task(second.id).state == "starting"
        rows.set_status("a", "processing")
        assert fair_share.order(rows) == [first.id]
    else:
        assert rows.get_task(first.id).state == rows.get_task(second.id).state == "cancelled"
        assert tasks.cancel_reason(rows, first.id) and tasks.cancel_reason(rows, second.id)
        workers = 0 if end == "workspace" else 1
        assert sum(fair_share.running(rows).values()) == workers
        assert policy.running_workers(rows, second.repo_root) == workers
        assert fair_share.order(rows) == []


def test_closed_session_during_preflight_discards_worker_consent(rows, monkeypatch):
    session(rows, "a")
    task = queued(rows, "a", at=1.0)
    item = preflight.Item("consent", preflight.CLAUDE_ONBOARDING, "claude", "Consent", "",
                          preflight.Action("consent", "POST", "/v1/providers/claude/consent"))

    def close_during_preflight(*args, **kwargs):
        assert rows.get_task(task.id).state == "starting"
        plans.close_with_session(DB(), "a", dismissed_at=3.0)
        assert rows.get_task(task.id).state == "cancelled"
        raise agents.PreflightBlocked([item])

    monkeypatch.setattr(agents, "delegate", close_during_preflight)
    with pytest.raises(ValueError):
        tasks.start_now(rows, rows.get_agent("a"), task.id)
    assert rows.get_task(task.id).state == "cancelled"
    assert rows.conn.execute("SELECT 1 FROM task_worker_consents WHERE task_id=?", (task.id,)).fetchone() is None
    assert not bus.tail(rows, kinds=("inbox.changed",))


def _session_capacity(rows, monkeypatch, competing):
    config.forget_user("machine_max_workers")
    busy = [3.0]
    monkeypatch.setattr(spawn, "_cores", lambda: 4)
    monkeypatch.setattr(spawn, "_load", lambda: busy[0])
    session(rows, "a", running=3)
    mine = queued(rows, "a", at=1.0)
    if competing:
        session(rows, "b")
        theirs = queued(rows, "b", at=2.0)
        assert tasks.task_wait(rows, mine) is not None   # one slot left, and b's queued work goes first
        assert tasks.task_wait(rows, theirs) is None
    else:
        assert tasks.task_wait(rows, mine) is None
        rows.add_agent(Agent("a-w-last", "w", "developer", "claude", "a", "assign", "processing", "@1", None, 1.0))
        assert tasks.task_wait(rows, mine) is not None   # even a lone session waits at the limit
        busy[0] = 1.0
        assert tasks.task_wait(rows, mine) is None       # under half the cores busy: up to 8


@pytest.mark.variant("claim race: another repo takes the last slot after this task passes the start gate")
def test_fair_share_claim_decides_again_under_the_machine_lock(rows):
    """A's task passed the gate, then B's (another repo) took the last slot
    before A claimed: A's stale decision must not start a worker over the limit."""
    config.set_user("machine_max_workers", 2)
    session(rows, "a", running=1)
    session(rows, "b")
    late = queued(rows, "a", at=1.0)
    assert tasks.task_wait(rows, late) is None
    other = queued(rows, "b", at=2.0, ws="w2")
    with tasks._guarded_claim(rows, other) as (claimed, _, _):
        assert claimed
        claimed, _refused, why = tasks._claim_fair(rows, late)
    assert not claimed and why and rows.get_task(late.id).state == "pending"


@pytest.mark.variant("claim race: another connection links the worker between the worker and claim counts")
def test_fair_share_counts_a_claim_as_it_becomes_its_worker(rows, monkeypatch):
    """A's claimed task links its worker (another connection) between the
    count's read of the workers and of the claims: still one slot taken."""
    config.set_user("machine_max_workers", 1)
    session(rows, "a")
    session(rows, "b")
    first = queued(rows, "a", at=1.0)
    theirs = queued(rows, "b", at=2.0, ws="w2")
    read_workers, linked = rows.list_agents, []

    def workers_then_link(*args, **kwargs):
        found = read_workers(*args, **kwargs)
        if not linked:
            linked.append(True)
            other = DB()
            other.add_agent(Agent("a-worker", "w", "developer", "claude", "a", "assign", "processing", "@1",
                                  None, 1.0))
            other.update_task(first.id, agent_id="a-worker", state="started")
        return found

    with tasks._guarded_claim(rows, first) as (claimed, _, _):
        assert claimed
        monkeypatch.setattr(rows, "list_agents", workers_then_link)
        claimed, _refused, why = tasks._claim_fair(rows, theirs)
    assert linked and not claimed and why


@pytest.mark.parametrize("competing", [None,
    pytest.param(True, marks=pytest.mark.variant("a session over its fair share cannot consume a competing session's capacity")),
    pytest.param(False, marks=[pytest.mark.variant("a lone session can use otherwise idle machine capacity"),
                               no_load_average]),
], ids=["round-robin", "over-share", "lone-session"])
def test_fair_share_queued_tasks_start_round_robin_across_sessions(rows, monkeypatch, competing):
    if competing is not None:
        _session_capacity(rows, monkeypatch, competing)
        return
    config.set_user("machine_max_workers", 1)
    session(rows, "a")
    session(rows, "b")
    session(rows, "c")
    a1, a2 = queued(rows, "a", at=1.0), queued(rows, "a", at=2.0)
    b1 = queued(rows, "b", at=3.0)
    # Older, but a dependency added since it began waiting holds it: it must not take a turn it can't use.
    queued(rows, "c", at=0.5, depends_on=[f"task:{b1.id}"])
    # Nor may one on a branch brindle doesn't track as a task, which git says isn't merged yet,
    # or can't tell (and that failure must not hold up anyone else's start).
    w = rows.get_workspace("w")
    for branch in ("ext", "broken"):
        rows.add_workspace(Workspace(branch, w.repo_root, branch, "worktree", branch, "main", f"{w.path}-{branch}",
                                     None, f"s-{branch}", 1.0))

    def ancestry(args, cwd=None):
        if args[0] == "merge-base" and "broken" in args:
            raise tasks.git.GitError("git is busy")
        return args[0] != "merge-base"

    monkeypatch.setattr(tasks.git, "ok", ancestry)
    queued(rows, "c", at=0.4, depends_on=["ext"])
    queued(rows, "c", at=0.3, depends_on=["broken"])
    assert fair_share.order(rows) == [a1.id, b1.id, a2.id]
    assert tasks._claim_fair(rows, a1)[0]
    rows.add_agent(Agent("a1-worker", "w", "developer", "claude", "a", "assign", "processing", "@1", None, 1.0))
    rows.update_task(a1.id, agent_id="a1-worker", state="started")
    rows.update_agent("a1-worker", status="done")   # a's worker finished: b's turn, not a's older backlog
    assert [tasks.task_wait(rows, t) is None for t in (a2, b1)] == [False, True]
