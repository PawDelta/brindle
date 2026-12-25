"""The desktop organization editor through the real authenticated routes."""
from copy import deepcopy

import pytest

from brindle import provider_updates
from brindle.pro import analysis_policy, auth, license
from pro_fixtures import backend, fixed_identity, pro_env, signing_key  # noqa: F401
from test_daemon_actions import _send
from test_pro_team import ORG, login, team, team_claims  # noqa: F401


@pytest.fixture
def library(team, monkeypatch):
    monkeypatch.setattr(auth, "UrllibTransport", lambda **kw: team)
    login(team, team_claims(plan="enterprise", role="admin", features=[
        "analysis_docs", "analysis_docs_team", "analysis_docs_enterprise"]))
    team.docs_policy = {"version": 1, "switches": {"prompt_analysis": "enforced_off"},
                        "groups": {"g": {"switches": {"assist": "default_on"}}}, "share_links": "org"}
    team.changes = []

    def save(form, headers):
        version = team.docs_policy["version"]
        team.docs_policy = deepcopy(form)
        team.docs_policy["version"] = version + 1
        team.docs_policy.setdefault("switches", {})
        team.docs_policy.setdefault("share_links", "anyone")
        team.changes.append(deepcopy(form))
        return 200, team.docs_policy

    path = f"/orgs/{ORG}/analysis-docs/policy"
    team.routes[f"GET {path}"] = lambda f, h: (200, team.docs_policy)
    team.routes[f"PUT {path}"] = save
    team.routes["GET /me/analysis-docs/settings"] = lambda f, h: (200, {"switches": {"prompt_analysis": "on"}})
    team.routes["GET /analysis-docs/scopes"] = lambda f, h: (200, {"scopes": []})
    return team


@pytest.mark.variant("A save from an old settings page must not turn a chat switch back on")
@pytest.mark.parametrize("key", ["brindle_web_search", "brindle_restricted_plans"])
def test_brindle_switch_saves_with_the_chat_version(library, monkeypatch, key):
    from brindle.daemon import org_settings
    from brindle.pro.chat_link import ChatError

    chat = {"settings": {"team_chat": True, key: True}, "version": 7}

    class Chat:
        def settings(self):
            return deepcopy(chat)

        def put_settings(self, body):
            if body["if_version"] != chat["version"]:
                raise ChatError(409, "conflict")
            chat["settings"][key] = body[key]
            chat["version"] += 1

    monkeypatch.setattr(org_settings, "_chat_api", lambda ent: Chat())
    _, state = _send("GET", "/v1/org-settings")
    edit = {"org_id": ORG, "actor_sub": state["actor_sub"], "name": key,
            "previous": state["chat"]["version"], "value": "off"}
    code, saved = _send("PUT", "/v1/org-settings", edit)
    assert code == 200 and saved["chat"]["settings"][key] is False
    assert _send("PUT", "/v1/org-settings", {**edit, "value": "on"})[0] == 409
    assert chat["settings"][key] is False


def test_disk_modes_replace_and_clear_with_chat_version(library, monkeypatch):
    from brindle.daemon import org_settings
    from brindle.pro.chat_link import ChatError

    key = "agent_disk_access_exceptions"
    chat = {"settings": {"team_chat": True}, "version": 7, key: [],
            "agent_disk_conversation_ids": ["private"]}

    class Chat:
        def settings(self):
            return deepcopy(chat)

        def put_settings(self, body):
            if body["if_version"] != chat["version"]:
                raise ChatError(409, "conflict")
            chat.update(version=chat["version"] + 1)
            if key in body:
                chat[key] = body[key]
                chat["agent_disk_policy"] = {"mode": body["agent_disk_access_mode"],
                                             "principals": body[key], "can_edit": True, "authority": "control"}
            return {"settings": chat["settings"], "version": chat["version"]}

    monkeypatch.setattr(org_settings, "_chat_api", lambda ent: Chat())
    _, state = _send("GET", "/v1/org-settings")
    entries = [{"kind": "person", "id": "member"}, {"kind": "team", "id": "ops"}]
    edit = {"org_id": ORG, "actor_sub": state["actor_sub"], "name": key,
            "previous": state["chat"]["version"], "value": entries}
    code, saved = _send("PUT", "/v1/org-settings", edit)
    assert code == 200 and saved["chat"][key] == entries
    assert saved["chat"]["agent_disk_policy"]["mode"] == "selected"
    assert "agent_disk_conversation_ids" not in saved["chat"]
    assert _send("PUT", "/v1/org-settings", {**edit, "value": []})[0] == 409
    assert chat[key] == entries
    edit["previous"] = saved["chat"]["version"]
    for invalid in ([{"kind": "role", "id": "admin"}], [{"kind": "team", "id": "*"}],
                    entries * 2, [{"kind": "person", "id": str(i)} for i in range(51)]):
        assert _send("PUT", "/v1/org-settings", {**edit, "value": invalid})[0] == 422
    chat["settings"]["team_chat"] = False
    code, cleared = _send("PUT", "/v1/org-settings", {**edit, "value": []})
    assert code == 200 and cleared["chat"][key] == []
    assert cleared["chat"]["agent_disk_policy"]["mode"] == "blocked"
    edit.update(name="agent_disk_policy", previous=cleared["chat"]["version"])
    for mode in ("selected", "everyone", "blocked"):
        value = {"mode": mode, "principals": entries}
        code, saved = _send("PUT", "/v1/org-settings", {**edit, "value": value})
        assert code == 200 and saved["chat"]["agent_disk_policy"]["mode"] == mode
        assert saved["chat"][key] == (entries if mode == "selected" else [])
        edit["previous"] = saved["chat"]["version"]


def test_disk_modes_member_reads_only_live_policy(library, monkeypatch):
    from brindle.daemon import org_settings

    login(library, team_claims(sub="member"))
    license.clear_cache()
    policy = {"mode": "selected", "principals": [{"kind": "team", "id": "ops", "label": "Ops"}],
              "can_edit": False, "authority": "control"}
    chat = {"version": 5, "agent_disk_policy": policy, "agent_disk_conversation_ids": ["dm"],
            "agent_disk_access": {"org_id": ORG, "sub": "member", "allowed": True}}

    class Chat:
        def settings(self):
            if switch:
                login(library, team_claims(sub="other"))
                license.clear_cache()
            return chat

        def put_settings(self, body):
            chat["version"] += 1
            policy.update(mode=body["agent_disk_access_mode"], principals=body["agent_disk_access_exceptions"])
            return {"version": chat["version"], "settings": {}}

    monkeypatch.setattr(org_settings, "_chat_api", lambda ent: Chat())
    switch = False
    code, result = _send("GET", "/v1/org-settings?disk=1")
    assert code == 200 and result == {"org_id": ORG, "actor_sub": "member", "version": 5, "agent_disk_policy": policy}
    edit = {"org_id": ORG, "actor_sub": "member", "name": "agent_disk_policy",
            "previous": result["version"], "value": {"mode": "blocked", "principals": []}}
    assert _send("PUT", "/v1/org-settings", edit)[0] == 403
    assert chat["version"] == 5
    # Custom control permissions are live and need not change the base membership role.
    policy["can_edit"] = True
    code, saved = _send("PUT", "/v1/org-settings", edit)
    assert code == 200 and saved["version"] == 6 and saved["agent_disk_policy"]["mode"] == "blocked"
    assert "agent_disk_conversation_ids" not in saved
    login(library, team_claims(sub="member", features=["analysis_docs", "analysis_docs_team"]))
    license.clear_cache()
    assert _send("PUT", "/v1/org-settings", {**edit, "name": "team_chat", "value": "off"})[0] == 403
    switch = True
    assert _send("GET", "/v1/org-settings?disk=1")[0] == 409


def test_policy_settings_identity_at_dispatch(library, monkeypatch):
    from brindle.daemon import org_settings
    from brindle.pro import analysis_docs, warm_token
    from brindle.service.errors import ServiceError

    holder = warm_token.WarmToken(library.store, library)
    monkeypatch.setattr(auth, "_warm", holder)
    holder.renew()
    state = org_settings.read()
    dispatch = analysis_docs.api

    def swap_before_put(method, path, *args, **kwargs):
        if method == "PUT":
            login(library, team_claims(sub="second_admin", role="admin", plan="enterprise",
                                       features=["analysis_docs", "analysis_docs_enterprise"]))
            with auth.refresh_lock():
                auth._note_signin()
            holder.renew()
        return dispatch(method, path, *args, **kwargs)

    monkeypatch.setattr(analysis_docs, "api", swap_before_put)
    with pytest.raises(ServiceError):
        org_settings.save({"org_id": ORG, "actor_sub": state["actor_sub"], "name": "prompt_analysis",
                           "previous": "enforced_off", "value": "enforced_on"})
    assert library.changes == []
    assert org_settings.read()["actor_sub"] == "second_admin"


@pytest.mark.parametrize("concurrent", [False, True])
@pytest.mark.variant("Enterprise and Team admins reach the setting through different gates")
def test_admin_changes_one_setting_and_member_reads_lock(library, concurrent):
    code, state = _send("GET", "/v1/org-settings")
    assert code == 200
    if concurrent:
        path = f"PUT /orgs/{ORG}/analysis-docs/policy"
        accept = library.routes[path]

        def changed(form, headers):
            library.docs_policy["groups"]["g"]["switches"]["assist"] = "enforced_off"
            library.routes[path] = accept
            return 409, {"error": "version_conflict"}

        library.routes[path] = changed
    code, saved = _send("PUT", "/v1/org-settings", {
        "org_id": state["org_id"], "actor_sub": state["actor_sub"],
        "name": "prompt_analysis", "previous": "enforced_off", "value": "enforced_on"})
    assert code == 200
    assert saved["policy"]["switches"]["prompt_analysis"] == "enforced_on"
    assert saved["policy"]["groups"]["g"]["switches"]["assist"] == ("enforced_off" if concurrent else "default_on")
    assert analysis_policy.load_cached(ORG) == saved["policy"]
    login(library, team_claims(plan="enterprise", features=[
        "analysis_docs", "analysis_docs_team", "analysis_docs_enterprise"]))
    license.clear_cache()
    code, personal = _send("GET", "/v1/analysis-docs/switches")
    assert code == 200
    prompt = next(s for s in personal["switches"] if s["name"] == "prompt_analysis")
    assert prompt["locked"] and prompt["on"] and prompt["org"] == "enforced_on"


@pytest.mark.parametrize("case,expected", [("member", 403), ("team", 403), ("identity", 409), ("stale", 409)])
def test_org_edit_refuses_unauthorised_or_outdated_form(library, case, expected):
    code, state = _send("GET", "/v1/org-settings")
    assert code == 200
    if case == "member":
        login(library, team_claims(features=["analysis_docs", "analysis_docs_team"]))
        license.clear_cache()
        assert _send("GET", "/v1/org-settings")[0] == 403
    elif case == "team":
        library.docs_policy.update(switches={}, share_links="anyone")
        login(library, team_claims(role="admin", features=["analysis_docs", "analysis_docs_team"]))
        license.clear_cache()
        code, team_state = _send("GET", "/v1/org-settings")
        assert code == 200 and not team_state["can_edit_org"] and team_state["can_edit_groups"]
    body = {"org_id": ORG, "actor_sub": state["actor_sub"], "name": "prompt_analysis",
            "previous": "enforced_off", "value": "enforced_on"}
    if case == "identity":
        body["org_id"] = "org_other"
    elif case == "stale":
        library.docs_policy["switches"]["prompt_analysis"] = "default_on"
    assert _send("PUT", "/v1/org-settings", body)[0] == expected
    assert library.changes == []
    if case == "team":
        code, saved = _send("PUT", "/v1/org-settings", {**body, "group": "g", "name": "assist", "previous": "default_on"})
        assert code == 200 and saved["policy"]["groups"]["g"]["switches"]["assist"] == "enforced_on"
        assert not saved["policy"]["switches"]
        assert not library.changes[0].get("switches")
        code, saved = _send("PUT", "/v1/org-settings", {**body, "group": "g", "name": "store",
                                                        "previous": "default_on", "value": "off"})
        assert code == 200 and saved["policy"]["groups"]["g"]["switches"]["store"] == "off"


@pytest.mark.variant("a member refused org settings must still be bound by the org's CLI-update lock")
def test_member_denied_organization_settings_keeps_provider_update_lock(library):
    library.docs_policy["provider_cli_updates"] = {"mode": "off", "locked": True}
    login(library, team_claims(plan="enterprise", role="member", features=[
        "analysis_docs", "analysis_docs_team", "analysis_docs_enterprise"]))
    license.clear_cache()

    assert provider_updates.setting(refresh=True)["locked"]
    assert _send("GET", "/v1/org-settings")[0] == 403
    status, personal = _send("GET", "/v1/user-settings")
    assert status == 200
    assert personal["provider_cli_updates"] == "off" and personal["provider_cli_updates_locked"]
