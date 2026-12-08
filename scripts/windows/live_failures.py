"""A pytest plugin: write each failing test down the moment it fails.

`pytest -q` keeps a failure's name and traceback until the run ends, an hour or more on the
Windows VM. With this loaded (gate_run.py does it, through PYTEST_ADDOPTS), each failed or
errored test is appended to the file GATE_RUN_FAILURES names as its report arrives, so a
long run can be read, and its failures worked on, while it is still going:

    === <test id> (<setup|call|teardown>)
    <the traceback pytest would print at the end>

Without GATE_RUN_FAILURES it does nothing. Under xdist only the controlling process writes.
"""
from __future__ import annotations

import os

VARIABLE = "GATE_RUN_FAILURES"


def pytest_runtest_logreport(report) -> None:
    path = os.environ.get(VARIABLE)
    if not path or not report.failed or os.environ.get("PYTEST_XDIST_WORKER"):
        return
    with open(path, "a", encoding="utf-8", errors="replace") as out:
        out.write(f"=== {report.nodeid} ({report.when})\n{report.longreprtext}\n\n")
