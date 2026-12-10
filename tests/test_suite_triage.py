"""The report of scripts/windows/suite_triage.py: which parts of the Windows port are still open."""

import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

SPEC = importlib.util.spec_from_file_location(
    "suite_triage", Path(__file__).resolve().parents[1] / "scripts" / "windows" / "suite_triage.py")
suite_triage = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(suite_triage)


def test_a_failure_whose_line_moved_still_lands_in_its_bucket(tmp_path):
    traceback = ("tests\\test_t.py:12: in test_t\n    pane.capture()\n"
                 "src\\brindle\\tmux.py:1696: in capture\n    raise OSError\n")
    where = suite_triage._where(SimpleNamespace(longrepr=traceback))
    assert where == "src/brindle/tmux.py:1696 in capture"

    results = tmp_path / "results"
    results.mkdir()
    (results / "tests__test_t.py.json").write_text(json.dumps({
        "file": "tests/test_t.py", "exit": 1, "hung": [],
        "tests": {"tests/test_t.py::test_t": {"outcome": "failed", "error": "boom", "where": where, "seconds": 0}},
    }), encoding="utf-8")
    triage = tmp_path / "triage.json"
    triage.write_text(json.dumps({"buckets": [{"id": "tmux", "severity": "unknown",
                                               "match": [{"where": r"tmux\.py:\d+ in (capture|paste)$"}]}]}),
                      encoding="utf-8")

    suite_triage.report(SimpleNamespace(results=str(results), triage=str(triage)))

    done = json.loads(triage.read_text(encoding="utf-8"))
    assert done["unbucketed"] == [] and done["buckets"][0]["failures"] == 1


def test_what_a_passing_test_recorded_reaches_its_result(tmp_path, monkeypatch):
    events = tmp_path / "events.jsonl"
    monkeypatch.setattr(suite_triage, "_PATH", str(events))     # this module's own copy, never a run's plugin
    report = SimpleNamespace(nodeid="tests/test_t.py::test_t", when="call", outcome="passed", failed=False,
                             skipped=False, duration=1.0, user_properties=[("handles", {"File": 3})])

    suite_triage.pytest_runtest_logreport(report)

    assert json.loads(events.read_text(encoding="utf-8"))["properties"] == {"handles": {"File": 3}}


def test_report_marks_each_part_open_or_done_by_what_still_fails(tmp_path):
    results = tmp_path / "results"
    results.mkdir()
    (results / "tests__test_a.py.json").write_text(json.dumps({
        "file": "tests/test_a.py", "exit": 1, "hung": [],
        "tests": {"tests/test_a.py::test_x": {"outcome": "failed", "error": "boom", "where": "", "seconds": 0}},
    }), encoding="utf-8")
    triage = tmp_path / "triage.json"
    triage.write_text(json.dumps({
        "buckets": [{"id": "broken", "severity": "unknown", "match": [{"error": "boom"}]},
                    {"id": "mended", "severity": "unknown", "match": [{"file": "(none)"}]}],
        "fix_split": [{"order": 1, "buckets": ["broken"], "files": []},
                      {"order": 2, "buckets": ["mended"], "files": []},
                      {"order": 3, "buckets": [], "files": [], "open_by_reading": "no test shows it"}],
    }), encoding="utf-8")

    suite_triage.report(SimpleNamespace(results=str(results), triage=str(triage)))

    parts = json.loads(triage.read_text(encoding="utf-8"))["fix_split"]
    assert [(p["status"], p["remaining"]) for p in parts] == [("open", 1), ("done", 0), ("open", 0)]
