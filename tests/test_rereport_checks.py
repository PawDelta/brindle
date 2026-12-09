import json
from pathlib import Path

import pytest

from brindle import agents, gates, git, pipeline, workspaces
from brindle.config import RepoConfig
from portable import py
from test_merge_order import add, fake_spawn, repo, worktree  # noqa: F401


@pytest.fixture
def reported_branch(db, repo, monkeypatch):
    root = workspaces.adopt_root(db, str(repo))
    add(db, root, "boss", "interactive", "supervisor")
    helpers = []
    monkeypatch.setattr(agents, "_detach", helpers.append)

    def create(skip):
        (repo / ".brindle").mkdir(exist_ok=True)
        (repo / ".brindle" / "config.json").write_text(json.dumps({
            "pipeline": True, "checks": ["suite"], "rereport_skips_checks": skip,
        }))
        git.run(["add", ".brindle/config.json"], repo)
        git.run(["commit", "-qm", "configure checks"], repo)
        ws = worktree(db, repo, "feat", files={"feature.py": "x = 1\n"})
        add(db, ws, "worker", "assign", parent="boss", status="paused")
        return ws

    def run_helpers(ws):
        for argv in helpers:
            if "_review-after-checks" in argv:
                report = float(argv[argv.index("--report") + 1])
                agents.review_after_checks(db, "boss", ws, argv[argv.index("--profile") + 1],
                                           request_id=argv[argv.index("--request-id") + 1], report=report)
        helpers.clear()

    return create, helpers, run_helpers


@pytest.mark.parametrize("skip, advance, different_report, runs", [
    (True, False, True, 1),
    pytest.param(True, False, False, 1, marks=pytest.mark.variant("identical reports fold into the outbox receipt")),
    pytest.param(False, False, True, 2, marks=pytest.mark.variant("opt-out repeats the failed check")),
    pytest.param(True, True, True, 2, marks=pytest.mark.variant("a different commit invalidates the check result")),
])
def test_rereport_after_failed_checks(db, reported_branch, monkeypatch, skip, advance, different_report, runs):
    create, helpers, run_helpers = reported_branch
    ws = create(skip)
    check_runs = []

    def fail_check(*args, **kwargs):
        sha = gates.head(ws)
        check_runs.append(sha)
        return False, f"failure from {sha}"

    monkeypatch.setattr(gates, "run_checked", fail_check)

    agents.report_result(db, "worker", "done")
    run_helpers(ws)
    assert db.get_agent("worker").pipeline == "fixing"
    first_sha = check_runs[0]

    if advance:
        git.run(["commit", "--allow-empty", "-qm", "new commit"], ws.path)
    reply = agents.report_result(db, "worker", "another report" if different_report else "done")
    if runs == 1:
        assert helpers == []
        assert f"failure from {first_sha}" in reply
        assert db.get_agent("worker").pipeline_rounds == 1
    run_helpers(ws)
    assert check_runs == [first_sha, gates.head(ws)][:runs]


def test_rereport_preserves_queued_checks_and_reuses_their_pass(db, reported_branch, monkeypatch):
    create, helpers, run_helpers = reported_branch
    ws = create(True)
    check_runs = []

    def pass_check(*args, **kwargs):
        check_runs.append(gates.head(ws))
        return True, ""

    monkeypatch.setattr(gates, "run_checked", pass_check)
    monkeypatch.setattr(agents, "spawn", fake_spawn)

    agents.report_result(db, "worker", "done")
    claim = db.get_agent("worker").reviewing_since
    agents.report_result(db, "worker", "still done")
    assert db.get_agent("worker").reviewing_since == claim
    run_helpers(ws)

    reply = agents.report_result(db, "worker", "all done")
    assert "PASS `suite`" in reply
    assert helpers == [] and check_runs == [gates.head(ws)]
    assert len([agent for agent in db.list_agents(ws.id) if agent.mode == "review"]) == 1


def test_rereport_identical_text_with_tracked_edits_goes_to_supervisor(db, reported_branch, monkeypatch):
    create, helpers, run_helpers = reported_branch
    ws = create(True)
    monkeypatch.setattr(gates, "run_checked", lambda *args, **kwargs: (True, ""))
    monkeypatch.setattr(agents, "spawn", fake_spawn)
    agents.report_result(db, "worker", "done")
    run_helpers(ws)

    (Path(ws.path) / "feature.py").write_text("x = 2\n")
    agents.report_result(db, "worker", "done")

    assert db.get_agent("worker").pipeline is None
    assert helpers == []


def test_rereport_does_not_reuse_checks_run_with_untracked_inputs(db, reported_branch, monkeypatch):
    create, _, run_helpers = reported_branch
    ws = create(True)
    extra = Path(ws.path) / "fixture.txt"
    extra.touch()
    runs = []

    def check(*args, **kwargs):
        runs.append(extra.read_text() if extra.exists() else None)
        return False, "check failed"

    monkeypatch.setattr(gates, "run_checked", check)
    agents.report_result(db, "worker", "done")
    run_helpers(ws)
    extra.write_text("changed input")
    agents.report_result(db, "worker", "done")
    run_helpers(ws)
    extra.unlink()
    agents.report_result(db, "worker", "done")
    run_helpers(ws)
    assert runs == ["", "changed input", None]


def test_rereport_identical_text_runs_changed_check_config(db, repo, reported_branch, monkeypatch):
    create, _, run_helpers = reported_branch
    ws = create(True)
    commands = []

    def check(db, ws, cmd, *args, **kwargs):
        commands.append(cmd)
        return False, "check failed"

    monkeypatch.setattr(gates, "run_checked", check)
    agents.report_result(db, "worker", "done")
    run_helpers(ws)

    settings = repo / ".brindle" / "config.json"
    cfg = json.loads(settings.read_text())
    settings.write_text(json.dumps({**cfg, "checks": ["finish-line"]}))
    git.run(["commit", "-qam", "change checks"], repo)
    agents.report_result(db, "worker", "done")
    run_helpers(ws)

    settings.write_text(json.dumps(cfg))
    git.run(["commit", "-qam", "restore original checks"], repo)
    agents.report_result(db, "worker", "done")
    run_helpers(ws)
    assert commands == ["suite", "finish-line", "suite"]


def test_rereport_reuses_checks_until_setup_regenerates_an_output(db, reported_branch, monkeypatch):
    create, helpers, run_helpers = reported_branch
    ws = create(True)
    marker = Path(ws.path) / ".venv" / "marker"
    runs = []

    def setup(contents):
        command = py("from pathlib import Path; p = Path('.venv'); p.mkdir(exist_ok=True); "
                     f"(p / 'marker').write_text({contents!r})")
        assert workspaces.run_setup_commands(ws, RepoConfig(setup=[command]), anyway=True).ok

    def check(*args, **kwargs):
        runs.append(marker.read_text())
        return False, f"failure with {runs[-1]}"

    monkeypatch.setattr(gates, "run_checked", check)
    setup("first environment")
    agents.report_result(db, "worker", "done")
    run_helpers(ws)

    reply = agents.report_result(db, "worker", "still done")
    assert "failure with first environment" in reply and helpers == []

    setup("second environment")
    agents.report_result(db, "worker", "still done")
    run_helpers(ws)
    assert runs == ["first environment", "second environment"]


@pytest.mark.parametrize("passed", [
    False,
    pytest.param(True, marks=pytest.mark.variant("a passing check that leaves output still starts review")),
])
def test_report_handles_checks_that_write_untracked_output(db, reported_branch, monkeypatch, passed):
    create, _, run_helpers = reported_branch
    ws = create(True)
    output = Path(ws.path) / "test-output.log"

    def check(*args, **kwargs):
        with output.open("a") as log:
            log.write("ran\n")
        return passed, "check output"

    monkeypatch.setattr(gates, "run_checked", check)
    monkeypatch.setattr(agents, "spawn", fake_spawn)
    agents.report_result(db, "worker", "done")
    run_helpers(ws)

    assert output.read_text().splitlines() == ["ran"]
    assert db.get_agent("worker").pipeline == ("reviewing" if passed else "fixing")
    assert any(agent.mode == "review" for agent in db.list_agents(ws.id)) == passed
    if passed:
        reviewer, = [agent for agent in db.list_agents(ws.id) if agent.mode == "review"]
        db.update_agent(reviewer.id, review_sha=gates.head(ws))
        monkeypatch.setattr(agents, "finish_review_later", lambda *args: None)
        monkeypatch.setattr(agents, "close_later", lambda *args: None)
        agents.report_result(db, "worker", "another report")
        agents.submit_review(db, reviewer.id, True, "approved")
        agents.finish_review(db, reviewer.id, ws.id)
        pending = db.pending_count("boss")
        run_helpers(ws)

        assert output.read_text().splitlines() == ["ran", "ran"]
        assert db.get_agent("worker").pipeline == "reviewing"
        assert db.pending_count("boss") == pending
        fresh, = [agent for agent in db.list_agents(ws.id) if agent.mode == "review" and agent.id != reviewer.id]

        db.update_agent(fresh.id, review_sha=gates.head(ws))
        monkeypatch.setattr(agents, "alive_or_starting", lambda agent: agent.id == fresh.id)
        monkeypatch.setattr(agents, "close", lambda db, agent_id: db.update_agent(agent_id, dismissed_at=1.0))
        agents.report_result(db, "worker", "report while review is live")
        run_helpers(ws)

        assert output.read_text().splitlines() == ["ran", "ran", "ran"]
        assert db.get_agent(fresh.id).dismissed_at is not None
        assert any(agent.mode == "review" and agent.result is None and agent.dismissed_at is None
                   for agent in db.list_agents(ws.id))


@pytest.mark.parametrize("verdict_at, replacement_passes, pause", [
    (None, False, False),
    pytest.param("after", False, False, marks=pytest.mark.variant("an early approval cannot abort failing replacement checks")),
    pytest.param("after", True, False, marks=pytest.mark.variant("a passing replacement releases the earlier approval")),
    pytest.param("before", True, False, marks=pytest.mark.variant("an approval finalized late predates the replacement claim")),
    pytest.param("after", True, True, marks=pytest.mark.variant("resume releases the approval held while paused")),
    pytest.param("after", True, "changed", marks=pytest.mark.variant("resume checks new commands before releasing approval")),
])
def test_rereport_runs_changed_checks_with_a_live_reviewer(
        db, repo, reported_branch, monkeypatch, verdict_at, replacement_passes, pause):
    create, _, run_helpers = reported_branch
    ws = create(True)
    commands = []

    def check(db, ws, cmd, *args, **kwargs):
        commands.append(cmd)
        if pause and cmd == "finish-line":
            db.set_status("boss", "paused")
        return cmd == "suite" or replacement_passes, "check output"

    monkeypatch.setattr(gates, "run_checked", check)
    monkeypatch.setattr(agents, "spawn", fake_spawn)
    agents.report_result(db, "worker", "done")
    run_helpers(ws)
    reviewer, = [agent for agent in db.list_agents(ws.id) if agent.mode == "review"]
    db.update_agent(reviewer.id, review_sha=gates.head(ws))
    monkeypatch.setattr(agents, "alive_or_starting", lambda agent: agent.id == reviewer.id)
    monkeypatch.setattr(agents, "finish_review_later", lambda *args: None)
    monkeypatch.setattr(agents, "close_later", lambda *args: None)

    settings = repo / ".brindle" / "config.json"
    cfg = json.loads(settings.read_text())
    settings.write_text(json.dumps({**cfg, "checks": ["finish-line"]}))
    git.run(["commit", "-qam", "change checks"], repo)
    if verdict_at == "before":
        agents.submit_review(db, reviewer.id, True, "approved")
    agents.report_result(db, "worker", "done")
    if verdict_at == "after":
        agents.submit_review(db, reviewer.id, True, "approved")
    if verdict_at:
        agents.finish_review(db, reviewer.id, ws.id)
        assert db.get_agent("worker").pipeline == "reviewing"
    pending = db.pending_count("boss")
    run_helpers(ws)

    assert commands == ["suite", "finish-line"]
    if pause:
        assert db.get_agent("worker").pipeline == "reviewing"
        assert db.pending_count("boss") == pending
        db.delete_agent(reviewer.id)
        claim = db.get_agent("worker").reviewing_since
        if pause == "changed":
            db.update_agent("worker", review_restarted=claim)
            settings.write_text(json.dumps({**cfg, "checks": ["resumed-suite"]}))
            git.run(["commit", "-qam", "change checks while paused"], repo)
        db.set_status("boss", "processing")
        pipeline.on_resumed(db, "boss")
        assert commands == ["suite", "finish-line"]
        if pause == "changed":
            assert db.get_agent("worker").pipeline == "reviewing"
            assert db.get_agent("worker").reviewing_since == claim
            assert db.pending_count("boss") == pending
            run_helpers(ws)
            assert commands == ["suite", "finish-line", "resumed-suite"]
    assert db.get_agent("worker").pipeline == (None if replacement_passes else "fixing")
    assert [agent.id for agent in db.list_agents(ws.id) if agent.mode == "review"] == ([] if pause else [reviewer.id])
    if replacement_passes and not pause:
        pending = db.pending_count("boss")
        agents.finish_review(db, reviewer.id, ws.id)
        assert db.pending_count("boss") == pending
