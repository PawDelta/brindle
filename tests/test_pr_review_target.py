import pytest

from brindle import git, workspaces
from brindle.pr_review import resolve_target


@pytest.mark.variant("A local main ahead of origin must not hide unpublished changes")
def test_local_review_uses_remote_base_even_when_local_main_is_ahead(repo):
    remote = git.head(repo)
    git.run(["commit", "--allow-empty", "-qm", "unpushed"], repo)
    target = resolve_target(str(repo))
    assert (target.base_sha, target.head_sha) == (remote, git.head(repo))


def test_numbered_review_fetches_both_missing_commits(repo, tmp_path, monkeypatch):
    checkout = tmp_path / "review"
    git.run(["clone", str(tmp_path / "origin.git"), str(checkout)], tmp_path)
    local = git.head(checkout)
    git.run(["commit", "--allow-empty", "-qm", "base"], repo)
    base = git.head(repo)
    git.run(["checkout", "-qb", "topic", local], repo)
    git.run(["commit", "--allow-empty", "-qm", "topic"], repo)
    head = git.head(repo)
    git.run(["push", "origin", f"{base}:refs/heads/main", "HEAD:refs/pull/42/head"], repo)
    monkeypatch.setattr(workspaces, "gh_pr_view", lambda *_: dict(baseRefOid=base, headRefOid=head))
    # Only the foreground connection config grants access to this local stand-in.
    git.run(["remote", "set-url", "origin", "private-origin"], checkout)
    origin = (tmp_path / "origin.git").as_posix()
    monkeypatch.setattr(git, "connected_github_config", lambda: [
        "-c", f"url.{origin}.insteadOf=private-origin",
    ])

    target = resolve_target(str(checkout), 42)
    assert (target.base_sha, target.head_sha) == (base, head)
    assert git.out(["merge-base", target.base_sha, target.head_sha], target.repo_root) == local
    assert git.head(checkout) == local


def test_unavailable_pr_head_cannot_be_replaced_by_current_pull_ref(repo, monkeypatch):
    git.run(["push", "origin", "HEAD:refs/pull/42/head"], repo)
    monkeypatch.setattr(workspaces, "gh_pr_view", lambda *_: dict(
        baseRefOid=git.head(repo), headRefOid="a" * 40,
    ))
    with pytest.raises(git.GitError):
        resolve_target(str(repo), 42)
