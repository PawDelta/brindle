"""The journey's server launcher wraps the server's rate limiter: a call the server makes with its own
keyword arguments (Team chat's ``limits=``) must reach the real limiter, not raise TypeError."""
import sys
import types

import pytest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import team_chat_e2e  # noqa: E402


def test_real_server_gate_rejects_a_supplementary_pass_without_a_journey(monkeypatch, tmp_path):
    # The journey tests load another copy during collection. Patch the one the gate imports at run time.
    import team_chat_browser_journey as browser

    e2e = team_chat_e2e
    monkeypatch.setattr(e2e, "USE_CASE_IDS", ("UC-06", "UC-13", "UC-14", "UC-50", "UC-83"))
    monkeypatch.setattr(e2e, "ELSEWHERE", {"UC-06": ["cache"], "UC-50": ["take"], "UC-83": ["filter"]})
    supplementary = {name: ("PASS", "") for name in ("cache", "take", "filter")}
    monkeypatch.setattr(e2e, "run_elsewhere", lambda entries: supplementary)
    # A passing daemon check cannot stand in for the assigned screen checkpoint.
    journey = [("PASS", "thread metadata (UC-14)", "")]
    monkeypatch.setattr(e2e, "run_sections", lambda cards, keep: journey)
    monkeypatch.setattr(e2e, "journey_steps", lambda: [name for _, name, _ in journey])

    spec = tmp_path / "screen.real.ts"
    title = "UC-13 [thread] open a reply"
    spec.write_text(f'test("{title}", async () => {{}})')
    plan = {"journeys": {"screen": {"spec": str(spec), "ucs": ["UC-13", "UC-14", "UC-50", "UC-83"]}}}
    monkeypatch.setattr(browser, "load_plan", lambda: plan)
    rows = [("PASS", f"chromium: {title}", "")]
    monkeypatch.setattr(browser, "journey", lambda *args: rows)

    # Removing checkpoints from both the spec and its results leaves the component tests green.
    assert e2e.uncovered() == ["UC-06", "UC-14", "UC-50", "UC-83"]
    second = "UC-14 [inbox] follow the thread"
    spec.write_text(f'test("{title}", async () => {{}})\ntest("{second}", async () => {{}})')
    journey.append(("SKIP", "session cache (UC-06)", ""))
    assert e2e.missing_passes(journey + rows, supplementary) == ["UC-06", "UC-50", "UC-83"]
    journey[-1] = ("PASS", "session cache (UC-06)", "")
    rows.append(("PASS", f"chromium: {second}", ""))
    assert e2e.report(e2e.run_all()) == 1
    assert sum(outcome == "FAIL" for outcome, _, _ in e2e.run_real_browser(False)) == 2
    thread = rows.pop()
    screens = ["UC-50 [library] take a plan", "UC-83 [inbox] remember the filter"]
    rows.extend(("PASS", f"chromium: {name}", "") for name in screens)
    spec.write_text("\n".join(f'test("{name}", async () => {{}})' for name in [title, second, *screens]))
    assert e2e.uncovered() == []
    assert e2e.report(e2e.run_all()) == 1
    rows.append(thread)
    assert e2e.report(e2e.run_all()) == 0
    journey.pop()
    assert e2e.report(e2e.run_all()) == 1
    journey.append(("PASS", "session cache (UC-06)", ""))
    del supplementary["take"]
    supplementary["filter"] = ("SKIP", "")
    assert e2e.missing_passes(journey + rows, supplementary) == ["UC-50", "UC-83"]
    supplementary["filter"] = ("PASS", "")
    assert e2e.report(e2e.run_all()) == 1


@pytest.mark.variant("SERVER_LAUNCHER is a string the server's interpreter executes, so coverage can't see its lines; "
                     "this test is the only one that runs the per-caller wrapper, and it failed on the limits= TypeError")
def test_the_per_caller_limiter_passes_the_servers_keyword_arguments_on(monkeypatch):
    seen = []

    def _limit(rt, name, key, limiter=None, limits=None):
        seen.append((name, key, limits))

    routes = types.SimpleNamespace(LIMITS={"bearer_ip": (120, 60)}, _limit=_limit)
    chat = types.SimpleNamespace(LIMITS={"chat_send": (30, 60)})
    pro_api = types.ModuleType("backend.pro_api")
    pro_api.routes, pro_api.chat = routes, chat
    backend = types.ModuleType("backend")
    backend.pro_api = pro_api
    uvicorn = types.ModuleType("uvicorn")
    uvicorn.run = lambda app, **kw: None
    for name, mod in {"backend": backend, "backend.pro_api": pro_api, "backend.pro_api.routes": routes,
                      "backend.pro_api.chat": chat, "uvicorn": uvicorn}.items():
        monkeypatch.setitem(sys.modules, name, mod)
    monkeypatch.setenv("BRINDLE_E2E_RATE_LIMIT_SCALE", "5")
    monkeypatch.setattr(sys, "argv", ["launcher", "-"])
    space: dict = {}
    exec(team_chat_e2e.SERVER_LAUNCHER.split("sys.argv = sys.argv[1:]")[0], space)

    space["uvicorn"].run(object())
    routes._limit(None, "chat_send", "k", limits={"chat_send": (1, 60)})

    assert seen == [("chat_send", "k", {"chat_send": (1, 60)})]
    assert chat.LIMITS["chat_send"] == (150, 60)


def test_supplementary_runner_rejects_passing_rows_after_failure(monkeypatch):
    import json

    node = "tests/test_chat.py::test_send"
    unit = "app/chat.test.ts::send"
    cases = "app/chat.test.ts::answer (%s)"
    journey = f"{team_chat_e2e.BROWSER}::send"
    suite = {"name": "chat.test.ts", "status": "passed",
             "assertionResults": [{"title": "send", "status": "passed"},
                                  {"title": "answer (accept)", "status": "passed"},
                                  {"title": "answer (reject)", "status": "passed"}]}
    vitest = {"success": True, "testResults": [suite]}
    spec = {"title": "send", "tests": [{"projectName": "chromium", "status": "expected"}]}
    browser = {"stats": {"expected": 1}, "suites": [{"specs": [spec]}]}

    def run(args, *, env, **kwargs):
        if "vitest" in args:
            Path(args[-1].split("=", 1)[1]).write_text(json.dumps(vitest))
        elif "playwright" in args:
            Path(env["PLAYWRIGHT_JSON_OUTPUT_NAME"]).write_text(json.dumps(browser))
        return types.SimpleNamespace(returncode=code, stdout=f"PASSED {node}\n")

    monkeypatch.setattr(team_chat_e2e.subprocess, "run", run)

    def statuses():
        entries = [node, unit, cases, journey]
        results = team_chat_e2e.run_elsewhere(entries)
        return [results[entry][0] for entry in entries]

    code = 0
    assert statuses() == ["PASS", "PASS", "PASS", "PASS"]
    code = 1
    assert statuses() == ["FAIL", "FAIL", "FAIL", "FAIL"]
    code = 0
    suite["status"] = "failed"
    browser["errors"] = [{"message": "teardown failed"}]
    assert statuses() == ["PASS", "FAIL", "FAIL", "FAIL"]
