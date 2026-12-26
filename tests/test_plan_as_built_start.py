"""Starting "check the plan against the code" from chat (compare_plan_with_code) and from the
terminal (brindle plans compare), and telling the person in the Inbox when it needs them."""

import re
import time

import pytest
from mcp.server.mcpserver.exceptions import ToolError
from typer.testing import CliRunner

from brindle import agents, cli, mcp_server, plan_as_built, plans
from brindle.db import Agent, Workspace
from brindle.service import inbox
from brindle.approval_sources import PERSON_IN_APP
from brindle.service.errors import ServiceError
from test_plan_as_built import building, BUILDING_1, compared, comparison, messages, states
from test_plan_build_cli import daemon, person  # noqa: F401 - fixtures
from test_plan_version_routes import build_version_1, pid  # noqa: F401 - pid is a fixture
from test_plans import session  # noqa: F401 - fixture


@pytest.fixture(autouse=True)
def no_delivery(monkeypatch):
    monkeypatch.setattr(agents, "flush", lambda *args: False)


def another_agent(db, monkeypatch, repo_root, parent=None):
    """Run the tools as ``other``: a supervisor of its own session in ``repo_root``, or a
    worker of ``parent``."""
    if parent is None:
        db.add_workspace(Workspace("ws2", repo_root, "other", "main", "other", None, repo_root, None, "brindle-ws2",
                                   time.time()))
    db.add_agent(Agent("other", "ws1" if parent else "ws2", "developer" if parent else "supervisor", "claude",
                       parent, "interactive", "idle", "%2", None, time.time()))
    monkeypatch.setenv("BRINDLE_AGENT_ID", "other")


# -- chat ----------------------------------------------------------------------------------


def test_chat_another_supervisor_starts_it_and_the_plans_session_is_asked_once(db, pid, session,  # noqa: F811
                                                                              monkeypatch, tmp_path):
    build_version_1(db, pid)
    another_agent(db, monkeypatch, str(tmp_path))
    before = len(messages(db, "boss"))

    mcp_server.compare_plan_with_code(pid)
    mcp_server.compare_plan_with_code(pid)

    asked = messages(db, "boss")[before:]
    assert len(asked) == 1 and "report_plan_differences" in asked[0]
    assert (comparison(db, pid)["state"], comparison(db, pid)["turn"]) == ("comparing", 1)
    assert building(db, pid) == BUILDING_1


def test_chat_the_plans_own_session_is_told_to_go_ahead_and_gets_no_message(db, pid, session):  # noqa: F811
    build_version_1(db, pid)
    before = messages(db, "boss")

    said = mcp_server.compare_plan_with_code(pid)

    assert "report_plan_differences" in said and messages(db, "boss") == before
    assert comparison(db, pid)["state"] == "comparing"


def test_chat_a_comparison_under_way_is_reported_and_left_alone(db, pid, session):  # noqa: F811
    build_version_1(db, pid)
    compared(db, pid, "review", [("a", "open"), ("b", "open")])

    mcp_server.compare_plan_with_code(pid)

    assert (comparison(db, pid)["state"], comparison(db, pid)["turn"]) == ("review", 2)
    assert states(db, pid) == {"a": ("open", None), "b": ("open", None)}


@pytest.mark.parametrize("who", [
    pytest.param("a-worker", marks=pytest.mark.variant("in the right repository: a repository-only check passes it")),
    pytest.param("another-repository", marks=pytest.mark.variant("a supervisor: a supervisor-only check passes it")),
])
def test_chat_only_a_supervisor_in_the_plans_repository_may_start_it(db, pid, session, monkeypatch,  # noqa: F811
                                                                     tmp_path, who):
    build_version_1(db, pid)
    if who == "a-worker":
        another_agent(db, monkeypatch, str(tmp_path), parent="boss")
    else:
        another_agent(db, monkeypatch, str(tmp_path / "elsewhere"))

    with pytest.raises(ToolError):
        mcp_server.compare_plan_with_code(pid)

    assert comparison(db, pid) is None


@pytest.mark.variant("the supervisor's opening is compare's alone")
def test_chat_leaves_choosing_updating_and_approving_to_the_person(db, pid, session):  # noqa: F811
    build_version_1(db, pid)
    compared(db, pid, "review", [("a", "open")])
    boss = db.get_agent("boss")
    accept = [{"id": "a", "choice": "accept"}]

    for call in (lambda **who: plan_as_built.choose(db, pid, 1, 2, accept, **who),
                 lambda **who: plan_as_built.ask_for_update(db, pid, 1, 2, **who),
                 lambda **who: plan_as_built.approve(db, pid, 1, 2, **who)):
        with pytest.raises(ServiceError) as refused:
            call(approval=None)
        assert refused.value.code == "forbidden"
        with pytest.raises(TypeError):
            call(supervisor=boss)

    assert (comparison(db, pid)["state"], states(db, pid)) == ("review", {"a": ("open", None)})


# -- cli -----------------------------------------------------------------------------------


def test_cli_compare_goes_through_the_daemon_and_status_shows_where_it_stands(db, pid, session,  # noqa: F811
                                                                              person):  # noqa: F811
    build_version_1(db, pid)

    started = CliRunner().invoke(cli.app, ["plans", "compare", pid])

    assert started.exit_code == 0, started.output
    assert person.statuses == [200] and comparison(db, pid)["state"] == "comparing"
    assert "comparing" in started.output

    with db.tx() as c:
        c.execute("DELETE FROM plan_comparisons")
    compared(db, pid, "review", [("a", "open"), ("b", "open")])
    again = CliRunner().invoke(cli.app, ["plans", "compare", pid])
    status = CliRunner().invoke(cli.app, ["plans", "status", pid])

    assert again.exit_code == status.exit_code == 0, again.output + status.output
    assert person.statuses == [200]             # one under way is only shown: nothing is started over
    assert "review" in status.output and re.search(r": 2$", status.output, re.M)


def test_cli_compare_refuses_an_agent(db, pid, session):  # noqa: F811
    build_version_1(db, pid)

    result = CliRunner().invoke(cli.app, ["plans", "compare", pid])

    assert result.exit_code != 0 and comparison(db, pid) is None


# -- inbox ---------------------------------------------------------------------------------


def rows(db):
    return [i for i in inbox.items(db, None, snapshot_rows=[]) if i.kind.startswith("plan_compare")]


def hold_text(db, pid):  # noqa: F811
    with db.tx() as c:
        c.execute("INSERT INTO plan_revisions (plan_id, rev, author, source, lede, sections, markdown, decisions,"
                  " split, changed, created_at) VALUES (?,2,'boss','as_built','','[]','','[]','[]','[]',1)", (pid,))
        c.execute("UPDATE plan_comparisons SET as_built_rev=2 WHERE plan_id=?", (pid,))


def made_version_2(db, pid, by_itself):  # noqa: F811
    """Version 1 approved as built: version 2 from it, as either way of finishing records it."""
    hold_text(db, pid)
    with db.tx() as c:
        c.execute("INSERT INTO plan_versions (plan_id, version, rev, state, asked_by, asked_at, as_built_commit,"
                  " as_built_by) VALUES (?,2,2,'building','person',1,'abc1234','boss')", (pid,))
        c.execute("UPDATE plan_versions SET state='archived' WHERE plan_id=? AND version=1", (pid,))
        if by_itself:
            c.execute("INSERT INTO plan_history_events (plan_id, event_key, kind, actor, rev, at)"
                      " VALUES (?,'as_built:2','sign_off','person',2,1)", (pid,))


def why(state, items, then, expected, id, variant=None):
    marks = [pytest.mark.variant(variant)] if variant else []
    return pytest.param(state, items, then, expected, id=id, marks=marks)


@pytest.mark.parametrize("state,items,then,expected", [
    why("review", [("a", "open"), ("b", "accepted")], None, ("plan_compare", 1, "needs_you"), "to-decide",
        "the main row: an open difference waits on the person"),
    why("review", [("a", "fixed"), ("b", "accepted")], None, ("plan_compare", 1, "needs_you"), "to-update",
        "review: nobody told the person their fixes were in, and the update waited"),
    why("proposed", [], hold_text, ("plan_compare", 1, "needs_you"), "to-read"),
    why("review", [("a", "fixed")], None, ("plan_compared", 1, "from_team"), "matches"),
    why("comparing", [("a", "to_fix")], None, None, "sessions-turn",
        "differences are unsettled, but the session has the turn"),
    why("updating", [("a", "accepted")], None, None, "writing"),
    why("done", [], lambda db, pid: made_version_2(db, pid, True), ("plan_compared", 2, "from_team"),
        "updated-by-itself"),
    why("done", [], lambda db, pid: made_version_2(db, pid, False), None, "approved-by-them",
        "the same rows as an automatic finish, without its history event"),
])
def test_inbox_has_a_row_only_when_the_person_has_something_to_see(db, pid, session, state, items,  # noqa: F811
                                                                   then, expected):
    build_version_1(db, pid)
    compared(db, pid, state, items)
    if then:
        then(db, pid)

    got = rows(db)

    assert [(i.kind, i.plan_version, i.inbox_group) for i in got] == ([expected] if expected else [])
    assert all((i.visual_id, i.root_id) == (pid, "boss") for i in got)


@pytest.mark.parametrize("owner,shown", [
    pytest.param("u_me", 1, marks=pytest.mark.variant("hiding every shared plan would pass the teammate's case")),
    ("u_maya", 0),
])
def test_inbox_row_of_a_shared_plan_is_its_owners(db, pid, session, monkeypatch, owner, shown):  # noqa: F811
    build_version_1(db, pid)
    compared(db, pid, "review", [("a", "open")])
    with db.tx() as c:
        c.execute("INSERT INTO plan_shares (plan_id, doc_id, owner) VALUES (?,'d1',?)", (pid, owner))
    monkeypatch.setattr(inbox, "_my_identity", lambda *_: ("u_me", None))

    assert len(rows(db)) == shown


def test_inbox_has_no_row_for_a_plan_somebody_took_and_it_cant_be_compared(db, pid, session):  # noqa: F811
    build_version_1(db, pid)
    compared(db, pid, "review", [("a", "open")])
    with db.tx() as c:
        c.execute("UPDATE plans SET state='taken' WHERE id=?", (pid,))

    assert rows(db) == []
    with pytest.raises(ServiceError) as refused:
        plan_as_built.compare(db, pid, 1, 2, approval=PERSON_IN_APP)
    assert refused.value.code == "taken"


@pytest.mark.variant("a dismissal kept by the row's words comes back on a rename, and one kept by plan alone hides later turns")
def test_inbox_row_dismissed_stays_away_until_the_next_turn(db, pid, session):  # noqa: F811
    build_version_1(db, pid)
    compared(db, pid, "review", [("a", "open")])
    [row] = rows(db)
    inbox.dismiss_item(db, row.to_json())
    with db.tx() as c:      # the same turn, worded differently: a second difference in the same report
        c.execute("UPDATE visuals SET title='Renamed' WHERE id=?", (pid,))
    assert rows(db) == []

    with db.tx() as c:
        c.execute("UPDATE plan_comparisons SET turn=turn+1")
    assert len(rows(db)) == 1
