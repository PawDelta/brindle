import pytest

from brindle import agents, autopilot, preflight, provider_health, providers, sessions, tasks
from brindle.config import RepoConfig
from test_task_deps import dependency_rows, task_and_pinned_successor  # noqa: F401


@pytest.mark.parametrize(("weight", "default"), [
    pytest.param("medium", "developer-sonnet", marks=pytest.mark.variant(
        "A weighted task is routed by weight, so the transfer must recheck the pinned route there"
    )),
    pytest.param(None, "developer-sonnet", marks=pytest.mark.variant(
        "An unweighted task falls back to the default profile, which is on a different provider from the pin"
    )),
    pytest.param(None, "dev.gpt", marks=pytest.mark.variant(
        "The default matches the provider pin while signed out, so checking only the pin cancels the task at launch."
    )),
])
def test_transferred_task_waits_for_pinned_route(db, dependency_rows, task_and_pinned_successor, monkeypatch,
                                                weight, default):
    caller, ws, _, launched = dependency_rows
    task, successor = task_and_pinned_successor
    db.update_task(task.id, weight=weight)
    cfg = RepoConfig(default_agent=default, learning_candidates=["developer-sonnet"],
                     routing={"medium": ["dev.gpt"]})
    monkeypatch.setattr(autopilot, "load_repo_config", lambda _: cfg)
    dependent = tasks.enqueue(db, caller, ws, "developer", "Follow up", "assign", isolate=False,
                              branch=None, done_when=None, files=None, depends_on=[task.id])
    sessions._hand_over_rows(db, caller.id, successor, ws, [])
    available = False
    monkeypatch.setattr(providers, "signed_out", lambda provider, env=None: None if available else "signed out")
    delegate = agents.delegate

    def launch(db, caller, ws, profile, *args, **kwargs):
        items = [item for item in preflight.check("codex", ws.repo_root) if item.kind == "signin"]
        if items:
            raise agents.PreflightBlocked(items)
        return delegate(db, caller, ws, profile, *args, **kwargs)

    monkeypatch.setattr(agents, "delegate", launch)
    assert tasks.sweep(db) == 0
    waiting = db.get_task(task.id)
    assert waiting.state == db.get_task(dependent.id).state == "pending"
    assert waiting.waiting
    available = True
    assert tasks.sweep(db) == 1
    worker = db.get_agent(db.get_task(task.id).agent_id)
    assert launched == [worker.id]
    assert (worker.parent_id, worker.profile) == (successor.id, "dev.gpt")


def test_transferred_task_waits_for_quota_under_ceiling(db, dependency_rows, task_and_pinned_successor, monkeypatch):
    caller, ws, _, launched = dependency_rows
    task, successor = task_and_pinned_successor
    cfg = RepoConfig(default_agent="dev.gpt-astra", max_weight="medium", routing={"medium": ["dev.gpt-sol"]})
    monkeypatch.setattr(autopilot, "load_repo_config", lambda _: cfg)
    dependent = tasks.enqueue(db, caller, ws, "developer", "Follow up", "assign", isolate=False,
                              branch=None, done_when=None, files=None, depends_on=[task.id])
    sessions._hand_over_rows(db, caller.id, successor, ws, [])
    limited = True

    def health(provider, model=None, **kwargs):
        if limited and model == "gpt-6.2-sol":
            return provider_health.Health(provider_health.LIMITED, reason="quota exhausted")
        return provider_health.Health(provider_health.OK)

    monkeypatch.setattr(provider_health, "limit", health)
    assert tasks.sweep(db) == 0
    assert db.get_task(task.id).state == db.get_task(dependent.id).state == "pending"
    limited = False
    assert tasks.sweep(db) == 1
    worker = db.get_agent(db.get_task(task.id).agent_id)
    assert launched == [worker.id]
    assert (worker.parent_id, worker.profile) == (successor.id, "dev.gpt-sol")


def test_transfer_after_admission_requeues_claim(db, dependency_rows, task_and_pinned_successor, monkeypatch):
    caller, ws, _, launched = dependency_rows
    task, successor = task_and_pinned_successor
    start = tasks.start_queued

    def switch_before_start(db, admitted):
        assert db.get_task(task.id).state == "starting"
        sessions._hand_over_rows(db, caller.id, successor, ws, [])
        db.set_status(caller.id, "paused")
        return start(db, admitted)

    with monkeypatch.context() as m:
        m.setattr(tasks, "start_queued", switch_before_start)
        tasks.sweep(db)
    assert not launched
    assert tasks.sweep(db) == 1
    worker = db.get_agent(db.get_task(task.id).agent_id)
    assert launched == [worker.id]
    assert (worker.parent_id, worker.profile) == (successor.id, "developer-codex")
