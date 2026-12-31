"""Scoped checks: with ``scoped_checks: "infer"`` a worker's branch runs only
the tests its changes reach for a plain pytest check.

``checks`` in ``.brindle/config.json`` is a list of command strings, and stays
one. A check that is a bare pytest invocation (``pytest ...``, ``python -m
pytest ...``, ``uv run pytest ...``, options only) is narrowed; a command that
names tests itself, and every other command, runs in full.

On a worker's branch (never the supervisor's checkout or a session branch,
which always run every check in full) the files the branch changed since it
left its base decide what runs:

- none changed: the check is skipped (it passes);
- one matches ``INFER_FULL_WHEN`` (conftest, pytest and project config, a
  lockfile that isn't another ecosystem's) or is under ``.brindle/``, or the scope can't be worked out: the
  command runs in full;
- otherwise changed files that aren't ``.py`` are ignored (pytest can't be
  affected by them), and if none is left the check is skipped; the command
  runs on the test files the branch touched plus the
  tests ``graphify affected`` reaches from each changed symbol. A changed file
  the graph can't map, or a symbol it reaches no test from, is resolved
  through the tests that import its module (``Imports``); more tests than
  ``scoped_checks_max_files`` run only the branch's own and namesake tests.
  Only a changed file no import can name (outside any package) runs the full
  suite, after a one-line note saying why. So does a selection that comes out
  empty, after trying the changed modules' namesake tests (``tests/test_<module>.py``):
  a scoped check never passes by running nothing.

With ``scoped_checks: "coverage"`` (the repo's tests need pytest-cov) the
tests are chosen by a per-test coverage map instead (``brindle.coverage_map``):
each passing full run of the check records one, and a narrowed run selects
the single tests (node ids) that executed the functions the change edits, plus
the branch's own and namesake test files. More than ``scoped_checks_max_tests``
tests run only the most specific to the change (``coverage_map.rank``), the
branch's own and namesake tests first, after a one-line note. With a missing
or stale map, worker checks use graph and import scoping and other checks
run in full and record coverage. If inference cannot identify any test
files, the worker runs plain pytest in full. Filtered worker checks pass
all inferred files to pytest so the file cap cannot remove the only
matching tests. A change no test executes skips it when the map is usable.
Coverage mode also replaces a trailing ``tests`` root with the selected
targets. Marker and keyword filters discard whole selected files that
collect no matching tests; filtered checks run in full for conftest changes.
The session checkout's check after brindle merges origin into it
(``session_sync.run_checks``) is narrowed the same way, to what the merge
brought in, and so is the run before a PR (``gates.pr_checked``), to what the
branch changes since it left the PR's base (``pr_diff``): CI runs the full
suite there. A repo without CI sets ``pre_pr_full`` to run it in full.

Every check on a worker's branch also gets ``BRINDLE_CHANGED_FILES`` (see
``changed_files``), so a script can narrow itself.

Patterns are ``fnmatch`` globs on repo-relative paths, where ``*`` also
crosses ``/`` and a leading ``**/`` may match nothing.
"""

from __future__ import annotations

import ast
import json
import re
import shlex
import subprocess
from dataclasses import dataclass, field
from fnmatch import fnmatch
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING

from brindle import duration_rerun, git, pidctl, spawn

if TYPE_CHECKING:
    from brindle.db import DB, Workspace

ALWAYS_FULL = (".brindle/**",)   # under here only a change to how checks run counts (``_changes_checks``)
CHECK_KEYS = ("checks", "setup", "scoped_checks", "scoped_checks_max_files",   # what a config change must touch
              "scoped_checks_max_tests", "pre_pr_full")
CAP_NOTE = ("brindle: this change reaches more than {max} test files (scoped_checks_max_files); ran only the "
            "branch's own and namesake tests ({tests}). The full suite runs in CI on the PR.")
COVERAGE_CAP_NOTE = ("brindle: the coverage map says this change reaches {n} tests, more than {max} "
                     "(scoped_checks_max_tests); ran only the most specific to it, its own and namesake tests "
                     "first (its own test files always run). The full suite runs in CI on the PR.")
FULL_NOTE = "brindle: ran this check in full because {why}."
MAX_SYMBOLS = 30         # more changed symbols than this: use their modules' importing tests instead
GRAPHIFY_SECONDS = 60
COLLECT_SECONDS = 120    # pytest --collect-only of one test file, to divide it under scoped_checks_max_tests
SKIPPED = "skipped: "     # run_checked's output for a skipped check starts with this
NOTHING_IN_SCOPE = "brindle: nothing in scope"   # a check script prints this when it had nothing to run
_HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@", re.M)
_AFFECTED_FILE = re.compile(r"\s(\S+\.py):L\d+\s*$", re.M)


@dataclass
class CheckScope:
    full_when: list[str] = field(default_factory=list)
    coverage: bool = False   # select tests by the per-test coverage map (``brindle.coverage_map``)


_PYTEST_PREFIX = ("pytest",), ("python", "-m", "pytest"), ("python3", "-m", "pytest"), ("uv", "run", "pytest"), \
    ("uv", "run", "python", "-m", "pytest"), ("uv", "run", "python3", "-m", "pytest")
_VALUE_OPTIONS = {"-n", "-m", "-k", "-p", "-o", "-c", "--maxfail", "--tb", "--durations", "--rootdir", "--ignore",
                  "--deselect", "--dist", "--cov", "--timeout", "--junitxml", "-W", "--basetemp"}
INFER_FULL_WHEN = ["**/conftest.py", "**/pyproject.toml", "**/setup.cfg", "**/pytest.ini", "**/tox.ini",
                   "**/*.lock", "**/requirements*.txt"]
# Other ecosystems' lockfiles that ``*.lock`` catches. Like any file that isn't Python they change nothing
# pytest runs (npm's package-lock.json isn't matched at all). Cargo.lock may: see runs_full.
_ANY_LOCK = "**/*.lock"
OTHER_LOCKS = ("**/yarn.lock", "**/bun.lock", "**/deno.lock", "**/Gemfile.lock", "**/composer.lock", "**/Podfile.lock")
NOTICE = ("brindle now runs only the tests a worker branch's changes reach for a plain pytest check (`{cmd}`), "
          "using the code graph. To always run it in full, set "
          '`"scoped_checks": "off"` in .brindle/config.json (or ~/.brindle/config.json).')


def pytest_selectors(cmd: str) -> bool | None:
    """None when ``cmd`` is not a plain pytest command (no shell composition);
    else whether it names tests itself (a positional argument, not an option
    or an option's value)."""
    paths = _pytest_paths(cmd)
    return None if paths is None else bool(paths)


def _pytest_paths(cmd: str) -> list[str] | None:
    if "$" in cmd or "`" in cmd:
        return None
    try:
        lex = shlex.shlex(cmd, posix=True, punctuation_chars=True)
        lex.whitespace_split = True
        toks = list(lex)
    except ValueError:
        return None
    if any(set(t) <= set("();<>|&") for t in toks):   # an unquoted shell operator
        return None
    head = next((h for h in _PYTEST_PREFIX if tuple(toks[:len(h)]) == h), None)
    if head is None:
        return None
    paths, value = [], False
    for tok in toks[len(head):]:
        if value:
            value = False
        elif tok.startswith("-"):
            value = tok in _VALUE_OPTIONS
        else:
            paths.append(tok)
    return paths


def affected_checks(ws: Workspace, base: str, files: list[str], commands: list[str]) -> set[str]:
    """Match pytest commands to the test files reached by the diff.

    Other commands have no inferred file coverage and run at the pre-PR gate.
    """
    selectors = {}
    for cmd in commands:
        if (paths := _pytest_paths(cmd)) is not None:
            selectors[cmd] = [PurePosixPath(path.split("::", 1)[0]).as_posix() for path in paths]
    if not selectors or not files:
        return set()
    if any(runs_full(ws.path, f, INFER_FULL_WHEN) or matches(f, ALWAYS_FULL) and _changes_checks(ws, base, f) for f in files):
        return set(selectors)
    python = collectable(Path(ws.path), [f for f in files if f.endswith(".py")])
    affected = {f for f in python if is_test_file(f)}
    if python:
        try:
            affected.update(pytest_targets(ws, base, python) or capped_targets(ws, python))
        except Unscoped:
            return set(selectors)
        if not affected:
            return set(selectors)
    # Explicit selectors can collect any named file.
    named = affected | set(files)
    return {cmd for cmd, paths in selectors.items()
            if (bool(affected) if not paths else any(
                p == "." or f == p or f.startswith(p + "/") for p in paths for f in named))}


def inferred(cmd: str, mode: str | None) -> CheckScope | None:
    """The scope ``scoped_checks: "infer"`` gives ``cmd``: pytest on the
    affected tests when it is a plain pytest command that picks no tests
    itself, else None. Coverage mode also replaces a trailing ``tests`` root."""
    candidate = _without_tests_root(cmd) if mode == "coverage" else cmd
    if mode in (None, "infer", "coverage") and pytest_selectors(candidate) is False:
        if mode == "coverage":   # a conftest's fixtures run inside each test's coverage context
            full_when = INFER_FULL_WHEN if _filters(cmd) else [p for p in INFER_FULL_WHEN if p != "**/conftest.py"]
            return CheckScope(full_when, coverage=True)
        return CheckScope(INFER_FULL_WHEN)
    return None


def _without_tests_root(cmd: str) -> str:
    """A trailing full-suite root can be replaced by coverage targets.
    Explicit files and other directories keep their caller-chosen scope.
    The root is cut off the line as written: joining its words again would
    quote them for sh, which cmd.exe doesn't read."""
    root = _TESTS_ROOT.search(cmd)
    if root and pytest_selectors(cmd) is True and pytest_selectors(cmd[:root.start()]) is False:
        return cmd[:root.start()]
    return cmd


_TESTS_ROOT = re.compile(r"""\s+(["']?)(?:\./)?tests/?\1\s*$""")


def _changes_checks(ws: Workspace, base: str, path: str) -> bool:
    """Whether a change to ``path`` under ``.brindle/`` changes how checks run:
    a config file whose ``CHECK_KEYS`` differ from ``base`` (or that can't be
    read as JSON). Rules, notes and other files there change no test."""
    if PurePosixPath(path).name not in ("config.json", "config.local.json"):
        return False
    try:
        now = (Path(ws.path) / path).read_text(encoding="utf-8") if (Path(ws.path) / path).is_file() else "{}"
        then = git.run(["show", f"{base}:{path}"], ws.path).stdout \
            if git.ok(["cat-file", "-e", f"{base}:{path}"], ws.path) else "{}"
        old, new = json.loads(then), json.loads(now)
    except (OSError, ValueError, git.GitError):
        return True
    if not isinstance(old, dict) or not isinstance(new, dict):
        return True
    return any(old.get(k) != new.get(k) for k in CHECK_KEYS)


def recording(ws: Workspace, run: str, cfg):
    """Record eligible full runs of ``cfg``'s coverage-scoped checks.
    The worker's plain pytest safety fallback invokes the check via ``exec``."""
    from brindle import coverage_map

    for check in cfg.checks:
        scope = inferred(check, cfg.scoped_checks)
        if scope is not None and scope.coverage and (run == check or run.endswith("; " + check)):
            return coverage_map.Recording.start(ws.repo_root, ws.path, check, run)
    return None


def notice_command(cfg) -> str | None:
    """The first pytest check of ``cfg`` when ``scoped_checks`` is unset."""
    if cfg.scoped_checks is not None:
        return None
    return next((c for c in cfg.checks if pytest_selectors(c) is not None), None)


def deliver_notice(db: DB, repo_root: str, to_id: str) -> bool:
    """Tell the person in supervisor chat ``to_id``, once per repo, that
    inferred scoping exists. False when there was nothing to tell. The repo
    is claimed with an exclusive create before sending, so concurrent
    sidebars (and other repos' claims) can't announce it twice or overwrite
    each other."""
    import hashlib
    import os

    from brindle import agents
    from brindle.config import brindle_home, load_repo_config

    try:
        cmd = notice_command(load_repo_config(repo_root))
    except ValueError:
        return False
    if cmd is None:
        return False
    claim = brindle_home() / "scoped-checks-notice" / hashlib.sha256(str(repo_root).encode()).hexdigest()
    claim.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.close(os.open(claim, os.O_CREAT | os.O_EXCL | os.O_WRONLY))
    except FileExistsError:
        return False
    try:
        agents.send_message(db, to_id, "[brindle: a notice for the person to read; just mention it to them.] "
                            + NOTICE.format(cmd=cmd), sender_id=None)
    except agents.AgentError:
        claim.unlink(missing_ok=True)   # no supervisor right now: try again later
        return False
    return True


def matches(path: str, patterns) -> bool:
    return any(fnmatch(path, p) or (p.startswith("**/") and fnmatch(path, p[3:])) for p in patterns)


def runs_full(root: str, path: str, full_when: list[str]) -> bool:
    """Whether a change to ``path`` in the checkout ``root`` can reach every Python test.
    A Cargo.lock can, through a Rust extension the package builds, unless it is
    inside a JavaScript app's own folder (a Tauri app's). A lockfile the repo's
    config names itself always counts."""
    if matches(path, [p for p in full_when if p != _ANY_LOCK]):
        return True
    if _ANY_LOCK not in full_when or not matches(path, [_ANY_LOCK]) or matches(path, OTHER_LOCKS):
        return False
    lock = PurePosixPath(path)
    return lock.name != "Cargo.lock" or not any(
        Path(root, folder, "package.json").is_file() for folder in list(lock.parents)[:-1])


def is_worker_branch(db: DB, ws: Workspace) -> bool:
    from brindle import agents

    return ws.kind == "worktree" and bool(ws.base_branch) and agents.workspace_worker(db, ws) is not None


def changed_files(db: DB, ws: Workspace) -> tuple[str, list[str]] | None:
    """(merge base, repo-relative files changed since it) on a worker's
    branch; None anywhere else, or when git can't say."""
    if not is_worker_branch(db, ws):
        return None
    try:
        base = git.out(["merge-base", ws.base_branch, "HEAD"], ws.path)
        return base, git.paths(["diff", "--name-only", "--no-renames", base], ws.path)
    except git.GitError:
        return None


def pr_diff(ws: Workspace) -> tuple[str, list[str]] | None:
    """(merge base, files changed since it) of ``ws``'s branch against the
    branch its PR goes to (``origin/<base>`` when origin has it: what the PR
    shows), as ``changed_files`` gives a worker's branch; None when there is
    no base or git can't say (then the check runs in full)."""
    if not ws.base_branch:
        return None
    base = ws.base_branch
    ref = f"origin/{base}" if git.remote_branch_exists(ws.path, base) else base
    try:
        start = git.out(["merge-base", ref, "HEAD"], ws.path)
        return start, git.paths(["diff", "--name-only", "--no-renames", start], ws.path)
    except git.GitError:
        return None


class ScopedRun(str):
    """A narrowed command that knows what it selects, so its run starts no more
    workers than that needs: ``selected`` maps each selector to its tests,
    ``estimated`` when a count came from scanning the source."""

    selected: dict[str, int]
    estimated: bool

    def __new__(cls, run: str, selected: dict[str, int], estimated: bool) -> ScopedRun:
        self = super().__new__(cls, run)
        self.selected, self.estimated = selected, estimated
        return self

    @property
    def tests(self) -> int | None:
        """About how many tests it runs; None when it can't tell."""
        return sum(self.selected.values()) or None


# A ``-n`` as written on a pytest command line.
_WORKERS = re.compile(r"(?:^|\s)(?:-n\s*=?|--numprocesses[=\s])\s*(\d+|auto|logical)(?=$|[\s)])")


def named_workers(cmd: str) -> int | str | None:
    """What ``cmd`` itself says of its pytest workers: the number it names (the
    largest, of several), else "auto" (``-n auto`` or ``-n logical``), else
    None: it shows no ``-n``. Config files and wrappers aren't looked into."""
    said = [value for part in re.split(r"[;&|\n]+", cmd)
            if (pytest := duration_rerun._PYTEST_WORD.search(part))
            for value in _WORKERS.findall(part[pytest.end():])]
    numbers = [int(value) for value in said if value.isdigit()]
    return max(numbers) if numbers else "auto" if said else None


_TEST_DEF = re.compile(r"^\s*(?:async\s+)?def test", re.M)


def _tests_in(root: Path, file: str) -> int:
    """The test functions written in ``file`` (a parametrized one counts once)."""
    try:
        return len(_TEST_DEF.findall((root / file).read_text(encoding="utf-8")))
    except (OSError, ValueError):
        return 0


def command(ws: Workspace, cmd: str, scope: CheckScope | None, diff: tuple[str, list[str]] | None,
            max_files: int = 0, max_tests: int = 0, *, sha: str | None = None, worker: bool = False) -> str | None:
    """What to run for check ``cmd`` in ``ws`` given its ``changed_files``:
    ``cmd`` itself, a narrower command, or None when nothing changed.
    ``max_files`` (0: no cap): more selected test files than this run only
    the branch's own test files and the changed modules' namesake tests,
    after a one-line note saying so. With a coverage map, ``max_tests`` (0:
    no cap) caps the tests instead (``_by_coverage``). With ``sha`` (for a
    clean checkout at commit ``sha``), the computed command is cached on disk
    so ``_warm-checks``, ``_review-after-checks`` and the merge gate share it.
    ``worker`` enables nearby coverage maps and the inference fallback for
    ordinary worker checks."""
    if scope is None or diff is None:
        return cmd
    worker_coverage = worker and scope.coverage
    cache_path = _scope_cache_path(ws, cmd, scope, diff, max_files, max_tests, sha, worker_coverage) if sha else None
    if cache_path is not None:
        try:
            cached = json.loads(cache_path.read_text(encoding="utf-8"))
            if isinstance(cached, dict) and "run" in cached:
                if cached.get("selected"):
                    return ScopedRun(cached["run"], cached["selected"], cached.get("estimated", True))
                return cached["run"]
        except (OSError, ValueError):
            pass
    run = _compute_command(ws, cmd, scope, diff, max_files, max_tests, worker_coverage)
    if cache_path is not None:
        _write_scope_cache(cache_path, run)
    return run


SCOPE_CACHE_TTL = 86400   # seconds cached scoped commands stay on disk


def _scope_cache_path(ws: Workspace, cmd: str, scope: CheckScope, diff: tuple[str, list[str]],
                      max_files: int, max_tests: int, sha: str, worker_coverage: bool) -> Path | None:
    import hashlib

    from brindle import codemap, coverage_map
    from brindle.config import brindle_home

    repo_root = getattr(ws, "repo_root", None)
    if not repo_root:
        return None
    maps_stamp = None
    graph_stamp = None
    if scope.coverage:
        maps = coverage_map.map_files(repo_root, cmd)
        if not maps and not worker_coverage:
            return None   # no map on disk yet: don't cache the full-run fallback
        maps_stamp = [(path.name, st.st_ino, st.st_mtime_ns, st.st_size) for path, st in maps]
    if not scope.coverage or worker_coverage:
        gp = codemap.graph_path(ws)
        try:
            st = gp.stat() if gp is not None else None
        except OSError:
            st = None
        graph_stamp = [str(gp), st.st_ino, st.st_mtime_ns, st.st_size] if st is not None else None
    payload = json.dumps([str(repo_root), sha, diff[0], diff[1], cmd, scope.coverage,
                          list(scope.full_when), max_files, max_tests, maps_stamp, graph_stamp, worker_coverage],
                         separators=(",", ":"))
    repo_key = hashlib.sha256(str(repo_root).encode()).hexdigest()[:16]
    entry_key = hashlib.sha256(payload.encode()).hexdigest()[:24]
    return brindle_home() / "scope-cache" / repo_key / f"{entry_key}.json"


def _write_scope_cache(path: Path, run: str | None) -> None:
    import time

    from brindle import coverage_map

    try:
        coverage_map._write_atomic(path, json.dumps({"run": run, "selected": getattr(run, "selected", None),
                                                     "estimated": getattr(run, "estimated", True)},
                                                    separators=(",", ":")))
        cutoff = time.time() - SCOPE_CACHE_TTL
        for old in path.parent.glob("*.json"):
            if old != path:
                try:
                    if old.stat().st_mtime < cutoff:
                        old.unlink(missing_ok=True)
                except OSError:
                    pass
    except OSError:
        pass


def _compute_command(ws: Workspace, cmd: str, scope: CheckScope, diff: tuple[str, list[str]],
                     max_files: int, max_tests: int, worker_coverage: bool) -> str | None:
    base, changed = diff
    if not changed:
        return None
    if any(matches(f, ALWAYS_FULL) and _changes_checks(ws, base, f) or runs_full(ws.path, f, scope.full_when) for f in changed):
        return cmd
    # pytest can't be affected by the rest, nor by test files it wouldn't collect on its own
    changed = collectable(Path(ws.path), [f for f in changed if f.endswith(".py")])
    if not changed:
        return None
    if scope.coverage:
        from brindle import coverage_map

        try:
            return _by_coverage(ws, cmd, scope, changed, max_tests, diff if worker_coverage else None)
        except coverage_map.Stale as why:
            if not worker_coverage:
                return _printing(FULL_NOTE.format(why=why)) + cmd
    return _by_inference(ws, cmd, base, changed, max_files, coverage_fallback=worker_coverage)


def _by_inference(ws: Workspace, cmd: str, base: str, changed: list[str], max_files: int, *,
                  coverage_fallback: bool) -> str | None:
    pytest = _without_tests_root(cmd) if coverage_fallback else cmd
    filtered = coverage_fallback and _filters(cmd)

    def unscoped(why: str) -> str:
        full = f"exec {cmd}" if coverage_fallback and not pidctl.WINDOWS else cmd     # cmd.exe has no exec
        return _printing(FULL_NOTE.format(why=why)) + full

    try:
        tests = pytest_targets(ws, base, changed)
    except Unscoped as why:
        return unscoped(str(why))
    if not tests:   # nothing reaches the change: its namesake tests, else the full check, never a pass on nothing
        tests = capped_targets(ws, changed)
        if not tests:
            return unscoped("no test reaches the changed files and none is named after them")
    if not filtered and max_files > 0 and len(tests) > max_files:
        own = capped_targets(ws, changed)
        if own:
            tests = own
            note = CAP_NOTE.format(max=max_files, tests=" ".join(tests))
        elif coverage_fallback:
            tests = tests[:max_files]
            note = f"brindle: ran {max_files} affected test files (scoped_checks_max_files)."
        else:
            return unscoped("the change reaches more tests than scoped_checks_max_files and none is its own or a namesake")
        pytest = _printing(note) + pytest
    run = f"{pytest} {_quoted(tests)}"
    return ScopedRun(_or_none_collected(run) if filtered else run,
                     {t: _tests_in(Path(ws.path), t) for t in tests}, estimated=True)


def _by_coverage(ws: Workspace, cmd: str, scope: CheckScope, changed: list[str], max_tests: int,
                 worker_diff: tuple[str, list[str]] | None) -> str | None:
    """``cmd`` on the tests (node ids) the coverage map says executed what
    changed since the map's commit (``changed``, the branch's own change,
    decides only whether anything runs at all), plus every test file changed
    since then and the changed modules' namesake tests, whole (a test that
    reaches code only through a child process isn't in the map); None when no
    test executes any of it. A missing or stale map, or pytest configuration
    changed since it, raises ``coverage_map.Stale``. More
    test cases than ``max_tests`` (0: no cap; a whole file or a parametrized
    test counts every case the map has of it) run only the most specific to the change
    (``_most_specific``), after a one-line note saying so: a change to code
    nearly every test passes through would otherwise run nearly every test."""
    from brindle import coverage_map

    data = (coverage_map.load(ws.repo_root, cmd, ws.path, worker_diff=worker_diff)
            if worker_diff is not None else coverage_map.load(ws.repo_root, cmd, ws.path))
    hits: dict[str, int] = {}
    if data is None:
        raise coverage_map.Stale("there is no per-test coverage map in this checkout's ancestry (this run records one)")
    since = coverage_map.changed_since(ws.path, data)
    if any(runs_full(ws.path, f, scope.full_when) for f in since):
        raise coverage_map.Stale("pytest's configuration changed since the coverage map was recorded")
    tests = coverage_map.targets(ws.path, data, since, hits)
    nodes = {t for t in tests if "::" in t}
    tests = {t for t in tests if "::" not in t} | {f for f in since if is_test_file(f)}
    root = Path(ws.path)
    own = changed
    # Code reached only as a child process leaves no coverage: the scripts and namesake tests of every
    # file changed since the map, not just the branch's own, as the map's attribution is.
    changed = [f for f in since if f.endswith(".py")]
    scripts = [f for f in changed if not is_test_file(f) and _module_path(root, f) is None]
    scripted: set[str] = set()
    if scripts:   # run by path as a child process, so absent from the coverage
        try:
            imports = Imports(root)
        except Unscoped as why:
            raise coverage_map.Stale(str(why)) from why
        for f in scripts:
            scripted |= script_tests(root, f, imports)
    namesakes = capped_targets(ws, changed)
    whole = {t for t in collectable(root, sorted(tests | scripted)) if (root / t).is_file()} | set(namesakes)
    # A test in a file that runs whole anyway adds nothing; one in a file gone or never collected can't run.
    files = {f for f in collectable(root, sorted({coverage_map.test_file(n) for n in nodes}))
             if f not in whole and (root / f).is_file()}
    tests = sorted(whole | {n for n in nodes if coverage_map.test_file(n) in files})
    if _filters(cmd):
        # Whole files (own, namesake or script tests) may contain no test matching this check.
        # Collect with the check's filters before deciding whether there is anything to run.
        selected: set[str] = set()
        for t in tests:
            collected = _collected(ws, cmd, t) if "::" not in t else None
            if collected is None or collected:
                selected.add(t)
        tests = sorted(selected)
    if not tests:
        return None
    note = ""
    counts = coverage_map.test_counts(data)
    now: dict[str, int] = {}   # cases per test as collected now, for a file the cap divided

    def size(t: str) -> int:   # its cases: a parametrized test, or a whole file, counts every one
        return max(now.get(t, counts.get(t, 0)), 1)

    total = sum(map(size, tests))
    if 0 < max_tests < total:
        first = capped_targets(ws, own) + namesakes + sorted(scripted)
        # A test file changed since the map may have renamed or dropped the tests the map names: it only
        # ever runs whole. One unchanged since is split, when too big, into its tests and their cases.
        stale = {f for f in since if is_test_file(f)}
        tests = sorted(set(tests) | {n for n in nodes if coverage_map.test_file(n) in whole - stale})
        ranked = coverage_map.rank(data, set(tests), hits)
        order = {t: i for i, t in enumerate(coverage_map.rank(data, set(tests) | nodes, hits))}
        current: dict[str, list[str] | None] = {}

        def split(t: str) -> list[str]:
            # Parts as pytest collects them now: a fixture's or a table's parameters may have changed
            # since the map in files other than the test's own. One collection that fails (pytest
            # broken here) ends the dividing: the rest would fail the same way, one slow run each.
            file = coverage_map.test_file(t)
            if file not in current:
                if None in current.values() or not (root / file).is_file():
                    return []
                current[file] = _collected(ws, cmd, file)
                if current[file] is None:
                    return []
                for i in current[file]:
                    now[coverage_map.node(i)] = now.get(coverage_map.node(i), 0) + 1
                now[file] = len(current[file])
            if not current[file]:
                return []
            if "::" not in t:   # the file's tests, those selected by the change first
                parts = dict.fromkeys(coverage_map.node(i) for i in current[file])
                return sorted(parts, key=lambda n: (order.get(n, len(order)), n))
            return [i for i in current[file] if i != t and coverage_map.node(i) == t]

        tests = _most_specific(tests, first, ranked, max_tests, keep={t for t in own if is_test_file(t)},
                               size=size, split=split)
        note = _printing(COVERAGE_CAP_NOTE.format(n=total, max=max_tests))

    # The map may not have a file changed since it, or not all of its tests: those are scanned.
    scanned = {t for t in tests if "::" not in t and (t in since or t not in counts)}

    def selected(t: str) -> int:
        if "[" in t.partition("::")[2]:
            return 1
        return max(size(t), _tests_in(root, t) if t in scanned else 0)

    run = f"{note}{_without_tests_root(cmd)} {_quoted(tests)}"
    return ScopedRun(_or_none_collected(run) if _filters(cmd) else run,
                     {t: selected(t) for t in tests}, estimated=bool(scanned))


def _collected(ws: Workspace, cmd: str, file: str) -> list[str] | None:
    """The test ids (``file::test[case]``) pytest collects from ``file`` in
    ``ws`` now, with ``cmd``'s pytest and its marker and keyword filters;
    None when it can't say. The verbosity is set outright (``-q`` from the
    repo's addopts or PYTEST_ADDOPTS on top would print counts, not ids)."""
    toks = shlex.split(cmd)
    head = next((h for h in _PYTEST_PREFIX if tuple(toks[:len(h)]) == h), None)
    if head is None:
        return None
    rest = toks[len(head):]
    filters = [t for pair in zip(rest, rest[1:]) if pair[0] in ("-m", "-k") for t in pair]
    try:
        proc = spawn.read([*head, "--collect-only", "--verbosity=-1", "-p", "no:cacheprovider", *filters, file],
                          cwd=ws.path, timeout=COLLECT_SECONDS)
    except (OSError, subprocess.TimeoutExpired, spawn.Busy):
        return None
    if proc.returncode not in (0, 5):   # 5: nothing collected (a filter left none)
        return None
    return [line.strip() for line in proc.stdout.splitlines() if line.startswith(file + "::")]


def _parents(t: str) -> list[str]:
    """What else selects selector ``t``: its file, and for one case its test."""
    if "::" not in t:
        return []
    file, _, name = t.partition("::")
    test = f"{file}::{name.split('[', 1)[0]}"
    return [file] if test == t else [file, test]


def _most_specific(tests: list[str], first: list[str], ranked: list[str], max_tests: int,
                   keep: set[str], size=lambda t: 1, split=lambda t: []) -> list[str]:
    """Of ``tests``, as many test cases as fit in ``max_tests`` (a selector
    counting ``size(t)``, a single case 1): ``first`` (the branch's own and
    namesake tests, then the tests of changed scripts) in that order, then
    ``ranked`` (``coverage_map.rank``). One too big for what is left is
    ``split`` there and then into its parts (a file into its tests, a test
    into its cases), as many of them as fit, before any later candidate; one
    ``split`` can't divide is passed over. A test
    whose file (or case whose test) is already chosen costs nothing more and
    is left out. The branch's own test files (``keep``) are never dropped,
    even past ``max_tests``; when nothing fits at all and nothing divides, the
    first candidate runs alone (a scoped check never passes on nothing)."""
    chosen: dict[str, int] = {}

    def cost(t: str) -> int:
        return 1 if "[" in t.partition("::")[2] else size(t)

    def add(t: str) -> None:
        for inner in [c for c in chosen if t in _parents(c)]:   # what ``t`` now runs anyway
            del chosen[inner]
        chosen[t] = cost(t)

    def fit(t: str) -> None:
        room = max_tests - sum(chosen.values())
        if room <= 0 or t in chosen or any(p in chosen for p in _parents(t)):
            return
        inside = sum(n for c, n in chosen.items() if t in _parents(c))
        if cost(t) - inside <= room:
            add(t)
            return
        for part in split(t):
            fit(part)

    for t in tests:
        if t in keep:
            add(t)
    candidates = list(dict.fromkeys(t for t in first + ranked if t in tests))
    for t in candidates:
        fit(t)
    if not chosen and candidates:
        chosen[candidates[0]] = cost(candidates[0])
    return sorted(chosen)


def _filters(cmd: str) -> bool:
    toks = shlex.split(cmd)
    return any(t in ("-m", "-k") or t.startswith(("-m", "-k")) and len(t) > 2 for t in toks)


def capped_targets(ws: Workspace, changed: list[str]) -> list[str]:
    """The branch's own changed test files plus each changed module's
    namesake tests (``tests/test_<module>.py``, ``tests/test_<module>_*.py``)."""
    root = Path(ws.path)
    tests = {f for f in changed if is_test_file(f)}
    for f in changed:
        if not is_test_file(f):
            stem = PurePosixPath(f).stem
            for pattern in (f"test_{stem}.py", f"test_{stem}_*.py"):
                tests.update(p.relative_to(root).as_posix() for p in (root / "tests").glob(pattern))
    return sorted(t for t in collectable(root, sorted(tests)) if (root / t).is_file())


def _or_none_collected(run: str) -> str:
    """``run``, passing when a marker or keyword filter leaves none of the selected tests (pytest's exit 5):
    nothing of it to run. Any other failure keeps its exit code (cmd.exe: 1
    stays 1, any other becomes 2), so a crash never reads as pytest's
    ordinary exit 1 (``gates._rerun_over_limit`` reruns only that)."""
    if pidctl.WINDOWS:
        return (f"{run} || (if errorlevel 6 (exit 2) else if errorlevel 5 (exit 0) "
                "else if errorlevel 2 (exit 2) else if errorlevel 1 (exit 1) else (exit 2))")
    return f"{run} || exit $(( $? == 5 ? 0 : $? ))"


def _printing(note: str) -> str:
    """The start of a check's command line that prints ``note`` first. On
    Windows cmd.exe runs it: what that acts on is left out of the note."""
    if pidctl.WINDOWS:
        return "echo " + re.sub(r"""[&|<>^%!"\r\n]""", "_", note) + "& "
    return f"printf '%s\\n' {shlex.quote(note)}; "


def _quoted(files: list[str]) -> str:
    if pidctl.WINDOWS:
        # Inside cmd.exe's quotes only these still mean something (a file's name can't hold a
        # quote, a test case's can): such a case's whole file runs instead.
        files = list(dict.fromkeys(f.partition("::")[0] if re.search(r'[%"\r\n]', f) else f for f in files))
        return " ".join(f'"{f}"' for f in files)
    return " ".join(shlex.quote(f) for f in files)


def is_test_file(path: str) -> bool:
    name = PurePosixPath(path).name
    return name.endswith(".py") and (name.startswith("test_") or name.endswith("_test.py"))


_PYTEST_NORECURSE = ["*.egg", ".*", "_darcs", "build", "CVS", "dist", "node_modules", "venv", "{arch}"]


def _pytest_ini(root: Path) -> dict:
    """The repo's pytest ``testpaths`` and ``norecursedirs`` (lists), as configured."""
    import configparser
    import tomllib

    try:
        data = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
        opts = data.get("tool", {}).get("pytest", {}).get("ini_options")
        if isinstance(opts, dict):
            return {k: (v.split() if isinstance(v, str) else list(v)) for k, v in opts.items()
                    if k in ("testpaths", "norecursedirs")}
    except (OSError, ValueError):
        pass
    for name in ("pytest.ini", "tox.ini", "setup.cfg"):
        cp = configparser.ConfigParser()
        try:
            if not cp.read(root / name, encoding="utf-8"):
                continue
        except (OSError, configparser.Error):
            continue
        section = "tool:pytest" if name == "setup.cfg" else "pytest"
        if cp.has_section(section):
            return {k: cp.get(section, k).split() for k in ("testpaths", "norecursedirs") if cp.has_option(section, k)}
    return {}


def collectable(root: Path, files: list[str]) -> list[str]:
    """``files`` minus the test files pytest wouldn't collect on its own: outside
    the repo's ``testpaths``, or under a ``norecursedirs`` pattern (naming a path
    on the command line bypasses both). Non-test files are kept as they are."""
    import fnmatch

    cfg = _pytest_ini(root)
    testpaths = [p.strip("/") for p in cfg.get("testpaths", [])]
    skip = cfg.get("norecursedirs", _PYTEST_NORECURSE)

    def keep(f: str) -> bool:
        if not is_test_file(f):
            return True
        parts = PurePosixPath(f).parts
        if any(fnmatch.fnmatch(d, pat) for d in parts[:-1] for pat in skip):
            return False
        return not testpaths or any(fnmatch.fnmatch(f, p) or fnmatch.fnmatch(f, p + "/*") for p in testpaths)

    return [f for f in files if keep(f)]


class Unscoped(Exception):
    """The tests a change reaches can't be worked out; the message says why."""


def pytest_targets(ws: Workspace, base: str, files: list[str]) -> list[str]:
    """The test files to run for a branch that changed ``files``: the test
    files among them, and those the code graph reaches from every changed
    symbol. A file the graph can't map, or a symbol it reaches no test from
    (or whose lookup failed), is resolved through the tests that import its
    module (see ``Imports.tests_reaching``). Raises ``Unscoped`` only when a
    changed file's module can't be named or the tests can't be read.

    A change inside a test function is covered by running its own file. Any
    other change to a test file (a helper, a fixture, an import) may reach the
    modules that import from it, so it is mapped like a source change, plus
    the test file's importers; reaching no other test is fine there."""
    from brindle import codemap

    if any(not f.endswith(".py") for f in files):
        raise Unscoped("a changed file isn't Python")
    graph = codemap.graph_path(ws)
    nodes = _nodes_by_file(graph) if graph else {}
    tests: set[str] = set()
    owners: dict[str, set[str]] = {}   # graph node -> the changed files it stands for
    unmapped: set[str] = set()         # files resolved through test imports
    for f in files:
        test = is_test_file(f)
        if test:
            tests.add(f)
        found = _changed_nodes(ws, base, f, nodes.get(f, []), skip_tests=test)
        if found is None or (not test and not found):
            unmapped.add(f)
            continue
        if test and found:
            module = [n["id"] for n in nodes.get(f, []) if n.get("label") == PurePosixPath(f).name]
            if not module:
                unmapped.add(f)
                continue
            found = found | set(module)
        for node_id in found:
            owners.setdefault(node_id, set()).add(f)
    if len(owners) > MAX_SYMBOLS:
        unmapped.update(*owners.values())
        owners = {}
    for node_id, fs in sorted(owners.items()):
        reached = affected_tests(graph, node_id, ws.path)
        if reached:
            tests |= reached
        elif reached is None or not all(map(is_test_file, fs)):   # a source symbol must reach a test
            unmapped |= fs
    if unmapped:
        imports = Imports(Path(ws.path))
        for f in sorted(unmapped):
            tests |= imports.tests_reaching(f)
    return sorted(t for t in collectable(Path(ws.path), sorted(tests)) if (Path(ws.path) / t).is_file())


def _module_path(root: Path, path: str) -> str | None:
    """Resolve packages, or a standalone pytest test module imported by its filename."""
    file = root / path
    parts = [] if file.stem == "__init__" else [file.stem]
    parent = file.parent
    while parent != root and (parent / "__init__.py").is_file():
        parts.insert(0, parent.name)
        parent = parent.parent
    # A deleted module keeps its name: tests still importing it must run.
    if (parent == file.parent and not is_test_file(path)) or not all(p.isidentifier() for p in parts):
        return None
    return ".".join(parts)


def script_tests(root: Path, path: str, imports: Imports | None = None) -> set[str]:
    """The tests of a file no package import can name (``scripts/x.py``): its
    namesake tests (``tests/test_x.py``, ``tests/test_x_*.py``), those that
    name its file (running or loading it by path) and those importing it by
    its stem (after putting its directory on ``sys.path``)."""
    imports = imports or Imports(root)
    name = PurePosixPath(path).name
    stem = PurePosixPath(path).stem
    by_name = re.compile(rf"(?<![\w.]){re.escape(name)}\b")
    found: set[str] = set()
    for t in imports.files:
        if not is_test_file(t) or t == path:
            continue
        own = PurePosixPath(t).name
        if (own == f"test_{stem}.py" or own.startswith(f"test_{stem}_") or by_name.search(_text(root / t))
                or stem.isidentifier() and imports.imports(t, stem, loose=False)):
            found.add(t)
    return found


def _text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return ""


class Imports:
    """The modules each Python file of a checkout may import, from an AST
    scan: ``import a.b``, ``from a import b`` (relative too, and inside
    functions), ``__import__`` and ``importlib.import_module`` calls, dotted
    attribute chains (``brindle.daemon.routes.x`` after ``import
    brindle.daemon``) and dotted strings (``monkeypatch.setattr("brindle.x.y",
    ...)``, ``mock.patch(...)``). An import whose target isn't literal counts
    as importing anything its literal part allows (anything at all when no
    part is), and so does a file that doesn't parse: such a file is run, never
    left out, and never makes the whole scope unresolved."""

    def __init__(self, root: Path):
        self.root = root
        try:
            paths = git.paths(["ls-files", "--cached", "--others", "--exclude-standard", "*.py"], str(root))
        except git.GitError as e:
            raise Unscoped("git couldn't list the checkout's Python files") from e
        self.files = [p for p in paths if (root / p).is_file()]
        self._scans: dict[str, tuple[set[str], set[str]]] = {}

    def tests_reaching(self, path: str) -> set[str]:
        """The test files that may import ``path``'s module. When none names
        it outright (one that only may, through a nonliteral import, doesn't
        count), those importing a module that names it are added (one level)."""
        module = _module_path(self.root, path)
        if module is None:   # a script: its own tests (see ``script_tests``)
            return script_tests(self.root, path, self)
        tests = [f for f in self.files if is_test_file(f)]
        found = {t for t in tests if self.imports(t, module)}
        if any(self.imports(t, module, loose=False) for t in found):
            return found
        importers = {m for f in self.files if f != path and not is_test_file(f)
                     and (m := _module_path(self.root, f)) and self.imports(f, module, loose=False)}
        return found | {t for t in tests if any(self.imports(t, m) for m in importers)}

    def imports(self, path: str, module: str, loose: bool = True) -> bool:
        """Whether ``path`` may import ``module`` (``loose``: also through a nonliteral import)."""
        if path not in self._scans:
            self._scans[path] = self._scan(path)
        names, prefixes = self._scans[path]
        return (any(n == module or n.startswith(module + ".") for n in names)
                or loose and any(not p or module == p or module.startswith(p + ".") for p in prefixes))

    def _scan(self, path: str) -> tuple[set[str], set[str]]:
        """(the modules ``path`` names, the packages it may import anything under; "" for all)."""
        names: set[str] = set()
        prefixes: set[str] = set()
        try:
            tree = ast.parse((self.root / path).read_text(encoding="utf-8"))
        except (OSError, SyntaxError, ValueError):
            return names, {""}
        owner = _module_path(self.root, path)
        package = None if owner is None else owner.split(".")[:None if path.endswith("__init__.py") else -1]
        loaders = {"__import__"} | {n.asname or n.name for node in ast.walk(tree)
                                    if isinstance(node, ast.ImportFrom) and node.module == "importlib"
                                    for n in node.names if n.name == "import_module"}
        bound: dict[str, set[str]] = {}   # a name an import binds -> the absolute names it may stand for
        chains: list[str] = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names.update(n.name for n in node.names)
                for n in node.names:
                    if n.asname:
                        bound.setdefault(n.asname, set()).add(n.name)
            elif isinstance(node, ast.ImportFrom):
                prefix = _relative(package, node.level, node.module or "")
                if prefix is None:
                    prefixes.add("")
                    continue
                names.add(prefix)
                for n in node.names:
                    if n.name == "*":
                        prefixes.add(prefix)
                    else:
                        names.add(f"{prefix}.{n.name}")
                        bound.setdefault(n.asname or n.name, set()).add(f"{prefix}.{n.name}")
            elif isinstance(node, ast.Call) and (isinstance(node.func, ast.Name) and node.func.id in loaders
                                                 or isinstance(node.func, ast.Attribute)
                                                 and node.func.attr == "import_module"):
                _dynamic(node, package, names, prefixes)
            elif isinstance(node, ast.Attribute) and (dotted := _dotted(node)):
                chains.append(dotted)
            elif isinstance(node, ast.Constant) and isinstance(node.value, str) and "." in node.value \
                    and all(p.isidentifier() for p in node.value.split(".")):
                names.add(node.value)
        for dotted in chains:   # ``d.routes.x`` after ``import a.d as d`` or ``from a import d``: a.d.routes.x
            root, _, rest = dotted.partition(".")
            names.update([dotted, *(f"{target}.{rest}" for target in bound.get(root, ()))])
        return names, prefixes


_UNKNOWN = object()


def _relative(package: list[str] | None, level: int, name: str) -> str | None:
    """The absolute name of a ``level``-dot import of ``name`` from ``package``; None if there is none."""
    if not level:
        return name
    if package is None or level > len(package):
        return None
    return ".".join([*package[:len(package) - level + 1], *([name] if name else [])])


def _literal(node: ast.expr | None, default):
    if node is None:
        return default
    try:
        return ast.literal_eval(node)
    except (ValueError, TypeError, SyntaxError, MemoryError, RecursionError):
        return _UNKNOWN


def _dynamic(call: ast.Call, package: list[str] | None, names: set[str], prefixes: set[str]) -> None:
    """Record what an ``__import__(name, globals, locals, fromlist, level)`` or
    ``import_module(name, package)`` call may import."""
    if any(isinstance(a, ast.Starred) for a in call.args) or any(k.arg is None for k in call.keywords):
        prefixes.add("")
        return

    def arg(pos: int, kw: str, default=None):
        node = call.args[pos] if len(call.args) > pos else next(
            (k.value for k in call.keywords if k.arg == kw), None)
        return _literal(node, default)

    name = arg(0, "name")
    if isinstance(call.func, ast.Name) and call.func.id == "__import__":
        level, fromlist = arg(4, "level", 0), arg(3, "fromlist", ())
    else:   # import_module(name, package): a leading dot is relative to ``package``
        level, fromlist = 0, ()
        if isinstance(name, str) and name.startswith("."):
            level, name = len(name) - len(name.lstrip(".")), name.lstrip(".")
            anchor = arg(1, "package")
            package = anchor.split(".") if isinstance(anchor, str) and anchor else None
    module = _relative(package, level, name) if isinstance(name, str) and isinstance(level, int) else None
    if not module:
        prefixes.add("")
    elif isinstance(fromlist, (list, tuple, set)) and all(isinstance(x, str) for x in fromlist):
        names.update([module, *(f"{module}.{x}" for x in fromlist)])
    else:
        prefixes.add(module)


def _dotted(node: ast.Attribute) -> str | None:
    """``a.b.c`` for an attribute chain on a plain name."""
    parts = []
    while isinstance(node, ast.Attribute):
        parts.insert(0, node.attr)
        node = node.value
    return ".".join([node.id, *parts]) if isinstance(node, ast.Name) else None


def _nodes_by_file(graph: Path) -> dict[str, list[dict]]:
    try:
        data = json.loads(graph.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    out: dict[str, list[dict]] = {}
    for n in data.get("nodes") or []:
        if isinstance(n, dict) and n.get("source_file") and n.get("id"):
            out.setdefault(n["source_file"], []).append(n)
    return out


def _changed_nodes(ws: Workspace, base: str, path: str, nodes: list[dict],
                   skip_tests: bool = False) -> set[str] | None:
    """The graph nodes of the symbols ``path`` changes (its module node for a
    change outside any function or class): added and changed lines found in
    the file as it is now, removed ones in the file as it was at ``base``.
    None when one has no node, or the file is gone or can't be parsed.
    ``skip_tests``: leave out changes inside test functions and classes."""
    try:
        diff = git.out(["diff", "-U0", "--no-renames", base, "--", path], ws.path)
        old_lines, new_lines = _changed_lines(diff)
        new_text = (Path(ws.path) / path).read_text(encoding="utf-8")
        old_text = git.run(["show", f"{base}:{path}"], ws.path).stdout if old_lines else ""
        new, old = _defs(new_text), _defs(old_text)
    except (OSError, SyntaxError, ValueError, git.GitError):
        return None
    labels: dict[str, list[str]] = {}
    for n in nodes:
        labels.setdefault(str(n.get("label")), []).append(n["id"])
    ids: set[str] = set()
    for defs, text, lines in ((new, new_text, new_lines), (old, old_text, old_lines)):
        source = text.splitlines()
        for line in lines:
            if line > len(source) or not source[line - 1].strip():
                continue   # a blank line changes nothing

            # Innermost first; the first enclosing symbol the graph knows stands for the change.
            chain = [name for start, end, name in sorted(defs, key=lambda d: d[0], reverse=True)
                     if start <= line <= end]
            if skip_tests and any(name.startswith(("test", "Test")) for name in chain):
                continue
            names = [[f"{name}()", f".{name}()", name] for name in chain] or [[PurePosixPath(path).name]]
            hit = next((labels[label] for options in names for label in options if label in labels), None)
            if hit is None:
                return None
            ids.update(hit)
    return ids


def _defs(source: str) -> list[tuple[int, int, str]]:
    """(first line, last line, name) of each function and class in ``source``."""
    return [(min([d.lineno for d in n.decorator_list] + [n.lineno]), n.end_lineno or n.lineno, n.name)
            for n in ast.walk(ast.parse(source))
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))]


def _changed_lines(diff: str) -> tuple[list[int], list[int]]:
    """The removed lines (numbered as at the base) and the added ones (as now)."""
    old, new = [], []
    for m in _HUNK.finditer(diff):
        o_start, o_count, n_start, n_count = (int(g) if g else 1 for g in m.groups())
        old.extend(range(o_start, o_start + o_count) if o_count else [])
        new.extend(range(n_start, n_start + n_count) if n_count else [])
    return old, new


def affected_tests(graph: Path, node_id: str, cwd: str) -> set[str] | None:
    """The test files ``graphify affected`` lists for ``node_id``; None when
    the lookup itself failed (not the same as reaching no test)."""
    try:
        proc = spawn.read(["graphify", "affected", node_id, "--graph", str(graph)], cwd=cwd,
                          timeout=GRAPHIFY_SECONDS)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0:
        return None
    return {f for f in _AFFECTED_FILE.findall(proc.stdout) if is_test_file(f)}
