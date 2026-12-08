"""Retention and selection of maps recorded by passing full checks."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from pathlib import Path
from threading import Barrier

import pytest
from coverage import CoverageData

from conftest import sh
from test_check_scope import quoted
from brindle import check_scope, coverage_map, git, workspaces


@contextmanager
def recording(repo, root, check, node):
    rec = coverage_map.Recording.start(str(repo), str(root), check, check)
    try:
        data = CoverageData(str(rec.data))
        data.set_context(f"{node}|run")
        data.add_lines({str(root / "mod.py"): [2]})
        data.write()
        yield rec
    finally:
        rec.discard()


def test_recordings_keep_a_bounded_history_of_ancestor_maps(repo, brindle_home, monkeypatch):
    monkeypatch.setattr(coverage_map, "MAX_MAPS_PER_REPO", 2)
    root = str(repo)
    check = "pytest -q"
    source = repo / "mod.py"
    source.write_text("def value():\n    return 1\n")
    sh("git add mod.py", repo)
    commits = []
    for message in ("first", "second", "third"):
        sh(f"git commit --allow-empty -qm {message}", repo)
        commit = git.head(repo)
        commits.append(commit)
        with recording(repo, repo, check, "tests/test_mod.py::test_value") as rec:
            assert rec.save(root, commit)

    assert coverage_map.load(root, check, repo)["commit"] == commits[2]
    sh(f"git switch --detach -q {commits[1]}", repo)
    assert coverage_map.load(root, check, repo)["commit"] == commits[1]
    sh(f"git switch --detach -q {commits[0]}", repo)
    assert coverage_map.load(root, check, repo) is None


@pytest.mark.variant("Concurrent saves can clobber a session's coverage even when sequential saves work")
def test_overlapping_session_recordings_preserve_both_maps(db, repo, monkeypatch):
    check = "pytest -q"
    scope = check_scope.CheckScope(coverage=True)
    (repo / "tests").mkdir()
    (repo / "tests/test_value.py").write_text("def test_a(): pass\n\ndef test_b(): pass\n")
    sh("git add tests && git commit -qm tests", repo)
    built_together = Barrier(2)
    build = coverage_map.build

    def overlapping_build(*args):
        data = build(*args)
        built_together.wait(5)
        return data

    monkeypatch.setattr(coverage_map, "build", overlapping_build)
    sessions = []
    with ExitStack() as stack, ThreadPoolExecutor(max_workers=2) as pool:
        for session in ("session-a", "session-b"):
            ws = workspaces.create(db, str(repo), session).workspace
            root = Path(ws.path)
            (root / "mod.py").write_text(f"def value():\n    return {session!r}\n")
            sh(f"git add mod.py && git commit -qm {session}", root)
            commit = git.head(root)
            node = f"tests/test_value.py::test_{session[-1]}"
            rec = stack.enter_context(recording(repo, root, check, node))
            sessions.append((ws, commit, node, rec))

        saves = [pool.submit(rec.save, ws.path, commit) for ws, commit, _, rec in sessions]
        for save in saves:
            assert save.result()

    for ws, commit, node, _ in sessions:
        (Path(ws.path) / "mod.py").write_text("def value():\n    return 'updated'\n")
        assert check_scope.command(ws, check, scope, (commit, ["mod.py"])) == f"{check} {quoted([node])}"
