"""Find the thread behind a flaky test: a pytest plugin that writes down what threads do
across test boundaries.

Run the suite with it (as the checks do, plus the plugin and a folder for its notes):

    uv run python -m pytest -q -n 4 -m "not serial" -p scripts.windows_allowlist \
        -p scripts.thread_leak_probe --leak-probe=<folder>

Each pytest process appends to ``<folder>/<xdist worker>.txt``, one record per line
(a stack, where there is one, indented below it):

* ``LEAK <test> <thread> <target>``: a thread the test started that is still alive
  after its teardown, with where it is. Such a thread runs on into the next tests of
  that process and sees their module-level patches (tmux.capture, time.time ...).
* ``SEND <test> <thread> to=<agent> from=<sender> db=<path>``: a message queued
  (DB.enqueue or DB.enqueue_held) while ``<test>`` ran, off the thread that runs
  tests, or on any thread when ``<test>``'s id contains one of the
  ``--leak-probe-watch`` strings (default: test_prompt_answer).
* ``FAIL <test>``: a test that failed, with every thread alive at that point.

A recurrence of "the supervisor was told twice" is then one grep: the SEND lines of
the failing test name the thread and the code that queued each message.
"""
from __future__ import annotations

import os
import sys
import threading
import traceback
from pathlib import Path

import pytest

_DIR = pytest.StashKey[Path]()
_state = {"test": None, "watch": (), "out": None}


def pytest_addoption(parser):
    group = parser.getgroup("thread leak probe")
    group.addoption("--leak-probe", metavar="DIR", default=None,
                    help="write the threads tests leave behind, and the messages they queue, to DIR")
    group.addoption("--leak-probe-watch", action="append", default=None, metavar="TEXT",
                    help="also note every message queued on the test's own thread by tests whose id "
                         "contains TEXT (default: test_prompt_answer)")


def pytest_configure(config):
    folder = config.getoption("--leak-probe", default=None)
    if not folder:
        return
    out = Path(folder)
    out.mkdir(parents=True, exist_ok=True)
    config.stash[_DIR] = out
    _state["watch"] = tuple(config.getoption("--leak-probe-watch") or ["test_prompt_answer"])
    _state["out"] = out / f"{os.environ.get('PYTEST_XDIST_WORKER', 'main')}.txt"
    _wrap_enqueue()


def _write(text: str) -> None:
    with open(_state["out"], "a", encoding="utf-8") as f:
        f.write(text.rstrip("\n") + "\n")


def _stack(frame, depth: int = 20) -> str:
    if frame is None:
        return ""
    lines = traceback.format_stack(frame)[-depth:]
    return "".join("    " + line.replace("\n", "\n    ").rstrip() + "\n" for line in lines)


def describe(thread: threading.Thread) -> str:
    """``<name> <target>``: the function the thread was started on."""
    target = getattr(thread, "_target", None)
    name = getattr(target, "__qualname__", None) or type(thread).__qualname__
    return f"{thread.name} {getattr(target, '__module__', type(thread).__module__)}.{name}"


def _wrap_enqueue() -> None:
    from brindle.db import DB

    for method in ("enqueue", "enqueue_held"):
        original = getattr(DB, method)
        if getattr(original, "_leak_probe", False):
            continue

        def noted(self, agent_id, body, sender_id, *args, _original=original, **kwargs):
            note_send(self, agent_id, sender_id)
            return _original(self, agent_id, body, sender_id, *args, **kwargs)

        noted._leak_probe = True
        setattr(DB, method, noted)


def note_send(db, agent_id, sender_id) -> None:
    """Write down a message queued now, if it is off the test's thread or in a watched test."""
    test = _state["test"]
    thread = threading.current_thread()
    off_thread = thread is not threading.main_thread()
    watched = test is not None and any(w in test for w in _state["watch"])
    if _state["out"] is None or not (off_thread or watched):
        return
    _write(f"SEND {test} {describe(thread)} to={agent_id} from={sender_id} db={getattr(db, 'path', '?')}\n"
           + _stack(sys._getframe(2)))


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_protocol(item, nextitem):
    if _DIR not in item.config.stash:
        yield
        return
    before = {t.ident for t in threading.enumerate()}
    _state["test"] = item.nodeid
    try:
        yield
    finally:
        _state["test"] = None
    frames = sys._current_frames()
    for thread in threading.enumerate():
        if thread.ident not in before and thread.is_alive():
            _write(f"LEAK {item.nodeid} {describe(thread)}\n" + _stack(frames.get(thread.ident)))


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item, call):
    outcome = yield
    report = outcome.get_result()
    if _DIR not in item.config.stash or not report.failed:
        return
    frames = sys._current_frames()
    lines = [f"FAIL {item.nodeid} ({report.when})\n"]
    for thread in threading.enumerate():
        lines.append(f"  thread {describe(thread)}\n" + _stack(frames.get(thread.ident)))
    _write("".join(lines))
