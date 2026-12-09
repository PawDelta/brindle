"""Where a test file's time goes, per phase, on this machine: for comparing Windows with macOS/Linux.

Usage, in a checkout (stdlib only; runs on Windows, macOS and Linux):
  profile_suite_time.py run <out.json> [--jobs N] [--ci-path] [--uv] file ...
  profile_suite_time.py modes <out.json> [--jobs N] [--repeat N] [--ci-path] file ...
  profile_suite_time.py bytecode <out.json> <test file> [--count N]
  profile_suite_time.py micro <out.json> [--count N]
  profile_suite_time.py cprofile <out.json> <test file> [--top N] [--ci-path]
  profile_suite_time.py compare <a.json> <b.json>
  profile_suite_time.py sites <run.json> [--kind git|mux|python|other] [--top N]

`run` runs each test file in a pytest process of its own (as scripts/windows/suite_triage.py and the
test-windows CI job do) and records, per file: the time from launching the process to pytest loading
this plugin (interpreter start and pytest's own import), from there to the session starting (the
conftest files and what they import), collection (the test module and its imports), each test's
setup, call and teardown, and the end (session fixtures, exit). It also counts, per phase, every
process launched through subprocess.Popen (by program: git, python, mux for psmux/tmux, other), with
the time spent starting it and the time until it was reaped, and the temporary folders made and
removed (tempfile.mkdtemp, pytest's tmp_path, shutil.rmtree, shutil.copytree). Only processes this
pytest process starts are counted, not their own children. --ci-path takes Git's bin folders off
PATH as the test-windows job does (no bash or sh); --uv starts pytest through `uv run --no-sync` as
that job does (the default is this interpreter, so uv's own cost shows in `micro` alone).

`modes` runs the same files (a) one pytest process per file, --jobs at a time, as the test-windows
job does, and (b) in one pytest run under xdist with --jobs workers, and records the wall time and the
CPU time of each, every descendant process included (on Windows through a Job Object, which also
counts the processes; elsewhere the reaped children's rusage).

`bytecode` times one file's import and collection with no .pyc files for src, tests and the venv's
site-packages, then with them all written (it removes __pycache__ folders in this checkout and its .venv).

`micro` times single operations many times over: an empty interpreter, uv's launcher, git --version
(and on Windows git's own binary, without the Git\\cmd launcher), psmux/tmux -V, a git init and a git
status, a temporary folder made and removed, a copy of a small git repo (as the `repo` fixture does),
and a thousand small files written and deleted.

`cprofile` runs one test file under cProfile and writes the top functions by cumulative and by own time.

`compare` prints a table of two `run` outputs, phase by phase.

The driver is also the pytest plugin (-p profile_suite_time). Paths in the output name no user.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

OUT = "BRINDLE_PROFILE_OUT"
STARTED = "BRINDLE_PROFILE_STARTED"     # the driver's wall clock when it launched the process
WINDOWS = os.name == "nt"
GIT_BIN = re.compile(r"\\Git\\(bin|usr\\bin|mingw64\\bin)\\?$", re.I)


def _clean(text: str) -> str:
    """Without the machine's user name."""
    return re.sub(r"(?i)([\\/]+users[\\/]+|pytest-of-)[^\\/\s'\"]+", r"\g<1><user>", text)


def program_kind(argv) -> tuple[str, str]:
    """(kind, name): kind is git, python, mux or other; name is the program's own name."""
    if isinstance(argv, (str, bytes)):
        argv = argv.decode(errors="replace") if isinstance(argv, bytes) else argv
        first = argv.strip().split()[0] if argv.strip() else ""
    else:
        argv = list(argv)
        first = os.fspath(argv[0]) if argv else ""
        if isinstance(first, bytes):
            first = first.decode(errors="replace")
    name = re.split(r"[\\/]", first.strip('"'))[-1].lower()
    name = re.sub(r"\.(exe|cmd|bat)$", "", name)
    if name == "git":
        return "git", name
    if name.startswith("python") or name in ("py", "uv", "pythonw"):
        return "python", name
    if name in ("psmux", "tmux"):
        return "mux", name
    return "other", name


# --- the pytest plugin ------------------------------------------------------------------------

class _Recorder:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.phase = "startup"
        self.marks = {"plugin_loaded": time.time()}
        # phase -> kind -> [launches, seconds starting, seconds until reaped, reaped launches]
        self.launches: dict[str, dict[str, list[float]]] = {}
        self.other_names: Counter[str] = Counter()
        # phase -> operation -> [calls, seconds]
        self.fs: dict[str, dict[str, list[float]]] = {}
        self.tests: dict[str, dict] = {}
        self.current: str | None = None
        # "phase|kind|test site|product site" -> [launches, seconds until reaped]; git's subcommand -> launches
        self.sites: dict[str, list[float]] = {}
        self.git_verbs: Counter[str] = Counter()

    def site(self, key: str, lifetime: float | None) -> None:
        with self.lock:
            row = self.sites.setdefault(key, [0, 0.0])
            if lifetime is None:
                row[0] += 1
            else:
                row[1] += lifetime

    def launch(self, kind: str, name: str, spawn: float) -> None:
        with self.lock:
            row = self.launches.setdefault(self.phase, {}).setdefault(kind, [0, 0.0, 0.0, 0])
            row[0] += 1
            row[1] += spawn
            if kind == "other":
                self.other_names[name] += 1
            if self.current:
                test = self.tests.setdefault(self.current, {})
                test["launches"] = test.get("launches", 0) + 1

    def reaped(self, kind: str, phase: str, lifetime: float) -> None:
        with self.lock:
            row = self.launches.setdefault(phase, {}).setdefault(kind, [0, 0.0, 0.0, 0])
            row[2] += lifetime
            row[3] += 1

    def fs_op(self, op: str, seconds: float) -> None:
        with self.lock:
            row = self.fs.setdefault(self.phase, {}).setdefault(op, [0, 0.0])
            row[0] += 1
            row[1] += seconds


_REC: _Recorder | None = None
_HERE = os.path.abspath(__file__)


# Frames that only pass a launch on: conftest's Popen guard and brindle's generic runners.
_PASSING_ON = {("tests/conftest.py", "guarded_init"), ("tests/conftest.py", "<lambda>"),
               ("tests/git_snapshots.py", "<lambda>"), ("tests/conftest.py", "sh"),
               ("brindle/git.py", "run"), ("brindle/git.py", "run_env"), ("brindle/git.py", "out"),
               ("brindle/git.py", "ok")}


def _passes_on(path: str, name: str) -> bool:
    return "/src/brindle/spawn.py" in path or any(path.endswith("/" + p) and name == n for p, n in _PASSING_ON)


def call_sites() -> tuple[str, str]:
    """The innermost frame in a test file or conftest (the fixture or helper), and the innermost in
    brindle's own code, that led to this launch: "tests/file.py:function"."""
    test = product = "-"
    via_sh = False
    frame = sys._getframe(2)
    while frame is not None and (test == "-" or product == "-"):
        path = frame.f_code.co_filename.replace("\\", "/")
        if path.endswith("/tests/conftest.py") and frame.f_code.co_name == "sh":
            via_sh = True       # a shell line from a test: sh and git on Windows, two programs
        if path != _HERE.replace("\\", "/") and not _passes_on(path, frame.f_code.co_name):
            if product == "-" and "/src/brindle/" in path:
                product = "brindle/" + path.rsplit("/src/brindle/", 1)[1] + ":" + frame.f_code.co_name
            elif test == "-" and "/tests/" in path:
                name = frame.f_code.co_name
                test = "tests/" + path.rsplit("/tests/", 1)[1] + ":" + (
                    "<test body>" if name.startswith("test_") else name)
        frame = frame.f_back
    return (f"sh() from {test}" if via_sh else test), product


def git_verb(argv) -> str:
    """git's subcommand, past -C DIR, -c KEY=VALUE and other leading options."""
    if isinstance(argv, (str, bytes)):
        return "?"
    words = [os.fspath(a) if not isinstance(a, bytes) else a.decode(errors="replace") for a in list(argv)[1:]]
    i = 0
    while i < len(words) and words[i].startswith("-"):
        i += 2 if words[i] in ("-C", "-c", "--git-dir", "--work-tree") else 1
    verb = words[i] if i < len(words) else "?"
    if verb in ("worktree", "remote", "config", "stash", "submodule") and i + 1 < len(words):
        verb += " " + words[i + 1]
    return verb


def _timed_fs(op: str, func):
    def wrapper(*args, **kwargs):
        if _REC is None or getattr(_DEPTH, "n", 0):
            return func(*args, **kwargs)
        _DEPTH.n = 1
        begin = time.perf_counter()
        try:
            return func(*args, **kwargs)
        finally:
            _DEPTH.n = 0
            _REC.fs_op(op, time.perf_counter() - begin)
    wrapper.__wrapped__ = func
    return wrapper


_DEPTH = threading.local()      # an rmtree inside a TemporaryDirectory cleanup counts once


def _install() -> None:
    """Wrap Popen and the temporary-folder calls before the conftest files capture them."""
    global _REC
    _REC = _Recorder()
    real_init, real_wait, real_poll = (subprocess.Popen.__init__, subprocess.Popen._wait,
                                       subprocess.Popen._internal_poll)

    def init(self, args, *rest, **kwargs):
        kind, name = program_kind(args)
        test, product = call_sites()
        key = f"{_REC.phase}|{kind}|{test}|{product}"
        if kind == "git":
            _REC.git_verbs[git_verb(args)] += 1
        begin = time.perf_counter()
        try:
            real_init(self, args, *rest, **kwargs)
        finally:
            spawned = time.perf_counter()
            _REC.launch(kind, name, spawned - begin)
            _REC.site(key, None)
            self._profile = (kind, _REC.phase, begin, key)

    def settle(self) -> None:
        mark = self.__dict__.pop("_profile", None)
        if mark and self.returncode is not None:
            lifetime = time.perf_counter() - mark[2]
            _REC.reaped(mark[0], mark[1], lifetime)
            _REC.site(mark[3], lifetime)

    def wait(self, *args, **kwargs):
        try:
            return real_wait(self, *args, **kwargs)
        finally:
            settle(self)

    def poll(self, *args, **kwargs):
        try:
            return real_poll(self, *args, **kwargs)
        finally:
            settle(self)

    subprocess.Popen.__init__ = init
    subprocess.Popen._wait = wait
    subprocess.Popen._internal_poll = poll
    tempfile.mkdtemp = _timed_fs("mkdtemp", tempfile.mkdtemp)
    shutil.rmtree = _timed_fs("rmtree", shutil.rmtree)
    shutil.copytree = _timed_fs("copytree", shutil.copytree)
    from _pytest import pathlib as pytest_paths
    from _pytest import tmpdir
    tmpdir.TempPathFactory.mktemp = _timed_fs("tmp_path", tmpdir.TempPathFactory.mktemp)
    # The run's base folder, and removing the older runs' ones beside it.
    tmpdir.make_numbered_dir_with_cleanup = _timed_fs("basetemp", tmpdir.make_numbered_dir_with_cleanup)
    pytest_paths.rm_rf = _timed_fs("pytest_rm_rf", pytest_paths.rm_rf)


if os.environ.get(OUT):
    _install()


def _set_phase(phase: str) -> None:
    if _REC:
        _REC.phase = phase


def _time_sqlite() -> None:
    """Time brindle's own database calls (its connection class), recorded as the fs op "sqlite": on
    Windows each commit flushes SQLite's log to disk, which costs far more there than on macOS."""
    try:
        from brindle import db
    except ImportError:
        return
    for name in ("execute", "executemany", "executescript", "commit"):
        method = getattr(db._Connection, name)
        if not hasattr(method, "__wrapped__"):
            setattr(db._Connection, name, _timed_fs("sqlite", method))


def pytest_sessionstart(session):
    if _REC:
        _REC.marks["session_start"] = time.time()
        _set_phase("collect")
        _time_sqlite()


def pytest_collection_finish(session):
    if _REC:
        _REC.marks["collection_finish"] = time.time()
        _REC.marks["collected"] = len(session.items)


def pytest_runtest_logstart(nodeid, location):
    if _REC:
        _REC.current = nodeid
        _REC.marks.setdefault("first_test", time.time())


def _phase_wrapper(phase: str):
    import pytest

    @pytest.hookimpl(wrapper=True, tryfirst=True)
    def hook(item):
        _set_phase(phase)
        try:
            return (yield)
        finally:
            _set_phase("between")
    return hook


try:
    pytest_runtest_setup = _phase_wrapper("setup")
    pytest_runtest_call = _phase_wrapper("call")
    pytest_runtest_teardown = _phase_wrapper("teardown")
except ImportError:         # the driver, not pytest, imported this module
    pass


def pytest_runtest_logreport(report):
    if not _REC:
        return
    test = _REC.tests.setdefault(report.nodeid, {})
    test[report.when] = round(report.duration, 4)
    if report.when == "call" or report.outcome != "passed":
        test.setdefault("outcome", report.outcome)


def pytest_runtest_logfinish(nodeid, location):
    if _REC:
        _REC.current = None
        _REC.marks["last_test_end"] = time.time()


def _temp_tree(config) -> dict:
    """This run's pytest-N folder: what a later pytest process removes when it ends (it keeps the
    newest three). The time is this process walking it, not removing it."""
    factory = getattr(config, "_tmp_path_factory", None)
    base = getattr(factory, "_basetemp", None)
    if base is None or not os.path.isdir(base):
        return {}
    begin, files, folders = time.perf_counter(), 0, 0
    for _, dirs, names in os.walk(base):
        folders += len(dirs)
        files += len(names)
    return {"files": files, "folders": folders, "walk_s": round(time.perf_counter() - begin, 3)}


def pytest_unconfigure(config):
    if not _REC:
        return
    _REC.marks["unconfigure"] = time.time()
    path = os.environ[OUT]
    found = {"marks": _REC.marks, "launches": _REC.launches, "other_programs": dict(_REC.other_names.most_common(15)),
             "fs": _REC.fs, "tests": _REC.tests, "sites": _REC.sites, "git_verbs": dict(_REC.git_verbs),
             "temp_tree": _temp_tree(config)}
    Path(path).write_text(json.dumps(found), encoding="utf-8")


# --- the driver -------------------------------------------------------------------------------

_TEMP: str | None = None       # --temp


def _environment(ci_path: bool) -> dict[str, str]:
    env = dict(os.environ)
    here = str(Path(__file__).resolve().parent)
    env["PYTHONPATH"] = os.pathsep.join(p for p in (here, env.get("PYTHONPATH")) if p)
    env["BRINDLE_TEST_DURATION_LIMIT"] = "0"
    if _TEMP:
        # pytest's base folder (pytest-of-<user>) is shared by every pytest run of the user, which
        # removes the older ones' trees: give this run its own.
        Path(_TEMP).mkdir(parents=True, exist_ok=True)
        env.update(TMPDIR=_TEMP, TEMP=_TEMP, TMP=_TEMP)
    if ci_path:
        env["PATH"] = os.pathsep.join(p for p in env["PATH"].split(os.pathsep) if p and not GIT_BIN.search(p))
    return env


def _sum_phases(table: dict[str, dict[str, list[float]]]) -> dict[str, dict[str, list[float]]]:
    """phase -> kind -> row, plus an "all" phase."""
    total: dict[str, list[float]] = {}
    for kinds in table.values():
        for kind, row in kinds.items():
            have = total.setdefault(kind, [0] * len(row))
            for i, value in enumerate(row):
                have[i] += value
    return {**table, "all": total}


def _rounded(value):
    if isinstance(value, float):
        return round(value, 3)
    if isinstance(value, list):
        return [_rounded(v) for v in value]
    if isinstance(value, dict):
        return {k: _rounded(v) for k, v in value.items()}
    return value


def _windows_job():
    """A Job Object: its accounting covers every process started in it, children included."""
    import ctypes
    from ctypes import wintypes
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateJobObjectW.restype = wintypes.HANDLE
    kernel.CreateJobObjectW.argtypes = (ctypes.c_void_p, wintypes.LPCWSTR)
    kernel.AssignProcessToJobObject.argtypes = (wintypes.HANDLE, wintypes.HANDLE)
    kernel.QueryInformationJobObject.argtypes = (wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD,
                                                 ctypes.c_void_p)
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)

    class Accounting(ctypes.Structure):
        _fields_ = [("TotalUserTime", ctypes.c_int64), ("TotalKernelTime", ctypes.c_int64),
                    ("ThisPeriodTotalUserTime", ctypes.c_int64), ("ThisPeriodTotalKernelTime", ctypes.c_int64),
                    ("TotalPageFaultCount", wintypes.DWORD), ("TotalProcesses", wintypes.DWORD),
                    ("ActiveProcesses", wintypes.DWORD), ("TotalTerminatedProcesses", wintypes.DWORD)]

    job = kernel.CreateJobObjectW(None, None)

    def read() -> dict:
        info = Accounting()
        kernel.QueryInformationJobObject(job, 1, ctypes.byref(info), ctypes.sizeof(info), None)
        kernel.CloseHandle(job)
        return {"cpu": (info.TotalUserTime + info.TotalKernelTime) / 1e7, "cpu_user": info.TotalUserTime / 1e7,
                "cpu_kernel": info.TotalKernelTime / 1e7, "processes": info.TotalProcesses}

    return lambda proc: kernel.AssignProcessToJobObject(job, int(proc._handle)), read


def _system_times() -> tuple[float, float] | None:
    """(busy, total) CPU seconds of the whole machine, all cores, since boot (Windows only)."""
    if not WINDOWS:
        return None
    import ctypes
    from ctypes import wintypes
    idle, kernel, user = (wintypes.FILETIME() for _ in range(3))
    ctypes.windll.kernel32.GetSystemTimes(ctypes.byref(idle), ctypes.byref(kernel), ctypes.byref(user))
    value = lambda t: (t.dwHighDateTime << 32 | t.dwLowDateTime) / 1e7  # noqa: E731
    total = value(kernel) + value(user)          # kernel time includes idle time
    return total - value(idle), total


class Load:
    """What else the machine did during a measurement: on Windows the share of all cores busy over the
    window and the cores' worth of it that the measured processes did not use; elsewhere the load
    average at both ends."""

    def __init__(self) -> None:
        self.began, self.times = time.perf_counter(), _system_times()
        self.loadavg = os.getloadavg()[0] if hasattr(os, "getloadavg") else None

    def end(self, own_cpu: float) -> dict:
        found: dict = {}
        if self.times:
            busy, total = _system_times()
            busy, total = busy - self.times[0], total - self.times[1]
            wall = time.perf_counter() - self.began
            found = {"busy_pct": round(100 * busy / total, 1) if total else None,
                     "others_cores": round(max(0.0, busy - own_cpu) / wall, 2) if wall else None}
        if self.loadavg is not None:
            found.update(loadavg_start=round(self.loadavg, 2), loadavg_end=round(os.getloadavg()[0], 2))
        return found


def run_measured(command: list[str], env: dict[str, str], output) -> dict:
    """Run to the end; wall seconds and the CPU seconds of the process and every descendant it reaped
    (on Windows every descendant at all, and how many processes there were)."""
    began, load = time.perf_counter(), Load()
    proc = subprocess.Popen(command, env=env, stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.STDOUT)
    if WINDOWS:
        assign, read = _windows_job()
        assign(proc)
        proc.wait()
        found = read()
    else:
        _, status, usage = os.wait4(proc.pid, 0)
        proc.returncode = os.waitstatus_to_exitcode(status)
        found = {"cpu": usage.ru_utime + usage.ru_stime, "cpu_user": usage.ru_utime, "cpu_kernel": usage.ru_stime}
    return {"exit": proc.returncode, "wall": time.perf_counter() - began, **found, "load": load.end(found["cpu"])}


def profile_file(file: str, scratch: Path, ci_path: bool, uv: bool) -> dict:
    name = file.replace("/", "__").replace("\\", "__")
    out, log = scratch / f"{name}.json", scratch / f"{name}.log"
    out.unlink(missing_ok=True)
    head = ["uv", "run", "--no-sync", "python"] if uv else [sys.executable]
    command = [*head, "-m", "pytest", file, "-q", "-p", "no:cacheprovider", "-p", "profile_suite_time",
               "--no-header", "--tb=line"]
    started = time.time()
    with log.open("wb") as output:
        measured = run_measured(command, {**_environment(ci_path), OUT: str(out), STARTED: str(started)}, output)
    code = measured.pop("exit")
    ended = time.time()
    if not out.exists():
        tail = log.read_text(encoding="utf-8", errors="replace").splitlines()[-5:]
        return {"file": file, "exit": code, "wall": round(ended - started, 3), "error": [_clean(t) for t in tail]}
    found = json.loads(out.read_text(encoding="utf-8"))
    m = found["marks"]
    tests = found["tests"]
    setup = sum(t.get("setup", 0) for t in tests.values())
    call = sum(t.get("call", 0) for t in tests.values())
    teardown = sum(t.get("teardown", 0) for t in tests.values())
    first, last = m.get("first_test", m["collection_finish"]), m.get("last_test_end", m["collection_finish"])
    phases = {
        "process_start_to_plugin": m["plugin_loaded"] - started,   # interpreter, pytest's import, uv
        "conftest_and_startup": m["session_start"] - m["plugin_loaded"],
        "collection": m["collection_finish"] - m["session_start"],
        "setup": setup, "call": call, "teardown": teardown,
        # hooks, reporting and fixture bookkeeping between the phases pytest times
        "between_tests": max(0.0, (last - first) - setup - call - teardown),
        "session_end": m["unconfigure"] - last,
        "exit": ended - m["unconfigure"],
    }
    outcomes = Counter(t.get("outcome", "passed") for t in tests.values())
    slowest = sorted(((t.get("setup", 0) + t.get("call", 0) + t.get("teardown", 0), k, t) for k, t in tests.items()),
                     reverse=True)[:5]
    return _rounded({
        "file": file, "exit": code, "wall": ended - started, "tests": len(tests), "outcomes": dict(outcomes),
        "measured": measured, "phases": phases,
        "launches": _sum_phases(found["launches"]), "other_programs": found["other_programs"],
        "fs": _sum_phases(found["fs"]),
        "sites": dict(sorted(found.get("sites", {}).items(), key=lambda kv: -kv[1][1])),
        "git_verbs": dict(Counter(found.get("git_verbs", {})).most_common()),
        "temp_tree": found.get("temp_tree", {}),
        "slowest": [{"test": _clean(k.split("::", 1)[-1])[:200], **{p: t.get(p, 0) for p in ("setup", "call", "teardown")},
                     "launches": t.get("launches", 0)} for _, k, t in slowest],
        "per_test": {_clean(k.split("::", 1)[-1])[:200]: t for k, t in tests.items()},
    })


def _machine() -> dict:
    import platform
    info = {"system": platform.system(), "release": platform.release(), "machine": platform.machine(),
            "python": platform.python_version(), "python_arch": platform.architecture()[0],
            "cpus": os.cpu_count(), "git": shutil.which("git") and _clean(shutil.which("git"))}
    if WINDOWS:
        info["processor"] = os.environ.get("PROCESSOR_ARCHITECTURE")
        info["processor_wow64"] = os.environ.get("PROCESSOR_ARCHITEW6432")
    return info


def run(args) -> int:
    target = Path(args.out).resolve()
    scratch = target.with_suffix(".files")
    scratch.mkdir(parents=True, exist_ok=True)
    began, load = time.time(), Load()
    with ThreadPoolExecutor(args.jobs) as pool:
        results = []
        for found in pool.map(lambda f: profile_file(f, scratch, args.ci_path, args.uv), args.files):
            results.append(found)
            print(found["file"], found["exit"], f"{found['wall']}s", flush=True)
    totals: dict[str, float] = {}
    for found in results:
        for phase, seconds in found.get("phases", {}).items():
            totals[phase] = totals.get(phase, 0) + seconds
        for key in ("wall", "cpu", "processes"):
            value = found.get("measured", {}).get(key, found.get(key) if key == "wall" else None)
            if value is not None:
                totals[f"file_{key}"] = totals.get(f"file_{key}", 0) + value
    report = {"machine": _machine(), "jobs": args.jobs, "ci_path": args.ci_path, "uv": args.uv,
              "elapsed": time.time() - began, "load": load.end(totals.get("file_cpu", 0)),
              "phase_totals": totals, "files": results}
    target.write_text(json.dumps(_rounded(report), indent=1) + "\n", encoding="utf-8")
    return 0


# --- modes: a process per file against one xdist run --------------------------------------------

_SUMMARY = re.compile(r"=+ (.*\b(passed|failed|error|skipped)\b.*?) =+\s*$", re.M)


def _summary(log: Path) -> str:
    text = log.read_text(encoding="utf-8", errors="replace")
    found = _SUMMARY.findall(text)
    return found[-1][0] if found else (text.strip().splitlines() or [""])[-1][:200]


def modes(args) -> int:
    """(a) one pytest process per file, --jobs at a time, as the test-windows job runs the suite;
    (b) one pytest run over the same files under xdist with --jobs workers. Wall and CPU of each."""
    target = Path(args.out).resolve()
    scratch = target.with_suffix(".files")
    scratch.mkdir(parents=True, exist_ok=True)
    env = _environment(args.ci_path)
    base = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "--no-header", "--tb=line"]
    found: dict = {"machine": _machine(), "jobs": args.jobs, "files": args.files}
    for repeat in range(args.repeat):
        def per_file_processes() -> dict:
            began, load = time.perf_counter(), Load()

            def one(file: str) -> dict:
                log = scratch / (file.replace("/", "__") + f".{repeat}.log")
                with log.open("wb") as output:
                    measured = run_measured([*base, file], env, output)
                return {"file": file, **measured, "summary": _summary(log)}

            with ThreadPoolExecutor(args.jobs) as pool:
                per_file = list(pool.map(one, args.files))
            a = {"wall": time.perf_counter() - began, "cpu": sum(f["cpu"] for f in per_file),
                 "processes": sum(f.get("processes", 0) for f in per_file) or None, "per_file": per_file}
            a["load"] = load.end(a["cpu"])
            return a

        def one_xdist_run() -> dict:
            log = scratch / f"xdist.{repeat}.log"
            with log.open("wb") as output:
                b = run_measured([*base, "-n", str(args.jobs), *args.files], env, output)
            b["summary"] = _summary(log)
            return b

        # Alternate which goes first, so a load that drifts doesn't favour one side every time.
        if repeat % 2:
            b = one_xdist_run()
            a = per_file_processes()
        else:
            a = per_file_processes()
            b = one_xdist_run()
        a["order"], b["order"] = (2, 1) if repeat % 2 else (1, 2)
        found.setdefault("per_file_processes", []).append(_rounded(a))
        found.setdefault("one_xdist_run", []).append(_rounded(b))
        print(f"repeat {repeat}: per-file wall {a['wall']:.1f}s cpu {a['cpu']:.1f}s load {a['load']} | "
              f"xdist wall {b['wall']:.1f}s cpu {b['cpu']:.1f}s load {b['load']}", flush=True)
    target.write_text(json.dumps(found, indent=1) + "\n", encoding="utf-8")
    return 0


# --- bytecode: import and collection with and without .pyc files -------------------------------

def _drop_pycache(roots: list[Path]) -> int:
    dropped = 0
    for root in roots:
        for folder in list(root.rglob("__pycache__")):
            shutil.rmtree(folder, ignore_errors=True)
            dropped += 1
    return dropped


def bytecode(args) -> int:
    """Import and collection of one test file (pytest --collect-only), as each per-file process pays
    it: with no .pyc for src, tests and the venv's site-packages (a fresh checkout after `uv sync`
    without --compile-bytecode, kept cold with PYTHONDONTWRITEBYTECODE), then with every .pyc
    written (what the first process leaves behind, or `uv sync --compile-bytecode`). The interpreter's
    own standard library keeps its .pyc in both. This removes __pycache__ folders in this checkout
    and its .venv only."""
    import sysconfig
    root = Path.cwd()
    roots = [root / "src", root / "tests", Path(sysconfig.get_paths()["purelib"])]
    roots = [r for r in roots if r.exists() and (r == root / "src" or r == root / "tests" or ".venv" in r.parts)]
    command = [sys.executable, "-m", "pytest", args.file, "--collect-only", "-q", "-p", "no:cacheprovider"]
    scratch = Path(args.out).resolve().with_suffix(".files")
    scratch.mkdir(parents=True, exist_ok=True)
    found: dict = {"machine": _machine(), "file": args.file, "roots": [_clean(str(r)) for r in roots]}

    def measure(label: str, env: dict) -> None:
        runs = []
        for i in range(args.count):
            with (scratch / f"{label}.{i}.log").open("wb") as output:
                runs.append(run_measured(command, env, output))
        walls, cpus = sorted(r["wall"] for r in runs), sorted(r["cpu"] for r in runs)
        found[label] = {"median_wall": round(walls[len(walls) // 2], 3), "median_cpu": round(cpus[len(cpus) // 2], 3),
                        "min_wall": round(walls[0], 3), "runs": len(runs)}
        print(label, found[label], flush=True)

    env = _environment(False)
    found["pycache_folders_dropped"] = _drop_pycache(roots)
    measure("no_pyc", {**env, "PYTHONDONTWRITEBYTECODE": "1"})
    with (scratch / "warmup.log").open("wb") as output:
        found["first_run_writing_pyc"] = _rounded(run_measured(command, env, output))
    measure("with_pyc", env)
    Path(args.out).write_text(json.dumps(found, indent=1) + "\n", encoding="utf-8")
    return 0


# --- micro ------------------------------------------------------------------------------------

def _time_each(count: int, step) -> dict:
    times = []
    for _ in range(count):
        begin = time.perf_counter()
        step()
        times.append(time.perf_counter() - begin)
    times.sort()
    return {"count": count, "median_ms": round(times[len(times) // 2] * 1000, 2),
            "min_ms": round(times[0] * 1000, 2), "max_ms": round(times[-1] * 1000, 2)}


def _quiet(command, **kwargs) -> None:
    subprocess.run(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **kwargs)


def _git_env() -> dict[str, str]:
    return {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
            "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com"}


def _remove_tree(path: Path) -> None:
    """Remove a tree as pytest's rm_rf does: a read-only file (git's objects; Windows refuses to delete
    one) is made writable and removed again from the error handler."""
    import stat

    def writable_then_remove(func, target, _):
        os.chmod(target, stat.S_IWRITE)
        func(target)
    if sys.version_info >= (3, 12):
        shutil.rmtree(path, onexc=writable_then_remove)
    else:
        shutil.rmtree(path, onerror=writable_then_remove)


def micro(args) -> int:
    n = args.count
    found: dict[str, dict] = {"machine": _machine()}
    ops: dict[str, dict] = {}
    ops["python -c pass"] = _time_each(n, lambda: _quiet([sys.executable, "-c", "pass"]))
    ops["python -c 'import pytest'"] = _time_each(n, lambda: _quiet([sys.executable, "-c", "import pytest"]))
    ops["python -c 'import brindle.cli'"] = _time_each(max(3, n // 4),
                                                       lambda: _quiet([sys.executable, "-c", "import brindle.cli"]))
    if shutil.which("uv"):
        ops["uv run --no-sync python -c pass"] = _time_each(n, lambda: _quiet(["uv", "run", "--no-sync", "python", "-c", "pass"]))
    git = shutil.which("git")
    if git:
        ops["git --version (PATH)"] = _time_each(n, lambda: _quiet([git, "--version"]))
        if WINDOWS:
            # Git\cmd\git.exe starts Git\mingw64\bin\git.exe: two processes for each git run.
            for folder in ("mingw64", "clangarm64"):
                inner = Path(git).resolve().parent.parent / folder / "bin" / "git.exe"
                if inner.exists():
                    ops[f"git --version ({folder} binary, no launcher)"] = _time_each(
                        n, lambda inner=inner: _quiet([str(inner), "--version"]))
    for mux in ("psmux", "tmux"):
        if shutil.which(mux):
            ops[f"{mux} -V"] = _time_each(n, lambda: _quiet([shutil.which(mux), "-V"]))
    with tempfile.TemporaryDirectory() as tmp:
        base = Path(tmp)
        if git:
            counter = iter(range(10**6))
            ops["git init (fresh folder)"] = _time_each(n, lambda: _quiet([git, "init", "-q", str(base / f"i{next(counter)}")]))
            repo = base / "repo"
            repo.mkdir()
            env = _git_env()
            _quiet([git, "init", "-q", "-b", "main"], cwd=repo, env=env)
            for i in range(20):
                (repo / f"f{i}.py").write_text("x = 1\n")
            _quiet([git, "add", "-A"], cwd=repo, env=env)
            _quiet([git, "commit", "-qm", "init"], cwd=repo, env=env)
            ops["git status (20-file repo)"] = _time_each(n, lambda: _quiet([git, "status", "--porcelain"], cwd=repo))
            copies = iter(range(10**6))

            def copy_repo() -> None:
                dest = base / f"copy{next(copies)}"
                shutil.copytree(repo, dest, symlinks=True)
            ops["copytree small git repo"] = _time_each(n, copy_repo)
            files = sum(1 for p in repo.rglob("*") if p.is_file())
            ops["copytree small git repo"]["files"] = files
            removals = iter(range(10**6))
            ops["remove small git repo copy (as pytest does)"] = _time_each(
                n, lambda: _remove_tree(base / f"copy{next(removals)}"))
            left = sum(1 for p in base.glob("copy*"))
            ops["remove small git repo copy (as pytest does)"]["copies_left"] = left
        ops["mkdtemp + rmtree (empty)"] = _time_each(n * 5, lambda: shutil.rmtree(tempfile.mkdtemp(dir=base)))

        def thousand() -> None:
            folder = Path(tempfile.mkdtemp(dir=base))
            for i in range(1000):
                (folder / f"{i}.txt").write_bytes(b"x")
            shutil.rmtree(folder)
        ops["1000 files written + rmtree"] = _time_each(3, thousand)
        for sync in ("FULL", "NORMAL", "OFF"):
            ops[f"sqlite WAL autocommit insert, synchronous={sync}"] = _sqlite_commits(base, sync, n * 10)
    found["ops"] = ops
    if WINDOWS:
        found["defender_realtime"] = _defender()
    Path(args.out).write_text(json.dumps(found, indent=1) + "\n", encoding="utf-8")
    print(json.dumps(found, indent=1))
    return 0


def _sqlite_commits(base: Path, sync: str, n: int) -> dict:
    """One write per transaction, as brindle's DB does (WAL, isolation_level=None): each insert commits,
    and with synchronous=FULL each commit flushes the log to disk."""
    import sqlite3
    path = base / f"commits-{sync}.db"
    conn = sqlite3.connect(path, isolation_level=None)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute(f"PRAGMA synchronous={sync}")
    conn.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, v TEXT)")
    try:
        return _time_each(n, lambda: conn.execute("INSERT INTO t (v) VALUES ('x')"))
    finally:
        conn.close()


def _defender():
    """Windows Defender's real-time scanning, read only (it scans every file made and every program started)."""
    done = subprocess.run(["powershell", "-NoProfile", "-Command",
                           "(Get-MpComputerStatus).RealTimeProtectionEnabled"],
                          capture_output=True, text=True, stdin=subprocess.DEVNULL)
    return done.stdout.strip() or _clean(done.stderr.strip())[:200]


# --- cprofile ---------------------------------------------------------------------------------

def cprofile(args) -> int:
    import pstats
    target = Path(args.out).resolve()
    raw = target.with_suffix(".prof")
    command = [sys.executable, "-m", "cProfile", "-o", str(raw), "-m", "pytest", args.file, "-q",
               "-p", "no:cacheprovider", "--no-header", "--tb=line"]
    began = time.time()
    done = subprocess.run(command, env=_environment(args.ci_path), stdin=subprocess.DEVNULL,
                          capture_output=True, text=True, errors="replace")
    stats = pstats.Stats(str(raw))
    total = stats.total_tt

    def row(func, entry) -> dict:
        calls, primitive, own, cumulative, _ = entry
        path, line, name = func
        where = _clean(path.replace("\\", "/"))
        where = re.sub(r"^.*?/(site-packages|Lib|lib/python3\.\d+|src|tests)/", r"\1/", where)
        return {"function": f"{where}:{line}({name})", "calls": calls, "own_s": round(own, 3),
                "cumulative_s": round(cumulative, 3)}

    entries = list(stats.stats.items())
    by_cum = sorted(entries, key=lambda e: e[1][3], reverse=True)[:args.top]
    by_own = sorted(entries, key=lambda e: e[1][2], reverse=True)[:args.top]
    found = {"machine": _machine(), "file": args.file, "exit": done.returncode, "wall": round(time.time() - began, 2),
             "profiled_total_s": round(total, 2), "summary": _clean(done.stdout.strip().splitlines()[-1] if done.stdout.strip() else ""),
             "top_cumulative": [row(f, e) for f, e in by_cum], "top_own": [row(f, e) for f, e in by_own]}
    target.write_text(json.dumps(found, indent=1) + "\n", encoding="utf-8")
    raw.unlink(missing_ok=True)
    print(json.dumps({k: found[k] for k in ("file", "exit", "wall", "profiled_total_s", "summary")}))
    return 0


# --- compare ----------------------------------------------------------------------------------

def compare(args) -> int:
    a, b = (json.loads(Path(p).read_text(encoding="utf-8")) for p in (args.a, args.b))
    label = lambda r: f"{r['machine']['system']} {r['machine']['machine']}"  # noqa: E731
    print(f"{'phase':28} {label(a):>18} {label(b):>18} {'ratio':>7}")
    for phase in a["phase_totals"]:
        x, y = a["phase_totals"][phase], b["phase_totals"].get(phase, 0)
        print(f"{phase:28} {x:18.1f} {y:18.1f} {(y / x if x else 0):7.1f}")
    print()
    print(f"{'file':40} {'wall a':>9} {'wall b':>9} {'ratio':>7}")
    files_b = {f["file"]: f for f in b["files"]}
    for f in a["files"]:
        other = files_b.get(f["file"], {})
        print(f"{f['file']:40} {f['wall']:9.1f} {other.get('wall', 0):9.1f} {other.get('wall', 0) / f['wall']:7.1f}")

    def launches(report: dict) -> dict[tuple[str, str], list[float]]:
        found: dict[tuple[str, str], list[float]] = {}
        for f in report["files"]:
            for phase, kinds in f.get("launches", {}).items():
                for kind, row in kinds.items():
                    have = found.setdefault((phase, kind), [0, 0.0, 0.0, 0])
                    for i, value in enumerate(row):
                        have[i] += value
        return found

    print("\nprocess launches: count, seconds starting, seconds until reaped (a | b)")
    la, lb = launches(a), launches(b)
    for key in sorted(set(la) | set(lb)):
        x, y = la.get(key, [0, 0, 0, 0]), lb.get(key, [0, 0, 0, 0])
        print(f"{key[0]:9} {key[1]:7} {x[0]:6.0f} {x[1]:7.1f} {x[2]:7.1f} | {y[0]:6.0f} {y[1]:7.1f} {y[2]:7.1f}")

    def fs(report: dict) -> dict[str, list[float]]:
        found: dict[str, list[float]] = {}
        for f in report["files"]:
            for op, row in f.get("fs", {}).get("all", {}).items():
                have = found.setdefault(op, [0, 0.0])
                have[0] += row[0]
                have[1] += row[1]
        return found

    print("\ntemporary folders: calls, seconds (a | b)")
    fa, fb = fs(a), fs(b)
    for op in sorted(set(fa) | set(fb)):
        x, y = fa.get(op, [0, 0]), fb.get(op, [0, 0])
        print(f"{op:14} {x[0]:6.0f} {x[1]:7.1f} | {y[0]:6.0f} {y[1]:7.1f}")
    return 0


def sites(args) -> int:
    """Which fixtures, helpers and brindle functions launched the processes of a `run`."""
    report = json.loads(Path(args.run).read_text(encoding="utf-8"))
    by: dict[str, dict[str, list[float]]] = {"test site": {}, "product site": {}, "phase, test site, product site": {}}
    verbs: Counter[str] = Counter()
    for f in report["files"]:
        verbs.update(f.get("git_verbs", {}))
        for key, (count, seconds) in f.get("sites", {}).items():
            phase, kind, test, product = key.split("|")
            if kind != args.kind:
                continue
            for label, name in (("test site", test), ("product site", product),
                                ("phase, test site, product site", f"{phase:8} {test}  <-  {product}")):
                row = by[label].setdefault(name, [0, 0.0])
                row[0] += count
                row[1] += seconds
    for label, rows in by.items():
        total = sum(r[0] for r in rows.values())
        print(f"\n{args.kind} launches by {label} (of {total:.0f}): launches, seconds until reaped")
        for name, (count, seconds) in sorted(rows.items(), key=lambda kv: -kv[1][0])[:args.top]:
            print(f"{count:7.0f} {seconds:8.1f}  {name}")
    if args.kind == "git":
        print("\ngit subcommands:", ", ".join(f"{v} {n}" for v, n in verbs.most_common(args.top)))
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    running = commands.add_parser("run")
    running.add_argument("out")
    running.add_argument("files", nargs="+")
    running.add_argument("--jobs", type=int, default=1)
    running.add_argument("--ci-path", action="store_true")
    running.add_argument("--uv", action="store_true")
    both = commands.add_parser("modes")
    both.add_argument("out")
    both.add_argument("files", nargs="+")
    both.add_argument("--jobs", type=int, default=2)
    both.add_argument("--repeat", type=int, default=1)
    both.add_argument("--ci-path", action="store_true")
    cache = commands.add_parser("bytecode")
    cache.add_argument("out")
    cache.add_argument("file")
    cache.add_argument("--count", type=int, default=5)
    timing = commands.add_parser("micro")
    timing.add_argument("out")
    timing.add_argument("--count", type=int, default=20)
    profiling = commands.add_parser("cprofile")
    profiling.add_argument("out")
    profiling.add_argument("file")
    profiling.add_argument("--top", type=int, default=40)
    profiling.add_argument("--ci-path", action="store_true")
    where = commands.add_parser("sites")
    where.add_argument("run")
    where.add_argument("--kind", default="git")
    where.add_argument("--top", type=int, default=25)
    comparing = commands.add_parser("compare")
    comparing.add_argument("a")
    comparing.add_argument("b")
    for sub in (running, both, cache, profiling):
        sub.add_argument("--temp", help="the tests' temporary folder (TMPDIR, TEMP, TMP), this run's own")
    args = parser.parse_args()
    global _TEMP
    _TEMP = getattr(args, "temp", None) and str(Path(args.temp).resolve())
    return {"run": run, "modes": modes, "bytecode": bytecode, "micro": micro, "cprofile": cprofile,
            "compare": compare, "sites": sites}[args.command](args)


if __name__ == "__main__":
    sys.exit(main())
