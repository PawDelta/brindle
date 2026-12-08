"""scripts/windows/gate_run.py runs this repo's gate as brindle runs it on native Windows."""
import importlib.util
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "windows" / "gate_run.py"


@pytest.fixture(scope="module")
def gate():
    spec = importlib.util.spec_from_file_location("gate_run", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("machine, env, added", [
    ("ARM64", {}, {"UV_PYTHON": "cpython-3.12-windows-x86_64-none"}),
    ("AMD64", {}, {}),
    ("ARM64", {"UV_PYTHON": "cpython-3.13"}, {}),
])
def test_the_x64_python_is_chosen_only_on_arm64_without_a_choice_of_its_own(gate, machine, env, added):
    assert gate.interpreter(machine, env)[0] == added


def test_off_windows_it_writes_no_report(gate, tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "platform", "darwin")
    report = tmp_path / "gate-run.json"

    with pytest.raises(SystemExit):
        gate.main(["--out", str(report)])
    assert not report.exists()


def test_every_check_runs_and_one_failing_fails_the_gate(gate, tmp_path):
    python = f'"{sys.executable}"'
    ok, results = gate.run_checks([f'{python} -c "raise SystemExit(3)"', f'{python} -c "print(42)"'],
                                  tmp_path, None, echo=False)

    assert ok is False
    assert [(r["exit"], r["tail"]) for r in results] == [(3, []), (0, ["42"])]


@pytest.mark.parametrize("fixed", [True, pytest.param(False, marks=pytest.mark.variant(
    "a check still failing in its rerun must leave the gate failed: the same lines as the passing row"))])
def test_a_rerun_runs_only_what_failed_and_keeps_the_first_results(gate, tmp_path, monkeypatch, fixed):
    import argparse
    import json

    python = f'"{sys.executable}"'
    failing = f'{python} -c "import os, sys; sys.exit(0 if os.path.exists(\'fixed\') else 3)"'
    never = f'{python} -c "raise SystemExit(9)"'     # it passed in the full run: a rerun must not run it
    report = tmp_path / "gate-run.json"
    report.write_text(json.dumps({"ok": False, "measured": "2026-12-06", "checks": [
        {"command": never, "exit": 0}, {"command": failing, "exit": 3}]}), encoding="utf-8")
    tests = tmp_path / "tests.txt"
    tests.write_text("# none\n", encoding="utf-8")
    monkeypatch.setattr(gate, "ROOT", tmp_path)
    if fixed:
        (tmp_path / "fixed").touch()

    status = gate.rerun(argparse.Namespace(out=report, rerun=tests), None, "commit abc")

    after = json.loads(report.read_text(encoding="utf-8"))
    assert (status, after["ok"]) == ((0, True) if fixed else (1, False))
    assert [c["exit"] for c in after["checks"]] == [0, 3] and "rerun" not in after["checks"][0]
    assert after["checks"][1]["rerun"]["exit"] == (0 if fixed else 3)
