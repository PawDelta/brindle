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
