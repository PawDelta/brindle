"""What a repo's tests took in earlier check runs, from pytest's own JUnit
report, and what starting a run's workers cost: ``check_share.workers_for``
sizes a scoped run by them."""

from __future__ import annotations

import os
import shlex
import shutil
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING
from xml.etree import ElementTree

from brindle import coverage_map, duration_rerun, private_file

if TYPE_CHECKING:
    from brindle.db import DB, Workspace


@contextmanager
def recording(db: DB, ws: Workspace, cmd: str, env: dict[str, str],
              workers: int | None) -> Iterator[dict[str, str]]:
    """The environment to run check ``cmd`` in so that its pytest also writes
    a JUnit report, read into ``db`` once the run is over. ``workers``: how
    many xdist workers it starts, None when the command doesn't say it uses
    any. A command that isn't pytest, or a repo that writes a JUnit report of
    its own (which this one would take the place of), records nothing."""
    addopts = env.get("PYTEST_ADDOPTS", os.environ.get("PYTEST_ADDOPTS", ""))
    root = Path(ws.path)
    ours = (duration_rerun.runs_pytest(cmd) and "junit" not in cmd + addopts
            and not any("junit" in coverage_map._read(root / name) for name in coverage_map.PYTEST_CONFIG))
    folder = None
    if ours:
        try:
            folder = private_file.make_temp_dir(prefix="brindle-timing-")
        except OSError:
            pass
    if folder is None:
        yield env
        return
    report = Path(folder) / "junit.xml"
    try:
        yield {**env, "PYTEST_ADDOPTS": f"{addopts} --junit-xml={shlex.quote(report.as_posix())}".strip()}
        try:
            tests, startup = read(report, root, workers)
            db.set_test_durations(ws.repo_root, tests, startup)
        except (OSError, ValueError, ElementTree.ParseError, sqlite3.Error):
            pass     # no report (the run was cut short) or an unreadable one: nothing learned
    finally:
        shutil.rmtree(folder, ignore_errors=True)


def read(report: Path, root: Path, workers: int | None) -> tuple[list[tuple[str, str, float]], float | None]:
    """(file, test id, seconds) for each test ``report`` shows that ``root``
    has the file of, and the seconds the run's ``workers`` cost to start: what
    the session took beyond its tests spread over them."""
    suite = ElementTree.parse(report).getroot()
    suite = suite if suite.tag == "testsuite" else suite.find("testsuite")
    if suite is None:
        return [], None
    files: dict[str, tuple[str, list[str]] | None] = {}
    tests, times = [], []
    for case in suite.iter("testcase"):
        seconds = float(case.get("time", "0"))
        times.append(seconds)
        classname = case.get("classname", "")
        if classname not in files:     # "tests.test_x.TestC": the module, then any classes
            parts = classname.split(".")
            files[classname] = next((("/".join(parts[:n]) + ".py", parts[n:]) for n in range(len(parts), 0, -1)
                                     if (root / ("/".join(parts[:n]) + ".py")).is_file()), None)
        if (found := files[classname]) is not None:
            file, classes = found
            tests.append((file, "::".join([file, *classes, case.get("name", "")]), seconds))
    if workers is None or not times:
        return tests, None
    return tests, max(0.0, float(suite.get("time", "0")) - max(sum(times) / workers, max(times)))
