import asyncio
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

import brindle
from brindle import cli
from brindle import agents, bus, disk, gates, git, mcp_server, providers, services, workspaces
from brindle.config import load_repo_config
from brindle.db import Task, Workspace

from conftest import sh
from portable import py
from git_snapshots import fast_host_tools, repo, workspaces_once  # noqa: F401  (fixtures)
from test_merge_order import add


def write_config(repo, **cfg):
    (repo / ".brindle").mkdir(exist_ok=True)
    (repo / ".brindle" / "config.json").write_text(json.dumps(cfg))


@pytest.fixture
def feature(db, repo, tmp_path, tmp_path_factory):
    """``workspaces.create(db, repo, "feature")``, built once and copied."""
    return workspaces_once("workspaces:feature", db, tmp_path, tmp_path_factory,
                           lambda: (workspaces.create(db, str(repo), "feature").workspace,))[0]


def test_current_finds_a_workspace_stored_in_windows_spelling(db, monkeypatch):
    """On Windows git answers C:/... while the row was stored as C:\\..., and
    the drive letter's case varies, or a \\\\?\\ prefix is put before it:
    one folder all the same. A row written
    before in git's own spelling (C:/...) is still found, unrewritten."""
    stored = "C:\\Users\\me\\proj"
    db.add_workspace(Workspace("proj/root", stored, "root", "main", "main", None, stored, None, "b_proj", 1.0))
    legacy = "c:/Users/me/Other"
    db.add_workspace(Workspace("other/root", legacy, "root", "main", "main", None, legacy, None, "b_other", 2.0))
    monkeypatch.setattr(sys, "platform", "win32")
    found = []
    for answer in ("C:/Users/me/proj", "c:\\Users\\me\\proj", "C:\\Users\\me\\other", "\\\\?\\C:\\Users\\me\\proj"):
        monkeypatch.setattr(git, "out", lambda args, cwd=None, answer=answer: answer)
        found.append(getattr(workspaces.current(db, "anywhere"), "id", None))
    assert found == ["proj/root", "proj/root", "other/root", "proj/root"]
    # A lookup by repo in git's spelling finds the row, and the repo keeps its
    # id prefix instead of taking a second one.
    assert [w.id for w in db.find_workspaces("c:/Users/me/proj")] == ["proj/root"]
    assert workspaces._db_slug(db, "C:/Users/me/other") == "other"


def _reader(why):
    """Each reader's fix is its own SQL text (or key compare), which line
    coverage can't tell apart: every row failed on the unfixed code."""
    return pytest.mark.variant(f"{why}: its own folder compare, not reached by the other rows")


@pytest.mark.parametrize("found", [
    pytest.param(lambda db, repo: [t.id for t in db.list_tasks(repo)] == ["t1"],
                 marks=_reader("list_tasks")),
    pytest.param(lambda db, repo: [h.kind for h in db.list_history(repo)] == ["worker_result"],
                 marks=_reader("list_history")),
    pytest.param(lambda db, repo: [h.kind for h in db.history_after(repo, "worker_result", 0)] == ["worker_result"],
                 marks=_reader("history_after")),
    pytest.param(lambda db, repo: db.branch_worker_profile(repo, "feat", 10**9) == "builder",
                 marks=_reader("branch_worker_profile")),
    lambda db, repo: db.history_tokens(repo, ["w1"]) == {"w1": ["{}"]},
    pytest.param(lambda db, repo: db.prune_history(repo, 0) == 1, marks=_reader("prune_history")),
    pytest.param(lambda db, repo: getattr(db.goal_archive_for(repo, "feat"), "root_id", None) == "gone",
                 marks=_reader("goal_archive_for")),
    pytest.param(lambda db, repo: [e["kind"] for e in bus.tail(db, repo_root=repo)] == ["task.queued"],
                 marks=_reader("bus.tail")),
    pytest.param(lambda db, repo: len(disk._repos(db, repo)) == 1,
                 marks=_reader("disk._repos dedupes by key")),
])
def test_rows_stored_in_gits_spelling_are_found_on_windows(db, monkeypatch, found):
    """Rows written before folders were kept in one spelling (git's c:/...)
    are still found by a lookup in brindle's (C:\\...), and name one repo."""
    monkeypatch.setattr(disk.os.path, "isdir", lambda path: True)
    gits = "c:/Users/me/proj"
    db.add_task(Task("t1", gits, None, None, "ws", "builder", "brief", "assign", 1,
                     None, None, None, None, "pending", 1.0))
    db.add_history(gits, "worker_result", agent_id="w1", branch="feat", profile="builder", tokens="{}")
    db.conn.execute("INSERT INTO goal_archives (root_id, repo_root, branch, archived_at, goal)"
                    " VALUES ('gone', ?, 'feat', 1.0, '{}')", (gits,))
    bus.publish(db, "task.queued", repo_root=gits, task_id="t1")
    monkeypatch.setattr(sys, "platform", "win32")
    assert found(db, "C:\\Users\\me\\proj")


def test_failed_setup_keeps_workspace(db, repo):
    write_config(repo, setup=["echo before", "false", "echo never"])
    created = workspaces.create(db, str(repo), "broken")
    assert created.setup and not created.setup.ok
    assert "never" not in created.setup.log
    assert db.get_workspace(created.workspace.id)


@pytest.mark.parametrize("configured", [
    pytest.param(None, marks=pytest.mark.variant("A worktree inside the repo must stay ignored and trusted without trusting the main checkout")),
    "../elsewhere",
])
def test_new_worktrees_go_under_the_repo_and_stay_out_of_git_status(db, repo, configured):
    if configured:
        write_config(repo, worktree_root=configured)
    ws = workspaces.create(db, str(repo), "feat/x").workspace
    root = configured or ".brindle/worktrees"
    assert os.path.realpath(ws.path) == os.path.realpath(repo / root / "feat" / "x")
    assert "feat" not in sh("git status --porcelain --untracked-files=all", repo)
    # Still one of brindle's own worktrees (trusted), unlike the main checkout.
    assert providers._in_worktree(ws.path) and not providers._in_worktree(str(repo / "app.py"))


@pytest.mark.variant("the commit-msg hook is a shell script, invisible to Python coverage: this is the only test that runs it on a real commit")
def test_worker_commit_strips_model_attribution_and_keeps_human_coauthor(db, repo):
    ws = workspaces.create(db, str(repo), "attribution").workspace
    Path(ws.path, "worker.txt").write_text("worker\n")
    sh("git add worker.txt", ws.path)
    message = """Worker change

Co-Authored-By: Jane Example <jane@example.com>
Co-Authored-By: Claude <noreply@anthropic.com>
Generated with Claude Code
🤖 Generated with OpenAI
"""
    message_path = Path(ws.path, "message.txt")
    message_path.write_text(message, encoding="utf-8")
    sh(f"git commit -F {message_path}", ws.path)
    committed = sh("git log -1 --format=%B", ws.path)
    assert "Jane Example <jane@example.com>" in committed
    assert "noreply@anthropic.com" not in committed
    assert "Generated with Claude Code" not in committed
    assert "🤖 Generated with OpenAI" not in committed


def test_brindle_merge_filters_message_and_forwards_repository_hooks(repo):
    hooks = Path(sh("git rev-parse --git-path hooks", repo).strip())
    if not hooks.is_absolute():
        hooks = repo / hooks
    hooks.mkdir(parents=True, exist_ok=True)
    (hooks / "prepare-commit-msg").write_text(
        '#!/bin/sh\nprintf "\\nCo-Authored-By: Bot <noreply@openai.com>\\nGenerated with Claude Code\\n" >> "$1"\n'
    )
    (hooks / "commit-msg").write_text('#!/bin/sh\necho commit-msg >> hook-runs\n')
    (hooks / "pre-commit").write_text('#!/bin/sh\necho pre-commit >> hook-runs\n')
    for name in ("prepare-commit-msg", "commit-msg", "pre-commit"):
        (hooks / name).chmod(0o755)
    sh("git checkout -qb merge-source && git commit -q --allow-empty -m source && git checkout -q main", repo)

    git.merge_into(str(repo), str(repo), "merge-source", squash=False)

    message = sh("git log -1 --format=%B", repo)
    assert "noreply@openai.com" not in message
    assert "Generated with Claude Code" not in message
    assert set(Path(repo, "hook-runs").read_text().splitlines()) == {"commit-msg", "pre-commit"}


def test_session_config_setup_comes_from_base_branch(db, repo, monkeypatch):
    # The main checkout sits on another branch whose committed config differs
    # from the base the workspace is cut from: the base's config wins, for
    # setup and its services' env, check scoping and the review's checks.
    monkeypatch.setattr(services, "entitled", lambda: True)
    monkeypatch.setattr(services, "docker_path", lambda: None)
    # setup reads the service's env as cmd.exe and /bin/sh both can (cmd.exe leaves $DB_URL as text)
    write_config(repo, setup=[py("import os; open('marker','w').write('main:' + os.environ['DB_URL'])")],
                 checks=["pytest -q"], scoped_checks="off",
                 services=[{"name": "db", "image": "img", "port": 5432, "env": {"DB_URL": "db:{port}"}}])
    sh("git add -A && git commit -qm config && git checkout -qb import/app", repo)
    write_config(repo, setup=["echo app > marker"], checks=[], scoped_checks="infer")
    sh("git add -A && git commit -qm app-config", repo)
    ws = workspaces.create(db, str(repo), "w", base="main").workspace
    assert open(os.path.join(ws.path, "marker")).read().strip() == f"main:db:{ws.port_base + 1}"
    assert gates._scoped(ws, "pytest -q", ("main", [])) == "pytest -q"
    reviewed = []
    monkeypatch.setattr(agents, "start_review", lambda db_, caller, ws_, profile, focus, cfg: reviewed.append(cfg.checks))
    monkeypatch.chdir(repo)
    asyncio.run(mcp_server.request_review(ws.id))
    assert reviewed == [["pytest -q"]]
    # A session's own workspace reads its own branch; its worker reads the session branch as its base.
    sess = workspaces.create(db, str(repo), "brindle/session-2", base="main", apply_prefix=False).workspace
    sess_setup, sess_check = (py(f"import os; open('{name}','w').write(os.environ['SESS_URL'])")
                              for name in ("marker", "seen"))
    write_config(Path(sess.path), setup=[sess_setup], checks=[sess_check],
                 scoped_checks="off", services=[{"name": "db", "image": "img", "port": 5432, "env": {"SESS_URL": "s:{port}"}}])
    sh("git add -A && git commit -qm sess-config", sess.path)
    add(db, sess, "boss", "interactive", profile="supervisor")
    worker = workspaces.create(db, str(repo), "w2", base=sess.branch).workspace
    assert workspaces.config_for(db, sess).checks == [sess_check]   # not main's ["pytest -q"]
    assert workspaces.config_for(db, worker).checks == [sess_check]   # its base is the session branch
    cfg = workspaces.config_for(db, sess)
    want = f"s:{sess.port_base + 1}"
    reviewed.clear()
    asyncio.run(mcp_server.request_review(sess.id))
    assert reviewed == [[sess_check]]
    # Check execution, `brindle setup` and `brindle services` all see the session branch's service env.
    gates.check_summary(db, sess, cfg)
    assert open(os.path.join(sess.path, "seen")).read().strip() == want
    assert CliRunner().invoke(cli.app, ["setup", sess.id]).exit_code == 0
    assert open(os.path.join(sess.path, "marker")).read().strip() == want
    assert CliRunner().invoke(cli.app, ["services", "ls", sess.id]).exit_code == 0
    # A base without the file committed falls back to the working tree.
    sh("git checkout -q --orphan bare && git rm -rqf --cached .brindle", repo)
    sh("git commit -qm bare --allow-empty", repo)
    assert load_repo_config(repo, branch="bare").scoped_checks == "infer"


@pytest.mark.variant("real incident: no-commit stress workers' branches were kept as 'not fully merged' after removal")
def test_remove_deletes_branch_merged_into_non_main_base(db, repo):
    # A session branch with its own commit, not in the checkout's HEAD (main); the
    # worker branch is cut from it and has no commits of its own.
    sh("git checkout -q -b session && git commit -q --allow-empty -m session && git checkout -q main", repo)
    ws = workspaces.create(db, str(repo), "worker", base="session").workspace
    removed = workspaces.remove(db, ws, delete_branch=True)
    assert removed.branch_deleted
    assert not git.branch_exists(str(repo), "worker")


@pytest.fixture
def ref_store(monkeypatch):
    """A fake branch store behind the git calls _drop_if_merged makes: ``refs``
    maps branch -> tip, ``ancestors`` holds (older, newer) pairs that are merged."""
    refs, ancestors = {"worker": "A"}, set()
    monkeypatch.setattr(disk, "tip", lambda root, branch: refs.get(branch))
    monkeypatch.setattr(git, "is_ancestor", lambda root, older, newer: (older, newer) in ancestors)

    def drop(root, branch, sha):
        if refs.get(branch) != sha:
            raise git.GitError(f"{branch} moved")
        del refs[branch]
    monkeypatch.setattr(disk, "drop_branch", drop)
    return refs, ancestors


def test_drop_keeps_branch_that_moved_after_it_was_judged(ref_store, monkeypatch):
    refs, ancestors = ref_store
    ancestors.add(("A", "session"))
    real_is_ancestor = git.is_ancestor

    def judged_then_moved(root, older, newer):
        merged = real_is_ancestor(root, older, newer)
        refs["worker"] = "B"   # the branch moves on before deletion
        return merged
    monkeypatch.setattr(git, "is_ancestor", judged_then_moved)
    ws = SimpleNamespace(repo_root="/r", branch="worker", base_branch="session")
    deleted, _ = workspaces._drop_if_merged(ws, force=False)
    assert not deleted
    assert refs == {"worker": "B"}


def test_remove_refuses_dirty_and_keeps_branch(db, repo, feature):
    ws = feature
    open(os.path.join(ws.path, "wip.txt"), "w").write("wip")
    with pytest.raises(workspaces.WorkspaceError, match="uncommitted"):
        workspaces.remove(db, ws)
    git.commit_all(ws.path, "wip")

    removed = workspaces.remove(db, ws, delete_branch=True)
    # Unmerged: safe delete refuses, branch survives.
    assert not removed.branch_deleted
    assert git.branch_exists(str(repo), "feature")
    assert not os.path.exists(ws.path)
    assert db.get_workspace(ws.id) is None
    assert [(e["kind"], e["workspace_id"], e["repo_root"])
            for e in bus.tail(db, kinds=("workspace.created", "workspace.removed"))] == [
        ("workspace.created", ws.id, ws.repo_root), ("workspace.removed", ws.id, ws.repo_root)]

    # Merged, plainly or by squash: the branch goes with its workspace, its tip archived.
    plain = workspaces.create(db, str(repo), "plain").workspace
    squashed = workspaces.create(db, str(repo), "squashed").workspace
    for merged in (plain, squashed):
        Path(merged.path, f"{merged.name}.txt").write_text("work\n")
        sh(f"git add -A && git commit -qm {merged.name} && git commit -q --allow-empty -m more", merged.path)
    sh(f"git merge -q --no-ff {plain.branch}", repo)
    sh(f"git merge -q --squash {squashed.branch} && git commit -qm 'Squash merge'", repo)
    tip = sh(f"git rev-parse {squashed.branch}", repo).strip()
    for merged in (plain, squashed):
        assert workspaces.remove(db, merged).branch_deleted
    assert sh("git branch --list plain squashed", repo).strip() == ""
    assert sh(f"git rev-parse {disk.ARCHIVE_REF}squashed", repo).strip() == tip
    assert sh(f"git rev-parse {disk.ARCHIVE_REF}plain", repo).strip()


@pytest.mark.variant("input from real use: supervisors pass a worker's agent id, not a workspace name; the only test of that lookup")
def test_remove_workspace_accepts_an_agent_id(db, feature, monkeypatch):
    ws = feature
    add(db, ws, "worker", "assign", result="finished")
    monkeypatch.setattr(mcp_server, "_caller", lambda db: (None, ws))
    mcp_server.remove_workspace("worker", delete_branch=False)
    assert db.get_workspace(ws.id) is None
    assert db.get_agent("worker") is None
    assert not os.path.exists(ws.path)


@pytest.mark.variant("incident: 8 merged workspaces kept their rows after a reviewer's "
                     "`uv run` from the worktree")
def test_remove_forgets_the_row_when_brindle_ran_from_the_removed_worktree(db, feature, monkeypatch):
    # A reviewer ran brindle from the worktree under review (`uv run` there):
    # removing it took brindle's source with it, so a module not loaded yet
    # failed to import afterwards, leaving the row and its agents behind.
    ws = feature
    add(db, ws, "rev0", "review", "reviewer")
    real = git.remove_worktree

    def remove_with_the_source(*a, **k):
        real(*a, **k)
        monkeypatch.delattr(brindle, "rewind", raising=False)
        monkeypatch.setitem(sys.modules, "brindle.rewind", None)

    monkeypatch.setattr(git, "remove_worktree", remove_with_the_source)
    workspaces.remove(db, ws)
    assert db.get_workspace(ws.id) is None
    assert db.get_agent("rev0") is None



def _fake_pr_forge(monkeypatch):
    opened = {}
    real_action = workspaces.spawn.action

    def create(args, cwd, **kwargs):
        if args[0] != "gh":
            return real_action(args, cwd=cwd, **kwargs)
        for field in ("title", "body"):
            option = f"--{field}"
            opened[field] = args[args.index(option) + 1] if option in args else ""
        return SimpleNamespace(returncode=0, stdout="https://gh.test/pr/1\n")

    monkeypatch.setattr(workspaces.git, "push", lambda *a, **k: None)
    monkeypatch.setattr(workspaces.shutil, "which", lambda name: "/usr/bin/gh")
    monkeypatch.setattr(workspaces.spawn, "action", create)
    return opened


def _sent_body(ws, monkeypatch, body):
    opened = _fake_pr_forge(monkeypatch)
    workspaces.open_pull_request(ws, title="t", body=body)
    return opened["body"]


@pytest.fixture
def session_workspace(db, repo, tmp_path, tmp_path_factory):
    return workspaces_once("workspaces:session_pr", db, tmp_path, tmp_path_factory,
                           lambda: (workspaces.create(db, str(repo), "brindle/session-48").workspace,))[0]


def test_session_pr_cli_uses_goal_title(db, session_workspace, monkeypatch):
    ws = session_workspace
    add(db, ws, "supervisor", "interactive", "supervisor")
    db.add_autopilot("supervisor")
    db.update_autopilot("supervisor", goal="Improve session PRs\nInclude only the remaining work")
    Path(ws.path, "feature.txt").write_text("work\n")
    sh("git add feature.txt && git commit -qm work", ws.path)
    opened = _fake_pr_forge(monkeypatch)
    monkeypatch.setattr(cli, "_offer_delete_on_merge", lambda repo_root: None)

    cli.pr(ws.id, title=None, draft=False)

    assert opened["title"] == "Improve session PRs"


def test_session_pr_body_omits_squashed_work_and_merges(repo, session_workspace, monkeypatch):
    ws = session_workspace
    path = Path(ws.path)
    (path / "shipped.txt").write_text("first\n")
    sh("git add shipped.txt && git commit -qm 'Start shipped work'", path)
    (path / "shipped.txt").write_text("first\nsecond\n")
    sh("git commit -qam 'Finish shipped work'", path)
    (repo / "main-only.txt").write_text("unrelated work\n")
    sh("git add main-only.txt && git commit -qm 'Advance main'", repo)
    sh(f"git merge --squash {ws.branch} && git commit -qm 'Land earlier PR' && git push -q", repo)
    (path / "new.txt").write_text("remaining\n")
    sh("git add new.txt && git commit -qm 'Add remaining work'", path)
    sh("git merge --no-ff -m 'Sync main' origin/main", path)
    opened = _fake_pr_forge(monkeypatch)

    workspaces.open_pull_request(ws)

    subjects = [line for line in opened["body"].splitlines() if line.startswith("- ")]
    assert subjects == ["- Add remaining work"]


@pytest.mark.parametrize("body", [
    pytest.param("Fixes a bug.", marks=pytest.mark.variant("the plain body gets the footer appended")),
    pytest.param("Fixes a bug.\n\nBuilt with [brindle](https://getbrindle.io/)",
                 marks=pytest.mark.variant("an old-style footer already in the body")),
    pytest.param("Fixes a bug.\n\n" + workspaces.PR_LOGO + " " + workspaces.PR_FOOTER + " · 1 worker",
                 marks=pytest.mark.variant("a new-style footer with counts already in the body")),
    pytest.param("Fixes a bug.\n\n" + workspaces.PR_LOGO.replace('width="18" height="13"', 'height="20"')
                 + " " + workspaces.PR_FOOTER + " · 1 worker",
                 marks=pytest.mark.variant("the earlier 20px-high logo is resized, not doubled")),
    pytest.param("Built with [brindle](https://getbrindle.io/)\n\nTesting: ran it.",
                 marks=pytest.mark.variant("a non-final bare mention still gets the full footer")),
    pytest.param("", marks=pytest.mark.variant("an empty body becomes just the footer")),
])
def test_pr_body_ends_with_the_footer_exactly_once(feature, monkeypatch, body):
    Path(feature.path, "feature.txt").write_text("work\n")
    sh("git add feature.txt && git commit -qm feature", feature.path)
    sent = _sent_body(feature, monkeypatch, body)
    assert workspaces._has_full_footer(sent)
    assert sent.count(workspaces.PR_LOGO) == 1   # a bare text footer is upgraded to the full one
    if "·" not in body:
        assert sent.endswith(workspaces.PR_FOOTER)


def test_pr_footer_counts_come_from_the_db_and_skip_unknown_parts(db, repo, feature, monkeypatch):
    write_config(repo, checks=["a", "b"])
    Path(feature.path, "feature.txt").write_text("work\n")
    sh("git add feature.txt && git commit -qm feature", feature.path)
    bare = _sent_body(feature, monkeypatch, "x")
    assert bare.endswith(workspaces.PR_FOOTER)   # nothing recorded: nothing claimed
    add(db, feature, "sup", "interactive", "supervisor")
    worker_branches = ("w1", "w2", "gone1", "gone2")
    for branch in worker_branches:
        sh(f"git checkout -qb {branch}", repo)
        Path(repo, f"{branch}.txt").write_text(branch + "\n")
        sh(f"git add {branch}.txt && git commit -qm {branch} && git checkout -q main", repo)
        sh(f"git merge -q --no-ff --no-edit {branch}", feature.path)
    add(db, feature, "w1", "assign")
    add(db, feature, "w2", "handoff")
    add(db, feature, "r1", "review", "reviewer")
    db.add_review(feature.id, "s1", "r1", True, "ok")
    # No checks claim, even with every check passing on this revision: GitHub shows CI.
    head = workspaces.git.out(["rev-parse", feature.branch], feature.path)
    db.set_check(feature.id, head, "a", True, "")
    db.set_check(feature.id, head, "b", True, "")
    # Workers whose workspaces were removed: their agent rows are gone, their tasks stay.
    for aid, branch in (("w1", "w1"), ("w2", "w2"), ("gone1", "gone1"), ("gone2", "gone2")):
        tid = "task-" + aid
        db.add_task(Task(tid, feature.repo_root, aid, "sup", feature.id, "developer", "x", "assign", 1,
                         branch, None, None, None, "merged" if aid != "gone2" else "started", 0.0, 0.0))
    for tid, aid, state in (("t3", "gone3", "cancelled"),):
        db.add_task(Task(tid, feature.repo_root, aid, "sup", feature.id, "developer", "x", "assign", 1,
                         None, None, None, None, state, 0.0, 0.0))
    assert _sent_body(feature, monkeypatch, "x").endswith(workspaces.PR_FOOTER + " · 4 workers · 1 review")


def test_pr_footer_counts_only_workers_in_this_pr_range(db, repo, feature, monkeypatch):
    # One worker was already merged into the PR base; the second is merged
    # into this session branch and is the only worker in base..head.
    sh("git checkout -qb old-worker", repo)
    Path(repo, "old-worker.txt").write_text("old\n")
    sh("git add old-worker.txt && git commit -qm old-worker", repo)
    sh("git checkout -q main && git merge -q --no-ff old-worker -m 'Merge old worker'", repo)
    sh("git merge -q main", feature.path)
    sh("git checkout -qb new-worker", repo)
    Path(repo, "new-worker.txt").write_text("new\n")
    sh("git add new-worker.txt && git commit -qm new-worker", repo)
    sh("git checkout -q main", repo)
    sh("git merge -q --no-ff new-worker -m 'Merge new worker'", feature.path)

    add(db, feature, "session-root", "interactive", "supervisor")
    for task_id, agent_id, branch in (("old-task", "old-agent", "old-worker"),
                                      ("new-task", "new-agent", "new-worker")):
        db.add_task(Task(task_id, feature.repo_root, agent_id, "session-root", feature.id,
                         "developer", "work", "assign", 1, branch, None, None, None,
                         "merged", 1.0, 1.0))
    assert _sent_body(feature, monkeypatch, "x").endswith(workspaces.PR_FOOTER + " · 1 worker")


@pytest.mark.variant("merged worker refs can be deleted before the PR footer is generated")
@pytest.mark.slow("real git merge and deleted-ref path")
def test_pr_footer_counts_deleted_worker_branch_from_merge_subject(db, repo, feature):
    sh("git checkout -qb linked-worker", repo)
    Path(repo, "linked-worker.txt").write_text("worker\n")
    sh("git add linked-worker.txt && git commit -qm linked-worker && git checkout -q main", repo)
    sh("git merge -q --no-ff --no-edit linked-worker", feature.path)
    sh("git branch -D linked-worker", repo)
    db.add_task(Task("linked-task", feature.repo_root, "linked-agent", "root", feature.id,
                     "developer", "work", "assign", 1, "linked-worker", None, None, None,
                     "merged", 1.0, 1.0))
    head = git.out(["rev-parse", feature.branch], feature.path)
    assert workspaces.footer_summary(db, feature, head) == ["1 worker"]


def test_pr_poll_adds_footer_to_a_gh_opened_pr_once(db, feature, monkeypatch):
    state = {"body": "Made by hand.", "edits": 0}
    monkeypatch.setattr(workspaces.shutil, "which", lambda name: "/usr/bin/gh")
    monkeypatch.setattr(workspaces.spawn, "read", lambda args, **k: SimpleNamespace(
        returncode=0, stdout=json.dumps({"state": "OPEN", "body": state["body"]})))

    def edit(args, **k):
        state["edits"] += 1
        state["body"] = args[args.index("--body") + 1]
        return SimpleNamespace(returncode=0, stdout="")

    monkeypatch.setattr(workspaces.spawn, "action", edit)
    pr = {"url": "https://gh.test/pr/9"}
    workspaces.ensure_pr_footer(pr, "sha", feature.path)
    assert state["edits"] == 1 and workspaces._has_full_footer(state["body"])
    state["body"] = "A person rewrote it."
    workspaces.ensure_pr_footer(pr, "sha", feature.path)
    assert state["edits"] == 1 and state["body"] == "A person rewrote it."
