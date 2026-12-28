"""The milestone merge gate (plan v_9a808e70f6d7, part 2): a branch whose
task serves a goal milestone runs that milestone's check, in full, on the
exact code that merges, under the base lock; a failure blocks the merge,
a pass is recorded at the merged commit. Runs the real ``pipeline.merge``
on real worktrees; the checks are tiny commands that log each run (``ran``), written so cmd.exe runs them too."""
import asyncio
import json
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path

import pytest
from typer.testing import CliRunner

from conftest import sh
from fast_repo import repo, repo_template  # noqa: F401
from portable import append, py
from brindle import (agents, autopilot, cli, escapes, gates, git, github_checks, mcp_server, milestone_gate, pipeline,
                     repos, tasks, workspaces)
from brindle.config import RepoConfig
from brindle.db import Task
from brindle.pro import license
from brindle.service import sessions
from test_merge_order import add, quiet_removal, worktree


@pytest.fixture
def session(db, repo, tmp_path, monkeypatch):
    """A supervisor with a goal on a repo with no review and no repo checks.
    ``part(branch, files, title)`` is a worker's branch whose task serves the
    milestone ``title``; ``checks`` is the log each check run appends to."""
    log = tmp_path / "checks.log"   # outside the worktrees, so a run leaves them clean
    bin_dir = tmp_path / "bin"      # a stand-in `pytest`: fast, and logs that it ran
    bin_dir.mkdir()
    if os.name == "nt":   # what cmd.exe, which runs the check there, finds for `pytest`; it takes no arguments
        (bin_dir / "pytest.bat").write_text(f'@echo pytest>> "{log}"\n')
    else:
        (bin_dir / "pytest").write_text(f"#!/bin/sh\necho pytest >> {log}\n")
        (bin_dir / "pytest").chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    (repo / ".brindle").mkdir(exist_ok=True)
    (repo / ".brindle" / "config.json").write_text(json.dumps(
        {"checks": [], "review": False, "auto_merge_default_branch": True}))
    sh("git add .brindle/config.json && git commit -qm settings", repo)
    root = workspaces.adopt_root(db, str(repo))
    add(db, root, "boss", "interactive", "supervisor", status="processing")
    db.add_autopilot("boss")
    quiet_removal(monkeypatch)

    def spawn(db_, home, profile, **kw):
        add(db_, home, "auditor", "review", parent="boss", status="starting")
        return db_.get_agent("auditor")

    monkeypatch.setattr(agents, "spawn", spawn)

    def goal(*milestones: tuple) -> None:
        """(title, check[, repo alias]) per milestone."""
        db.set_milestones("boss", [(m[0], m[1], None, None, m[2] if len(m) > 2 else None) for m in milestones])

    def part(branch: str, files: dict[str, str], title: str, in_repo: Path = repo, base: str = "main"):
        """A worker's branch of ``in_repo`` off ``base``, whose task serves milestone ``title``."""
        caller = root if in_repo == repo else repos.target_workspace(db, "boss", str(in_repo))
        ws = worktree(db, in_repo, branch, base=base, files=files)
        worker = f"w-{branch}"
        add(db, ws, worker, "assign", parent="boss", status="processing", result="done")
        t = Task(id=f"t-{branch}", repo_root=str(in_repo), agent_id=worker, caller_id="boss",
                 caller_ws_id=caller.id, profile="developer", task_text=branch, mode="assign", isolate=1,
                 branch=branch, done_when=None, files=None, depends_on=None, state="started",
                 created_at=time.time())
        db.add_task(t)
        db.set_task_milestone(t.id, title)
        return ws

    return goal, part, log


@pytest.fixture
def detached(monkeypatch):
    """The background milestone checks started (argv each), none of them run."""
    started: list[list[str]] = []
    monkeypatch.setattr(autopilot, "_detach", lambda argv: started.append(list(argv)))
    return started


def attach_web(db, tmp_path, monkeypatch) -> tuple[Path, str]:
    """A second repo attached to the session: (its path, the session's branch there)."""
    monkeypatch.setattr(license, "has", lambda feature: feature == "multi_repo")
    web = tmp_path / "web"
    web.mkdir()
    (web / "app.py").write_text("print('web')\n")
    (web / ".brindle").mkdir()
    (web / ".brindle" / "config.json").write_text(json.dumps({"checks": [], "review": False}))
    sh("git init -q -b main && git add -A && git commit -qm init", web)
    return web, repos.attach(db, "boss", str(web), "web").branch


def queued_position(argv: list[str]) -> str | None:
    assert "_check-milestones" in argv
    return argv[argv.index("--position") + 1] if "--position" in argv else None


def runs(log: Path) -> int:
    return len(log.read_text().splitlines()) if log.exists() else 0


def ran(log: Path, *paths: str, make: str | None = None) -> str:
    """A check, as cmd.exe and /bin/sh both run it, that logs its run to
    ``log``, writes ``make`` if given, and passes only if all of ``paths`` exist."""
    made = f"open('{make}','w').write('x'); " if make else ""
    return py(f"import os,sys; open(r'{log}','a').write('ran' + chr(10)); {made}"
              f"sys.exit(not all(os.path.exists(p) for p in {list(paths)!r}))")


def milestone(db, title):
    return next(m for m in db.milestones("boss") if m.title == title)


def test_failing_milestone_check_blocks_the_merge(db, repo, session):
    goal, part, log = session
    goal(("Greeting file exists", ran(log, "greeting.txt")))
    ws = part("feat-a", {"app.py": "print('a')\n"}, "Greeting file exists")

    text = pipeline.merge(db, db.get_agent("boss"), ws)

    assert text.startswith("Not merged. ") and runs(log) == 1   # the pipeline treats it as a failed check
    assert db.merged_sha(ws.id) is None
    assert (repo / "app.py").read_text() == "print('hi')\n"
    assert milestone(db, "Greeting file exists").status != "passed"


@pytest.mark.variant("a gated pass must be recorded at the merged sha, or the milestone re-runs after merge")
@pytest.mark.parametrize("path", [
    "manual",
    pytest.param("failure", marks=pytest.mark.variant("a launch failure must leave the committed merge intact")),
    pytest.param("automatic", marks=pytest.mark.variant("an automatic merge must release the drain lock before launching")),
])
def test_last_merge_starts_the_audit(db, repo, session, monkeypatch, path):
    goal, part, log = session
    goal(("Greeting file exists", ran(log, "greeting.txt")))
    db.update_autopilot("boss", goal="Add a greeting")
    ws = part("feat-a", {"greeting.txt": "hi\n"}, "Greeting file exists")
    launches = []
    real_spawn = agents.spawn
    real_lock = pipeline._file_lock
    locked = set()

    @contextmanager
    def watch_lock(name, *args, **kwargs):
        with real_lock(name, *args, **kwargs):
            locked.add(name)
            try:
                yield
            finally:
                locked.remove(name)

    def spawn(db_, home, profile, **kw):
        launches.append(set(locked))
        if path == "failure":
            raise agents.AgentError("cannot launch")
        return real_spawn(db_, home, profile, **kw)

    monkeypatch.setattr(pipeline, "_file_lock", watch_lock)
    monkeypatch.setattr(agents, "spawn", spawn)

    if path == "automatic":
        monkeypatch.setattr(agents, "send_message", lambda *a, **kw: None)
        db.update_agent("w-feat-a", pipeline="ready")
        text, = pipeline.drain(db, ws.repo_root, ws.base_branch)
    else:
        text = pipeline.merge(db, db.get_agent("boss"), ws)

    assert text.startswith("Merged") and runs(log) == 1
    m = milestone(db, "Greeting file exists")
    head = git.out(["rev-parse", "HEAD"], repo)
    assert (m.status, m.passed_sha, m.checked_sha) == ("passed", head, head)
    ap = db.get_autopilot("boss")
    if path == "failure":
        assert (ap.state, ap.auditor_id) == ("running", None)
    else:
        assert (ap.state, ap.auditor_id, ap.audit_sha) == ("auditing", "auditor", head)
    assert launches == [set()]


def test_untracked_file_the_check_would_see_blocks_the_merge(db, repo, session):
    goal, part, log = session
    goal(("Fixture present", ran(log, "fixture.txt")))
    ws = part("feat-a", {"app.py": "print('a')\n"}, "Fixture present")
    (Path(ws.path) / "fixture.txt").write_text("left lying here, never committed\n")

    assert pipeline.merge(db, db.get_agent("boss"), ws).startswith("Not merged")

    assert db.merged_sha(ws.id) is None and (repo / "app.py").read_text() == "print('hi')\n"
    assert milestone(db, "Fixture present").status != "passed"


def test_rejection_recorded_while_the_milestone_check_runs_blocks_the_merge(db, repo, session, monkeypatch):
    goal, part, log = session
    (repo / ".brindle" / "config.json").write_text(json.dumps(
        {"checks": [], "review": True, "auto_merge_default_branch": True}))
    sh("git commit -qam review", repo)
    cmd = ran(log, "greeting.txt")
    goal(("Greeting file exists", cmd))
    ws = part("feat-a", {"greeting.txt": "hi\n"}, "Greeting file exists")
    db.add_review(ws.id, gates.head(ws), "rev0", True, "lgtm")
    real = gates.run_checked

    def run_checked(db_, ws_, cmd_, *a, **k):
        result = real(db_, ws_, cmd_, *a, **k)
        if cmd_ == cmd:   # a second reviewer's verdict lands meanwhile
            db.add_review(ws.id, gates.head(ws), "rev1", False, "the greeting is wrong")
        return result

    monkeypatch.setattr(gates, "run_checked", run_checked)

    assert pipeline.merge(db, db.get_agent("boss"), ws).startswith("Not merged. ")
    assert runs(log) == 1 and db.merged_sha(ws.id) is None and not (repo / "greeting.txt").exists()


@pytest.mark.variant("a diff-scoped check would be skipped and the gate pass without running")
def test_milestone_check_runs_in_full_on_a_branch_that_changes_nothing_it_covers(db, repo, session):
    # A plain pytest check on a branch that changes only a README is skipped
    # by branch scoping; as a milestone gate it runs anyway.
    goal, part, log = session
    goal(("Tests pass", "pytest -q"))
    ws = part("feat-docs", {"README.md": "docs\n"}, "Tests pass")

    assert pipeline.merge(db, db.get_agent("boss"), ws).startswith("Merged")
    assert runs(log) == 1 and milestone(db, "Tests pass").status == "passed"


@pytest.mark.variant("an integration milestone gated on one branch loops the worker")
def test_integration_milestone_runs_only_when_its_last_part_merges(db, repo, session):
    goal, part, log = session
    goal(("Both halves land", ran(log, "a.txt", "b.txt")))
    a = part("feat-a", {"a.txt": "a\n"}, "Both halves land")
    b = part("feat-b", {"b.txt": "b\n"}, "Both halves land")

    assert pipeline.merge(db, db.get_agent("boss"), a).startswith("Merged")
    assert runs(log) == 0 and milestone(db, "Both halves land").status != "passed"

    assert pipeline.merge(db, db.get_agent("boss"), b).startswith("Merged")
    assert runs(log) == 1 and milestone(db, "Both halves land").status == "passed"


def test_after_push_arms_from_local_milestone_merge(db, session, monkeypatch):
    _, part, log = session
    monkeypatch.setenv("BRINDLE_AGENT_ID", "boss")
    asyncio.run(mcp_server.mcp.call_tool("set_goal", {"goal": "Publish", "milestones": [
        {"title": "Local", "check": "pytest"},
        {"title": "Other", "check": "pytest"},
        {"title": "CI", "check": "gh pr checks 678", "after_push": "678", "follows": ["Local"]},
        {"title": "All", "check": "gh pr checks 679", "after_push": "679"},
    ]}))
    monkeypatch.setattr(autopilot, "remote_head", lambda *args: "old")
    for title in ("CI", "All"):
        db.record_check(milestone(db, title).id, True, "green", "old")
    boss = db.get_agent("boss")
    other = part("other", {"b": "b"}, "Other")
    assert pipeline.merge(db, boss, other).startswith("Merged")
    assert milestone(db, "CI").status == "passed"
    assert milestone(db, "All").status == "pending"
    local = part("local", {"a": "a"}, "Local")
    assert pipeline.merge(db, boss, local).startswith("Merged")
    assert milestone(db, "CI").status == "pending"
    assert runs(log) == 2 and milestone(db, "Local").status == "passed"


@pytest.mark.variant("Expanding one CI row must keep A pending on a B-only push")
@pytest.mark.parametrize("manual", [False, True], ids=["pipeline", "cli"])
def test_after_push_follows_expansion(db, repo, session, monkeypatch, manual):
    _, part, _ = session
    boss = db.get_agent("boss")
    home = db.get_workspace(boss.workspace_id)
    base = git.head(repo)
    pushed = base
    monkeypatch.setattr(autopilot, "remote_head", lambda *args: pushed)
    monkeypatch.setattr(github_checks, "remote_gh_env", lambda *args: {})
    monkeypatch.setattr(github_checks, "pr_head_sha", lambda *args: pushed)
    monkeypatch.setattr(github_checks, "commit_ci_state", lambda *args: "success")
    monkeypatch.setattr(git, "background_fetch", lambda *args: True)
    local = [(title, "pytest", None) for title in ("A", "B")]
    for scope, title in ((["A"], "A"), (["A", "B"], "B")):
        autopilot.set_goal(db, "boss", "Publish", local + [
            ("CI", "gh pr checks 678", None, None, None, None, "678", scope)])
        ws = part(f"feature-{title}", {title: title}, title)
        if manual and title == "A":
            assert sessions.merge(db, ws) == home.path
        else:
            assert pipeline.merge(db, boss, ws).startswith("Merged")
    git.run(["checkout", "-qb", "pr", base], repo)
    (repo / "B").write_text("B")
    git.run(["add", "B"], repo)
    git.run(["commit", "-qm", "publish selected landings"], repo)
    pushed = git.head(repo)
    monkeypatch.setattr(autopilot, "run_check", lambda *args, **kwargs: (True, "green", True))
    autopilot._verify_push(db, milestone(db, "CI"), home, RepoConfig(), "678")
    assert milestone(db, "CI").status == "pending"


@pytest.mark.slow("Two real pipeline merges into an attached second repo are what prove cross-repo arming")
def test_after_push_scoped_to_repo(db, session, tmp_path, monkeypatch):
    _, part, _ = session
    web, branch = attach_web(db, tmp_path, monkeypatch)
    monkeypatch.setattr(autopilot, "remote_head", lambda *args: "old")
    autopilot.set_goal(db, "boss", "Publish", [
        ("Web", "pytest", None, None, "web"),
        ("Home CI", "gh pr checks 678", None, None, None, None, "678"),
        ("Web CI", "gh pr checks 679", None, None, "web", None, "679")])
    ws = part("web-change", {"a": "a"}, "Web", in_repo=web, base=branch)
    boss = db.get_agent("boss")
    assert pipeline.merge(db, boss, ws).startswith("Merged")
    assert json.loads(db.mark("boss", f"push_snapshot:{milestone(db, 'Web CI').id}"))[0]
    home_key = f"push_snapshot:{milestone(db, 'Home CI').id}"
    assert not json.loads(db.mark("boss", home_key))[0]
    direct = part("web-direct", {"b": "b"}, "Home CI", in_repo=web, base=branch)
    assert pipeline.merge(db, boss, direct).startswith("Merged")
    assert not json.loads(db.mark("boss", home_key))[0]


@pytest.mark.variant("A push during the post-merge upload must still verify against the pre-landing baseline")
def test_after_push_baseline_before_landing(db, session, monkeypatch):
    _, part, _ = session
    boss = db.get_agent("boss")
    home = db.get_workspace(boss.workspace_id)
    pushed = git.head(home.path)
    autopilot.set_goal(db, "boss", "Publish", [("CI", "gh pr checks 678", None, None, None, None, "678")])
    ws = part("worker", {"a": "a"}, "CI")

    def publish(*args):
        nonlocal pushed
        pushed = git.head(home.path)

    monkeypatch.setattr(autopilot, "remote_head", lambda *args: pushed)
    monkeypatch.setattr(pipeline, "_upload_deliverables", publish)
    assert pipeline.merge(db, boss, ws).startswith("Merged")
    monkeypatch.setattr(github_checks, "remote_gh_env", lambda *args: {})
    monkeypatch.setattr(github_checks, "pr_head_sha", lambda *args: pushed)
    monkeypatch.setattr(github_checks, "commit_ci_state", lambda *args: "success")
    monkeypatch.setattr(git, "background_fetch", lambda *args: True)
    monkeypatch.setattr(autopilot, "run_check", lambda *args, **kwargs: (True, "green", True))
    autopilot._verify_push(db, milestone(db, "CI"), home, RepoConfig(), "678")
    observed = milestone(db, "CI")
    assert (observed.status, observed.checked_sha) == ("passed", pushed)


@pytest.mark.variant("A check running between a landing's record and its Git merge must not pass on the old session")
def test_after_push_check_during_landing(db, session, monkeypatch):
    _, part, _ = session
    boss = db.get_agent("boss")
    home = db.get_workspace(boss.workspace_id)
    old = git.head(home.path)
    autopilot.set_goal(db, "boss", "Publish", [("CI", "gh pr checks 678", None, None, None, None, "678")])
    ws = part("worker", {"a": "a"}, "CI")
    monkeypatch.setattr(autopilot, "remote_head", lambda *args: old)
    monkeypatch.setattr(github_checks, "remote_gh_env", lambda *args: {})
    monkeypatch.setattr(github_checks, "pr_head_sha", lambda *args: old)
    monkeypatch.setattr(github_checks, "commit_ci_state", lambda *args: "success")
    monkeypatch.setattr(git, "background_fetch", lambda *args: True)
    monkeypatch.setattr(autopilot, "run_check", lambda *args, **kwargs: (True, "green", True))
    reading_or_done = threading.Event()

    def check():
        try:
            autopilot._verify_push(type(db)(), milestone(db, "CI"), home, RepoConfig(), "678")
        finally:
            reading_or_done.set()

    checker = threading.Thread(target=check)
    lock, land = milestone_gate.landing_owner_lock, workspaces.merge_back

    def observed_lock(root_id):
        if threading.current_thread() is checker:
            reading_or_done.set()
        return lock(root_id)

    def land_after_the_check_starts(*args, **kwargs):
        checker.start()
        reading_or_done.wait()
        return land(*args, **kwargs)

    monkeypatch.setattr(milestone_gate, "landing_owner_lock", observed_lock)
    monkeypatch.setattr(workspaces, "merge_back", land_after_the_check_starts)
    assert pipeline.merge(db, boss, ws).startswith("Merged")
    checker.join()
    assert milestone(db, "CI").status == "pending"


@pytest.mark.parametrize("deleted", [
    pytest.param(False, id="kept", marks=pytest.mark.variant(
        "A checkout switched to a branch without the fix must not pass a push that lacks it")),
    pytest.param(True, id="deleted", marks=pytest.mark.variant(
        "With the landing branch gone, the checkout's branch must still not stand in for it")),
])
def test_after_push_checkout_switched(db, session, monkeypatch, deleted):
    _, part, _ = session
    boss = db.get_agent("boss")
    home = db.get_workspace(boss.workspace_id)
    old = git.head(home.path)
    autopilot.set_goal(db, "boss", "Publish", [("CI", "gh pr checks 678", None, None, None, None, "678")])
    ws = part("worker", {"a": "a"}, "CI")
    monkeypatch.setattr(autopilot, "remote_head", lambda *args: old)
    monkeypatch.setattr(github_checks, "remote_gh_env", lambda *args: {})
    monkeypatch.setattr(github_checks, "pr_head_sha", lambda *args: old)
    monkeypatch.setattr(github_checks, "commit_ci_state", lambda *args: "success")
    monkeypatch.setattr(git, "background_fetch", lambda *args: True)
    monkeypatch.setattr(autopilot, "run_check", lambda *args, **kwargs: (True, "green", True))
    assert pipeline.merge(db, boss, ws).startswith("Merged")
    git.run(["checkout", "-qb", "elsewhere", old], home.path)
    if deleted:
        git.run(["branch", "-qD", ws.base_branch], home.path)
    autopilot._verify_push(db, milestone(db, "CI"), workspaces.refresh_branch(db, home), RepoConfig(), "678")
    assert milestone(db, "CI").status == "pending"


@pytest.mark.variant("A worker commit during the baseline probe invalidates the merge gates")
@pytest.mark.parametrize("during_lock", [False, True], ids=["baseline", "lock"])
def test_after_push_worker_changes_during_baseline(db, session, monkeypatch, during_lock):
    _, part, _ = session
    boss = db.get_agent("boss")
    home = db.get_workspace(boss.workspace_id)
    target = git.head(home.path)
    autopilot.set_goal(db, "boss", "Publish", [("CI", "gh pr checks 678", None, None, None, None, "678")])
    ws = part("worker", {"a": "checked"}, "CI")
    checked = git.head(ws.path)

    def commit_during_probe(*args):
        (Path(ws.path) / "a").write_text("unchecked")
        git.run(["commit", "-qam", "Change worker after gates"], ws.path)
        return target

    if during_lock:
        lock = pipeline.milestone_gate.landing_owner_lock

        @contextmanager
        def commit_at_lock(root_id):
            with lock(root_id):
                commit_during_probe()
                yield

        monkeypatch.setattr(pipeline.milestone_gate, "landing_owner_lock", commit_at_lock)
        monkeypatch.setattr(autopilot, "remote_head", lambda *args: target)
    else:
        monkeypatch.setattr(autopilot, "remote_head", commit_during_probe)
    result = pipeline.merge(db, boss, ws)
    assert git.head(ws.path) != checked
    assert result.startswith("Not merged")
    assert git.head(home.path) == target
    assert db.merged_sha(ws.id) is None


@pytest.mark.variant("A refused squash merge must not leave a part that blocks the worker's later merge")
def test_after_push_refused_squash_can_merge_after_base_commit(db, session, monkeypatch):
    _, part, _ = session
    boss = db.get_agent("boss")
    home = db.get_workspace(boss.workspace_id)
    autopilot.set_goal(db, "boss", "Publish", [("CI", "gh pr checks 678", None, None, None, None, "678")])
    ws = part("worker", {"a": "a"}, "CI")
    monkeypatch.setattr(autopilot, "remote_head", lambda *args: "old")
    (Path(home.path) / "app.py").write_text("unrelated")
    ci = milestone(db, "CI")
    db.record_check(ci.id, False, "failed CI", "old")
    before = milestone(db, "CI")
    assert pipeline.merge(db, boss, ws, squash=True).startswith("Not merged")
    restored = milestone(db, "CI")
    assert not autopilot.ready_to_publish(db, restored)
    assert restored == before
    git.run(["commit", "-qam", "unrelated change"], home.path)
    base = git.head(home.path)
    assert pipeline.merge(db, boss, ws, squash=True).startswith("Merged")
    worker = db.merged_sha(ws.id)
    parent = git.out(["merge-base", worker, base], ws.path)
    ci = milestone(db, "CI")
    parts, *_ = json.loads(db.mark("boss", f"push_snapshot:{ci.id}"))
    assert [part[:4] for part in parts] == [[parent, worker, "CI", "old"]]


@pytest.fixture
def landing_ci(db, session, monkeypatch):
    _, part, _ = session
    boss = db.get_agent("boss")
    home = db.get_workspace(boss.workspace_id)
    pushed = [git.head(home.path)]
    monkeypatch.setattr(autopilot, "remote_head", lambda *args: pushed[-1])
    autopilot.set_goal(db, "boss", "Publish", [("CI", "gh pr checks 678", None, None, None, None, "678")])
    monkeypatch.setattr(github_checks, "remote_gh_env", lambda *args: {})
    monkeypatch.setattr(github_checks, "pr_head_sha", lambda *args: pushed[-1])
    monkeypatch.setattr(github_checks, "commit_ci_state", lambda *args: "success")
    monkeypatch.setattr(git, "background_fetch", lambda *args: True)
    monkeypatch.setattr(autopilot, "run_check", lambda *args, **kwargs: (True, "green", True))
    return boss, home, part, pushed


@pytest.mark.variant("Rolling back the first landing after a goal edit must preserve the baseline for a direct push")
def test_after_push_no_parts_after_failed_first_merge(db, landing_ci, monkeypatch):
    boss, home, part, pushed = landing_ci
    ws = part("worker", {"a": "a"}, "CI")
    original = db.mark(boss.id, f"push_snapshot:{milestone(db, 'CI').id}")
    pushed.append("merge-time-head")

    def refuse(*args, **kwargs):
        autopilot.set_goal(db, boss.id, "Publish", [("Other", "true", None)])
        raise git.GitError("merge conflict")

    monkeypatch.setattr(workspaces, "merge_back", refuse)
    assert pipeline.merge(db, boss, ws).startswith("Not merged")
    pushed.append("direct-commit")
    autopilot._verify_push(db, milestone(db, "CI"), home, RepoConfig(), "678")
    assert milestone(db, "CI").checked_sha == "direct-commit"
    assert milestone(db, "CI").status == "passed"
    assert db.mark(boss.id, f"push_snapshot:{milestone(db, 'CI').id}") == original


@pytest.mark.variant("A failed merge without a handover must leave no part on its own root")
def test_failed_merge_removes_appended_push_part(db, landing_ci, monkeypatch):
    boss, _, part, pushed = landing_ci
    first = part("first", {"a": "first"}, "CI")
    assert pipeline.merge(db, boss, first).startswith("Merged")
    key = f"push_snapshot:{milestone(db, 'CI').id}"
    before = db.mark(boss.id, key)
    pushed.append("new baseline")
    second = part("second", {"b": "second"}, "CI")
    tip = git.head(second.path)

    def refuse(*args, **kwargs):
        parts, *_ = json.loads(db.mark(boss.id, key))
        assert parts[-1][1:4] == [tip, "CI", pushed[-1]]
        autopilot.set_goal(db, boss.id, "Publish", [("Other", "true", None)])
        raise git.GitError("merge conflict")

    monkeypatch.setattr(workspaces, "merge_back", refuse)
    assert pipeline.merge(db, boss, second).startswith("Not merged")
    current_key = f"push_snapshot:{milestone(db, 'CI').id}"
    assert current_key != key
    assert db.mark(boss.id, current_key) == before


@pytest.mark.variant("Handover during a refused merge must copy only the already landed worker's part")
def test_after_push_handover_during_merge(db, landing_ci, monkeypatch):
    from brindle import agents, filelock, sessions
    from brindle.db import DB

    boss, home, part, _ = landing_ci
    landed = part("landed", {"a": "a"}, "CI")
    assert pipeline.merge(db, boss, landed).startswith("Merged")
    refused = part("refused", {"b": "b"}, "CI")
    add(db, home, "new", "interactive", "supervisor")
    monkeypatch.setattr(sessions, "_live_supervisor", lambda db, *args: db.get_agent("new"))
    monkeypatch.setattr(agents, "send_message", lambda *args: None)

    # Let the handover reach contention (or finish copying on the buggy path)
    # before the merge fails and rolls back its provisional part.
    ready = threading.Event()
    acquire = filelock.acquire

    def observe_lock(file, *, shared=False, blocking=True):
        try:
            acquire(file, shared=shared, blocking=False)
        except BlockingIOError:
            ready.set()
            if not blocking:
                raise
            acquire(file, shared=shared)

    def hand_over():
        try:
            return sessions.handover(DB(), boss.id, home, pause_old=False)
        finally:
            ready.set()

    with ThreadPoolExecutor(max_workers=1) as pool:
        def refuse(*args, **kwargs):
            nonlocal handover
            monkeypatch.setattr(filelock, "acquire", observe_lock)
            handover = pool.submit(hand_over)
            ready.wait()
            raise git.GitError("merge conflict")

        handover = None
        monkeypatch.setattr(workspaces, "merge_back", refuse)
        assert pipeline.merge(db, boss, refused).startswith("Not merged")
        new = handover.result()

    ci, = db.milestones(new.id)
    parts, *_ = json.loads(db.mark(new.id, f"push_snapshot:{ci.id}"))
    assert [part[1] for part in parts] == [db.merged_sha(landed.id)]


def test_after_push_up_to_date_merge(db, landing_ci):
    boss, home, part, pushed = landing_ci
    ws = part("worker", {}, "CI")
    ci = milestone(db, "CI")
    db.record_check(ci.id, True, "green", pushed[0])
    assert pipeline.merge(db, boss, ws).startswith("Merged")
    assert db.merged_sha(ws.id) == git.head(home.path) == pushed[0]
    assert milestone(db, "CI").checked_sha == pushed[0]
    assert json.loads(db.mark(boss.id, f"push_snapshot:{ci.id}")) == [[], pushed[0]]


@pytest.mark.variant("A tag sharing the base branch name points at an older commit")
def test_after_push_full_base_ref(db, landing_ci):
    boss, home, part, pushed = landing_ci
    ws = part("worker", {"a": "a"}, "CI")
    git.run(["tag", ws.base_branch, "HEAD^"], home.path)
    assert pipeline.merge(db, boss, ws).startswith("Merged")
    ci = milestone(db, "CI")
    parts, *_ = json.loads(db.mark(boss.id, f"push_snapshot:{ci.id}"))
    assert parts[0][:2] == [pushed[0], git.head(ws.path)]
    assert escapes.merged_between(home.path, pushed[0], git.head(home.path)) == [ws.branch]


@pytest.mark.variant("The remote probe changes a deferred CI gate into a failing local check")
def test_after_push_gate_changed_during_probe(db, session, monkeypatch):
    _, part, _ = session
    boss = db.get_agent("boss")
    home = db.get_workspace(boss.workspace_id)
    parent = git.head(home.path)
    autopilot.set_goal(db, boss.id, "Publish", [("CI", "gh pr checks 678", None, None, None, None, "678")])
    ws = part("worker", {"a": "a"}, "CI")

    def local_goal(*args):
        autopilot.set_goal(db, boss.id, "Publish", [("CI", py("raise SystemExit(1)"), None)])
        return parent

    monkeypatch.setattr(autopilot, "remote_head", local_goal)
    assert pipeline.merge(db, boss, ws).startswith("Not merged")
    assert git.head(home.path) == parent


@pytest.mark.variant("The checkout switches back to the parent immediately after the merge lock is released")
def test_after_push_landing_pinned(db, landing_ci, monkeypatch):
    boss, home, part, pushed = landing_ci
    ws = part("worker", {"a": "a"}, "CI")
    merge_back = workspaces.merge_back

    def switch_checkout(*args, **kwargs):
        result = merge_back(*args, **kwargs)
        git.run(["checkout", "--detach", pushed[0]], home.path)
        return result

    monkeypatch.setattr(workspaces, "merge_back", switch_checkout)
    pipeline.merge(db, boss, ws)
    ci = milestone(db, "CI")
    parts, *_ = json.loads(db.mark("boss", f"push_snapshot:{ci.id}"))
    assert parts[0][:2] == [pushed[0], git.head(ws.path)]


def test_after_push_squash_head_read_fails(db, landing_ci, monkeypatch):
    boss, home, part, pushed = landing_ci
    ws = part("worker", {"a": "a"}, "CI")
    git.install_attribution_hook(home.path)
    hook = Path(home.path) / git.out(["config", "--get", "core.hooksPath"], home.path) / "pre-commit"
    hook.write_text("#!/bin/sh\necho generated > generated.txt\ngit add generated.txt\n", newline="\n")
    hook.chmod(0o755)
    read_head = git.head

    def missing_head(path):
        if Path(path) == Path(home.path):
            raise git.GitError("cannot read landing")
        return read_head(path)

    with monkeypatch.context() as patch:
        patch.setattr(git, "head", missing_head)
        read_ref = git.out

        def missing_base(args, path, *extra, **kwargs):
            if args == ["rev-parse", f"refs/heads/{ws.base_branch}"] and (Path(home.path) / "generated.txt").exists():
                raise git.GitError("cannot read landing")
            return read_ref(args, path, *extra, **kwargs)

        patch.setattr(git, "out", missing_base)
        pipeline.merge(db, boss, ws, squash=True)
    pushed.append(git.head(home.path))
    assert (Path(home.path) / "generated.txt").exists()
    autopilot.check_milestones(db, "boss", home, cfg=RepoConfig(goal_audit=False))
    assert milestone(db, "CI").checked_sha == pushed[-1]


def test_after_push_merge_record_recovers_after_interruption(db, session, monkeypatch):
    _, part, _ = session
    plan = autopilot.parse_goals("# Goal\n## CI\nafter_push: 678\ncheck: gh pr checks 678")
    autopilot.set_goal(db, "boss", plan.goal, plan.milestones)
    db.record_check(milestone(db, "CI").id, True, "green", "old")
    ws = part("worker", {"a": "a"}, "CI")
    boss = db.get_agent("boss")
    home = db.get_workspace(boss.workspace_id)

    def interrupt(*args):
        raise InterruptedError()

    read_head = git.head
    def missing_head(path):
        if Path(path) == Path(home.path):
            raise git.GitError("cannot read landing")
        return read_head(path)

    with monkeypatch.context() as patch:
        patch.setattr(git, "head", missing_head)
        patch.setattr(autopilot, "remote_head", lambda *args: None)
        patch.setattr(pipeline, "_upload_deliverables", interrupt)
        with pytest.raises(InterruptedError):
            pipeline.merge(db, boss, ws)
    assert db.merged_sha(ws.id) and milestone(db, "CI").status == "pending"
    git.run(["remote", "set-url", "origin", "https://github.com/team/project.git"], home.path)
    head = "old"
    monkeypatch.setattr(autopilot, "remote_head", lambda *args: head)
    monkeypatch.setattr(github_checks, "pr_head_sha", lambda *args: head)
    monkeypatch.setattr(github_checks, "commit_ci_state", lambda *args: "success")
    monkeypatch.setattr(git, "background_fetch", lambda *args: True)
    monkeypatch.setattr(autopilot, "run_check", lambda *args, **kwargs: (True, "green", True))
    for head in ("old", git.head(home.path)):
        autopilot.check_milestones(db, "boss", home, cfg=RepoConfig(goal_audit=False))
    assert milestone(db, "CI").checked_sha == head


@pytest.mark.variant("End to end: stale red remote CI must not block the last worker's local merge")
def test_after_push_last_worker_merges(db, session, monkeypatch):
    _, part, _ = session
    plan = autopilot.parse_goals("# Goal\n## CI\nafter_push: 678\ncheck: gh pr checks 678")
    autopilot.set_goal(db, "boss", plan.goal, plan.milestones)
    monkeypatch.setattr(gates, "run_checked", lambda *a, **kw: (False, "CI failed"))
    remote = "first"

    def lookup(*args):
        if remote == "previous":
            autopilot.set_goal(db, "boss", plan.goal, [("Other", "true", None)])
        return remote

    monkeypatch.setattr(autopilot, "remote_head", lookup, raising=False)
    first = part("feat-a", {"a.txt": "a"}, "CI")
    last = part("feat-b", {"b.txt": "b"}, "CI")
    boss = db.get_agent("boss")
    assert pipeline.merge(db, boss, first).startswith("Merged")
    db.record_check(milestone(db, "CI").id, True, "green", "previous")
    remote = "previous"
    result = pipeline.merge(db, boss, last)
    assert db.merged_sha(last.id), result
    m = milestone(db, "CI")
    assert m.status == "pending"
    home = db.get_workspace(boss.workspace_id)
    parts, baseline, *_ = json.loads(db.mark("boss", f"push_snapshot:{m.id}"))
    worker = db.merged_sha(last.id)
    parent = git.out(["merge-base", worker, "HEAD^1"], home.path)
    assert parts[-1][:3] == [parent, worker, "CI"]
    assert baseline == remote


@pytest.mark.parametrize("last", [
    pytest.param("here", marks=pytest.mark.variant("the other merge order: the attached part waits for the session repo's")),
    pytest.param("attached", marks=pytest.mark.variant("the attached repo's part merging last must start the check")),
])
def test_integration_milestone_across_repos_is_checked_when_its_last_part_merges_in_either(
        db, repo, session, detached, tmp_path, monkeypatch, last):
    # The check runs in the session's repo; one part is there, the other in an
    # attached repo. The last part to merge triggers the check, wherever it is.
    goal, part, log = session
    web, branch = attach_web(db, tmp_path, monkeypatch)
    goal(("Both halves land", ran(log, "a.txt")))
    a = part("feat-a", {"a.txt": "a\n"}, "Both halves land")
    b = part("feat-b", {"b.txt": "b\n"}, "Both halves land", in_repo=web, base=branch)
    first, second = (b, a) if last == "here" else (a, b)

    assert pipeline.merge(db, db.get_agent("boss"), first).startswith("Merged")
    assert runs(log) == 0 and detached == []
    assert pipeline.merge(db, db.get_agent("boss"), second).startswith("Merged")
    if last == "here":   # the gate ran on the merge itself
        assert runs(log) == 1 and milestone(db, "Both halves land").status == "passed"
    else:                # the milestone's own checkout checks it now
        assert [queued_position(argv) for argv in detached] == ["1"]


def test_integration_parts_merging_together_in_two_repos_still_start_the_check(
        db, repo, session, detached, tmp_path, monkeypatch):
    # Each repo's merge holds only its own lock: the attached part merges while
    # this one is in its gates, so this one looked while the other was pending.
    goal, part, log = session
    web, branch = attach_web(db, tmp_path, monkeypatch)
    goal(("Both halves land", ran(log, "a.txt")))
    a = part("feat-a", {"a.txt": "a\n"}, "Both halves land")
    part("feat-b", {"b.txt": "b\n"}, "Both halves land", in_repo=web, base=branch)
    real = tasks.on_merged

    def on_merged(db_, ws_):
        db.update_task("t-feat-b", state="merged")   # the other part landed meanwhile
        real(db_, ws_)

    monkeypatch.setattr(tasks, "on_merged", on_merged)

    assert pipeline.merge(db, db.get_agent("boss"), a).startswith("Merged")
    assert runs(log) == 0 and [queued_position(argv) for argv in detached] == ["1"]


@pytest.mark.variant("a check queued behind a running one must still start when it finishes")
def test_completing_check_queued_behind_a_running_check_starts_when_it_finishes(
        db, repo, session, detached, tmp_path, monkeypatch):
    goal, part, log = session
    web, branch = attach_web(db, tmp_path, monkeypatch)
    goal(("Web lands", append(log, "ran")), ("Other", append(log, "other")))
    b = part("feat-b", {"b.txt": "b\n"}, "Web lands", in_repo=web, base=branch)
    autopilot.set_checking(db, "boss", True)   # the supervisor's check of milestone 2 is under way

    assert pipeline.merge(db, db.get_agent("boss"), b).startswith("Merged")
    assert detached == []   # not dropped: queued

    monkeypatch.setattr(autopilot, "start_audit", lambda *a, **k: None)
    home = db.get_workspace(db.get_agent("boss").workspace_id)
    result = CliRunner().invoke(cli.app, ["_check-milestones", "boss", home.id, "--position", "2"],
                                catch_exceptions=False)
    assert result.exit_code == 0, result.output
    assert [queued_position(argv) for argv in detached] == ["1"]


@pytest.mark.variant("queued checks must not collapse into a check of every milestone")
def test_queued_checks_start_one_at_a_time_each_for_its_own_milestone(db, repo, session, detached, monkeypatch):
    # Three merges complete milestones 1-3 at once. Milestone 4 is an
    # integration milestone with a part still out: a check of "every
    # milestone" would run it early.
    goal, part, log = session
    goal(("One", "true"), ("Two", "true"), ("Three", "true"), ("Both halves land", "true"))
    home = db.get_workspace(db.get_agent("boss").workspace_id)
    for position in (1, 2, 3):
        autopilot.check_in_background(db, "boss", home, position, queue=True)
    assert [queued_position(argv) for argv in detached] == ["1"]   # one claim wins; the others queue

    monkeypatch.setattr(autopilot, "start_audit", lambda *a, **k: None)
    result = CliRunner().invoke(cli.app, ["_check-milestones", "boss", home.id, "--position", "1"],
                                catch_exceptions=False)
    assert result.exit_code == 0, result.output
    assert [queued_position(argv) for argv in detached] == ["1", "2"]   # the next one alone, 3 still queued


def test_a_check_that_outlived_its_claim_leaves_the_newer_one_its_session(db, repo, session, detached, monkeypatch):
    goal, part, log = session
    goal(("One", "true"), ("Two", "true"), ("Three", "true"))
    home = db.get_workspace(db.get_agent("boss").workspace_id)
    monkeypatch.setattr(autopilot, "start_audit", lambda *a, **k: None)
    now = [1000.0]
    monkeypatch.setattr(autopilot, "_clock", lambda: now[0])
    autopilot.check_in_background(db, "boss", home, 1, queue=True)
    now[0] += autopilot.CHECKING_TIMEOUT + 1   # the first helper runs on past its claim's lifetime
    autopilot.check_in_background(db, "boss", home, 2, queue=True)   # takes the session over
    autopilot.check_in_background(db, "boss", home, 3, queue=True)   # waits for that one
    first, second = detached

    def finish(argv):
        result = CliRunner().invoke(cli.app, argv[argv.index("_check-milestones"):], catch_exceptions=False)
        assert result.exit_code == 0, result.output

    finish(first)   # the stale one ends: the session stays the newer check's, 3 stays queued
    assert db.get_autopilot("boss").checking_since == now[0] and len(detached) == 2
    finish(second)
    assert [queued_position(argv) for argv in detached] == ["1", "2", "3"]


def test_milestone_check_that_leaves_the_file_it_relies_on_blocks_the_merge(db, repo, session):
    goal, part, log = session
    goal(("Made file", ran(log, "made.txt", make="made.txt")))
    ws = part("feat-a", {"app.py": "print('a')\n"}, "Made file")

    assert pipeline.merge(db, db.get_agent("boss"), ws).startswith("Not merged")
    assert runs(log) == 1 and db.merged_sha(ws.id) is None and not (repo / "made.txt").exists()


@pytest.mark.variant("Python bytecode created by the check must allow the merge in a repo without an ignore file")
def test_milestone_check_can_leave_python_bytecode(db, repo, session):
    goal, part, _ = session
    (repo / ".env").unlink()
    sh("git rm -q .gitignore && git commit -qm 'Remove ignore file'", repo)
    goal(("Compiles", py("import py_compile; py_compile.compile('app.py', doraise=True)")))
    ws = part("feat-a", {"app.py": "print('a')\n"}, "Compiles")

    result = pipeline.merge(db, db.get_agent("boss"), ws)

    assert db.merged_sha(ws.id) is not None, result
    assert milestone(db, "Compiles").passed_sha == git.out(["rev-parse", "HEAD"], repo)
    assert list((Path(ws.path) / "__pycache__").glob("*.pyc"))


@pytest.mark.variant("an attached-repo milestone must not be taken as current from a sha match")
def test_attached_milestone_with_a_matching_sha_is_revalidated_not_taken_as_current(
        db, repo, session, detached, tmp_path, monkeypatch):
    # Milestone 1 runs in the attached repo; a sha recorded there says nothing
    # about the session checkout, even when it happens to equal its new commit.
    monkeypatch.setattr(autopilot, "workspace_config", lambda *a, **k: RepoConfig(recheck="merge"))
    goal, part, log = session
    attach_web(db, tmp_path, monkeypatch)
    goal(("Web part", "true", "web"), ("Greeting file exists", ran(log, "greeting.txt")))
    web_part = milestone(db, "Web part")
    real = db.record_check

    def record_check(milestone_id, passed, output, sha=None, **kw):
        real(milestone_id, passed, output, sha, **kw)
        if milestone_id != web_part.id:   # the attached repo's last pass, at a commit of the same name
            real(web_part.id, True, "ok", sha)

    monkeypatch.setattr(db, "record_check", record_check)
    ws = part("feat-a", {"greeting.txt": "hi\n"}, "Greeting file exists")

    assert pipeline.merge(db, db.get_agent("boss"), ws).startswith("Merged")
    assert [queued_position(argv) for argv in detached] == ["2"]
    assert db.get_autopilot("boss").state != "auditing"


@pytest.mark.variant("a milestone passed at an older commit must be rechecked when the last one passes")
def test_final_milestone_after_one_passed_at_an_older_commit_has_its_goal_rechecked(
        db, repo, session, detached, monkeypatch):
    # Milestone 1 passed before this merge: whether it still does decides the
    # goal, so check_milestone's own run (which reuses 2's pass) settles it.
    monkeypatch.setattr(autopilot, "workspace_config", lambda *a, **k: RepoConfig(recheck="merge"))
    goal, part, log = session
    goal(("First", append(log, "first")),("Greeting file exists", ran(log, "greeting.txt")))
    db.record_check(milestone(db, "First").id, True, "ok", git.out(["rev-parse", "HEAD"], repo))
    ws = part("feat-a", {"greeting.txt": "hi\n"}, "Greeting file exists")

    assert pipeline.merge(db, db.get_agent("boss"), ws).startswith("Merged")

    assert milestone(db, "Greeting file exists").status == "passed"
    assert [queued_position(argv) for argv in detached] == ["2"]


@pytest.mark.parametrize("base_moves, expected_runs", [(False, 1), (True, 2)])
def test_slow_milestone_check_runs_before_the_lock_and_again_only_if_the_base_moved(
        db, repo, session, monkeypatch, base_moves, expected_runs):
    goal, part, log = session
    cmd = ran(log, "greeting.txt")
    goal(("Greeting file exists", cmd))
    ws = part("feat-a", {"greeting.txt": "hi\n"}, "Greeting file exists")
    db.set_check_duration(str(repo), cmd, 120.0)   # its last run took two minutes
    real_lock = pipeline.base_lock
    at_lock = []

    @contextmanager
    def watched(repo_root, base, wait=True):
        at_lock.append(runs(log))
        if base_moves:   # the session branch moved on while this merge waited for it
            (repo / "other.txt").write_text("x\n")
            sh("git add other.txt && git commit -qm other", repo)
        with real_lock(repo_root, base, wait):
            yield

    monkeypatch.setattr(pipeline, "base_lock", watched)

    assert pipeline.merge(db, db.get_agent("boss"), ws).startswith("Merged")
    assert at_lock == [1] and runs(log) == expected_runs
    assert milestone(db, "Greeting file exists").passed_sha == git.out(["rev-parse", "HEAD"], repo)


@pytest.mark.variant("queue order, not coverage: fails on base when the milestone check queues afresh under the base lock")
def test_milestone_check_keeps_the_merges_place_in_the_check_queue(db, repo, session, monkeypatch):
    # The merge holds the base lock from its repo checks through its milestone
    # check: a check run of that merge sent to the back of the queue (behind
    # every run that arrived meanwhile) holds up every other merge into the base.
    goal, part, log = session
    (repo / ".brindle" / "config.json").write_text(json.dumps(
        {"checks": [ran(log)], "review": False, "auto_merge_default_branch": True, "check_concurrency": 1}))
    sh("git commit -qam 'One repo check, one slot'", repo)
    goal(("Greeting file exists", ran(log, "greeting.txt")))
    ws = part("feat-a", {"greeting.txt": "hi\n"}, "Greeting file exists")
    real_lock, real_enqueue = pipeline.base_lock, gates._enqueue
    locked_at, places = [], []

    @contextmanager
    def watched(repo_root, base, wait=True):
        with real_lock(repo_root, base, wait):
            locked_at.append(time.time())
            yield

    def enqueue(queue, since, limit, **kwargs):
        places.append(since)
        return real_enqueue(queue, since, limit, **kwargs)

    monkeypatch.setattr(pipeline, "base_lock", watched)
    monkeypatch.setattr(gates, "_enqueue", enqueue)

    assert pipeline.merge(db, db.get_agent("boss"), ws).startswith("Merged") and runs(log) == 2
    # Both runs queued as of the merge's arrival, before it took the base lock.
    assert len(places) == 2 and len(set(places)) == 1 and places[0] <= locked_at[0]
