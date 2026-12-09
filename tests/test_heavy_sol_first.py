"""heavy_sol_first: a heavy task starts on GPT Sol (dev.gpt) instead of Opus,
and a failed Sol heavy task is retried once on Opus, never twice. Off, heavy
routing and retries are as before."""
import time

import pytest

from brindle import agents, autopilot, pipeline, providers
from brindle.db import Task
from test_cascade import boss, config  # noqa: F401 - boss is a fixture
from test_heavy_escalation import heavy, piped  # noqa: F401 - fixtures


@pytest.mark.parametrize("sol_first,first", [
    pytest.param(True, "dev.gpt", marks=pytest.mark.variant(
        "the Sol lead is a value passed through lines other routing tests run: only this row sees a heavy "
        "task start on Sol")),
    pytest.param(False, "dev.claude-opus", marks=pytest.mark.variant(
        "the setting leaking into default routing changes no line's coverage: only this row sees heavy "
        "stay on Opus when it is off")),
])
def test_heavy_routes_to_sol_only_with_the_setting(db, repo, boss, monkeypatch, sol_first, first):  # noqa: F811
    monkeypatch.setattr(providers, "unusable", lambda provider, env=None: None)
    monkeypatch.setattr(agents, "unusable", lambda provider, env=None: None)
    monkeypatch.setattr(providers, "signed_out", lambda provider, env=None: None)
    monkeypatch.setattr(agents, "model_problem", lambda name, ws, **kw: None)
    config(repo, heavy_sol_first=sol_first)
    assert autopilot.choose_profile(db, "boss", str(repo), None, "task", None, "heavy")[0] == first


@pytest.mark.parametrize("sol_first,retried", [(True, ["dev.claude-opus"]), (False, [])])
def test_a_failed_sol_heavy_task_restarts_once_on_opus(db, repo, heavy, monkeypatch, sol_first,  # noqa: F811
                                                       retried):
    ws, retries, configure = heavy
    # Fable escalation off: only heavy_sol_first can start a second attempt.
    configure(heavy_sol_first=sol_first, fable_escalation=False)
    db.update_agent("w1", profile="dev.gpt")
    monkeypatch.setattr(pipeline, "merge", lambda *a, **kw: "Not merged. check `pytest` failed: 2 failed")
    agents.report_result(db, "w1", "did it")
    db.update_agent("w1", pipeline="ready")
    pipeline._finish_locked(db, db.get_agent("w1"), ws, None)
    assert [r[0] for r in retries] == retried
    if not sol_first:
        assert db.get_agent("w1").merge_failed
        return
    # The Opus attempt fails too: it goes to the supervisor, no third worker,
    # even with Fable escalation on.
    configure(heavy_sol_first=True, fable_escalation=True)
    opus = next(a.id for a in db.list_agents(ws.id) if a.profile == pipeline.ESCALATION_PROFILE)
    db.add_task(Task("t2", str(repo), opus, "boss", ws.id, "dev.claude-opus", "do the hard thing",
                     "assign", 1, None, None, None, None, "started", time.time(), weight="heavy"))
    db.update_agent(opus, pipeline="ready")
    monkeypatch.setattr(agents, "is_alive", lambda agent, panes=None: False)   # it exited: nothing else holds it back
    pipeline._finish_locked(db, db.get_agent(opus), ws, None)
    assert len(retries) == 1
    assert db.get_agent(opus).merge_failed
