"""A single Claude subscription can fill every configured review slot."""

import time
from pathlib import Path
from shutil import copyfile

import pytest
from typer.testing import CliRunner

from brindle import agents, cli, gates, git, launch_health, pipeline, review_scope, workspaces
from brindle.db import Task
from brindle.profiles import load_profile
from brindle.service import inbox
from test_merge_order import add
from test_pipeline_idempotent import drain
from test_reviewer_dedupe import fake_spawn
from test_routing import config


@pytest.fixture
def branch(db, repo, monkeypatch):
    root = workspaces.adopt_root(db, str(repo))
    add(db, root, "boss", "interactive", "supervisor", status="processing")
    ws = workspaces.create(db, str(repo), "feat").workspace
    add(db, ws, "writer", "assign", "dev.claude-sonnet", parent="boss", result="done", pipeline="reviewing")
    db.update_agent("writer", reviewing_since=time.time())
    db.add_task(Task("task", str(repo), "writer", "boss", root.id, "developer", "do it", "assign", 1,
                     "feat", None, None, None, "started", time.time(), weight="heavy"))
    available = {"claude"}
    dead = set()
    monkeypatch.setattr(agents, "unusable", lambda provider, env=None:
                        None if provider in available else f"{provider} is unavailable")
    monkeypatch.setattr(agents, "is_alive", lambda a, panes=None: a.id not in dead and a.status != "done")
    monkeypatch.setattr(agents, "send_message", lambda db_, to, body, **kw: db_.enqueue(to, body, None))
    monkeypatch.setattr(agents, "_notify_supervisor", lambda *a: None)
    return ws, fake_spawn(monkeypatch), available, dead


@pytest.mark.variant("small reviews take the sized-profile path, which must also skip the writer's model")
def test_small_review_prefers_an_available_different_claude_model(db, branch, monkeypatch):
    ws, _, _, _ = branch
    monkeypatch.setattr("brindle.review_scope.small_branch", lambda *a: True)
    reviewer = agents.request_review(db, db.get_agent("boss"), ws)
    assert load_profile(reviewer.profile, ws.repo_root).model != load_profile("dev.claude-sonnet").model


@pytest.mark.parametrize("preferred,checks", [
    pytest.param("review.gpt", False, marks=pytest.mark.variant(
        "a second review with no checks queued must take a Claude model when GPT is unavailable")),
    pytest.param("review.gpt", True, marks=pytest.mark.variant(
        "a queued primary on the same profile must not hide a dead second reviewer")),
    pytest.param("review.claude-sonnet.high", False, marks=pytest.mark.variant(
        "different effort profiles for the same model should give way to a different model")),
])
def test_second_review_fills_its_slot_with_an_available_model(db, repo, branch, preferred, checks, monkeypatch):
    ws, started, available, dead = branch
    config(repo, second_review={"heavy": preferred}, review_sizing=False,
           review_profile="reviewer", checks=["checks"] if checks else [],
           routing_locked={"reviewer": checks})
    queued = []
    if checks:
        monkeypatch.setattr(agents, "_detach", queued.append)
        monkeypatch.setattr(gates, "check_summary", lambda *a, **kw: "PASS `checks`")
        monkeypatch.setattr(cli, "_helper_db", lambda: db)
        monkeypatch.setattr(cli, "_run_by_an_agent", lambda: None)   # the daemon queued it
        available.add("codex")
    cfg = workspaces.config_for(db, ws)
    boss, worker = db.get_agent("boss"), db.get_agent("writer")
    for _ in range(2):
        pipeline._start_review(db, cfg, boss, worker, ws, worker.result, worker.reviewing_since)
    if checks:
        available.remove("codex")
        primary_helper, second_helper = queued
        # A queued helper from before second requests had slot-based keys.
        second_key = agents._review_request_key(None, preferred, False, True)
        slot_claim = agents._review_request_file(ws.id, second_key)
        legacy_claim = agents._review_request_file(ws.id, preferred)
        slot_claim.replace(legacy_claim)
        _, sha, queued_at, report, model = legacy_claim.read_text().splitlines()
        second_command = second_helper[second_helper.index("_review-after-checks"):]
        slot_claim.write_text(f"current-claim\n{sha}\n{queued_at}\n{report}\n{model}")
        result = CliRunner().invoke(cli.app, second_command)
        assert result.exit_code == 0, result.output
        assert not started
        # A running check helper follows HEAD for its report, even after its launch grace.
        slot_claim.write_text(f"current-claim\n{sha}\n{float(queued_at) - agents.LAUNCH_GRACE}\n{report}\n{model}")
        with gates.marker("review-request", "current-claim"):
            git.run(["commit", "--allow-empty", "-m", "Advance HEAD"], ws.path)
            result = CliRunner().invoke(cli.app, second_command)
            assert result.exit_code == 0, result.output
            assert not started
            assert agents._review_requested(ws.id, second_key, "current-claim")
        # The file can survive its helper and the report that queued it.
        slot_claim.write_text(f"orphaned-claim\n{gates.head(ws)}\n{queued_at}\n{float(report) - 1}\n{model}")
        result = CliRunner().invoke(cli.app, second_command)
        assert result.exit_code == 0, result.output
        assert len(started) == 1
        [stopped] = started
        dead.add(stopped.id)
        monkeypatch.setattr(launch_health, "last_error", lambda a: "Error: connection refused")
        assert pipeline.on_reviewer_dead(db, stopped, ws)
        assert len(started) == 2
        result = CliRunner().invoke(cli.app, primary_helper[primary_helper.index("_review-after-checks"):])
        assert result.exit_code == 0, result.output
    assert len(started) == (3 if checks else 2)
    first, second = sorted((a for a in started if a.id not in dead), key=lambda a: db.review_slot(a.id))
    assert all(a.provider == "claude" for a in started)
    # Whichever launches second gives way, even a primary queued on the same profile.
    assert load_profile(first.profile).model != load_profile(second.profile).model
    sha = gates.head(ws)
    db.add_review(ws.id, sha, first.id, True, "approved")
    assert pipeline.second_review_pending(db, cfg, worker, ws)
    if not checks:
        db.set_result(first.id, "approved")
        dead.add(second.id)
        pipeline._start_review(db, cfg, boss, worker, ws, worker.result, worker.reviewing_since)
        assert len(started) == 3
        second = started[-1]
        assert db.review_slot(second.id) == preferred
    db.add_review(ws.id, sha, second.id, True, "approved")
    assert not pipeline.second_review_pending(db, cfg, worker, ws)


@pytest.mark.parametrize("order,second,expected", [
    pytest.param("second-first", "dev.claude-opus", ("review.gpt", "dev.claude-opus"), marks=pytest.mark.variant(
        "secondary checks can finish before a primary reviewer row records the saving choice")),
    pytest.param("primary-falls-back-first", "dev.claude-opus", ("dev.claude-opus", "review.claude-sonnet.high"),
                 marks=pytest.mark.variant(
        "the queued primary claim can outlive the launch of a different primary reviewer")),
    pytest.param("primary-falls-back-last", "review.gemini", ("dev.claude-opus", "review.gemini"),
                 marks=pytest.mark.variant(
        "a primary falling back after the second launched must repeat neither its model nor the writer's")),
])
def test_manual_saving_second_helper_finishes_first(db, repo, branch, order, second, expected, monkeypatch):
    ws, started, available, dead = branch
    available.add("codex")
    if second == "review.gemini":
        available.add("antigravity")
    config(repo, second_review={"heavy": second}, review_sizing=False, checks=["checks"])
    cfg = workspaces.config_for(db, ws)
    # An earlier dispatch's dead primary on this commit says nothing about the queued one.
    stale = agents.request_review(db, db.get_agent("boss"), ws, second, slot="")
    dead.add(stale.id)
    db.set_manual_token_saving(True)
    queued = []
    monkeypatch.setattr(agents, "_detach", queued.append)
    monkeypatch.setattr(gates, "check_summary", lambda *a, **kw: "PASS")
    monkeypatch.setattr(cli, "_helper_db", lambda: db)
    monkeypatch.setattr(cli, "_run_by_an_agent", lambda: None)
    worker = db.get_agent("writer")
    pipeline._start_review(db, cfg, db.get_agent("boss"), worker, ws, worker.result, worker.reviewing_since)
    primary, secondary = queued

    def run(helper):
        result = CliRunner().invoke(cli.app, helper[helper.index("_review-after-checks"):])
        assert result.exit_code == 0, result.output

    if order == "primary-falls-back-first":
        available.remove("codex")
        request = agents.request_review

        def launch(*args, **kw):
            reviewer = request(*args, **kw)
            if not kw["second"]:
                # The primary has launched, but its helper hasn't cleared its claim yet.
                assert agents._review_pending(ws.id, "", None, worker.reviewing_since, profile="review.gpt")
                run(secondary)
            return reviewer

        monkeypatch.setattr(agents, "request_review", launch)
        run(primary)
    else:
        run(secondary)
        if order == "primary-falls-back-last":
            available.remove("codex")
        run(primary)
    chosen = {db.review_slot(a.id): a.profile for a in started if a is not stale}
    assert (chosen[""], chosen[second]) == expected


@pytest.mark.parametrize("checks", [False, True])
@pytest.mark.variant("a closed primary's approval must still keep its model out of a replacement second review")
def test_replaced_second_review_differs_from_a_deleted_primary(db, repo, branch, checks, monkeypatch):
    ws, started, available, dead = branch
    second = "dev.claude-opus"
    config(repo, second_review={"heavy": second}, review_sizing=False, checks=["checks"] if checks else [])
    cfg = workspaces.config_for(db, ws)
    db.set_manual_token_saving(True)
    queued = []
    monkeypatch.setattr(agents, "_detach", queued.append)
    monkeypatch.setattr(gates, "check_summary", lambda *a, **kw: "PASS")
    monkeypatch.setattr(cli, "_helper_db", lambda: db)
    monkeypatch.setattr(cli, "_run_by_an_agent", lambda: None)
    boss, worker = db.get_agent("boss"), db.get_agent("writer")

    def run(helper):
        result = CliRunner().invoke(cli.app, helper[helper.index("_review-after-checks"):])
        assert result.exit_code == 0, result.output

    # The primary launches on the second slot's preferred profile; the second gives way.
    primary = agents.request_review(db, boss, ws, second, slot="")
    pipeline._start_review(db, cfg, boss, worker, ws, worker.result, worker.reviewing_since)
    for helper in queued[::-1]:
        run(helper)
    [other] = [a for a in started if a.id != primary.id and db.review_slot(a.id) == second]
    db.add_review(ws.id, gates.head(ws), primary.id, True, "approved")
    db.delete_agent(primary.id)
    dead.add(other.id)
    available.add("codex")   # a fresh primary pick would no longer be the one that approved
    queued.clear()
    pipeline._start_review(db, cfg, boss, worker, ws, worker.result, worker.reviewing_since)
    for helper in queued:
        run(helper)
    replacement = started[-1]
    assert replacement.id not in (primary.id, other.id)
    assert db.review_slot(replacement.id) == second
    assert load_profile(replacement.profile).model != load_profile(primary.profile).model


def queue_helpers(db, monkeypatch):
    queued = []
    monkeypatch.setattr(agents, "_detach", queued.append)
    monkeypatch.setattr(gates, "check_summary", lambda *a, **kw: "PASS")
    monkeypatch.setattr(cli, "_helper_db", lambda: db)
    monkeypatch.setattr(cli, "_run_by_an_agent", lambda: None)

    def run(helper):
        result = CliRunner().invoke(cli.app, helper[helper.index("_review-after-checks"):])
        assert result.exit_code == 0, result.output

    return queued, run


@pytest.mark.variant("the second launched on the queued primary's model when nothing else could run")
def test_late_primary_avoids_the_launched_second(db, repo, branch, monkeypatch):
    ws, started, available, _ = branch
    second = "review.gemini"
    config(repo, second_review={"heavy": second}, review_sizing=False, checks=["checks"])
    cfg = workspaces.config_for(db, ws)
    queued, run = queue_helpers(db, monkeypatch)
    worker = db.get_agent("writer")
    pipeline._start_review(db, cfg, db.get_agent("boss"), worker, ws, worker.result, worker.reviewing_since)
    primary, secondary = queued
    chosen = primary[primary.index("--profile") + 1]
    can_run = agents._reviewer_can_run

    def only_the_primarys(name, *args, **kw):
        if name != chosen:
            raise agents.AgentError(f"{name} can't run")
        return can_run(name, *args, **kw)

    with monkeypatch.context() as limited:
        limited.setattr(agents, "_reviewer_can_run", only_the_primarys)
        run(secondary)
    assert [a.profile for a in started] == [chosen]
    run(primary)
    other, first = started
    assert db.review_slot(first.id) == ""
    assert load_profile(first.profile).model != load_profile(other.profile).model


@pytest.mark.parametrize("checks", [
    pytest.param(False, marks=pytest.mark.variant("an immediate redispatch must pair with the live primary, not a fresh pick")),
    pytest.param(True, marks=pytest.mark.variant("a live primary that cannot start again must not block the second check")),
])
def test_redispatched_second_avoids_the_live_primary(db, repo, branch, checks, monkeypatch):
    ws, started, available, _ = branch
    second = "dev.claude-opus"
    config(repo, second_review={"heavy": second}, review_sizing=False, checks=["checks"] if checks else [])
    cfg = workspaces.config_for(db, ws)
    db.set_manual_token_saving(True)
    boss, worker = db.get_agent("boss"), db.get_agent("writer")
    primary = agents.request_review(db, boss, ws, second, slot="")
    available.add("codex")
    if checks:
        available.remove("claude")
        queued, run = queue_helpers(db, monkeypatch)
    pipeline._start_review(db, cfg, boss, worker, ws, worker.result, worker.reviewing_since)
    if checks:
        [helper] = queued
        run(helper)
    [replacement] = [a for a in started if a.id != primary.id]
    assert db.review_slot(replacement.id) == second
    assert load_profile(replacement.profile).model != load_profile(primary.profile).model


@pytest.mark.variant("sizing re-picks a light primary at launch and must not undo its pairing")
def test_sized_late_primary_keeps_differing_from_the_second(db, repo, branch, monkeypatch):
    ws, started, _, _ = branch
    config(repo, second_review={"heavy": "dev.claude-opus"}, checks=["checks"])
    cfg = workspaces.config_for(db, ws)
    assert cfg.review_sizing
    monkeypatch.setattr("brindle.review_scope.small_branch", lambda *a: False)
    queued, run = queue_helpers(db, monkeypatch)
    worker = db.get_agent("writer")
    pipeline._start_review(db, cfg, db.get_agent("boss"), worker, ws, worker.result, worker.reviewing_since)
    primary, secondary = queued
    # A light pick, queued while the branch was still small; the branch has grown since.
    primary[primary.index("--profile") + 1] = review_scope.LIGHT_PROFILE
    usual = "dev.claude-opus"

    def only_the_usual(name, *args, **kw):
        if name != usual:
            raise agents.AgentError(f"{name} can't run")

    # The light reviewer is out while the second launches, so it takes the usual one.
    with monkeypatch.context() as limited:
        limited.setattr(agents, "_reviewer_can_run", only_the_usual)
        run(secondary)
    run(primary)
    other, first = started
    assert load_profile(first.profile).model != load_profile(other.profile).model


@pytest.mark.variant("an approval must keep the provider it ran on after its profile is repointed")
def test_second_differs_from_a_repointed_approver(db, repo, branch, monkeypatch):
    ws, started, available, _ = branch
    library = repo / ".brindle" / "agents"
    library.mkdir(parents=True, exist_ok=True)
    profile = "---\nname: {0}\ndescription: {0}\nprovider: {1}\nmodel: {2}\n---\nReview.\n"
    (library / "mine.md").write_text(profile.format("mine", "claude", "opus"))
    second = "dev.claude-opus"
    config(repo, second_review={"heavy": second}, review_sizing=False)
    cfg = workspaces.config_for(db, ws)
    boss, worker = db.get_agent("boss"), db.get_agent("writer")
    primary = agents.request_review(db, boss, ws, "mine", slot="")
    db.record_agent_launch_model(primary.id, "opus")   # as a real launch records it
    db.add_review(ws.id, gates.head(ws), primary.id, True, "approved")
    db.delete_agent(primary.id)
    (library / "mine.md").write_text(profile.format("mine", "codex", "gpt-5"))

    pipeline._start_review(db, cfg, boss, worker, ws, worker.result, worker.reviewing_since)

    assert load_profile(started[-1].profile, ws.repo_root).model != "opus"


@pytest.mark.variant("a named review the primary joined must count as the primary's approval")
def test_joined_named_review_completes_the_pair(db, repo, branch, monkeypatch):
    ws, started, available, _ = branch
    config(repo, second_review={"heavy": "dev.claude-opus"}, review_sizing=False, checks=["checks"])
    cfg = workspaces.config_for(db, ws)
    queued, run = queue_helpers(db, monkeypatch)
    boss, worker = db.get_agent("boss"), db.get_agent("writer")
    named = pipeline._first_review_profile(db, cfg, worker, ws, boss.id)
    agents.start_review(db, boss, ws, named)
    pipeline._start_review(db, cfg, boss, worker, ws, worker.result, worker.reviewing_since)
    assert len(queued) == 2   # the named check and the second review; no other primary
    for helper in queued:
        run(helper)
    for reviewer in started:
        db.add_review(ws.id, gates.head(ws), reviewer.id, True, "approved")
    assert not pipeline.second_review_pending(db, cfg, worker, ws)


def test_dead_reviewer_can_restart_on_another_claude_model(db, branch, repo, monkeypatch):
    ws, started, _, dead = branch
    scenarios = Path(__file__).parent / "fixtures" / "agents_routing"
    library = repo / ".brindle" / "agents"
    library.mkdir(parents=True, exist_ok=True)
    copyfile(scenarios / "review.gpt-luna.md", library / "review.gpt-luna.md")
    copyfile(scenarios / "unavailable-reviewer/config.json", library.parent / "config.local.json")
    first = agents.request_review(db, db.get_agent("boss"), ws, "reviewer", second=True, slot="review.gpt")
    dead.add(first.id)
    monkeypatch.setattr(launch_health, "last_error", lambda a: "Error: connection refused")
    assert pipeline.on_reviewer_dead(db, first, ws)
    assert len(started) == 2
    _, replacement = started
    assert replacement.provider == first.provider
    assert load_profile(replacement.profile).model != load_profile(first.profile).model
    assert db.review_slot(replacement.id) == "review.gpt"
    assert db.get_agent("writer").pipeline == "reviewing"


def test_unavailable_review_needs_the_supervisor_and_person(db, branch):
    ws, started, available, _ = branch
    available.clear()
    cfg = workspaces.config_for(db, ws)
    boss, worker = db.get_agent("boss"), db.get_agent("writer")
    pipeline._start_review(db, cfg, boss, worker, ws, worker.result, worker.reviewing_since)
    assert started == [] and db.get_agent(worker.id).pipeline is None
    [message] = drain(db)
    assert "needs you" in message
    state = pipeline.review_state(db, ws)
    assert state and inbox.needs_you({"id": worker.id, "mode": worker.mode, "status": "idle", "reported": True},
                                    {"autopilot": True, "review_state": state})
