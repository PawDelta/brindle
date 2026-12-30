import time

import pytest
from starlette.testclient import TestClient

from brindle import agents, config, doctor, keystore, model_catalog, providers, quota
from brindle.daemon.app import build_app
from brindle.db import Agent, Workspace
from brindle.model_availability import Availability
from brindle.service.routing import RoutingPolicy


@pytest.fixture
def routing_client(brindle_home, monkeypatch):
    monkeypatch.setattr(doctor, "signin_providers", lambda: ["claude"])
    monkeypatch.setattr(providers, "unusable", lambda provider, env=None: None if provider == "claude" else "missing")
    monkeypatch.setattr(providers, "signed_out", lambda provider, env=None: None)
    monkeypatch.setattr(quota, "headroom", lambda *args: 0)
    monkeypatch.setattr(agents._model_checker, "check", lambda *args, **kw: Availability("unverified", ""))
    token = "t" * 43
    return TestClient(build_app(token), headers={"Authorization": f"Bearer {token}"})


@pytest.mark.variant("replacing an existing override reports the new pick as a rule and Undo restores the old override")
def test_rule_update_and_undo(routing_client, tmp_path):
    repo = str(tmp_path)
    path = "/v1/routing/rules/medium"
    initial = {"always": "dev.claude-opus"}
    saved = routing_client.put(path, json={"repo": repo, "rule": initial})
    assert saved.status_code == 200, saved.text
    changed = routing_client.put(path, json={"repo": repo, "rule": {"always": "dev.claude-haiku"}})
    assert changed.status_code == 200, changed.text
    medium = routing_client.get("/v1/routing", params={"repo": repo}).json()["sizes"]["medium"]
    assert (medium["pick"], medium["source"]) == ("dev.claude-haiku", "rule")
    undo = routing_client.put(path, json={"repo": repo, "rule": changed.json()["previous"]})
    assert undo.status_code == 200, undo.text
    restored = routing_client.get("/v1/routing", params={"repo": repo}).json()["sizes"]["medium"]
    assert (restored["pick"], restored["rule"]) == ("dev.claude-opus", initial)


@pytest.mark.parametrize("before", [
    pytest.param({"routing_rules": False}, id="off", marks=pytest.mark.variant("Undo must not leave the rules on")),
    pytest.param({}, id="unset", marks=pytest.mark.variant("an empty setting overrides a wider scope's, a missing one doesn't")),
])
def test_undo_of_the_first_rule_restores_the_setting(routing_client, tmp_path, before):
    older = {"routing": {"light": ["dev.claude-haiku"]}, "routing_locked": {"light": True}}
    for key, value in {**older, **before}.items():
        config.set_user(key, value)

    def put(size, rule, **more):
        response = routing_client.put(f"/v1/routing/rules/{size}",
                                      json={"repo": str(tmp_path), "scope": "user", "rule": rule, **more})
        assert response.status_code == 200, response.text
        return response.json()

    rule = {"avoid": ["dev.gemini"]}
    saved = put("heavy", rule)
    assert config.load_repo_config(tmp_path).routing_rules["heavy"] == rule   # saved while off: it applies
    put("heavy", saved["previous"], base=rule, restore=saved.get("was"))
    assert {k: v for k, v in config.user_settings().items() if k == "routing_rules"} == before
    # A rule saved since stays in effect.
    saved = put("heavy", rule)
    put("medium", rule)
    put("heavy", saved["previous"], base=rule, restore=saved.get("was"))
    assert config.user_settings()["routing_rules"] == {"medium": rule}


@pytest.mark.parametrize("stale", [
    pytest.param(None, id="undo", marks=pytest.mark.variant("a stale Undo must not remove a newer rule")),
    pytest.param({"always": "dev.claude-sonnet"}, id="save",
                 marks=pytest.mark.variant("a stale save must not replace a newer rule")),
])
def test_rule_write_against_an_older_rule_is_refused(routing_client, tmp_path, stale):
    def put(rule, base):
        return routing_client.put("/v1/routing/rules/medium",
                                  json={"repo": str(tmp_path), "scope": "user", "rule": rule, "base": base})

    first, newer = {"always": "dev.claude-opus"}, {"always": "dev.claude-haiku"}
    assert put(first, {}).status_code == 200
    assert put(newer, first).status_code == 200
    refused = put(stale, first)
    assert refused.status_code == 409, refused.text
    assert config.load_repo_config(tmp_path, user_only=True).routing_rules["medium"] == newer


def test_undo_restores_a_rule_whose_model_is_gone(routing_client, tmp_path):
    def put(rule, base, **more):
        return routing_client.put("/v1/routing/rules/medium",
                                  json={"repo": str(tmp_path), "scope": "user", "rule": rule, "base": base, **more})

    gone = {"always": "removed-model", "if_busy": "dev.claude-opus"}
    config.set_user("routing_rules", {"medium": gone})
    assert put({}, gone).json()["previous"] == gone
    assert put(gone, {}).status_code == 400     # a new choice still needs a model that can run
    undone = put(gone, {}, undo=True)
    assert undone.status_code == 200, undone.text
    assert config.user_settings()["routing_rules"] == {"medium": gone}


def test_undo_never_restores_a_model_the_org_refuses(routing_client, tmp_path, monkeypatch):
    monkeypatch.setattr(RoutingPolicy, "refusal", lambda self, profile, **_: "not allowed here")
    refused = routing_client.put("/v1/routing/rules/medium", json={
        "repo": str(tmp_path), "scope": "user", "rule": {"always": "dev.claude-opus"}, "base": {}, "undo": True})
    assert refused.status_code == 400, refused.text
    assert "routing_rules" not in config.user_settings()


OPUS = {"model": "dev.claude-opus", "fallbacks": []}


@pytest.mark.parametrize("settings,change,base", [
    pytest.param({"agent_models": {"qa": {"medium": ["dev.claude-haiku"]}}},
                 {"agents": {"qa": {"models": {"medium": None}}}}, {"qa": {"medium": OPUS}}, id="clear",
                 marks=pytest.mark.variant("a stale clear must not remove a newer pin")),
    pytest.param({"agent_models": {"qa": {"medium": ["dev.claude-haiku"]}}},
                 {"agents": {"qa": {"models": {"medium": OPUS}}}}, {"qa": {"medium": None}}, id="undo",
                 marks=pytest.mark.variant("nothing was pinned when the pin was cleared, so any pin now is newer")),
    pytest.param({"review_profile": "review.claude-opus"},
                 {"agents": {"reviewer": {"models": {"reviewer": None}}}},
                 {"reviewer": {"reviewer": {"model": "review.gpt-luna"}}}, id="older-reviewer-setting",
                 marks=pytest.mark.variant("review_profile is kept outside agent_models")),
    pytest.param({"agent_models": {"reviewer": {"medium": ["review.claude-opus"]}}},
                 {"agents": {"reviewer": {"models": {"reviewer": None}}}},
                 {"reviewer": {"medium": {"model": "review.claude-opus", "fallbacks": []},
                               "reviewer": {"model": "review.gpt-luna"}}}, id="reviewer-pinned-while-loading",
                 marks=pytest.mark.variant("the older pin the caller saw is gone, and a newer saved order took its place")),
    pytest.param({"supervisor_profile": "dev.claude-haiku"},
                 {"kinds": {"supervisor": {"model": "dev.claude-opus"}}},
                 {"supervisor": {"supervisor": None}}, id="older-supervisor-setting",
                 marks=pytest.mark.variant("supervisor_profile is written through kinds")),
])
def test_pin_write_against_an_older_pin_is_refused(routing_client, tmp_path, settings, change, base):
    for key, value in settings.items():
        config.set_user(key, value)
    before = config.user_settings()
    refused = routing_client.put("/v1/routing", json={"repo": str(tmp_path), "scope": "user", **change, "base": base})
    assert refused.status_code == 409, refused.text
    assert config.user_settings() == before


@pytest.mark.parametrize("settings,seen", [
    pytest.param({"agent_models": {"reviewer": {"medium": ["review.claude-opus", "review.claude-opus"]}}},
                 {"medium": {"model": "review.claude-opus", "fallbacks": ["review.claude-opus"]}}, id="named-twice",
                 marks=pytest.mark.variant("a renamed model can leave one order naming the same model twice")),
    pytest.param({"review_profile": "review.claude-opus", "agent_models": {"reviewer": {"medium": []}}},
                 {"medium": None, "reviewer": {"model": "review.claude-opus"}}, id="empty-order",
                 marks=pytest.mark.variant("an empty saved order pins nothing, as the page shows it")),
])
def test_a_hand_edited_pin_can_be_cleared(routing_client, tmp_path, settings, seen):
    for key, value in settings.items():
        config.set_user(key, value)
    cleared = routing_client.put("/v1/routing", json={
        "repo": str(tmp_path), "scope": "user", "agents": {"reviewer": {"models": {"reviewer": None}}},
        "base": {"reviewer": seen}})
    assert cleared.status_code == 200, cleared.text
    assert not {"review_profile", "agent_models"} & {k for k, v in config.user_settings().items() if v}


@pytest.mark.variant("a pin is written by another route than a rule, with its own check that the model exists")
def test_undo_restores_a_pin_whose_model_is_gone(routing_client, tmp_path):
    pins = {"qa": {"medium": ["removed-model"]}}
    config.set_user("agent_models", pins)

    def put(order, base, **more):
        return routing_client.put("/v1/routing", json={
            "repo": str(tmp_path), "scope": "user", "agents": {"qa": {"models": {"medium": order}}},
            "base": {"qa": {"medium": base}}, **more})

    gone = {"model": "removed-model", "fallbacks": []}
    assert put(None, gone).status_code == 200
    assert put(gone, None, undo=True).status_code == 200
    assert config.user_settings()["agent_models"] == pins


@pytest.mark.parametrize("settings,size,backup", [
    pytest.param({"agent_models": {"qa": {"medium": ["dev.claude-opus", "dev.claude-haiku"]}}}, "medium",
                 "dev.claude-haiku", id="agent",
                 marks=pytest.mark.variant("a worker agent's backup is pinned too")),
    pytest.param({"agent_models": {"reviewer": {"medium": ["review.claude-opus", "review.claude-sonnet.high"]}}},
                 "reviewer", "review.claude-sonnet.high", id="reviewer",
                 marks=pytest.mark.variant("reviewer orders are read separately from worker ones")),
    pytest.param({"review_profile": "review.claude-opus", "reviewer_fallbacks": ["review.claude-sonnet.high"]},
                 "reviewer", "review.claude-sonnet.high", id="older-reviewer-setting"),
])
def test_avoid_refuses_a_pinned_backup(routing_client, tmp_path, settings, size, backup):
    for key, value in settings.items():
        config.set_user(key, value)
    response = routing_client.put(f"/v1/routing/rules/{size}",
                                  json={"repo": str(tmp_path), "scope": "user", "rule": {"avoid": [backup]}})
    assert response.status_code == 400, response.text


@pytest.mark.variant("Avoid must refuse removing every eligible model even when none is pinned")
def test_avoid_refuses_to_leave_no_model(routing_client, tmp_path):
    response = routing_client.put("/v1/routing/rules/light", json={
        "repo": str(tmp_path), "rule": {"avoid": ["dev.claude-haiku", "dev.claude-sonnet", "dev.claude-opus",
                                                 "dev.claude-fable", "developer"]},
    })
    assert response.status_code == 400, response.text
    assert "at least one eligible model" in response.json()["error"]["message"]


@pytest.mark.variant("A shared rule's save and Undo ignore local and personal rules: same lines, other config layers")
def test_shared_rule_edit_and_undo_ignore_local_preferences(routing_client, tmp_path):
    repo = str(tmp_path)
    path = "/v1/routing/rules/medium"
    config.set_repo(repo, "agent_models", {"qa": {"medium": ["dev.claude-opus"]}})
    config.set_local(repo, "agent_models", {"qa": {"medium": []}})
    private = {"always": "dev.claude-opus"}
    config.set_local(repo, "routing_rules", {"medium": private})
    personal = {"always": "dev.claude-sonnet"}
    config.set_user("routing_rules", {"medium": personal})

    def put(rule):
        return routing_client.put(path, json={"repo": repo, "scope": "repo", "rule": rule})

    saved = put({"always": "dev.claude-haiku"})
    assert saved.status_code == 200, saved.text
    undone = put(saved.json()["previous"])
    assert undone.status_code == 200, undone.text
    assert "medium" not in config._read_json(config.scope_paths(repo)["repo"]).get("routing_rules", {})
    assert config.load_repo_config(repo, include_local=False).routing_rules["medium"] == personal
    assert config.load_repo_config(repo).routing_rules["medium"] == private
    refused = put({"avoid": ["dev.claude-opus"]})
    assert refused.status_code == 400, refused.text


@pytest.mark.variant("a missing configured reviewer can change the pick without any learner override")
def test_missing_reviewer_uses_configured_fallback_without_learning(routing_client, tmp_path):
    repo = str(tmp_path)
    config.set_repo(repo, "reviewer", "removed-profile")
    config.set_repo(repo, "reviewer_fallbacks", ["review.claude-sonnet.low"])
    config.set_repo(repo, "learning", "off")
    routing = routing_client.get("/v1/routing", params={"repo": repo}).json()
    reviewer = routing["sizes"]["reviewer"]
    assert (reviewer["pick"], reviewer["source"]) == ("review.claude-sonnet.low", "table")
    assert routing["kinds"]["reviewer"]["learned"] is None


@pytest.mark.variant("learned=0 still computes the forecast the sidebar and Agents read")
def test_learned_off_still_computes_forecast(routing_client, tmp_path, monkeypatch):
    import brindle.service.routing as service_routing

    from brindle.quota import Forecast

    repo = str(tmp_path)
    sentinel = Forecast(provider="claude", model=None, state="on_track", windows=[], governing_window=None, next_expiry=None)
    monkeypatch.setattr(service_routing, "subscription_forecast", lambda *args, **kw: [sentinel])
    routing = routing_client.get("/v1/routing", params={"repo": repo, "learned": "0"}).json()
    assert [(f["provider"], f["state"]) for f in routing["forecast"]] == [("claude", "on_track")]


@pytest.mark.variant("a newer published version must not start launch version discovery on a polled read")
def test_learned_off_with_newer_versions_reads_no_key_and_asks_no_cli(routing_client, tmp_path, monkeypatch):
    now = time.time()
    quota.record("codex", [quota.Window(40, now + 3600, 300, name="GPT")])   # a model cap: the forecast resolves models
    asked = []
    monkeypatch.setattr(model_catalog, "newer_versions", lambda model: [model + "-99"])   # tier rows too
    monkeypatch.setattr(keystore, "get_key", asked.append)
    monkeypatch.setattr(agents._model_checker, "first_listed", lambda profile, *a, **kw: asked.append(profile.name))
    routing = routing_client.get("/v1/routing", params={"repo": str(tmp_path), "scope": "user", "learned": "0"}).json()
    assert asked == []
    assert "codex" in {f["provider"] for f in routing["forecast"]}


@pytest.mark.parametrize("agent,sizes,pinned,pin", [
    pytest.param("reviewer", ["reviewer"], {"review_profile": "review.claude-opus"},
                 "review.claude-opus", marks=pytest.mark.variant("the reviewer pin covers every job size")),
    pytest.param("supervisor", ["supervisor"],
                 {"supervisor_profile": "supervisor", "supervisor_fallbacks": ["developer"]}, "supervisor",
                 marks=pytest.mark.variant("the supervisor pin has no job size and takes its backups with it")),
    pytest.param("supervisor", ["light", "medium", "heavy", "advanced"], {"supervisor_profile": "supervisor"},
                 "supervisor", marks=pytest.mark.variant("the drawer's Clear model pin names every job size instead")),
])
def test_clearing_a_legacy_pin_returns_the_role_to_automatic(routing_client, tmp_path, agent, sizes, pinned, pin):
    repo = str(tmp_path)
    # As the older Agents screen saved a pin: the setting and the row's lock.
    for key, value in {**pinned, "routing_locked": {agent: True}}.items():
        config.set_user(key, value)
    params = {"repo": repo, "scope": "user"}

    def heavy():
        return routing_client.get("/v1/routing", params=params).json()["agents"][agent]["models"].get("heavy", {})

    assert heavy()["model"] == pin
    routing_client.put("/v1/routing", json={**params, "agents": {agent: {"models": {"light": None}}}})
    assert heavy()["model"] == pin   # one job size is not the whole role
    cleared =routing_client.put("/v1/routing", json={**params, "agents": {agent: {"models": dict.fromkeys(sizes)}}})
    assert cleared.status_code == 200, cleared.text
    assert heavy().get("model") != pin
    cfg = config.load_repo_config(repo, user_only=True)
    assert (cfg.review_profile, cfg.supervisor_profile, cfg.supervisor_fallbacks) == (None, None, [])
    assert agent not in cfg.routing_rules   # no lock left to turn the old default into an Always rule


@pytest.mark.variant("dismissing the migration notice must hide it and undoing must bring it back")
def test_migration_notice_dismiss_and_undo(routing_client, tmp_path):
    params = {"repo": str(tmp_path), "scope": "user"}
    config.set_user("routing", {"medium": ["dev.claude-opus", "dev.claude-haiku"]})

    def notice():
        return routing_client.get("/v1/routing", params=params).json()["migration"]

    assert notice()["converted"] == {"medium": {"models": ["dev.claude-opus", "dev.claude-haiku"], "rule": None}}
    dismissed = routing_client.post("/v1/routing/migration/dismiss")
    assert dismissed.status_code == 200, dismissed.text
    assert notice() is None
    routing_client.post("/v1/routing/migration/dismiss", json={"dismissed": False})
    assert notice()["converted"]


@pytest.mark.parametrize("used,resets_in,minutes,saving", [
    pytest.param(96, 86400, 10080, [], marks=pytest.mark.variant("a forecast alone saves nothing")),
    pytest.param(97, 86400, 10080, ["claude"], marks=pytest.mark.variant("the plan at its limit saves")),
    pytest.param(97, 600, 300, [], marks=pytest.mark.variant("a window about to reset is waited for, as dispatch does")),
])
def test_routing_read_names_the_providers_token_saving_moves_work_off(routing_client, tmp_path, monkeypatch,
                                                                      used, resets_in, minutes, saving):
    now = 1800000000
    monkeypatch.setattr(quota.time, "time", lambda: now)
    reading = quota.Quota("claude", [quota.Window(used, now + resets_in, minutes)], updated_at=now)
    monkeypatch.setattr(quota, "get", lambda provider, **kwargs: reading if provider == "claude" else None)
    routing = routing_client.get("/v1/routing", params={"repo": str(tmp_path), "learned": "0"}).json()
    assert [row["state"] for row in routing["forecast"]] == ["shortfall"]
    assert routing["saving"] == saving


@pytest.mark.parametrize("cap,auth", [
    pytest.param(None, None, marks=pytest.mark.variant("a worker can disable saving for a plan window on its supervisor")),
    pytest.param("Sonnet", None, marks=pytest.mark.variant(
        "a named cap can run short on a plan at its limit yet on track, when another profile cannot load")),
    pytest.param(None, "subscription", marks=pytest.mark.variant(
        "beside a personal API key, only subscription profiles read the plan, which is shown once")),
])
def test_session_switch_uses_current_quota_cycle(routing_client, db, monkeypatch, tmp_path, cap, auth, caplog):
    now = 1800000000
    monkeypatch.setattr(quota.time, "time", lambda: now)
    affected = quota.Window(97 if cap is None else 84, now + 175392, 10080, cap)
    windows = [affected] if cap is None else [quota.Window(97, now + 3600, 10080), affected]
    reading = quota.Quota("claude", windows, updated_at=now)
    monkeypatch.setattr(quota, "get", lambda provider, **kwargs:
                        reading if provider == "claude" and kwargs.get("auth") == (auth or kwargs.get("auth")) else None)
    if auth:
        library = tmp_path / ".brindle" / "agents"
        library.mkdir(parents=True)
        for name, model in (("plan-sonnet", "sonnet"), ("plan-opus", "opus")):
            (library / f"{name}.md").write_text(
                f"---\nname: {name}\nprovider: claude\nmodel: {model}\nauth: {auth}\n---\n")
    ws = Workspace("root", str(tmp_path), "main", "root", "", None, str(tmp_path), None, "", 0.0)
    db.add_workspace(ws)
    root = Agent("session", ws.id, "supervisor", "claude", None, "interactive", "running", "", None, now)
    db.add_agent(root)
    worker = Agent("worker", ws.id, "developer", "claude", root.id, "assign", "running", "", None, now)
    db.add_agent(worker)
    if cap:
        library = tmp_path / ".brindle" / "agents"
        library.mkdir(parents=True)
        (library / "broken.md").write_text("---\nname: broken\nextends: missing-parent\n---\n")
    routing = routing_client.get("/v1/routing", params={"repo": ws.repo_root})
    assert routing.status_code == 200, routing.text
    forecast = routing.json()["forecast"]
    if auth:
        assert [(row["provider"], row["state"]) for row in forecast] == [("claude", "shortfall")]
    if cap:
        assert any(row["state"] == "on_track" and row["model"] is None for row in forecast)
        assert any(row["state"] == "shortfall" and row["model"] and row["governing_window"] == cap for row in forecast)
    assert routing.json()["saving"] == ["claude"]
    path = "/v1/sessions/session/token-saving"
    assert routing_client.get(path).json() == {"enabled": True, "low": True, "manual": False}
    with monkeypatch.context() as restricted:
        restricted.setenv("BRINDLE_AGENT_ID", "worker")
        assert routing_client.put(path, json={"manual": True}).status_code == 403
    reply = routing_client.put("/v1/sessions/worker/token-saving", json={"enabled": False})
    assert reply.status_code == 200, reply.text
    assert reply.json() == {"enabled": False, "low": True, "manual": False}
    assert routing_client.get(path).json() == {"enabled": False, "low": True, "manual": False}
    with monkeypatch.context() as broken:
        def unavailable(*args, **kwargs):
            raise ValueError("private-provider-detail")

        broken.setattr("brindle.service.routing.subscription_forecast", unavailable)
        reply = routing_client.put(path, json={"enabled": True})
        assert reply.status_code == 200, reply.text
        assert reply.json() == {"enabled": True, "low": True, "manual": False}
        # Global saving is usable without a forecast. An outage is not a low-quota reading.
        assert routing_client.get(path).json() == {"enabled": True, "low": False, "manual": False}
        assert routing_client.put(path, json={"manual": True}).json() == {
            "enabled": True, "low": False, "manual": True,
        }
        assert routing_client.put(path, json={"manual": False}).json()["manual"] is False
        assert "private-provider-detail" not in caplog.text
        # An unreadable settings file must not turn a committed session change into a failed PUT.
        def unreadable(self):
            raise ValueError("invalid JSON")

        broken.setattr(type(db), "manual_token_saving", unreadable)
        reply = routing_client.put(path, json={"enabled": True})
        assert reply.status_code == 200 and reply.json() == {"enabled": True, "low": True}
    assert routing_client.put(path, json={"enabled": False}).json() == {"enabled": False, "low": True,
                                                                       "manual": False}
    now = affected.resets_at
    assert routing_client.get(path).json() == {"enabled": True, "low": False, "manual": False}
