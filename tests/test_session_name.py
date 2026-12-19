from brindle import autopilot, cli, sessions, view, watch, workspaces
from brindle.db import Agent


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
