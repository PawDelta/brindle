"""The milestone merge gate (plan v_9a808e70f6d7, part 2): a branch whose
task serves a goal milestone runs that milestone's check, in full, on the
exact code that merges, under the base lock; a failure blocks the merge,
a pass is recorded at the merged commit. Runs the real ``pipeline.merge``
on real worktrees; the checks are tiny shell scripts that log each run."""
import json
import os
import time
from contextlib import contextmanager
from pathlib import Path

import pytest

from conftest import sh
from fast_repo import repo, repo_template  # noqa: F401
from brindle import autopilot, gates, git, pipeline, repos, workspaces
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
    (bin_dir / "pytest").write_text(f"#!/bin/sh\necho pytest >> {log}\n")
    (bin_dir / "pytest").chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")
    (repo / ".brindle").mkdir(exist_ok=True)
    (repo / ".brindle" / "config.json").write_text(json.dumps(
        {"checks": [], "review": False, "auto_merge_default_branch": True}))
    sh("git add .brindle/config.json && git commit -qm settings", repo)
    root = workspaces.adopt_root(db, str(repo))
    add(db, root, "boss", "interactive", "supervisor", status="processing")
    db.add_autopilot("boss")
    quiet_removal(monkeypatch)

    def goal(*milestones: tuple[str, str]) -> None:
        db.set_milestones("boss", [(title, check, None) for title, check in milestones])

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


def runs(log: Path) -> int:
    return len(log.read_text().splitlines()) if log.exists() else 0


def milestone(db, title):
    return next(m for m in db.milestones("boss") if m.title == title)


def test_failing_milestone_check_blocks_the_merge(db, repo, session):
    goal, part, log = session
    goal(("Greeting file exists", f"echo ran >> {log}; test -f greeting.txt"))
    ws = part("feat-a", {"app.py": "print('a')\n"}, "Greeting file exists")

    text = pipeline.merge(db, db.get_agent("boss"), ws)

    assert text.startswith("Not merged. ") and runs(log) == 1   # the pipeline treats it as a failed check
    assert db.merged_sha(ws.id) is None
    assert (repo / "app.py").read_text() == "print('hi')\n"
    assert milestone(db, "Greeting file exists").status != "passed"


def test_passing_milestone_check_merges_and_records_the_merged_sha(db, repo, session):
    goal, part, log = session
    goal(("Greeting file exists", f"echo ran >> {log}; test -f greeting.txt"))
    ws = part("feat-a", {"greeting.txt": "hi\n"}, "Greeting file exists")

    text = pipeline.merge(db, db.get_agent("boss"), ws)

    assert text.startswith("Merged") and runs(log) == 1
    m = milestone(db, "Greeting file exists")
    head = git.out(["rev-parse", "HEAD"], repo)
    assert (m.status, m.passed_sha, m.checked_sha) == ("passed", head, head)
    # Its only milestone passed: the goal moves on as check_milestone would move it (to its audit).
    assert db.get_autopilot("boss").state == "auditing"


def test_untracked_file_the_check_needs_is_not_recorded_as_passing_at_the_merge(db, repo, session):
    goal, part, log = session
    goal(("Fixture present", f"echo ran >> {log}; test -f fixture.txt"))
    ws = part("feat-a", {"app.py": "print('a')\n"}, "Fixture present")
    (Path(ws.path) / "fixture.txt").write_text("left lying here, never committed\n")

    pipeline.merge(db, db.get_agent("boss"), ws)

    assert not (repo / "fixture.txt").exists()
    assert milestone(db, "Fixture present").status != "passed"


def test_rejection_recorded_while_the_milestone_check_runs_blocks_the_merge(db, repo, session, monkeypatch):
    goal, part, log = session
    (repo / ".brindle" / "config.json").write_text(json.dumps(
        {"checks": [], "review": True, "auto_merge_default_branch": True}))
    sh("git commit -qam review", repo)
    cmd = f"echo ran >> {log}; test -f greeting.txt"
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


def test_milestone_check_runs_in_full_on_a_branch_that_changes_nothing_it_covers(db, repo, session):
    # A plain pytest check on a branch that changes only a README is skipped
    # by branch scoping; as a milestone gate it runs anyway.
    goal, part, log = session
    goal(("Tests pass", "pytest -q"))
    ws = part("feat-docs", {"README.md": "docs\n"}, "Tests pass")

    assert pipeline.merge(db, db.get_agent("boss"), ws).startswith("Merged")
    assert runs(log) == 1 and milestone(db, "Tests pass").status == "passed"


def test_integration_milestone_runs_only_when_its_last_part_merges(db, repo, session):
    goal, part, log = session
    goal(("Both halves land", f"echo ran >> {log}; test -f a.txt && test -f b.txt"))
    a = part("feat-a", {"a.txt": "a\n"}, "Both halves land")
    b = part("feat-b", {"b.txt": "b\n"}, "Both halves land")

    assert pipeline.merge(db, db.get_agent("boss"), a).startswith("Merged")
    assert runs(log) == 0 and milestone(db, "Both halves land").status != "passed"

    assert pipeline.merge(db, db.get_agent("boss"), b).startswith("Merged")
    assert runs(log) == 1 and milestone(db, "Both halves land").status == "passed"


@pytest.mark.parametrize("last", [
    pytest.param("here", marks=pytest.mark.variant("the other merge order: the attached part waits for the session repo's")),
    "attached",
])
def test_integration_milestone_across_repos_is_checked_when_its_last_part_merges_in_either(
        db, repo, session, tmp_path, monkeypatch, last):
    # The check runs in the session's repo; one part is there, the other in an
    # attached repo. The last part to merge triggers the check, wherever it is.
    goal, part, log = session
    monkeypatch.setattr(license, "has", lambda feature: feature == "multi_repo")
    web = tmp_path / "web"
    web.mkdir()
    (web / "app.py").write_text("print('web')\n")
    (web / ".brindle").mkdir()
    (web / ".brindle" / "config.json").write_text(json.dumps({"checks": [], "review": False}))
    sh("git init -q -b main && git add -A && git commit -qm init", web)
    branch = repos.attach(db, "boss", str(web), "web").branch
    detached = []
    monkeypatch.setattr(autopilot, "_detach", lambda argv: detached.append(list(argv)))
    goal(("Both halves land", f"echo ran >> {log}; test -f a.txt"))
    a = part("feat-a", {"a.txt": "a\n"}, "Both halves land")
    b = part("feat-b", {"b.txt": "b\n"}, "Both halves land", in_repo=web, base=branch)
    first, second = (b, a) if last == "here" else (a, b)

    assert pipeline.merge(db, db.get_agent("boss"), first).startswith("Merged")
    assert runs(log) == 0 and detached == []
    assert pipeline.merge(db, db.get_agent("boss"), second).startswith("Merged")
    if last == "here":   # the gate ran on the merge itself
        assert runs(log) == 1 and milestone(db, "Both halves land").status == "passed"
    else:                # the milestone's own checkout checks it now
        [argv] = detached
        assert "_check-milestones" in argv and argv[argv.index("--position") + 1] == "1"


@pytest.mark.parametrize("base_moves, expected_runs", [(False, 1), (True, 2)])
def test_slow_milestone_check_runs_before_the_lock_and_again_only_if_the_base_moved(
        db, repo, session, monkeypatch, base_moves, expected_runs):
    goal, part, log = session
    cmd = f"echo ran >> {log}; test -f greeting.txt"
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
