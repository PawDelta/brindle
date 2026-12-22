"""The milestone merge gate (plan v_9a808e70f6d7, part 2): a branch whose
task serves a goal milestone runs that milestone's check, in full, on the
exact code that merges, under the base lock; a failure blocks the merge,
a pass is recorded at the merged commit. Runs the real ``pipeline.merge``
on real worktrees; the checks are tiny commands that log each run (``ran``), written so cmd.exe runs them too."""
import json
import os
import time
from contextlib import contextmanager
from pathlib import Path

import pytest
from typer.testing import CliRunner

from conftest import sh
from fast_repo import repo, repo_template  # noqa: F401
from portable import append, py
from brindle import agents, autopilot, cli, gates, git, pipeline, repos, tasks, workspaces
from brindle.config import RepoConfig
from brindle.db import Task
from brindle.pro import license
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
