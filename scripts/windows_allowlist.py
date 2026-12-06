"""This repo's own checks on native Windows, by tests/windows_known_failures.txt: the tests
known to fail there (scripts/windows/known_failures.py; the test-windows job in
.github/workflows/ci.yml holds the suite to that list).

Off Windows nothing here narrows anything. On Windows:

* ``allowlisted(root)`` gives the test files that import there (all but the ones the
  list says don't), for scripts/check_test_quality.py and scripts/check_new_tests.py to
  judge only them;
* as a pytest plugin (``python -m pytest -p scripts.windows_allowlist``, as this
  repo's own pytest checks in .brindle/config.json run) it leaves the files that don't
  import uncollected and the listed tests unrun, says so in pytest's summary, and passes
  a run left with none of the tests selected (pytest's exit 5): none of them can pass on
  Windows. A test that fails and is not listed still fails the run.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.append(str(Path(__file__).resolve().parent / "windows"))
import known_failures  # noqa: E402  (scripts/windows: the list's format)

WINDOWS = sys.platform == "win32"
LIST = known_failures.LIST

_NOT_IMPORTING = pytest.StashKey[frozenset]()
_FAILING = pytest.StashKey[frozenset]()
_LEFT_OUT = pytest.StashKey[int]()


def _known(root: Path | str) -> dict[str, str]:
    """The list, on Windows; missing, it fails: it must not pass as "nothing fails here"."""
    path = Path(root) / LIST
    if not path.is_file():
        raise SystemExit(f"{path} is missing")
    return known_failures.read(path)


def allowlisted(root: Path | str) -> list[str] | None:
    """The test files that import on Windows (relative to ``root``), or None off Windows."""
    if not WINDOWS:
        return None
    skip = {test for test, kind in _known(root).items() if kind == known_failures.NOT_IMPORTING}
    tests = Path(root) / "tests"
    return [f for f in sorted(p.relative_to(root).as_posix() for p in tests.rglob("test_*.py")) if f not in skip]


def collectable(root: Path | str, files: list[str]) -> list[str]:
    """``files`` (relative to ``root``) that can be collected here: all of them
    off Windows, the ones that import on Windows."""
    if not WINDOWS:
        return list(files)
    skip = {test for test, kind in _known(root).items() if kind == known_failures.NOT_IMPORTING}
    return [f for f in files if f not in skip]


def _is_test_file(name: str) -> bool:
    return name.endswith(".py") and (name.startswith("test_") or name.endswith("_test.py"))


def _not_importing(path: Path, skip: frozenset) -> bool:
    return _is_test_file(path.name) and path.is_file() and path.resolve() in skip


def pytest_configure(config):
    if not WINDOWS:
        return
    known = _known(config.rootpath)
    skip = config.stash[_NOT_IMPORTING] = frozenset(
        (config.rootpath / test).resolve() for test, kind in known.items() if kind == known_failures.NOT_IMPORTING)
    config.stash[_FAILING] = frozenset(test for test, kind in known.items() if kind != known_failures.NOT_IMPORTING)
    config.stash[_LEFT_OUT] = 0
    # A test file named on the command line (as a scoped check names them) is collected whatever
    # pytest_ignore_collect says: drop the ones that don't import here. A run left naming none collects nothing.
    here = config.invocation_params.dir
    config.args[:] = [a for a in config.args if not _not_importing(here / a.split("::", 1)[0], skip)]


def pytest_ignore_collect(collection_path: Path, config):
    skip = config.stash.get(_NOT_IMPORTING, None)
    return True if skip is not None and _not_importing(collection_path, skip) else None


def pytest_collection_modifyitems(config, items):
    failing = config.stash.get(_FAILING, None)
    if not failing:
        return
    keep, left = [], []
    for item in items:
        (left if known_failures.suite_triage.clean_id(item.nodeid) in failing else keep).append(item)
    if left:
        config.stash[_LEFT_OUT] = len(left)
        config.hook.pytest_deselected(items=left)
        items[:] = keep


def pytest_terminal_summary(terminalreporter, config):
    """Said at the end, where ``-q`` still shows it (it hides the header)."""
    skip = config.stash.get(_NOT_IMPORTING, None)
    if skip is not None:
        terminalreporter.write_line(
            f"Windows: {len(skip)} test files that don't import and {config.stash[_LEFT_OUT]} tests that fail here, "
            f"as {LIST} lists them, were left out")


def pytest_sessionfinish(session, exitstatus):
    if _NOT_IMPORTING in session.config.stash and session.exitstatus == pytest.ExitCode.NO_TESTS_COLLECTED:
        session.config.get_terminal_writer().line(
            f"Windows: every test selected is in {LIST}, so none of them runs here")
        session.exitstatus = pytest.ExitCode.OK
