import json
from pathlib import Path

import pytest

from brindle import agents, cli, gates, git, workspaces
from brindle.config import RepoConfig
from portable import py
from test_merge_order import add, fake_spawn, repo, worktree  # noqa: F401


@pytest.fixture
def reported_branch(db, repo, monkeypatch):
    root = workspaces.adopt_root(db, str(repo))
    add(db, root, "boss", "interactive", "supervisor")
    helpers = []
    monkeypatch.setattr(agents, "_detach", helpers.append)
    monkeypatch.setattr(cli, "_helper_db", lambda: db)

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

    def run_helpers(ws, *, warm=False):
        for argv in helpers:
            if warm and "_warm-checks" in argv:
                cli.warm_checks_cmd(ws.id)
            elif "_review-after-checks" in argv:
                report = float(argv[argv.index("--report") + 1])
                agents.review_after_checks(db, "boss", ws, argv[argv.index("--profile") + 1],
                                           request_id=argv[argv.index("--request-id") + 1], report=report)
        helpers.clear()

    return create, helpers, run_helpers


def change_checks(repo):
    config = repo / ".brindle" / "config.json"
    cfg = json.loads(config.read_text())
    config.write_text(json.dumps({**cfg, "checks": ["new-suite"]}))
    git.run(["commit", "-qam", "change checks"], repo)


@pytest.mark.parametrize("skip, change, different_report, runs", [
    (True, None, True, 1),
    pytest.param(True, None, False, 1, marks=pytest.mark.variant("identical reports fold into the outbox receipt")),
    pytest.param(False, None, True, 2, marks=pytest.mark.variant("opt-out repeats the failed check")),
    pytest.param(True, "commit", False, 2, marks=pytest.mark.variant("a different commit invalidates the check result")),
    pytest.param(True, "config", False, 2, marks=pytest.mark.variant("changed commands invalidate the check result")),
    pytest.param(True, "dirty", False, 2, marks=pytest.mark.variant("an untracked file invalidates the check result")),
    pytest.param(True, "setup", False, 2, marks=pytest.mark.variant("the same setup command can change an ignored file")),
])
def test_rereport_after_failed_checks(db, repo, reported_branch, monkeypatch, skip, change, different_report, runs):
    create, helpers, run_helpers = reported_branch
    ws = create(skip)
    check_runs = []

    def fail_check(*args, **kwargs):
        sha = gates.head(ws)
        check_runs.append(sha)
        return False, f"failure from {sha}"

    monkeypatch.setattr(gates, "run_checked", fail_check)
    if change == "setup":
        git.exclude_name(ws.path, "setup-env")
        setup = RepoConfig(setup=[py("with open('setup-env', 'a') as f: f.write('new environment')")])
        assert workspaces.run_setup_commands(ws, setup, anyway=True).ok

    agents.report_result(db, "worker", "done")
    run_helpers(ws)
    assert db.get_agent("worker").pipeline == "fixing"
    first_sha = check_runs[0]

    if change == "commit":
        git.run(["commit", "--allow-empty", "-qm", "new commit"], ws.path)
    elif change == "config":
        change_checks(repo)
    elif change == "dirty":
        (Path(ws.path) / "untracked.txt").touch()
    elif change == "setup":
        assert workspaces.run_setup_commands(ws, setup, anyway=True).ok
        assert git.dirty_files(ws.path) == []
    reply = agents.report_result(db, "worker", "another report" if different_report else "done")
    if runs == 1:
        assert helpers == []
        assert f"failure from {first_sha}" in reply
        assert db.get_agent("worker").pipeline_rounds == 1
    run_helpers(ws)
    assert check_runs == [first_sha, gates.head(ws)][:runs]


def test_rereport_preserves_the_active_check_claim(db, reported_branch, monkeypatch):
    create, _, run_helpers = reported_branch
    ws = create(True)
    monkeypatch.setattr(gates, "run_checked", lambda *args, **kwargs: (False, "check failed"))

    agents.report_result(db, "worker", "done")
    claim = db.get_agent("worker").reviewing_since
    agents.report_result(db, "worker", "another report")
    assert db.get_agent("worker").reviewing_since == claim
    run_helpers(ws)
    assert db.get_agent("worker").pipeline == "fixing"


def test_opted_in_failed_check_runs_once_even_when_it_writes_output(db, reported_branch, monkeypatch):
    create, _, run_helpers = reported_branch
    ws = create(True)
    artifact = Path(ws.path) / "check.log"

    def check(*args, **kwargs):
        with artifact.open("a") as output:
            output.write("ran\n")
        return False, "check failed"

    monkeypatch.setattr(gates, "run_checked", check)
    agents.report_result(db, "worker", "done")
    run_helpers(ws, warm=True)

    assert artifact.read_text().splitlines() == ["ran"]
    assert db.get_agent("worker").pipeline == "fixing"


def test_changed_checks_run_with_a_live_reviewer(db, repo, reported_branch, monkeypatch):
    create, _, run_helpers = reported_branch
    ws = create(True)
    commands = []

    def check(db, ws, cmd, *args, **kwargs):
        commands.append(cmd)
        return cmd == "suite", "check output"

    monkeypatch.setattr(gates, "run_checked", check)
    monkeypatch.setattr(agents, "spawn", fake_spawn)
    agents.report_result(db, "worker", "done")
    run_helpers(ws)
    reviewer, = [agent for agent in db.list_agents(ws.id) if agent.mode == "review"]
    db.update_agent(reviewer.id, review_sha=gates.head(ws))
    monkeypatch.setattr(agents, "alive_or_starting", lambda agent: agent.id == reviewer.id)

    change_checks(repo)
    agents.report_result(db, "worker", "done")
    run_helpers(ws)

    assert commands == ["suite", "new-suite"]
    assert db.get_agent("worker").pipeline == "fixing"
    assert [agent.id for agent in db.list_agents(ws.id) if agent.mode == "review"] == [reviewer.id]


def test_check_result_is_revalidated_before_review_starts(db, repo, reported_branch, monkeypatch):
    create, _, run_helpers = reported_branch
    ws = create(True)
    commands = []

    def check(db, ws, cmd, *args, **kwargs):
        commands.append(cmd)
        if cmd == "suite":
            change_checks(repo)
            return True, ""
        return False, "check failed"

    monkeypatch.setattr(gates, "run_checked", check)
    monkeypatch.setattr(agents, "spawn", fake_spawn)
    agents.report_result(db, "worker", "done")
    run_helpers(ws)

    assert commands == ["suite", "new-suite"]
    assert db.get_agent("worker").pipeline == "fixing"
    assert not any(agent.mode == "review" for agent in db.list_agents(ws.id))


@pytest.mark.parametrize("change", [
    "during check",
    pytest.param("setup", marks=pytest.mark.variant("the tree cache already has an old setup's pass before the report")),
    pytest.param("commit", marks=pytest.mark.variant("a new commit cannot reuse an opted-in pass even with the same tree")),
])
def test_passing_tree_cache_is_scoped_to_the_check_inputs(db, reported_branch, monkeypatch, change):
    create, _, run_helpers = reported_branch
    ws = create(True)
    git.exclude_name(ws.path, "setup-env")
    setup = RepoConfig(setup=[py("with open('setup-env', 'a') as f: f.write('x')")])
    assert workspaces.run_setup_commands(ws, setup, anyway=True).ok
    runs = []

    def run_command(*args, **kwargs):
        runs.append((Path(ws.path) / "setup-env").read_text())
        if change == "during check" and len(runs) == 1:
            assert workspaces.run_setup_commands(ws, setup, anyway=True).ok
        return len(runs) == 1, "check output"

    monkeypatch.setattr(gates, "_run_queued", run_command)
    monkeypatch.setattr(agents, "spawn", fake_spawn)
    agents.report_result(db, "worker", "done")
    run_helpers(ws)
    if change != "during check":
        if change == "commit":
            git.run(["commit", "--allow-empty", "-qm", "new commit"], ws.path)
        else:
            assert workspaces.run_setup_commands(ws, setup, anyway=True).ok
        agents.report_result(db, "worker", "done")
        run_helpers(ws)

    assert runs == ["x", "x" if change == "commit" else "xx"]
    assert db.get_agent("worker").pipeline == "fixing"
    assert sum(agent.mode == "review" for agent in db.list_agents(ws.id)) == (0 if change == "during check" else 1)


@pytest.mark.parametrize("change_before_start", [
    True,
    pytest.param(False, marks=pytest.mark.variant("revalidation updates the active helper's inputs before another attempt")),
])
def test_rereport_uses_the_inputs_adopted_by_the_active_helper(db, repo, reported_branch, monkeypatch,
                                                          change_before_start):
    create, _, run_helpers = reported_branch
    ws = create(True)
    observed_claims = []

    def check(db, ws, cmd, *args, **kwargs):
        if cmd == "suite":
            change_checks(repo)
            return True, ""
        if not observed_claims:
            agents.report_result(db, "worker", "another report")
            observed_claims.append(db.get_agent("worker").reviewing_since)
        return False, "check failed"

    monkeypatch.setattr(gates, "run_checked", check)
    agents.report_result(db, "worker", "done")
    claim = db.get_agent("worker").reviewing_since
    if change_before_start:
        change_checks(repo)
    run_helpers(ws)

    assert observed_claims == [claim]
    assert db.get_agent("worker").pipeline == "fixing"
