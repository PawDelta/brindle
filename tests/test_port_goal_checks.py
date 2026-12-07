"""scripts/port_goal_checks.py rewrites a goal file's checks for Windows, and
scripts/portable_check.py is what the rewritten checks call."""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import port_goal_checks as port   # noqa: E402
import portable_check             # noqa: E402

TOOL = port.TOOL


@pytest.mark.parametrize("old, new", [
    ("cargo test --manifest-path app/Cargo.toml taskbar 2>&1 | grep -qE 'test result: ok\\. [1-9][0-9]* passed'",
     f"{TOOL} ran -- cargo test --manifest-path app/Cargo.toml taskbar"),
    ("test -f scripts/install.ps1 && grep -q install.ps1 README.md",
     f"{TOOL} has scripts/install.ps1 && {TOOL} has README.md install.ps1"),
    ("! grep -q windows_allowlist .github/workflows/ci.yml && gh run list --workflow ci.yml --branch b/s-2 --limit 1 "
     "--json databaseId --jq '.[0].databaseId' | xargs -I{} gh run view {} --json jobs --jq "
     "'[.jobs[]|select(.name==\"test-windows\")|.conclusion]|.[0]' | grep -q success",
     f"{TOOL} lacks .github/workflows/ci.yml windows_allowlist && {TOOL} ci-job ci.yml b/s-2 test-windows"),
    ("uv run pytest -q && ! grep -rnE 'os\\.kill\\([^,]+, *0\\)' src/brindle --include=*.py | grep -v pidctl.py",
     f'uv run pytest -q && {TOOL} no-use "os\\.kill\\([^,]+, *0\\)" src/brindle --except pidctl.py'),
    pytest.param(
     "python3 -c \"import json,sys; d=json.load(open('scripts/windows/suite-triage.json')); "
     "p=[x for x in d['fix_split'] if x['order']==7][0]; a={l.strip() for l in open('tests/windows_allowlist.txt')}; "
     "t=p.get('test_files') or []; sys.exit(0 if p.get('status')=='done' or (t and all(f in a for f in t)) else 1)\"",
     f"{TOOL} triage-part 7",
     marks=pytest.mark.variant("the one-liner 25 checks were: matched as a whole, not rewritten as python3")),
    # A quoted `&&` is not where the line splits, and python3 inside the quotes is left alone.
    pytest.param('python3 -c "print(1 if a and b else 0) # a && python3 b"',
                 'uv run python -c "print(1 if a and b else 0) # a && python3 b"',
                 marks=pytest.mark.variant("a quoted && must not split the line, nor quoted python3 be rewritten")),
])
def test_each_posix_only_check_is_rewritten_to_one_windows_runs(old, new):
    assert port.port(old) == new
    assert port.not_portable(new) is None


def test_apply_writes_nothing_when_a_check_has_no_rule_or_gives_a_different_result(tmp_path, monkeypatch, capsys):
    goal = tmp_path / "goal.md"
    # No rule covers sed: the run stops there, whatever else it could rewrite.
    goal.write_text("## one\ncheck: python3 ok.py\n\n## two\ncheck: sed -n 1p README.md\n")
    assert port.main([str(goal), "--apply", "--cwd", str(tmp_path)]) == 1
    assert goal.read_text().count("python3") == 1 and "sed" in capsys.readouterr().out

    # Every check has a rule, but the rewritten one fails where the original passed.
    goal.write_text("## one\ncheck: python3 ok.py\n")
    monkeypatch.setattr(port, "passes", lambda command, cwd: command.startswith("python3"))
    assert port.main([str(goal), "--apply", "--cwd", str(tmp_path)]) == 1
    assert goal.read_text() == "## one\ncheck: python3 ok.py\n"
    assert list(tmp_path.iterdir()) == [goal]

    # Same result: only the check line changes, and the original is kept beside it.
    monkeypatch.setattr(port, "passes", lambda command, cwd: True)
    assert port.main([str(goal), "--apply", "--cwd", str(tmp_path)]) == 0
    assert goal.read_text() == "## one\ncheck: uv run python ok.py\n"
    kept = [p for p in tmp_path.iterdir() if p != goal]
    assert [p.read_text() for p in kept] == ["## one\ncheck: python3 ok.py\n"]


def test_a_broken_check_may_start_passing_only_as_a_named_repair_and_only_when_asked(tmp_path, monkeypatch):
    goal = tmp_path / "goal.md"
    rows = test_each_posix_only_check_is_rewritten_to_one_windows_runs.pytestmark[0].args[1]
    broken = next(old for old, new in (getattr(row, "values", row) for row in rows) if new.endswith("triage-part 7"))
    goal.write_text(f"## part 7\ncheck: {broken}\n")
    monkeypatch.setattr(port, "passes", lambda command, cwd: "triage-part" in command)   # crashed before, passes after
    assert port.main([str(goal), "--apply", "--cwd", str(tmp_path)]) == 1
    assert broken in goal.read_text()
    assert port.main([str(goal), "--apply", "--accept-repairs", "--cwd", str(tmp_path)]) == 0
    assert goal.read_text() == f"## part 7\ncheck: {TOOL} triage-part 7\n"


@pytest.mark.parametrize("done, allowlist, code", [
    ("done", None, 0),                      # done, and the allowlist file is gone: what crashed the old check
    ("open", "tests/a.py\n", 0),            # not marked done, every file it names is allowed
    pytest.param("open", None, 1, marks=pytest.mark.variant("a missing allowlist must not read as every file allowed")),
])
def test_a_triage_part_is_done_by_its_status_or_by_the_allowlist(tmp_path, monkeypatch, done, allowlist, code):
    (tmp_path / "scripts" / "windows").mkdir(parents=True)
    (tmp_path / "scripts/windows/suite-triage.json").write_text(
        '{"fix_split": [{"order": 7, "status": "%s", "test_files": ["tests/a.py"]}]}' % done)
    if allowlist:
        (tmp_path / "tests").mkdir()
        (tmp_path / "tests/windows_allowlist.txt").write_text(allowlist)
    monkeypatch.chdir(tmp_path)
    assert portable_check.main(["triage-part", "7"]) == code


@pytest.mark.parametrize("argv, code", [
    (["has", "src/a.py", "kill"], 0),
    pytest.param(["has", "missing.txt"], 1, marks=pytest.mark.variant("`test -f`: a missing file must fail")),
    pytest.param(["lacks", "src/a.py", "kill"], 1, marks=pytest.mark.variant("text that is there must fail")),
    (["lacks", "missing.txt", "kill"], 0),             # `! grep -q` on a file that isn't there
    (["no-use", r"os\.kill\(", "src"], 1),
    (["no-use", r"os\.kill\(", "src", "--except", "a.py"], 0),
])
def test_portable_checks_exit_as_the_shell_commands_they_replace(tmp_path, monkeypatch, argv, code):
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "a.py").write_text("os.kill(pid, 0)\n")
    monkeypatch.chdir(tmp_path)
    assert portable_check.main(argv) == code
