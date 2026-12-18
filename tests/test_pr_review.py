"""Behavior contracts for the independently staged PR review entry points."""
from dataclasses import replace
from pathlib import Path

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


@pytest.mark.xfail(strict=True, raises=NotImplementedError, reason="Pending numbered PR resolution")
def test_numbered_review_pins_remote_pair_without_moving_checkout(repo, monkeypatch):
    base = git.head(repo)
    head = _change(repo, "on-pr")
    git.run(["push", "origin", "HEAD:refs/heads/topic", "HEAD:refs/pull/42/head"], repo)
    local = _change(repo, "local-only")
    monkeypatch.setattr(workspaces, "gh_pr_view", lambda path, number: {
        42: dict(baseRefName="main", headRefName="topic", baseRefOid=base, headRefOid=head)
    }[number])

    target = pr_review.resolve_target(str(repo), 42)
    assert (target.base_sha, target.head_sha) == (base, head)
    assert git.head(repo) == local


@pytest.mark.xfail(strict=True, raises=AssertionError, reason="Pending review pr CLI")
def test_review_pr_cli_prints_the_pinned_diff_from_the_reviewer(repo, monkeypatch):
    _change(repo, "already-in-base")
    git.run(["branch", "release"], repo)
    _change(repo, "new-file")
    monkeypatch.chdir(repo)

    def reviewer(target):
        diff = git.out(["diff", "--name-only", target.base_sha, target.head_sha], target.repo_root)
        return pr_review.Verdict(True, diff)

    monkeypatch.setattr(pr_review, "run_reviewer", reviewer)
    result = CliRunner().invoke(cli.app, ["review", "pr", "--base", "release"])
    assert result.exit_code == 0, result.output
    assert "new-file" in result.output and "already-in-base" not in result.output


@pytest.mark.xfail(strict=True, raises=NotImplementedError, reason="Pending shared reviewer dispatch")
def test_review_reuses_approval_only_while_both_commits_match(repo, monkeypatch):
    base = git.head(repo)
    first = _change(repo, "first")
    second = _change(repo, "second")
    verdicts = iter([pr_review.Verdict(True, "one"), pr_review.Verdict(True, "two"),
                     pr_review.Verdict(False, "three")])
    monkeypatch.setattr(pr_review, "run_reviewer", lambda target: next(verdicts))
    target = pr_review.Target(str(repo), base, first)
    approved = pr_review.review(target)
    assert approved.approved and pr_review.review(target) == approved
    advanced = replace(target, head_sha=second)
    assert pr_review.review(advanced).approved
    assert not pr_review.review(replace(advanced, base_sha=first)).approved


@pytest.fixture
def supervisor(db, session_workspace, monkeypatch):
    add(db, session_workspace, "boss", "interactive", "supervisor")
    monkeypatch.setenv("BRINDLE_AGENT_ID", "boss")
    _change(session_workspace.path, "feature")
    return session_workspace


@pytest.mark.xfail(strict=True, raises=NotImplementedError, reason="Pending supervisor /pr-review")
def test_supervisor_gets_review_findings(supervisor, monkeypatch):
    finding = git.head(supervisor.path)
    monkeypatch.setattr(pr_review, "run_reviewer", lambda target: pr_review.Verdict(False, target.head_sha))
    assert finding in pr_review.run_for_caller(supervisor.path)


@pytest.mark.xfail(strict=True, raises=AssertionError, reason="Pending advisory pre-submit review")
def test_pre_submit_reviews_before_opening_even_when_changes_requested(supervisor, monkeypatch):
    opened = _fake_pr_forge(monkeypatch)
    monkeypatch.setattr(cli, "_offer_delete_on_merge", lambda repo_root: None)
    findings = []

    def reviewer(target):
        if not opened:
            findings.append(git.out(["diff", "--name-only", target.base_sha, target.head_sha], target.repo_root))
        return pr_review.Verdict(False, "changes requested")

    monkeypatch.setattr(pr_review, "run_reviewer", reviewer)
    cli.pr(supervisor.id, title="Feature", draft=False)
    assert findings == ["feature"] and opened
