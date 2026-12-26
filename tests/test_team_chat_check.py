"""scripts/team_chat_check.py: its card table matches the spec, every one test is collected, and a
phase fails while anything of its cards is left to build (docs/design/team-chat/spec.md, section 8)."""

import importlib.util
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
DESIGN = Path(os.environ.get("BRINDLE_TEAM_CHAT_DESIGN_DIR", ROOT.parent / "brindle-design" / "team-chat"))
SPEC = DESIGN / "spec.md"
spec = importlib.util.spec_from_file_location("team_chat_check", ROOT / "scripts/team_chat_check.py")
check = importlib.util.module_from_spec(spec)
sys.modules["team_chat_check"] = check      # its dataclass looks its module up
spec.loader.exec_module(check)

FILE = re.compile(r"^[\w./-]+\.(py|ts|tsx|md|toml|json|rs)$")
MARK = "mark." + "team_chat"            # kept apart: the checker reads this file for markers


def spec_cards() -> dict[str, dict]:
    """Section 3's file lists and section 7's one test and checks-also, card by card."""
    text = SPEC.read_text(encoding="utf-8")
    cards: dict[str, dict] = {}
    current = None
    for line in text[text.index("**f3**"):text.index("### 3.1")].splitlines():
        head = re.match(r"^\*\*([^*]+)\*\*", line)
        if head:
            current = "d2c" if head.group(1) == "d2, part c" else head.group(1)
            cards[current] = {"files": [], "deleted": []}
        elif current and line.startswith("- "):
            names = [n for n in re.findall(r"`([^`]+)`", re.sub(r"\([^)]*\)", "", line)) if FILE.match(n)]
            cards[current]["deleted" if "(deleted" in line else "files"] += names
    for line in text[text.index("## 7."):text.index("## 8.")].splitlines():
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if len(cells) == 3 and cells[0] in cards:
            cards[cells[0]]["test"] = re.search(r"`([^`]+)`", cells[1]).group(1)
            cards[cells[0]]["also"] = [m.group(1) for piece in cells[2].split(";")
                                       if (m := re.search(r"`([^`]+)`", piece))]
    return cards


# d2c requires every collected test to run. Only collect the comparison with a local design repo.
if SPEC.is_file():
    @pytest.mark.variant("the card table drifting from the spec: it reads the table, so it runs no checker code")
    def test_d2c_the_card_table_matches_sections_3_and_7_of_the_spec():
        want = spec_cards()
        assert set(check.CARDS) == set(want)
        for card, entry in check.CARDS.items():
            assert entry["files"] == [path for path in want[card]["files"] if not path.startswith("docs/design/")], card
            assert entry.get("deleted", []) == want[card]["deleted"], card
            if card != "d2c":                   # the scaffold's own test is section 8's, not section 7's
                assert (entry["test"], entry["also"]) == (want[card]["test"], want[card]["also"]), card


def _collected(env: dict) -> str:
    nodes = [e["test"] for e in check.CARDS.values() if check.kind(e["test"]) == "pytest" and "::" in e["test"]]
    got = subprocess.run([sys.executable, "-m", "pytest", "--collect-only", "-q", "-p", "no:cacheprovider", *nodes],
                         cwd=ROOT, env=env, capture_output=True, text=True, check=False)
    return got.stdout


@pytest.mark.slow("two pytest collections in child processes")
def test_d2c_every_one_test_is_collected_under_team_chat_check_and_only_then(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    import team_chat_e2e

    # d2c runs this entire file, so the gate checks its source for markers too.
    assert check.marker_problems(ROOT, check.CARDS["d2c"]["test"]) == []
    env = {k: v for k, v in os.environ.items() if not k.startswith(("PYTEST_", "TEAM_CHAT_CHECK"))}
    on, off = _collected({**env, "TEAM_CHAT_CHECK": "1"}), _collected(env)
    for card, entry in check.CARDS.items():
        test = entry["test"]
        if check.kind(test) == "pytest" and "::" in test:
            assert test in on.splitlines(), (card, on[-2000:])
            marked = MARK in (check._test_source(ROOT, test) or "")
            assert (test in off.splitlines()) is not marked, card
        elif check.kind(test) == "vitest":    # the app's tests need node_modules: `--phase 0` runs `vitest list`
            file, _, title = test.partition("::")
            text = (ROOT / file).read_text()
            # Marked until its card is built, which turns it back into a plain describe (as pytest above).
            assert f'"{title}"' in text, card

    # The journey resolves its extra app checks by file and exact Vitest title.
    for entries in team_chat_e2e.ELSEWHERE.values():
        for entry in entries:
            if team_chat_e2e._kind(entry) == "vitest":
                file, title = entry.split("::", 1)
                assert f'"{title}"' in (ROOT / file).read_text(encoding="utf-8"), entry


def _fake_runner(report: str):
    def run(cmd, cwd, env):
        assert env["TEAM_CHAT_CHECK"] == "1"
        return subprocess.CompletedProcess(cmd, 0, report, "")
    return run


@pytest.mark.parametrize("source, report, failure", [
    pytest.param("def f():\n    return 1\n", "PASSED tests/test_x.py::test_f3_one", None,
                 marks=pytest.mark.variant("the main path: a built card's phase passes")),
    ('def f():\n    raise NotBuilt("f3", "x.f")\n', "PASSED tests/test_x.py::test_f3_one",
     "f3, not built, src/x.py:2"),
    ("def f():\n    return 1\n", "1 deselected in 0.01s",
     "f3, test failed: no test ran (deselected or not collected), tests/test_x.py::test_f3_one"),
    pytest.param("def f():\n    return 1\n", "SKIPPED [1] tests/test_x.py:3: later",
                 "f3, test failed: skipped, tests/test_x.py::test_f3_one",
                 marks=pytest.mark.variant("a skipped test counted as passing")),
])
def test_a_phase_fails_while_anything_of_its_cards_is_left_and_passes_once_built(
        tmp_path, monkeypatch, capsys, source, report, failure):
    (tmp_path / "src").mkdir()
    (tmp_path / "tests").mkdir()
    (tmp_path / "src/x.py").write_text(source)
    (tmp_path / "tests/test_x.py").write_text("import pytest\n\ndef test_f3_one():\n    pass\n")
    monkeypatch.setattr(check, "CARDS", {"f3": {"phase": "1", "files": ["src/x.py", "tests/test_x.py"],
                                                "test": "tests/test_x.py::test_f3_one", "also": []}})
    code = check.main(["--phase", "1"], root=tmp_path, runner=_fake_runner(report))
    lines = capsys.readouterr().out.splitlines()[:-1]
    assert (code, lines) == ((0, []) if failure is None else (1, [failure]))


TITLE = "c1 a reply opens in the thread panel"
ENTRY = f"app/src/x.test.tsx::{TITLE}"


def _vitest_runner(cmd, cwd, env):
    """vitest as the checker runs it: its JSON report, written where `--outputFile` says, passes TITLE."""
    out = next(a.split("=", 1)[1] for a in cmd if a.startswith("--outputFile="))
    Path(out).write_text('{"testResults": [{"assertionResults": [{"title": "%s", "status": "passed"}]}]}' % TITLE)
    return subprocess.CompletedProcess(cmd, 0, "", "")


@pytest.mark.parametrize("source, failure", [
    pytest.param(f'describe("Chat", () => {{\n  it("{TITLE}", () => {{}});\n}});\n', None,
                 marks=pytest.mark.variant("a present, unmarked test with spaces in its title read as a missing command")),
    ('describe("Chat", () => {\n  it("c1 another title", () => {});\n});\n', f"c1, test missing, {ENTRY}"),
    pytest.param(f'teamChat("c1")("Chat", () => {{\n  it("{TITLE}", () => {{}});\n}});\n', f"c1, test marked, {ENTRY}",
                 marks=pytest.mark.variant("a test still carrying its card's marker reported missing instead of marked")),
])
def test_a_vitest_entry_whose_title_has_spaces_is_checked_as_a_test(tmp_path, monkeypatch, capsys, source, failure):
    (tmp_path / "app/src").mkdir(parents=True)
    (tmp_path / "app/src/x.test.tsx").write_text(source)
    monkeypatch.setattr(check, "CARDS", {"c1": {"phase": "2", "files": ["app/src/x.test.tsx"], "test": ENTRY, "also": []}})
    code = check.main(["--phase", "2"], root=tmp_path, runner=_vitest_runner)
    lines = capsys.readouterr().out.splitlines()[:-1]
    assert (code, lines) == ((0, []) if failure is None else (1, [failure]))


def test_npx_launcher_found_outside_the_bare_command_search(tmp_path, monkeypatch):
    # Model Windows finding npx.cmd through PATHEXT while a bare process launch cannot.
    app = tmp_path / "app"
    app.mkdir()
    assertions = [{"title": TITLE, "status": "passed"}]
    report = json.dumps({"testResults": [{"assertionResults": assertions}]})
    (app / "vitest").write_text(
        "import pathlib, sys\n"
        "out = next(arg.split('=', 1)[1] for arg in sys.argv if arg.startswith('--outputFile='))\n"
        f"pathlib.Path(out).write_text({report!r})\n"
    )
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setattr(check.shutil, "which", lambda name: sys.executable if name == "npx" else None)
    assert check.run_test(tmp_path, ENTRY, check.run_child) is None


def test_passing_output_cannot_hide_a_failed_phase_runner(tmp_path, monkeypatch):
    def run(cmd, cwd, env):
        if "pytest" in cmd:
            return subprocess.CompletedProcess(cmd, 2, "PASSED tests/test_x.py::test_one")
        if "list" in cmd:
            return subprocess.CompletedProcess(cmd, 1, json.dumps([{"name": TITLE}]))
        if "playwright" in cmd:
            Path(env["PLAYWRIGHT_JSON_OUTPUT_NAME"]).write_text(json.dumps({"stats": {"expected": 1}, **extra}))
        else:
            out = next(a.split("=", 1)[1] for a in cmd if a.startswith("--outputFile="))
            assertions = [{"title": TITLE, "status": "passed"}]
            Path(out).write_text(json.dumps({"testResults": [{"assertionResults": assertions}], **extra}))
        return subprocess.CompletedProcess(cmd, code)

    monkeypatch.setattr(check, "CARDS", {"c1": {"test": ENTRY}})
    assert check.vitest_collected(tmp_path, run)
    assert check.run_test(tmp_path, "tests/test_x.py::test_one", run)
    for entry in (ENTRY, "app/chat.e2e.ts"):
        code, extra = -9, {}
        assert check.run_test(tmp_path, entry, run)
        code = 0
        assert check.run_test(tmp_path, entry, run) is None
        extra = {"errors": [{"message": "teardown failed"}]} if entry != ENTRY else {"success": False}
        assert check.run_test(tmp_path, entry, run)


def test_an_entry_with_arguments_and_no_test_name_is_still_a_command():
    assert check.kind("scripts/team_chat_e2e.py --card f3") == "command"


def test_final_fails_while_a_stub_module_or_a_marker_is_left(tmp_path, monkeypatch, capsys):
    (tmp_path / "src/brindle").mkdir(parents=True)
    (tmp_path / "tests").mkdir()
    (tmp_path / "src/brindle/chat_stub.py").write_text("class NotBuilt(Exception):\n    pass\n")
    (tmp_path / "src/a.py").write_text('from brindle.chat_stub import NotBuilt\nraise NotBuilt("f3", "a")\n')
    (tmp_path / "tests/test_z1.py").write_text(f'import pytest\n\n@pytest.{MARK}("z1")\ndef test_z1():\n    pass\n')
    monkeypatch.setattr(check, "CARDS", {"z1": {"phase": "final", "files": ["tests/test_z1.py"],
                                                "deleted": ["src/brindle/chat_stub.py"],
                                                "test": "tests/test_z1.py::test_z1", "also": []}})
    code = check.main(["--final"], root=tmp_path, runner=_fake_runner("PASSED tests/test_z1.py::test_z1"))
    lines = capsys.readouterr().out.splitlines()[:-1]
    assert code == 1
    assert sorted(lines) == sorted(["z1, NotBuilt left, src/a.py:2", "z1, stub module imported, src/a.py:1",
                                    "z1, test marker left, tests/test_z1.py:3",
                                    "z1, file not deleted, src/brindle/chat_stub.py",
                                    "z1, test marked, tests/test_z1.py::test_z1",
                                    "z1, use cases unchecked, scripts/team_chat_e2e.py"])


def test_final_fails_naming_each_use_case_no_journey_step_or_test_covers(tmp_path, monkeypatch, capsys):
    """The report's own mapping (the real team_chat_e2e.py): UC-01 has a journey step, UC-99 nothing."""
    (tmp_path / "scripts").mkdir()
    (tmp_path / "tests").mkdir()
    script = (ROOT / "scripts/team_chat_e2e.py").read_text(encoding="utf-8")
    (tmp_path / "scripts/team_chat_e2e.py").write_text(
        script + '\nUSE_CASE_IDS = ("UC-01", "UC-99")\n', encoding="utf-8")
    (tmp_path / "tests/test_z1.py").write_text("def test_z1():\n    pass\n")
    monkeypatch.setattr(check, "CARDS", {"z1": {"phase": "final", "files": [], "test": "tests/test_z1.py::test_z1",
                                                "also": []}})
    code = check.main(["--final"], root=tmp_path, runner=_fake_runner("PASSED tests/test_z1.py::test_z1"))
    assert (code, capsys.readouterr().out.splitlines()[:-1]) == (1, ["z1, use case not covered, UC-99"])


@pytest.mark.variant("the scaffold listing a file z1 deletes: the filter is one comprehension line, which "
                     "coverage can't tell apart, and without it --final fails phase 0 once z1 is built")
def test_a_file_a_later_card_deletes_is_not_missing_from_the_scaffolds_list(tmp_path, monkeypatch, capsys):
    """The scaffold (d2c) lists the stub modules z1 deletes: once deleted, phase 0 still passes."""
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests/test_x.py").write_text("def test_x():\n    pass\n")
    monkeypatch.setattr(check, "CARDS", {
        "d2c": {"phase": "0", "files": ["src/brindle/chat_stub.py", "tests/test_x.py"], "test": "tests/test_x.py",
                "also": []},
        "z1": {"phase": "final", "files": [], "deleted": ["src/brindle/chat_stub.py"], "test": "tests/test_x.py",
               "also": []}})
    code = check.main(["--phase", "0"], root=tmp_path, runner=_fake_runner("PASSED tests/test_x.py::test_x"))
    assert (code, capsys.readouterr().out.splitlines()[:-1]) == (0, [])


@pytest.mark.variant("this repository's own tree: the checker's code is covered above, on a made-up tree")
def test_z1_no_stub_and_no_marker_remain():
    assert check.leftovers(ROOT) == []
    assert check.uncovered(ROOT) == []
    assert [f for f in check.CARDS["z1"]["deleted"] if (ROOT / f).exists()] == []
    assert "team_chat(" not in (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    assert 'marker("team_chat")' not in (ROOT / "tests/conftest.py").read_text(encoding="utf-8")
