import importlib.util
import json
from pathlib import Path

import pytest

from brindle import duration_rerun


spec = importlib.util.spec_from_file_location(
    "ci_pytest", Path(__file__).resolve().parent.parent / "scripts/ci_pytest.py")
ci_pytest = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ci_pytest)


@pytest.mark.parametrize(
    ("first_status", "second_seconds", "expected_runs", "expected_status"),
    [(0, 1, 2, 0), (1, 1, 1, 1), (0, 11, 2, 1)],
)
def test_ci_pytest_reruns_only_duration_failures(
    tmp_path, monkeypatch, first_status, second_seconds, expected_runs, expected_status
):
    node = "tests/test_example.py::test_case[with spaces]"
    junit = tmp_path / "parallel.xml"
    runs = []

    def run(argv, env):
        runs.append((argv, env))
        report = env[duration_rerun.REPORT_ENV]
        selected = env.get(duration_rerun.RERUN_ENV)
        if selected is None:
            junit.write_text("first run")
            duration_rerun.write_session(report, limit=10, status=first_status,
                                         over=[(node, 11)], tests=None)
            return ci_pytest.subprocess.CompletedProcess(argv, 1)

        assert json.loads(Path(selected).read_text()) == [node]
        output = [arg for arg in argv if arg.startswith("--junitxml=")][-1]
        Path(output.split("=", 1)[1]).write_text("second run")
        over = [(node, second_seconds)] if second_seconds > 10 else []
        duration_rerun.write_session(report, limit=10, status=0, over=over,
                                     tests={node: ["passed", second_seconds]})
        return ci_pytest.subprocess.CompletedProcess(argv, int(bool(over)))

    monkeypatch.setattr(ci_pytest.subprocess, "run", run)
    assert ci_pytest.main(["-n", "auto", f"--junitxml={junit}", "--cov=brindle"]) == expected_status
    assert len(runs) == expected_runs
    assert junit.read_text() == "first run"
