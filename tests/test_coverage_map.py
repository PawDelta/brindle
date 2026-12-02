"""Retention and selection of maps recorded by passing full checks."""

from coverage import CoverageData

from conftest import sh
from brindle import coverage_map, git


def test_recordings_keep_a_bounded_history_of_ancestor_maps(repo, brindle_home, monkeypatch):
    monkeypatch.setattr(coverage_map, "MAX_MAPS_PER_REPO", 2)
    root = str(repo)
    check = "pytest -q"
    source = repo / "mod.py"
    source.write_text("VALUE = 1\n")
    sh("git add mod.py", repo)
    commits = []
    for message in ("first", "second", "third"):
        sh(f"git commit --allow-empty -qm {message}", repo)
        commit = git.head(repo)
        commits.append(commit)
        rec = coverage_map.Recording.start(root, root, check, check)
        try:
            data = CoverageData(str(rec.data))
            data.set_context("tests/test_mod.py::test_value|run")
            data.add_lines({str(source): [1]})
            data.write()
            assert rec.save(root, commit)
        finally:
            rec.discard()

    assert coverage_map.load(root, check, repo)["commit"] == commits[2]
    sh(f"git switch --detach -q {commits[1]}", repo)
    assert coverage_map.load(root, check, repo)["commit"] == commits[1]
    sh(f"git switch --detach -q {commits[0]}", repo)
    assert coverage_map.load(root, check, repo) is None
