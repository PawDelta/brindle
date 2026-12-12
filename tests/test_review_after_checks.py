"""With checks configured the reviewer starts only after they finish, with
their results in its prompt; a repo without checks is reviewed at once."""
import asyncio
import json
import shutil
import time
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from conftest import sh
from brindle import agents, autopilot, gates, mcp_server, pipeline, workspaces
from brindle.config import LOCAL_CONFIG_FILE, RepoConfig
from brindle.db import Agent
from test_merge_order import add
from test_permission_providers import codex_payload


def inbox(db, agent_id):
    return [r["body"] for r in db.conn.execute(
        "SELECT body FROM inbox WHERE agent_id=? ORDER BY id", (agent_id,))]


def commit(ws, name):
    (Path(ws.path) / name).write_text("y = 2\n")
    sh("git add -A && git commit -qm more", Path(ws.path))


@pytest.fixture
def ws(db, repo, request):
    ws = workspaces.create(db, str(repo), "feat").workspace
    name, content = getattr(request, "param", ("new.py", "x = 1\n"))
    (Path(ws.path) / name).write_text(content)
    sh("git add -A && git commit -qm work", Path(ws.path))
    return ws


@pytest.fixture
def boss(db, repo, monkeypatch):
    root = workspaces.adopt_root(db, str(repo))
    add(db, root, "boss", "interactive", "supervisor", status="processing")
    monkeypatch.setenv("BRINDLE_AGENT_ID", "boss")
    return db.get_agent("boss")


@pytest.fixture
def spawned(monkeypatch):
    """Every reviewer spawn, recorded instead of started."""
    calls = []

    def fake_spawn(db_, ws_, profile, *, prompt=None, parent_id=None, mode="review", **kw):
        calls.append(prompt)
        return Agent("rev1", ws_.id, profile, "claude", parent_id, mode, "starting", "@0",
                     None, time.time())

    monkeypatch.setattr(agents, "spawn", fake_spawn)
    return calls


@pytest.fixture
def detached(monkeypatch):
    """Every helper process that would have been started detached."""
    calls = []
    monkeypatch.setattr(agents, "_detach", lambda argv: calls.append(argv))
    return calls


# -- the results are in the reviewer's prompt ------------------------------------------


@pytest.mark.parametrize("caller", ["boss"])
def test_a_crashing_check_run_starts_no_review_and_tells_the_caller(db, ws, boss, spawned, monkeypatch,
                                                                    caller):
    """Explicit request (no pipeline report): the caller is told, or for a UI
    request with no caller the worker's supervisor; no reviewer starts."""
    add(db, ws, "w1", "assign", parent="boss", result="done")
    monkeypatch.setattr(gates, "check_summary",
                        lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("boom")))
    assert agents.review_after_checks(db, caller, ws, "reviewer", None,
                                      RepoConfig(checks=["true"])) is None
    assert spawned == []
    told = db.pop_pending("boss")
    assert told is not None and "crashed" in told.body and "boom" in told.body


def test_timed_out_checks_start_no_review_and_are_not_sent_as_a_failure(db, ws, boss, spawned, monkeypatch):
    add(db, ws, "w1", "assign", parent="boss", result="done")
    failed = []
    monkeypatch.setattr(pipeline, "on_checks_failed", lambda *a: failed.append(a))
    monkeypatch.setattr(gates, "check_summary", lambda *a, **kw: "TIMEOUT `suite`\ntimed out, not a failure")
    assert agents.review_after_checks(db, "boss", ws, "reviewer", None, RepoConfig(checks=["suite"])) is None
    assert spawned == [] and failed == []
    assert db.pop_pending("boss") is not None   # the supervisor was told


def test_a_branch_that_moves_before_dispatch_is_checked_again_not_reviewed_unchecked(
        db, ws, boss, spawned, monkeypatch):
    """The head moves after the checks end, while the run waits for the
    dispatch lock: the old commit's results never reach a reviewer of the new one."""
    ran = []

    def checks(db_, ws_, cfg, cancel=None):
        ran.append(gates.head(ws))
        return "PASS `suite`"

    real_lock = agents.review_dispatch_lock
    moved = []

    def lock(ws_id, **kw):
        if ran and not moved:
            moved.append(1)
            commit(ws, "more.py")   # moved on lock acquisition
        return real_lock(ws_id, **kw)

    monkeypatch.setattr(gates, "check_summary", checks)
    monkeypatch.setattr(agents, "review_dispatch_lock", lock)
    agents.review_after_checks(db, "boss", ws, "reviewer", None, RepoConfig(checks=["suite"]))
    assert len(ran) == 2 and ran[0] != ran[1] and len(spawned) == 1 and ran[1][:8] in spawned[0]


# -- no reviewer until the checks finish -----------------------------------------------


# -- the head moving cancels -----------------------------------------------------------


def test_the_run_gives_up_when_the_head_moves_during_the_checks(db, ws, boss, spawned, monkeypatch):
    seen = {}

    def fake_summary(db_, ws_, cfg, cancel=None):
        seen["before"] = cancel()
        commit(ws, "more.py")
        seen["after"] = cancel()
        raise gates.Abandoned("moved")

    monkeypatch.setattr(gates, "check_summary", fake_summary)
    assert agents.review_after_checks(db, "boss", ws, "reviewer", None,
                                      RepoConfig(checks=["suite"])) is None
    assert seen == {"before": False, "after": True}
    assert spawned == []


# -- the callers -----------------------------------------------------------------------


def test_the_mcp_tool_returns_at_once_and_detaches_the_review(db, repo, ws, boss, spawned, detached):
    (repo / ".brindle").mkdir(exist_ok=True)
    (repo / ".brindle" / "config.json").write_text(json.dumps({"checks": ["true"]}))
    db.set_check_duration(ws.repo_root, "true", 120.0)
    out = asyncio.run(mcp_server.request_review(ws.id, profile="reviewer"))
    assert "checks are running" in out and "about 2 min" in out
    assert spawned == [] and len(detached) == 1 and "_review-after-checks" in detached[0]


def test_the_mcp_tool_says_so_when_the_worktree_is_gone(db, repo, ws, boss, spawned, detached):
    (repo / ".brindle").mkdir(exist_ok=True)
    (repo / ".brindle" / "config.json").write_text(json.dumps({"checks": ["true"]}))
    shutil.rmtree(ws.path)   # removed outside brindle: the row outlives the directory
    out = asyncio.run(mcp_server.request_review(ws.id, profile="reviewer"))
    assert "No reviewer started" in out and ws.path in out
    assert spawned == [] and detached == []


REVIEW_CHECK = "ruff check src"
COMPOUND_CHECK = "cd tests && ruff check ."


@pytest.fixture
def review_checks_config(repo):
    (repo / ".brindle" / "config.json").write_text(json.dumps({
        "checks": [REVIEW_CHECK, COMPOUND_CHECK], "review_runs_checks": True,
    }))


def test_review_runs_checks_launch(db, ws, boss, review_checks_config, monkeypatch):
    launched = []

    def launch(database, reviewer, workspace, **kwargs):
        launched.append(agents._profile_for(database, reviewer, workspace))

    monkeypatch.setattr(agents, "_reviewer_can_run", lambda *a, **kw: None)
    monkeypatch.setattr(agents, "model_problem", lambda *a, **kw: None)
    monkeypatch.setattr(agents, "_launch", launch)
    profile = replace(agents.load_profile("reviewer-codex", ws.repo_root), model="test-model")
    resolved = agents.resolve_review_launch(profile, ws, boss.id)
    reviewer = agents.request_review(db, boss, ws, "reviewer-codex", check_summary="PASS `cached`")
    assert f"Bash({REVIEW_CHECK})" in resolved.allowed_tools
    assert f"Bash({REVIEW_CHECK})" in launched[0].allowed_tools
    assert REVIEW_CHECK in reviewer.task and "tests_run" in reviewer.task
    assert "don't run the whole suite yourself" not in reviewer.task

    def decision(command):
        return agents.permission_request_decision(
            db, reviewer, codex_payload("Bash", {"command": command}, ws.path), provider="codex")

    assert decision(REVIEW_CHECK)["hookSpecificOutput"]["decision"]["behavior"] == "allow"
    assert decision(REVIEW_CHECK + " -v")["hookSpecificOutput"]["decision"]["behavior"] == "allow"
    assert decision(COMPOUND_CHECK)["hookSpecificOutput"]["decision"]["behavior"] == "allow"
    with_args = decision(COMPOUND_CHECK + " --output-format concise")
    assert with_args["hookSpecificOutput"]["decision"]["behavior"] == "allow"
    assert decision(COMPOUND_CHECK.split(" && ")[1]) is None


def test_review_runs_checks_allowed(db, ws, boss, review_checks_config):
    add(db, ws, "r1", "review", profile="reviewer", parent=boss.id, review_sha=gates.head(ws))
    reviewer = db.get_agent("r1")
    command = "/opt/homebrew/bin/python3.13 -m compileall -q pkg"

    def decisions(command, cwd=ws.path):
        payload = codex_payload("Bash", {"command": command}, cwd)
        claude = agents._pre_tool_decision(db, reviewer, {
            **payload, "permission_mode": "dontAsk",
        })
        codex = agents.permission_request_decision(db, reviewer, payload, provider="codex")
        return (claude and claude["hookSpecificOutput"]["permissionDecision"],
                codex and codex["hookSpecificOutput"]["decision"]["behavior"])

    assert decisions(command) == ("allow", "allow")
    assert decisions("python -m py_compile new.py") == ("allow", "allow")
    venv = workspaces.dependency_venv(ws.repo_root, ws.path)
    assert decisions(f'"{venv}/bin/python" -m pytest -q') == ("allow", "allow")
    assert decisions(command + " && python -m pip list") == (None, None)
    assert decisions(command, cwd=ws.repo_root) == (None, None)

    (Path(ws.repo_root) / ".brindle" / "config.json").write_text(json.dumps({
        "checks": [REVIEW_CHECK, COMPOUND_CHECK], "review_runs_checks": False,
    }))
    assert decisions(command) == (None, None)


def test_review_runs_session_checks(db, ws, boss, review_checks_config, monkeypatch):
    # add_checks writes the live config even when the base has a committed copy.
    sh("git add -f .brindle/config.json && git commit -qm checks", Path(ws.repo_root))
    db.add_autopilot(boss.id)
    add(db, ws, "r1", "review", profile="reviewer", parent=boss.id, review_sha=gates.head(ws))
    reviewer = db.get_agent("r1")

    class Dialog:
        async def elicit(self, text, schema):
            return SimpleNamespace(action="accept", data=schema(add_checks=True))

    check = "python3 scripts/check_api.py"
    asyncio.run(mcp_server.add_checks([check], Dialog()))
    milestone = "python3 scripts/check_cli.py"
    autopilot.set_goal(db, boss.id, "Check the CLI", [("CLI", milestone, None)])

    def decisions(command):
        payload = codex_payload("Bash", {"command": command}, ws.path)
        claude = agents._pre_tool_decision(db, reviewer, {**payload, "permission_mode": "dontAsk"})
        codex = agents.permission_request_decision(db, reviewer, payload, provider="codex")
        return (claude and claude["hookSpecificOutput"]["permissionDecision"],
                codex and codex["hookSpecificOutput"]["decision"]["behavior"])

    assert decisions(check + " main cli") == ("allow", "allow")
    assert decisions(milestone + ' "CLI smoke"') == ("allow", "allow")
    unrelated = "python3 scripts/other.py"
    with monkeypatch.context() as reviewer_env:
        reviewer_env.setenv("BRINDLE_AGENT_ID", reviewer.id)
        mcp_server.set_goal("Another goal", [{"title": "Other", "check": unrelated}])
    assert decisions(unrelated + " main cli") == (None, None)
    assert decisions(check + ".other main cli") == (None, None)
    assert decisions(check + " main cli && " + unrelated) == (None, None)

    (Path(ws.repo_root) / ".brindle" / LOCAL_CONFIG_FILE).write_text(json.dumps({
        "review_runs_checks": False,
    }))
    assert decisions(check + " main cli") == (None, None)
    assert decisions(milestone) == (None, None)


@pytest.mark.parametrize("ws, enabled, tests_run, held", [
    (("new.py", "x = 1\n"), True, None, True),
    pytest.param(("new.py", "x = 1\n"), True, [REVIEW_CHECK], False,
                 marks=pytest.mark.variant("a reported test is saved with the first verdict")),
    pytest.param(("new.py", "x = 1\n"), False, None, False,
                 marks=pytest.mark.variant("an opted-out repo still records an untested approval immediately")),
    pytest.param(("README.md", "# Notes\n"), True, None, False,
                 marks=pytest.mark.variant("a documentation-only branch can be approved without tests")),
], indirect=["ws"])
def test_review_runs_checks_sends_untested_approval_back_once(
        db, ws, boss, review_checks_config, monkeypatch, enabled, tests_run, held):
    sha = gates.head(ws)
    add(db, ws, "r1", "review", profile="reviewer", parent=boss.id, review_sha=sha)
    if not enabled:
        (Path(ws.repo_root) / ".brindle" / "config.json").write_text(json.dumps({
            "checks": [REVIEW_CHECK], "review_runs_checks": False,
        }))
    monkeypatch.setenv("BRINDLE_AGENT_ID", "r1")
    monkeypatch.setattr(agents, "finish_review_later", lambda *a: None)

    mcp_server.submit_review(True, "Looks good", tests_run=tests_run)
    if held:
        assert db.latest_review(ws.id, sha) is None
        assert db.get_agent("r1").result is None
        mcp_server.submit_review(True, "The test runner is unavailable")

    verdict = db.latest_review(ws.id, sha)
    assert verdict.approved
    if tests_run:
        assert REVIEW_CHECK in verdict.summary
