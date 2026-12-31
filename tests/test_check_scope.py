"""check_scope narrows a pytest check to the tests that import a change,
however they import it, instead of falling back to the full suite."""
import json
import os
import shlex
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from conftest import sh
from brindle import autopilot, check_scope, codemap, gates, git, pidctl, session_sync, workspaces
from brindle.db import Agent

PYTEST = "uv run pytest -q"
# A scoped command is written for the shell that runs checks: /bin/sh, or cmd.exe on native Windows.
PRINTS = "echo " if pidctl.WINDOWS else "printf "
NOTE_END = "& " if pidctl.WINDOWS else "; "
NONE_PASSES = (" || (if errorlevel 6 (exit 2) else if errorlevel 5 (exit 0) "
               "else if errorlevel 2 (exit 2) else if errorlevel 1 (exit 1) else (exit 2))" if pidctl.WINDOWS
               else " || exit $(( $? == 5 ? 0 : $? ))")


def quoted(tests):
    return " ".join(f'"{t}"' if pidctl.WINDOWS else shlex.quote(t) for t in tests)


def noted(note):
    return f"{PRINTS}{note}{NOTE_END}" if pidctl.WINDOWS else f"printf '%s\\n' {shlex.quote(note)}{NOTE_END}"
SOURCES = {
    "src/brindle/__init__.py": "", "src/brindle/daemon/__init__.py": "",
    "src/brindle/agents.py": "from brindle import low\n\n\ndef f():\n    return 1\n",
    "src/brindle/low.py": "X = 1\n", "src/brindle/daemon/routes_read.py": "X = 1\n",
    "src/brindle/loader.py": "import importlib\n\n\ndef load(name):\n    return importlib.import_module(name)\n",
}
TESTS = {
    "tests/test_agents.py": "from brindle import agents\n",
    "tests/test_member.py": "from brindle.agents import f\n",
    "tests/test_patch.py": "def test_p(monkeypatch):\n    monkeypatch.setattr('brindle.agents.f', None)\n",
    "tests/test_dotted.py": "import brindle.daemon.routes_read\n",
    "tests/test_lazy.py": "def test_l():\n    from brindle.daemon import routes_read\n",
    "tests/test_attr.py": "import brindle.daemon\n\n\ndef test_a():\n    brindle.daemon.routes_read.X\n",
    "tests/test_alias.py": "import brindle.daemon as d\n\n\ndef test_a():\n    d.routes_read.X\n",
    "tests/test_bound.py": "from brindle import daemon\n\n\ndef test_b():\n    daemon.routes_read.X\n",
    "tests/test_any.py": "import importlib\n\n\ndef test_any(name):\n    importlib.import_module(name)\n",   # may be anything
    # A real repo has one of these; it once made every module unresolved.
    "tests/test_dynamic.py": "__import__('brindle.other', fromlist=names)\n",
    "tests/test_unrelated.py": "import os\n",
    "tests/test_loader.py": "from brindle import loader\n",   # loader may import low, but so may anything
}
CAPPED = check_scope.CAP_NOTE.format(max=2, tests="tests/test_agents.py")


def run(tests):
    return f"{PYTEST} {quoted(tests)}"


@pytest.mark.parametrize("code, ok, reads_as_one", [
    pytest.param(5, True, False, id="no test selected passes"),
    pytest.param(1, False, True, id="pytest's failure stays exit 1"),
    pytest.param(3, False, False, id="a crash never reads as exit 1"),
])
@pytest.mark.variant("each exit code runs the shell suffix differently; Python coverage can't see a shell line")
def test_a_filtered_check_passes_only_on_no_tests_and_keeps_other_exits(tmp_path, code, ok, reads_as_one):
    """``gates`` reruns a duration-only failure only on exit 1, so the filter's
    "nothing selected" pass must not turn a crash's code into 1."""
    exits = f"cmd /c exit {code}" if pidctl.WINDOWS else f"sh -c 'exit {code}'"
    passed, out = autopilot.run_check(check_scope._or_none_collected(exits), str(tmp_path), {}, 60)
    assert passed is ok
    assert (out.rsplit("\n", 1)[-1] == "(exit 1)") is reads_as_one


@pytest.mark.parametrize("cmd, said", [
    pytest.param("pytest -n auto", "auto", id="auto"),
    pytest.param("uv run pytest -q -n4 tests", 4, id="joined"),
    pytest.param("pytest --numprocesses=3", 3, id="long"),
    pytest.param("echo \"the branch's tests\"; pytest -n logical tests", "auto", id="after-a-note"),
    pytest.param("pytest -q | head -n 5", None, id="another-program's"),
])
@pytest.mark.variant("each way of writing (or not writing) the workers is read by the same pattern")
def test_named_workers_reads_the_commands_own_n(cmd, said):
    assert check_scope.named_workers(cmd) == said


@pytest.mark.parametrize("changed,max_files,ran", [
    ("src/brindle/agents.py", 2, noted(CAPPED) + run(["tests/test_agents.py"])),
], ids=["capped"])
def test_imports_scope_the_check(repo, tmp_path, monkeypatch, changed, max_files, ran):
    for name, text in {**SOURCES, **TESTS}.items():
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_text(text)
    sh("git add -A && git commit -qm base", repo)
    base = sh("git rev-parse HEAD", repo)
    (repo / changed).write_text((repo / changed).read_text().replace("1", "2"))
    graph = tmp_path / "graph.json"
    graph.write_text(json.dumps({"nodes": [{"id": "agents_f", "label": "f()", "source_file": "src/brindle/agents.py"}]}))
    monkeypatch.setattr(codemap, "graph_path", lambda ws: graph)
    monkeypatch.setattr(check_scope, "affected_tests", lambda g, node_id, cwd: set())
    ws = SimpleNamespace(path=str(repo))

    assert check_scope.command(ws, PYTEST, check_scope.CheckScope(), (base, [changed]), max_files) == ran


@pytest.mark.parametrize("changed", [
    "integration/test_api.py",
    pytest.param("unmapped.py", marks=pytest.mark.variant("An unmapped source file requires the full commands")),
    pytest.param("integration/api_cases.py", marks=pytest.mark.variant(
        "A nonstandard explicitly selected file still matches when inference reaches a different test")),
])
def test_merge_recheck_preserves_explicit_paths_and_unmapped_fallback(repo, changed):
    (repo / "pyproject.toml").write_text('[tool.pytest.ini_options]\ntestpaths = ["tests"]\n')
    path = repo / changed
    path.parent.mkdir(exist_ok=True)
    path.write_text("def test_api():\n    pass\n")
    base = git.head(repo)
    named = f"pytest {changed}" if changed.startswith("integration/") else "pytest integration/test_api.py"
    broad = "pytest"
    commands = [named, broad]
    expected = {named}
    if changed == "integration/api_cases.py":
        (path.parent / "__init__.py").write_text("")
        (repo / "tests").mkdir()
        (repo / "tests/test_shared.py").write_text(
            "from integration import api_cases\n\ndef test_shared():\n    api_cases.test_api()\n")
        commands.append("pytest tests/test_shared.py")
        expected.update(commands)
    elif changed == "unmapped.py":
        expected.add(broad)
    ws = SimpleNamespace(path=str(repo), repo_root=str(repo), base_branch=None)
    assert check_scope.affected_checks(ws, base, [changed], commands) == expected


def test_tests_pytest_would_not_collect_are_not_named(repo, monkeypatch):
    """Naming a path bypasses norecursedirs and testpaths: parked tests under dev/ must not run."""
    (repo / "pyproject.toml").write_text('[tool.pytest.ini_options]\ntestpaths = ["tests"]\nnorecursedirs = ["dev", ".*"]\n')
    for name in ("dev/x/test_a.py", "tests/test_b.py"):
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_text("def test_t():\n    pass\n")
    sh("git add -A && git commit -qm base", repo)
    base = sh("git rev-parse HEAD", repo)
    monkeypatch.setattr(codemap, "graph_path", lambda ws: None)
    ws = SimpleNamespace(path=str(repo))
    scope = check_scope.CheckScope()

    both = check_scope.command(ws, PYTEST, scope, (base, ["dev/x/test_a.py", "tests/test_b.py"]))
    assert both == run(["tests/test_b.py"])
    assert check_scope.command(ws, PYTEST, scope, (base, ["dev/x/test_a.py"])) is None   # nothing left: a pass


HUB = ("from math import floor as operation\n\nLIMIT = 1\n\n\ndef a():\n    return LIMIT\n\n\n"
       "def b():\n    return operation(2.5)\n\n\ndef helper():\n    return 0\n")
# Every test imports the hub module; each runs only part of it (by line, as coverage records it): helper() none.
# test_a2 shares test_a's file but runs none of it; test_b's contexts carry its parameters.
RAN = {"tests/test_a.py::test_a": [7], "tests/test_a.py::test_a2": [], "tests/test_b.py::test_b[1]": [11],
       "tests/test_b.py::test_b[2]": [11], "tests/test_c.py::test_c": []}
HUB_TESTS = {"tests/test_a.py": "def test_a():\n    assert hub.a()\n\n\ndef test_a2():\n    assert hub\n",
             "tests/test_b.py": "import pytest\n\n\n@pytest.mark.parametrize('n', [1, 2])\ndef test_b(n):\n"
                                "    assert hub.b()\n",
             "tests/test_c.py": "def test_c():\n    assert hub\n"}


def fake_coverage_run(commands):
    """autopilot.run_check: records the command and, for a run with per-test
    coverage, the data pytest-cov would leave at COVERAGE_FILE."""
    from coverage import CoverageData

    def run(cmd, cwd, env, timeout, *, cancel=None):
        commands.append(cmd)
        if "--cov-context=test" in cmd:
            data = CoverageData(env["COVERAGE_FILE"])
            hub = str(Path(cwd).resolve() / "src/pkg/hub.py")
            data.set_context("")
            data.add_lines({hub: [1, 3, 6, 10, 14]})   # the import, during collection
            for test, lines in RAN.items():
                data.set_context(f"{test}|run")
                data.add_lines({hub: lines})
            data.write()
        return True, ""
    return run


@pytest.mark.parametrize("where,drift,old,new,ran", [
    # Only the test that ran a(), not test_a2 beside it in the same file.
    pytest.param("worker", None, "return LIMIT\n", "return LIMIT + 1\n", "tests/test_a.py::test_a",
                 marks=pytest.mark.variant("A function-body change on a worker's branch must run only the tests that "
                                           "executed it, not every importer")),
    pytest.param("worker-other-session", None, "return LIMIT\n", "return LIMIT + 1\n", "tests/test_a.py::test_a",
                 marks=pytest.mark.variant("A full run on a sibling branch with different pytest configuration "
                                           "must leave the worker's ancestor map available for scoping")),
    pytest.param("worker-no_map", None, "return LIMIT\n", "return LIMIT + 1\n",
                 "tests/test_a.py tests/test_b.py tests/test_c.py",
                 marks=pytest.mark.variant("Without coverage, the worker should run the importing test files")),
    pytest.param("worker-no_map-capped", None, "return LIMIT\n", "return LIMIT + 1\n",
                 "tests/test_a.py tests/test_b.py",
                 marks=pytest.mark.variant("The inference cap should still narrow the run without namesake tests")),
    pytest.param("worker-no_map-filtered-cap", None, "return LIMIT\n", "return LIMIT + 1\n",
                 "tests/test_a.py tests/test_b.py tests/test_c.py",
                 marks=pytest.mark.variant("A keyword filter can match only an affected file beyond the cap")),
    pytest.param("worker-no_map-no-reached-tests", None, "return LIMIT\n", "return LIMIT + 1\n", None,
                 marks=pytest.mark.variant("An unscopable worker change still runs full pytest without coverage")),
    pytest.param("worker-no_map-after-squash", None, "return LIMIT\n", "return LIMIT + 1\n",
                 "tests/test_a.py::test_a",
                 marks=pytest.mark.variant("A squash merge should preserve the usefulness of a worker's map")),
    # Every case of a parametrized test, by its node id without parameters.
    pytest.param("merge-main", None, "operation(2.5)", "operation(3.5)", "tests/test_b.py::test_b",
                 marks=pytest.mark.variant("The session checkout's check after a merge of main must scope by the map "
                                           "too, from the pre-merge commit")),
    # A module-level value or import runs the tests of the code reading it, though they never name it
    # (a module-level assignment the same way: see the reordered rows below).
    ("worker", None, "floor as", "ceil as", "tests/test_b.py::test_b"),
    # Since the map, main made a() call helper(): a change to helper() reaches test_a through a().
    pytest.param("worker", ("return LIMIT\n", "return LIMIT + helper()\n"), "return 0", "return 1",
                 "tests/test_a.py::test_a",
                 marks=pytest.mark.variant("A map older than the code must follow calls added since, or it misses "
                                           "the tests reaching the change through them")),
    # brindle pr on a session's branch: scoped to what it changes since origin/main, not the full suite.
    pytest.param("pre_pr", None, "return LIMIT\n", "return LIMIT + 1\n", "tests/test_a.py::test_a",
                 marks=pytest.mark.variant("brindle pr must narrow its checks to the PR's diff, not run the full "
                                           "suite (the reuse test in test_gates can't tell: a full pass is cached)")),
    # A repo without CI opts in to the whole suite before a PR (None: the same full run the map came from).
    pytest.param("pre_pr_full", None, "return LIMIT\n", "return LIMIT + 1\n", None,
                 marks=pytest.mark.variant("pre_pr_full: true must keep the full pre-PR run; ignoring the opt-in "
                                           "narrows checks in a repo with no CI")),
], ids=["worker-node", "other-session-map", "no_map", "no_map_capped", "no_map_filtered_cap", "no_map_no_reached_tests",
        "no_map_after_squash", "merge-main-node", "import", "outdated-map", "pre_pr", "pre_pr_full"])
def test_coverage_map_selects_the_tests_that_ran_the_changed_function(db, repo, monkeypatch, where, drift, old, new,
                                                                       ran):
    """A full run records which tests executed each function; a change to one
    function of a module every test imports then runs only the tests that
    executed it, on a worker's branch, after a merge of main and before a PR
    alike."""
    without_map = where.startswith("worker-no_map") and where != "worker-no_map-after-squash"
    filtered = where == "worker-no_map-filtered-cap"
    base_check = f"{PYTEST} -k test_c" if filtered else PYTEST
    check = f"{base_check} tests" if without_map else base_check
    config = {"checks": [check], "scoped_checks": "coverage", "pre_pr_full": where == "pre_pr_full"}
    if where == "worker-no_map-capped" or filtered:
        config["scoped_checks_max_files"] = 2
    files = {".brindle/config.json": json.dumps(config), "src/pkg/__init__.py": "", "src/pkg/hub.py": HUB}
    if where != "worker-no_map-no-reached-tests":
        files.update({name: "from pkg import hub\n\n\n" + text for name, text in HUB_TESTS.items()})
    if without_map:
        files["tests/test_unrelated.py"] = "def test_other(): pass\n"
    for name, text in files.items():
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_text(text)
    sh("git add -A && git commit -qm base", repo)
    sh("git push -q origin main", repo)   # the base a PR shows its diff against
    commands = []
    monkeypatch.setattr(autopilot, "run_check", fake_coverage_run(commands))
    root = workspaces.adopt_root(db, str(repo))
    if without_map:
        monkeypatch.setattr(codemap, "graph_path", lambda ws: None)
    elif where == "worker-no_map-after-squash":
        recorded = workspaces.create(db, str(repo), "recorded").workspace
        (Path(recorded.path) / "README.md").write_text("recorded\n")
        sh("git add README.md && git commit -qm recorded", Path(recorded.path))
        assert gates.run_checked(db, recorded, PYTEST, {}, 30)[0]
        sh("git merge --squash recorded", repo)
        sh('git commit -qm "squash recorded"', repo)
        assert not git.is_ancestor(repo, git.head(recorded.path), "HEAD")
    else:
        assert gates.run_checked(db, root, PYTEST, {}, 30)[0]   # the full run records the map
    before = sh("git rev-parse HEAD", repo)
    hub = HUB.replace(*drift) if drift else HUB
    if drift:
        (repo / "src/pkg/hub.py").write_text(hub)
        sh("git commit -qam drift", repo)

    if where == "worker-other-session":
        other = workspaces.create(db, str(repo), "other-session").workspace
        (Path(other.path) / "tests/conftest.py").write_text("collect_ignore = ['test_c.py']\n")
        sh('git add tests/conftest.py && git commit -qm "change collection"', Path(other.path))
        assert gates.run_checked(db, other, PYTEST, {}, 30)[0]
        assert "--cov-context=test" in commands[-1]

    if where.startswith("worker"):
        ws = workspaces.create(db, str(repo), "feat").workspace
        db.add_agent(Agent("w1", ws.id, "developer", "claude", None, "assign", "done", "@0", None, time.time()))
        (Path(ws.path) / "src/pkg/hub.py").write_text(hub.replace(old, new))
        sh("git commit -qam work", Path(ws.path))
        assert gates.run_checked(db, ws, check, {}, 30)[0]
    elif where.startswith("pre_pr"):   # no worker on the branch: only the PR's own diff narrows it
        ws = workspaces.create(db, str(repo), "sess").workspace
        (Path(ws.path) / "src/pkg/hub.py").write_text(hub.replace(old, new))
        sh("git commit -qam work", Path(ws.path))
        with gates.pr_checked(db, ws):
            pass
    else:   # main brought in a change to b(); the session checkout's check covers just that
        (repo / "src/pkg/hub.py").write_text(HUB.replace(old, new))
        sh('git commit -qam "merge origin/main"', repo)
        after = git.head(root.path)
        session_sync._record_checks(db, root, session_sync.Outcome("synced", old_sha=before, new_sha=after),
                                    checks=True, release=False)
        detached = []
        monkeypatch.setattr(session_sync, "_detach", detached.append)
        session_sync.start_checks(db, root)
        [argv] = detached
        session_sync.run_checks(db, *argv[-3:])

    if without_map:
        expected = check if ran is None else f"{base_check} {quoted(ran.split())}"
        if filtered:
            expected += NONE_PASSES
        assert [command.rsplit(NOTE_END, 1)[-1].removeprefix("exec ") for command in commands] == [expected]
        return
    assert "--cov-context=test" in commands[0]
    assert commands[2 if where == "worker-other-session" else 1:] == [
        commands[0] if ran is None else f"{PYTEST} {quoted(ran.split())}"]


RUN_Y = "\n\n\ndef run():\n    return Y\n"


@pytest.mark.parametrize("files,reader,edit", [
    # Read on import in a class body, through another member; run() reads the class attribute later.
    ({"pkg/hub.py": "LIMIT = 1\n\n\nclass Settings:\n    threshold = LIMIT\n    doubled = threshold * 2\n\n\n"
                    "def run():\n    return Settings.doubled\n"},
     "pkg/hub.py", ("pkg/hub.py", "LIMIT = 1", "LIMIT = 2")),
    # Re-exported by a star import (oddly spaced) that never spells the name.
    ({"pkg/hub.py": "LIMIT = 1\n", "pkg/api.py": "from pkg.hub import  *\n",
      "pkg/consumer.py": "from pkg.api import LIMIT\n\n\ndef run():\n    return LIMIT\n"},
     "pkg/consumer.py", ("pkg/hub.py", "LIMIT = 1", "LIMIT = 2")),
    # Only the order changes: Y now takes X's second value.
    ({"pkg/hub.py": "X = 1\nY = X\nX = 2" + RUN_Y}, "pkg/hub.py", ("pkg/hub.py", "Y = X\nX = 2", "X = 2\nY = X")),
    # Only the order of two imports of one name changes: Y is now floor, read when run() runs.
    ({"pkg/hub.py": "from math import floor as Y\nfrom math import ceil as Y" + RUN_Y}, "pkg/hub.py",
     ("pkg/hub.py", "floor as Y\nfrom math import ceil", "ceil as Y\nfrom math import floor")),
], ids=["class-body", "star-reexport", "reordered", "reordered-imports"])
def test_module_level_change_reaches_the_tests_of_its_readers(repo, files, reader, edit):
    """The one test that ran ``run()``, which reads the changed value only
    indirectly, is selected; nothing else ran anything."""
    from brindle import coverage_map

    for name, text in {"pkg/__init__.py": "", **files}.items():
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_text(text)
    sh("git add -A && git commit -qm base", repo)
    known = {name: {q: [] for q in coverage_map.line_scopes(text)} for name, text in files.items()}
    known[reader]["run"] = [0]
    data = {"commit": sh("git rev-parse HEAD", repo), "tests": ["tests/test_run.py"], "files": known}
    path, old, new = edit
    (repo / path).write_text((repo / path).read_text().replace(old, new))

    assert coverage_map.targets(repo, data, coverage_map.changed_since(repo, data)) == {"tests/test_run.py"}


DB_PY = ('SCHEMA = """\nCREATE TABLE IF NOT EXISTS items (\n    x TEXT CHECK (x != \'a  b\')\n);\n"""\n\n\n'
         'def open_db():\n    return SCHEMA\n')
SCHEMA_TESTS = {"tests/test_db_schema.py": "def test_s(): pass\n", "tests/test_jobs.py": "Q = 'SELECT * FROM jobs'\n",
                "tests/test_items.py": "Q = 'SELECT x FROM items'\n", "tests/test_x.py": "def test_x(): pass\n",
                "tests/test_y.py": "def test_y(): pass\n"}


@pytest.mark.parametrize("old,new,ran", [
    ('\n"""', '\nCREATE TABLE IF NOT EXISTS jobs (id TEXT);\n"""', {"tests/test_db_schema.py", "tests/test_jobs.py"}),
    ('\n"""', '\nALTER TABLE items ADD COLUMN y TEXT;\n"""', {"tests/test_db_schema.py", "tests/test_items.py"}),
    pytest.param("x TEXT", "x TEXT NOT NULL", {"tests/test_x.py", "tests/test_y.py"},   # every test that opens a DB
                 marks=pytest.mark.variant("A changed (not added) constraint must fall back to every test opening "
                                           "a DB, not be scoped like an addition")),
    # A quoted literal of an existing constraint changes (only in its spacing) alongside an added table.
    pytest.param("'a  b')\n);\n", "'a b')\n);\nCREATE TABLE IF NOT EXISTS jobs (id TEXT);\n",
                 {"tests/test_x.py", "tests/test_y.py"},
                 marks=pytest.mark.variant("Whitespace normalisation must not hide a change inside a quoted literal "
                                           "behind an added table")),
], ids=["added-table", "added-column", "changed-constraint", "changed-literal-and-table"])
def test_added_ddl_runs_the_tests_of_its_tables(repo, old, new, ran):
    """A schema string that only gains a table or a column runs the tests
    naming it and the schema tests, not every test that opens a database."""
    from brindle import coverage_map

    for name, text in {"pkg/__init__.py": "", "pkg/db.py": DB_PY, **SCHEMA_TESTS}.items():
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_text(text)
    sh("git add -A && git commit -qm base", repo)
    known = {"pkg/db.py": {q: [] for q in coverage_map.line_scopes(DB_PY)}}
    known["pkg/db.py"]["open_db"] = [0, 1]
    data = {"commit": sh("git rev-parse HEAD", repo), "tests": ["tests/test_x.py", "tests/test_y.py"], "files": known}
    (repo / "pkg/db.py").write_text(DB_PY.replace(old, new, 1))

    assert coverage_map.targets(repo, data, coverage_map.changed_since(repo, data)) == ran


CONFTEST = ("import pytest\nimport pytest_asyncio\nimport wrapt\nfrom pytest import fixture as fx\nfrom .helpers import fixture as own_fixture\n\nIGNORED = ['test_off.py']\ncollect_ignore = IGNORED\n\n\n"
            "@pytest.fixture\ndef db():\n    return 1\n\n\n"
            "@pytest.fixture(scope='session')\ndef cache():\n    return 1\n\n\n"
            "@pytest.fixture\ndef client(cache):\n    return cache\n\n\n"
            "@pytest.fixture(scope='session', name='store')\ndef make_store():\n    return 1\n\n\n"
            "@fx(scope='session', name='blob')\ndef make_blob():\n    return 1\n\n\n"
            "@pytest_asyncio.fixture(scope='session', name='conn')\nasync def make_conn():\n    return 1\n\n\n"
            "@pytest_asyncio.fixture(autouse=True)\nasync def loop_guard():\n    return 1\n\n\n"
            "@wrapt.decorator\ndef flaky():\n    return 1\n\n\n"
            "@own_fixture\ndef backing():\n    return 1\n\n\n"
            "@pytest.fixture\ndef wrapped(flaky):\n    return 1\n\n\n"
            "@pytest.fixture(autouse=True)\ndef clean():\n    yield 1\n\n\n"
            "def pytest_collection_modifyitems(items):\n    return None\n")
FIXTURE_TESTS = {"tests/test_db.py": "def test_d(db):\n    assert db\n", "tests/test_cache_a.py": "def test_a(cache): pass\n",
                 "tests/test_cache_b.py": "def test_b(cache): pass\n", "tests/test_client.py": "def test_c(client): pass\n",
                 "tests/test_store.py": "def test_s(store): pass\n", "tests/test_store_b.py": "def test_t(store): pass\n",
                 "tests/test_blob_a.py": "def test_ba(blob): pass\n", "tests/test_blob_b.py": "def test_bb(blob): pass\n",
                 "tests/test_conn_a.py": "def test_ca(conn): pass\n", "tests/test_conn_b.py": "def test_cb(conn): pass\n",
                 "tests/sub/conftest.py": "import pytest\n\n\n@pytest.fixture\ndef sub_client(cache):\n    return cache\n",
                 "tests/sub/test_sa.py": "def test_sa(sub_client): pass\n",
                 "tests/sub/test_sb.py": "def test_sb(sub_client): pass\n",
                 "tests/test_plain.py": "def test_p(): pass\n",
                 "tests/test_off.py": "def test_off():\n    assert False\n"}


def _fixture_row(old, new, ran, why):
    return pytest.param(old, new, ran, marks=pytest.mark.variant(why))


@pytest.mark.parametrize("old,new,ran", [
    _fixture_row("def db():\n    return 1", "def db():\n    return 2", {"tests/test_db.py"},
                 "A function-scoped fixture change must run only its requesters, not the whole suite"),
    # The map credits a session fixture's setup to the first test only: the others requesting it, directly or
    # through another fixture (here and in a conftest further down), run too.
    _fixture_row("def cache():\n    return 1", "def cache():\n    return 2",
                 {"tests/test_cache_a.py", "tests/test_cache_b.py", "tests/test_client.py", "tests/sub/test_sa.py",
                  "tests/sub/test_sb.py"},
                 "A session fixture's later and transitive requesters must run though the map credits only the first"),
    # Requested by its name=, not its function's name.
    _fixture_row("def make_store():\n    return 1", "def make_store():\n    return 2",
                 {"tests/test_store.py", "tests/test_store_b.py"},
                 "A fixture renamed by name= must select the tests requesting that name, not its function name"),
    # The same through an aliased decorator.
    _fixture_row("def make_blob():\n    return 1", "def make_blob():\n    return 2",
                 {"tests/test_blob_a.py", "tests/test_blob_b.py"},
                 "A fixture decorator imported under an alias must still be recognised as a fixture"),
    # A plugin's fixture, requested by its name=.
    _fixture_row("def make_conn():\n    return 1", "def make_conn():\n    return 2",
                 {"tests/test_conn_a.py", "tests/test_conn_b.py"},
                 "A plugin's fixture decorator (pytest_asyncio) must be recognised as a fixture"),
    _fixture_row("yield 1", "yield 2", None,   # autouse: every test
                 "An autouse fixture change must run every test, not only those naming it"),
    _fixture_row("def loop_guard():\n    return 1", "def loop_guard():\n    return 2", None,   # a plugin's autouse
                 "A plugin fixture's autouse= must run every test, as pytest's own autouse does"),
    _fixture_row("def flaky():\n    return 1", "def flaky():\n    return 2", None,
                 "A decorator brindle can't tell isn't a fixture must fail closed to the full suite"),
    # A local wrapper named fixture may set its own name= or autouse.
    _fixture_row("def backing():\n    return 1", "def backing():\n    return 2", None,
                 "A local wrapper named fixture must fail closed: it may set its own name= or autouse"),
    ("items):\n    return None", "items):\n    items.clear()", None),   # a hook: what is collected at all
    ("['test_off.py']", "[]", None),   # a collection setting, through a name: test_off.py is collected now
], ids=["fixture", "session-fixture", "named-fixture", "aliased-fixture", "plugin-fixture", "autouse", "plugin-autouse",
        "unknown-decorator", "local-fixture-wrapper", "hook", "collect-ignore"])
def test_a_conftest_change_runs_the_tests_using_its_fixtures(repo, monkeypatch, old, new, ran):
    """With per-test coverage a conftest change no longer runs everything."""
    from brindle import coverage_map

    for name, text in {"tests/conftest.py": CONFTEST, **FIXTURE_TESTS}.items():
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_text(text)
    sh("git add -A && git commit -qm base", repo)
    known = {"tests/conftest.py": {q: [] for q in coverage_map.line_scopes(CONFTEST)}}
    # cache's and store's setups are credited to the first test that ran them; clean ran for every test.
    known["tests/conftest.py"].update(db=[0], cache=[1], client=[3], make_store=[4], make_blob=[6], make_conn=[7],
                                      clean=[0, 1, 2, 3, 4, 5, 6, 7], loop_guard=[0, 1, 2, 3, 4, 5, 6, 7])
    tests = ["tests/test_db.py", "tests/test_cache_a.py", "tests/test_cache_b.py", "tests/test_client.py",
             "tests/test_store.py", "tests/test_plain.py", "tests/test_blob_a.py", "tests/test_conn_a.py"]
    base = sh("git rev-parse HEAD", repo)
    monkeypatch.setattr(coverage_map, "load", lambda *_: {"commit": base, "tests": tests, "files": known})
    (repo / "tests/conftest.py").write_text(CONFTEST.replace(old, new))
    ws = SimpleNamespace(path=str(repo), repo_root=str(repo))

    run = check_scope.command(ws, PYTEST, check_scope.inferred(PYTEST, "coverage"), (base, ["tests/conftest.py"]))
    if ran is None:
        assert run.startswith(PRINTS) and run.endswith(NOTE_END + PYTEST)   # in full, saying why
    else:
        assert run == f"{PYTEST} {quoted(sorted(ran))}"


@pytest.mark.parametrize("reached", [True, False], ids=["one-serial", "no-serial"])
def test_serial_check_scopes_the_tests_root(repo, monkeypatch, reached):
    from brindle import coverage_map

    source = "def core():\n    return 1\n"
    files = {"pkg/__init__.py": "", "pkg/core.py": source,
             "tests/test_core.py": "def test_plain(): pass\n",
             "tests/test_serial.py": "import pytest\n\n@pytest.mark.serial\ndef test_serial(): pass\n",
             "tests/conftest.py": "", "pytest.ini": "[pytest]\nmarkers = serial\n"}
    for name, text in files.items():
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_text(text)
    sh("git add -A && git commit -qm base", repo)
    base = sh("git rev-parse HEAD", repo)
    node = "tests/test_serial.py::test_serial"
    data = {"commit": base, "tests": [node], "files": {"pkg/core.py": {"core": [0] if reached else []}}}
    monkeypatch.setattr(coverage_map, "load", lambda *_: data)
    monkeypatch.setenv("PATH", f"{Path(sys.executable).parent}{os.pathsep}{os.environ['PATH']}")
    (repo / "pkg/core.py").write_text(source.replace("1", "2"))
    ws = SimpleNamespace(path=str(repo), repo_root=str(repo))

    (repo / ".brindle").mkdir(exist_ok=True)
    (repo / ".brindle/config.json").write_text(json.dumps({"scoped_checks": "coverage"}))
    # Dropping the root must leave the check's own quoting alone: cmd.exe doesn't read sh's single quotes.
    for cmd in ("pytest -q -m serial", 'pytest -q -m "serial and not slow" tests'):
        scope = check_scope.inferred(cmd, "coverage")
        selected = check_scope.command(ws, cmd, scope, (base, ["pkg/core.py"]))
        if reached:
            assert selected.startswith(cmd.removesuffix(" tests") + " ")
            assert shlex.split(selected.split(" || ")[0])[4:] == [node]
        else:
            assert selected is None
        for path in ("pytest.ini", "tests/conftest.py", ".brindle/config.json"):
            assert check_scope.command(ws, cmd, scope, (base, [path])) == cmd


def test_a_script_changed_since_the_map_runs_the_tests_that_run_it(repo, monkeypatch):
    """Main changed a script after the map was recorded and the branch changes
    only another module: the script's tests (it runs as a child process, so
    the map never saw them) run as well as those of the branch's change."""
    from brindle import coverage_map

    files = {"pkg/__init__.py": "", "pkg/mod.py": "def f():\n    return 1\n", "scripts/build.py": "X = 1\n",
             "tests/test_driver.py": "def test_d(): pass\n",
             "tests/test_runs_build.py": "ARGV = ['python', 'scripts/build.py']\n"}
    for name, text in files.items():
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_text(text)
    sh("git add -A && git commit -qm base", repo)
    known = {name: {q: [] for q in coverage_map.line_scopes(text)} for name, text in files.items() if "/test_" not in name}
    known["pkg/mod.py"]["f"] = [0]
    data = {"commit": sh("git rev-parse HEAD", repo), "tests": ["tests/test_driver.py"], "files": known}
    monkeypatch.setattr(coverage_map, "load", lambda *_: data)
    (repo / "scripts/build.py").write_text("X = 2\n")
    (repo / "package-lock.json").write_text("{}\n")     # an npm package since the map doesn't make it stale
    sh('git add -A && git commit -qm "main changed the script"', repo)
    base = sh("git rev-parse HEAD", repo)
    (repo / "pkg/mod.py").write_text("def f():\n    return 2\n")
    ws = SimpleNamespace(path=str(repo), repo_root=str(repo))

    run = check_scope.command(ws, PYTEST, check_scope.inferred(PYTEST, "coverage"), (base, ["pkg/mod.py"]))
    assert run == f"{PYTEST} {quoted(['tests/test_driver.py', 'tests/test_runs_build.py'])}"


def test_a_hub_change_runs_at_most_max_tests_most_specific_to_it(repo, monkeypatch):
    """A change to a function nearly every test passes through runs at most
    ``max_tests`` test cases: the branch's own and namesake ones (a whole
    file counting every case the map has in it), then single tests whose
    coverage is mostly the changed code, not the 186 the map credits."""
    from brindle import coverage_map

    hub = "def hub():\n    return 1\n"
    own = "def test_o():\n    assert 1\n"
    specific = [f"tests/test_s{i}.py::test_x" for i in range(10)]
    generic = [f"tests/test_g{i:02}.py::test_{x}" for i in range(88) for x in "xy"]
    owned = ["tests/test_own.py::test_o"]   # parametrized: five cases, so the own file counts five
    names = ["tests/test_hub.py::test_x", *owned, *specific, *generic]
    files = {"pkg/__init__.py": "", "pkg/hub.py": hub,
             **{coverage_map.test_file(t): "def test_x(): pass\n\n\ndef test_y(): pass\n" for t in names},
             "tests/test_own.py": own}
    for name, text in files.items():
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_text(text)
    sh("git add -A && git commit -qm base", repo)
    everyone = list(range(len(names)))
    broad = [i for i, t in enumerate(names) if t not in specific]   # these run much else too
    known = {"pkg/hub.py": {"": everyone, "hub": everyone},
             "pkg/big.py": {f"f{i}": broad for i in range(10)},
             "tests/test_own.py": {q: [1] for q in coverage_map.line_scopes(own)}}
    base = sh("git rev-parse HEAD", repo)
    data = {"commit": base, "tests": names, "cases": [5 if t in owned else 1 for t in names], "files": known}
    monkeypatch.setattr(coverage_map, "load", lambda *_: data)
    (repo / "pkg/hub.py").write_text(hub.replace("1", "2"))
    (repo / "tests/test_own.py").write_text(own.replace("1", "2"))
    ws = SimpleNamespace(path=str(repo), repo_root=str(repo))

    run = check_scope.command(ws, PYTEST, check_scope.CheckScope(coverage=True),
                              (base, ["pkg/hub.py", "tests/test_own.py"]), max_files=40, max_tests=40)
    ran = shlex.split(run.rsplit(NOTE_END + PYTEST, 1)[-1])
    assert run.startswith(PRINTS) and len(ran) == 40 - 5 + 1
    assert run.tests == 40     # the own file's five cases among them
    assert {"tests/test_hub.py", "tests/test_own.py", *specific} <= set(ran)
    assert all("::" in t for t in set(ran) - {"tests/test_hub.py", "tests/test_own.py"})


CORE = ("pkg/core.py", "return 1", "return 2")
PARAMETRIZED = "import pytest\nfrom values import VALUES\n\n\n@pytest.mark.parametrize('v', VALUES)\ndef test_example(v):\n    pass\n"


@pytest.mark.parametrize("files,tests,cases,renamed,edit,max_tests,ran", [
    # Main renamed a parametrized test after the map: the cap divides its file as pytest collects it now,
    # never by the name the map remembers, and counts the renamed test's five cases, not one.
    ({"tests/test_r.py": "import pytest\n\n\n@pytest.mark.parametrize('n', range(5))\ndef test_aaa_removed(n):\n"
                         "    pass\n\n\ndef test_b():\n    pass\n"},
     ["tests/test_r.py::test_aaa_removed", "tests/test_r.py::test_b"], [5, 1],
     ("tests/test_r.py", "test_aaa_removed", "test_aaa_new"), CORE, 2,
     ["tests/test_r.py::test_aaa_new[0]", "tests/test_r.py::test_b"]),
    # The namesake comes before a smaller, less specific test even when only part of it fits.
    pytest.param({"tests/test_core.py": "import pytest\n\n\n@pytest.mark.parametrize('n', range(5))\ndef test_c(n):\n    pass\n",
      "tests/test_g.py": "def test_g():\n    pass\n"},
     ["tests/test_core.py::test_c", "tests/test_g.py::test_g"], [5, 1], None, CORE, 1,
     ["tests/test_core.py::test_c[0]"],
                 marks=pytest.mark.variant("The namesake test keeps first place even when only part of it fits; "
                                           "losing it to a smaller, less specific test runs the wrong tests")),
    # One parametrized test with more cases than the cap runs only as many of its cases as fit, and they are
    # today's: the branch changes the parameter table, not the test file reading it.
    # (A fixture's params= in a conftest is module-level code there: that runs the check in full.)
    ({"tests/values.py": "VALUES = ['old-a', 'old-b', 'old-c']\n", "tests/test_x.py": PARAMETRIZED},
     ["tests/test_x.py::test_example"], [3], None, ("tests/values.py", "old-", "new-"), 2,
     ["tests/test_x.py::test_example[new-a]", "tests/test_x.py::test_example[new-b]"]),
    # The namesake file runs its covering test anyway: that test costs nothing more, leaving room for another.
    pytest.param(
        {"tests/test_core.py": "def test_c():\n    pass\n", "tests/test_more.py": "def test_m():\n    pass\n",
         "tests/test_other.py": "def test_o():\n    pass\n"},
        ["tests/test_core.py::test_c", "tests/test_more.py::test_m", "tests/test_other.py::test_o"], [1] * 3, None,
        CORE, 2, ["tests/test_core.py", "tests/test_more.py::test_m"],
        marks=pytest.mark.variant("A test already run by its whole namesake file must not use up the budget, "
                                  "or the cap runs fewer relevant tests than it allows")),
], ids=["renamed-since-map", "namesake-first", "oversized-params-changed", "covered-costs-nothing"])
def test_capped_selection_keeps_max_tests_with_tests_that_exist(repo, monkeypatch, files, tests, cases, renamed,
                                                                 edit, max_tests, ran):
    """The max_tests cap never names a test or case the checkout no longer
    has (it divides a selection as pytest collects it now), never runs more
    cases than it allows, and doesn't charge for a test already running as
    part of its whole file."""
    from brindle import coverage_map

    cmd = "pytest -q"   # collected for real, with this interpreter's pytest
    monkeypatch.setenv("PATH", f"{Path(sys.executable).parent}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("PYTEST_ADDOPTS", "-q")   # a quiet mode configured outside must not hide the ids collected
    for name, text in {"pkg/__init__.py": "", "pkg/core.py": "def core():\n    return 1\n", **files}.items():
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_text(text)
    sh("git add -A && git commit -qm base", repo)
    everyone = list(range(len(tests)))
    known = {name: {q: [] for q in coverage_map.line_scopes(text)} for name, text in files.items()}
    known["pkg/core.py"] = {"": everyone, "core": everyone}
    for i, t in enumerate(tests):
        known[coverage_map.test_file(t)][t.split("::")[1]] = [i]
    data = {"commit": sh("git rev-parse HEAD", repo), "tests": tests, "cases": cases, "files": known}
    monkeypatch.setattr(coverage_map, "load", lambda *_: data)
    if renamed:   # on main, after the map was recorded: the branch starts from here
        path, old, new = renamed
        (repo / path).write_text((repo / path).read_text().replace(old, new))
        sh("git commit -qam rename", repo)
    base = sh("git rev-parse HEAD", repo)
    path, old, new = edit
    (repo / path).write_text((repo / path).read_text().replace(old, new))
    ws = SimpleNamespace(path=str(repo), repo_root=str(repo))

    run = check_scope.command(ws, cmd, check_scope.CheckScope(coverage=True), (base, [path]), max_tests=max_tests)
    assert run.startswith(PRINTS) and shlex.split(run.rsplit(NOTE_END + cmd, 1)[-1]) == ran


def test_coverage_reach_tokenises_each_file_once_and_caches_scope(repo, brindle_home, monkeypatch):
    """Readers.of(), conftest_tests() and tests_of_tables() tokenise each file at most
    once per walk instead of compiling and scanning \\b(a|b|...)\\b over every file on
    each worklist round, and check_scope.command() caches clean-commit scopes on disk."""
    import re as stdlib_re

    from brindle import coverage_map

    # Build a repo of 20 files with a 5-hop import chain, a class attribute, a DDL table and a conftest fixture.
    files = {
        "pkg/__init__.py": "",
        "pkg/m0.py": "VAL = 1\n\n\nclass Box:\n    tag = VAL\n",
        "pkg/m1.py": "from pkg.m0 import VAL\nA = VAL\n",
        "pkg/m2.py": "from pkg.m1 import A\nB = A\n",
        "pkg/m3.py": "from pkg.m2 import B\nC = B\n",
        "pkg/m4.py": "from pkg.m3 import C\n\n\ndef use(x):\n    return C + x.tag\n",
        "pkg/db.py": 'SCHEMA = """\nCREATE TABLE items (id TEXT);\n"""\n',
        "tests/conftest.py": "import pytest\n\n\n@pytest.fixture\ndef fx():\n    return 1\n",
        "tests/test_use.py": "def test_u(fx):\n    return 'widgets'\n",
    }
    for i in range(11):
        files[f"pkg/filler_{i:02}.py"] = f"def f_{i}():\n    return {i}\n"
    for name, text in files.items():
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_text(text)
    sh("git add -A && git commit -qm base", repo)
    base = sh("git rev-parse HEAD", repo)

    (repo / "pkg/m0.py").write_text("VAL = 2\n\n\nclass Box:\n    tag = VAL\n")
    (repo / "pkg/db.py").write_text('SCHEMA = """\nCREATE TABLE items (id TEXT);\nCREATE TABLE widgets (id TEXT);\n"""\n')
    (repo / "tests/conftest.py").write_text("import pytest\n\n\n@pytest.fixture\ndef fx():\n    return 2\n")
    sh("git commit -qam edit", repo)
    sha = sh("git rev-parse HEAD", repo)

    known = {name: {q: [] for q in coverage_map.line_scopes(text)} for name, text in files.items()}
    known["pkg/m4.py"]["use"] = [0]
    data = {"version": coverage_map.VERSION, "check": PYTEST, "commit": base, "built": time.time(),
            "tests": ["tests/test_use.py::test_u"], "cases": [1], "files": known}

    # Count both dynamic \b(...)\b regex scans (base) and word tokenisations (fixed).
    word_regex_scans = [0]
    tokenises = [0]

    class _CountedPattern:
        def __init__(self, pat):
            self._pat = pat

        def search(self, text):
            word_regex_scans[0] += 1
            return self._pat.search(text)

    class _ReProxy:
        escape = staticmethod(stdlib_re.escape)

        @staticmethod
        def compile(pattern, *a, **kw):
            compiled = stdlib_re.compile(pattern, *a, **kw)
            if isinstance(pattern, str) and pattern.startswith(r"\b("):
                return _CountedPattern(compiled)
            return compiled

    monkeypatch.setattr(coverage_map, "re", _ReProxy)
    if hasattr(coverage_map, "_file_words"):
        real_fw = coverage_map._file_words

        def counted_fw(text):
            tokenises[0] += 1
            return real_fw(text)

        monkeypatch.setattr(coverage_map, "_file_words", counted_fw)

    got = coverage_map.targets(repo, data, coverage_map.changed_since(repo, data))
    tracked = git.paths(["ls-files", "*.py"], repo)
    assert got == {"tests/test_use.py::test_u", "tests/test_use.py"}
    assert word_regex_scans[0] == 0
    assert 0 < tokenises[0] <= len(tracked)

    # Scope cache: repeated calls for the same clean (sha, cmd) reuse the cached command.
    mp = coverage_map.map_path(repo, PYTEST)
    mp.parent.mkdir(parents=True, exist_ok=True)
    mp.write_text(json.dumps(data))
    ws = SimpleNamespace(path=str(repo), repo_root=str(repo))
    scope = check_scope.inferred(PYTEST, "coverage")
    diff = (base, ["pkg/m0.py", "pkg/db.py", "tests/conftest.py"])
    target_calls = [0]
    real_targets = coverage_map.targets

    def counted_targets(*a, **kw):
        target_calls[0] += 1
        return real_targets(*a, **kw)

    monkeypatch.setattr(coverage_map, "targets", counted_targets)
    first = check_scope.command(ws, PYTEST, scope, diff, sha=sha)
    second = check_scope.command(ws, PYTEST, scope, diff, sha=sha)
    assert first == second and first == run(["tests/test_use.py"])
    assert target_calls[0] == 1
    assert first.tests == second.tests == 1

    # A new commit invalidates the scope cache.
    (repo / "pkg/m0.py").write_text("VAL = 3\n\n\nclass Box:\n    tag = VAL\n")
    sh("git commit -qam edit2", repo)
    sha2 = sh("git rev-parse HEAD", repo)
    third = check_scope.command(ws, PYTEST, scope, diff, sha=sha2)
    assert third == first and target_calls[0] == 2
