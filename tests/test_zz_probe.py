import subprocess

import pytest


def git(args, cwd):
    return subprocess.run(["git", "-c", "core.longpaths=true", *args], cwd=cwd, capture_output=True, text=True)


def test_probe(tmp_path):
    repo = tmp_path / "proj"
    repo.mkdir()
    git(["init", "-q", "-b", "main"], repo)
    git(["-c", "user.name=a", "-c", "user.email=a@b", "commit", "--allow-empty", "-q", "-m", "x"], repo)
    admin = git(["rev-parse", "--absolute-git-dir"], repo).stdout.strip()
    ok = bad = None
    report = [f"admin={admin!r} len={len(admin)}", git(["--version"], repo).stdout]
    for n in (20, 60, 90, 100, 120, 140, 160, 180, 200):
        name = "x" * n
        for layout in ("same", "sibling"):
            folder = (repo / ".brindle" / "worktrees" / name) if layout == "same" else (tmp_path / "wt" / name)
            p = git(["worktree", "add", "-q", "-b", f"b{layout}{n}", str(folder), "main"], repo)
            report.append(f"n={n} layout={layout} adminlen={len(admin) + 11 + n} folderlen={len(str(folder))} rc={p.returncode} {p.stderr.strip()[:80]}")
    pytest.fail("\n".join(report))
