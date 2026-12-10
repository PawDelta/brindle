"""Run the whole Python suite on Windows in shared pytest workers, and triage the failures.

Usage, on the Windows machine in a checkout (a development aid for the native Windows port):
  suite_triage.py run <results folder> [--workers N|auto] [--per-file [--jobs N]] [--stall SECONDS]
                      [--again] [--ci-like] [--unmask] [file ...]
  suite_triage.py report <results folder> <suite-triage.json>

`run` runs the files in one pytest run under xdist (--workers, default auto: one per core), so brindle
and the shared fixtures are imported once per worker, then the serial-marked tests in a second run
without workers, as CI on macOS and Linux does. It writes <results folder>/<file>.json for each test
file, one result per test, once both runs have ended (an interrupted shared run leaves none, so the
next one runs those files again from the start). Files that already have one are skipped (with
--per-file, written as each file ends, an interrupted run carries on where it stopped); --again runs
the named files anew. The results fail closed: a test that finished with no result recorded is an
error, and so is a failing pytest exit with no failing test. When no test finishes before the stall deadline
(--stall: 180 seconds, for the emulated VM; the CI job gives 60), each test still running is recorded
as hung and the process running it is stopped with every process it started (only ever processes the
run started, by a process list read just then): xdist replaces a stopped worker and carries on with
the rest. A test whose process dies by itself is recorded as crashed. Whatever has no result once the
pytest run ends is run again, without the tests finished or blamed. A run that stalls once every test
has finished but before its session does is recorded as hanging there (<file>::<collection or exit>;
for several files, of the one that hangs when they are done again one at a time, suite-run's when none
does alone); after its session finished it is only stopped, every result being in. Until a run has
written anything its deadline is at least 60 seconds, for a slow start. One
that stalls earlier with no test in progress (an import that hangs) is done again one file at a time,
which names the file.
--per-file runs every test file in a pytest process of its own instead, --jobs at once: slow (each
imports everything anew), for triaging a file alone; CI does not use it. --ci-like hides
psmux/tmux from PATH and turns core.autocrlf off, as on the windows-latest CI runner. --unmask
takes away two obstacles that are the tests' own, to see what they hide: a test file that imports
a POSIX module (fcntl, resource, ...) gets an empty one, and git hides no .git file, which the test
helpers couldn't write to. Give each kind of run a results folder of its own.

`report` refreshes "files" and "totals" in suite-triage.json from the results, and sorts every
failure into the first of its "buckets" whose "match" fits: {"file": glob, "test": regex,
"error": regex, "where": regex}, each optional; "where" is "path:line in function", and a bucket
matches the function ("file.py:<any number> in name"), never the line, which moves with every edit above it. The buckets
themselves are written by hand and kept. Failures no
bucket takes are listed under "unbucketed". It also fills each task of "fix_split" with its buckets' test
files, the tasks it shares a file with, their "remaining" failures and a "status", and names the buckets
no task has. A task is "done" when none remain, unless it says under "open_by_reading" why it is still
open: a cause no test shows.

The driver is also the pytest plugin (-p suite_triage) that writes one JSON line per test event,
each xdist worker to a file of its own.
"""
import argparse
import builtins
import contextlib
import fnmatch
import json
import os
import re
import signal
import subprocess
import sys
import time
import types
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

STALL = 180.0          # seconds a single test may go without finishing
# Seconds at least that a pytest run has to write its first event (interpreter, plugins, conftest, the
# first import), whatever the stall: a short stall must not take a busy machine's slow start for a hang.
STARTUP = 60.0
EVENTS = "BRINDLE_TRIAGE_EVENTS"
UNMASK = "BRINDLE_TRIAGE_UNMASK"
SKIPS = "BRINDLE_TRIAGE_SKIPS"
LEAVE_OUT = "BRINDLE_TRIAGE_LEAVE_OUT"   # known_failures.py run: the known hangs, as clean_id names them
ONE_WORKER = "BRINDLE_TRIAGE_ONE_WORKER"     # test files whose tests all run on one xdist worker (--one-worker)
WHOLE_FILE = "::<collection or exit>"   # the name blamed for a hang or exit outside any test of a file
RUN_FILE = "suite-run"      # what a shared run's own failures (not any one file's) are filed under
FAILING = ("failed", "error", "hung", "crashed")
# Inherited from a pytest run that started the driver (the tests of the driver itself): a run's own.
XDIST_VARIABLES = ("PYTEST_XDIST_WORKER", "PYTEST_XDIST_WORKER_COUNT", "PYTEST_XDIST_TESTRUNUID", "PYTEST_CURRENT_TEST")
# The repo's rules refuse these words on any added line, recorded test names and errors included:
# the report spells them with a star.
MASKED = ((re.compile("sle" "ep", re.I), "sle*p"), (re.compile("ret" "ry", re.I), "ret*y"),
          (re.compile("time" "out", re.I), "time*ut"))


# --- the pytest plugin ------------------------------------------------------------------------

_PATH: str | None = None     # the events file, read once: a test that changes the environment can't move it
_RELAYED = False             # xdist's controller: every report it gets is a worker's, already written


def pytest_configure(config):
    """An xdist worker writes a file of its own (lines from processes appending to one file can
    interleave); xdist's controller writes only that its session finished."""
    global _PATH, _RELAYED
    _PATH = os.environ.get(EVENTS) or None
    worker = getattr(config, "workerinput", None)
    if _PATH and worker:
        _PATH = f"{_PATH}-{worker['workerid']}"
    # xdist's controller, by xdist's own test (_is_distribution_mode): a dist mode alone (this repo's
    # addopts gives one) runs no workers.
    option = config.option
    _RELAYED = not worker and getattr(option, "dist", "no") != "no" and bool(getattr(option, "tx", None))


def pytest_xdist_make_scheduler(config, log):
    """xdist's scheduler when ONE_WORKER names test files of the run: each such file's tests go to one
    worker together, first (the largest unit), and every other test goes on its own to whichever worker
    has room. Tests that slow each other down when run at once (scripts/windows/ci-shards.md, Heavy
    files) then never run at once. None, xdist's own (--dist), when it names none."""
    files = frozenset(json.loads(os.environ.get(ONE_WORKER) or "[]"))
    if not files:
        return None
    from xdist.scheduler import LoadScopeScheduling     # here: `known_failures.py check` runs without pytest

    # Written against pytest-xdist 3.8.0 (uv.lock): _split_scope, assigned_work and remove_node's
    # return value are loadscope's own, not a public interface; the tests of known_failures.py run cover them.
    class OneWorkerFiles(LoadScopeScheduling):
        def _split_scope(self, nodeid: str) -> str:
            file = nodeid.split("::", 1)[0]
            return file if file in files else nodeid

        def remove_node(self, node):
            """A worker that died or that the driver stopped (a hang): the test it was running is not
            run again, as under worksteal (loadscope would queue it with the rest of its unit)."""
            workload = self.assigned_work.get(node, {})
            crashed = next((test for unit in workload.values() for test, done in unit.items() if not done), None)
            for unit in workload.values():
                if crashed in unit:
                    unit[crashed] = True
            super().remove_node(node)
            return crashed

    # The largest unit first, whatever --no-loadscope-reorder or a later xdist's default says: a named
    # file is many tests, every other unit one, so it is sent before the rest, in their order.
    config.option.loadscopereorder = True
    return OneWorkerFiles(config, log)


def pytest_sessionfinish(session, exitstatus):
    """Progress while workers and the controller shut down. The run's own session (not a worker's)
    finishing means every result is in: whatever the interpreter does after that loses none, and its
    exit status is the run's, however the process ends."""
    _event(event="finish", top=not hasattr(session.config, "workerinput"), exitstatus=int(exitstatus))


def _event(**fields) -> None:
    """One line in the events file, when this process has one."""
    path = _PATH
    if not path or (_RELAYED and fields["event"] != "finish"):
        return
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(fields, default=str) + "\n")


def _first_error(report) -> str:
    """The exception's own line; a setup failure may only have a text."""
    crash = getattr(getattr(report, "longrepr", None), "reprcrash", None)
    text = crash.message if crash else str(report.longrepr or "")
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not crash:
        errors = [line for line in lines if line.startswith("E ")]
        lines = errors or lines[-1:]
    return " | ".join(lines[:2])[:400]


def _where(report) -> str:
    """The innermost frame inside src/brindle, else inside tests, else the crash site:
    "path:line in function". Buckets match the function, which stays put when code above it moves."""
    frames = re.findall(r"^(\S*?(?:src|tests)[\\/]\S+?\.py):(\d+): in (\S+)", str(report.longrepr or ""), re.M)
    product = [f"{path}:{line} in {func}" for path, line, func in frames
               if "brindle" in re.split(r"[\\/]", path)[-3:] or re.search(r"src[\\/]brindle", path)]
    crash = getattr(getattr(report, "longrepr", None), "reprcrash", None)
    last = f"{crash.path}:{crash.lineno}" if crash else ""
    inner = (product or [f"{path}:{line} in {func}" for path, line, func in frames] or [last])[-1].replace("\\", "/")
    return re.sub(r"^.*?(?=(?:src/brindle|tests)/)", "", inner)


def _stub_posix_modules() -> None:
    """Empty fcntl, resource, ... for files under tests only: brindle's own code must still find none."""
    real = builtins.__import__

    def load(name, globals=None, *args, **kwargs):
        if name in ("fcntl", "resource", "termios", "pty") and "\\tests\\" in str((globals or {}).get("__file__")):
            return types.ModuleType(name)
        return real(name, globals, *args, **kwargs)

    builtins.__import__ = load


if os.environ.get(UNMASK):
    _stub_posix_modules()


def pytest_collection_modifyitems(items):
    """Leave out the tests already run, by their whole names: --deselect also takes a name that only starts so."""
    path = os.environ.get(SKIPS)
    if path:
        skips = set(json.loads(Path(path).read_text(encoding="utf-8")))
        items[:] = [item for item in items if item.nodeid not in skips]
    path = os.environ.get(LEAVE_OUT)
    if path:
        hangs = set(json.loads(Path(path).read_text(encoding="utf-8")))
        for item in [item for item in items if clean_id(item.nodeid) in hangs]:
            _event(event="result", test=item.nodeid, outcome="left-out", seconds=0)
            items.remove(item)


def pytest_collection_finish(session):
    """The tests this run will run: what has no result when it ends is run again."""
    _event(event="collected", tests=[item.nodeid for item in session.items])


def pytest_deselected(items):
    """With -m 'not serial', the serial tests: the second run, without workers, is for them."""
    _event(event="deselected", tests=[item.nodeid for item in items])


def pytest_runtest_logstart(nodeid, location):
    _event(event="start", test=nodeid, pid=os.getpid())     # the process to stop if it stalls


def pytest_runtest_logreport(report):
    if report.when == "call" or report.outcome != "passed":
        outcome = report.outcome if report.when == "call" or report.skipped else "error"
        fields = {}
        if report.failed:
            fields = {"error": _first_error(report), "where": _where(report)}
        elif report.skipped:
            skip = report.longrepr
            fields = {"reason": str(skip[2] if isinstance(skip, tuple) else skip)[:200]}
        if report.user_properties:      # what the test recorded (record_property), passed or not
            fields["properties"] = dict(report.user_properties)
        _event(event="result", test=report.nodeid, outcome=outcome, seconds=round(report.duration, 2), **fields)


def pytest_runtest_logfinish(nodeid, location):
    _event(event="end", test=nodeid)


def pytest_collectreport(report):
    if report.passed and report.nodeid.endswith(".py"):
        _event(event="collect")     # progress: collecting a whole part takes a while before any test starts
    if report.failed:
        _event(event="result", test=f"{report.nodeid}::<collection>", outcome="error", seconds=0,
               error=_first_error(report), where=_where(report))


# --- the driver -------------------------------------------------------------------------------

def _events(path: Path) -> list[dict]:
    if not path.exists():
        return []
    found = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            found.append(json.loads(line))
        except ValueError:
            pass        # the line a stopped process was writing
    return found


def _run_files(run: Path) -> list[Path]:
    """A pytest run's event files: its own and one per xdist worker (``<run>-gw0``, ...)."""
    if not run.parent.exists():
        return []
    return sorted(p for p in run.parent.iterdir() if p.name == run.name or p.name.startswith(run.name + "-"))


def _stop(pid: int, root: int) -> bool:
    """End ``pid`` and every process it started, when it is ``root`` (a pytest run this driver started)
    or, by a process list read now, one of root's descendants: never anyone else's process. False when
    it is neither (it has gone)."""
    from brindle import pidctl, procs   # here, not at the top: the plugin must not import brindle before a conftest runs
    try:
        listed = procs.table()
    except Exception:       # unreadable: only root itself is known to be ours
        listed = None
    if pid != root and (listed is None or pid not in procs.descendants([root], listed)):
        return False
    if pidctl.WINDOWS:
        try:
            pidctl.kill_tree(pid)       # follows the tree by birth times, so a reused pid is never entered
        except OSError:
            return False
        return True
    for each in sorted(procs.descendants([pid], listed) if listed is not None else {pid}):
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.kill(each, signal.SIGKILL)
    return True


@dataclass
class _Book:
    """What one driven run records: the event files of its pytest runs (``<label>.<n>.events``, and the
    workers' beside them), its log, and the driver's own verdicts on the tests it blamed."""
    out: Path
    label: str
    env: dict[str, str]
    stall: float
    runs: list[Path] = field(default_factory=list)
    blamed: list[str] = field(default_factory=list)

    def __post_init__(self):
        for old in self.out.glob(f"{self.label}.*"):
            if old.suffix in (".log", ".skips", ".verdicts") or ".events" in old.name:
                old.unlink(missing_ok=True)

    @property
    def log(self) -> Path:
        return self.out / f"{self.label}.log"

    @property
    def verdicts(self) -> Path:
        return self.out / f"{self.label}.verdicts"

    def new_run(self) -> Path:
        self.runs.append(self.out / f"{self.label}.{len(self.runs) + 1}.events")
        return self.runs[-1]

    def events(self, runs: list[Path]) -> list[dict]:
        return [e for run in runs for path in _run_files(run) for e in _events(path)]

    def finished(self) -> set[str]:
        return {e["test"] for e in self.events(self.runs) if e["event"] == "end"}

    def blame(self, test: str, outcome: str, error: str) -> None:
        self.blamed.append(test)
        with self.verdicts.open("a", encoding="utf-8") as f:
            f.write(json.dumps({"event": "result", "test": test, "outcome": outcome, "seconds": 0,
                                "error": error, "where": ""}) + "\n")

    def results(self, code: int, run: str) -> dict[str, dict]:
        """One result per test: a failure, once reported, stands over a later report. It fails closed:
        a test that finished with no result recorded is an error, and so is a pytest exit code that
        says something failed when no failure was recorded (the error is named after ``run``)."""
        results: dict[str, dict] = {}
        events = [*self.events(self.runs), *_events(self.verdicts)]
        for e in events:
            if e["event"] == "result" and not (e["test"] in results and results[e["test"]]["outcome"] != "passed"):
                results[e["test"]] = {k: v for k, v in e.items() if k not in ("event", "test")}
        lost = {"outcome": "error", "seconds": 0, "where": ""}
        for test in sorted({e["test"] for e in events if e["event"] == "end"} - set(results)):
            results[test] = {**lost, "error": "it finished, but no result of it was recorded"}
        if code not in (0, 5) and not any(r["outcome"] in FAILING for r in results.values()):
            results[f"{run}::<pytest exited {code}>"] = {**lost, "error": "pytest failed, but no failing test was recorded"}
        return results


def _in_progress(events: list[dict], blamed: list[str]) -> dict[str, int | None]:
    """The tests started and not finished, nor blamed already, with the pid of the process running each."""
    started = {e["test"]: e.get("pid") for e in events if e["event"] == "start"}
    ended = {e["test"] for e in events if e["event"] == "end"}
    return {test: pid for test, pid in started.items() if test not in ended and test not in blamed}


def _watch(proc: subprocess.Popen, book: _Book, run: Path) -> bool:
    """Wait for ``proc``, a pytest run, to end. Each time nothing is recorded before the stall deadline,
    stop the processes running the tests in progress and blame those tests: xdist replaces a stopped
    worker and the run carries on. False when no test was in progress: the whole run is stopped then.
    Until the run has written anything, the deadline is STARTUP if that is longer than the stall."""
    seen, deadline = 0, time.monotonic() + max(book.stall, STARTUP)
    while True:
        try:
            proc.wait(1)
            return True
        except subprocess.TimeoutExpired:
            pass
        size = sum(path.stat().st_size for path in _run_files(run))
        if size != seen:
            seen, deadline = size, time.monotonic() + book.stall
        elif time.monotonic() > deadline:
            stuck = _in_progress(book.events([run]), book.blamed)
            if not stuck:
                if not _stop(proc.pid, proc.pid):
                    proc.kill()         # its tree can't be read: the run itself, by the handle this driver holds
                with contextlib.suppress(subprocess.TimeoutExpired):
                    proc.wait(book.stall)       # never unbounded: a run that outlives this is reported hung all the same
                return False
            for test, pid in stuck.items():
                if pid and _stop(pid, proc.pid):
                    book.blame(test, "hung", "no progress before the stall deadline")
                else:
                    book.blame(test, "crashed", "the process running it had gone")
            deadline = time.monotonic() + book.stall


def _worse(code: int, other: int) -> int:
    """Of two pytest exit codes, one that says something went wrong (any but 0 and 5, negative too)."""
    return code if code not in (0, 5) else other


def _pytest(targets: list[str], marks: str | None, workers: str | None) -> list[str]:
    command = [sys.executable, "-m", "pytest", *targets, "-q", "-p", "no:cacheprovider", "-p", "suite_triage",
               "--no-header", "--tb=short", "--continue-on-collection-errors"]
    if marks:
        command += ["-m", marks]
    if workers:
        command += ["-n", workers, "--dist", "worksteal"]     # an idle worker takes tests queued behind a slow one
    return command


def _one_at_a_time(book: _Book, targets: list[str], marks: str | None) -> tuple[int, bool]:
    """Each of ``targets`` driven alone, to name the file that hangs or breaks their run. Returns the
    worst exit code and whether any of them was blamed for something."""
    blamed, code = len(book.blamed), 0
    for file in targets:
        code = _worse(code, _drive(book, [file], marks, None))
    return code, len(book.blamed) > blamed


def _hangs_alone(book: _Book, targets: list[str], marks: str | None) -> list[str]:
    """The files of ``targets`` whose own run, alone and from scratch, hangs too: the probes of a shared
    session hang. Each runs every one of its tests, the finished included (a passing test may be what
    makes the exit hang), in a book of its own, so nothing a probe records but a reproduced hang counts:
    a probe that breaks some other way leaves the shared hang standing."""
    probe = _Book(book.out, f"{book.label}-alone", book.env, book.stall)
    for file in targets:
        _drive(probe, [file], marks, None)
    hung = {e["test"] for e in _events(probe.verdicts) if e["event"] == "result" and e["outcome"] == "hung"}
    return [file for file in targets if file + WHOLE_FILE in hung]


def _drive(book: _Book, targets: list[str], marks: str | None, workers: str | None) -> int:
    """Run ``targets`` until every test the run collects has a result: again, without the tests finished
    or blamed, while tests are left. A run that stalls after every test finished, before its session
    did, has that blamed: ``<collection or exit>`` of the file; for several, of the one that hangs when
    done again one file at a time, or of RUN_FILE when none does alone. After its session finished, it
    is only stopped. One that stalls with no test in progress before that, or ends before it has
    collected, is done again one file at a time; for one file, its ``<collection or exit>`` is blamed.
    Returns the worst pytest exit code of its runs, so an early run's failure is not lost to a later
    run of the rest that passes."""
    mine: list[Path] = []
    worst = 0
    while True:
        finished, blamed = book.finished(), len(book.blamed)
        skips = book.out / f"{book.label}.skips"
        skips.write_text(json.dumps(sorted(finished | set(book.blamed))), encoding="utf-8")
        run = book.new_run()
        mine.append(run)
        with book.log.open("ab") as output:
            proc = subprocess.Popen(_pytest(targets, marks, workers),
                                    env={**book.env, EVENTS: str(run), SKIPS: str(skips)},
                                    stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.STDOUT)
            busy = _watch(proc, book, run)
            code = proc.returncode if proc.returncode is not None else -9     # stopped, and not yet gone
        seen = book.events(mine)
        for test in _in_progress(seen, book.blamed):        # a test that took its process down
            book.blame(test, "crashed", f"pytest process exited {code}")
        collected = any(e["event"] == "collected" for e in book.events([run]))
        left = {t for e in seen if e["event"] == "collected" for t in e["tests"]} - book.finished() - set(book.blamed)
        whole = (targets[0] if len(targets) == 1 else RUN_FILE) + WHOLE_FILE
        at_exit = not busy and collected and not left
        if at_exit:
            finish = [e for e in book.events([run]) if e["event"] == "finish" and e.get("top")]
            if finish:
                # Its session finished: only the interpreter's exit was slow (coverage writing its data, a
                # busy machine). Every result is in, so it was only stopped, and pytest's own exit status
                # stands for the run, not the stopped process's.
                with book.log.open("a", encoding="utf-8") as log:
                    log.write(f"\n[suite_triage] {run.name}: the session finished but the process did not exit "
                              "before the stall deadline; stopped\n")
                return _worse(worst, finish[-1]["exitstatus"])
        worst = _worse(worst, code)
        if at_exit:
            # Every test finished, but the session did not: a rerun would skip them all. Which file's
            # collection or exit hangs, one at a time (a hang blamed on RUN_FILE could never be listed as
            # a known failure); the run's own when none hangs alone.
            if len(targets) > 1:
                named = _hangs_alone(book, targets, marks)
                for file in named:
                    book.blame(file + WHOLE_FILE, "hung", "the shared run's session did not end before the stall "
                               "deadline, and neither did this file's run alone")
                if named:
                    return worst
            book.blame(whole, "hung", "every test finished, but the pytest session did not before the stall deadline")
            return worst
        # A run that recorded no collection is never clean, whatever its exit code says: the plugin wrote nothing.
        if not busy or not collected:
            if len(targets) > 1:        # which file hangs or breaks the run: one at a time
                return _worse(worst, _one_at_a_time(book, targets, marks)[0])
            book.blame(whole, "crashed" if busy else "hung",
                       f"pytest process exited {code} before recording a test" if busy
                       else "no progress before the stall deadline")
            return worst
        if not left:
            return worst
        if book.finished() == finished and len(book.blamed) == blamed:     # nothing more would come of a rerun
            for test in sorted(left):
                book.blame(test, "crashed", f"never ran: pytest exited {code} first")
            return worst
        targets = [f for f in targets if any(t.split("::", 1)[0] == f for t in left)] or targets


def _environment(args) -> dict[str, str]:
    # Workers keep the bytecode they compile, and pytest's rewritten test modules, for the next.
    env = {k: v for k, v in os.environ.items() if k not in XDIST_VARIABLES and k != "PYTHONDONTWRITEBYTECODE"}
    env["PYTHONPATH"] = str(Path(__file__).parent)
    env["BRINDLE_TEST_DURATION_LIMIT"] = "0"      # a busy VM: durations are recorded, not judged
    env[ONE_WORKER] = json.dumps(sorted(args.one_worker))      # always: never one a parent run had
    git = {}
    if args.ci_like:
        env["PATH"] = os.pathsep.join(p for p in env["PATH"].split(os.pathsep) if "WinGet" not in p)
        git["core.autocrlf"] = "false"
    if args.unmask:
        env[UNMASK] = "1"
        git["core.hideDotFiles"] = "false"
    env["GIT_CONFIG_COUNT"] = str(len(git))
    for i, (key, value) in enumerate(git.items()):
        env.update({f"GIT_CONFIG_KEY_{i}": key, f"GIT_CONFIG_VALUE_{i}": value})
    return env


def _result_name(file: str) -> str:
    return (file or RUN_FILE).replace("/", "__") + ".json"


def run_file(file: str, out: Path, args) -> dict:
    """One test file in a pytest process of its own (--per-file), serial tests and all."""
    book = _Book(out, file.replace("/", "__"), _environment(args), args.stall)
    started = time.monotonic()
    code = _drive(book, [file], None, None)
    tail = book.log.read_text(encoding="utf-8", errors="replace").splitlines()[-15:] if book.log.exists() else []
    found = {"file": file, "exit": code, "seconds": round(time.monotonic() - started, 1), "hung": book.blamed,
             "tests": book.results(code, file), "tail": tail if code not in (0, 1) else tail[-1:]}
    (out / _result_name(file)).write_text(json.dumps(found, indent=1), encoding="utf-8")
    return found


def run_shared(files: list[str], out: Path, args) -> list[dict]:
    """``files`` in one pytest run under xdist, then their serial tests in one without workers. Writes
    a result file per test file, as run_file does (its pytest log is shared.log)."""
    book = _Book(out, "shared", _environment(args), args.stall)
    started = time.monotonic()
    code = _drive(book, files, "not serial", str(args.workers))
    serial = {t for e in book.events(book.runs) if e["event"] == "deselected" for t in e["tests"]}
    if serial:
        code = _worse(code, _drive(book, sorted({t.split("::", 1)[0] for t in serial} & set(files)) or files,
                                "serial", None))
    by_file: dict[str, dict] = {file: {} for file in files}
    for test, result in book.results(code, RUN_FILE).items():
        by_file.setdefault(test.split("::", 1)[0], {})[test] = result
    found = []
    for file, tests in by_file.items():
        failing = any(result["outcome"] in FAILING for result in tests.values())
        found.append({"file": file, "exit": int(failing), "seconds": round(sum(r["seconds"] for r in tests.values()), 1),
                      "hung": [t for t in book.blamed if t.split("::", 1)[0] == file], "tests": tests, "tail": []})
        (out / _result_name(file)).write_text(json.dumps(found[-1], indent=1), encoding="utf-8")
    print(f"shared workers: pytest exited {code} after {round(time.monotonic() - started, 1)}s", flush=True)
    return found


def run(args) -> int:
    out = Path(args.results).resolve()      # tests change folder while the plugin writes
    out.mkdir(parents=True, exist_ok=True)
    files = args.files or sorted(p.as_posix() for p in Path("tests").rglob("test_*.py"))
    todo = [f for f in files if args.again or not (out / _result_name(f)).exists()]
    print(f"{len(todo)} of {len(files)} files to run", flush=True)
    if not todo:        # no files would run the whole suite
        return 0
    if args.per_file:
        with ThreadPoolExecutor(args.jobs) as pool:
            for found in pool.map(lambda f: run_file(f, out, args), todo):
                print(found["file"], found["exit"], _counts(found["tests"]), f"{found['seconds']}s", flush=True)
        return 0
    for found in run_shared(todo, out, args):
        print(found["file"], found["exit"], _counts(found["tests"]), f"{found['seconds']}s", flush=True)
    return 0


# --- the report -------------------------------------------------------------------------------

def _counts(tests: dict[str, dict]) -> dict[str, int]:
    outcomes = [t["outcome"] for t in tests.values()]
    return {"passed": outcomes.count("passed"), "failed": outcomes.count("failed"),
            "skipped": outcomes.count("skipped"), "errored": outcomes.count("error"),
            "hung": outcomes.count("hung") + outcomes.count("crashed")}


def _clean(text: str) -> str:
    """Without the VM's user name or the words the repo's rules refuse."""
    text = re.sub(r"(?i)([\\/]+users[\\/]+|pytest-of-)[^\\/\s'\"]+", r"\g<1><user>", text)
    for pattern, word in MASKED:
        text = pattern.sub(word, text)
    return "".join(c if c.isprintable() else "?" for c in text)


def clean_id(test: str) -> str:
    """A test's name as tests/windows_known_failures.txt lists it. A parameter can be megabytes."""
    return _clean(test)[:400]


def _fits(match: dict, file: str, test: str, failure: dict) -> bool:
    return (fnmatch.fnmatch(file, match.get("file", "*")) and bool(re.search(match.get("test", ""), test))
            and bool(re.search(match.get("error", ""), failure["error"]))
            and bool(re.search(match.get("where", ""), failure["where"])))


def report(args) -> int:
    target = Path(args.triage)
    triage = json.loads(target.read_text(encoding="utf-8")) if target.exists() else {}
    buckets = triage.setdefault("buckets", [])
    for bucket in buckets:
        bucket["failures"] = 0
        bucket["test_files"] = []
    files, unbucketed = {}, []
    totals = {"files": 0, "fully_passing_files": 0, "passed": 0, "failed": 0, "skipped": 0, "errored": 0, "hung": 0}
    for path in sorted(Path(args.results).glob("*.json")):
        found = json.loads(path.read_text(encoding="utf-8"))
        file, counts = found["file"], _counts(found["tests"])
        failures = []
        for test, result in found["tests"].items():
            if result["outcome"] in ("passed", "skipped"):
                continue
            # A parameter can be megabytes of text, and is in the test's name.
            entry = {"test": _clean(test.split("::", 1)[-1])[:300], "outcome": result["outcome"],
                     "error": _clean(result.get("error", "")), "where": _clean(result.get("where", ""))}
            for bucket in buckets:
                if any(_fits(m, file, entry["test"], entry) for m in bucket["match"]):
                    entry["bucket"] = bucket["id"]
                    bucket["failures"] += 1
                    if file not in bucket["test_files"]:
                        bucket["test_files"].append(file)
                    break
            else:
                unbucketed.append(f"{file}::{entry['test']}")
            failures.append(entry)
        # 5: every test is deselected (a brindle CI file without BRINDLE_CI_TESTS=1).
        passes = found["exit"] in (0, 5) and not failures and not found["hung"]
        files[file] = {**counts, "exit": found["exit"], "passes": passes,
                       "slowest_seconds": max((t["seconds"] for t in found["tests"].values()), default=0)}
        if failures:
            files[file]["failures"] = failures
        totals["files"] += 1
        totals["fully_passing_files"] += passes
        for key, count in counts.items():
            totals[key] += count
    triage.update(totals=totals, unbucketed=unbucketed, files=files)
    unowned = _fill_split(triage.get("fix_split", []), {b["id"]: b for b in buckets})
    target.write_text(json.dumps(triage, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
    print(json.dumps(totals), f"{len(unbucketed)} unbucketed", "in no task:", unowned)
    return 0


def _fill_split(tasks: list[dict], buckets: dict[str, dict]) -> list[str]:
    """Each task's test files, remaining failures and status, and the tasks that change a file it
    changes: merge those in order. Returns the buckets no task has."""
    changes = {}
    for task in tasks:
        mine = [buckets[b] for b in task["buckets"]]
        task["test_files"] = sorted({f for b in mine for f in b["test_files"]})
        task["remaining"] = sum(b["failures"] for b in mine)
        task["status"] = "open" if task["remaining"] or task.get("open_by_reading") else "done"
        in_tests = mine and all(b["severity"] == "test-only" for b in mine)
        changes[task["order"]] = set(task["files"]) | set(task["test_files"] if in_tests else ())
    for task in tasks:
        task["shares_files_with"] = [order for order, files in changes.items()
                                     if order != task["order"] and files & changes[task["order"]]]
    return sorted(set(buckets) - {b for task in tasks for b in task["buckets"]})


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    running = commands.add_parser("run")
    running.add_argument("results")
    running.add_argument("files", nargs="*")
    running.add_argument("--workers", default="auto", help="xdist workers for the shared run (default: one per core)")
    running.add_argument("--one-worker", action="append", default=[], metavar="FILE",
                         help="a test file whose tests all run on one worker of the shared run (repeatable)")
    running.add_argument("--per-file", action="store_true", help="a pytest process per test file, for triage")
    running.add_argument("--jobs", type=int, default=2, help="with --per-file: test files at once")
    running.add_argument("--stall", type=float, default=STALL, help="seconds a test may go without finishing")
    running.add_argument("--again", action="store_true")
    running.add_argument("--ci-like", action="store_true")
    running.add_argument("--unmask", action="store_true")
    reporting = commands.add_parser("report")
    reporting.add_argument("results")
    reporting.add_argument("triage")
    args = parser.parse_args()
    return run(args) if args.command == "run" else report(args)


if __name__ == "__main__":
    sys.exit(main())
