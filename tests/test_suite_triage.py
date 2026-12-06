"""The report of scripts/windows/suite_triage.py: which parts of the Windows port are still open."""

import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

SPEC = importlib.util.spec_from_file_location(
    "suite_triage", Path(__file__).resolve().parents[1] / "scripts" / "windows" / "suite_triage.py")
suite_triage = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(suite_triage)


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
