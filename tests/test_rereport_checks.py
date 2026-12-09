import json
from pathlib import Path

import pytest

from brindle import agents, gates, git, workspaces
from brindle.config import RepoConfig
from portable import py
from test_merge_order import add, repo, worktree  # noqa: F401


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
        config = repo / ".brindle" / "config.json"
        cfg = json.loads(config.read_text())
        config.write_text(json.dumps({**cfg, "checks": ["new-suite"]}))
        git.run(["commit", "-qam", "change checks"], repo)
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
