import json
import time

import pytest

from brindle import (agents, autopilot, budget, cascade, keystore, learning, model_catalog, plans, provider_health,
                     quota, subscription_usage, workspaces)
from brindle.config import load_repo_config
from brindle.daemon.routes_actions import put_session_token_saving, session_token_saving
from brindle.db import Agent
from brindle.service import sessions
from brindle.service.errors import ServiceError
from brindle.service.routing import RoutingPolicy, RoutingPreview

NORMAL = "dev.claude-sonnet"
SAVING = "dev.gpt"
REAL_FORECAST = quota.forecast


@pytest.fixture
def routing(db, repo, monkeypatch):
    now = [1_800_000_000.0]
    reset = [now[0] + 3600]
    shortfall = [True]
    used = {"claude": 97, "codex": 35}
    monkeypatch.setattr(time, "time", lambda: now[0])
    monkeypatch.setattr(agents, "model_problem", lambda *args, **kwargs: None)
    monkeypatch.setattr(provider_health, "check", lambda *args, **kwargs: provider_health.Health("ok"))
    monkeypatch.setattr("brindle.local_setup.memory_problem", lambda profile: None)
    monkeypatch.setattr(learning, "plugin", lambda *args: None)
    monkeypatch.setattr(cascade, "table", lambda: None)

    def forecast(reading, *, model=None, now=None):
        low = reading.provider == "claude" and shortfall[0]
        state = "shortfall" if low else "on_track"
        window = quota.WindowForecast("plan", used["claude"] if low else 35, now, reset[0], 110 if low else 55,
                                      now + 1200 if low else None, 10, True, None)
        return quota.Forecast(reading.provider, model, state, [window], window.scope, reset[0])

    monkeypatch.setattr(quota, "get", lambda provider, **kwargs: quota.Quota(
        provider, [quota.Window(used[provider], reset[0])] if provider in used else []))
    monkeypatch.setattr(quota, "_non_subscription_route", lambda *args, **kwargs: False)
    monkeypatch.setattr(quota, "forecast", forecast)
    if not hasattr(quota, "forecast_order"):
        # The quota worker supplies and tests the preference independently.
        def forecast_order(order, forecasts, costs):
            return [SAVING, NORMAL] if forecasts[NORMAL].state == "shortfall" and SAVING in order else order

        monkeypatch.setattr(quota, "forecast_order", forecast_order, raising=False)
    (repo / ".brindle").mkdir(exist_ok=True)
    (repo / ".brindle" / "config.json").write_text(json.dumps({
        "default_agent": NORMAL, "routing": {"heavy": [NORMAL, SAVING]},
    }))
    ws = workspaces.adopt_root(db, str(repo))
    for root_id in ("first", "second"):
        db.add_agent(Agent(root_id, ws.id, "supervisor", "claude", None,
                           "interactive", "idle", "", None, now[0]))
    db.add_agent(Agent("worker", ws.id, NORMAL, "claude", "first",
                       "assign", "processing", "", None, now[0]))

    def pick(caller_id="first", weight="heavy"):
        return autopilot.choose_profile(db, caller_id, ws.repo_root, task="Implement a feature", weight=weight)[0]

    pick.used = used
    return pick, now, reset, shortfall


@pytest.mark.parametrize("weight", [pytest.param("heavy", marks=pytest.mark.variant(
    "a sized task takes the weight route")), pytest.param(None, marks=pytest.mark.variant(
    "an unsized task takes the default agent's path to the same reorder"))])
def test_a_forecast_alone_keeps_new_work_on_its_provider(routing, weight):
    pick, _, _, _ = routing
    pick.used["claude"] = 96
    assert pick(weight=weight) == NORMAL
    pick.used["claude"] = 97
    assert pick(weight=weight) == SAVING


@pytest.mark.parametrize("weight", [pytest.param("heavy", marks=pytest.mark.variant(
    "manual saving moves a sized task with no shortfall")), pytest.param(None, marks=pytest.mark.variant(
    "manual saving moves an unsized task's default with no shortfall"))])
def test_manual_dispatch(db, repo, routing, weight):
    pick, _, _, shortfall = routing
    shortfall[0] = False
    pick.used["claude"] = 40

    def manual(on):
        put_session_token_saving(db, {"root": "first"}, {"manual": on})

    def preview():
        cfg = load_repo_config(str(repo))
        row = RoutingPreview(db, cfg, RoutingPolicy.load(str(repo)), None).picks(saving=cfg.make_it_last)[0]["heavy"]
        return row.pick, row.source

    assert pick("second", weight) == NORMAL
    manual(True)
    assert pick("second", weight) == SAVING
    assert preview() == (SAVING, "saving")

    config = repo / ".brindle" / "config.json"
    settings = json.loads(config.read_text())
    for kept in ({"routing_rules": {"heavy": {"always": NORMAL}, "medium": {"always": NORMAL}}},
                 {"exclude_providers": ["codex", "antigravity", "opencode", "native"]}):
        config.write_text(json.dumps({**settings, **kept}))
        assert pick("second", weight) == NORMAL, kept

    config.write_text(json.dumps(settings))
    manual(False)
    assert pick("second", weight) == NORMAL


@pytest.mark.parametrize("manual", [True, False])
@pytest.mark.variant("both manual and automatic saving must keep the unsized default agent's instructions")
def test_saving_keeps_the_default_agent(db, repo, routing, manual):
    pick, _, _, shortfall = routing
    if manual:
        shortfall[0], pick.used["claude"] = False, 40
    config = repo / ".brindle" / "config.json"
    config.write_text(json.dumps({**json.loads(config.read_text()), "default_agent": "developer"}))
    put_session_token_saving(db, {"root": "first"}, {"manual": manual})
    decision: dict = {}
    name, _ = autopilot.choose_profile(db, "first", str(repo), task="Implement a feature", decision=decision)
    assert (name, decision["agent"]) == (SAVING, "developer")


@pytest.mark.variant("a learned profile with its own model cannot transfer its instructions to another model")
def test_saving_keeps_a_learned_pinned_profile(db, repo, routing, monkeypatch):
    library = repo / ".brindle" / "agents"
    library.mkdir()
    (library / "house.md").write_text("---\nname: house\nextends: developer\nmodel: sonnet\n---\nHouse rules.")
    monkeypatch.setattr(learning, "choose", lambda *a, **kw: "house")
    db.set_manual_token_saving(True)
    name, _ = autopilot.choose_profile(db, "first", str(repo), task="Implement a feature")
    assert name == "house"


@pytest.mark.parametrize("default,requested,milestone,expected", [
    pytest.param(NORMAL, "qa", None, (SAVING, "qa"), id="named-role", marks=pytest.mark.variant(
        "a role named without a size chose no model, so it saves and keeps its instructions")),
    pytest.param(NORMAL, None, "qa", (SAVING, "qa"), id="milestone-role", marks=pytest.mark.variant(
        "a milestone's role chose no model either")),
    pytest.param("house-dev", None, None, ("house-dev", None), id="pinned-default", marks=pytest.mark.variant(
        "a custom default with its own model would lose its prompt on another model")),
    pytest.param("developer", NORMAL, None, (NORMAL, None), id="named-model", marks=pytest.mark.variant(
        "a model named without a size is an explicit choice")),
])
def test_manual_saving_moves_unsized_roles_but_not_chosen_models(db, repo, routing, default, requested, milestone, expected):
    pick, _, _, shortfall = routing
    config = repo / ".brindle" / "config.json"
    config.write_text(json.dumps({**json.loads(config.read_text()), "default_agent": default}))
    (config.parent / "agents").mkdir()
    (config.parent / "agents" / "house-dev.md").write_text(
        "---\nname: house-dev\nextends: developer\nmodel: sonnet\n---\nFollow the house rules.\n")
    if milestone:
        autopilot.set_goal(db, "first", "Goal", [("A", "true", None, milestone)])

    shortfall[0] = False
    pick.used["claude"] = 40

    def chosen():
        decision: dict = {}
        name, _ = autopilot.choose_profile(db, "first", str(repo), requested, task="Implement a feature",
                                           decision=decision)
        return name, decision["agent"]

    if default == "house-dev":
        shortfall[0], pick.used["claude"] = True, 97
        assert chosen() == expected
        shortfall[0], pick.used["claude"] = False, 40
    assert chosen() == (requested or milestone or default, None)
    db.set_manual_token_saving(True)
    assert chosen() == expected


@pytest.mark.variant("turning saving off then on must change new picks without rewriting existing agents")
def test_switch_changes_new_assignments(db, routing):
    pick, now, _, _ = routing
    assert pick() == SAVING
    forecast = quota.forecast(quota.Quota("claude"), now=now[0])
    assert autopilot.set_session_token_saving(db, "worker", False, [forecast]) is False
    assert pick() == NORMAL
    assert autopilot.set_session_token_saving(db, "worker", True) is True
    assert pick() == SAVING
    assert db.get_agent("worker").profile == NORMAL


@pytest.mark.variant("the switch is re-read on every usage reading, so it must not read keys or run a CLI")
def test_reading_the_switch_reads_no_key_and_asks_no_cli(db, repo, monkeypatch):
    monkeypatch.setattr(subscription_usage, "identity", lambda: "test-subscription")
    quota.record("claude", [quota.Window(40, time.time() + 3600, 300, name="Sonnet")])
    ws = workspaces.adopt_root(db, str(repo))
    db.add_agent(Agent("first", ws.id, "supervisor", "claude", None, "interactive", "idle", "", None, time.time()))
    asked = []
    monkeypatch.setattr(model_catalog, "newer_versions", lambda model: [model + "-99"])
    monkeypatch.setattr(keystore, "get_key", asked.append)
    monkeypatch.setattr(agents._model_checker, "first_listed", lambda profile, *a, **kw: asked.append(profile.name))
    session_token_saving(db, {"root": "first"}, {})
    assert asked == []


@pytest.mark.variant("an unsized task with a usable default must still respect the session switch")
def test_switch_applies_without_an_explicit_task_size(db, routing):
    pick, _, reset, _ = routing
    assert pick(weight=None) == SAVING
    db.set_session_token_saving("first", [("claude", "plan", reset[0])])
    assert pick(weight=None) == NORMAL


@pytest.mark.variant("An unsized task's fallback must apply the per-task budget before token saving picks")
def test_unsized_fallback_checks_budget_before_saving_tokens(repo, routing, monkeypatch):
    pick, _, _, _ = routing
    config = repo / ".brindle" / "config.json"
    settings = json.loads(config.read_text())
    settings["default_agent"] = "dev.claude-fable"
    settings["routing"]["advanced"] = [NORMAL, SAVING]
    config.write_text(json.dumps(settings))
    assert pick(weight=None) == SAVING

    settings["budget"] = {"task_usd": 1}
    config.write_text(json.dumps(settings))
    monkeypatch.setattr(budget, "entitled", lambda: True)
    monkeypatch.setattr(budget, "estimate", lambda db, repo_root, profile, weight, extra=None:
                        0.5 if profile == NORMAL else 2)
    assert pick(weight=None) == NORMAL


@pytest.mark.parametrize("settings", [
    pytest.param({"make_it_last": False}, id="forecast-disabled",
                 marks=pytest.mark.variant("the repo rollback setting disables saving even without a session override")),
    pytest.param({"routing_locked": {"heavy": True}}, id="explicit-preference",
                 marks=pytest.mark.variant("forecast saving must preserve a runnable explicit routing preference")),
])
def test_automatic_saving_respects_routing_settings(repo, routing, settings):
    pick, _, _, _ = routing
    config = repo / ".brindle" / "config.json"
    config.write_text(json.dumps({**json.loads(config.read_text()), **settings}))
    assert pick() == NORMAL


@pytest.mark.variant("the session switch must persist across pause, continue and a forecast refresh")
def test_switch_survives_pause_continue_and_forecast_refresh(db, routing, monkeypatch):
    pick, now, reset, shortfall = routing
    original_reset = reset[0]
    db.set_session_token_saving("first", [("claude", "plan", original_reset)])
    agents.record_pauses(db, ["first"])
    assert db.get_agent("first").status == "paused"
    shortfall[0] = False
    reset[0] += 3600
    assert pick("second") == NORMAL  # The other session consumes the refreshed forecast.
    assert db.session_token_saving("first") is False
    monkeypatch.setattr(agents, "is_alive", lambda *args: False)
    monkeypatch.setattr(sessions, "pause_transferred", lambda *args: [])
    monkeypatch.setattr(sessions, "pull_main", lambda *args: [])

    def resume(db, root_id, **kwargs):
        db.set_status(root_id, "starting")
        return [db.get_agent(root_id)]

    monkeypatch.setattr(agents, "resume", resume)
    ws = db.get_workspace(db.get_agent("first").workspace_id)
    continued = sessions.continue_(db, ws, "first")
    assert continued.root.id == "first" and continued.state == "resumed"
    shortfall[0] = True
    assert pick("second") == SAVING
    assert pick() == NORMAL
    now[0] = original_reset
    assert pick() == SAVING


def test_new_cycle_expires_off_choice(db, routing):
    pick, now, reset, _ = routing
    original_reset = reset[0]
    db.set_session_token_saving("first", [("claude", "weekly", original_reset + 3600),
                                         ("claude", "five hour", original_reset)])
    db.set_session_token_saving("first", [("claude", "five hour", original_reset + 60)])
    assert pick() == NORMAL
    reset[0] += 7200
    now[0] = original_reset + 60  # a replaced choice would end here
    assert pick() == NORMAL
    now[0] = original_reset + 3600
    assert pick() == SAVING


@pytest.mark.parametrize("five_hour,week,back_at_five_hour_reset", [
    pytest.param(40, 98, False, id="only-the-week-at-its-limit", marks=pytest.mark.variant(
        "a window below the limit resetting first must not end the choice")),
    pytest.param(98, 98, False, id="both-at-their-limits", marks=pytest.mark.variant(
        "the earlier of two limits resetting must not end the choice while the later one still holds")),
    pytest.param(98, 80, True, id="only-the-five-hour-at-its-limit", marks=pytest.mark.variant(
        "a window below the limit resetting last must not prolong the choice")),
])
def test_off_choice_lasts_until_the_limit_that_turned_saving_on_resets(db, routing, monkeypatch, five_hour, week,
                                                                       back_at_five_hour_reset):
    _, now, _, _ = routing
    five_reset, week_reset = now[0] + 4 * 3600, now[0] + 3 * 86400
    monkeypatch.setattr(quota, "forecast", REAL_FORECAST)  # both windows are forecast to run short
    monkeypatch.setattr(quota, "get", lambda provider, **kwargs: quota.Quota(provider, [
        quota.Window(five_hour, five_reset, 300), quota.Window(week, week_reset, 10080),
    ], updated_at=now[0]) if provider == "claude" else None)
    assert put_session_token_saving(db, {"root": "first"}, {"enabled": False})["enabled"] is False
    now[0] = five_reset
    assert db.session_token_saving("first") is back_at_five_hour_reset
    now[0] = week_reset
    assert db.session_token_saving("first") is True


@pytest.mark.variant("manual saving is one switch for every session, apart from each session's own choice")
def test_manual_saving_is_global_and_leaves_session_choices(db, routing):
    _, now, reset, _ = routing

    def put(root, **body):
        return put_session_token_saving(db, {"root": root}, body)

    def get(root):
        return session_token_saving(db, {"root": root}, {})

    put("first", enabled=False)
    assert get("second")["manual"] is False
    on = put("first", manual=True)
    assert (on["manual"], on["enabled"]) == (True, False)
    assert (get("second")["manual"], get("second")["enabled"]) == (True, True)
    plans.close_with_session(db, "first", dismissed_at=now[0])
    db.update_agent("first", dismissed_at=None)
    put("second", enabled=False)
    put("second", enabled=True)
    assert db.manual_token_saving() is True
    with pytest.raises(ServiceError):
        put("second", enabled=False, manual=False)
    assert db.manual_token_saving() is True
    assert put("second", manual=False)["manual"] is False
    assert get("first")["manual"] is False


@pytest.mark.variant("an override set for one root must apply to its worker without spilling to another root")
def test_choice_is_local_to_the_callers_session(db, routing):
    pick, _, reset, _ = routing
    db.set_session_token_saving("first", [("claude", "plan", reset[0])])
    assert pick("worker") == NORMAL
    assert pick("second") == SAVING


@pytest.mark.variant("dismissing and reopening the same session identity must clear an otherwise active override")
def test_closing_a_session_clears_its_choice(db, routing):
    pick, now, reset, _ = routing
    db.set_session_token_saving("first", [("claude", "plan", reset[0])])
    plans.close_with_session(db, "first", dismissed_at=now[0])
    db.update_agent("first", dismissed_at=None)
    assert pick() == SAVING
