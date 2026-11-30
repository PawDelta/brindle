import time

from brindle import status_cache, view, workspaces


def test_creating_a_workspace_recounts_only_the_new_one(db, repo, monkeypatch):
    """Making a worktree rewrites the repo's shared .git/config (its base,
    extensions.worktreeConfig): every other worktree's count must still
    stand, so the snapshot after a session's create counts only the new one
    instead of a git status for every worktree of the repo."""
    old = [workspaces.create(db, str(repo), name).workspace for name in ("one", "two", "three")]
    now = time.time()
    status_cache.warm([(ws.path, ws.base_branch) for ws in old], now=now)

    new = workspaces.create(db, str(repo), "four").workspace

    known = view.KnownGit(db, now=now)
    view.snapshot(db, str(repo), panes={}, read_screens=False, known_git=known)
    assert [ws.id for ws, _ in known.pending] == [new.id]

    counted, compute = [], status_cache._compute_status
    monkeypatch.setattr(status_cache, "_compute_status",
                        lambda path, *a, **k: (counted.append(str(path)), compute(path, *a, **k))[1])
    status_cache.warm([(ws.path, ws.base_branch) for ws in old + [new]], now=now)
    assert counted == [new.path]
