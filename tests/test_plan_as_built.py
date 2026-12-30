"""Compare an approved plan with the code, review the differences, update the plan to as-built
(brindle.plan_as_built, whose docstring is the contract)."""

import asyncio
import json
import time

import pytest
from starlette.testclient import TestClient

from brindle import (agents, disk, git, mcp_server, plan_as_built, plan_docs, plan_find, plan_ownership,
                     plan_progress, plan_reattach, plans, tasks, view, visual_offers)
from brindle.approval_sources import PERSON_IN_APP
from brindle.daemon.app import build_app
from brindle.db import PERSON_SENDER, Agent
from brindle.pro import analysis_docs, auth, shared_docs
from brindle.service import sessions
from brindle.service.errors import ServiceError
from pro_fixtures import backend, pro_env, signing_key  # noqa: F401 - fixtures
from test_plan_session_closed import worktree_session  # noqa: F401 - fixture
from test_plan_link import supervisor, written_plan
from test_plan_taken import built_here, library  # noqa: F401 - library is a fixture
from test_plan_version_routes import app, build_version_1, pid  # noqa: F401 - fixtures
from test_plans import AUTH, TOKEN, session, work  # noqa: F401 - session is a fixture
from test_shared_plan_docs import DESIGN, DOC, TEAM, Relay, parts, sent  # noqa: F401 - parts is a fixture
from plan_drafts import waiting_draft


def difference(id_, section="goals", **more):
    return {"id": id_, "kind": "different", "section": section, "plan_says": f"{id_}: one file.",
            "code_does": f"{id_}: two files.", "refs": ["src/presets.py:12"], **more}


@pytest.fixture
def code(db, session, repo):  # noqa: F811
    """The code the session works on, a checkout with one commit: ``code()`` commits again."""
    db.conn.execute("UPDATE workspaces SET path=? WHERE id='ws1'", (str(repo),))
    db.conn.commit()

    def commit():
        git.run(["commit", "-q", "--allow-empty", "-m", "More code"], repo)
        return git.head(repo)
    return commit


def compared(db, pid, state, items=(), turn=2, commit=None, section="goals", version=1):  # noqa: F811
    """A version (1) with a comparison another part left at ``state``: ``items`` are (id, state)."""
    with db.tx() as c:
        c.execute("INSERT INTO plan_comparisons (plan_id, version, state, turn, asked_at, reported_at, commit_sha)"
                  " VALUES (?,?,?,?,1,2,?)", (pid, version, state, turn, commit))
        for id_, item_state in items:
            d = difference(id_, section)
            c.execute("INSERT INTO plan_differences (plan_id, version, id, section, kind, plan_says, code_does, refs,"
                      " state, choice, reported_at) VALUES (?,?,?,?,?,?,?,?,?,?,2)",
                      (pid, version, id_, d["section"], d["kind"], d["plan_says"], d["code_does"], json.dumps(d["refs"]),
                       item_state, {"accepted": "accept", "to_fix": "fix", "fixed": "fix"}.get(item_state)))


def messages(db, agent_id):
    return [r["body"] for r in db.conn.execute("SELECT body FROM inbox WHERE agent_id=? ORDER BY id", (agent_id,))]


def updated_as_built(db, boss, plan_id, commit):
    """Version 2 of the plan: version 1 with its first section updated to match the code."""
    first = plan_docs.revision(db, plan_id)["sections"][0]["id"]
    compared(db, plan_id, "updating", [("a", "accepted")], commit=commit, section=first)
    edit = {"op": "replace", "id": first, "markdown": "As the code has it: two files."}
    assert plan_as_built.propose(db, boss, plan_id, 1, 2, [edit])["version"] == 2


def states(db, pid):  # noqa: F811
    return {d["id"]: (d["state"], d["choice"]) for d in plan_as_built._differences(db.conn, pid, 1)}


def comparison(db, pid):  # noqa: F811
    return plan_as_built._row(db.conn, pid, 1)


def send_text(db, boss, plan_id, version, edits, **kwargs):
    """The session answers the latest request it was given."""
    turn = plan_as_built._row(db.conn, plan_id, version)["turn"]
    return plan_as_built.propose(db, boss, plan_id, version, turn, edits, **kwargs)


def building(db, pid):  # noqa: F811
    """What a comparison must leave alone while version 1 builds."""
    p = plans.get(db, pid)
    return p["state"], p["rev"], plans.phase(db, pid), [(v["version"], v["state"]) for v in db.plan_versions(pid)]


BUILDING_1 = ("approved", 1, "building", [(1, "building")])


# -- part 1: compare -----------------------------------------------------------------------


@pytest.mark.parametrize("ended", [
    pytest.param(None, marks=pytest.mark.variant("the common case: the session is at work and only gets the message")),
    pytest.param("paused", marks=pytest.mark.variant("a message queued for a paused chat reaches nobody")),
    pytest.param("window closed", marks=pytest.mark.variant("review: a window that had just closed took the request")),
    pytest.param("removed", marks=pytest.mark.variant("an approved plan whose session is gone needs a new one")),
])
def test_compare_reaches_a_running_session_once_and_the_build_goes_on(db, worktree_session, monkeypatch, ended):  # noqa: F811
    root, plan_id = worktree_session
    build_version_1(db, plan_id)
    started = []

    def start_session(db_, repo_root, **kwargs):
        db_.add_agent(Agent("fresh", root.workspace_id, "supervisor", "claude", None, "interactive", "idle", "%2",
                            None, time.time()))
        started.append(repo_root)
        return "fresh"

    monkeypatch.setattr(plan_ownership, "_start_session", start_session)
    monkeypatch.setattr(sessions, "pull_main", lambda *args: [])
    monkeypatch.setattr(agents, "flush", lambda *args: False)
    resumed = []
    monkeypatch.setattr(agents, "_launch", lambda db_, a, ws, **kw: (resumed.append(a.id), db_.set_status(a.id, "idle")))
    monkeypatch.setattr(plan_find, "_live", lambda db_, a: a.id == "fresh" or not ended or a.id in resumed)
    if ended and ended != "window closed":
        assert view._stopped_root(db, db.get_agent(root.id), set(), time.time() + 3600)
    if ended == "removed":
        db.delete_agent(root.id)
    owner = "fresh" if ended == "removed" else root.id
    before = len(messages(db, owner))
    with TestClient(build_app(TOKEN), headers=AUTH) as client:
        assert client.post(f"/v1/plans/{plan_id}/versions/1/compare", json={"turn": 7}).status_code == 409
        assert started == []                                    # a stale screen starts nothing
        first = client.post(f"/v1/plans/{plan_id}/versions/1/compare", json={"turn": 0})
        assert first.status_code == 200, first.text
        again = client.post(f"/v1/plans/{plan_id}/versions/1/compare", json={"turn": 0})

    assert (first.json()["changed"], again.json()["changed"]) == (True, False)
    assert first.json()["plan"]["comparison"]["state"] == "comparing"
    assert len(started) == (ended == "removed")
    assert resumed == ([root.id] if ended in ("paused", "window closed") else [])
    assert plans.get(db, plan_id)["root_id"] == owner and db.get_agent(owner).status == "idle"
    asked = messages(db, owner)[before:]
    assert sum(plan_id in m and "report_plan_differences" in m for m in asked) == 1
    assert building(db, plan_id) == BUILDING_1


@pytest.mark.variant("A compare requested by another supervisor must never be attributed to the person.")
def test_other_supervisors_compare_request_queues_a_system_notice(db, worktree_session, monkeypatch):  # noqa: F811
    root, plan_id = worktree_session
    build_version_1(db, plan_id)
    other = Agent("other", root.workspace_id, "supervisor", "claude", None, "interactive", "idle", "%5",
                  None, time.time())
    db.add_agent(other)
    monkeypatch.setattr(plan_find, "_live", lambda *args: True)
    monkeypatch.setattr(agents, "flush", lambda *args: False)
    assert plan_as_built.compare(db, plan_id, 1, 0, supervisor=other)["changed"]
    assert db.conn.execute("SELECT i.sender_id FROM inbox i JOIN plan_messages p ON p.message_id=i.id "
                           "WHERE p.plan_id=? ORDER BY i.id DESC LIMIT 1", (plan_id,)).fetchone()["sender_id"] is None


@pytest.mark.parametrize("stopped", [
    pytest.param(False, marks=pytest.mark.variant("Send back's one-open-plan rule would refuse a running session")),
    pytest.param(True, marks=pytest.mark.variant("Send back's one-open-plan rule would replace a paused session")),
])
def test_compare_goes_to_the_plans_session_while_it_has_another_open_plan(db, worktree_session, monkeypatch,  # noqa: F811
                                                                          stopped):
    root, plan_id = worktree_session
    monkeypatch.setattr(plan_ownership, "_start_session", lambda *args: pytest.fail("a session was started"))
    monkeypatch.setattr(plan_find, "_live", lambda db_, owner: not stopped)
    monkeypatch.setattr(sessions, "pull_main", lambda *args: [])
    build_version_1(db, plan_id)
    visual_offers.person_spoke(db, root, "Make a planning doc.")
    other = plans.propose(db, root, "# Newer plan\n\n## Goal\n\nSomething else.", plan_id=waiting_draft(db))["id"]
    if stopped:
        assert view._stopped_root(db, db.get_agent(root.id), set(), time.time() + 3600)
    compared(db, plan_id, "comparing")          # the session's turn: the reader says whether it is running
    assert plans.to_dto(db, plans.get(db, plan_id))["comparison"]["session_stopped"] is stopped
    got = plan_reattach.working_session(db, plan_id, task="Compare", reopens=False)
    assert got == (root.id, "continued" if stopped else "running") and db.get_agent(root.id).status == "idle"
    assert building(db, plan_id) == BUILDING_1 and plans.get(db, other)["state"] == "open"


def test_compare_turn_of_a_plan_reads_when_tmux_cant_say_whether_its_session_runs(app, db, pid, session,  # noqa: F811
                                                                                  monkeypatch):
    build_version_1(db, pid)
    compared(db, pid, "comparing")
    db.update_agent(session[0].id, status="failed")     # so its chat has to be asked about

    def unknown(*args):
        raise ServiceError("busy", "Couldn't determine whether the supervisor is live.", 503)
    monkeypatch.setattr(plan_find, "_live", unknown)

    got = app.get(f"/v1/plans/{pid}")
    assert got.status_code == 200, got.text
    assert got.json()["comparison"]["session_stopped"] is False


def test_compare_reports_update_by_id_and_keep_the_persons_choices(db, pid, session, code):  # noqa: F811
    boss, _ = session
    build_version_1(db, pid)
    before, head = code(), code()
    compared(db, pid, "comparing", [("kept", "accepted"), ("done", "to_fix"), ("still", "to_fix")], commit=before)

    with pytest.raises(ServiceError) as moved:                  # it read the code before the last commit
        plan_as_built.report(db, boss, pid, 1, before, [difference("done", fixed=True)])
    assert moved.value.code == "code_moved" and states(db, pid)["done"] == ("to_fix", "fix")

    first = plan_as_built.report(db, boss, pid, 1, head, [difference("done", fixed=True), difference("new")])
    assert comparison(db, pid)["commit_sha"] == head
    # One the person sent back and the report leaves out is not dropped, and it is still the session's turn.
    assert first["unanswered"] == ["still"] and comparison(db, pid)["state"] == "comparing"
    assert states(db, pid) == {"kept": ("accepted", "accept"), "done": ("fixed", "fix"), "still": ("to_fix", "fix"),
                               "new": ("open", None)}
    # What the person accepted is what they read: other text can't take its place.
    with pytest.raises(ServiceError) as swapped:
        plan_as_built.report(db, boss, pid, 1, head, [difference("kept", code_does="No files."), difference("still")])
    assert swapped.value.code == "already_accepted" and states(db, pid)["still"] == ("to_fix", "fix")

    plan_as_built.report(db, boss, pid, 1, head, [difference("still", code_does="Three files.")])
    assert states(db, pid)["still"] == ("open", "fix")          # it came back, with what they had asked for
    assert comparison(db, pid)["state"] == "review" and comparison(db, pid)["turn"] > 2

    # A fixed one goes by what the session says of it now, whatever its words.
    plan_as_built.report(db, boss, pid, 1, head, [difference("done", code_does="One file.", fixed=True)])
    assert states(db, pid)["done"] == ("fixed", "fix")
    plan_as_built.report(db, boss, pid, 1, head, [difference("done")])
    assert states(db, pid)["done"] == ("open", "fix")


def test_compare_report_while_updating_gives_a_new_difference_to_the_person(db, pid, session, code):  # noqa: F811
    boss, _ = session
    build_version_1(db, pid)
    head = code()
    compared(db, pid, "updating", [("a", "accepted")], commit=head)
    plan_as_built.report(db, boss, pid, 1, head, [difference("late")])
    assert comparison(db, pid)["state"] == "review"             # no update over something they never saw


def test_compare_again_drops_the_held_text(db, pid, session):  # noqa: F811
    build_version_1(db, pid)
    compared(db, pid, "proposed", [("a", "accepted")])
    with db.tx() as c:
        c.execute("INSERT INTO plan_revisions (plan_id, rev, author, source, lede, sections, markdown, decisions,"
                  " split, changed, created_at) VALUES (?,2,'boss','as_built','','[]','','[]','[]','[]',1)", (pid,))
        c.execute("UPDATE plan_comparisons SET as_built_rev=2, as_built_by='boss' WHERE plan_id=?", (pid,))

    plan_as_built.compare(db, pid, 1, 2, approval=PERSON_IN_APP)

    held = db.conn.execute("SELECT discarded_at FROM plan_revisions WHERE plan_id=? AND rev=2", (pid,)).fetchone()
    assert held["discarded_at"] is not None and comparison(db, pid)["as_built_rev"] is None


# -- part 2: review ------------------------------------------------------------------------


def test_review_sends_the_persons_choices_and_only_theirs(db, pid, session):  # noqa: F811
    boss, _ = session
    build_version_1(db, pid)
    compared(db, pid, "review", [("a", "open"), ("b", "open")])
    before = len(messages(db, boss.id))
    fix_a = {"id": "a", "choice": "fix", "note": "Keep it in one file."}

    refused = {}
    for name, turn, choices, approval in [("agent", 2, [fix_a, {"id": "b", "choice": "accept"}], None),
                                          ("old screen", 1, [fix_a, {"id": "b", "choice": "accept"}], PERSON_IN_APP),
                                          ("half", 2, [fix_a], PERSON_IN_APP)]:
        with pytest.raises(ServiceError) as e:
            plan_as_built.choose(db, pid, 1, turn, choices, approval=approval)
        refused[name] = e.value.code
    assert refused == {"agent": "forbidden", "old screen": "stale", "half": "unreviewed"}
    assert states(db, pid) == {"a": ("open", None), "b": ("open", None)}

    plan_as_built.choose(db, pid, 1, 2, [fix_a, {"id": "b", "choice": "accept"}], approval=PERSON_IN_APP)
    assert states(db, pid) == {"a": ("to_fix", "fix"), "b": ("accepted", "accept")}
    assert comparison(db, pid)["state"] == "comparing"
    [told] = messages(db, boss.id)[before:]
    assert "Keep it in one file." in told and "a: two files." in told and "b: two files." not in told
    assert db.conn.execute("SELECT sender_id FROM inbox WHERE agent_id=? AND body=?",
                           (boss.id, told)).fetchone()["sender_id"] == PERSON_SENDER
    assert building(db, pid) == BUILDING_1


@pytest.mark.variant("with nothing to fix the same press starts the update")
def test_review_that_accepts_everything_starts_the_update(db, pid, session, code):  # noqa: F811
    boss, _ = session
    build_version_1(db, pid)
    compared(db, pid, "review", [("a", "open")], commit=code())
    before = len(messages(db, boss.id))
    plan_as_built.choose(db, pid, 1, 2, [{"id": "a", "choice": "accept"}], approval=PERSON_IN_APP)
    assert states(db, pid) == {"a": ("accepted", "accept")}
    assert (comparison(db, pid)["state"], comparison(db, pid)["turn"]) == ("updating", 3)
    [told] = messages(db, boss.id)[before:]
    assert "propose_as_built" in told
    assert building(db, pid) == BUILDING_1


# -- part 3: update ------------------------------------------------------------------------


EDITS = [{"op": "lede", "markdown": "As the code has it: two files."}]       # more than was accepted: read first
GOALS = {"op": "replace", "id": "goals", "markdown": "Presets per org, in two files."}     # what was accepted


def events(db, pid):  # noqa: F811
    return [e["id"] for e in plan_docs.timeline(db, pid)["events"]]


@pytest.mark.parametrize("edits, made", [
    pytest.param([GOALS], 2, id="only-what-was-accepted",
                 marks=pytest.mark.variant("an eligible text must not wait for a second approval")),
    pytest.param([GOALS, {"op": "replace", "id": "risks", "markdown": "Two files to keep in step."}], None,
                 id="another-section-changed", marks=pytest.mark.variant("a change nobody accepted is read first")),
    pytest.param([GOALS, {"op": "add", "id": "files", "title": "Files", "markdown": "Two."}], None,
                 id="a-section-added", marks=pytest.mark.variant("an accepted extra must not vouch for a new section")),
    pytest.param([{**GOALS, "title": "Renamed"}], None, id="the-accepted-section-renamed",
                 marks=pytest.mark.variant("review: accepting a difference in the text vouched for a new name")),
    pytest.param([{"op": "remove", "id": "goals"}], None, id="the-accepted-section-removed",
                 marks=pytest.mark.variant("review: accepting a difference in the text vouched for removing it")),
])
def test_update_is_made_current_only_when_it_changes_nothing_else(db, pid, session, code, edits, made):  # noqa: F811
    boss, _ = session
    build_version_1(db, pid)
    compared(db, pid, "updating", [("a", "accepted")], commit=code())
    with db.tx() as c:          # an accepted extra has no section, so it vouches for no new one
        c.execute("INSERT INTO plan_differences (plan_id, version, id, section, kind, plan_says, code_does, refs, state,"
                  " choice, reported_at) VALUES (?,1,'x',NULL,'extra','','A second file.','[\"src/presets.py\"]',"
                  "'accepted','accept',2)", (pid,))

    got = send_text(db, boss, pid, 1, edits, now=40.0)

    assert got["version"] == made
    assert comparison(db, pid)["state"] == ("done" if made else "proposed")
    assert (f"as_built:{got['rev']}" in events(db, pid)) == (made is not None)
    assert (f"verdict:{got['rev']}" in events(db, pid)) == (made is not None)
    assert plans.get(db, pid)["rev"] == (got["rev"] if made else 1)
    if made:
        v = plan_docs.version_dto(db, pid, made)
        assert (v["approved_by"], v["approved_at"], v["as_built_by"]) == ("person", 40.0, boss.id)
        assert building(db, pid)[1:3] == (got["rev"], "building")
    else:
        assert building(db, pid) == BUILDING_1


@pytest.mark.parametrize("found", [
    pytest.param([], marks=pytest.mark.variant("nothing differed")),
    pytest.param([("a", "fixed")], marks=pytest.mark.variant("everything that differed was fixed")),
])
def test_update_has_nothing_to_do_when_the_code_matches_the_plan(db, pid, session, code, found):  # noqa: F811
    boss, started = session
    build_version_1(db, pid)
    compared(db, pid, "review", found, commit=code())
    before = len(messages(db, boss.id))
    with pytest.raises(ServiceError) as e:
        plan_as_built.ask_for_update(db, pid, 1, 2, approval=PERSON_IN_APP)
    assert e.value.code == "nothing_to_update" and comparison(db, pid)["state"] == "review"
    assert len(messages(db, boss.id)) == before and started == []


@pytest.mark.parametrize("left", [
    pytest.param("open", marks=pytest.mark.variant("a difference the person hasn't reviewed")),
    pytest.param("to_fix", marks=pytest.mark.variant("a difference still to fix")),
])
def test_update_is_refused_while_a_difference_is_unsettled(db, pid, left):  # noqa: F811
    build_version_1(db, pid)
    compared(db, pid, "review", [("a", "accepted"), ("b", left)])
    with pytest.raises(ServiceError) as e:
        plan_as_built.ask_for_update(db, pid, 1, 2, approval=PERSON_IN_APP)
    assert e.value.code == "unsettled" and comparison(db, pid)["state"] == "review"


def test_update_holds_the_text_until_the_person_approves_it_as_the_next_version(db, pid, session, code):  # noqa: F811
    boss, started = session
    build_version_1(db, pid)
    db.conn.execute("UPDATE plan_versions SET state='shipped', shipped_at=5 WHERE plan_id=?", (pid,))
    db.conn.commit()
    approved = plan_docs.revision(db, pid, 1)
    compared(db, pid, "updating", [("a", "accepted")], commit=code())
    before = len(messages(db, boss.id))

    head = code()                                       # the code moves before the text is sent
    with pytest.raises(ServiceError) as moved:
        send_text(db, boss, pid, 1, EDITS)
    assert moved.value.code == "code_moved" and comparison(db, pid)["as_built_rev"] is None
    plan_as_built.report(db, boss, pid, 1, head, [])    # checked again: nothing for the person to review
    assert (comparison(db, pid)["state"], comparison(db, pid)["commit_sha"]) == ("updating", head)

    first = send_text(db, boss, pid, 1, [{"op": "lede", "markdown": "Not quite."}])
    held = send_text(db, boss, pid, 1, EDITS)          # written again: the first one is dropped
    shown = plan_as_built.changes(db, pid, 1)
    assert shown["revision"]["rev"] == held["rev"] and shown["previous"]["rev"] == 1
    assert [c["section"] for c in shown["changes"]] == [plan_docs.LEDE]
    # Held, not current: the plan is still version 1, with no draft, and its history doesn't show the text.
    dto = plans.to_dto(db, plans.get(db, pid))
    assert (dto["rev"], dto["phase"], [v["version"] for v in dto["versions"]]) == (1, "shipped", [1])
    assert [r["rev"] for r in dto["revisions"]] == [1]
    assert shared_docs.to_save(db, pid) == 1                    # what the Library shows as current

    with pytest.raises(ServiceError) as agent:
        plan_as_built.approve(db, pid, 1, dto["comparison"]["turn"], approval=None)
    assert agent.value.code == "forbidden"
    turn = dto["comparison"]["turn"]
    code()                                                      # moving now doesn't change what was checked
    made = plan_as_built.approve(db, pid, 1, turn, approval=PERSON_IN_APP, now=50.0)
    again = plan_as_built.approve(db, pid, 1, turn, approval=PERSON_IN_APP, now=60.0)
    assert (made, again) == ({"version": 2, "changed": True}, {"version": 2, "changed": False})
    assert f"verdict:{held['rev']}" in events(db, pid) and f"as_built:{held['rev']}" not in events(db, pid)

    assert [(v["version"], v["rev"], v["state"], v["as_built_commit"], v["as_built_by"])
            for v in db.plan_versions(pid)] == [
        (1, 1, "archived", None, None), (2, held["rev"], "shipped", head, boss.id)]
    assert plan_docs.version_dto(db, pid, 2)["approved_at"] == 50.0
    assert shared_docs.to_save(db, pid) == held["rev"]
    p = plans.get(db, pid)
    assert (p["rev"], p["state"]) == (held["rev"], "approved")
    assert plan_docs.revision(db, pid)["lede"] == EDITS[0]["markdown"]
    assert (p["split"], p["decisions"]) == (approved["split"], approved["decisions"])
    assert plan_docs.version_dto(db, pid, 1)["lede"] == approved["lede"]        # the original stays readable
    assert first["rev"] != held["rev"] and started == []                        # nothing was released
    assert len(messages(db, boss.id)) == before
    # The dropped text is below the plan's revision now, and still no revision of it.
    assert [r["rev"] for r in plans.to_dto(db, p)["revisions"]] == [1, held["rev"]]
    assert plan_docs.comparison(db, pid, str(held["rev"]))["previous"]["rev"] == 1


@pytest.mark.parametrize("edits", [
    pytest.param(EDITS, id="approved", marks=pytest.mark.variant("approving as built must not ask for a Build")),
    pytest.param([GOALS], id="by-itself", marks=pytest.mark.variant("the automatic finish must release the hold too")),
])
def test_update_of_a_version_nobody_built_needs_no_build_after_it(db, pid, session, code, edits):  # noqa: F811
    boss, started = session
    for brief in ("build the schema", "build the UI"):
        asyncio.run(mcp_server.assign("developer", brief, **work(db)))
    keep, drop = sorted(db.list_tasks(state="pending"), key=lambda t: t.created_at)
    plans.approve_version(db, pid, plans.ask_for_approval(db, pid, 1, approval=PERSON_IN_APP)["version"],
                          approval=PERSON_IN_APP)
    compared(db, pid, "updating", [("a", "accepted")], commit=code())
    if send_text(db, boss, pid, 1, edits)["version"] is None:
        plan_as_built.approve(db, pid, 1, comparison(db, pid)["turn"], approval=PERSON_IN_APP)
    with pytest.raises(ServiceError) as e:
        plans.build(db, pid, 2, approval=PERSON_IN_APP)
    assert e.value.code == "as_built"
    assert [(v["state"], v["built_at"]) for v in db.plan_versions(pid)] == [("archived", None), ("approved", None)]

    # Nothing waits for a build that can't happen, and nothing held for it builds what exists.
    assert plans.holding(db, boss.id) is None and plans.phase(db, pid) == "approved"
    assert plans.library_progress(db, plans.get(db, pid))["as_built"]     # the Library says As built from this
    shared_docs._review_open(db, plan_docs._plan(db, pid))               # not building: it can still be shared
    assert tasks.sweep(db) == 0 and started == []
    said = messages(db, boss.id)[-1]
    assert keep.id in said and drop.id in said
    assert tasks.start_now(db, boss, keep.id).startswith("Started") and started == ["build the schema"]
    assert tasks.cancel(db, boss, drop.id).startswith("Cancelled")

    plans.start_draft(db, pid, author=plan_docs.PERSON)        # a draft given up leaves it as it was
    plans.discard_draft(db, pid, approval=PERSON_IN_APP)
    assert plans.holding(db, boss.id) is None and plans.phase(db, pid) == "approved"
    visual_offers.person_spoke(db, boss, "Make another planning doc.")
    assert plans.propose(db, boss, "# Next\n\n## Goal\n\nMore.", plan_id=waiting_draft(db))["id"] != pid


@pytest.mark.parametrize("marked", [
    pytest.param("before", marks=pytest.mark.variant("the update keeps a Shipped mark made on the version before it")),
    pytest.param("after", marks=pytest.mark.variant("an as-built version can be marked shipped by hand like any other")),
])
def test_shipped_mark_on_an_as_built_version_nobody_built_never_makes_it_a_build(db, pid, session, code, monkeypatch,  # noqa: F811
                                                                                marked):
    boss, _ = session
    plans.approve_version(db, pid, plans.ask_for_approval(db, pid, 1, approval=PERSON_IN_APP)["version"],
                          approval=PERSON_IN_APP)
    if marked == "before":
        plan_ownership.ship(db, pid, "shipped")
    compared(db, pid, "updating", [("a", "accepted")], commit=code())
    assert plan_as_built.propose(db, boss, pid, 1, 2, [GOALS])["version"] == 2
    if marked == "after":
        assert plans.phase(db, pid) == "approved"
        plan_ownership.ship(db, pid, "shipped")
    assert plans.phase(db, pid) == "shipped"
    plans.start_draft(db, pid, author=plan_docs.PERSON)        # a draft given up leaves the mark
    plans.discard_draft(db, pid, approval=PERSON_IN_APP)
    assert (plans.phase(db, pid), plans.holding(db, boss.id)) == ("shipped", None)

    monkeypatch.setattr(plan_ownership, "_started", lambda *args: True)     # held work the session started itself
    assert plan_ownership.ship(db, pid, "approved")["phase"] == "approved"
    with pytest.raises(ServiceError) as e:
        plans.build(db, pid, 2, approval=PERSON_IN_APP)
    assert e.value.code == "as_built"


def test_update_can_be_checked_again_when_the_code_moves_under_the_text(db, pid, session, code):  # noqa: F811
    boss, _ = session
    build_version_1(db, pid)
    checked = code()
    compared(db, pid, "updating", [("a", "accepted")], commit=checked)
    send_text(db, boss, pid, 1, EDITS)
    turn = comparison(db, pid)["turn"]
    with pytest.raises(ServiceError) as same:           # the code hasn't moved: the text stays with the person
        plan_as_built.report(db, boss, pid, 1, checked, [])
    assert same.value.code == "not_comparing" and comparison(db, pid)["state"] == "proposed"

    head = code()
    with pytest.raises(ServiceError) as moved:          # sent again, it says to report first
        send_text(db, boss, pid, 1, EDITS)
    assert moved.value.code == "code_moved"
    assert plan_as_built.report(db, boss, pid, 1, head, [])["state"] == "updating"
    row = comparison(db, pid)
    assert (row["as_built_rev"], row["commit_sha"]) == (None, head)
    with pytest.raises(ServiceError) as gone:           # the person's screen still shows the dropped text
        plan_as_built.approve(db, pid, 1, turn, approval=PERSON_IN_APP)
    assert gone.value.code == "not_proposed"
    assert send_text(db, boss, pid, 1, EDITS)["version"] is None


def test_update_is_dropped_when_a_normal_draft_starts_and_the_choices_stay(db, pid, session, code):  # noqa: F811
    boss, _ = session
    build_version_1(db, pid)
    compared(db, pid, "updating", [("a", "accepted")], commit=code())
    held = send_text(db, boss, pid, 1, EDITS)["rev"]
    turn = comparison(db, pid)["turn"]

    draft = plans.start_draft(db, pid, author=plan_docs.PERSON)
    assert draft["paused"] and draft["draft_rev"] > held
    assert comparison(db, pid)["state"] == "closed" and states(db, pid) == {"a": ("accepted", "accept")}
    with pytest.raises(ServiceError):
        plan_as_built.approve(db, pid, 1, turn, approval=PERSON_IN_APP)
    plans.discard_draft(db, pid, approval=PERSON_IN_APP)
    assert building(db, pid) == BUILDING_1
    assert [r["rev"] for r in plans.to_dto(db, plans.get(db, pid))["revisions"]][0] == 1


def test_update_asked_again_drops_the_text_and_passes_the_note_on(db, pid, session, code):  # noqa: F811
    boss, _ = session
    build_version_1(db, pid)
    compared(db, pid, "updating", [("a", "accepted")], commit=code())
    send_text(db, boss, pid, 1, EDITS)

    def again(note):
        return plan_as_built.ask_for_update(db, pid, 1, comparison(db, pid)["turn"], note, approval=PERSON_IN_APP)

    with pytest.raises(ServiceError) as blank:
        again(" ")
    assert blank.value.code == "invalid" and comparison(db, pid)["state"] == "proposed"
    seen = comparison(db, pid)["turn"]
    before = len(messages(db, boss.id))
    assert again("Name both files.")["changed"]
    [told] = messages(db, boss.id)[before:]
    assert "Name both files." in told and "a: two files." in told
    with pytest.raises(ServiceError) as gone:
        plan_as_built.changes(db, pid, 1)
    assert gone.value.code == "not_found" and comparison(db, pid)["state"] == "updating"

    with pytest.raises(ServiceError) as late:           # written before the session read the note
        plan_as_built.propose(db, boss, pid, 1, seen, [GOALS])
    assert late.value.code == "stale" and "Name both files." in late.value.message
    assert comparison(db, pid)["state"] == "updating" and building(db, pid) == BUILDING_1
    head = code()       # a report hands out the turn too, so it says what was asked as well
    told = plan_as_built.report(db, boss, pid, 1, head, [])
    assert (told["turn"], told["note"]) == (comparison(db, pid)["turn"], "Name both files.")
    assert plan_as_built.propose(db, boss, pid, 1, told["turn"], [GOALS])["version"] == 2


SUMMARY_EDIT = [{"op": "replace", "id": "summary", "markdown": "Workers run on two machines."}]


@pytest.mark.parametrize("case", [
    pytest.param("plain", marks=pytest.mark.variant("a live draft must not turn the text into suggestions")),
    pytest.param("lost", marks=pytest.mark.variant("a freeze whose answer is lost must not be sent twice")),
    pytest.param("newline", marks=pytest.mark.variant("the Library's text in another form is still the text before")),
    pytest.param("no overview", marks=pytest.mark.variant("the server makes no draft text for an empty one")),
    pytest.param("raced", marks=pytest.mark.variant("a teammate's words an older server froze with it must not be tried for ever")),
    pytest.param("unread", marks=pytest.mark.variant("a teammate's words the owner never read must not go out as built")),
    pytest.param("unread ask", marks=pytest.mark.variant("nor as an ordinary version, when the mark itself is refused")),
    pytest.param("refused", marks=pytest.mark.variant("a refused new draft must not abort the rest of the send")),
    pytest.param("older server", marks=pytest.mark.variant("a server without the as_built mark must still get it")),
])
def test_update_of_a_live_draft_plan_is_written_into_the_draft_and_frozen(db, parts, backend, session, code,  # noqa: F811
                                                                          monkeypatch, case):
    boss, _ = session
    plan_id, lib, net = parts
    monkeypatch.setattr(analysis_docs, "_session", lambda client=None, store=None: (net["client"], net["store"]))
    if case == "no overview":
        db.conn.execute("UPDATE plan_revisions SET lede='' WHERE plan_id=?", (plan_id,))
        db.conn.commit()
    build_version_1(db, plan_id)
    shared_docs.share(db, plan_id, TEAM, **net)
    if case == "newline":
        lib.content["sections"][0]["markdown"] += "\n"
    lib.open_draft()
    lib.frozen = lib.rev                                # version 1 is frozen out of the live draft
    monkeypatch.setattr(shared_docs, "relays", {DOC: Relay(lib)}, raising=False)
    lose, refuse, typed = [case in ("lost", "raced")], [case == "refused"], [case in ("raced", "unread", "unread ask")]

    lib.before_mark = case in ("older server", "raced")
    lib.seq = 5

    def freeze(form, headers):
        if refused := lib.mark(form):
            return refused
        if case == "unread ask" and "as_built" in form:
            return 409, {"error": "not_approved"}
        if typed.pop() if typed else False:             # typed after the draft was read, before the freeze
            lib.draft.insert("summary", 0, "Teammate. ")
            lib.seq += 1
        if form.get("seq", lib.seq) != lib.seq:
            return 409, {"error": "stale", "seq": lib.seq}
        lib.freeze()
        lib.as_built += [lib.rev] if form.get("as_built") else []
        if lose.pop() if lose else False:
            raise auth.AuthError("offline", code="network")
        return 200, lib.view()

    def new_draft(form, headers):
        if refuse.pop() if refuse else False:
            return 409, {"error": "stale"}
        lib.reopen()
        return 200, lib.view()

    backend.routes.update({f"POST {DESIGN}/draft": new_draft, f"POST {DESIGN}/freeze": freeze})
    shared_docs.sync(db, plan_id, **net)
    compared(db, plan_id, "updating", [("a", "accepted")], commit=code(), section="summary")
    with pytest.raises(ServiceError) as structure:      # a live draft takes section text only
        send_text(db, boss, plan_id, 1, [{"op": "remove", "id": "summary"}])
    assert structure.value.code == "live_sections" and comparison(db, plan_id)["state"] == "updating"

    assert send_text(db, boss, plan_id, 1, SUMMARY_EDIT)["version"] == 2
    rev, failed = plans.get(db, plan_id)["rev"], []
    for _ in range(4):
        try:
            shared_docs.sync(db, plan_id, **net)
        except (auth.AuthError, ServiceError, RuntimeError) as e:
            failed.append(type(e))                      # the lost answer: a later sync goes on from there

    if case.startswith("unread"):
        assert not failed and lib.as_built == [] and lib.draft.text("summary").startswith("Teammate. ")
        assert plans.get(db, plan_id)["rev"] == rev and lib.frozen is None
        lib.freeze()                                    # somebody freezes those words: still not this version
        shared_docs.sync(db, plan_id, **net)
        assert [v["library_rev"] for v in db.plan_versions(plan_id)][1] is None
        return
    assert failed == ([auth.AuthError] if case in ("lost", "raced") else [])
    older = lib.before_mark
    assert len(sent(backend, f"POST {DESIGN}/freeze")) == 1 + older and lib.frozen == lib.rev
    assert lib.as_built == ([] if older else [lib.rev])     # marked: its approvers are told, not asked
    held = lib.content["sections"][0]["markdown"]
    assert held == ("Teammate. " if case == "raced" else "") + SUMMARY_EDIT[0]["markdown"]
    assert not sent(backend, f"POST {DESIGN}/revisions") and not sent(backend, f"POST {DESIGN}/suggestions")
    assert plans.get(db, plan_id)["rev"] == rev         # the Library's copy never moved the plan back
    assert [(v["version"], v["library_rev"]) for v in db.plan_versions(plan_id)][1] == (2, lib.rev)
    if case == "raced":     # the plan here never had the teammate's words: the next update still gets there
        compared(db, plan_id, "updating", [("a", "accepted")], commit=code(), section="summary", version=2)
        again = [{**SUMMARY_EDIT[0], "markdown": "Workers run on three machines."}]
        assert send_text(db, boss, plan_id, 2, again)["version"] == 3
        for _ in range(4):
            shared_docs.sync(db, plan_id, **net)
        assert lib.content["sections"][0]["markdown"] == "Teammate. Workers run on three machines."
        assert [v["library_rev"] for v in db.plan_versions(plan_id)][2] == lib.rev == lib.frozen
    assert plans.start_draft(db, plan_id, author=plan_docs.PERSON)["started"]       # nothing left unsent


def test_update_of_a_shared_plan_tells_the_approvers_and_does_not_wait_for_them(db, parts, backend, session,  # noqa: F811
                                                                                code, monkeypatch):
    boss, _ = session
    plan_id, lib, net = parts
    monkeypatch.setattr(analysis_docs, "_session", lambda client=None, store=None: (net["client"], net["store"]))
    shared_docs.share(db, plan_id, TEAM, reviewers=[{"sub": "u_a", "required": True}], **net)
    v1 = plans.ask_for_approval(db, plan_id, 1, approval=PERSON_IN_APP)["version"]
    with pytest.raises(ServiceError) as unsigned:       # an ordinary version still needs its sign-offs
        plans.approve_version(db, plan_id, v1, approval=PERSON_IN_APP)
    assert unsigned.value.code == "gate_closed"
    lib.sign_offs.append({"rev": lib.rev, "sub": "u_a", "at": 9.0})
    shared_docs.sync(db, plan_id, **net)
    plans.approve_version(db, plan_id, v1, approval=PERSON_IN_APP)
    plans.build(db, plan_id, v1, approval=PERSON_IN_APP)
    compared(db, plan_id, "review", [("a", "open")], commit=code(), section="summary")
    plan_as_built.choose(db, plan_id, 1, 2, [{"id": "a", "choice": "accept"}], approval=PERSON_IN_APP)

    assert send_text(db, boss, plan_id, 1, SUMMARY_EDIT)["version"] == 2

    def gate():
        out = plans.to_dto(db, plans.get(db, plan_id))
        return out["version"]["version"], out["version"]["state"], out["gate"]["state"]

    assert gate() == (2, "building", "closed")          # nothing waits for u_a, Shipped included
    assert shared_docs.sync_open(db, **net) == 1        # the daemon's own pass takes an approved plan's version
    shared_docs.sync(db, plan_id, **net)
    assert gate() == (2, "building", "closed")
    assert lib.content["sections"][0]["markdown"] == SUMMARY_EDIT[0]["markdown"]
    assert [v["library_rev"] for v in db.plan_versions(plan_id)][1] == lib.rev
    assert lib.as_built == [lib.rev]                    # that version alone, not version 1
    [told] = sent(backend, f"POST {DESIGN}/comments")   # once, with what changed
    assert "Summary" in told["text"]

    lib.threads.append({"id": 50, "author": "u_a", "text": "Fine by me.", "kind": "comment", "rev": lib.rev,
                        "status": "open", "replies": [], "at": 11.0, "question": False,
                        "anchor": {"kind": "section", "section": "summary", "state": "current"}})
    shared_docs.sync(db, plan_id, **net)
    assert "Fine by me." in [t["text"] for t in plans.to_dto(db, plans.get(db, plan_id))["threads"]]


# -- all of it ------------------------------------------------------------------------------


@pytest.mark.parametrize("state, tool", [
    pytest.param("undelivered", "report_plan_differences", marks=pytest.mark.variant(
        "the request the first session hasn't had yet moves with the plan: a second one asks twice")),
    pytest.param("updating", "propose_as_built", marks=pytest.mark.variant(
        "the other request a session can be answering when its plan moves")),
    pytest.param("asking", "report_plan_differences", marks=pytest.mark.variant(
        "linked while Compare picks its session: the request went to the one that no longer has the plan")),
])
def test_linking_a_plan_mid_comparison_asks_the_session_it_moves_to(db, session, monkeypatch, state, tool):  # noqa: F811
    boss, _ = session
    pid = written_plan(db, boss, build=True)
    supervisor(db, boss, "other")
    if state == "asking":
        real = plan_reattach.working_session

        def then_linked(*args, **kwargs):
            working = real(*args, **kwargs)
            plan_ownership.link_session(db, pid, "other")
            return working

        monkeypatch.setattr(plan_reattach, "working_session", then_linked)
    if state in ("undelivered", "asking"):
        plan_as_built.compare(db, pid, 1, 0, approval=PERSON_IN_APP)
    else:
        compared(db, pid, state, [("a", "accepted")], commit="abc1234def")
    plan_ownership.link_session(db, pid, "other")
    assert len([m for m in messages(db, "other") if tool in m]) == 1
    plan_ownership.link_session(db, pid, "other")       # linked again: not asked twice
    assert len([m for m in messages(db, "other") if tool in m]) == 1


@pytest.mark.variant("the update made a second build claim, for a version nobody builds, and progress stopped")
def test_update_of_a_shared_plan_leaves_its_build_claim_and_progress_going(db, session, library, code,  # noqa: F811
                                                                           monkeypatch):
    boss, _ = session
    plan_id = built_here(db, boss)

    def claim():
        row = db.conn.execute("SELECT review FROM plan_shares WHERE plan_id=?", (plan_id,)).fetchone()
        return json.loads(row["review"])["build"]

    made = claim()
    updated_as_built(db, boss, plan_id, code())
    with db.tx() as c:      # the Library holds both versions: it was built from the first
        for version, rev in ((1, made["rev"]), (2, made["rev"] + 1)):
            c.execute("UPDATE plan_versions SET library_rev=? WHERE plan_id=? AND version=?", (rev, plan_id, version))
    monkeypatch.setattr(plan_ownership, "_key_missing", lambda *args, **kw: False)
    monkeypatch.setattr(plan_ownership, "share_repo_key", lambda *args, **kw: None)
    library.clear()
    plan_ownership.at_sync(db, plan_id, {"ownership": {"build": made}})
    assert "build" not in [call[1] for call in library]
    assert claim()["at"] == made["at"]

    # A card finished after the update counts for the build, in the split it was claimed with.
    with db.tx() as c:
        c.execute("INSERT INTO plan_card_completions (plan_id, version, worker_id, summary, completed_at, landed)"
                  " VALUES (?,2,'schema','Done',3,'abc')", (plan_id,))
    library.clear()
    assert plan_progress.publish_due(db, plan_id) is True
    assert library == [("PUT", "progress", {
        "claim": made["at"], "workers": [{"id": "schema", "state": "merged"}], "session": boss.id})]


@pytest.mark.variant("the parts, routes and tools must fit together")
def test_end_to_end_from_compare_to_the_as_built_version(app, db, pid, session, code):  # noqa: F811
    build_version_1(db, pid)

    def report(*found):
        commit = code()                                 # it commits, then checks the code there
        mcp_server.report_plan_differences(pid, 1, commit, [mcp_server.PlanDifference(**d) for d in found])
        return commit

    def press(path, **body):
        turn = (app.get(f"/v1/plans/{pid}").json()["comparison"] or {"turn": 0})["turn"]
        r = app.post(f"/v1/plans/{pid}/versions/1/{path}", json={"turn": turn, **body})
        assert r.status_code == 200, r.text
        return r.json()

    press("compare")
    report(difference("a"), difference("b"))
    press("compare/choices", choices=[{"id": "a", "choice": "fix"}, {"id": "b", "choice": "accept"}])
    checked = report(difference("a", fixed=True))
    assert press("as-built")["plan"]["comparison"]["state"] == "updating"
    mcp_server.propose_as_built(pid, 1, comparison(db, pid)["turn"], [mcp_server.PlanEdit(**GOALS)])    # no second approval

    plan = app.get(f"/v1/plans/{pid}").json()
    assert [(v["version"], v["state"], v["as_built"]) for v in plan["versions"]] == [
        (2, "building", True), (1, "archived", False)]
    made = plan["version"]
    assert (made["as_built_commit"], made["as_built_by"], made["approved_by"]) == (checked, "boss", "person")
    assert made["approved_at"] is not None
    assert (plan["phase"], plan["comparison"]) == ("building", None)     # version 2 hasn't been compared
    goals = {n: next(s for s in app.get(f"/v1/plans/{pid}/versions/{n}").json()["sections"] if s["id"] == "goals")
             for n in (1, 2)}
    assert goals[2]["markdown"] == GOALS["markdown"] != goals[1]["markdown"]


@pytest.mark.parametrize("work", [
    pytest.param("unmerged", marks=pytest.mark.variant("review: the default branch was compared and recorded as built")),
    pytest.param("deleted", marks=pytest.mark.variant("the branch went with the session: its commit is archived")),
    pytest.param("reused", marks=pytest.mark.variant("session branch names are taken again: the name leads to other work")),
    pytest.param("merged", marks=pytest.mark.variant("a merged plan is compared with the default branch as it is now")),
    pytest.param("merged elsewhere", marks=pytest.mark.variant("review: a PR merged into another branch counted as merged")),
    pytest.param("unknown", marks=pytest.mark.variant("with no record of the code, comparing would name a wrong commit")),
])
def test_compare_without_a_session_starts_from_the_code_the_plan_was_built_as(db, repo, worktree_session,  # noqa: F811
                                                                              monkeypatch, work):
    root, plan_id = worktree_session
    build_version_1(db, plan_id)
    monkeypatch.setattr(agents, "flush", lambda *args: False)
    monkeypatch.setattr(sessions, "launch", lambda db_, ws, **kw: launched(db_, ws))

    def launched(db_, ws):
        db_.add_agent(Agent("fresh", ws.id, "supervisor", "claude", None, "interactive", "idle", "%9", None, time.time()))
        return sessions.Started(db_.get_agent("fresh"), ws, False)

    def commit(message, parent, branch):
        blob = git.run(["hash-object", "-w", "--stdin"], str(repo), input=message).stdout.strip()
        files = git.out(["ls-tree", parent], str(repo)) + f"\n100644 blob {blob}\t{message}\n"
        tree = git.run(["mktree"], str(repo), input=files).stdout.strip()
        sha = git.out(["commit-tree", tree, "-p", parent, "-m", message], str(repo))
        git.run(["update-ref", f"refs/heads/{branch}", sha], str(repo))
        return sha

    built = commit("built", "main", "brindle/session")
    if work == "merged":
        built = commit("later", built, "main")
        git.run(["push", "-q", "origin", "main"], str(repo))
    if work == "merged elsewhere":
        git.run(["update-ref", "refs/heads/release", built], str(repo))
        db.conn.execute("INSERT INTO session_prs (root_id, branch, url, pushed_sha, opened_at, merged_at)"
                        " VALUES (?, 'brindle/session', 'https://example.com/pull/1', ?, 1, 2)", (root.id, built))
        db.conn.commit()
    if work == "deleted":
        disk.drop_branch(str(repo), "brindle/session", built)
    db.delete_agent(root.id)
    if work == "reused":
        commit("other", "main", "brindle/session")
        git.run(["update-ref", "refs/heads/kept", built], str(repo))
    if work == "unknown":
        db.conn.execute("DELETE FROM retained_plan_refs")
        db.conn.commit()

    if work == "unknown":
        with pytest.raises(ServiceError) as refused:
            plan_as_built.compare(db, plan_id, 1, 0, approval=PERSON_IN_APP)
        assert refused.value.code == "no_code" and db.get_agent("fresh") is None
        assert comparison(db, plan_id) is None
        return
    plan_as_built.compare(db, plan_id, 1, 0, approval=PERSON_IN_APP)
    assert plans.get(db, plan_id)["root_id"] == "fresh"
    assert git.head(db.get_workspace(db.get_agent("fresh").workspace_id).path) == built
