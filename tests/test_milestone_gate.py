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
from brindle import git, pipeline, workspaces
from brindle.db import Task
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

    def part(branch: str, files: dict[str, str], title: str):
        ws = worktree(db, repo, branch, files=files)
        worker = f"w-{branch}"
        add(db, ws, worker, "assign", parent="boss", status="processing", result="done")
        t = Task(id=f"t-{branch}", repo_root=str(repo), agent_id=worker, caller_id="boss",
                 caller_ws_id=root.id, profile="developer", task_text=branch, mode="assign", isolate=1,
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
