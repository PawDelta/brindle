import asyncio
import dataclasses
import json
import os
import shutil
import sys
import time
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

import brindle
from brindle import cli
from brindle import (agents, bus, disk, gates, git, jobs_executor, mcp_server, permission_asks, providers, services,
                     session_sync, visuals, workspaces)
from brindle.config import load_repo_config
from brindle.daemon import session_review
from brindle.db import OWNED_JOB_KEY_PREFIX, Agent, LearnedRule, Task, Workspace
from brindle.pro import analysis_brief, library_folders
from brindle.service import inbox as inbox_service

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


@pytest.mark.variant("git answers C:/... for a row stored as C:\\...: the workspace was not found on Windows")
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


OWNED = OWNED_JOB_KEY_PREFIX + "make test"


def _reader(why):
    """Each reader's fix is its own SQL text (or key compare), which line
    coverage can't tell apart: every row failed on the unfixed code."""
    return pytest.mark.variant(f"{why}: its own folder compare, not reached by the other rows")


def _sync_ws(repo):
    """The session's workspace, as its sync functions read it (the row is kept as brindle spells it)."""
    return SimpleNamespace(id="proj/root", repo_root=repo, path=repo, branch="feat", base_branch=None)


def _rows(db, sql):
    return [tuple(r) for r in db.conn.execute(sql)]


def _git_answers(monkeypatch, **answers):
    for name, answer in answers.items():
        monkeypatch.setattr(git, name, answer)


def _verified_squashes(db, repo):
    with pytest.MonkeyPatch.context() as m:
        _git_answers(m, ok=lambda *a, **kw: True, run=lambda *a, **kw: SimpleNamespace(returncode=0, stdout="T"),
                     out=lambda *a, **kw: "T")
        return list(session_sync.verified_squashes(db, _sync_ws(repo), "origin/main")) == [("s1", "c1")]


def _squash_replaced(db, repo):
    with pytest.MonkeyPatch.context() as m:
        _git_answers(m, ok=lambda args, *a, **kw: args[0] == "cat-file")
        assert session_sync.record_squash(db, _sync_ws(repo), "s1", "c9")
    return _rows(db, "SELECT squash_sha, covers_sha FROM session_squashes") == [("s1", "c9")]


def _squashes_seen_by_review(db, repo):
    seen = []
    with pytest.MonkeyPatch.context() as m:
        _git_answers(m, resolve=lambda *a: None, out=lambda args, *a, **kw: "0" if "--count" in args else "m p1 p2")
        m.setattr(session_sync, "upstream", lambda ws: None)
        m.setattr(session_review, "_merge_adds", lambda ws, parts, squashes: seen.append(squashes) or False)
        session_review.new_since_merge(db, _sync_ws(repo), "pushed")
    return seen == [{"s1"}]


def _drift_replaced(db, repo):
    with pytest.MonkeyPatch.context() as m:
        m.setattr(agents, "send_message", lambda *a, **kw: None)
        session_sync._record_drift(db, _sync_ws(repo), "main", measured=(2.0, 5))
    return _rows(db, "SELECT oldest_at, file_count FROM session_drift") == [(2.0, 5)]


def _sync_state_replaced(db, repo):
    session_sync._record(db, _sync_ws(repo), "u2", "synced")
    return _rows(db, "SELECT upstream_sha, told_sha FROM session_sync") == [("u2", "t1")]


def _conflict_marked_synced(db, repo):
    with pytest.MonkeyPatch.context() as m:
        _git_answers(m, ok=lambda *a, **kw: True)
        assert session_sync.conflict(db, repo, "feat") is None
    return _rows(db, "SELECT state FROM session_sync") == [("synced",)]


def _resolver_kept_once(db, repo):
    with pytest.MonkeyPatch.context() as m:
        m.setattr(agents, "send_message", lambda *a, **kw: None)
        session_sync._queue_resolver(db, _sync_ws(repo), SimpleNamespace(sha="u1", ref="origin/main"), ["a"])
    return _rows(db, "SELECT count(*) FROM session_sync_resolvers") == [(1,)]


def _landing_kept_once(db, repo):
    with pytest.MonkeyPatch.context() as m:
        m.setattr(session_sync, "sync", lambda db, ws: None)
        session_sync.on_pr_merged(db, "lead", _sync_ws(repo), "http://pr/1", "c1")
    return _rows(db, "SELECT count(*) FROM session_pr_landings") == [(1,)]


def _landing_lookup(db, repo, landed, ok):
    with pytest.MonkeyPatch.context() as m:
        _git_answers(m, ok=lambda *a, **kw: ok)
        m.setattr(workspaces, "pull_request_merge_commit", lambda url, cwd: landed)
        return session_sync._land_merged_prs(db, _sync_ws(repo))


def _landing_deleted_once_known(db, repo):
    return (_landing_lookup(db, repo, "sq", True)
            and _rows(db, "SELECT count(*) FROM session_pr_landings") == [(0,)])


def _landing_counts_a_failed_lookup(db, repo):
    return (not _landing_lookup(db, repo, None, False)
            and _rows(db, "SELECT attempts FROM session_pr_landings") == [(1,)])


def _fetch_notice(db, refused):
    said = []
    with pytest.MonkeyPatch.context() as m:
        _git_answers(m, fetch_refused=lambda root: refused)
        m.setattr(agents, "send_message", lambda db, to, body, **kw: said.append(to))
        session_sync.tell_refused_fetches(db)
    return said, _rows(db, "SELECT count(*) FROM fetch_refused_notices")


def _fetch_notice_told_once_for_two_spellings(db, repo):
    """The session's checkout and an attached repo name one folder in two spellings: one notice."""
    db.conn.execute("DELETE FROM fetch_refused_notices")
    db.conn.execute("INSERT INTO session_repos (root_id, alias, repo_root, added_at) VALUES ('lead', 'a', ?, 1.0)",
                    ("c:/Users/me/proj",))
    return _fetch_notice(db, True) == (["lead"], [(1,)])


@pytest.mark.parametrize("found", [
    pytest.param(lambda db, repo: [t.id for t in db.list_tasks(repo)] == ["t1"],
                 marks=_reader("list_tasks")),
    pytest.param(lambda db, repo: [h.kind for h in db.list_history(repo)] == ["worker_result"],
                 marks=_reader("list_history")),
    pytest.param(lambda db, repo: [h.kind for h in db.history_after(repo, "worker_result", 0)] == ["worker_result"],
                 marks=_reader("history_after")),
    pytest.param(lambda db, repo: db.branch_worker_profile(repo, "feat", 10**9) == "builder",
                 marks=_reader("branch_worker_profile")),
    pytest.param(lambda db, repo: db.history_tokens(repo, ["w1"]) == {"w1": ["{}"]}, marks=_reader("history_tokens")),
    pytest.param(lambda db, repo: db.prune_history(repo, 0) == 1, marks=_reader("prune_history")),
    pytest.param(lambda db, repo: getattr(db.goal_archive_for(repo, "feat"), "root_id", None) == "gone",
                 marks=_reader("goal_archive_for")),
    pytest.param(lambda db, repo: [e["kind"] for e in bus.tail(db, repo_root=repo)
                                   if e["kind"] == "task.queued"] == ["task.queued"],
                 marks=_reader("bus.tail")),
    pytest.param(lambda db, repo: len(disk._repos(db, repo)) == 1,
                 marks=_reader("disk._repos dedupes by key")),
    pytest.param(lambda db, repo: db.background_command_durations(repo, "make test") == [3.0],
                 marks=_reader("background_command_durations")),
    pytest.param(lambda db, repo: [r.duration_seconds for r in db.list_owned_command_runs(repo, OWNED)] == [2.0],
                 marks=_reader("list_owned_command_runs")),
    pytest.param(lambda db, repo: len(db.list_owned_command_runs(repo, OWNED, since=0.0)) == 1,
                 marks=_reader("list_owned_command_runs since")),
    pytest.param(lambda db, repo: db.prune_owned_command_runs(10.0, repo_root=repo) == 1,
                 marks=_reader("prune_owned_command_runs")),
    pytest.param(lambda db, repo: tuple(db.get_tree_check(repo, "tree", "cmd") or ()) == (1, "out"),
                 marks=_reader("get_tree_check")),
    pytest.param(lambda db, repo: db.check_duration(repo, "cmd") == 4.0, marks=_reader("check_duration")),
    pytest.param(lambda db, repo: db.branch_check_duration(repo, "feat", "cmd") == 4.0,
                 marks=_reader("branch_check_duration")),
    pytest.param(lambda db, repo: [r.key for r in db.learned_rules(repo)] == ["k"], marks=_reader("learned_rules")),
    pytest.param(lambda db, repo: [r.key for r in db.learned_rules(repo, "forming")] == ["k"],
                 marks=_reader("learned_rules by status")),
    pytest.param(lambda db, repo: getattr(db.get_learned_rule(repo, "k"), "key", None) == "k",
                 marks=_reader("get_learned_rule")),
    pytest.param(lambda db, repo: (db.save_learned_rule(dataclasses.replace(db.get_learned_rule(repo, "k"),
                                                                            repo_root=repo, status="pending")),
                                   [r.status for r in db.learned_rules(repo)])[1] == ["pending"],
                 marks=_reader("save_learned_rule replaces the row kept in git's spelling")),
    pytest.param(lambda db, repo: db.learned_rules_mark(repo) == 3, marks=_reader("learned_rules_mark")),
    pytest.param(lambda db, repo: (db.set_learned_rules_mark(repo, 7),
                                   [r[0] for r in db.conn.execute("SELECT last_id FROM learned_rules_mark")])[1] == [7],
                 marks=_reader("set_learned_rules_mark replaces the row kept in git's spelling")),
    pytest.param(lambda db, repo: permission_asks.report(db, repo_root=repo)["decisions"] == 1,
                 marks=_reader("permission_asks.report")),
    pytest.param(lambda db, repo: len(inbox_service._org_blocks(db, repo)) == 1, marks=_reader("inbox _org_blocks")),
    pytest.param(lambda db, repo: [v["id"] for v in visuals.inbox_pending(db, repo)] == ["v1"],
                 marks=_reader("visuals.inbox_pending")),
    pytest.param(lambda db, repo: [v["id"] for v in visuals.kept(db, repo)] == ["v1"], marks=_reader("visuals.kept")),
    pytest.param(lambda db, repo: analysis_brief.results(db, repo)["briefed"] == 1,
                 marks=_reader("analysis_brief.results")),
    pytest.param(lambda db, repo: (library_folders.plan_folder(
        db, "me", repo, api=lambda *a: {"folders": [{"id": "f1", "name": library_folders.DESIGNS}]}) or {}).get("id")
                 == "f1", marks=_reader("library_folders.plan_folder")),
    pytest.param(lambda db, repo: session_sync._drift_key(db, _sync_ws(repo), ("r", None))[1] == (("s1", "c1"),),
                 marks=_reader("session_sync._drift_key")),
    pytest.param(_verified_squashes, marks=_reader("session_sync.verified_squashes")),
    pytest.param(_squash_replaced, marks=_reader("session_sync.record_squash replaces the row kept in git's spelling")),
    pytest.param(_squashes_seen_by_review, marks=_reader("session_review.new_since_merge")),
    pytest.param(_drift_replaced, marks=_reader("session_sync._record_drift replaces the row kept in git's spelling")),
    pytest.param(lambda db, repo: session_sync.drifting(db, "lead"), marks=_reader("session_sync.drifting")),
    pytest.param(_sync_state_replaced, marks=_reader("session_sync._record keeps the row's told_sha, one row")),
    pytest.param(_conflict_marked_synced, marks=_reader("session_sync.conflict reads and marks the row")),
    pytest.param(lambda db, repo: session_sync._resolving(db, _sync_ws(repo), "u1"),
                 marks=_reader("session_sync._resolving")),
    pytest.param(_resolver_kept_once, marks=_reader("session_sync._queue_resolver finds the attempt it made")),
    pytest.param(_landing_kept_once, marks=_reader("session_sync.on_pr_merged keeps one landing")),
    pytest.param(lambda db, repo: session_sync._awaiting_landing(db, _sync_ws(repo)),
                 marks=_reader("session_sync._awaiting_landing")),
    pytest.param(_landing_deleted_once_known, marks=_reader("session_sync._land_merged_prs reads and deletes")),
    pytest.param(_landing_counts_a_failed_lookup, marks=_reader("session_sync._land_merged_prs counts attempts")),
    pytest.param(lambda db, repo: _fetch_notice(db, False) == ([], [(0,)]),
                 marks=_reader("session_sync.tell_refused_fetches clears a notice")),
    pytest.param(lambda db, repo: _fetch_notice(db, True) == ([], [(1,)]),
                 marks=_reader("session_sync.tell_refused_fetches tells once")),
    pytest.param(_fetch_notice_told_once_for_two_spellings,
                 marks=_reader("session_sync.tell_refused_fetches, one folder in two recipients' spellings")),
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
    db.record_background_command_run(gits, "make test", 3.0)
    db.conn.execute("INSERT INTO background_command_runs (repo_root, norm_command, raw_command, duration_seconds,"
                    " finished_at, max_progress_gap_seconds) VALUES (?, ?, 'x', 2.0, 5.0, 0.5)", (gits, OWNED))
    db.set_tree_check(gits, "tree", "cmd", True, "out")
    db.set_check_duration(gits, "cmd", 4.0, branch="feat")
    db.save_learned_rule(LearnedRule(gits, "k", "builder", "t", "r", None, "[]", "[]", "forming", 1.0))
    db.set_learned_rules_mark(gits, 3)
    now = time.time()
    db.conn.execute("INSERT INTO permission_asks (ts, repo_root, agent_id, kind, summary, reason, asked, outcome)"
                    " VALUES (?, ?, 'w1', 'bash', 's', 'Blocked by the org', 1, 'deny')", (now, gits))
    db.conn.execute("INSERT INTO visuals (id, root_id, repo_root, by_agent, kind, title, rev, options, created_at,"
                    " updated_at) VALUES ('v1', 'r1', ?, 'w1', 'visual', 't', 1, '[]', 1.0, 1.0)", (gits,))
    db.conn.execute("INSERT INTO kept_visuals (id, title, from_session, from_session_name, repo, rev, kept_at)"
                    " VALUES ('v1', 't', 'r1', 's', ?, 1, 1.0)", (gits,))
    db.conn.execute("INSERT INTO routing_decisions (repo_root, ts, agent_id, baseline_profile, profile, outcome)"
                    " VALUES (?, ?, 'w1', 'builder', 'builder', 'merged')", (gits, now))
    db.conn.execute("INSERT INTO context_receipts (task_id, item_kind, item_id, content_hash)"
                    " VALUES ('w1', ?, 'i', 'h')", (analysis_brief.BRIEF_ITEM,))
    db.conn.execute("INSERT INTO library_folder_repos (scope_kind, scope_id, folder_id, repo)"
                    " VALUES ('user', 'me', 'f1', ?)", (gits,))
    native = "C:\\Users\\me\\proj"
    db.add_workspace(Workspace("proj/root", native, "root", "main", "feat", "main", native, None, "b_proj", 1.0))
    db.add_agent(Agent("lead", "proj/root", "supervisor", "claude", None, "interactive", "idle", "%9", None, 1.0))
    for sql in (
        "INSERT INTO session_squashes VALUES (?, 'feat', 's1', 'c1', 1.0)",
        "INSERT INTO session_drift VALUES (?, 'feat', 1.0, 5, 1)",
        "INSERT INTO session_sync VALUES (?, 'feat', 'u1', 'conflict', '[\"a\"]', 't1', 1.0)",
        "INSERT INTO session_sync_resolvers VALUES (?, 'feat', 'u1', 't1')",
        "INSERT INTO session_pr_landings (root_id, repo_root, branch, url, covers_sha)"
        " VALUES ('lead', ?, 'feat', 'http://pr/1', 'c1')",
        "INSERT INTO fetch_refused_notices VALUES ('lead', ?, 1.0)",
    ):
        db.conn.execute(sql, (gits,))
    monkeypatch.setattr(sys, "platform", "win32")
    assert found(db, "C:\\Users\\me\\proj")


def test_failed_setup_keeps_workspace(db, repo):
    write_config(repo, setup=["echo before", "false", "echo never"])
    created = workspaces.create(db, str(repo), "broken")
    assert created.setup and not created.setup.ok
    assert "never" not in created.setup.log
    assert db.get_workspace(created.workspace.id)


def test_setup_deps_installs_once_per_session(db, repo, monkeypatch):
    (repo / "pyproject.toml").write_text(
        '[project]\nname = "example"\nversion = "1.0"\ndependencies = ["packaging"]\n'
        '[project.optional-dependencies]\ntest = ["pytest"]\n'
    )
    (repo / "requirements.txt").write_text("other-dependency\n")
    sh("git add pyproject.toml requirements.txt && git commit -qm deps", repo)
    write_config(repo, setup_deps=True)
    installs = []

    def install(commands, cwd, env):
        create, _ = commands
        venv = Path(create[-1])
        venv.mkdir()
        installs.append(venv)
        return workspaces.SetupResult(True, "")

    monkeypatch.setattr(workspaces, "run_commands", install)
    first = workspaces.create(db, str(repo), "first", session_root="session")
    second = workspaces.create(db, str(repo), "second", session_root="session")
    assert first.setup and first.setup.ok
    assert len(installs) == 1
    for created in (first, second):
        env = workspaces.workspace_env(created.workspace)
        assert Path(env["VIRTUAL_ENV"]) == installs[0]
        assert Path(env["PATH"].split(os.pathsep)[0]).parent == installs[0]
    checkout = dataclasses.replace(first.workspace, session_root=None)
    assert workspaces.workspace_env(checkout, session_root="session")["VIRTUAL_ENV"] == str(installs[0])
    assert "VIRTUAL_ENV" not in workspaces.workspace_env(checkout, session_root="other")


def test_setup_deps_off_by_default(db, repo, monkeypatch):
    (repo / "requirements.txt").write_text("packaging\n")
    sh("git add requirements.txt && git commit -qm deps", repo)
    monkeypatch.setattr(workspaces, "run_commands", lambda *args: pytest.fail("unexpected install"))
    created = workspaces.create(db, str(repo), "first", session_root="session")
    assert created.setup is None
    assert "VIRTUAL_ENV" not in workspaces.workspace_env(created.workspace)


def test_setup_deps_late_is_available_at_launch(db, repo, monkeypatch):
    session = workspaces.create(db, str(repo), "session").workspace
    write_config(Path(session.path), setup_deps=True)
    sh("git add -f .brindle/config.json && git commit -qm enable-setup-deps", session.path)
    add(db, session, "lead", "interactive", "supervisor")
    worker = workspaces.create(db, str(repo), "worker", session.branch, session_root="lead").workspace
    agent = Agent("worker", worker.id, "developer", "shell", "lead", "assign", "idle", "%fake-worker", None, 1.0)
    db.add_agent(agent)
    assert "VIRTUAL_ENV" not in workspaces.workspace_env(worker)

    project = Path(session.path, "pyproject.toml")
    project.write_text('[project]\nname = "example"\nversion = "1.0"\ndependencies = ["packaging"]\n')
    sh("git add pyproject.toml && git commit -qm deps", session.path)
    installs = []

    def install(commands, cwd, env):
        create, _ = commands
        venv = Path(create[-1])
        venv.mkdir(exist_ok=True)
        installs.append(Path(cwd, project.name).read_text())
        return workspaces.SetupResult(True, "")

    launched_envs = []

    def launch(db, agent, ws, **kwargs):
        launched_envs.append(workspaces.workspace_env(ws))

    monkeypatch.setattr(workspaces, "run_commands", install)
    monkeypatch.setattr(agents, "_launch_resolved", launch)
    agents._launch_checked(db, agent, worker, prompt=None, resume=None, watch_pane=False)
    venv = Path(launched_envs[-1]["VIRTUAL_ENV"])
    marker = venv / ".brindle-ready"
    first_fingerprint = marker.read_text()
    initial = project.read_text()
    assert installs == [initial]

    sh(f"git merge --ff-only {session.branch}", worker.path)
    revised = initial.replace("packaging", "pytest")
    Path(worker.path, project.name).write_text(revised)
    sh("git add pyproject.toml && git commit -qm updated-deps", worker.path)
    workspaces.merge_back(db, worker)
    assert installs == [initial, revised]
    assert marker.read_text() != first_fingerprint

    checkout = dataclasses.replace(worker, session_root=None)
    command = jobs_executor.build_job_environment(db, agent, checkout, ["python"])
    assert Path(command.env["VIRTUAL_ENV"]) == venv

    reviewer = dataclasses.replace(agent, id="reviewer", mode="review")
    agents._launch_checked(db, reviewer, worker, prompt=None, resume=None, watch_pane=False)
    assert Path(launched_envs[-1]["VIRTUAL_ENV"]) == venv
    assert len(installs) == 2


def test_setup_deps_failed_install_is_reported_and_environment_is_hidden(db, repo, monkeypatch):
    (repo / "requirements-test.txt").write_text("pytest\n")
    sh("git add requirements-test.txt && git commit -qm deps", repo)
    write_config(repo, setup_deps=True)

    def install(commands, cwd, env):
        create, _ = commands
        Path(create[-1]).mkdir()
        return workspaces.SetupResult(False, "installer output")

    monkeypatch.setattr(workspaces, "run_commands", install)
    created = workspaces.create(db, str(repo), "broken", session_root="session")
    assert created.setup and not created.setup.ok
    assert "installer output" in created.setup.log
    assert "VIRTUAL_ENV" not in workspaces.workspace_env(created.workspace)


def test_setup_deps_no_uv(db, repo, monkeypatch):
    (repo / "pyproject.toml").write_text(
        '[project]\nname = "example"\nversion = "1.0"\n'
        '[project.optional-dependencies]\ntest = ["pytest"]\n'
    )
    sh("git add pyproject.toml && git commit -qm deps", repo)
    write_config(repo, setup_deps=True)
    which = shutil.which
    monkeypatch.setattr(shutil, "which", lambda name: None if name == "uv" else which(name))

    def install(commands, cwd, env):
        create, pip = commands
        python = which("python3") or sys.executable
        if create[:3] != [python, "-m", "venv"]:
            raise FileNotFoundError(create[0])
        venv = Path(create[-1])
        venv.mkdir()
        venv_python = venv / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        if pip != [str(venv_python), "-m", "pip", "install", ".[test]"]:
            return workspaces.SetupResult(False, "could not install the test extra")
        return workspaces.SetupResult(True, "")

    monkeypatch.setattr(workspaces, "run_commands", install)
    created = workspaces.create(db, str(repo), "first", session_root="session")
    assert created.setup and created.setup.ok
    assert Path(workspaces.workspace_env(created.workspace)["VIRTUAL_ENV"]).is_dir()


@pytest.mark.slow("creates a real virtualenv and installs a local wheel")
def test_setup_deps_long_path(db, repo, tmp_path, monkeypatch):
    home = tmp_path / ("long-brindle-home-" * 5)
    monkeypatch.setenv("BRINDLE_HOME", str(home))
    monkeypatch.setenv("PIP_CONFIG_FILE", os.devnull)
    monkeypatch.setenv("PIP_NO_INDEX", "1")
    which = shutil.which
    monkeypatch.setattr(shutil, "which", lambda name: None if name == "uv" else which(name))

    packages = tmp_path / "packages"
    packages.mkdir()
    dist_info = "brindle_setup_probe-1.0.dist-info"
    with zipfile.ZipFile(packages / "brindle_setup_probe-1.0-py3-none-any.whl", "w") as wheel:
        wheel.writestr("brindle_setup_probe.py", "")
        wheel.writestr(f"{dist_info}/METADATA", "Metadata-Version: 2.1\nName: brindle-setup-probe\nVersion: 1.0\n")
        wheel.writestr(f"{dist_info}/WHEEL", "Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n")
        wheel.writestr(f"{dist_info}/RECORD", "")
    (repo / "requirements.txt").write_text(f"--find-links {packages.as_uri()}\nbrindle-setup-probe\n")
    write_config(repo, setup_deps=True)
    ws = dataclasses.replace(workspaces.adopt_root(db, str(repo)), session_root="session")
    result = workspaces.run_dependency_setup(ws, load_repo_config(str(repo)), anyway=True)
    assert result.ok, result.log

    venv = Path(workspaces.workspace_env(ws)["VIRTUAL_ENV"])
    python = venv / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    imported = workspaces.run_commands([[str(python), "-I", "-c", "import brindle_setup_probe"]], str(repo), {})
    assert imported.ok, imported.log
    # pip can wrap a long shebang on some hosts. Check the path budget there too.
    assert len(os.fsencode(venv.relative_to(home))) < 64


def test_setup_deps_failure_starts_worker_and_reviewer(db, repo, monkeypatch):
    (repo / "requirements.txt").write_text("packaging\n")
    sh("git add requirements.txt && git commit -qm deps", repo)
    write_config(repo, setup_deps=True, setup=["echo ready > prepared.txt"])
    session = workspaces.adopt_root(db, str(repo))
    add(db, session, "lead", "interactive", "supervisor")
    db.conn.execute(
        "INSERT INTO dependency_setup_failures (root_id, repo_root, fingerprint) VALUES (?, ?, ?)",
        ("lead", str(repo), workspaces._dependency_fingerprint(repo)),
    )
    installs = []
    launches = []
    reason = "package metadata is invalid"
    run_commands = workspaces.run_commands

    def install(commands, cwd, env):
        if isinstance(commands[0], str):
            return run_commands(commands, cwd, env)
        Path(commands[0][-1]).mkdir(exist_ok=True)
        installs.append(Path(cwd, "requirements.txt").read_text())
        return workspaces.SetupResult(False, f"reading metadata\n{reason}\n(exit 1)")

    def launch(db, agent, ws, **kwargs):
        launches.append(agent.mode)
        assert Path(ws.path, "prepared.txt").is_file()
        env = agents._effective_window_env(agent, ws, None)
        assert "VIRTUAL_ENV" not in env
        assert str(venv) not in env.get("PATH", "")

    def spawn(db, ws, profile, *, parent_id, mode, **kwargs):
        agent = Agent("worker", ws.id, profile, "shell", parent_id, mode, "idle", "%fake-worker", None, 1.0)
        db.add_agent(agent)
        agents._launch_checked(db, agent, ws, prompt=None, resume=None, watch_pane=False)
        return agent

    venv = workspaces.dependency_venv(str(repo), "lead")
    stale_path = os.pathsep.join((str(venv / ("Scripts" if os.name == "nt" else "bin")), os.defpath))
    monkeypatch.setenv("PATH", os.pathsep.join((stale_path, os.environ["PATH"])))
    monkeypatch.setattr(agents, "_inherited_environment", lambda session: {"PATH": stale_path, "VIRTUAL_ENV": str(venv)})
    monkeypatch.setattr(workspaces, "run_commands", install)
    monkeypatch.setattr(agents, "model_problem", lambda *a, **kw: None)
    monkeypatch.setattr(agents, "spawn", spawn)
    monkeypatch.setattr(agents, "_launch_resolved", launch)
    worker, ws = agents.delegate(db, db.get_agent("lead"), session, "developer", "task", "assign",
                                 branch="worker", admit=False)
    assert db.pending_count("lead") == 1
    notice = db.pop_pending("lead")
    assert notice and reason in notice.body and "\n" not in notice.body
    assert "reading metadata" not in notice.body
    reviewer = dataclasses.replace(worker, id="reviewer", mode="review")
    agents._launch_checked(db, reviewer, ws, prompt=None, resume=None, watch_pane=False)
    assert launches == ["assign", "review"]
    assert installs == ["packaging\n"]
    assert db.pending_count("lead") == 0

    (repo / "requirements.txt").write_text("pytest\n")
    agents._launch_checked(db, reviewer, ws, prompt=None, resume=None, watch_pane=False)
    assert installs == ["packaging\n", "pytest\n"]
    assert db.pending_count("lead") == 1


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



@pytest.mark.parametrize("held", [True, pytest.param(False, marks=pytest.mark.variant(
    "nothing held: the guard that asks every subfolder must still let the removal go ahead"))])
def test_on_windows_a_process_left_out_of_the_listing_in_a_subfolder_keeps_the_workspace_before_anything_stops(
        db, feature, monkeypatch, real_process_scan, held):
    """PR 655's review: Windows' listing leaves out a process of this user
    whose folder can't be read (an elevated terminal's), and ``wincwd.held``
    asked of the worktree alone misses one in a subfolder. The removal then
    stopped the agents and the session, and only Windows' refusal to rename
    the worktree kept it. Every folder under it is asked now, before anything
    stops; with nothing held the removal still goes ahead."""
    from brindle import tmux, wincwd

    ws = feature
    add(db, ws, "worker", "assign")
    deep = Path(ws.path) / "src" / "deep"
    deep.mkdir(parents=True)
    me = "S-1-5-21-1-2-3-1001"

    def folder(pid):
        if pid == os.getpid():
            return os.getcwd()
        raise PermissionError(13, "Access is denied")     # pid 4242: an elevated cmd.exe of this user

    holding = {os.path.realpath(deep)} if held else set()
    monkeypatch.setattr(wincwd, "API", SimpleNamespace(
        me=lambda: me, processes=lambda: [(os.getpid(), "python.exe", me), (4242, "cmd.exe", me)],
        folder=folder, held=lambda path: os.path.realpath(path) in holding))
    stopped, killed = [], []
    monkeypatch.setattr(agents, "_stop", lambda db, a: stopped.append(a.id))
    monkeypatch.setattr(tmux, "kill_session", killed.append)

    if held:
        with pytest.raises(workspaces.WorkspaceError):
            workspaces.remove(db, ws, stop=[db.get_agent("worker")], delete_branch=False)
        assert (stopped, killed) == ([], [])
        assert db.get_workspace(ws.id) is not None and deep.is_dir()
    else:
        workspaces.remove(db, ws, stop=[db.get_agent("worker")], delete_branch=False)
        assert stopped == ["worker"] and killed == [ws.tmux_session]
        assert db.get_workspace(ws.id) is None and not os.path.exists(ws.path)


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
    target, shipped = git.head(repo), git.head(path)
    real_run = git.run

    def unavailable_merge_tree(args, *a, **kw):
        if args == ["merge-tree", "--write-tree", target, shipped]:
            return SimpleNamespace(returncode=128, stdout="", stderr="fatal: unable to write tree")
        return real_run(args, *a, **kw)

    with monkeypatch.context() as unavailable:
        unavailable.setattr(git, "run", unavailable_merge_tree)
        assert git.has_pr_changes(path, target, shipped)
    assert not git.has_pr_changes(path, target, shipped)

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
