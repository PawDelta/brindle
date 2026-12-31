"""One rerun for a local pytest check that failed only on test durations.

tests/conftest.py fails a session whose tests' call phase ran past
``BRINDLE_TEST_DURATION_LIMIT`` seconds. On a loaded machine that says little
about the code: a case that took 21s during the check takes 2s on its own.
When brindle runs a check (``gates._run_queued``) it names a fresh report file
in ``REPORT_ENV``; the conftest appends one JSON line per pytest session to it.
If timing alone failed the run, brindle waits (bounded) for the machine to have
room and runs the same command once more with ``RERUN_ENV`` naming a file of
exactly the over-limit node IDs: the conftest then runs only those, with xdist
off. The limit never moves. The check passes only if every one of those tests
runs, passes and finishes within it, on the same commit.

GitHub CI's POSIX shards use the same reports and test selection through
``scripts.ci_pytest``. Plain ``pytest`` needs no report. Node IDs travel in files,
never in the command."""
from __future__ import annotations

import json
import os
import re
from pathlib import Path

REPORT_ENV = "BRINDLE_DURATION_REPORT"   # pytest appends one JSON line per session here
RERUN_ENV = "BRINDLE_DURATION_RERUN"     # a JSON list of node IDs: run only these, without xdist
NOTE = "brindle: duration rerun"         # the line a rerun's verdict starts with
PASSED, FAILED, SKIPPED = "passed", "failed", "skipped"


# -- the pytest side (tests/conftest.py) ------------------------------------------


def record(tests: dict[str, list], report) -> None:
    """Fold one phase report into ``tests`` (node ID -> [outcome, call seconds]).
    A failure in any phase wins over a skip, and a skip over a pass."""
    entry = tests.setdefault(report.nodeid, [None, None])
    if report.failed:
        entry[0] = FAILED
    elif report.skipped:
        if entry[0] != FAILED:
            entry[0] = SKIPPED
    elif report.when == "call" and entry[0] is None:
        entry[0] = PASSED
    if report.when == "call":
        entry[1] = report.duration


def load_ids(path: str) -> set[str]:
    ids = json.loads(Path(path).read_text())
    if not isinstance(ids, list) or not ids or not all(isinstance(i, str) for i in ids):
        raise ValueError(f"{path} is not a list of node IDs")
    return set(ids)


def split(items, ids: set[str]) -> tuple[list, list]:
    """``items`` as (the ones named in ``ids``, the rest)."""
    keep = [item for item in items if item.nodeid in ids]
    return keep, [item for item in items if item.nodeid not in ids]


def write_session(path: str, *, limit: float, status: int, over: list[tuple[str, float]],
                  tests: dict[str, list] | None) -> None:
    """Append this session's line: the duration limit, the exit status before
    the duration guard, the tests over the limit, and (in a rerun) every
    selected test's outcome. A write that fails leaves no line, never an
    error in pytest: without a report brindle does no rerun."""
    line = json.dumps({"limit": limit, "status": int(status), "rerun": tests is not None,
                       "over": [[nodeid, secs] for nodeid, secs in over], "tests": tests or {}})
    try:
        fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)   # mode-ok: test names and timings, no secret
        try:
            os.write(fd, (line + "\n").encode())
        finally:
            os.close(fd)
    except OSError:
        pass


# -- brindle's side (gates._run_queued) ---------------------------------------------


def runs_pytest(cmd: str) -> bool:
    """Whether ``cmd`` runs pytest itself (``pytest`` or ``python -m pytest``,
    scoped or not), rather than a script that may run it inside."""
    # A word, not shell parsing: cmd.exe lines (an echoed note with a quote
    # in it, backslash paths) must match as well as /bin/sh ones.
    return _PYTEST_WORD.search(cmd) is not None


_PYTEST_WORD = re.compile(r"""(?:^|[\s&|;(])["']?(?:[^\s"'&|;()]*[\\/])?pytest(?:\.exe)?["']?(?=[\s&|;)]|$)""")


def _number(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _valid(s) -> bool:
    return (isinstance(s, dict) and _number(s.get("limit")) and isinstance(s.get("status"), int)
            and isinstance(s.get("rerun"), bool) and isinstance(s.get("over"), list)
            and all(isinstance(o, list) and len(o) == 2 and isinstance(o[0], str) and _number(o[1])
                    for o in s["over"])
            and isinstance(s.get("tests"), dict)
            and all(isinstance(t, list) and len(t) == 2 and (t[0] is None or isinstance(t[0], str))
                    and (t[1] is None or _number(t[1])) for t in s["tests"].values()))


def read(path: str) -> list[dict] | None:
    """The sessions a run reported, in order; None when the file is missing,
    unreadable or malformed (a run that wrote nothing proves nothing)."""
    try:
        text = Path(path).read_text()
    except OSError:
        return None
    sessions = []
    for line in text.splitlines():
        try:
            s = json.loads(line)
        except ValueError:
            return None
        if not _valid(s):
            return None
        sessions.append(s)
    return sessions or None


def over_limit_only(sessions: list[dict] | None) -> tuple[float, dict[str, float]] | None:
    """(limit, node ID -> seconds) when the run was one pytest session whose
    over-limit tests were the only thing that failed it; None when anything
    else did, nothing ran over, or the run held other sessions (a rerun could
    not tell which one it repeats)."""
    if not sessions or len(sessions) != 1:
        return None
    [s] = sessions
    limit = float(s["limit"])
    over = {nodeid: float(secs) for nodeid, secs in s["over"]}
    if s["rerun"] or s["status"] != 0 or not over or len(over) != len(s["over"]) or limit <= 0:
        return None
    return limit, over


def verdict(sessions: list[dict] | None, wanted: dict[str, float], limit: float) -> tuple[str | None, dict]:
    """(None, timings) when the rerun ran every wanted test exactly once, each
    passed within ``limit``, and nothing else ran; else (why not, timings).
    ``timings`` maps each wanted test the rerun timed to its seconds."""
    if not sessions:
        return "it wrote no readable results", {}
    if len(sessions) != 1:
        return "it ran more than one pytest session", {}
    [s] = sessions
    if not s["rerun"]:
        return "its pytest session was not a rerun", {}
    if float(s["limit"]) != limit:
        return "it did not run with the original limit", {}
    if s["status"] != 0:
        return f"pytest exited {s['status']}", {}
    ran: dict[str, list] = dict(s["tests"])
    timings = {n: float(ran[n][1]) for n in wanted if n in ran and ran[n][1] is not None}
    for nodeid in wanted:
        if nodeid not in ran:
            return f"{nodeid} did not run", timings
        outcome, secs = ran[nodeid]
        if outcome != PASSED:
            return f"{nodeid} {outcome or 'did not finish'}", timings
        if secs is None or secs > limit:
            return f"{nodeid} ran past {limit:g}s again", timings
    if extra := sorted(set(ran) - set(wanted)):
        return f"it also ran {extra[0]}", timings
    return None, timings


def timing_lines(wanted: dict[str, float], again: dict[str, float]) -> list[str]:
    return [f"  {nodeid}: {secs:.1f}s in the check, "
            + (f"{again[nodeid]:.1f}s on the rerun" if nodeid in again else "not timed on the rerun")
            for nodeid, secs in sorted(wanted.items(), key=lambda t: -t[1])]


def reran(out: str) -> bool:
    """Whether a check's output carries a duration rerun's verdict."""
    return any(line.startswith(NOTE) for line in out.splitlines())
