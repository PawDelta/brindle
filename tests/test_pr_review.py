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


@pytest.mark.variant("An explicit release base must exclude changes already in that release from the reviewed diff")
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


@pytest.mark.variant("A negative verdict in a supervisor checkout must surface findings and still allow submission")
@pytest.mark.xfail(strict=True, raises=AssertionError, reason="Pending advisory review pr CLI")
def test_supervisor_can_submit_after_cli_review_requests_changes(supervisor, monkeypatch):
    monkeypatch.chdir(supervisor.path)

    def reviewer(target):
        return pr_review.Verdict(False, f"finding-{target.head_sha}")

    monkeypatch.setattr(pr_review, "run_reviewer", reviewer)
    result = CliRunner().invoke(cli.app, ["review", "pr"])
    assert f"finding-{git.head(supervisor.path)}" in result.output

    opened = _fake_pr_forge(monkeypatch)
    monkeypatch.setattr(cli, "_offer_delete_on_merge", lambda repo_root: None)
    cli.pr(supervisor.id, title="Feature", draft=False)
    assert opened
