"""scripts/windows/known_failures.py: the ratchet the test-windows CI job ends with."""

import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

SPEC = importlib.util.spec_from_file_location(
    "known_failures", Path(__file__).resolve().parents[1] / "scripts" / "windows" / "known_failures.py")
known_failures = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(known_failures)


def _results(folder: Path, tests: dict[str, str]) -> Path:
    """One suite_triage result file for tests/test_a.py with these outcomes."""
    folder.mkdir()
    (folder / "tests__test_a.py.json").write_text(json.dumps({
        "file": "tests/test_a.py", "exit": 1, "hung": [],
        "tests": {name: {"outcome": outcome, "seconds": 0} for name, outcome in tests.items()},
    }), encoding="utf-8")
    return folder


@pytest.mark.parametrize("listed, outcome, agrees", [
    ("", "failed", False),                                   # a failure that is not listed
    ("tests/test_a.py::test_x fails\n", "failed", True),     # a listed failure
    pytest.param("tests/test_a.py::test_x fails\n", "passed", False,       # a listed test that passes now
                 marks=pytest.mark.variant("the passes-now list is one comprehension line: a listed test that passes")),
    pytest.param("tests/test_a.py::test_gone fails\n", "passed", False,    # a listed test no longer in the suite
                 marks=pytest.mark.variant("the gone list is one comprehension line: a listed test with no result")),
])
def test_check_compares_a_run_with_the_list(tmp_path, listed, outcome, agrees):
    results = _results(tmp_path / "results", {"tests/test_a.py::test_x": outcome})
    known = tmp_path / "known.txt"
    known.write_text(known_failures.HEADER + listed, encoding="utf-8")

    assert (known_failures.check(results, known, tmp_path) == []) is agrees


def test_a_listed_hang_is_left_out_of_the_run(tmp_path, monkeypatch):
    known = tmp_path / "known.txt"
    known.write_text("tests/test_a.py::test_hangs hangs\ntests/test_a.py::test_fails fails\n", encoding="utf-8")
    ids = tmp_path / "left-out.ids"
    ids.write_text(json.dumps(known_failures.left_out(known)), encoding="utf-8")
    events = tmp_path / "events"
    monkeypatch.setenv(known_failures.suite_triage.LEAVE_OUT, str(ids))
    monkeypatch.setenv(known_failures.suite_triage.EVENTS, str(events))
    items = [SimpleNamespace(nodeid="tests/test_a.py::test_hangs"), SimpleNamespace(nodeid="tests/test_a.py::test_fails")]

    known_failures.suite_triage.pytest_collection_modifyitems(items)

    assert [item.nodeid for item in items] == ["tests/test_a.py::test_fails"]
    assert json.loads(events.read_text(encoding="utf-8"))["outcome"] == "left-out"
