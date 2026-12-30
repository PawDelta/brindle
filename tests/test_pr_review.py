"""Review the integrated change from a terminal or supervisor checkout."""
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

from brindle import cli, git, pr_review, workspaces
from test_merge_order import add
from test_workspaces import _fake_pr_forge, session_workspace  # noqa: F401


def _change(path, name):
    (Path(path) / name).write_text(name)
    git.run(["add", name], path)
    git.run(["commit", "-qm", name], path)
    return git.head(path)


def test_numbered_review_excludes_unpublished_local_work(repo, monkeypatch):
    base = git.head(repo)
    head = _change(repo, "on-pr")
    git.run(["push", "origin", "HEAD:refs/heads/topic", "HEAD:refs/pull/42/head"], repo)
    local = _change(repo, "local-only")
    monkeypatch.setattr(workspaces, "gh_pr_view", lambda path, number: {
        42: dict(baseRefName="main", headRefName="topic", baseRefOid=base, headRefOid=head)
    }[number])

    monkeypatch.chdir(repo)
    monkeypatch.setattr(pr_review, "run_reviewer", lambda target: SimpleNamespace(
        approved=True, summary=git.out(["diff", "--name-only", f"{target.base_sha}...{target.head_sha}"], target.repo_root)))
    result = CliRunner().invoke(cli.app, ["review", "pr", "42"])
    assert result.exit_code == 0 and "on-pr" in result.output and "local-only" not in result.output
    assert git.head(repo) == local

    monkeypatch.setenv("BRINDLE_AIRGAP", "1")
    monkeypatch.setattr(workspaces, "gh_pr_view", lambda *_: pytest.fail("outbound lookup"))
    assert CliRunner().invoke(cli.app, ["review", "pr", "42"]).exit_code == 2


@pytest.mark.variant("An explicit release base must exclude changes already in that release from the reviewed diff")
def test_integrated_review_against_explicit_base(repo, monkeypatch):
    _change(repo, "already-in-base")
    git.run(["branch", "release"], repo)
    _change(repo, "new-file")
    monkeypatch.chdir(repo)

    def reviewer(target):
        diff = git.out(["diff", "--name-only", target.base_sha, target.head_sha], target.repo_root)
        return SimpleNamespace(approved=True, summary=diff)

    monkeypatch.setattr(pr_review, "run_reviewer", reviewer)
    result = CliRunner().invoke(cli.app, ["review", "pr", "--base", "release"])
    assert result.exit_code == 0, result.output
    assert "new-file" in result.output and "already-in-base" not in result.output


@pytest.fixture
def supervisor(db, session_workspace, monkeypatch):
    add(db, session_workspace, "boss", "interactive", "supervisor")
    monkeypatch.setenv("BRINDLE_AGENT_ID", "boss")
    _change(session_workspace.path, "feature")
    return session_workspace


def test_sandboxed_review_reports_incomplete_when_database_is_private(supervisor, monkeypatch):
    monkeypatch.chdir(supervisor.path)

    def blocked():
        raise sqlite3.OperationalError("unable to open database file")

    monkeypatch.setattr(pr_review, "DB", blocked)
    result = CliRunner().invoke(cli.app, ["review", "pr"])
    assert result.exit_code == 2 and not isinstance(result.exception, sqlite3.Error)


@pytest.mark.variant("A negative verdict in a supervisor checkout must surface findings and still allow submission")
def test_integrated_supervisor_review_reports_findings_without_blocking_manual_submission(supervisor, monkeypatch):
    monkeypatch.chdir(supervisor.path)

    def reviewer(target):
        return SimpleNamespace(approved=False, summary=f"finding-{target.head_sha}")

    monkeypatch.setattr(pr_review, "run_reviewer", reviewer)
    result = CliRunner().invoke(cli.app, ["review", "pr"])
    assert result.exit_code == 1 and f"finding-{git.head(supervisor.path)}" in result.output

    opened = _fake_pr_forge(monkeypatch)
    monkeypatch.setattr(cli, "_offer_delete_on_merge", lambda repo_root: None)
    cli.pr(supervisor.id, title="Feature", draft=False)
    assert opened
