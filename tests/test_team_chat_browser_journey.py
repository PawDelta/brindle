"""scripts/team_chat_browser_journey.py's rules over fake specs: a known finding's mark, the draft finding
an unmarked failure gets, and the coverage check of the mock-screen use cases. Nothing starts a browser."""

import contextlib
import importlib.util
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
from pathlib import Path
from unittest.mock import MagicMock

import pytest

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("team_chat_browser_journey",
                                              ROOT / "scripts/team_chat_browser_journey.py")
journey = importlib.util.module_from_spec(spec)
sys.modules["team_chat_browser_journey"] = journey
spec.loader.exec_module(journey)

SPEC_MD = """# Team chat

## 1. Use cases

| UC | Use case | Screen | Card | Journey |
|---|---|---|---|---|
| UC-01 | A message reaches the other daemon | none | f3 | J1 |
| UC-10 | Open a channel from the sidebar | `sidebar`, `channel` | c1 | J1 |
| UC-13 | A thread beside the channel | `thread` | c1 | J1 |
| UC-80 | A system notification | not drawn (the in-app side is `sidebar`) | c2 | J1 |
| UC-83 | The Inbox remembers its filter | not drawn (`inbox`) | c2 | Cheap |

## 2. Client reuse map
"""

# A step after a template literal with ${...} in it, and a title only in a comment, which is no step.
SPEC_A = """import { test } from "@playwright/test";
const row = (conv: string) => `button[data-conv="${conv}"]`;
// "UC-13 [thread] a reply in the thread panel" is for later
test("UC-10 [sidebar, channel] the member's sidebar opens the channel", async () => {});
const other = `the member's ${row("x")} again`;
"""

PLAN = {"journeys": {
    "a": {"spec": "app/e2e/real/a.real.ts", "ucs": ["UC-10", "UC-13"]},
    "b": {"spec": "app/e2e/real/b.real.ts", "ucs": ["UC-83"]},
}}

STEP = "UC-10 [sidebar, channel] the member's sidebar opens the channel"


@pytest.fixture
def repo(tmp_path, monkeypatch):
    """A checkout of fake specs, spec.md, journeys.json and findings, which the script reads in place of
    the real ones."""
    real = tmp_path / "app" / "e2e" / "real"
    real.mkdir(parents=True)
    (real / "a.real.ts").write_text(SPEC_A)
    (real / "b.real.ts").write_text('import { test } from "@playwright/test";\ntest.describe("b", () => {});\n')
    (real / "journeys.json").write_text(json.dumps(PLAN))
    spec_md = tmp_path / "spec.md"
    spec_md.write_text(SPEC_MD)
    findings = tmp_path / "findings"
    findings.mkdir()
    for name, value in {"ROOT": tmp_path, "APP": tmp_path / "app", "REAL": real, "SPEC": spec_md,
                        "FINDINGS": findings, "JOURNEYS": real / "journeys.json"}.items():
        monkeypatch.setattr(journey, name, value)
    return tmp_path


def step(title: str, status: str) -> dict:
    return {"title": title, "engine": "chromium", "status": status,
            "error": "Error: expect(locator).toHaveCount(1)\n  received 0" if status == "unexpected" else "",
            "trace": "app/e2e/out-real/chromium-a/trace.zip", "run": "/runs/team-chat-e2e-1",
            "logs": "==> server.log <==\nPOST /v1/orgs/o/chat/conversations 422"}


def finding(fid: str, state: str) -> str:
    return (f"## {fid}: the channel does not open\n\n- UC: UC-10\n- journey: a\n- browser: chromium\n"
            f"- step: {STEP}\n- repo: brindle\n- state: {state}\n\n### Expected\n\nThe channel opens.\n")


def judged(title: str, status: str, allow_known: bool) -> tuple[str, str, str]:
    [result] = journey.judge("chromium", journey.REAL / "a.real.ts", [step(title, status)], 1, allow_known, PLAN)
    return result


@pytest.mark.parametrize("state, status, allow_known, outcome", [
    (None, "unexpected", True, "FAIL"),        # a mark with no entry in the journey's findings
    ("open", "expected", True, "FAIL"),        # a stale mark: the step passes
    ("open", "unexpected", False, "FAIL"),     # a mark in a run without --allow-known-findings
])
def test_a_marked_step_is_known_only_when_it_fails_on_an_open_finding_and_marks_are_allowed(
        repo, state, status, allow_known, outcome):
    if state:
        (journey.FINDINGS / "a.md").write_text("# Findings: a\n\n" + finding("F-a-1", state))
    assert judged(f"{STEP} (F-a-1)", status, allow_known)[0] == outcome


def test_only_fully_accounted_known_failures_can_explain_a_runner_exit(repo, monkeypatch):
    spec = journey.REAL / "a.real.ts"
    (journey.FINDINGS / "a.md").write_text(finding("F-a-1", "open"))
    monkeypatch.setattr(journey.tc, "Run", MagicMock())
    monkeypatch.setattr(journey, "Driver", MagicMock())

    def run(cmd, *, env, **kwargs):
        test = {"projectName": "chromium", "status": status}
        suites = [{"specs": [{"title": title, "tests": [test]}]}]
        report = {"suites": suites, "errors": errors, "stats": stats}
        Path(env["PLAYWRIGHT_JSON_OUTPUT_NAME"]).write_text(json.dumps(report))
        return subprocess.CompletedProcess(cmd, code)

    monkeypatch.setattr(journey.subprocess, "run", run)

    def outcome():
        return journey.report(journey.journey("chromium", spec, False, True, PLAN))

    title, status, stats, errors = STEP, "expected", {"expected": 1}, []
    code = 1
    assert outcome() == 1
    code, errors = 0, [{"message": "global teardown failed"}]
    assert outcome() == 1
    title, status, stats = f"{STEP} (F-a-1)", "unexpected", {"unexpected": 1}
    code = 1
    assert outcome() == 1
    errors = []
    results = journey.journey("chromium", spec, False, True, PLAN)
    assert [row[0] for row in results] == ["KNOWN"]
    assert journey.report(results) == 0
    for code in (-9, 2):
        assert outcome() == 1
    code, stats = 1, {"unexpected": 2}
    assert outcome() == 1


def test_an_unmarked_failure_drafts_one_finding_once_and_the_draft_keeps_the_run_failing(repo, monkeypatch):
    # A check run (no --draft-findings) fails the step but writes nothing: a merge gate's checkout stays clean.
    outcome, _, detail = judged(STEP, "unexpected", True)
    assert outcome == "FAIL" and "--draft-findings" in detail
    assert journey.findings("a") == {}

    monkeypatch.setattr(journey, "DRAFTS", True)
    outcome, _, detail = judged(STEP, "unexpected", True)
    assert outcome == "FAIL" and "drafted F-a-1" in detail
    drafted = journey.findings("a")
    assert list(drafted) == ["F-a-1"]
    assert {k: drafted["F-a-1"][k] for k in ("state", "browser", "step")} == {
        "state": "draft", "browser": "chromium", "step": STEP}
    text = (journey.FINDINGS / "a.md").read_text()
    assert "app/e2e/out-real/chromium-a/trace.zip" in text and "chat/conversations 422" in text

    # The same failure again: no second draft.
    assert judged(STEP, "unexpected", True)[0] == "FAIL"
    assert list(journey.findings("a")) == ["F-a-1"]

    # The step passes now, but its draft is not triaged: the run still fails.
    assert judged(STEP, "expected", True)[0] == "PASS"
    assert [r[1] for r in journey.draft_rows({"a"})] == ["findings: F-a-1"]


def test_coverage_fails_for_each_mock_screen_use_case_with_no_step(repo):
    specs = journey.all_specs()
    assert journey.spec_steps(journey.REAL / "a.real.ts") == [STEP]
    rows = journey.coverage_rows(PLAN, specs)
    assert sorted(name for outcome, name, _ in rows if outcome == "FAIL") == ["coverage: UC-13", "coverage: UC-83"]

    # A mock-screen use case journeys.json leaves out fails too.
    partial = {"journeys": {"a": PLAN["journeys"]["a"]}}
    assert any("UC-83" in detail for outcome, name, detail in journey.coverage_rows(partial, specs)
               if name == "coverage: journeys.json")


def test_part_runs_only_that_part_of_a_split_journey_and_expects_only_its_steps(repo, tmp_path, monkeypatch):
    other = "UC-13 [thread] a reply in the thread panel"
    (journey.REAL / "a.real.ts").write_text(f'step(1, "{STEP}", async () => {{}});\nstep(2, "{other}", body);\n')
    journey.JOURNEYS.write_text(json.dumps({**PLAN, "parts": {"app/e2e/real/a.real.ts": ["1", "2"]}}))
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts" / "brindle_local_backend.py").write_text("")
    monkeypatch.setattr(journey.tc, "server_repo", lambda: tmp_path)
    ran: list[str] = []

    def fake_part(engine, spec, part, keep, script=None):
        ran.append(part)
        return [step(other, "expected")], 0, {}

    monkeypatch.setattr(journey, "_part", fake_part)
    assert journey.main(["--journey", "a", "--part", "2", "--browser", "chromium"]) == 0
    assert ran == ["2"]


@pytest.mark.skipif(sys.platform == "win32", reason="the stand-in's git remote helper is a shell script")
@pytest.mark.variant("Git's shell helper must fetch a newer local commit without allowing push or HTTPS fallback")
def test_a_journey_checkouts_github_origin_is_fetched_from_a_local_bare_repository(tmp_path, monkeypatch):
    """A session starts from origin/main as just fetched (UC-41's Accept). The checkout still names
    github.com, and nothing git does there goes to the network: anything that tried over HTTPS would reach
    the proxy set here."""
    import team_chat_scripted_owner as scripted
    from brindle import git, session_sync

    hits: list[tuple] = []
    proxy = socket.create_server(("127.0.0.1", 0))

    def refuse():
        with contextlib.suppress(OSError):
            while True:
                conn, peer = proxy.accept()
                hits.append(peer)
                conn.close()

    threading.Thread(target=refuse, daemon=True).start()
    owner = scripted.ScriptedOwner("owner", None, tmp_path, "permission", tmux="unused")
    for name, value in owner.env().items():
        monkeypatch.setenv(name, value)
    for name in ("https_proxy", "HTTPS_PROXY"):
        monkeypatch.setenv(name, f"http://127.0.0.1:{proxy.getsockname()[1]}")
    try:
        root = journey.checkout(tmp_path, "search", "github.com/acme/search")
        assert git.out(["remote", "get-url", "origin"], root) == "https://github.com/acme/search.git"
        session_sync.fresh_start(str(root))     # what Accept does: refused when origin can't be fetched
        bare = tmp_path / "origins/github.com/acme/search.git"
        newer = git.out(["-c", "user.name=O", "-c", "user.email=o@example.com", "commit-tree", "main^{tree}",
                         "-p", "main", "-m", "Newer"], bare)     # only a fetch can bring this to the checkout
        git.run(["update-ref", "refs/heads/main", newer], bare)
        start = session_sync.fresh_start(str(root))
        assert start == newer
        # Nothing is pushed to the stand-in, and a checkout without it is refused git's own HTTPS.
        assert git.run(["push", "origin", f"{start}:refs/heads/other"], root, check=False).returncode != 0
        bare_of = tmp_path / "unserved"
        bare_of.mkdir()
        git.run(["init", "-q"], bare_of)
        git.run(["remote", "add", "origin", "https://github.com/acme/search.git"], bare_of)
        assert not session_sync.fetch(str(bare_of), "main")
        assert hits == []
    finally:
        proxy.close()


@pytest.mark.skipif(sys.platform == "win32", reason="the stand-in's git remote helper is a shell script")
def test_plan_parts_push_reaches_the_other_builders_checkout(tmp_path, monkeypatch):
    import team_chat_scripted_owner as scripted
    from brindle import git, plan_parts

    owner = scripted.ScriptedOwner("owner", None, tmp_path, "plan-parts")
    for name, value in owner.env().items():
        monkeypatch.setenv(name, value)
    builder = journey.checkout(tmp_path, "builder", "github.com/acme/plan-parts")
    peer = journey.checkout(tmp_path, "peer", "github.com/acme/plan-parts")
    branch = plan_parts.branch_of("doc", "schema")
    commit = git.head(builder)
    assert git.remote_tip(peer, branch) is None
    git.push(builder, branch, commit, track=False, lease="")
    assert git.remote_tip(peer, branch) == commit


@pytest.mark.skipif(sys.platform == "win32", reason="the journeys don't run on Windows")
def test_a_stand_in_origin_whose_build_failed_is_built_again(tmp_path, monkeypatch):
    import team_chat_scripted_owner as scripted

    real = scripted._git

    def fail_the_commit(cwd, *args, **kwargs):
        if "commit-tree" in args:
            raise OSError("no space left")
        return real(cwd, *args, **kwargs)

    monkeypatch.setattr(scripted, "_git", fail_the_commit)
    with pytest.raises(OSError):
        journey.checkout(tmp_path, "first", "github.com/acme/search")
    monkeypatch.setattr(scripted, "_git", real)
    journey.checkout(tmp_path, "second", "github.com/acme/search")     # fetches the stand-in's main


@pytest.mark.slow("a real daemon launches the session in tmux, and each of its hooks is a brindle process")
@pytest.mark.skipif(sys.platform == "win32", reason="the stand-in's launchers are shell scripts; no tmux")
def test_the_scripted_owners_session_raises_a_local_hold_the_daemon_reports_and_takes_the_answer(monkeypatch, tmp_path):
    """The owner's daemon, its socket on, launches a session whose Claude Code is the scripted stand-in;
    its Bash call's PermissionRequest hook holds the request with the daemon, which reports it in its
    Inbox, and the person's answer there reaches the stand-in, which runs the command."""
    import team_chat_e2e as tc
    import team_chat_scripted_owner as scripted

    work = Path(tempfile.mkdtemp(prefix="tcj-"))     # short: the daemon's socket path must fit
    server = os.environ["BRINDLE_TMUX_SOCKET"]       # the test's own tmux server, reaped after it too
    monkeypatch.setenv("HOME", str(tmp_path))  # stand in for the person's home even if isolation regresses
    owner = scripted.ScriptedOwner("owner", None, work, "permission", tmux=server)
    try:
        owner.start()
        owner.ready()
        assert not (tmp_path / ".claude.json").exists()
        with scripted.app_on_stream(owner):
            agent = scripted.claude_session(owner, {"prompt": "Run the migration on staging"})["agent"]

            def held():
                return next((i["permission"] for i in owner.api("GET", "/inbox")
                             if i.get("kind") == "permission" and i.get("agent_id") == agent
                             and (i.get("permission") or {}).get("via") == "hook"), None)

            hold = tc.look("the stand-in's Bash call held for the app", held)
            assert (hold["tool"], hold["target"]) == ("Bash", "echo migrated staging")
            owner.api("POST", f"/inbox/{agent}/permission",
                      {"request": hold["request_id"], "digest": hold["digest"], "choice": "allow_once"})
            window = owner.api("GET", f"/agents/{agent}")["window"]
            tc.look("the allowed command's output in the pane", lambda: "⎿ migrated staging" in subprocess.run(
                ["tmux", "-L", server, "capture-pane", "-p", "-t", window], capture_output=True, text=True).stdout)
    finally:
        owner.stop()
        shutil.rmtree(work, ignore_errors=True)
