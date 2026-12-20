import pytest

from brindle import autopilot, pr_check

from test_autopilot import root  # noqa: F401  (fixture)


def test_run_shows_checks_stage_only_while_running_and_returns_result(db, root):  # noqa: F811
    seen = []

    def runner(argv, cwd):
        seen.append(autopilot.goal_activity(db, "boss")["stage"])
        return (1, "boom\nFAILED x") if "check_new_tests.py" in argv[-3] else (0, "ok\n3 passed")

    result = pr_check.run(db, "boss", "/x", runner=runner)
    assert seen and set(seen) == {"checks"}
    assert autopilot.goal_activity(db, "boss")["stage"] != "checks"
    assert not result.passed
    assert [s.name for s in result.steps] == ["suite", "serial", "new tests"]
    assert "FAILED x" in result.render()


def test_checks_mark_cleared_when_a_step_crashes(db, root):  # noqa: F811
    def runner(argv, cwd):
        raise RuntimeError("no uv")

    try:
        pr_check.run(db, "boss", "/x", runner=runner)
    except RuntimeError:
        pass
    assert db.get_autopilot("boss").checking_since is None


def test_overlapping_run_is_refused_and_leaves_the_running_one_marked(db, root):  # noqa: F811
    inner = []

    def runner(argv, cwd):
        try:
            pr_check.run(db, "boss", "/x", runner=lambda a, c: (0, ""))
        except pr_check.Busy:
            inner.append(autopilot.goal_activity(db, "boss")["stage"])
        return 0, ""

    pr_check.run(db, "boss", "/x", runner=runner)
    assert inner and set(inner) == {"checks"}
    assert db.get_autopilot("boss").checking_since is None


def test_mark_stays_live_past_the_checking_timeout(db, root, monkeypatch):  # noqa: F811
    import threading
    import time

    clock = [time.time()]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    monkeypatch.setattr(pr_check, "BEAT", 0.01)
    beat = threading.Event()
    real = pr_check._Mark.refresh

    def refresh(self, conn):
        real(self, conn)
        beat.set()

    monkeypatch.setattr(pr_check._Mark, "refresh", refresh)
    seen = []

    def runner(argv, cwd):
        clock[0] += autopilot.CHECKING_TIMEOUT + 100   # a run longer than the timeout
        beat.clear()
        beat.wait()
        seen.append(autopilot.checking(db.get_autopilot("boss")))
        return 0, ""

    pr_check.run(db, "boss", "/x", runner=runner)
    assert seen and all(seen)



def _write(repo, path, text="x\n"):
    (repo / path).parent.mkdir(parents=True, exist_ok=True)
    (repo / path).write_text(text)


def _docs_only(repo):
    _write(repo, "docs/guide.md")
    _write(repo, "README.md")


def _license_text(repo):   # a .txt a build script reads is no documentation
    _write(repo, "licenses/MIT.txt")


def _source_reverted_locally(repo):   # the committed code change still counts
    _write(repo, "README.md")
    _write(repo, "src/pkg/mod.py", "x = 1\n")
    return lambda: (repo / "src/pkg/mod.py").unlink()


@pytest.mark.parametrize("change, steps", [
    pytest.param(_docs_only, ["new tests"], marks=pytest.mark.variant("the docs-only skip itself")),
    pytest.param(_license_text, ["suite", "serial", "new tests"],
                 marks=pytest.mark.variant("a non-markup suffix outside the code dirs is no doc")),
    pytest.param(_source_reverted_locally, ["suite", "serial", "new tests"],
                 marks=pytest.mark.variant("a local revert can't hide a committed code change")),
])
def test_only_a_docs_only_branch_skips_the_pytest_steps(db, root, repo, change, steps):  # noqa: F811
    from brindle import git

    after = change(repo)
    git.run(["add", "-A"], repo)
    git.run(["commit", "-qm", "change"], repo)
    if after:
        after()
    result = pr_check.run(db, "boss", str(repo), runner=lambda argv, cwd: (0, "ok"))
    assert [s.name for s in result.steps] == steps


def test_a_code_commit_landing_mid_run_gets_the_full_steps(db, root, repo):  # noqa: F811
    from brindle import git

    _docs_only(repo)
    git.run(["add", "-A"], repo)
    git.run(["commit", "-qm", "docs"], repo)
    ran = []

    def runner(argv, cwd):
        if not ran:   # the branch gains a code commit while the abbreviated run is under way
            _write(repo, "src/pkg/mod.py", "x = 1\n")
            git.run(["add", "-A"], repo)
            git.run(["commit", "-qm", "code"], repo)
        ran.append(argv)
        return 0, "ok"

    result = pr_check.run(db, "boss", str(repo), runner=runner)
    assert [s.name for s in result.steps] == ["suite", "serial", "new tests"]


def test_a_checkout_switch_during_the_recheck_gets_the_full_steps(db, root, repo, monkeypatch):  # noqa: F811
    from brindle import git

    _docs_only(repo)
    git.run(["add", "-A"], repo)
    git.run(["commit", "-qm", "docs"], repo)
    real, listings = git.paths, []

    def paths(args, cwd):
        if args[0] == "ls-files":
            listings.append(args)
            if len(listings) == 2:   # the recheck: a code commit lands after its diffs, before its listing
                _write(repo, "src/pkg/mod.py", "x = 1\n")
                git.run(["add", "-A"], repo)
                git.run(["commit", "-qm", "code"], repo)
        return real(args, cwd)

    monkeypatch.setattr(pr_check.git, "paths", paths)
    result = pr_check.run(db, "boss", str(repo), runner=lambda argv, cwd: (0, "ok"))
    assert [s.name for s in result.steps] == ["suite", "serial", "new tests"]
