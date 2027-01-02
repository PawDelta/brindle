"""The goal route binds external PRs for the real sidebar."""

import json
from concurrent.futures import Future
from pathlib import Path
from types import SimpleNamespace

import pytest
from starlette.requests import Request

from brindle import autopilot, bus, git, spawn, status_cache, workspaces
from brindle.daemon import routes_actions, routes_read, session_review as review
from brindle.db import Agent, DB, Workspace
from brindle.service.inbox import _opened_pr


@pytest.fixture
def tracking(db, tmp_path, monkeypatch, real_github_lookups):
    # The repo is a folder of its own: tmp_path also holds BRINDLE_HOME, whose live database
    # (its -wal changes with every write) must never be committed by a test's `git add .`.
    repo = tmp_path / "repo"
    repo.mkdir()
    ws = Workspace("home", str(repo), "session", "worktree", "session", "main",
                   str(repo), None, "session", 0)
    db.add_workspace(ws)
    db.add_agent(Agent("root", ws.id, "supervisor", "claude", None, "interactive", "idle", "", None, 0))
    db.add_autopilot("root")
    monkeypatch.setattr(autopilot, "goal_activity", lambda *args, **kwargs: {})
    monkeypatch.setattr(workspaces, "refresh_branch", lambda db, ws: ws)
    monkeypatch.setattr(status_cache, "read_head", lambda path: "session-head")
    monkeypatch.setattr(review.session_sync, "drifting", lambda *args: False)
    for name in ("_pr_cache", "_pr_flights", "_head_cache", "_head_roots"):
        monkeypatch.setattr(review, name, {})
    for name in ("_pr_closed", "_pr_changed", "_head_flights", "_head_changed"):
        monkeypatch.setattr(review, name, set())

    def submit(fn, *args):
        future = Future()
        future.set_result(fn(*args))
        return future

    monkeypatch.setattr(review._pr_pool, "submit", submit)
    monkeypatch.setattr(workspaces.shutil, "which", lambda name: "/bin/gh")
    request = Request({"type": "http", "query_string": f"repo={ws.repo_root}&root=root".encode()})
    return ws, lambda: routes_read.goal.__wrapped__(db, request)


def test_sweep_finds_external_pr_when_session_becomes_ready(db, tracking, monkeypatch):
    ws, _ = tracking
    candidate = {"url": "https://github.com/o/r/pull/456"}
    watch = review.ReadinessWatch()
    monkeypatch.setattr(spawn, "room", lambda: 1)
    monkeypatch.setattr(review, "head_has_session_work", lambda *_: True)
    monkeypatch.setattr(review, "reasons", lambda *_, **__: [])
    monkeypatch.setattr(workspaces, "open_pull_requests_at_head", lambda *_: [candidate])
    monkeypatch.setattr(workspaces, "pull_request_checks", lambda *_: {"state": "OPEN"})
    monkeypatch.setattr(routes_actions, "prepare_pr", lambda *_: None)
    refreshed = []
    refresh = review.refresh_pr_states
    monkeypatch.setattr(review, "refresh_pr_states", lambda db: (refreshed.append(True), refresh(db)))

    watch.sweep(db, sync_pending=False)
    db.update_autopilot("root", state="done")
    assert watch.sweep(db, sync_pending=False) == ["root"]
    assert not refreshed
    assert review._head_cache[("session-head", ws.path)][1] == [candidate]
    assert not bus.tail(db, kinds=("session.pr_ready",))
    watch.sweep(db, sync_pending=False)
    assert refreshed
    assert bus.tail(db, kinds=("session.pr_opened",))


def test_goal_tracks_exact_head_pr_alongside_other_candidates(db, tracking, monkeypatch):
    ws, goal = tracking
    git.run(["init", "-b", "main"], ws.path)
    git.run(["config", "user.name", "Test"], ws.path)
    git.run(["config", "user.email", "test@example.com"], ws.path)
    file = Path(ws.path) / "file"
    binary = Path(ws.path) / "binary"
    repeated = Path(ws.path) / "settings.py"
    block = "    a = 1\n    b = 2\n    c = 3\n    enabled = False\n    d = 4\n    e = 5\n    return enabled\n"
    repeated.write_text(f"def production():\n{block}\n\ndef development():\n{block}")
    binary.write_bytes(b"\x00base")
    lines = [f"line {i}\n" for i in range(40)]
    file.write_text("".join(lines))
    git.run(["add", "."], ws.path)
    git.run(["commit", "-m", "base"], ws.path)
    git.run(["checkout", "-b", "session"], ws.path)
    lines[25] = "session work\n"
    file.write_text("".join(lines))
    file.chmod(0o755)
    git.run(["update-index", "--chmod=+x", "file"], ws.path)   # Windows records no mode from chmod
    binary.write_bytes(b"\x00session")
    repeated.write_text(repeated.read_text().replace("enabled = False", "enabled = True", 1))
    git.run(["commit", "-am", "session work"], ws.path)
    session_head = git.head(ws.path)
    git.run(["checkout", "main"], ws.path)
    lines[25] = "line 25\n"
    lines[2] = "independent main work\n"
    file.write_text("".join(lines))
    git.run(["commit", "-am", "newer main"], ws.path)
    base = git.head(ws.path)
    git.run(["checkout", "-b", "fresh-from-main"], ws.path)
    git.run(["cherry-pick", session_head], ws.path)
    copied_head = git.head(ws.path)
    monkeypatch.setattr(status_cache, "read_head", lambda path: session_head)
    pr = {"number": 458, "url": "https://github.com/o/r/pull/458", "headRefName": "fresh-from-main",
          "headRefOid": copied_head, "baseRefOid": base}
    unrelated = {**pr, "number": 999, "url": "https://github.com/o/r/pull/999", "headRefOid": base}
    candidates = [unrelated, pr]
    exact = {"number": 456, "url": "https://github.com/o/r/pull/456", "headRefName": "session",
             "headRefOid": session_head}
    tracked = {**pr, "headRefName": "other", "headRefOid": session_head}
    db.conn.execute("INSERT INTO session_prs (root_id, branch, url, pushed_sha, opened_at)"
                    " VALUES ('other', 'other', ?, ?, 1)", (tracked["url"], session_head))
    search_results = [unrelated, tracked] + [unrelated] * 28 + [exact]
    real_read = spawn.read
    footer_owners = []

    def footer(candidate, sha, path):
        reader = DB.reader(db.path)
        try:
            row = reader.conn.execute("SELECT root_id FROM session_prs WHERE url = ?", (candidate["url"],)).fetchone()
            footer_owners.append(row["root_id"] if row else None)
        finally:
            reader.done()

    def read(args, **kwargs):
        if args[0] != "gh":
            return real_read(args, **kwargs)
        if args[:3] == ["gh", "pr", "view"]:
            payload = {"state": "OPEN", "mergeable": "MERGEABLE",
                       "statusCheckRollup": [{"conclusion": "SUCCESS"}]}
        else:
            limit = int(args[args.index("--limit") + 1]) if "--limit" in args else 30
            payload = (search_results if "--search" in args else candidates)[:limit]
        return SimpleNamespace(returncode=0, stdout=json.dumps(payload))

    monkeypatch.setattr(spawn, "read", read)
    monkeypatch.setattr(workspaces, "ensure_pr_footer", footer)
    assert review._pr_open_state(db, "root") is True
    with monkeypatch.context() as inbox_git:
        inbox_git.setattr(git, "head", lambda path: session_head)
        assert _opened_pr(db, "root", ws.branch, ws.path, ws.base_branch)[1]["url"] == exact["url"]
    assert footer_owners == []
    dto = goal()
    assert dto["pr_url"] == exact["url"]
    assert (dto["pr_state"]["number"], dto["pr_state"]["state"], dto["pr_state"]["done"],
            dto["pr_state"]["total"]) == (456, "ready", 1, 1)
    assert db.conn.execute("SELECT head_ref FROM session_pr_heads").fetchone()[0] == "session"
    assert db.conn.execute("SELECT pushed_sha FROM session_prs WHERE root_id = 'root'").fetchone()[0] == session_head
    assert footer_owners == ["root"]
    search_results.clear()
    # Newer main changed the same file, so the raw diff's blob IDs differ.
    # A match beyond gh's first page is found, but another equivalent PR
    # beyond that page prevents adopting a match on the first page.
    candidates[:] = [unrelated] * 30 + [pr]
    assert workspaces.open_pull_request_for_commit(session_head, ws.path)["url"] == pr["url"]
    candidates[:] = [pr] + [unrelated] * 30 + [{**pr, "url": "https://github.com/o/r/pull/459"}]
    assert workspaces.open_pull_request_for_commit(session_head, ws.path) == {}
    candidates[:] = [pr, {**pr, "headRefOid": "unavailable-object"}]
    assert workspaces.open_pull_request_for_commit(session_head, ws.path) is None
    candidates[:] = [unrelated]
    assert workspaces.open_pull_request_for_commit(session_head, ws.path) == {}
    # Same text edits must not conceal different binary data or file modes.
    binary.write_bytes(b"\x00different")
    git.run(["commit", "-am", "different binary"], ws.path)
    candidates[:] = [{**pr, "headRefOid": git.head(ws.path)}]
    assert workspaces.open_pull_request_for_commit(session_head, ws.path) == {}

    # Identical edits in distinct repeated blocks are different work, even
    # when every line of the three-line diff context is identical.
    git.run(["checkout", "-b", "different-block", copied_head], ws.path)
    repeated.write_text(f"def production():\n{block}\n\ndef development():\n{block.replace('enabled = False', 'enabled = True')}")
    git.run(["commit", "-am", "change development instead of production"], ws.path)
    candidates[:] = [{**pr, "headRefOid": git.head(ws.path)}]
    assert workspaces.open_pull_request_for_commit(session_head, ws.path) == {}
    git.run(["checkout", "--detach", copied_head], ws.path)
    binary.write_bytes(b"\x00session")
    file.chmod(0o644)
    git.run(["update-index", "--chmod=-x", "file"], ws.path)
    git.run(["commit", "-am", "different mode"], ws.path)
    candidates[:] = [{**pr, "headRefOid": git.head(ws.path)}]
    assert workspaces.open_pull_request_for_commit(session_head, ws.path) == {}
    file.chmod(0o755)
    git.run(["update-index", "--chmod=+x", "file"], ws.path)
    file.write_text(file.read_text().replace("session work", "    session work"))
    git.run(["commit", "-am", "different indentation"], ws.path)
    candidates[:] = [{**pr, "headRefOid": git.head(ws.path)}]
    assert workspaces.open_pull_request_for_commit(session_head, ws.path) == {}

    # If a candidate's newer base shifts these locations, do not establish
    # uniqueness by ignoring that candidate, even beside a known match.
    git.run(["checkout", "-b", "shifted-main", base], ws.path)
    file.write_text("inserted on main\n" + file.read_text())
    git.run(["commit", "-am", "shift main locations"], ws.path)
    shifted_base = git.head(ws.path)
    git.run(["cherry-pick", session_head], ws.path)
    candidates[:] = [pr, {**pr, "baseRefOid": shifted_base, "headRefOid": git.head(ws.path)}]
    assert workspaces.open_pull_request_for_commit(session_head, ws.path) is None


def test_pull_request_no_match_reuses_immutable_patches(tmp_path, monkeypatch, real_github_lookups):
    monkeypatch.setattr(workspaces.shutil, "which", lambda name: "/bin/gh")
    monkeypatch.setattr(workspaces, "_pr_patches", {}, raising=False)
    monkeypatch.setattr(workspaces, "_pr_no_matches", {}, raising=False)
    candidates = [{"number": 1, "baseRefOid": "base", "headRefOid": "other"}]
    diffs = []
    patches = []
    real_patch = workspaces._pr_patch

    def patch(base, head, cwd):
        patches.append((base, head))
        return real_patch(base, head, cwd)

    def read(args, **kwargs):
        return SimpleNamespace(returncode=0, stdout=json.dumps([] if "--search" in args else candidates))

    def run(args, cwd):
        diffs.append(args[-1])
        return SimpleNamespace(stdout=f"diff --git a/file b/file\n+{args[-1]}\n")

    monkeypatch.setattr(spawn, "read", read)
    monkeypatch.setattr(workspaces, "_pr_patch", patch)
    monkeypatch.setattr(git, "run", run)
    monkeypatch.setattr(git, "out", lambda args, cwd: "base")
    assert workspaces.open_pull_request_for_commit("session", str(tmp_path)) == {}
    assert len(diffs) == 2
    diffs.clear()
    patches.clear()
    assert workspaces.open_pull_request_for_commit("session", str(tmp_path)) == {}
    assert diffs == []
    assert patches == []

    # A changed candidate set must be checked, reusing the session's patch.
    candidates.append({"number": 2, "baseRefOid": "base", "headRefOid": "session"})
    assert workspaces.open_pull_request_for_commit("session", str(tmp_path))["number"] == 2
    assert patches
    assert diffs == []


def test_closed_pr_is_not_readopted_from_cached_head(db, tracking, monkeypatch):
    ws, goal = tracking
    url = "https://github.com/o/r/pull/457"
    db.conn.execute("INSERT INTO session_prs (root_id, branch, url, pushed_sha, opened_at)"
                    " VALUES ('root', 'session', ?, 'session-head', 1)", (url,))
    review.note_head_pr("session-head", ws.path, {"url": url, "headRefName": "old"})
    monkeypatch.setattr(workspaces, "pull_request_checks", lambda *args: {"state": "CLOSED"})
    clock = [1.0]
    monkeypatch.setattr(review.time, "monotonic", lambda: clock[0])

    def closing_during_lookup(*args):
        clock[0] = 2.0
        review.refresh_pr_states(db)
        return [{"url": url, "headRefName": "old"}]

    monkeypatch.setattr(workspaces, "open_pull_requests_at_head", closing_during_lookup)
    review._read_head_pr(("session-head", ws.path))
    assert goal()["pr_url"] is None
    # A lookup already in flight at retirement can still finish with the old PR.
    review.note_head_pr("session-head", ws.path, {"url": url, "headRefName": "old"})
    assert goal()["pr_url"] is None
    assert db.conn.execute("SELECT url FROM session_prs").fetchone()[0] is None
    # A later, fresh GitHub lookup can confirm the person reopened that PR.
    clock[0] = 3.0
    monkeypatch.setattr(workspaces, "open_pull_requests_at_head", lambda *args: [{"url": url}])
    monkeypatch.setattr(workspaces, "ensure_pr_footer", lambda *args: None)
    monkeypatch.setattr(workspaces, "pull_request_checks", lambda *args: {"state": "OPEN"})
    review._read_head_pr(("session-head", ws.path))
    assert goal()["pr_url"] == url
    assert goal()["pr_state"]["number"] == 457


@pytest.mark.variant("regression: a fresh session whose HEAD is main's tip adopted an unrelated PR built on main (#624)")
def test_session_without_commits_adopts_no_pr_built_on_its_base(db, tracking, monkeypatch):
    ws, goal = tracking
    git.run(["init", "-b", "main"], ws.path)
    git.run(["config", "user.name", "Test"], ws.path)
    git.run(["config", "user.email", "test@example.com"], ws.path)
    (Path(ws.path) / "file").write_text("base\n")
    git.run(["add", "."], ws.path)
    git.run(["commit", "-m", "base"], ws.path)
    git.run(["checkout", "-b", "session"], ws.path)
    head = git.head(ws.path)
    monkeypatch.setattr(status_cache, "read_head", lambda path: head)
    # GitHub's commit search finds any open PR whose branch contains main's tip.
    monkeypatch.setattr(workspaces, "open_pull_requests_at_head",
                        lambda *args: [{"url": "https://github.com/o/r/pull/624", "headRefName": "unrelated"}])
    goal()
    goal()
    assert goal()["pr_url"] is None
    assert db.conn.execute("SELECT COUNT(*) FROM session_prs").fetchone()[0] == 0


@pytest.mark.parametrize("other_owner", [
    pytest.param(False, id="contains-head", marks=pytest.mark.variant("Commit search returned a later PR head")),
    pytest.param(True, id="tracked-by-other-session",
                 marks=pytest.mark.variant("a PR whose head is this session's HEAD but which another session tracks")),
])
def test_session_does_not_adopt_another_pr(db, tracking, monkeypatch, other_owner):
    ws, goal = tracking
    head = "session-head"
    url = "https://github.com/o/r/pull/625"
    pr = {"number": 625, "url": url, "headRefName": "other", "headRefOid": head if other_owner else "later-commit"}
    if other_owner:
        db.conn.execute("INSERT INTO session_prs (root_id, branch, url, pushed_sha, opened_at)"
                        " VALUES ('other', 'other', ?, ?, 1)", (url, head))
    footer_edits = []
    monkeypatch.setattr(workspaces, "ensure_pr_footer", lambda candidate, *args: footer_edits.append(candidate["url"]))
    monkeypatch.setattr(git, "head", lambda path: head)
    monkeypatch.setattr(git, "is_ancestor", lambda *args: False)
    monkeypatch.setattr(spawn, "read", lambda *args, **kwargs: SimpleNamespace(returncode=0, stdout=json.dumps([pr])))
    goal()  # Starts the shared HEAD lookup.
    assert goal()["pr_url"] is None
    assert db.conn.execute("SELECT url FROM session_prs WHERE root_id = 'root'").fetchone() is None
    assert review._pr_open_state(db, "root") is False
    assert _opened_pr(db, "root", ws.branch, ws.path, ws.base_branch) == (head, None)
    assert footer_edits == []
