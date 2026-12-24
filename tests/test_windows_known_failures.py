"""scripts/windows/known_failures.py: the ratchet each test-windows-part CI job ends with."""

import importlib.util
import json
import subprocess
import sys
import textwrap
from pathlib import Path
from types import SimpleNamespace

import pytest

SPEC = importlib.util.spec_from_file_location(
    "known_failures", Path(__file__).resolve().parents[1] / "scripts" / "windows" / "known_failures.py")
known_failures = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(known_failures)
TRIAGE = importlib.util.spec_from_file_location(
    "suite_triage_copy", Path(__file__).resolve().parents[1] / "scripts" / "windows" / "suite_triage.py")


def _results(folder: Path, tests: dict[str, str]) -> Path:
    """One suite_triage result file for tests/test_a.py with these outcomes."""
    folder.mkdir()
    (folder / "tests__test_a.py.json").write_text(json.dumps({
        "file": "tests/test_a.py", "exit": 1, "hung": [],
        "tests": {name: {"outcome": outcome, "seconds": 0} for name, outcome in tests.items()},
    }), encoding="utf-8")
    return folder


@pytest.mark.parametrize("listed, outcome, agrees", [
    ("", "failed", False),                                   # a failure that is not listed
    ("tests/test_a.py::test_x fails\n", "failed", True),     # a listed failure
    pytest.param("tests/test_a.py::test_x fails\n", "passed", False,       # a listed test that passes now
                 marks=pytest.mark.variant("the passes-now list is one comprehension line: a listed test that passes")),
    pytest.param("tests/test_a.py::test_gone fails\n", "passed", False,    # a listed test no longer in the suite
                 marks=pytest.mark.variant("the gone list is one comprehension line: a listed test with no result")),
])
def test_check_compares_a_run_with_the_list(tmp_path, listed, outcome, agrees):
    results = _results(tmp_path / "results", {"tests/test_a.py::test_x": outcome})
    known = tmp_path / "known.txt"
    known.write_text(known_failures.HEADER + listed, encoding="utf-8")

    assert (known_failures.check(results, known, tmp_path) == []) is agrees


BOTH_LISTED = "tests/test_a.py::test_x fails\ntests/test_b.py::test_y fails\n"


@pytest.mark.parametrize("listed, outcomes, code", [
    pytest.param(BOTH_LISTED, {"tests/test_a.py::test_x": "failed"}, 0, id="only-listed-failures"),
    pytest.param(BOTH_LISTED, {"tests/test_a.py::test_x": "failed", "tests/test_a.py::test_new": "failed"}, 1,
                 id="a-new-failure", marks=pytest.mark.variant(
                     "the same lines as a passing part: a verdict that passes every part would go unseen")),
    pytest.param("tests/test_deleted.py::test_z fails\n", {"tests/test_a.py::test_x": "passed"}, 1,
                 id="a-listed-file-is-deleted", marks=pytest.mark.variant(
                     "no part runs a deleted file: each must still name its lines, or none does")),
    pytest.param("", None, 1, id="no-result-for-its-file", marks=pytest.mark.variant(
        "a part that did not finish: judging only the results it has would pass it")),
])
def test_a_part_is_judged_on_its_own_files_alone(tmp_path, monkeypatch, listed, outcomes, code):
    """Part 1 of 2 runs test_a.py; test_b.py and its listed failure are part 2's to judge."""
    _suite(tmp_path, {"test_a.py": "", "test_b.py": ""})
    timings = tmp_path / "timings.json"
    timings.write_text(json.dumps({"seconds": {"tests/test_a.py": 2, "tests/test_b.py": 1}}), encoding="utf-8")
    results = tmp_path / "results"
    if outcomes is None:
        results.mkdir()
    else:
        _results(results, outcomes)
    known = tmp_path / "known.txt"
    known.write_text(known_failures.HEADER + listed, encoding="utf-8")
    monkeypatch.setattr(sys, "argv", ["known_failures.py", "check", str(results), "--part", "1/2",
                                      "--list", str(known), "--root", str(tmp_path), "--timings", str(timings)])

    assert known_failures.main() == code


def test_write_lists_tests_and_never_a_runs_own_failures(tmp_path):
    """A run's own id (pytest's exit, a hang no file has alone) is in no part's files: listed, every
    part would report it gone."""
    results = _results(tmp_path / "results", {"tests/test_a.py::test_x": "failed"})
    (results / "suite-run.json").write_text(json.dumps({"file": "suite-run", "tests": {
        "suite-run::<pytest exited 3>": {"outcome": "error"},
        "suite-run::<collection or exit>": {"outcome": "hung"}}}), encoding="utf-8")

    known_failures.write(results, tmp_path / "known.txt")

    assert known_failures.read(tmp_path / "known.txt") == {"tests/test_a.py::test_x": "fails"}


def test_a_listed_hang_is_left_out_of_the_run(tmp_path, monkeypatch):
    known = tmp_path / "known.txt"
    known.write_text("tests/test_a.py::test_hangs hangs\ntests/test_a.py::test_fails fails\n", encoding="utf-8")
    ids = tmp_path / "left-out.ids"
    ids.write_text(json.dumps(known_failures.left_out(known)), encoding="utf-8")
    events = tmp_path / "events"
    # A copy of its own: under suite_triage.py run, known_failures.suite_triage is the run's plugin.
    triage = importlib.util.module_from_spec(TRIAGE)
    TRIAGE.loader.exec_module(triage)
    monkeypatch.setenv(triage.LEAVE_OUT, str(ids))
    triage._PATH = str(events)
    items = [SimpleNamespace(nodeid="tests/test_a.py::test_hangs"), SimpleNamespace(nodeid="tests/test_a.py::test_fails")]

    triage.pytest_collection_modifyitems(items)

    assert [item.nodeid for item in items] == ["tests/test_a.py::test_fails"]
    assert json.loads(events.read_text(encoding="utf-8"))["outcome"] == "left-out"


def _suite(root: Path, files: dict[str, str]) -> None:
    """A tests/ folder of tiny generated test files for the real driver to run."""
    (root / "tests").mkdir()
    for name, body in files.items():
        (root / "tests" / name).write_text(textwrap.dedent(body), encoding="utf-8")


def _start_pids(results: Path) -> dict[str, int]:
    """Each test the shared run started, with the process that ran it."""
    return {event["test"]: event["pid"] for path in results.glob("shared.*.events*")
            for event in map(json.loads, path.read_text(encoding="utf-8").splitlines()) if event["event"] == "start"}


@pytest.mark.slow("starts real pytest runs, one with an xdist worker")
def test_shared_workers_results_reach_the_gate_one_per_test(tmp_path, monkeypatch):
    _suite(tmp_path, {
        "test_a.py": """
            import pytest
            def test_passes(): pass
            def test_fails(monkeypatch, tmp_path):      # a test that moves the events file: its failure still counts
                monkeypatch.setenv("BRINDLE_TRIAGE_EVENTS", str(tmp_path / "elsewhere"))
                assert False
            @pytest.mark.serial
            def test_serial(): pass
        """,
        "test_b.py": "def test_passes(): pass\n",
        "test_c.py": "import no_such_module\n",
    })
    # As this repo's pyproject.toml has it: a dist mode even in the runs without workers.
    (tmp_path / "pytest.ini").write_text("[pytest]\naddopts = --dist worksteal\n", encoding="utf-8")
    known = tmp_path / "known.txt"
    known.write_text("tests/test_a.py::test_fails fails\ntests/test_c.py file-does-not-import\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv(known_failures.suite_triage.LEAVE_OUT, "")      # run sets it: put back afterwards
    results = tmp_path / "results"

    known_failures.run(results, known, "1/1", stall=60, workers="1")

    assert known_failures.outcomes(results)[0] == {
        "tests/test_a.py::test_passes": None, "tests/test_a.py::test_fails": "fails",
        "tests/test_a.py::test_serial": None, "tests/test_b.py::test_passes": None,
        "tests/test_c.py": "file-does-not-import"}
    assert known_failures.check(results, known, tmp_path) == []
    pids = _start_pids(results)
    # Both files' tests in the one worker; the serial test in the run without workers.
    assert pids["tests/test_a.py::test_passes"] == pids["tests/test_b.py::test_passes"] != pids["tests/test_a.py::test_serial"]


@pytest.mark.slow("starts a real pytest run with two xdist workers")
@pytest.mark.variant("the scheduler runs in the pytest run's controller process, out of coverage's sight: "
                     "only two workers show a one-worker file kept off the second")
def test_a_one_worker_file_runs_all_its_tests_on_one_worker(tmp_path, monkeypatch):
    # In name order test_b's tests fill both workers' halves: worksteal would put them on both. Last in
    # name order, test_b must still be sent first, or its worker would run a test of test_a before it.
    _suite(tmp_path, {"test_a.py": "def test_one(): pass\ndef test_two(): pass\n",
                      "test_b.py": "".join(f"def test_{n}(): pass\n" for n in range(6))})
    (tmp_path / "pytest.ini").write_text("[pytest]\naddopts = --dist worksteal\n", encoding="utf-8")
    unlisted = tmp_path / "unlisted.txt"
    unlisted.write_text("", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv(known_failures.suite_triage.LEAVE_OUT, "")
    results = tmp_path / "results"

    known_failures.run(results, unlisted, "1/1", stall=60, workers="2", one_worker=frozenset({"tests/test_b.py"}))

    pids = _start_pids(results)
    pinned = {pid for test, pid in pids.items() if test.startswith("tests/test_b.py")}
    rest = {pid for test, pid in pids.items() if test.startswith("tests/test_a.py")}
    assert len(pids) == 8 and len(pinned) == 1 and not pinned & rest
    assert set(known_failures.outcomes(results)[0].values()) == {None}


@pytest.mark.parametrize("events, code, lost", [
    # A test that finished with no result recorded.
    ([{"event": "start", "test": "tests/test_a.py::test_x"}, {"event": "end", "test": "tests/test_a.py::test_x"}],
     0, "tests/test_a.py::test_x"),
    # (pytest failing with no failing test recorded: test_drive_keeps_the_worst_exit_code_of_its_runs.)
])
def test_shared_workers_results_fail_closed(tmp_path, events, code, lost):
    book = known_failures.suite_triage._Book(tmp_path, "shared", {}, 60)
    book.new_run().write_text("".join(json.dumps(e) + "\n" for e in events), encoding="utf-8")

    assert book.results(code, "suite-run")[lost]["outcome"] == "error"


@pytest.mark.slow("waits out the stall deadline of a real pytest run")
def test_a_slow_exit_after_the_session_finished_is_not_a_hang(tmp_path, monkeypatch):
    _suite(tmp_path, {"test_a.py": """
        import atexit, threading
        atexit.register(threading.Event().wait)     # the interpreter never exits, once the session has finished
        def test_passes(): pass
    """})
    unlisted = tmp_path / "unlisted.txt"
    unlisted.write_text("", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv(known_failures.suite_triage.LEAVE_OUT, "")
    results = tmp_path / "results"

    known_failures.run(results, unlisted, "1/1", stall=5, per_file=True)

    assert known_failures.outcomes(results)[0] == {"tests/test_a.py::test_passes": None}


@pytest.mark.slow("waits out the stall deadline of a real pytest run")
@pytest.mark.parametrize("one_worker", [
    pytest.param(frozenset(), id="worksteal", marks=pytest.mark.variant(
        "the scheduler every other part uses: the one-worker row runs the same driver lines with another scheduler")),
    pytest.param(frozenset({"tests/test_a.py"}), id="one-worker"),
])
def test_shared_workers_record_a_hang_and_the_tests_after_it_still_run(tmp_path, monkeypatch, real_process_table,
                                                                      one_worker):
    _suite(tmp_path, {
        "test_a.py": """
            import threading
            def test_first(): pass
            def test_hangs(): threading.Event().wait()
            def test_after(): pass
        """,
        "test_b.py": "def test_later(): pass\n",
    })
    unlisted = tmp_path / "unlisted.txt"
    unlisted.write_text("", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv(known_failures.suite_triage.LEAVE_OUT, "")
    results = tmp_path / "results"

    # One worker: the rest queue behind the hang.
    known_failures.run(results, unlisted, "1/1", stall=5, workers="1", one_worker=one_worker)

    assert known_failures.outcomes(results)[0] == {
        "tests/test_a.py::test_first": None, "tests/test_a.py::test_hangs": "hangs",
        "tests/test_a.py::test_after": None, "tests/test_b.py::test_later": None}
    listed = tmp_path / "known.txt"
    listed.write_text("tests/test_a.py::test_hangs hangs\n", encoding="utf-8")
    assert known_failures.check(results, listed, tmp_path) == []
    started = [event for path in results.glob("shared.*.events*")
               for event in map(json.loads, path.read_text(encoding="utf-8").splitlines())
               if event["event"] == "start" and event["test"] == "tests/test_a.py::test_hangs"]
    assert len(started) == 1        # stopped once, never handed to the worker that replaced it


# --- the driver's runs, scripted: what each pytest run writes, without starting one ----------------

A, B = "tests/test_a.py", "tests/test_b.py"


def _triage():
    """A copy of suite_triage of its own, to patch: under suite_triage.py run, known_failures.suite_triage is the run's plugin."""
    triage = importlib.util.module_from_spec(TRIAGE)
    TRIAGE.loader.exec_module(triage)
    return triage


def _ran(*tests: str) -> list[dict]:
    """The events of a run that collects ``tests`` and runs each to a pass."""
    return [{"event": "collected", "tests": list(tests)},
            *({"event": kind, "test": test, "outcome": "passed"} for test in tests for kind in ("start", "result", "end"))]


def _scripted(triage, monkeypatch, steps: list[tuple[list[str], list[dict], int, bool]]) -> None:
    """Stands in for the pytest runs _drive starts, in order: each step's targets, the events its run
    writes, its exit code and whether it ended by itself (False: stopped at the stall deadline)."""
    def start(command, env, **_):
        targets, events, code, ended = steps.pop(0)
        assert command[3:3 + len(targets)] == targets
        Path(env[triage.EVENTS]).write_text("".join(json.dumps(e) + "\n" for e in events), encoding="utf-8")
        return SimpleNamespace(pid=0, returncode=code, ended=ended)
    monkeypatch.setattr(triage, "subprocess", SimpleNamespace(Popen=start, DEVNULL=None, STDOUT=None))
    monkeypatch.setattr(triage, "_watch", lambda proc, book, run: proc.ended)


def test_drive_keeps_the_worst_exit_code_of_its_runs(tmp_path, monkeypatch):
    triage = _triage()
    _scripted(triage, monkeypatch, [
        # An INTERNALERROR after the first test, with no failing test recorded; the rerun of the rest passes.
        ([A, B], [{"event": "collected", "tests": [f"{A}::test_one", f"{B}::test_two"]}, *_ran(f"{A}::test_one")[1:]], 3, True),
        ([B], _ran(f"{B}::test_two"), 0, True),
    ])
    book = triage._Book(tmp_path, "shared", {}, 60)

    code = triage._drive(book, [A, B], None, None)

    assert book.results(code, triage.RUN_FILE)[f"{triage.RUN_FILE}::<pytest exited 3>"]["outcome"] == "error"


@pytest.mark.parametrize("a_alone, code, ended, blamed", [
    ([{"event": "collected", "tests": []}], -9, False, A),     # test_a's exit hangs when it runs alone too
    # Neither hangs alone: the shared run's own hang, never lost.
    pytest.param([{"event": "collected", "tests": []}, {"event": "finish", "top": True, "exitstatus": 5}], 5, True,
                 "suite-run", marks=pytest.mark.variant("each probe ends cleanly: the common case of a hang no file has alone")),
    # test_a alone breaks before collecting, some other way: that reproduces nothing, the shared hang stands.
    pytest.param([], 1, True, "suite-run", marks=pytest.mark.variant(
        "PR 653 review: a probe that crashed before collecting was blamed and the shared hang was lost")),
])
def test_a_shared_exit_hang_names_a_file(tmp_path, monkeypatch, a_alone, code, ended, blamed):
    triage = _triage()
    session_ends = [{"event": "collected", "tests": []}, {"event": "finish", "top": True, "exitstatus": 5}]
    _scripted(triage, monkeypatch, [
        ([A, B], _ran(f"{A}::test_one", f"{B}::test_two"), -9, False),      # every test ran; the session hangs
        ([A], a_alone, code, ended),
        ([B], session_ends, 5, True),
    ])
    start, skipped = triage.subprocess.Popen, []
    triage.subprocess.Popen = lambda command, env, **kw: skipped.append(
        json.loads(Path(env[triage.SKIPS]).read_text(encoding="utf-8"))) or start(command, env, **kw)
    book = triage._Book(tmp_path, "shared", {}, 60)

    triage._drive(book, [A, B], None, None)

    assert book.blamed == [blamed + triage.WHOLE_FILE]
    # The probes run every test of their file: a passing test may be what hangs the exit (PR 653 review).
    assert not {f"{A}::test_one", f"{B}::test_two"} & {test for skips in skipped[1:] for test in skips}


def test_a_stalled_run_whose_tree_cant_be_read_is_stopped_by_its_handle_and_never_waited_on_unbounded(
        tmp_path, monkeypatch):
    """PR 653 review: a stop that failed (the process list unreadable) was followed by proc.wait() with
    no deadline while the run was still alive."""
    triage = _triage()
    clock = SimpleNamespace(now=0.0)
    monkeypatch.setattr(triage, "time", SimpleNamespace(monotonic=lambda: clock.now))
    monkeypatch.setattr(triage, "_stop", lambda pid, root: False)
    book = triage._Book(tmp_path, "shared", {}, 5)
    run = book.new_run()
    run.write_text(json.dumps({"event": "collected", "tests": []}) + "\n", encoding="utf-8")

    class Alive:
        """A run that never exits by itself; killing it by its handle ends it."""
        pid, returncode, killed = 0, None, False

        def kill(self):
            self.killed = True

        def wait(self, *seconds):
            assert seconds, "an unbounded wait on a live run"
            clock.now += seconds[0]
            if self.killed:
                self.returncode = -9
                return -9
            raise subprocess.TimeoutExpired("pytest", seconds[0])

    proc = Alive()
    assert triage._watch(proc, book, run) is False
    assert proc.killed


@pytest.mark.variant("the startup grace is one max() on the deadline line every _watch runs: only a slow start shows it")
def test_a_slow_start_is_not_taken_for_a_stall(tmp_path, monkeypatch):
    triage = _triage()
    clock = SimpleNamespace(now=0.0)
    monkeypatch.setattr(triage, "time", SimpleNamespace(monotonic=lambda: clock.now))
    stopped = []
    monkeypatch.setattr(triage, "_stop", lambda pid, root: stopped.append(pid) or True)
    book = triage._Book(tmp_path, "shared", {}, 5)
    run = book.new_run()

    class Starting:
        """A pytest run that writes its first event 30 seconds in, well past the stall, and ends a second later."""
        pid, returncode = 0, None

        def wait(self, *seconds):
            if not seconds:
                return self.returncode
            clock.now += seconds[0]
            if clock.now >= 31:
                self.returncode = 0
                return 0
            if clock.now >= 30:
                run.write_text(json.dumps({"event": "collect"}) + "\n", encoding="utf-8")
            raise subprocess.TimeoutExpired("pytest", seconds[0])

    assert triage._watch(Starting(), book, run) is True
    assert stopped == []
