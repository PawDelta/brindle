"""The journey's server launcher wraps the server's rate limiter: a call the server makes with its own
keyword arguments (Team chat's ``limits=``) must reach the real limiter, not raise TypeError."""
import sys
import types

import pytest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import team_chat_e2e  # noqa: E402


def test_real_server_gate_rejects_a_supplementary_pass_without_a_journey(monkeypatch):
    e2e = team_chat_e2e
    monkeypatch.setattr(e2e, "USE_CASE_IDS", ("UC-01", "UC-06"))
    monkeypatch.setattr(e2e, "ELSEWHERE", {"UC-06": ["cache_test"]})
    monkeypatch.setattr(e2e, "run_elsewhere", lambda entries: {"cache_test": ("PASS", "")})
    journey = [("PASS", "delivery (UC-01)", "")]
    monkeypatch.setattr(e2e, "run_sections", lambda cards, keep: journey)
    monkeypatch.setattr(e2e, "run_real_browser", lambda keep: [], raising=False)
    monkeypatch.setattr(e2e, "journey_steps", lambda: [name for _, name, _ in journey])

    assert e2e.report(e2e.run_all()) == 1
    assert e2e.uncovered() == ["UC-06"]
    journey.append(("PASS", "session cache (UC-06)", ""))
    assert e2e.uncovered() == []
    assert e2e.report(e2e.run_all()) == 0


def test_real_server_plan_requires_a_pass_from_the_assigned_spec(monkeypatch):
    import team_chat_browser_journey as browser

    e2e = team_chat_e2e
    assert e2e.uncovered() == []
    plan = {"journeys": {"screen": {"spec": "screen.real.ts", "ucs": ["UC-13", "UC-14"]}}}
    rows = [("PASS", "chromium: UC-13 [thread] open a reply", "")]
    monkeypatch.setattr(browser, "load_plan", lambda: plan)
    monkeypatch.setattr(browser, "journey", lambda *args: rows)
    assert e2e.report(e2e.run_real_browser(False)) == 1
    rows.append(("PASS", "chromium: UC-14 [inbox] follow the thread", ""))
    assert e2e.report(e2e.run_real_browser(False)) == 0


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
