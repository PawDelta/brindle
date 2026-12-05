import pytest

from brindle import git, scratch
from brindle.cli import _here_or_scratch


@pytest.mark.parametrize("reuse", [
    pytest.param(False, marks=pytest.mark.variant("a newly created scratch repo gets the fallback identity, not only a reused one")),
    True,
], ids=["create", "reuse"])
def test_scratch_no_git_identity(db, tmp_path, monkeypatch, reuse):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for name in ("GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL", "GIT_COMMITTER_NAME",
                 "GIT_COMMITTER_EMAIL", "EMAIL", "GIT_CONFIG_COUNT", "GIT_CONFIG_PARAMETERS"):
        monkeypatch.delenv(name, raising=False)
    origin = tmp_path / "downloads"
    origin.mkdir()
    monkeypatch.chdir(origin)

    if reuse:
        # Create a session with a temporary identity so its repo has no local identity.
        with monkeypatch.context() as env:
            env.setenv("GIT_AUTHOR_NAME", "Test User")
            env.setenv("GIT_COMMITTER_NAME", "Test User")
            env.setenv("EMAIL", "test@example.com")
            existing = scratch.create(db, str(origin))

    ws = _here_or_scratch(db, reuse_scratch=reuse)

    if reuse:
        assert ws.id == existing.id
    git.require_user_identity(ws.repo_root)
