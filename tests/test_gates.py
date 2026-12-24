import importlib.util
import json
import os
import threading
from pathlib import Path

import pytest

from conftest import sh
from portable import py
from brindle import autopilot, check_share, codemap, config, gates, pidctl, spawn, workspaces
from brindle.db import Agent

# The machine's own readers, before conftest's fakes take their place.
read_processes, read_available = check_share.process_memory, spawn.available_memory


def _script(name):
    """A fresh load of ``scripts/<name>.py``."""
    path = Path(__file__).resolve().parent.parent / f"scripts/{name}.py"
    spec = importlib.util.spec_from_file_location(f"{name}_for_gates", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("workspace_env", [
    pytest.param({}, marks=pytest.mark.variant("a repo with two slots still draws from the host CPU budget")),
    pytest.param({"PYTEST_XDIST_AUTO_NUM_WORKERS": "9", "BRINDLE_CHECK_CPUS": "9", "VITEST_MAX_WORKERS": "9"},
                 marks=pytest.mark.variant("workspace values cannot override the gate's worker caps")),
])
def test_check_cpu_share_uses_host_budget(db, repo, monkeypatch, workspace_env):
    (repo / ".brindle").mkdir()
    (repo / ".brindle" / "config.json").write_text(json.dumps({"check_concurrency": 2}))
    ws = workspaces.adopt_root(db, str(repo))
    monkeypatch.setattr(config.os, "cpu_count", lambda: 18)
    monkeypatch.setattr(config, "_memory_gb", lambda: 32)
    monkeypatch.setattr(spawn, "_check_load", lambda: 4.0)
    monkeypatch.setenv("VITEST_MAX_WORKERS", "18")
    check = py("import os; print(*(os.getenv(k) for k in "
               "('PYTEST_XDIST_AUTO_NUM_WORKERS', 'BRINDLE_CHECK_CPUS', 'VITEST_MAX_WORKERS')))")

    ok, output = gates.run_checked(db, ws, check, workspace_env, 30, full=True)

    assert ok and output.splitlines()[-1] == "5 5 5", output


@pytest.mark.variant("an unlimited repo must still wait when the host's check slots are occupied")
def test_check_cpu_share_caps_admission_when_repo_disables_its_limit(db, repo, monkeypatch):
    (repo / ".brindle").mkdir()
    (repo / ".brindle" / "config.json").write_text(json.dumps({"check_concurrency": 0}))
    ws = workspaces.adopt_root(db, str(repo))
    monkeypatch.setattr(config, "host_check_concurrency", lambda: 1)

    with gates._check_slot(1), pytest.raises(gates.Abandoned, match="^slot$"):
        gates.run_checked(db, ws, py("pass"), {}, 30, cancel=lambda: True, full=True)


def test_pre_pr_on_a_tree_that_passed_in_full_runs_nothing_again(db, repo, monkeypatch):
    """The scoped run before a PR reuses the full pass the same tree already
    has (here from a gate run), rather than running its narrower command."""
    cmd = "uv run pytest -q"
    for name, text in {".brindle/config.json": json.dumps({"checks": [cmd], "scoped_checks": "infer"}),
                       "src/pkg/__init__.py": "", "src/pkg/mod.py": "X = 1\n",
                       "tests/test_mod.py": "from pkg import mod\n"}.items():
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_text(text)
    sh("git add -A && git commit -qm base && git push -q origin main", repo)
    ws = workspaces.create(db, str(repo), "sess").workspace
    (Path(ws.path) / "src/pkg/mod.py").write_text("X = 2\n")
    sh("git commit -qam work", Path(ws.path))
    monkeypatch.setattr(codemap, "graph_path", lambda target: None)
    commands = []
    monkeypatch.setattr(autopilot, "run_check", lambda c, cwd, env, timeout: (commands.append(c), (True, ""))[1])

    assert gates.run_checked(db, ws, cmd, {}, 30, full=True)[0]
    for _ in range(2):
        with gates.pr_checked(db, ws):
            pass
    assert commands == [cmd]


@pytest.mark.variant("a self-narrowed worker check receives BRINDLE_CHANGED_FILES and must not satisfy a full run")
def test_self_narrowed_worker_check_does_not_satisfy_full_run_on_same_tree(db, repo, monkeypatch):
    """A non-pytest check receives BRINDLE_CHANGED_FILES on a worker branch and
    can narrow itself; its pass must not populate the full-run tree cache key."""
    cmd = "check-script --scoped"
    (repo / ".brindle").mkdir(exist_ok=True)
    (repo / ".brindle" / "config.json").write_text(json.dumps({"checks": [cmd]}))
    (repo / "a.txt").write_text("v1\n")
    sh("git add -A && git commit -qm base", repo)
    ws = workspaces.create(db, str(repo), "feat").workspace
    db.add_agent(Agent("w1", ws.id, "developer", "claude", None, "assign", "done", "@0", None, 1.0))
    (Path(ws.path) / "a.txt").write_text("v2\n")
    sh("git commit -qam work", Path(ws.path))

    seen = []

    def fake_run(c, cwd, env, timeout, cancel=None):
        seen.append(env.get("BRINDLE_CHANGED_FILES"))
        return (True, "scoped ok") if "BRINDLE_CHANGED_FILES" in env else (False, "full fail")

    monkeypatch.setattr(autopilot, "run_check", fake_run)
    assert gates.run_checked(db, ws, cmd, {}, 30)[0]
    ok, _ = gates.run_checked(db, ws, cmd, {}, 30, full=True)
    assert not ok
    assert seen == ["a.txt", None]


@pytest.mark.parametrize("output, recorded", [
    pytest.param("$ suite\nno tests ran in 0.02s", False,
                 marks=pytest.mark.variant("pytest collected nothing and the exit 5 was passed over")),
    pytest.param("$ suite\n=== 12 deselected, 1 warning in 0.30s ===", False,
                 marks=pytest.mark.variant("a filter left none, in pytest's banner form with a warning")),
    pytest.param("$ suite\n3 passed, 12 deselected in 4.00s", True,
                 marks=pytest.mark.variant("a run that deselected some tests still did work")),
])
def test_slow_baseline_is_not_taken_from_a_run_that_did_no_work(db, repo, monkeypatch, output, recorded):
    ws = workspaces.create(db, str(repo), "feat").workspace
    db.set_check_duration(ws.repo_root, "suite", 600.0, ws.branch)
    monkeypatch.setattr(autopilot, "run_check", lambda c, cwd, env, timeout: (True, output))
    monkeypatch.setattr(gates, "_watch_slow", lambda *a: None)

    assert gates.run_checked(db, ws, "suite", {}, 30)[0]

    assert (db.check_duration(ws.repo_root, "suite") != 600.0) is recorded
    assert (db.branch_check_duration(ws.repo_root, ws.branch, "suite") != 600.0) is recorded


@pytest.mark.parametrize("selected", [
    pytest.param([], marks=pytest.mark.variant("nothing to run: the output must tell the gate so")),
    pytest.param(["tests/test_a.py::test_t"],
                 marks=pytest.mark.variant("changed tests were repeated: their duration is a real one")),
])
def test_slow_baseline_new_tests_script_says_when_nothing_was_in_scope(monkeypatch, capsys, selected):
    check = _script("check_new_tests")
    monkeypatch.setattr(check, "new_tests", lambda base: {})
    monkeypatch.setattr(check, "selected_python", lambda base, added: selected)
    monkeypatch.setattr(check, "changed_vitest", lambda base: [])
    monkeypatch.setattr(check, "flaky_python", lambda chosen, first_run: {})

    assert check.main(["--scoped", "--base", "x"]) == 0

    assert gates.did_no_work(capsys.readouterr().out) is (not selected)


def test_slow_baseline_is_not_taken_from_a_skipped_repo_check(monkeypatch, capsys):
    check = _script("repo_check")
    monkeypatch.setenv("BRINDLE_BASE_BRANCH", "main")
    monkeypatch.setattr(check, "unchanged", lambda paths: True)

    assert check.app_unit() == 0

    assert gates.did_no_work(capsys.readouterr().out)


@pytest.mark.parametrize("branch, repo_wide, warning_after", [
    pytest.param(600.0, "same-run", 1200.0, id="latest-local",
                 marks=pytest.mark.variant("One branch write also updates the repo row and must warn at local speed")),
    pytest.param(600.0, 600.0, 1800.0, id="equal-foreign",
                 marks=pytest.mark.variant("A different branch can take exactly as long as the local run")),
    pytest.param(5.0, 600.0, 1800.0,
                 marks=pytest.mark.variant("a quick run on the branch must not hide the repo-wide duration")),
    pytest.param(600.0, 5.0, 1200.0,
                 marks=pytest.mark.variant("a quick run elsewhere must not hide the branch's own duration")),
    pytest.param(601.0, 600.0, 1800.0, id="slightly-longer-branch-run",
                 marks=pytest.mark.variant("a slightly longer branch run must not cut the warning delay")),
    pytest.param(600.0, None, 1200.0,
                 marks=pytest.mark.variant("a branch run can set the threshold by itself")),
    pytest.param(None, 600.0, 1800.0,
                 marks=pytest.mark.variant("a repo-wide run can set the threshold by itself")),
])
def test_slow_baseline_uses_the_later_warning_threshold(db, repo, monkeypatch, branch, repo_wide, warning_after):
    ws = workspaces.create(db, str(repo), "feat").workspace
    monkeypatch.setattr("brindle.db.time.time", lambda: 1_000_000.0)
    if branch is not None:
        db.set_check_duration(ws.repo_root, "suite", branch, ws.branch)
    if repo_wide is None:
        # Recording a branch run also updates the repo-wide value.
        with db.tx() as conn:
            conn.execute("DELETE FROM check_durations WHERE repo_root = ? AND command = ?", (ws.repo_root, "suite"))
    elif repo_wide != "same-run":
        db.set_check_duration(ws.repo_root, "suite", repo_wide, "other")
    monkeypatch.setattr(autopilot, "run_check", lambda c, cwd, env, timeout: (True, "ok"))
    warnings = []

    class FakeTimer:
        def __init__(self, interval, callback, args):
            self.interval = interval

        def start(self):
            warnings.append(self.interval)

        def cancel(self):
            pass

    monkeypatch.setattr(gates.threading, "Timer", FakeTimer)
    assert gates.run_checked(db, ws, "suite", {}, 3600)[0]

    assert warnings == [warning_after]


@pytest.mark.parametrize("load, mentioned", [
    pytest.param(37.0, True, marks=pytest.mark.variant("a loaded machine is named as the likely cause")),
    pytest.param(1.0, False, marks=pytest.mark.variant("a quiet machine is not blamed")),
])
def test_slow_baseline_warning_mentions_the_load_average_when_it_is_high(db, repo, monkeypatch, load, mentioned):
    ws = workspaces.create(db, str(repo), "feat").workspace
    sent = []
    monkeypatch.setattr(gates, "supervisor_id", lambda db_, ws_: "boss")
    monkeypatch.setattr(gates, "tell", lambda db_, to_id, text: sent.append(text))
    monkeypatch.setattr(os, "getloadavg", lambda: (load, load, load), raising=False)
    monkeypatch.setattr(spawn, "_cores", lambda: 8)

    gates._report_slow(db.path, ws, "suite", 600.0, 1200.0, 3600)

    [msg] = sent
    assert ("load average" in msg) is mentioned


def test_a_checks_next_run_is_sized_by_the_moving_average_of_its_last(db, repo, monkeypatch):
    ws = workspaces.adopt_root(db, str(repo))
    cmd, start = py("pass"), spawn.start
    lines = (cmd, spawn.shell_line(cmd))     # as run_check starts it here, and on Windows
    pids, looked, mib = [], threading.Event(), 2**20
    left, admitted, live = [], [], []        # left: the MiB each look still to come sees

    def start_check(argv, **kwargs):     # the check ends only once every look was taken
        proc = start(argv, **kwargs)
        if argv in lines:
            admitted.extend(ticket.memory / mib for ticket in check_share.running_tickets())
            pids[:] = [proc.pid]
            finish = proc.communicate

            def communicate(**kw):
                looked.wait(10)
                live.extend((ticket.memory / mib, ticket.used / mib) for ticket in check_share.running_tickets())
                return finish(**kw)

            monkeypatch.setattr(proc, "communicate", communicate)
        return proc

    def look():
        if not left:
            looked.set()
            return {}
        [pid], part = pids, left.pop(0) * mib // 15
        return {pid: (1, pid, part),
                901: (pid, pid, 8 * part), 902: (901, 902, 4 * part),   # a child, and its child in a group of its own
                903: (1, pid, 2 * part),                                # one whose parent ended
                904: (1, 904, 9000 * mib)}                              # someone else's

    def run(samples):
        if (sampler := getattr(check_share, "_sampler", None)) is not None:
            sampler.join(10)     # the last run's: it must not take this one's looks
        looked.clear()
        left[:] = samples
        assert gates._run_queued(db, ws, cmd, {}, 30)[0]

    monkeypatch.setattr(spawn, "start", start_check)
    monkeypatch.setattr(check_share, "process_memory", look)
    monkeypatch.setattr(check_share, "MEMORY_SAMPLE_SECONDS", 0)
    monkeypatch.setattr(check_share, "worker_width", lambda *args: (1.0, 1))
    db.set_check_memory(ws.repo_root, cmd, 1000 * mib, 1)
    run([3000] * 20)     # 20 looks, 3 seconds apart, are one half-life
    run([750] * 20)
    run([])
    assert admitted == pytest.approx([1000, 2000, 1375], abs=0.01)
    assert live[0] == pytest.approx((2000, 3000), abs=0.01)     # what other processes read while it runs


def test_memory_readers_see_this_machine():
    processes = read_processes()
    if pidctl.WINDOWS:
        assert processes == {}     # it has no reader: runs keep the sizes they reserved
    else:
        parent, _, resident = processes[os.getpid()]
        assert parent == os.getppid() and resident > 2**20
    assert 0 < read_available() < config._memory_gb() * 2**30


@pytest.mark.parametrize("slot, legacy, approves", [("", True, True)])
def test_same_slot_approval_supersedes_after_reviewers_are_deleted(db, repo, monkeypatch,
                                                                slot, legacy, approves):
    ws = workspaces.adopt_root(db, str(repo))
    sha = gates.head(ws)
    for rid, started, recorded, approved in (("old", 1, 2, False), ("new", 3, 4, True)):
        db.add_agent(Agent(
            id=rid, workspace_id=ws.id, profile="reviewer", provider="codex",
            parent_id=None, mode="review", status="done", tmux_window="", result=None, created_at=started,
        ))
        db.update_agent(rid, review_slot="" if rid == "old" else slot)
        monkeypatch.setattr("brindle.db.time.time", lambda: recorded)
        db.add_review(ws.id, sha, rid, approved, "")
    if legacy:
        db.conn.execute("ALTER TABLE reviews DROP COLUMN review_slot")
        db.conn.execute("ALTER TABLE reviews DROP COLUMN reviewer_created_at")
        db._migrate()
    for rid in ("old", "new"):
        db.delete_agent(rid)
    review = gates.verdict(db, ws.id, sha)
    assert bool(review.approved) is approves
