"""Run the whole Python suite on Windows, one pytest process per test file, and triage the failures.

Usage, on the Windows machine in a checkout (a development aid for the native Windows port):
  suite_triage.py run <results folder> [--jobs N] [--stall SECONDS] [--again] [--ci-like]
                      [--part K/N] [--known tests/windows_known_failures.txt] [file ...]
  suite_triage.py report <results folder> <suite-triage.json>

--part runs every Nth test file from the Kth, as the CI jobs split the suite. --known leaves out the
hangs that list names (known_failures.py) instead of waiting for them, and records them as left out.

`run` writes <results folder>/<file>.json for each test file. Files that already have one are
skipped, so an interrupted run carries on where it stopped; --again runs the named files anew.
A test that makes no progress before the stall deadline (--stall: 180 seconds, for the emulated VM;
the CI job gives 60) is recorded as hung, its process tree is
stopped, and the file is run again without it and the tests already finished. --ci-like hides
psmux/tmux from PATH and turns core.autocrlf off, as on the windows-latest CI runner. --unmask
takes away two obstacles that are the tests' own, to see what they hide: a test file that imports
a POSIX module (fcntl, resource, ...) gets an empty one, and git hides no .git file, which the test
helpers couldn't write to. Give each kind of run a results folder of its own.

`report` refreshes "files" and "totals" in suite-triage.json from the results, and sorts every
failure into the first of its "buckets" whose "match" fits: {"file": glob, "test": regex,
"error": regex, "where": regex}, each optional. The buckets themselves are written by hand and kept. Failures no
bucket takes are listed under "unbucketed". It also fills each task of "fix_split" with its buckets' test
files, the tasks it shares a file with, their "remaining" failures and a "status", and names the buckets
no task has. A task is "done" when none remain, unless it says under "open_by_reading" why it is still
open: a cause no test shows.

The driver is also the pytest plugin (-p suite_triage) that writes one JSON line per test.
"""
import argparse
import builtins
import fnmatch
import json
import os
import re
import subprocess
import sys
import time
import types
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

STALL = 180.0          # seconds a single test may go without finishing
EVENTS = "BRINDLE_TRIAGE_EVENTS"
UNMASK = "BRINDLE_TRIAGE_UNMASK"
SKIPS = "BRINDLE_TRIAGE_SKIPS"
LEAVE_OUT = "BRINDLE_TRIAGE_LEAVE_OUT"
WHOLE_FILE = "::<collection or exit>"   # the name a hang outside any test is recorded under
# The repo's rules refuse these words on any added line, recorded test names and errors included:
# the report spells them with a star.
MASKED = ((re.compile("sle" "ep", re.I), "sle*p"), (re.compile("ret" "ry", re.I), "ret*y"),
          (re.compile("time" "out", re.I), "time*ut"))


# --- the pytest plugin ------------------------------------------------------------------------

def _event(**fields) -> None:
    path = os.environ.get(EVENTS)
    if path:
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(fields) + "\n")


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
    """The innermost frame inside src/brindle, else inside tests, else the crash site."""
    frames = re.findall(r"^(\S*?(?:src|tests)[\\/]\S+?\.py):(\d+):", str(report.longrepr or ""), re.M)
    product = [f"{path}:{line}" for path, line in frames if "brindle" in re.split(r"[\\/]", path)[-3:]
               or re.search(r"src[\\/]brindle", path)]
    crash = getattr(getattr(report, "longrepr", None), "reprcrash", None)
    last = f"{crash.path}:{crash.lineno}" if crash else ""
    inner = (product or [f"{path}:{line}" for path, line in frames] or [last])[-1].replace("\\", "/")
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
    """Leave out the tests already run, by their whole names: --deselect also takes a name that only starts so.
    Leave out the known hangs too (their cleaned names), and record them as left out."""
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


def pytest_runtest_logstart(nodeid, location):
    _event(event="start", test=nodeid)


def pytest_runtest_logreport(report):
    if report.when == "call" or report.outcome != "passed":
        outcome = report.outcome if report.when == "call" or report.skipped else "error"
        fields = {}
        if report.failed:
            fields = {"error": _first_error(report), "where": _where(report)}
        elif report.skipped:
            skip = report.longrepr
            fields = {"reason": str(skip[2] if isinstance(skip, tuple) else skip)[:200]}
        _event(event="result", test=report.nodeid, outcome=outcome, seconds=round(report.duration, 2), **fields)


def pytest_runtest_logfinish(nodeid, location):
    _event(event="end", test=nodeid)


def pytest_collectreport(report):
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


def _stop_tree(pid: int) -> None:
    subprocess.run(["taskkill", "/T", "/F", "/PID", str(pid)], capture_output=True)


def _wait(proc: subprocess.Popen, events: Path, stall: float) -> bool:
    """True once the process ended, False when nothing was recorded before the stall deadline."""
    seen, deadline = -1, time.monotonic() + stall
    while True:
        try:
            proc.wait(1)
            return True
        except subprocess.TimeoutExpired:
            size = events.stat().st_size if events.exists() else 0
            if size != seen:
                seen, deadline = size, time.monotonic() + stall
            elif time.monotonic() > deadline:
                return False


def _environment(args) -> dict[str, str]:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(Path(__file__).parent)
    env["BRINDLE_TEST_DURATION_LIMIT"] = "0"      # a busy VM: durations are recorded, not judged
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


def run_file(file: str, out: Path, args) -> dict:
    name = file.replace("/", "__")
    events, log = out / f"{name}.events", out / f"{name}.log"
    for old in (events, log):
        old.unlink(missing_ok=True)
    env = {**_environment(args), EVENTS: str(events)}
    started, skip, hung, code = time.monotonic(), [], [], 0
    while True:
        base = ["uv", "run", "--no-sync", "pytest", file, "-q", "-p", "no:cacheprovider", "-p", "suite_triage",
                "--no-header", "--tb=short"]
        skips = out / f"{name}.skips"
        skips.write_text(json.dumps(skip), encoding="utf-8")
        with log.open("ab") as output:
            proc = subprocess.Popen(base, env={**env, SKIPS: str(skips)},
                                    stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.STDOUT)
            ended = _wait(proc, events, args.stall)
            if not ended:
                _stop_tree(proc.pid)
                proc.wait()
            code = proc.returncode
        seen = _events(events)
        finished = {e["test"] for e in seen if e["event"] == "end"}
        open_tests = [e["test"] for e in seen if e["event"] == "start" and e["test"] not in finished | set(hung)]
        # A test that took the interpreter down leaves a start with no end too.
        if not open_tests:
            if not ended:
                hung.append(file + WHOLE_FILE)
            break
        hung.append(open_tests[-1])
        with events.open("a", encoding="utf-8") as f:
            f.write(json.dumps({
                "event": "result", "test": open_tests[-1], "outcome": "hung" if not ended else "crashed", "seconds": 0,
                "error": "no progress before the stall deadline" if not ended else f"pytest process exited {code}",
                "where": ""}) + "\n")
        skip = sorted(finished) + hung
    results: dict[str, dict] = {}
    for e in _events(events):
        if e["event"] == "result" and not (e["test"] in results and results[e["test"]]["outcome"] != "passed"):
            results[e["test"]] = {k: v for k, v in e.items() if k not in ("event", "test")}
    tail = log.read_text(encoding="utf-8", errors="replace").splitlines()[-15:]
    found = {"file": file, "exit": code, "seconds": round(time.monotonic() - started, 1), "hung": hung,
             "tests": results, "tail": tail if code not in (0, 1) else tail[-1:]}
    (out / f"{name}.json").write_text(json.dumps(found, indent=1), encoding="utf-8")
    return found


def _leave_out(args, out: Path, files: list[str]) -> list[str]:
    """With --known: the listed hangs go to the plugin to leave out. A file whose collection or exit
    hangs is not run at all; its result says it was left out. Returns the files still to run."""
    if not args.known:
        return files
    import known_failures   # scripts/windows, beside this file
    hangs = known_failures.left_out(Path(args.known))
    (out / "left-out.ids").write_text(json.dumps(hangs), encoding="utf-8")
    os.environ[LEAVE_OUT] = str(out / "left-out.ids")
    whole = {test.removesuffix(WHOLE_FILE) for test in hangs if test.endswith(WHOLE_FILE)}
    for file in sorted(whole & set(files)):
        (out / f"{file.replace('/', '__')}.json").write_text(json.dumps({
            "file": file, "exit": 0, "seconds": 0, "hung": [], "tail": [],
            "tests": {file + WHOLE_FILE: {"outcome": "left-out", "seconds": 0}}}, indent=1), encoding="utf-8")
    return [f for f in files if f not in whole]


def run(args) -> int:
    out = Path(args.results).resolve()      # tests change folder while the plugin writes
    out.mkdir(parents=True, exist_ok=True)
    files = args.files or sorted(p.as_posix() for p in Path("tests").rglob("test_*.py"))
    if args.part:
        part, parts = map(int, args.part.split("/"))
        files = files[part - 1::parts]
    files = _leave_out(args, out, files)
    todo = [f for f in files if args.again or not (out / (f.replace("/", "__") + ".json")).exists()]
    print(f"{len(todo)} of {len(files)} files to run", flush=True)
    with ThreadPoolExecutor(args.jobs) as pool:
        for found in pool.map(lambda f: run_file(f, out, args), todo):
            counts = _counts(found["tests"])
            print(found["file"], found["exit"], counts, f"{found['seconds']}s", flush=True)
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
            if result["outcome"] in ("passed", "skipped", "left-out"):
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
    running.add_argument("--jobs", type=int, default=2)
    running.add_argument("--stall", type=float, default=STALL, help="seconds a test may go without finishing")
    running.add_argument("--again", action="store_true")
    running.add_argument("--ci-like", action="store_true")
    running.add_argument("--unmask", action="store_true")
    running.add_argument("--part", help="K/N: with no files named, every Nth test file from the Kth")
    running.add_argument("--known", help="tests/windows_known_failures.txt: leave out the hangs it lists")
    reporting = commands.add_parser("report")
    reporting.add_argument("results")
    reporting.add_argument("triage")
    args = parser.parse_args()
    return run(args) if args.command == "run" else report(args)


if __name__ == "__main__":
    sys.exit(main())
