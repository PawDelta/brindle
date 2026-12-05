"""The test files that can run on native Windows: the lines of
tests/windows_allowlist.txt that start ``tests/`` (as the test-windows job in
.github/workflows/ci.yml reads it). The rest of the suite doesn't import there yet.

Off Windows nothing here narrows anything. On Windows:

* ``allowlisted(root)`` gives those files, for scripts/check_test_quality.py and
  scripts/check_new_tests.py to judge only them;
* as a pytest plugin (``python -m pytest -p scripts.windows_allowlist``, as this
  repo's own pytest checks in .brindle/config.json run) it leaves every other test
  file uncollected, says so in pytest's summary, and passes a run that selects none
  of the allowlisted tests (pytest's exit 5): nothing of it can run on Windows.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

WINDOWS = sys.platform == "win32"
LIST = "tests/windows_allowlist.txt"

_LISTED = pytest.StashKey[frozenset]()


def allowlisted(root: Path | str) -> list[str] | None:
    """The allowlisted test files (relative to ``root``, as written), or None
    off Windows. A missing or empty list fails: it must not pass as "no tests"."""
    if not WINDOWS:
        return None
    path = Path(root) / LIST
    files = [line.rstrip() for line in path.read_text(encoding="utf-8").splitlines() if line.startswith("tests/")]
    if not files:
        raise SystemExit(f"{path} lists no test files")
    return files


def collectable(root: Path | str, files: list[str]) -> list[str]:
    """``files`` (relative to ``root``) that can be collected here: all of them
    off Windows, the allowlisted ones on Windows."""
    listed = allowlisted(root)
    if listed is None:
        return list(files)
    keep = set(listed)
    return [f for f in files if f in keep]


def _is_test_file(name: str) -> bool:
    return name.endswith(".py") and (name.startswith("test_") or name.endswith("_test.py"))


def _unlisted(path: Path, listed: frozenset) -> bool:
    return _is_test_file(path.name) and path.is_file() and path.resolve() not in listed


def pytest_configure(config):
    listed = allowlisted(config.rootpath)
    if listed is None:
        return
    listed = config.stash[_LISTED] = frozenset((config.rootpath / f).resolve() for f in listed)
    # A test file named on the command line (as a scoped check names them) is collected whatever
    # pytest_ignore_collect says: drop the unlisted ones here. A run left naming none collects nothing.
    here = config.invocation_params.dir
    config.args[:] = [a for a in config.args if not _unlisted(here / a.split("::", 1)[0], listed)]


def pytest_terminal_summary(terminalreporter, config):
    """Said at the end, where ``-q`` still shows it (it hides the header)."""
    listed = config.stash.get(_LISTED, None)
    if listed is not None:
        terminalreporter.write_line(
            f"Windows: only the {len(listed)} test files {LIST} lists were collected; the rest don't run here")


def pytest_ignore_collect(collection_path: Path, config):
    listed = config.stash.get(_LISTED, None)
    return True if listed is not None and _unlisted(collection_path, listed) else None


def pytest_sessionfinish(session, exitstatus):
    if _LISTED in session.config.stash and session.exitstatus == pytest.ExitCode.NO_TESTS_COLLECTED:
        session.config.get_terminal_writer().line(
            f"Windows: none of the tests selected is in {LIST}, so none of them runs here")
        session.exitstatus = pytest.ExitCode.OK
