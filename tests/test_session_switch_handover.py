import time
from dataclasses import replace

import pytest

from brindle import agents, handover, policy, provider_switch
from test_handover import REAL_SPAWN, cut_off, out_of, setup  # noqa: F401 - worker worktree and fake launcher
from test_provider_switch import NOW
from test_session_switch import launch, move_paused_workers


def dispatch_to_successor(db, old, new, provider):
    db.add_agent(replace(db.get_agent(old), id=new, provider=provider))
    with db.tx() as c:
        c.execute("INSERT INTO session_provider_pins VALUES (?, ?)", (new, provider))
        c.execute("UPDATE agents SET parent_id=? WHERE parent_id=?", (new, old))


@pytest.mark.parametrize("stage", ["selection", pytest.param("launch", marks=pytest.mark.variant(
    "The task's caller can change after profile selection but before the old pane is stopped")),
    pytest.param("interrupted_launch", marks=pytest.mark.variant(
        "A registered worker can resume before its task has a permanent agent link"))])
def test_worker_switch_checks_task_files_for_current_caller(db, setup, monkeypatch, stage):
    _, launches, task, _ = setup
    db.add_agent(replace(db.get_agent("boss"), id="caller"))
    db.update_task(task.id, files='["private.py"]')
    if stage == "interrupted_launch":
        db.update_task(task.id, state="pending", agent_id=None)
        assert db.claim_task(task.id, guard="launch")
        with db.tx() as c:
            c.execute("INSERT INTO task_launches VALUES (?, 'w1')", (task.id,))
        assert db.recover_guarded_start("launch").state == "interrupted"
    if stage != "selection":
        monkeypatch.setattr(agents, "spawn", REAL_SPAWN)
        monkeypatch.setattr(agents, "launch_blockers", lambda *args, **kwargs: [])
        original = agents._launch

        def change_caller(db, agent, ws, **kw):
            if agent.parent_id:
                db.update_task(task.id, caller_id="caller")
                original(db, agent, ws, **kw)
            else:
                launch(db, agent, ws, **kw)

        monkeypatch.setattr(agents, "_launch", change_caller)
        monkeypatch.setattr(agents, "_stop", lambda *args: pytest.fail("stopped the source after policy changed"))
    else:
        db.update_task(task.id, caller_id="caller")

    class FilePolicy:
        refused = False

        def check_assign(self, info):
            if info.provider == "codex" and "private.py" in info.files and info.actor == "caller":
                self.refused = True
                return policy.deny("restricted files")
            return policy.allow()

    file_policy = FilePolicy()
    monkeypatch.setattr(policy, "plugin", lambda *args: file_policy)
    db.set_status("w1", "idle")
    with pytest.raises(agents.AgentError):
        move_paused_workers(db)
    assert not launches and db.get_task(task.id).agent_id == (None if stage == "interrupted_launch" else "w1")
    assert file_policy.refused
    if stage != "selection":
        assert db.get_task(task.id).caller_id == "caller"
        assert db.get_agent("w1").status == "paused"


def test_recovery_adopts_replacement_interrupted_at_insert_commit(db, setup, monkeypatch):
    _, launches, task, _ = setup
    inserted = []
    add_agent = db.add_agent

    class Interrupted(BaseException):
        pass

    def interrupt_after_commit(agent, **kwargs):
        add_agent(agent, **kwargs)
        inserted.append(agent.id)
        raise Interrupted

    out_of("claude")
    with monkeypatch.context() as patch:
        patch.setattr(agents, "spawn", REAL_SPAWN)
        patch.setattr(db, "add_agent", interrupt_after_commit)
        with pytest.raises(Interrupted):
            cut_off(db, "w1")

    [replacement] = inserted
    assert db.get_agent(replacement).status == "starting"
    assert handover.sweep(db, now=time.time() + handover.CLAIM_EXPIRES + 5)
    assert db.get_task(task.id).agent_id == replacement
    assert not launches


@pytest.mark.parametrize("switch_at", ["before_answer", pytest.param("after_claim", marks=pytest.mark.variant(
    "A supervisor can switch after Continue claims the offer but before the worker launch lock is acquired"))])
def test_existing_quota_card_respects_new_worker_pin(db, setup, monkeypatch, switch_at):
    ws, launches, _, _ = setup
    db.update_agent("w1", provider="codex", profile="developer-codex")
    monkeypatch.setattr(handover, "replacement", lambda *args: "developer-sonnet")
    monkeypatch.setattr(handover, "per_token", lambda *args: True)
    out_of("codex")
    cut_off(db, "w1")
    [offer] = handover.inbox_items(db, ws.repo_root)
    assert "continue" in {c.id for c in offer.choices}
    if switch_at == "after_claim":
        start = handover._start

        def switch_before_launch(*args, **kwargs):
            assert handover.get(db, offer.request_id).state == handover.CLAIMED
            dispatch_to_successor(db, "boss", "codex-root", "codex")
            return start(*args, **kwargs)

        monkeypatch.setattr(handover, "_start", switch_before_launch)
    else:
        dispatch_to_successor(db, "boss", "codex-root", "codex")
    monkeypatch.setattr(agents, "spawn", REAL_SPAWN)
    handover.answer(db, offer.request_id, "continue", NOW)
    assert handover.get(db, offer.request_id).state == handover.ASKING
    for cards in (handover.inbox_items(db, ws.repo_root), provider_switch.inbox_items(db, ws.repo_root, now=NOW)):
        [card] = cards
        assert {c.id for c in card.choices} == {"wait", "stop"}
    handover.answer(db, offer.request_id, "wait", NOW)
    assert handover.get(db, offer.request_id).state == handover.PARKED
    assert not launches and db.get_agent("w1").status == "paused"


@pytest.mark.variant("A worker in the shared checkout can have a different recorded owner from its supervisor")
@pytest.mark.parametrize("at_launch", [False, pytest.param(True, marks=pytest.mark.variant(
    "A change of identity during launch preflight must prevent the pane from opening"))])
def test_shared_checkout_worker_identity_checked_before_launch(db, setup, monkeypatch, at_launch):
    _, launches, task, _ = setup
    db.update_agent("boss", provider="codex")
    db.update_agent("w1", workspace_id=db.get_agent("boss").workspace_id)
    db.set_status("w1", "paused")
    def lock(*args, **kwargs):
        monkeypatch.setattr("brindle.identity_lock.locked_by",
                            lambda agent_id, fresh=False: "company" if fresh and agent_id == "w1" else None)
        return []

    if at_launch:
        real_launch = agents._launch
        monkeypatch.setattr(agents, "_launch", lambda db, a, ws, **kw:
                            real_launch(db, a, ws, **kw) if a.parent_id else launch(db, a, ws, **kw))
        monkeypatch.setattr(agents, "launch_blockers", lock)
        monkeypatch.setattr(agents, "_open_window", lambda *a, **kw: pytest.fail("opened a locked pane"))
    else:
        lock()
    with pytest.raises(agents.AgentError):
        move_paused_workers(db)
    assert not launches and db.get_task(task.id).agent_id == "w1"
    assert db.get_agent("w1").status == "paused"
