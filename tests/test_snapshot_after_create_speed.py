import time

from brindle import status_cache, view, workspaces


def test_creating_a_workspace_recounts_only_the_new_one(db, repo, monkeypatch):
    """Making a worktree rewrites the repo's shared .git/config (its base,
    extensions.worktreeConfig). The snapshot after a session's create reads
    no git file beyond what it did before (that config included: the count
    after it reads it, once), and that count runs git only for the new
    worktree, not a git status for every worktree of the repo."""
    old = [workspaces.create(db, str(repo), name).workspace for name in ("one", "two", "three")]
    now = time.time()
    status_cache.warm([(ws.path, ws.base_branch) for ws in old], now=now)
    shown_before = {ws.id: view.git_counts(ws, now) for ws in old}

    new = workspaces.create(db, str(repo), "four").workspace

    parsed = []
    parse = getattr(status_cache, "_parse_config", None)
    monkeypatch.setattr(status_cache, "_parse_config", lambda data: (parsed.append(1), parse(data))[1],
                        raising=False)
    known = view.KnownGit(db, now=now)
    rows = view.snapshot(db, str(repo), panes={}, read_screens=False, known_git=known)
    assert parsed == []
    assert {r["id"]: (r["ahead"], r["behind"], r["dirty"]) for r in rows if r["id"] in shown_before} == \
        {i: tuple(c) for i, c in shown_before.items()}

    counted, compute = [], status_cache._compute_status
    monkeypatch.setattr(status_cache, "_compute_status",
                        lambda path, *a, **k: (counted.append(str(path)), compute(path, *a, **k))[1])
    status_cache.warm([(ws.path, ws.base_branch) for ws, _ in known.pending], now=now)
    assert counted == [new.path]
    again = view.KnownGit(db, now=now)
    view.snapshot(db, str(repo), panes={}, read_screens=False, known_git=again)
    assert again.pending == []
