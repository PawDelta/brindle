import json

import pytest

from brindle import (agents, autopilot, cli, company_identity, company_login, identity_lock, sessions, signin_pause,
                     view, watch, workspaces)
from brindle.db import Agent

_REAL_CHECK = signin_pause.check    # before conftest's autouse stub replaces it


def test_rename_is_refused_after_an_account_switch_within_the_cache_window(db, repo, monkeypatch):
    ws = workspaces.adopt_root(db, str(repo))
    db.add_agent(Agent("session1", ws.id, "supervisor", "claude", None, "interactive", "idle", "@1", None, 1))
    db.update_agent("session1", name="Owner's name")
    signed_in = {"org": "org-a"}
    monkeypatch.setattr(company_identity, "_cache", {})
    monkeypatch.setattr(company_identity, "_setup", lambda: None)
    monkeypatch.setenv("BRINDLE_CLAUDE_BIN", "/fake/claude")
    monkeypatch.setattr(company_login, "which", lambda name: "/fake/claude")
    monkeypatch.setattr(company_login, "run_cmd", lambda argv, *args, **kwargs: (0, json.dumps(
        {"loggedIn": True, "orgId": signed_in["org"], "orgName": "Org"})))
    monkeypatch.setattr(signin_pause, "recorded_identity", lambda agent_id: "claude org Org (org-a)")
    monkeypatch.setattr(signin_pause, "check", _REAL_CHECK)
    assert identity_lock.locked_by("session1") is None     # the sidebar primed the cache with the owner

    signed_in["org"] = "org-b"   # another account signs in before the rename is submitted
    with pytest.raises(agents.AgentError):
        sessions.rename(db, "session1", "")
    assert db.get_agent("session1").name == "Owner's name"


def test_session_name_survives_a_new_goal_until_cleared(db, repo):
    ws = workspaces.adopt_root(db, str(repo))
    root = Agent("session1", ws.id, "supervisor", "claude", None, "interactive", "idle", "@1", None, 1)
    db.add_agent(root)
    milestones = [("Implement it", None, None)]

    def entry():
        return view.agent_entry(db, db.get_agent(root.id), detail=True, alive=True, read_screen=False)

    def rows():
        return watch.render_agent(entry(), {}, now=2, width=28)

    autopilot.set_goal(db, root.id, "Build the settings page", milestones, summary="Settings page")
    assert "Settings page" in rows()[0].text

    cli.rename(root.id, "Account tools")
    assert db.get_agent(root.id).name == "Account tools"
    # A label may already have been stored before the sidebar sanitized it.
    db.update_agent(root.id, name="Account\x1b tools\x07")
    autopilot.set_goal(db, root.id, "Build the sign-in page", milestones, summary="Sign-\x9bin page", replace=True)
    renamed = rows()
    assert "Account tools" in renamed[0].text
    assert renamed[1].text.strip() == "Sign-in page" and renamed[1].style == "dim"
    assert all(line.text.isprintable() for line in renamed)
    assert sessions.display_name(db, root.id) == "Account tools"
    session = entry()
    workspace = {"branch": "main", "agents": [session]}
    assert watch.matching_agents(workspace, "account tools") == [session]
    assert watch.matching_agents(workspace, "sign-in page") == [session]

    cli.rename(root.id, "")
    assert sessions.display_name(db, root.id) == "Sign-in page"
    assert "Sign-in page" in rows()[0].text


def test_rename_prompt_keeps_its_target_when_selection_changes():
    state = watch.NavState()
    lines = [watch.Line("", agent={"id": ident, "mode": "interactive"})
             for ident in ("first", "second")]

    assert watch.handle_key(state, ord("r"), lines, 2) is None
    state.selected = "a:second"
    assert watch.handle_key(state, "é", lines, 2) is None
    assert watch.handle_key(state, ord("q"), lines, 2) is None
    watch.handle_key(state, watch.BACKSPACE_KEYS[0], lines, 2)
    assert watch.handle_key(state, watch.ENTER_KEYS[0], lines, 2) == "rename"
    assert (state.rename_id, state.rename_text) == ("first", "é")
