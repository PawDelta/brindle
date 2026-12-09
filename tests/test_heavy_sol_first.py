"""heavy_sol_first: a heavy task starts on GPT Sol (dev.gpt) instead of Opus,
and a failed Sol heavy task is retried once on Opus, never twice. Off, heavy
routing and retries are as before."""
import time

import pytest

from brindle import agents, autopilot, pipeline, prompt_answer, providers
from brindle.db import Task
from test_cascade import boss, config  # noqa: F401 - boss is a fixture
from test_heavy_escalation import heavy, piped  # noqa: F401 - fixtures
from test_merge_order import add


@pytest.mark.parametrize("sol_first,first", [
    pytest.param(True, "dev.gpt", marks=pytest.mark.variant(
        "the Sol lead is a value passed through lines other routing tests run: only this row sees a heavy "
        "task start on Sol, and the learner not overriding it")),
    pytest.param(False, "dev.gemini", marks=pytest.mark.variant(
        "an explicit false that still locked heavy routing changes no line's coverage: only this row sees "
        "the learner keep its say when the setting is off")),
])
def test_heavy_routes_to_sol_only_with_the_setting(db, repo, boss, monkeypatch, sol_first, first):  # noqa: F811
    from brindle import learning

    monkeypatch.setattr(providers, "unusable", lambda provider, env=None: None)
    monkeypatch.setattr(agents, "unusable", lambda provider, env=None: None)
    monkeypatch.setattr(providers, "signed_out", lambda provider, env=None: None)
    monkeypatch.setattr(agents, "model_problem", lambda name, ws, **kw: None)
    # A learner that would always rather have Gemini.
    monkeypatch.setattr(learning, "choose_why", lambda *a, candidates=(), **kw:
                        ("dev.gemini", "it learned so") if "dev.gemini" in candidates else (None, None))
    config(repo, heavy_sol_first=sol_first)
    assert autopilot.choose_profile(db, "boss", str(repo), None, "task", None, "heavy")[0] == first


@pytest.mark.parametrize("sol_first,retried", [
    (True, ["dev.claude-opus"]),
    pytest.param(False, [], marks=pytest.mark.variant(
        "dropping the setting gate starts Opus for a failed Sol worker with Fable off: only this row sees it")),
])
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


def test_a_stalled_review_past_the_cap_gives_sol_its_opus_attempt(db, heavy, monkeypatch, distinct_clock):  # noqa: F811
    """review_stall_stop's cap (on by default) clears the branch before the
    fix-round path is reached: the Sol worker's Opus attempt must come first."""
    from brindle import gates

    ws, retries, configure = heavy
    configure(heavy_sol_first=True, fable_escalation=False, review_rounds=1)
    db.update_agent("w1", profile="dev.gpt", result="did it")
    monkeypatch.setattr(agents, "reopen_worker", lambda *a: True)   # round 1's fix round starts it again
    finding = "- blocker: the design is wrong."
    for round_ in (1, 2):
        sha = f"commit-{round_}"
        monkeypatch.setattr(gates, "head", lambda ws_, sha=sha: sha)
        db.update_agent("w1", pipeline="reviewing")
        add(db, ws, f"r{round_}", "review", "reviewer", parent="boss", review_sha=sha)
        db.update_agent(f"r{round_}", review_slot="")
        db.add_review(ws.id, sha, f"r{round_}", False, finding)
        pipeline.on_review(db, db.get_agent(f"r{round_}"), ws, False, finding)
        assert [r[0] for r in retries] == ([] if round_ == 1 else ["dev.claude-opus"])


@pytest.mark.parametrize("stop", ["gave_up", "api_error"])
def test_a_sol_worker_stopping_for_good_gets_its_opus_attempt(db, heavy, monkeypatch, stop):  # noqa: F811
    ws, retries, configure = heavy
    configure(heavy_sol_first=True, fable_escalation=False)
    db.update_agent("w1", profile="dev.gpt", status="processing")
    monkeypatch.setattr(prompt_answer, "at_turn_end", lambda db_, a: False)   # no question on its screen
    if stop == "api_error":
        db.set_status("w1", "idle")   # its CLI sits at its prompt after the failed turn
        assert agents.tell_parent_api_error(db, db.get_agent("w1"), "API Error: 529 overloaded")
    else:
        # An ordinary turn end is sent back to work with a reminder: no new worker.
        first = agents._stop_decision(db, db.get_agent("w1"), {})
        assert first and first["decision"] == "block"
        assert retries == []
        # It stops again without a result: it gave up.
        agents._stop_decision(db, db.get_agent("w1"), {"stop_hook_active": True})
    assert [r[0] for r in retries] == ["dev.claude-opus"]
