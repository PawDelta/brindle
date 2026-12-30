"""A local copy of a shared plan its person no longer owns (docs/design/plan-ownership/spec.md, w7):
the author's copy, once someone else owns the plan, becomes ``taken`` and cannot be built; a
build given up records the work done (F4); the owner's first sync; the author's picks (F1)."""

import json
import os
import subprocess
import sys
import time
from pathlib import Path
from time import monotonic
from types import SimpleNamespace

import pytest
from starlette.testclient import TestClient

from brindle import agents, git, plan_docs, plan_progress, plans, procs, signin_pause, spawn, visual_offers, visuals, workspaces
from brindle import plan_ownership as po
from brindle.approval_sources import PERSON_IN_APP
from brindle.daemon import lifecycle, routes_actions, routes_read
from brindle.daemon.app import build_app
from brindle.db import Agent, DB, Task
from brindle.pro import analysis_docs as ad
from brindle.pro import auth, credentials, license, local_library, shared_docs, shared_reader
from brindle.service.errors import ServiceError
from conftest import sh
from pro_fixtures import BASE, signing_key, token  # noqa: F401 - fixtures
from test_identity_isolation import ACME, OTHER, who  # noqa: F401 - who is a fixture
from test_plans import AUTH, DECISIONS, PLAN, TOKEN, _shared, session  # noqa: F401 - session is a fixture
from test_services import fake_docker  # noqa: F401 - a fixture
from plan_drafts import waiting_draft
from plan_drafts import waiting_draft

FIXTURES = Path(__file__).parent / "fixtures" / "plan_ownership"
SCHEMA = [{"id": "schema", "title": "Schema"}]


def ownership(name: str) -> dict:
    """The ownership block of a server reply fixture (``take``: Priya owns the plan)."""
    return json.loads((FIXTURES / f"{name}.reply.json").read_text())["body"]["ownership"]


def approved_shared_plan(db, boss, split=SCHEMA) -> str:
    """A plan written on this machine, approved here and linked to its Library document."""
    visual_offers.person_spoke(db, boss, "Make a planning doc.")
    pid = plans.propose(db, boss, PLAN, split=split, plan_id=waiting_draft(db))["id"]
    plans.decide(db, pid, 1, True, approval=PERSON_IN_APP)
    _shared(db, pid, {"rev": 1, "reviewers": [], "sign_offs": []})
    return pid


@pytest.mark.variant("session cleanup must keep a visual the written plan links to")
def test_kept_plan_keeps_linked_visuals(db, session):
    boss, _ = session
    html = "<p>Design sketch</p>"
    visual_offers.person_spoke(db, boss, "Show me the sketch.", typed=True)
    sketch = visuals.publish(db, boss, "Sketch", html, asked="Show me the sketch")["id"]
    visual_offers.person_spoke(db, boss, "Show me the draft.", typed=True)
    draft = visuals.publish(db, boss, "Draft", "<p>Draft</p>", asked="Show me the draft")["id"]
    visual_offers.person_spoke(db, boss, "Show me the notes.", typed=True)
    notes = visuals.publish(db, boss, "Notes", "<p>Notes</p>", asked="Show me the notes")["id"]

    visual_offers.person_spoke(db, boss, "Make a planning doc.")
    pid = plans.propose(db, boss, f"{PLAN}\n\n[Sketch](brindle://visual/{sketch})", plan_id=waiting_draft(db))["id"]
    plans.propose(db, boss, f"# Plan\n\nNotes ID: {notes}", plan_id=pid, sections=[
        {"title": "Draft", "kind": "mermaid", "markdown": "graph TD; A --> B",
         "caption": f"See brindle://visual/{draft}."},
    ])
    notes_page = visuals.page(db, notes, "1")

    db.delete_workspace(boss.workspace_id)

    assert plans.get(db, pid)["rev"] == 2
    assert visuals.page(db, sketch, "1").read_text() == html
    assert visuals.page(db, draft, "1").is_file()
    with pytest.raises(ServiceError) as exc:
        visuals.get(db, notes)
    assert exc.value.code == "not_found"
    assert not notes_page.exists()


def mine(block: dict) -> dict:
    """``block`` with this machine's account (the share's, ``me``) as its owner and builder."""
    me = {"id": "me", "name": "Me"}
    return {**block, "owner": {**block["owner"], **me},
            **({"build": {**block["build"], "by": me}} if block.get("build") else {})}


def built_here(db, boss, split=SCHEMA) -> str:
    """A shared plan this machine builds, under the claim the Library holds for it."""
    pid = approved_shared_plan(db, boss, split)
    plans.build(db, pid, 1, approval=PERSON_IN_APP)
    po.apply_ownership(db, pid, mine(ownership("build")))
    return pid


def test_kept_plan_other_account_refused(db, session, monkeypatch):
    from brindle.daemon.routes_visuals import plan_share
    from brindle.pro import doc_questions

    boss, _ = session
    account = SimpleNamespace(sub="author", features=())
    monkeypatch.setattr(license, "current", lambda **kwargs: account)
    monkeypatch.setattr(routes_read, "_own_docs", lambda *args, **kwargs: [])
    doc_questions.remember_session(db, boss)
    visual_offers.person_spoke(db, boss, "Show me the sketch.", typed=True)
    linked = visuals.publish(db, boss, "Sketch", "<p>Design sketch</p>", asked="Show me the sketch")["id"]
    visual_offers.person_spoke(db, boss, "Make a planning doc.")
    pid = plans.propose(db, boss, f"{PLAN}\n\n[Sketch](brindle://visual/{linked})", plan_id=waiting_draft(db))["id"]
    plans.decide(db, pid, 1, True, approval=PERSON_IN_APP)

    plan_path = f"/v1/plans/{pid}"
    kept_path = f"/v1/kept-visuals/{pid}"
    reads = [plan_path, f"{plan_path}/history", f"{plan_path}/versions/1",
             f"{plan_path}/revisions/1", f"{plan_path}/revisions/1/changes",
             f"/v1/sessions/{boss.id}/visuals", f"/v1/visuals/{pid}/r/1", kept_path, f"{kept_path}/html",
             f"/v1/visuals/{linked}/r/1", f"/v1/kept-visuals/{linked}", f"/v1/kept-visuals/{linked}/html"]
    question = {"rev": 1, "anchor": {"kind": "section", "section": "lede"},
                "text": "What led to this choice?", "question": True}

    with TestClient(build_app(TOKEN), headers=AUTH) as app:
        def listed():
            response = app.get("/v1/analysis-docs", params={"drafts": "true", "scope": "user"})
            return [doc["doc_id"] for doc in response.json()["docs"]]

        assert app.post(f"/v1/visuals/{pid}/keep", json={}).status_code == 200
        assert app.post(f"/v1/visuals/{linked}/keep", json={}).status_code == 200
        account.sub = "other"
        assert app.get(plan_path).status_code == 200  # live session rules
        assert app.get(f"/v1/visuals/{linked}/r/1").status_code == 200
        db.delete_workspace(boss.workspace_id)

        account.sub = "author"
        assert listed() == [pid]
        assert all(app.get(path).status_code == 200 for path in reads)
        asked = app.post(f"{plan_path}/comments", json=question)
        assert asked.status_code == 200
        thread_id = asked.json()["threads"][0]["id"]
        assert {visual["id"] for visual in app.get("/v1/kept-visuals").json()} == {pid, linked}

        account.sub = "other"
        leaked = listed()
        replies = {path: app.get(path) for path in reads}
        replies["question"] = app.post(f"{plan_path}/comments", json=question)
        replies["resolve"] = app.post(f"{plan_path}/threads/{thread_id}/resolve", json={})
        replies["ship"] = app.post(f"{plan_path}/ship", json={"to": "shipped"})
        assert (leaked, {path: response.status_code for path, response in replies.items()}) == (
            [], dict.fromkeys(replies, 404))
        assert all(response.json()["error"]["code"] == "not_found" for response in replies.values())
        assert db.conn.execute("SELECT status FROM plan_threads WHERE id=?", (thread_id,)).fetchone()[0] == "open"
        assert app.get("/v1/kept-visuals").json() == []
        scope = {"kind": "group", "id": "core"}
        for body in ({"scope": scope, "access": "comment", "only_if_exists": True}, {"scope": scope}):
            with pytest.raises(ServiceError) as denied:
                plan_share(db, {"id": pid}, body)
            assert denied.value.code == "not_found"
        with pytest.raises(ServiceError) as refused:
            doc_questions.ask_plan(db, pid, thread_id)
        assert refused.value.code == "not_found"
        account.sub = None
        assert app.get(plan_path).status_code == 404


@pytest.mark.parametrize("recorded", [pytest.param(False, marks=pytest.mark.variant(
    "a plan with no signed-out marker must still open for a signed-out reader")), True])
def test_kept_plan_written_signed_out_is_readable(db, session, who, monkeypatch, recorded):
    boss, _ = session
    account = SimpleNamespace(sub=None, features=())
    monkeypatch.setattr(license, "current", lambda **kwargs: account)
    monkeypatch.setattr(routes_read, "_own_docs", lambda *args, **kwargs: [])
    if recorded:
        monkeypatch.setattr(signin_pause, "_brindle_signed_in", lambda: False)
        signin_pause.record_launch(boss)
    visual_offers.person_spoke(db, boss, "Make a planning doc.")
    pid = plans.propose(db, boss, PLAN, plan_id=waiting_draft(db))["id"]
    db.delete_agent(boss.id)

    with TestClient(build_app(TOKEN), headers=AUTH) as app:
        path = f"/v1/plans/{pid}"
        assert app.get(path).status_code == 200
        docs = app.get("/v1/analysis-docs", params={"drafts": "true", "scope": "user"}).json()["docs"]
        assert [doc["doc_id"] for doc in docs] == [pid]

        account.sub = "same-claude-identity"
        if not recorded:
            assert app.get(path).status_code == 404
            return
        assert app.get(path).status_code == 200
        who.ident = OTHER
        assert boss.id in signin_pause._load()["unowned"]
        signin_pause.adopt(OTHER)
        assert boss.id not in signin_pause._load()["unowned"]
        assert app.get(path).status_code == 404
        who.ident = ACME
        assert app.get(path).status_code == 200


def test_kept_plan_list_checks_claude_identity_once(db, monkeypatch):
    db.conn.executemany(
        "INSERT INTO plans (id, root_id, rev, markdown, decisions, split, state, created_at, updated_at, owner)"
        " VALUES (?,?,1,'Plan','[]','[]','closed',1,1,'')", [("one", "first"), ("two", "second")],
    )
    monkeypatch.setattr(signin_pause, "recorded_identity", lambda root: ACME)
    checks = 0
    identity = ACME

    def check(provider, cache=False):
        nonlocal checks
        checks += 1
        if not cache or identity is None:
            return signin_pause.Check("undetermined"), False
        return signin_pause.Check("ok", ident=identity), False

    monkeypatch.setattr(signin_pause, "check", check)
    plan_ids = ["one", "two"]
    assert plans.hidden_kept_plans(db, plan_ids, account="reader") == set()
    assert checks == 1

    identity = None
    assert plans.hidden_kept_plans(db, plan_ids, account="reader") == set(plan_ids)
    assert checks == 2


@pytest.mark.parametrize("private_save", [pytest.param(True, marks=pytest.mark.variant(
    "a private save supplies the owner after the supervisor row is gone")), pytest.param(False, marks=pytest.mark.variant(
    "a share alone supplies the legacy owner when there is no private save"))])
def test_kept_plan_owner_migration_after_agent_removal(db, session, monkeypatch, private_save):
    boss, _ = session
    account = SimpleNamespace(sub="author", features=())
    monkeypatch.setattr(license, "current", lambda **kwargs: account)
    visual_offers.person_spoke(db, boss, "Make a planning doc.")
    pid = plans.propose(db, boss, PLAN, plan_id=waiting_draft(db))["id"]
    if private_save:
        db.conn.execute("INSERT INTO plan_library_saves (plan_id, owner) VALUES (?,?)", (pid, account.sub))
    _shared(db, pid, {"rev": 1, "reviewers": []})
    db.delete_agent(boss.id)
    # Databases from before plans.owner also predate the Inbox search triggers.
    trigger_names = "SELECT name FROM sqlite_master WHERE type='trigger' AND name GLOB 'inbox_related_*'"
    triggers = {row[0] for row in db.conn.execute(trigger_names)}
    for name in triggers:
        db.conn.execute(f'DROP TRIGGER "{name}"')
    db.conn.execute("DROP TABLE inbox_related_revision")
    db.conn.execute("ALTER TABLE plans DROP COLUMN owner")
    upgraded = DB(db.path)
    assert {row[0] for row in upgraded.conn.execute(trigger_names)} == triggers
    upgraded.conn.close()
    db.conn.execute("DELETE FROM plan_shares WHERE plan_id=?", (pid,))

    with TestClient(build_app(TOKEN), headers=AUTH) as app:
        account.sub = "author" if private_save else "me"
        assert app.get(f"/v1/plans/{pid}").status_code == 200
        account.sub = "me" if private_save else "author"
        assert app.get(f"/v1/plans/{pid}").status_code == 404


def test_authors_copy_cannot_be_built_once_someone_else_owns_the_plan(db, session):
    boss, started = session
    pid = approved_shared_plan(db, boss)
    po.apply_ownership(db, pid, ownership("take"))          # a sync learns Priya owns it now
    assert plans.get(db, pid)["state"] == po.TAKEN
    with pytest.raises(ServiceError):
        plans.build(db, pid, 1, approval=PERSON_IN_APP)
    with pytest.raises(ServiceError):
        plans.start_draft(db, pid, author="person")         # nor revised
    with pytest.raises(ServiceError):
        plans.cancel(db, pid, plans.get(db, pid)["rev"], person=True)     # nor withdrawn
    assert started == []


def test_library_hides_closed_drafts(db, session, monkeypatch):
    boss, _ = session
    visual_offers.person_spoke(db, boss, "Make a planning doc.")
    written = plans.propose(db, boss, PLAN, plan_id=waiting_draft(db))["id"]
    with db.tx() as c:
        c.execute("UPDATE plans SET state='closed' WHERE id=?", (written,))
    visual_offers.person_spoke(db, boss, "Make a planning doc.")
    empty = plans.begin(db, boss.id)
    with db.tx() as c:
        c.execute("UPDATE plans SET state='closed' WHERE id=?", (empty,))
    opened = plans.begin(db, boss.id, asked_at=time.time())
    saved = {"doc_id": "saved-empty", "source": {"kind": "goal", "ref": empty, "session": boss.id}}
    monkeypatch.setattr(routes_read, "_all_docs", lambda *a, **kw: [saved])

    with TestClient(build_app(TOKEN)) as app:
        result = app.get("/v1/analysis-docs?drafts=true", headers=AUTH)

    assert result.status_code == 200
    assert {doc["doc_id"] for doc in result.json()["docs"]} == {written, opened}


def test_a_sync_whose_send_fails_still_learns_the_plan_changed_hands(db, session, monkeypatch):
    boss, _ = session
    pid = approved_shared_plan(db, boss)
    monkeypatch.setattr(shared_docs, "_require_team", lambda store: type("Ent", (), {"sub": "me", "org_id": None}))
    monkeypatch.setattr(ad, "_session", lambda client, store: (client, store))
    monkeypatch.setattr(ad, "_call", lambda method, path, body=None, **kw: (
        200, {"rev": 1, "reviewers": [], "sign_offs": [], "ownership": ownership("take")}))

    def refused(*a, **kw):          # the Library won't take what this copy sends, on every pass
        raise ServiceError("library_refused", "refused", 409)
    monkeypatch.setattr(shared_docs, "_send", refused)
    with pytest.raises(ServiceError):
        shared_docs.sync(db, pid)
    assert plans.get(db, pid)["state"] == po.TAKEN


def test_authors_copy_comes_back_once_the_plan_is_handed_back(db, session, monkeypatch):
    boss, _ = session
    pid = approved_shared_plan(db, boss)
    po.apply_ownership(db, pid, ownership("take"))
    # Assigned back to this account: the background pass reads a taken copy's design (sync_open).
    monkeypatch.setattr(ad, "_call", lambda method, path, body=None, **kw: (
        200, {"rev": 1, "ownership": mine(ownership("take"))}))
    po.refresh_taken(db)
    assert plans.get(db, pid)["state"] == "open"            # the state it left
    assert plans.build(db, pid, 1, approval=PERSON_IN_APP)["started"]


@pytest.mark.variant("fails on base: an answer without the block (a sign-off's) dropped owner and build, "
                     "so progress lost its claim; the lines are covered, the kept values are checked only here")
def test_a_sync_keeps_the_ownership_block_it_last_read(db, session):
    boss, _ = session
    pid = approved_shared_plan(db, boss)
    shared_docs._remember(db, pid, {"rev": 1, "ownership": ownership("progress")})
    shared_docs._remember(db, pid, {"rev": 1})      # an answer without the block, as a sign-off's
    review = json.loads(db.conn.execute("SELECT review FROM plan_shares WHERE plan_id=?", (pid,)).fetchone()[0])
    assert plan_progress.claim_of(review) == ownership("progress")["build"]["at"]   # progress still has its claim


@pytest.mark.variant("F1, fails on base: the votes an approval casts (the pick, else the supervisor's) are "
                     "checked only here; other approvals of shared plans run the lines without looking at them")
@pytest.mark.parametrize("route", ["decide", "approve_version"])
def test_approving_a_shared_plan_casts_its_picks_as_the_authors_votes(db, session, monkeypatch, route):
    boss, _ = session
    monkeypatch.setattr(shared_docs, "sync", lambda db_, plan_id, **kw: None)
    visual_offers.person_spoke(db, boss, "Make a planning doc.")
    two = [*DECISIONS, {**DECISIONS[0], "id": "d2", "title": "Who edits them", "mine": "repo"}]
    pid = plans.propose(db, boss, PLAN, two, plan_id=waiting_draft(db))["id"]
    _shared(db, pid, {"rev": 1, "reviewers": [], "sign_offs": []})
    if route == "decide":
        plans.decide(db, pid, 1, True, picks={"d1": "repo"}, approval=PERSON_IN_APP)
    else:               # a frozen version approved in the app, on the vote the person cast on the doc
        db.conn.execute("INSERT INTO plan_votes (plan_id, decision_id, voter, option_id, rev, at)"
                        " VALUES (?, 'd1', ?, 'repo', 1, 1.0)", (pid, plan_docs.PERSON))
        plans.approve_version(db, pid, 1, approval=PERSON_IN_APP)
    # What the sync sends as votes (F1): the person's pick, and the supervisor's where they picked none.
    assert DECISIONS[0]["mine"] != "repo"
    assert plan_docs.confirmed(db, plans.get(db, pid)) == {"d1": "repo", "d2": "repo"}


class Crash(BaseException):
    """brindle stopping between two steps of a Release (not an error it handles)."""


def crashes(*a, **kw):
    """A step brindle ends at: no error handling of its own runs."""
    raise Crash


@pytest.fixture
def library(monkeypatch):
    """The Library's ownership routes, replayed from the contract fixtures; each call recorded.
    ``build`` and ``sync`` answer with this machine's account as the owner. As the server does, a
    release or assign of a build is refused 409 ``task_running`` while the last progress it took
    shows a worker working or in review, and 409 ``shipped`` once it shows every worker merged or
    cancelled and one merged."""
    calls, progress, held = [], {}, ["build"]
    assigned = ownership("assign")      # dated after the claim it follows here (the fixture's comes before it)
    assigned = {**assigned, "owner": {**assigned["owner"], "since": 1796000500},
                "assigned": {**assigned["assigned"], "at": 1796000500}}
    replies = {"release": ownership("release"), "assign": assigned, "build": mine(ownership("build")),
               "admin-release": ownership("admin-release"), "take": mine(ownership("take")),
               "sync": mine(ownership("sync")), "progress": mine(ownership("progress"))}

    def call(method, path, body=None, keys=None, **kw):
        tail = path.rsplit("/", 1)[1]
        calls.append((method, tail, body if not keys else {**(body or {}), **keys}))     # as it goes on the wire
        view = {"rev": 1, "reviewers": [], "policy_reviewers": [], "decisions": [
            {"id": d["id"], "confirmed": None} for d in DECISIONS]}
        if tail == "design":        # with the ownership as the last action left it
            return 200, {**view, "ownership": replies[held[-1]]}
        if tail == "votes":
            return 200, view
        if tail == "sign-offs":
            return 200, {**view, "sign_offs": [{"sub": "me", "rev": 1, "at": 5.0}]}
        if tail == "build" and ("POST", "sign-offs") not in [c[:2] for c in calls]:
            reply = json.loads((FIXTURES / "build.not_approved.json").read_text())   # its owner hasn't signed
            return reply["status"], reply["body"]
        if tail == "progress":
            progress.update(body)
        states = [w["state"] for w in progress.get("workers") or ()]
        if tail in ("release", "assign") and any(s in po.RUNNING for s in states):
            reply = json.loads((FIXTURES / f"{tail}.task_running.json").read_text())
            return reply["status"], reply["body"]
        if (tail in ("release", "assign") and states and "merged" in states
                and all(s in ("merged", "cancelled") for s in states)):     # the progress shipped the build
            reply = json.loads((FIXTURES / f"{tail}.shipped.json").read_text())
            return reply["status"], reply["body"]
        if tail == "build":     # the claim is of the revision asked for, and later answers show it
            for reply in replies.values():
                if reply.get("build"):
                    reply["build"] = {**reply["build"], "rev": body["rev"]}
        held.append(tail)
        return 200, {"ownership": replies[tail]}

    monkeypatch.setattr(ad, "_call", call)
    # Signed in, as the replayed Library's answers say: a build given up checks that before it stops anything.
    monkeypatch.setattr(po, "_signed_in_first", lambda client=None, store=None: "me")
    return calls


def taken_events(db, pid) -> int:
    return db.conn.execute("SELECT COUNT(*) FROM plan_history_events WHERE plan_id=? AND event_key LIKE 'taken:%'",
                           (pid,)).fetchone()[0]


def test_release_owner_switch_cannot_stop_retained_worker(db, session, library, checkout, monkeypatch):
    boss, _ = session
    pid = built_here(db, boss)
    worker = launch(db, pid, "schema", checkout)
    db.delete_agent(boss.id)
    monkeypatch.setattr(po, "_signed_in_first", lambda *args: "another")
    with pytest.raises(ServiceError):
        po.release(db, "doc", stop_workers=True)
    assert db.get_workspace(worker.id) and not library


@pytest.mark.variant("retained builds still check local work and send progress and handover details")
@pytest.mark.slow("three real worktrees, two merges and real pushes per row: ~1.7s alone, over 10s on the loaded check run")
@pytest.mark.parametrize("action", ["release", "assign", "draft_claim", "retain_ref"])
def test_board_can_give_up_a_retained_build(db, session, library, checkout, action):
    boss, _ = session
    pid = built_here(db, boss, [{"id": w, "title": w} for w in "abcd"])
    a, b, c = (launch(db, pid, w, checkout) for w in "abc")
    merge_and_clean_up(db, a, "a")
    if action == "retain_ref":
        sh("git push -q origin main:feature/foo", checkout)
    else:
        sh("git push -q origin main", checkout)
    sh(f"git push -q origin {c.branch}", checkout)
    merge_and_clean_up(db, b, "b")
    if action == "retain_ref":
        sh("git checkout -qb feature/foo", checkout)
        db.conn.execute("UPDATE workspaces SET branch='feature/foo' WHERE id=?", (boss.workspace_id,))
    assert plan_progress.publish_progress(db, pid)
    draft = action == "draft_claim"
    if draft:
        plans.start_draft(db, pid, author="person")
    db.delete_agent(boss.id)

    action = "assign" if action == "assign" else "release"
    give_up = po.assign if action == "assign" else po.release
    args = ("doc", "u_jon") if action == "assign" else ("doc",)
    with pytest.raises(ServiceError) as refused:
        give_up(db, *args, expected_owner="me")
    assert refused.value.code == po.TASK_RUNNING
    assert [call[:2] for call in library] == [("PUT", "progress")]
    workspaces.remove(db, db.get_workspace(c.id))
    with pytest.raises(ServiceError) as refused:
        give_up(db, *args, expected_owner="me")
    assert refused.value.code == po.UNPUSHED
    assert refused.value.to_json()["error"]["workers"] == ["b"]
    owner = give_up(db, *args, expected_owner="me", push=False)["ownership"]["owner"]
    assert (owner and owner["id"]) == ("u_jon" if action == "assign" else None)

    assert [call[:2] for call in library] == [("PUT", "progress"), ("PUT", "progress"), ("POST", action)]
    assert library[-1][2] == {**({"to": "u_jon"} if action == "assign" else {}), "expected_owner": "me",
                              "done": ["a"], "branches": [{"worker": "b", "name": b.branch, "pushed": False},
                                                          {"worker": "c", "name": c.branch, "pushed": True}]}
    assert plans.get(db, pid)["state"] == po.TAKEN
    assert taken_events(db, pid) == 1
    if draft:
        block = mine(ownership("take"))
        block["last_release"] = ownership("release")["last_release"]
        block["owner"]["since"] = block["last_release"]["at"] + 1
        po.apply_ownership(db, pid, block)
        # plans.get presents an orphaned open plan as closed too.
        assert db.conn.execute("SELECT state FROM plans WHERE id=?", (pid,)).fetchone()["state"] == "closed"


@pytest.mark.variant("an admin release of a kept build must not queue a message to the deleted supervisor (IntegrityError on the PR head)")
def test_admin_release_persists_on_retained_build_without_an_inbox(db, session, library):
    boss, _ = session
    pid = built_here(db, boss)
    db.delete_agent(boss.id)

    po.admin_release(db, "doc", "Previous builder left", expected_owner="me")

    review = shared_docs.link(db, pid)["review"]
    assert review["owner"] is None and review["build"] is None
    assert plans.get(db, pid)["state"] == po.TAKEN
    assert taken_events(db, pid) == 1


@pytest.mark.parametrize("ours,refused", [      # the revision this copy builds; the claim held is of 3
    pytest.param(4, False, marks=pytest.mark.variant(
        "the claim held is of an earlier version (this Build never reached the Library): its last report is still "
        "corrected, or every release is refused once the workers are stopped")),
    pytest.param(4, True, marks=pytest.mark.variant(
        "that report names a worker the earlier version lacks, so the Library refuses it: the smaller one must follow")),
    pytest.param(2, False, marks=pytest.mark.variant(
        "the claim is of a newer version, built from another copy: giving that up from here would record this "
        "copy's merged workers as done on it"))])
def test_a_release_under_another_versions_claim(db, session, library, checkout, monkeypatch, ours, refused):
    boss, _ = session
    pid = built_here(db, boss)
    worker = launch(db, pid, "schema", checkout)
    assert plan_progress.publish_progress(db, pid)
    library.clear()
    with db.tx() as c:
        c.execute("UPDATE plan_versions SET library_rev=? WHERE plan_id=?", (ours, pid))
    if ours == 2:
        with pytest.raises(ServiceError) as e:
            po.release(db, "doc", stop_workers=True, push=False)
        assert e.value.code == po.BUILT_ELSEWHERE and library == []
        assert db.get_workspace(worker.id) and plans.get(db, pid)["state"] == "approved"
        # That other copy is on this machine, and older: the board's Release is of it.
        with db.tx() as c:
            for table, key, change in (("plans", "id", {"created_at": 1}), ("plan_shares", "plan_id", {}),
                                       ("plan_versions", "plan_id", {"library_rev": 3})):
                copy = {**dict(c.execute(f"SELECT * FROM {table} WHERE {key}=?", (pid,)).fetchone()), **change,
                        key: "v_other"}
                c.execute(f"INSERT INTO {table} ({','.join(copy)}) VALUES ({','.join('?' * len(copy))})",
                          tuple(copy.values()))
        assert po._local(db, "doc") == "v_other"
        return
    replay = ad._call

    def refused_once(method, path, body=None, **kw):
        if method == "GET":
            return replay(method, path, body, **kw)
        monkeypatch.setattr(ad, "_call", replay)
        return 422, {"error": "invalid_request"}
    if refused:
        monkeypatch.setattr(ad, "_call", refused_once)
    po.release(db, "doc", stop_workers=True, push=False)
    assert [call[:2] for call in library] == [("GET", "design"), ("PUT", "progress"), ("POST", "release")]


@pytest.mark.parametrize("action,answer,code", [
    pytest.param("release", 3, po.BUILT_ELSEWHERE, marks=pytest.mark.variant(
        "only the Library knows another copy builds a newer version: judged by the stored claim, the worker was "
        "stopped and the release then refused")),
    pytest.param("assign", 3, po.BUILT_ELSEWHERE, marks=pytest.mark.variant("an assignment gives the build up too")),
    pytest.param("release", "claimed again", po.CONFLICT, marks=pytest.mark.variant(
        "released and built again on another computer at the same version: only the claim's time differs")),
    pytest.param("release", "in review", po.NOT_APPROVED, marks=pytest.mark.variant(
        "a newer version waits for approval: the server refuses the release whoever builds")),
    pytest.param("release", "released", po.CONFLICT, marks=pytest.mark.variant(
        "an admin released the build meanwhile: there is no claim left to compare versions with")),
    pytest.param("release", None, "upstream", marks=pytest.mark.variant(
        "the answer names no build: whose it is now is unknown, so nothing is stopped for it"))])
def test_a_build_moved_since_the_last_sync_stops_no_worker(db, session, library, checkout, monkeypatch, action,
                                                           answer, code):
    boss, _ = session
    pid = built_here(db, boss)
    worker = launch(db, pid, "schema", checkout)
    db.conn.execute("UPDATE plan_versions SET library_rev=2 WHERE plan_id=?", (pid,))
    db.conn.execute("UPDATE plan_shares SET review=json_set(review, '$.build.rev', 2) WHERE plan_id=?", (pid,))
    library.clear()
    replay = ad._call

    def moved(method, path, body=None, **kw):
        if not path.endswith("/design"):
            return replay(method, path, body, **kw)
        if answer is None:
            return 200, {}
        if answer == "released":
            return 200, {"ownership": ownership("admin-release")}
        block = mine(ownership("build"))
        if answer == "claimed again":
            return 200, {"ownership": {**block, "build": {**block["build"], "rev": 2, "at": block["build"]["at"] + 60}}}
        if answer == "in review":
            return 200, {"ownership": {**block, "build": {**block["build"], "rev": 2},
                                       "can": {**block["can"], "release": False}}}
        return 200, {"ownership": {**block, "build": {**block["build"], "rev": answer}}}

    monkeypatch.setattr(ad, "_call", moved)
    with pytest.raises(ServiceError) as e:
        if action == "release":
            po.release(db, "doc", stop_workers=True, push=False)
        else:
            po.assign(db, "doc", "u_priya", stop_workers=True, push=False)
    assert e.value.code == code and library == []
    assert db.get_workspace(worker.id) and [w["state"] for w in po._work(db, plans._row(db, pid))] == ["working"]


@pytest.mark.variant("the last report went out under the stored claim, so the Library went on showing the worker "
                     "running and refused the release; the lines run either way, only the claim sent differs")
def test_a_release_reports_under_the_claim_just_read(db, session, library, checkout, monkeypatch):
    """This copy's Build of the next version landed with its reply lost: the stopped worker's last report must go
    out under that claim, or the Library still holds one that shows it running and refuses the release."""
    boss, _ = session
    pid = built_here(db, boss)
    launch(db, pid, "schema", checkout)
    db.conn.execute("UPDATE plan_versions SET library_rev=2 WHERE plan_id=?", (pid,))
    db.conn.execute("UPDATE plan_shares SET review=json_set(review, '$.build.rev', 1) WHERE plan_id=?", (pid,))
    library.clear()
    replay, block = ad._call, mine(ownership("build"))
    block["build"] = {**block["build"], "rev": 2, "at": block["build"]["at"] + 60}
    monkeypatch.setattr(ad, "_call", lambda method, path, body=None, **kw: (
        (200, {"ownership": block}) if path.endswith("/design") else replay(method, path, body, **kw)))
    po.release(db, "doc", stop_workers=True, push=False)
    assert [body["claim"] for _, tail, body in library if tail == "progress"] == [block["build"]["at"]]


def test_an_admins_release_is_not_taken_for_an_earlier_press(db, session, library, checkout, monkeypatch):
    """An earlier press stopped one worker and never landed; an admin released the plan and another worker
    started: answering success would leave that one running."""
    boss, _ = session
    pid = built_here(db, boss, [{"id": w, "title": w} for w in "ab"])
    launch(db, pid, "a", checkout)
    replay = ad._call

    def unavailable(method, path, body=None, **kw):
        return replay(method, path, body, **kw) if path.endswith("/design") else (503, {})
    monkeypatch.setattr(ad, "_call", unavailable)
    with pytest.raises(ServiceError):
        po.release(db, "doc", stop_workers=True, push=False)
    running = launch(db, pid, "b", checkout)
    monkeypatch.setattr(ad, "_call", lambda method, path, body=None, **kw: (
        (200, {"ownership": ownership("admin-release")}) if path.endswith("/design") else replay(method, path, body, **kw)))
    with pytest.raises(ServiceError) as e:
        po.release(db, "doc", stop_workers=True, push=False)
    assert e.value.code == po.CONFLICT and db.get_workspace(running.id)


def test_a_release_that_already_landed_still_stops_a_worker_started_since(db, session, library, checkout, monkeypatch):
    """Its reply was lost and a worker started: the press again stops it, and the Library answers as a repeat."""
    boss, _ = session
    pid = built_here(db, boss)
    worker = launch(db, pid, "schema", checkout)
    replay, landed = ad._call, ownership("release")
    landed["last_release"]["by"] = {"id": "me", "name": "Me"}
    monkeypatch.setattr(ad, "_call", lambda method, path, body=None, **kw: (
        (200, {"ownership": landed}) if path.endswith("/design") else replay(method, path, body, **kw)))
    po.release(db, "doc", stop_workers=True, push=False)
    assert db.get_workspace(worker.id) is None and plans.get(db, pid)["state"] == po.TAKEN


@pytest.mark.variant("returning a taken plan has its own inbox write to the removed session")
def test_take_back_persists_on_retained_plan_without_an_inbox(db, session, library):
    boss, _ = session
    pid = approved_shared_plan(db, boss)
    po.apply_ownership(db, pid, ownership("take"))
    db.delete_agent(boss.id)

    po.take(db, "doc")

    assert shared_docs.link(db, pid)["review"]["owner"]["id"] == "me"
    assert plans.get(db, pid)["state"] == "closed"
    assert any(event["kind"] == po.RETURNED for event in plan_docs.timeline(db, pid)["events"])


def test_author_deletes_kept_plan(db, session, monkeypatch, token):
    boss, _ = session
    account = [None]
    identity = "claude org Acme (org-1)"
    signed_in_as = [identity]
    monkeypatch.setattr(shared_docs, "account", lambda: account[0])
    monkeypatch.setattr(signin_pause, "check", lambda provider, cache=False: (
        signin_pause.Check("ok", ident=signed_in_as[0]), False))
    signin_pause._save({"identity": {boss.id: identity}})
    credentials.default_store().save({"base_url": BASE, "entitlement": token(sub="author", features=["analysis_docs"])})

    visual_offers.person_spoke(db, boss, "Show me the sketch.", typed=True)
    sketch = visuals.publish(db, boss, "Sketch", "<p>Sketch</p>", asked="Show me the sketch")["id"]
    visuals.keep(db, sketch)
    sketch_page = visuals.page(db, sketch, "1")
    kept_sketch = visuals.kept_page(db, sketch)
    visual_offers.person_spoke(db, boss, "Show me the diagram.", typed=True)
    diagram = visuals.publish(db, boss, "Diagram", "<p>Diagram</p>", asked="Show me the diagram")["id"]
    diagram_page = visuals.page(db, diagram, "1")

    visual_offers.person_spoke(db, boss, "Make a planning doc.")
    first = plans.propose(db, boss, f"{PLAN}\n\n[Diagram](brindle://visual/{diagram})", plan_id=waiting_draft(db))["id"]
    plans.close_with_session(db, boss.id)
    account[0] = "author"
    visual_offers.person_spoke(db, boss, "Make a planning doc.")
    pid = plans.propose(db, boss, f"{PLAN}\n\n[Sketch](brindle://visual/{sketch})"
                        f"\n\n[Diagram](brindle://visual/{diagram})", plan_id=waiting_draft(db))["id"]
    section = plan_docs.revision(db, pid, 1)["sections"][0]["id"]
    note = plan_docs.comment(db, pid, 1, {"kind": "section", "section": section}, "Keep this in the discussion.")
    plans.propose(db, boss, PLAN.replace("Presets per org.", "Presets per team."), plan_id=pid)
    visuals.keep(db, pid)
    pages = [visuals.page(db, pid, rev) for rev in ("1", "2")]
    kept = visuals.kept_page(db, pid)
    remote_id = "approval-record"
    owner = {"kind": "user", "id": "author"}
    remote = {remote_id: {"doc_id": remote_id, "scope": owner, "scopes": [owner],
                          "source": {"kind": "goal", "ref": pid, "session": boss.id}}}
    remote["earlier-copy"] = {**remote[remote_id], "doc_id": "earlier-copy"}
    refuse_delete = True

    def docs_api(method, path, **kwargs):
        if method == "GET" and path == "/analysis-docs":
            return {"docs": list(remote.values())}
        doc_id = path.rsplit("/", 1)[1]
        if doc_id not in remote:
            raise ServiceError("not_found", "No such document.", 404)
        if method == "GET":
            return remote[doc_id]
        if method == "DELETE":
            if refuse_delete:
                raise ServiceError("upstream", "The Library could not delete the document.", 502)
            del remote[doc_id]
            return {"deleted": doc_id}
        raise ValueError(f"Unexpected Library method {method}")

    monkeypatch.setattr(routes_actions, "docs_api", docs_api)
    monkeypatch.setattr(routes_read, "_all_docs", lambda *args, **kwargs: [*remote.values(), *local_library.listed()])
    local = local_library.add([{"name": "plan.md", "md": PLAN}],
                              {"kind": "goal", "ref": first, "session": boss.id})
    with db.tx() as c:
        c.execute("UPDATE plans SET state='approved', library_doc_id=? WHERE id=?", (remote_id, pid))
        c.execute("UPDATE plans SET state='approved' WHERE id=?", (first,))

    path = f"/v1/plans/{pid}"
    listing = "/v1/analysis-docs?drafts=true"
    with TestClient(build_app(TOKEN), headers=AUTH) as client:
        assert client.delete(path).status_code == 409
        db.delete_workspace(boss.workspace_id)
        assert all(page.is_file() for page in pages) and kept.is_file()
        assert sketch_page.is_file() and kept_sketch.is_file() and diagram_page.is_file()

        account[0] = "someone-else"
        assert client.get(path).status_code == 404
        assert client.delete(path).status_code == 403
        assert db.conn.execute("SELECT 1 FROM plans WHERE id=?", (pid,)).fetchone()
        assert all(d.get("kept_plan_id") != pid for d in client.get(listing).json()["docs"])

        account[0] = "author"
        signed_in_as[0] = "claude org Another org (org-2)"
        assert client.delete(path).json()["error"]["code"] == "locked"
        assert client.delete(f"/v1/plans/{first}").json()["error"]["code"] == "locked"
        signed_in_as[0] = identity
        with db.tx() as c:
            c.execute("INSERT INTO plan_shares (plan_id, doc_id, owner) VALUES (?,?,?)", (pid, remote_id, "author"))
        assert client.delete(path).json()["error"]["code"] == "shared_plan"
        assert all(d.get("kept_plan_id") != pid for d in client.get(listing).json()["docs"])
        with db.tx() as c:
            c.execute("DELETE FROM plan_shares WHERE plan_id=?", (pid,))

        assert any(d["doc_id"] == remote_id and d.get("kept_plan_id") == pid for d in client.get(listing).json()["docs"])
        assert client.delete(path).status_code == 502
        assert client.get(path).status_code == 200
        assert all(page.is_file() for page in pages) and kept.is_file()
        refuse_delete = False
        assert client.delete(path).status_code == 200
        assert client.get(path).status_code == 404
        assert {pid, remote_id, "earlier-copy"}.isdisjoint(d["doc_id"] for d in client.get(listing).json()["docs"])
        assert not any(page.exists() for page in pages) and not kept.exists()
        assert client.get(f"/v1/kept-visuals/{pid}").status_code == 404
        assert not sketch_page.exists() and not kept_sketch.exists()
        assert client.get(f"/v1/kept-visuals/{sketch}").status_code == 404
        assert not db.conn.execute("SELECT 1 FROM visuals WHERE id=?", (sketch,)).fetchone()
        assert diagram_page.is_file()
        assert not db.conn.execute("SELECT 1 FROM plan_revisions WHERE plan_id=?", (pid,)).fetchone()
        assert not db.conn.execute("SELECT 1 FROM plan_threads WHERE id=?", (note,)).fetchone()
        assert signin_pause.recorded_identity(boss.id) == identity

        assert any(d.get("kept_plan_id") == first for d in client.get(listing).json()["docs"])
        assert client.delete(f"/v1/plans/{first}").status_code == 200
        assert not diagram_page.exists()
        assert not db.conn.execute("SELECT 1 FROM visuals WHERE id=?", (diagram,)).fetchone()
        assert local_library.get(local["doc_id"]) is None
        assert client.get(listing).json()["docs"] == []
        assert signin_pause.recorded_identity(boss.id) is None


@pytest.mark.parametrize("copy", [
    pytest.param("mac", marks=pytest.mark.variant("a Mac-only approval record is deletable without a Library entitlement")),
    "none",
    "missing_server",
    pytest.param("unlinked_server", marks=pytest.mark.variant("an unanswered first save can leave an unlinked server copy")),
])
def test_author_deletes_kept_plan_with_an_unlinked_or_missing_copy(db, session, monkeypatch, copy):
    boss, _ = session
    account = SimpleNamespace(sub="author", org_id=None, in_grace=False,
                              features=[] if copy in ("mac", "none") else [ad.FEATURE])
    monkeypatch.setattr(license, "current", lambda **kwargs: account)
    visual_offers.person_spoke(db, boss, "Make a planning doc.")
    pid = plans.propose(db, boss, PLAN, plan_id=waiting_draft(db))["id"]
    local = None
    source = {"kind": "goal", "ref": pid, "session": boss.id}
    if copy in ("mac", "missing_server"):
        local = local_library.add([{"name": "plan.md", "md": PLAN}], source)
        if copy == "missing_server":
            local_library.update(local["doc_id"], server_id="removed")
    remote = {"unlinked": {"doc_id": "unlinked", "source": source}} if copy == "unlinked_server" else {}

    def server(method, path, body=None):
        if not account.features:
            raise AssertionError("An unentitled account can't call the Library server")
        path = path.split("?", 1)[0]
        if path == "/analysis-docs":
            return {"docs": list(remote.values())}
        doc_id = path.rsplit("/", 1)[1]
        if doc_id not in remote:
            raise ad.Refused("No such document.", status=404, code="not_found")
        if method == "DELETE":
            return remote.pop(doc_id)
        return remote[doc_id]

    monkeypatch.setattr(ad, "api", server)
    with db.tx() as c:
        c.execute("UPDATE plans SET state=?, library_doc_id=? WHERE id=?",
                  ("closed" if copy == "unlinked_server" else "approved",
                   "removed" if copy == "missing_server" else None, pid))
        c.execute("INSERT INTO plan_library_saves (plan_id, owner, claimed_at) VALUES (?,?,?)",
                  (pid, account.sub, 1.0 if copy == "unlinked_server" else None))
    db.delete_workspace(boss.workspace_id)

    with TestClient(build_app(TOKEN), headers=AUTH) as client:
        reply = client.delete(f"/v1/plans/{pid}")
        assert reply.status_code == 200, reply.json()

    assert not db.conn.execute("SELECT 1 FROM plans WHERE id=?", (pid,)).fetchone()
    assert remote == {}
    if local:
        assert local_library.get(local["doc_id"]) is None


@pytest.mark.variant("released on the server, never marked here (the recovery table's middle step): releasing "
                     "again must send the same request, which the server answers as a repeat, and mark it once")
def test_a_release_stopped_between_steps_is_finished_by_releasing_again(db, session, library, monkeypatch):
    boss, _ = session
    pid = built_here(db, boss)
    real = po.apply_ownership

    def crash_once(*a, **kw):
        monkeypatch.setattr(po, "apply_ownership", real)
        raise Crash
    monkeypatch.setattr(po, "apply_ownership", crash_once)
    with pytest.raises(Crash):
        po.release(db, "doc", "Half done.", expected_owner="me")
    po.release(db, "doc", "Half done.", expected_owner="me")
    assert plans.get(db, pid)["state"] == po.TAKEN and taken_events(db, pid) == 1
    # The owner the card showed goes with the work done, so a plan that changed hands is refused, not given up.
    assert library == [("POST", "release", {"note": "Half done.", "expected_owner": "me", "done": [],
                                            "branches": []})] * 2


GIT = "git -c user.name=t -c user.email=t@example.com"


@pytest.fixture
def checkout(session, tmp_path, monkeypatch):
    """The session's checkout (the session fixture's workspace: ``tmp_path`` on ``main``) as a
    real repository with an ``origin``; agents are stopped without a pane."""
    origin = tmp_path / "origin.git"
    sh(f"git init -q --bare -b main {origin} && git init -q -b main && echo origin.git >> .git/info/exclude", tmp_path)
    sh(f"{GIT} commit -q --allow-empty -m init && git remote add origin {origin} && git push -q -u origin main",
       tmp_path)
    monkeypatch.setattr(agents, "_stop", lambda db_, a: None)
    return tmp_path


def launch(db, pid: str, wid: str, root: Path):
    """Worker ``wid`` of plan ``pid`` as brindle starts one: its task given no branch, its own
    worktree on a branch made at launch, one commit there."""
    ws = workspaces.create(db, str(root), f"plan-{wid}", "main", fetch=False, run_setup=False).workspace
    sh(f"echo {wid} > {wid}.txt && git add -A && {GIT} commit -qm {wid}", Path(ws.path))
    db.add_agent(Agent(f"a_{wid}", ws.id, "developer", "claude", "boss", "assign", "processing", "%3", None,
                       time.time()))
    db.add_task(Task(f"t_{wid}", str(root), f"a_{wid}", "boss", "ws1", "developer", wid, "assign", 1, None, None,
                     None, None, "started", time.time()))
    db.conn.execute("INSERT INTO plan_tasks (plan_id, worker_id, task_id) VALUES (?,?,?)", (pid, wid, f"t_{wid}"))
    return ws


def merge_and_clean_up(db, ws, wid: str) -> None:
    """Worker ``wid``'s branch squash-merged into the session branch, then its workspace removed."""
    workspaces.merge_back(db, ws, squash=True)
    db.update_task(f"t_{wid}", state="merged")
    workspaces.remove(db, db.get_workspace(ws.id))


@pytest.mark.parametrize("push", [
    pytest.param(True, marks=pytest.mark.slow(
        "verifies real squash merges and pushes across three worker worktrees and a bare remote under parallel load")),
    pytest.param(False, marks=pytest.mark.variant(
        "released as unfinished: a squash merge not on the remote is sent as an unpushed branch, never as done")),
])
def test_a_build_given_up_records_only_merges_that_reached_the_remote(db, session, library, checkout, push):
    boss, _ = session
    pid = built_here(db, boss, [{"id": w, "title": w} for w in "abc"])
    a, b, c = (launch(db, pid, w, checkout) for w in "abc")
    merge_and_clean_up(db, a, "a")
    sh("git push -q origin main", checkout)             # worker a's squash commit reached the remote
    merge_and_clean_up(db, b, "b")                      # worker b's only on this machine's session branch
    sh(f"git push -q origin {c.branch}", checkout)
    workspaces.remove(db, db.get_workspace(c.id))       # worker c stopped from elsewhere: its branch stays
    assert [db.get_workspace(w.id) for w in (a, b, c)] == [None] * 3
    # Worker b's merge isn't on the remote: the release offers to push the session branch first.
    with pytest.raises(ServiceError) as e:
        po.release(db, "doc")
    assert (e.value.code, e.value.to_json()["error"]["workers"], library) == (po.UNPUSHED, ["b"], [])
    po.release(db, "doc", push=push)
    unfinished_b = [] if push else [{"worker": "b", "name": b.branch, "pushed": False}]
    assert library[-1][2] == {"done": ["a", "b"] if push else ["a"],
                              "branches": [*unfinished_b, {"worker": "c", "name": c.branch, "pushed": True}]}
    assert plans.get(db, pid)["state"] == po.TAKEN


def test_a_release_that_stops_a_worker_and_then_stops_names_its_branch_when_repeated(db, session, library,
                                                                                    checkout, monkeypatch):
    boss, _ = session
    pid = built_here(db, boss)
    ws = launch(db, pid, "schema", checkout)
    with pytest.raises(ServiceError) as e:
        po.release(db, "doc")
    assert e.value.code == po.TASK_RUNNING and library == [] and db.get_workspace(ws.id) is not None
    with pytest.raises(ServiceError) as e:      # an assign it can't send stops nothing
        po.assign(db, "doc", "", stop_workers=True)
    assert e.value.code == "invalid_request" and db.get_workspace(ws.id) is not None
    real = po._server

    def crash_once(*a, **kw):           # brindle stops after stopping the worker, before the release
        monkeypatch.setattr(po, "_server", real)
        raise Crash
    monkeypatch.setattr(po, "_server", crash_once)
    (Path(ws.path) / "wip.txt").write_text("half done\n")     # stopped mid-edit
    with pytest.raises(Crash):
        po.release(db, "doc", stop_workers=True)
    assert db.get_workspace(ws.id) is None and sh(f"git branch --list {ws.branch}", checkout)
    po.release(db, "doc")
    assert library[-1][2]["branches"] == [{"worker": "schema", "name": ws.branch, "pushed": False}]
    assert sh(f"git show {ws.branch}:wip.txt", checkout) == "half done"
    assert plans.get(db, pid)["state"] == po.TAKEN


@pytest.mark.parametrize("commit", [pytest.param("saved", marks=pytest.mark.variant(
    "one release, no repeat: an edit to a tracked file is saved beside an untracked one, and the reply names the "
    "worker in work_saved (the repeated release's test has only an untracked file and no reply)")),
    pytest.param("late", marks=pytest.mark.variant(
        "the worktree is clean while the worker still runs and it writes as it is stopped: the release must stop "
        "it before reading, not remove the workspace unforced and be refused 409 kept")),
    pytest.param("goals", marks=pytest.mark.variant(
        "an edit to a tracked .brindle/goals.md is the worker's: committed with the rest, not left uncommitted "
        "for the workspace's removal to refuse 409 kept"))])
def test_stopping_a_worker_with_uncommitted_edits_for_a_release_keeps_them_on_its_branch(db, session, library,
                                                                                        checkout, monkeypatch,
                                                                                        commit):
    boss, _ = session
    pid = built_here(db, boss)
    ws = launch(db, pid, "schema", checkout)
    if commit == "late":            # a live worker that writes its edit while it is being stopped
        monkeypatch.setattr(agents, "is_alive", lambda a: a.id == "a_schema")
        monkeypatch.setattr(agents, "_stop", lambda db_, a: (Path(ws.path) / "wip.txt").write_text("half done\n"))
    elif commit == "goals":
        sh(f"mkdir -p .brindle && echo goal > .brindle/goals.md && git add -f .brindle/goals.md && "
           f"{GIT} commit -qm goals", Path(ws.path))
        (Path(ws.path) / ".brindle" / "goals.md").write_text("goal, edited\n")
    else:
        (Path(ws.path) / "wip.txt").write_text("half done\n")   # untracked, as a worker stopped mid-edit leaves it
        (Path(ws.path) / "schema.txt").write_text("schema, edited\n")
    got = po.release(db, "doc", stop_workers=True)
    assert library[-1][1] == "release" and plans.get(db, pid)["state"] == po.TAKEN
    assert library[-1][2]["branches"] == [{"worker": "schema", "name": ws.branch, "pushed": False}]
    assert db.get_workspace(ws.id) is None
    assert (got["work_saved"], got["work_trashed"]) == (["schema"], [])
    assert sh(f"git log -1 --format=%B {ws.branch}", checkout).startswith(po.WIP_SUBJECT)
    if commit == "goals":
        assert sh(f"git show {ws.branch}:.brindle/goals.md", checkout) == "goal, edited"
        return
    assert sh(f"git show {ws.branch}:wip.txt", checkout) == "half done"
    if commit == "saved":
        assert sh(f"git show {ws.branch}:schema.txt", checkout) == "schema, edited"


def test_a_release_whose_wip_commit_is_refused_names_the_trash_entry_that_brings_the_edits_back(
        db, session, library, checkout):
    """A commit hook refuses the work-in-progress commit: the edits go to the trash with the worktree
    and the release still goes; the reply names the worker's trash entry, which restores them."""
    from brindle import trash

    boss, _ = session
    pid = built_here(db, boss)
    ws = launch(db, pid, "schema", checkout)
    hook = Path(ws.path) / sh("git rev-parse --git-path hooks", Path(ws.path)) / "pre-commit"
    hook.write_text("#!/bin/sh\nexit 1\n")      # in the hooks folder the worker's worktree uses
    hook.chmod(0o755)
    (Path(ws.path) / "wip.txt").write_text("half done\n")
    got = po.release(db, "doc", stop_workers=True)
    assert library[-1][1] == "release" and plans.get(db, pid)["state"] == po.TAKEN
    assert db.get_workspace(ws.id) is None and not Path(ws.path).exists()
    assert (got["work_saved"], got["work_trashed"]) == ([], ["schema"])
    [named] = got["work_trashed_entries"]
    assert named["worker"] == "schema"
    assert trash.restore(named["entry"]) == ws.path
    assert (Path(ws.path) / "wip.txt").read_text() == "half done\n"


@pytest.mark.parametrize("report", [pytest.param("sent", marks=pytest.mark.variant(
    "the report the first press sends must carry the stopped state: a report sent before the stop says "
    "working and is refused; the failing row's repeat reports after the stop either way")),
    pytest.param("fails once", marks=pytest.mark.variant(
    "the progress report before the release can't be sent: nothing is released, and releasing again finishes"))])
def test_a_release_that_stops_workers_reports_them_stopped_before_releasing(db, session, library, checkout,
                                                                           monkeypatch, report):
    boss, _ = session
    pid = built_here(db, boss)
    launch(db, pid, "schema", checkout)
    assert plan_progress.publish_progress(db, pid) is True      # the Library heard the worker is working
    if report == "fails once":
        replay = ad._call

        def offline_once(method, path, body=None, **kw):
            if path.endswith("/progress"):
                monkeypatch.setattr(ad, "_call", replay)
                raise auth.TransportError("no route", network=auth.NETWORK_OFFLINE)
            return replay(method, path, body, **kw)
        monkeypatch.setattr(ad, "_call", offline_once)
        with pytest.raises(ServiceError) as e:
            po.release(db, "doc", stop_workers=True)
        assert e.value.code == po.PROGRESS_UNSENT and "release" not in [c[1] for c in library]
        assert plans.get(db, pid)["state"] != po.TAKEN
    po.release(db, "doc", stop_workers=True)
    assert [c[1] for c in library][-2:] == ["progress", "release"]
    assert library[-2][2]["workers"] == [{"id": "schema", "state": "queued"}]   # unfinished, handed on
    assert plans.get(db, pid)["state"] == po.TAKEN


@pytest.mark.variant("one worker merged and the other stopped: reported cancelled, the Library ships the build and "
                     "refuses its release 409 shipped; with no worker merged a cancelled report ships nothing. "
                     "Then built here again: the card reads the newest copy, not the released one")
def test_stopping_the_last_worker_of_a_build_with_one_merged_releases_it_unshipped(db, session, library, checkout, monkeypatch):
    from brindle.pro import shared_docs

    monkeypatch.setattr(shared_docs, "account", lambda: "me")
    boss, _ = session
    pid = built_here(db, boss, [{"id": w, "title": w} for w in "ab"])
    a, b = launch(db, pid, "a", checkout), launch(db, pid, "b", checkout)
    merge_and_clean_up(db, a, "a")
    sh("git push -q origin main", checkout)
    assert plan_progress.publish_progress(db, pid) is True      # a merged, b working
    # Stopped to hand the build on, b is unfinished: a report saying it was cancelled would ship the build.
    po.release(db, "doc", stop_workers=True, push=False)
    assert library[-2][2]["workers"] == [{"id": "a", "state": "merged"}, {"id": "b", "state": "queued"}]
    assert library[-1][2]["done"] == ["a"]
    assert library[-1][2]["branches"] == [{"worker": "b", "name": b.branch, "pushed": False}]
    assert plans.get(db, pid)["state"] == po.TAKEN
    # Released, the card follows the Library (Approved, nobody's), not the merged task on this copy,
    # which keeps its own record of what merged.
    assert po.card_tasks(db, "doc") is None
    assert [t["state"] for t in plans.doc_tasks(db, "doc")] == ["merged", "queued"]
    # Built here again later: the card shows the new copy's build, not the released one's absence.
    view = {"rev": 3, "title": "Again", "markdown": PLAN, "ask": "Again.", "created_by": "u_maya",
            "decisions": [{**DECISIONS[0], "votes": {"repo": ["u_maya"]}}], "split": [{"id": w, "title": w} for w in "ab"]}
    po.import_plan(db, "doc", view, ownership("build"), root_id=boss.id)
    monkeypatch.setattr(shared_docs, "account", lambda: "u_priya")
    assert [t["state"] for t in po.card_tasks(db, "doc")] == ["queued", "queued"]


@pytest.mark.parametrize("action,dirty", [
    pytest.param(po.release, False, id="release", marks=pytest.mark.variant(
        "a release must count a card finished directly once its commit reached the remote")),
    pytest.param(po.assign, False, id="hand-over", marks=pytest.mark.variant(
        "assigning to another owner also hands on this build's direct work")),
    pytest.param(po.release, True, id="dirty-at-completion", marks=pytest.mark.variant(
        "direct completion refuses uncommitted work so its commit can be recorded after it is made")),
])
def test_handover_checks_direct_completion_reached_the_remote(db, session, library, checkout, action, dirty):
    from brindle.plan_completion import complete_plan_card

    boss, _ = session
    exclude = checkout / ".git/info/exclude"
    with exclude.open("a") as rules:
        rules.write("\n/brindle-home/\n")
    pid = built_here(db, boss, [{"id": w, "title": w} for w in "ab"])
    if dirty:
        (checkout / "direct.txt").write_text("Direct work\n")
        with pytest.raises(ServiceError) as refused:
            complete_plan_card(db, boss, pid, "a", 1, "Finished on the session branch.")
        assert refused.value.code == "dirty_checkout"
        assert not plans.direct_completions(db, pid)
        sh(f"git add direct.txt && {GIT} commit -qm direct-work", checkout)
    else:
        sh(f"{GIT} commit -q --allow-empty -m direct-work", checkout)
    complete_plan_card(db, boss, pid, "a", 1, "Finished on the session branch.")
    # Open a draft so the handover must still report against the built revision.
    plans.start_draft(db, pid, author="person")
    args = (db, "doc", "other") if action is po.assign else (db, "doc")

    with pytest.raises(ServiceError) as refused:
        action(*args)
    assert refused.value.code == po.UNPUSHED

    action(*args, push=True)
    assert library[-1][2]["done"] == ["a"]
    landed = db.conn.execute("SELECT landed FROM plan_card_completions WHERE plan_id=?", (pid,)).fetchone()[0]
    assert landed == git.head(checkout)


@pytest.mark.variant("stashing legacy direct work leaves a clean remote HEAD that must not count as done")
def test_release_keeps_stashed_direct_work_unfinished(db, session, library, checkout):
    boss, _ = session
    with (checkout / ".git/info/exclude").open("a") as rules:
        rules.write("\n/brindle-home/\n")
    pid = built_here(db, boss, [{"id": w, "title": w} for w in "ab"])
    (checkout / "direct.txt").write_text("Direct work\n")
    # Older versions accepted this completion while the work was still uncommitted.
    db.conn.execute("INSERT INTO plan_card_completions (plan_id, version, worker_id, summary, completed_at) "
                    "VALUES (?, 1, 'a', 'Finished locally', ?)", (pid, time.time()))
    sh(f"{GIT} stash push -qu", checkout)
    assert not git.dirty_files(checkout)
    assert git.head(checkout) == sh("git rev-parse origin/main", checkout)

    po.release(db, "doc")

    assert library[-1][1] == "release" and library[-1][2]["done"] == []
    assert db.conn.execute("SELECT landed FROM plan_card_completions WHERE plan_id=?", (pid,)).fetchone()[0] is None


@pytest.mark.variant("the worker whose own stop fails loses its mark too; the hand-back rows cover the ones stopped before it")
def test_a_release_whose_stop_fails_leaves_a_later_cancel_reading_as_one(db, session, library, checkout,
                                                                         monkeypatch):
    boss, _ = session
    pid = built_here(db, boss)
    launch(db, pid, "schema", checkout)

    def fails(db_, task, left):
        raise ServiceError("busy", "this task is starting", 409)
    monkeypatch.setattr(po, "_stop", fails)
    with pytest.raises(ServiceError):
        po.release(db, "doc", stop_workers=True)
    assert [c[1] for c in library] == ["design"]       # read, and nothing sent
    db.update_task("t_schema", state="cancelled")      # the person cancels it instead: no hand-over
    assert [w["state"] for w in plans._board(db, plans._row(db, pid))] == ["cancelled"]


@pytest.mark.parametrize("case", [
    "changed owner",
    "not a member",
    pytest.param("stale directory", marks=pytest.mark.variant(
        "the directory held expired: unknown, not a refusal, so the assign reaches the server")),
    pytest.param("other org's directory", marks=pytest.mark.variant(
        "the directory held is another org's: unknown, not a refusal, so the assign reaches the server")),
])
def test_a_build_given_up_that_the_server_would_refuse_is_refused_before_any_worker_stops(db, session, library,
                                                                                         checkout, case):
    boss, _ = session
    pid = built_here(db, boss)
    ws = launch(db, pid, "schema", checkout)
    if case == "changed owner":     # the card showed Jon, the block stored here says this account owns it
        with pytest.raises(ServiceError) as e:
            po.release(db, "doc", stop_workers=True, expected_owner="u_jon")
        assert e.value.code == po.CONFLICT
        assert library == [] and db.get_workspace(ws.id) is not None
        return
    db.conn.execute("UPDATE plan_shares SET org_id='org_1' WHERE plan_id=?", (pid,))
    daemon = build_app(TOKEN)
    cache = daemon.state.org_members        # as the people picker's read left it: Jon, and this account
    cache._key = ("https://library", "me", "org_2" if case == "other org's directory" else "org_1")
    cache._members = [{"sub": "u_jon", "email": ""}]
    cache._expires = monotonic() + (-1 if case == "stale directory" else 60)
    with TestClient(daemon, headers=AUTH) as app:
        got = app.post("/v1/library/designs/doc/ownership/assign",
                       json={"to": "u_gone", "stop_workers": True, "expected_owner": "me"})
    if case == "not a member":
        assert got.status_code == 404 and got.json()["error"]["code"] == po.NOT_FOUND
        assert library == [] and db.get_workspace(ws.id) is not None
        return
    assert got.status_code == 200 and library[-1][1] == "assign" and db.get_workspace(ws.id) is None


@pytest.mark.parametrize("answers", [
    pytest.param(["refused"], id="refused", marks=pytest.mark.variant(
        "one press, refused: the worker this request stopped itself is handed back (the repeat row's was stopped "
        "by an earlier press)")),
    pytest.param(["unreachable"], id="unreachable", marks=pytest.mark.variant(
        "the Library never answered: the stopped task stays handed on and nobody is told, since the assign is sent "
        "again (spec 5.3)")),
    pytest.param(["gateway error"], id="gateway error", marks=pytest.mark.variant(
        "a 504 from a gateway says nothing about the write, which may have landed: kept handed on, nobody told")),
    pytest.param(["unreachable", "refused"], id="unreachable then refused", marks=pytest.mark.variant(
        "sent again after it never reached the server, which then refuses it: the repeat stops nothing itself, yet "
        "the task stopped by the first press is handed back and the supervisor told")),
    pytest.param(["unreachable", "refused here"], id="unreachable then refused here", marks=pytest.mark.variant(
        "the repeat is refused on this machine (not a member), so nothing is sent: a hand-back wired only to the "
        "server's answer leaves the first press's task shown queued")),
    pytest.param(["not entitled"], id="not entitled", marks=pytest.mark.variant(
        "the entitlement lapsed after the stop: a 402 raised here, not the server's Refused, is still a definite "
        "answer")),
])
def test_an_assign_refused_after_the_stop_hands_the_stopped_tasks_back_and_tells_the_supervisor(
        db, session, library, checkout, monkeypatch, answers):
    boss, _ = session
    pid = built_here(db, boss)
    ws = launch(db, pid, "schema", checkout)
    replay, left = ad._call, list(answers)

    def assign_fails(method, path, body=None, **kw):
        if not path.endswith("/assign"):
            return replay(method, path, body, **kw)
        answer = left.pop(0)
        if answer == "unreachable":
            raise auth.TransportError("no route", network=auth.NETWORK_OFFLINE)
        if answer == "gateway error":
            return 504, {}
        if answer == "not entitled":
            raise ad.NotEntitled("The Library is unavailable on your current plan.")
        reply = json.loads((FIXTURES / "assign.not_found.json").read_text())
        return reply["status"], reply["body"]
    monkeypatch.setattr(ad, "_call", assign_fails)
    inbox = "SELECT body FROM inbox WHERE agent_id=? ORDER BY id"
    before = len(db.conn.execute(inbox, (boss.id,)).fetchall())
    for answer in answers:
        members = {"me"} if answer == "refused here" else None
        with pytest.raises(ServiceError) as e:
            po.assign(db, "doc", "u_gone", stop_workers=True, expected_owner="me", members=members)
    assert db.get_workspace(ws.id) is None and sh(f"git branch --list {ws.branch}", checkout)
    p = plans._row(db, pid)
    states = [w["state"] for w in po.with_handover(db, p, plans._board(db, p))]
    told = [r["body"] for r in db.conn.execute(inbox, (boss.id,)).fetchall()][before:]
    assert p["state"] != po.TAKEN
    if answers[-1] in ("unreachable", "gateway error"):
        assert e.value.code != po.NOT_FOUND and states == ["queued"] and told == []
        return
    assert e.value.code == ("not_entitled" if answers[-1] == "not entitled" else po.NOT_FOUND)   # passed on unchanged
    assert states == ["cancelled"]              # stopped here, not queued for a next builder
    assert len(told) == 1 and ws.branch in told[0]


@pytest.mark.parametrize("failure", [
    pytest.param("push", id="local_failure_after_the_stop-push", marks=pytest.mark.variant(
        "the session branch can't be pushed once the worker was stopped (409 unpushed)")),
    pytest.param("still running", id="local_failure_after_the_stop-still_running", marks=pytest.mark.variant(
        "a second worker is still running after the stop (409 task_running): the first, stopped, is handed back")),
    pytest.param("stop fails", id="local_failure_after_the_stop-stop_fails", marks=pytest.mark.variant(
        "the second worker's stop raises: the first, already stopped, is handed back")),
    pytest.param("started meanwhile", id="local_failure_after_the_stop-started_meanwhile", marks=pytest.mark.variant(
        "a worker starts while the branches are gathered (409 task_running): the stopped one is handed back")),
])
def test_a_release_that_fails_here_after_the_stop_hands_the_stopped_tasks_back(db, session, library, checkout,
                                                                               monkeypatch, failure):
    boss, _ = session
    pid = built_here(db, boss, [{"id": w, "title": w} for w in "ab"])
    a = launch(db, pid, "a", checkout)
    stopped, push = a, None
    if failure == "push":           # a merged on this machine only, b running: b is the one stopped
        merge_and_clean_up(db, a, "a")
        stopped, push = launch(db, pid, "b", checkout), True

        def rejected(*args, **kw):
            raise git.GitError("rejected")
        monkeypatch.setattr(git, "push", rejected)
    elif failure == "started meanwhile":
        real_branches = po._branches

        def b_starts(*args, **kw):
            got = real_branches(*args, **kw)
            launch(db, pid, "b", checkout)
            return got
        monkeypatch.setattr(po, "_branches", b_starts)
    else:
        launch(db, pid, "b", checkout)
        real_stop = po._stop

        def b_wont_stop(db_, task, left):
            if task.id == "t_a":
                return real_stop(db_, task, left)
            if failure == "stop fails":
                raise ServiceError("busy", "this task is starting", 409)
            return None
        monkeypatch.setattr(po, "_stop", b_wont_stop)
    inbox = "SELECT body FROM inbox WHERE agent_id=? ORDER BY id"
    before = len(db.conn.execute(inbox, (boss.id,)).fetchall())
    with pytest.raises(ServiceError):
        po.release(db, "doc", stop_workers=True, push=push)
    assert "release" not in [c[1] for c in library]
    p = plans._row(db, pid)
    states = dict((w["id"], w["state"]) for w in po.with_handover(db, p, plans._board(db, p)))
    told = [r["body"] for r in db.conn.execute(inbox, (boss.id,)).fetchall()][before:]
    assert p["state"] != po.TAKEN
    assert states["b" if failure == "push" else "a"] == "cancelled"     # stopped here, not queued for a next builder
    assert len(told) == 1 and stopped.branch in told[0]


def background_pass(db, monkeypatch, now: float | None = None) -> None:
    """The background pass (``shared_docs.sync_open``) for this account, signed in to a Team Library,
    with its other sends (saves, unshares, the reader's queue) left out."""
    monkeypatch.setattr(shared_docs, "save_owed", lambda *a, **kw: None)
    monkeypatch.setattr(shared_docs, "_send_unshares", lambda *a, **kw: None)
    monkeypatch.setattr(shared_reader, "drain_pending", lambda *a, **kw: None)
    monkeypatch.setattr(ad, "_session", lambda client=None, store=None: (client, store))
    monkeypatch.setattr(license, "current", lambda **kw: SimpleNamespace(
        sub="me", org_id=None, in_grace=False, features=frozenset((ad.FEATURE, shared_docs.TEAM_FEATURE))))
    shared_docs.sync_open(db, now=now)


@pytest.mark.parametrize("crash", [pytest.param("before sending", marks=pytest.mark.variant(
    "a crash before anything was sent, settled at daemon start with no network: the only row through the "
    "startup sweep; the others go through the background pass")), "never landed", "accepted",
    pytest.param("retained and refused", marks=pytest.mark.variant(
        "recovery clears the stopped workers without an inbox")),
    pytest.param("retained and accepted", marks=pytest.mark.variant(
        "recovery records acceptance without an inbox")),
    pytest.param("sent just now", marks=pytest.mark.variant(
        "a request sent less than its time ago may still land: the pass must wait, not read 'still ours' as refused; "
        "on base nothing is ever recovered, so this row's waiting looks the same there"))])
def test_a_release_cut_short_by_a_crash_after_the_stop_is_finished_on_its_own(db, session, library, checkout,
                                                                             monkeypatch, crash, caplog):
    boss, _ = session
    pid = built_here(db, boss)
    ws = launch(db, pid, "schema", checkout)
    replay, real_server, asked, died = ad._call, po._server, [], []
    accepted = crash in ("accepted", "retained and accepted")
    retained = crash.startswith("retained")
    holds = ownership("release") if accepted else mine(ownership("build"))   # the server's block after

    def design_holds(method, path, body=None, **kw):
        if path.endswith("/design"):
            asked.append(path)
            return 200, {"rev": 1, "ownership": holds if died else mine(ownership("build"))}
        return replay(method, path, body, **kw)
    monkeypatch.setattr(ad, "_call", design_holds)

    def dies(*a, **kw):             # brindle ends here: no error handling of its own runs
        died.append(True)
        if accepted:
            real_server(*a, **kw)   # the server took the release; its answer never came back
        raise Crash
    monkeypatch.setattr(po, "_report_first" if crash == "before sending" else "_server", dies)
    inbox = "SELECT body, sender_id FROM inbox WHERE agent_id=? ORDER BY id"
    before = len(db.conn.execute(inbox, (boss.id,)).fetchall())
    with pytest.raises(Crash):
        po.release(db, "doc", stop_workers=True)
    asked.clear()                   # the read before the stop
    if retained:
        db.delete_agent(boss.id)
    # What the crash left: the stopped task handed on (queued), nothing told, the release recorded unfinished.
    if crash == "before sending":   # the daemon starts again: nothing was sent, so the Library isn't asked
        lifecycle._recover_jobs()
    else:                           # the background pass, once the request's time is up (or, just sent, before)
        with caplog.at_level("INFO", logger=po.__name__):
            background_pass(db, monkeypatch, now=None if crash == "sent just now" else time.time() + auth.TIMEOUT)
    p = plans._row(db, pid)
    states = [w["state"] for w in po.with_handover(db, p, plans._board(db, p))]
    mail = db.conn.execute(inbox, (boss.id,)).fetchall()[before:]
    assert all(row["sender_id"] is None for row in mail)
    told = [row["body"] for row in mail]
    left = "SELECT step FROM plan_releases WHERE plan_id=?"
    if crash == "sent just now":    # the request may still be in the server's hands: nothing done yet
        assert (states, told) == (["queued"], [])
        assert len(db.conn.execute(left, (pid,)).fetchall()) == 1   # kept for a later pass
        return
    if accepted:                    # taken by the server: the work goes on with the next builder, not back here
        assert p["state"] == po.TAKEN and states == ["queued"]
        assert not any(record.exc_info for record in caplog.records if record.name == po.__name__)
    else:
        assert p["state"] != po.TAKEN and states == ["cancelled"]
    assert len([t for t in told if "schema" in t and ws.branch in t]) == (0 if retained else 1)
    assert crash != "before sending" or asked == []      # nothing was sent: the Library isn't asked
    assert db.conn.execute(left, (pid,)).fetchall() == []


def test_a_release_cut_short_before_the_machine_restarted_is_finished_whatever_its_pid_names_now(
        db, session, library, checkout, monkeypatch):
    boss, _ = session
    pid = built_here(db, boss)
    launch(db, pid, "schema", checkout)
    monkeypatch.setattr(spawn, "boot_id", lambda: "first-boot-uuid")
    monkeypatch.setattr(po, "_report_first", crashes)
    with pytest.raises(Crash):
        po.release(db, "doc", stop_workers=True)
    # The machine starts again; recorded without a birth, its pid now names an unrelated live process.
    db.conn.execute("UPDATE plan_releases SET pid=?, birth=NULL WHERE plan_id=?", (os.getppid(), pid))
    monkeypatch.setattr(spawn, "boot_id", lambda: "second-boot-uuid")
    monkeypatch.setattr(po, "_report_first", lambda *a, **kw: None)
    lifecycle._recover_jobs()
    p = plans._row(db, pid)
    assert [w["state"] for w in po.with_handover(db, p, plans._board(db, p))] == ["cancelled"]
    assert db.conn.execute("SELECT 1 FROM plan_releases WHERE plan_id=?", (pid,)).fetchall() == []
    po.release(db, "doc")           # a new press is accepted
    assert library[-1][1] == "release" and plans.get(db, pid)["state"] == po.TAKEN


def test_a_release_whose_process_cant_be_told_is_left_to_the_person_who_may_take_it_over(
        db, session, library, checkout, monkeypatch):
    boss, _ = session
    pid = built_here(db, boss)
    launch(db, pid, "schema", checkout)
    monkeypatch.setattr(po, "_report_first", crashes)
    with pytest.raises(Crash):
        po.release(db, "doc", stop_workers=True)
    monkeypatch.setattr(po, "_report_first", lambda *a, **kw: None)
    # Its pid is a live process whose start time can't be read (another user's): whether it is the one
    # that ran the release can't be told, in this boot.
    other, real_birth = os.getppid(), procs.birth_of
    db.conn.execute("UPDATE plan_releases SET pid=?, birth='its start time' WHERE plan_id=?", (other, pid))
    monkeypatch.setattr(procs, "birth_of", lambda p, steady=False: None if p == other else real_birth(p, steady))
    marker = "SELECT token FROM plan_releases WHERE plan_id=?"
    held = db.conn.execute(marker, (pid,)).fetchone()["token"]
    lifecycle._recover_jobs()
    background_pass(db, monkeypatch, now=time.time() + auth.TIMEOUT)
    assert db.conn.execute(marker, (pid,)).fetchone()["token"] == held     # no background pass takes it over
    for sent in (None, "a record recorded since"):
        with pytest.raises(ServiceError) as e:
            po.release(db, "doc", take_over=sent)
        assert e.value.code == po.RELEASE_RUNNING and e.value.extra["take_over"] == held
    assert "release" not in [c[1] for c in library]
    po.release(db, "doc", take_over=held)   # the person's press, taking it over
    p = plans._row(db, pid)
    assert library[-1][1] == "release" and p["state"] == po.TAKEN
    assert [w["state"] for w in po.with_handover(db, p, plans._board(db, p))] == ["queued"]


@pytest.mark.variant("a press and a background pass while a release is under way leave its record alone; base has "
                     "no record, so this can only fail there on the missing table")
def test_a_second_release_while_one_is_under_way_is_refused_and_a_sweep_leaves_it_alone(db, session, library,
                                                                                       checkout, monkeypatch):
    boss, _ = session
    pid = built_here(db, boss)
    launch(db, pid, "schema", checkout)
    real_server, seen = po._server, []
    marker = "SELECT token, step, at FROM plan_releases WHERE plan_id=?"

    def pressed_again_meanwhile(*a, **kw):
        held = tuple(db.conn.execute(marker, (pid,)).fetchone())
        try:
            po.release(db, "doc", stop_workers=True)
            seen.append(None)
        except ServiceError as e:
            seen.append(e.code)
        po.recover_releases(db, now=time.time() + auth.TIMEOUT)    # the background pass, as it runs
        seen.append(tuple(db.conn.execute(marker, (pid,)).fetchone()) == held)
        return real_server(*a, **kw)
    monkeypatch.setattr(po, "_server", pressed_again_meanwhile)
    po.release(db, "doc", stop_workers=True)
    p = plans._row(db, pid)
    assert seen == [po.RELEASE_RUNNING, True]
    assert [c[1] for c in library].count("release") == 1 and p["state"] == po.TAKEN
    assert [w["state"] for w in po.with_handover(db, p, plans._board(db, p))] == ["queued"]
    assert db.conn.execute(marker, (pid,)).fetchone() is None


def test_a_release_after_a_refused_progress_report_is_answered_by_the_server(db, session, library, checkout,
                                                                             monkeypatch):
    boss, _ = session
    pid = built_here(db, boss)
    launch(db, pid, "schema", checkout)
    replay = ad._call

    def progress_refused(method, path, body=None, **kw):     # the Library won't take this body, every time
        if path.endswith("/progress"):
            return 422, {"error": "invalid_request"}
        return replay(method, path, body, **kw)
    monkeypatch.setattr(ad, "_call", progress_refused)
    po.release(db, "doc", stop_workers=True)
    assert library[-1][1] == "release" and plans.get(db, pid)["state"] == po.TAKEN


def test_a_release_that_cannot_remove_a_stopped_workers_worktree_still_releases_and_leaves_it(
        db, session, library, checkout, process_scan, fake_docker):
    boss, _ = session
    pid = built_here(db, boss)
    ws = launch(db, pid, "schema", checkout)
    # A shell the person has open in the worker's worktree: its unforced removal is refused as in use.
    waiting = [sys.executable, "-c", "input()"] if sys.platform == "win32" else ["/bin/sh", "-c", "read line"]
    held = subprocess.Popen(waiting, cwd=ws.path, stdin=subprocess.PIPE, start_new_session=True)
    process_scan[held.pid] = os.path.realpath(ws.path)
    try:
        got = po.release(db, "doc", stop_workers=True)
    finally:
        held.kill()
        held.wait()
    assert library[-1][1] == "release" and plans.get(db, pid)["state"] == po.TAKEN
    assert library[-1][2]["branches"] == [{"worker": "schema", "name": ws.branch, "pushed": False}]
    assert Path(ws.path).is_dir() and got["worktrees_left"] == [ws.path]     # never forced: left for the sweep
    # Its service containers stop with it: once its record is gone, nothing finds them by the workspace.
    asked = [c for c in fake_docker() if f"label=brindle.workspace={ws.id}" in c]
    assert asked and fake_docker()[-1].startswith("rm -f")


@pytest.mark.variant("the assign that the server accepts: done and branches go with it and the copy becomes taken; "
                     "the refused-assign rows run the same lines but never reach an accepted reply")
def test_assigning_a_build_held_here_to_a_teammate_sends_the_work_done(db, session, library, checkout):
    boss, _ = session
    pid = built_here(db, boss, [{"id": w, "title": w} for w in "ab"])
    a, b = launch(db, pid, "a", checkout), launch(db, pid, "b", checkout)
    # Worker a handed over to another provider: its agent stays (dismissed), its task moves on.
    db.add_agent(Agent("a_a2", a.id, "developer", "codex", "boss", "assign", "processing", "%4", None, time.time()))
    db.conn.execute("UPDATE agents SET dismissed_at=? WHERE id='a_a'", (time.time(),))
    db.update_task("t_a", agent_id="a_a2")
    merge_and_clean_up(db, a, "a")
    sh(f"git push -q origin main && git push -q origin {b.branch}", checkout)
    workspaces.remove(db, db.get_workspace(b.id))
    po.assign(db, "doc", "u_jon", expected_owner="me")
    assert library[-1] == ("POST", "assign", {"to": "u_jon", "expected_owner": "me", "done": ["a"],
                                              "branches": [{"worker": "b", "name": b.branch, "pushed": True}]})
    assert plans.get(db, pid)["state"] == po.TAKEN


@pytest.mark.parametrize("answer", [pytest.param("claims", marks=pytest.mark.variant(
    "no review gate: votes, sign-off and claim go out at the Build; a sign-off owed only to gated plans fails here, "
    "one owed only to ungated ones fails the gated row")), "claimed",
    pytest.param("offline", marks=pytest.mark.variant(
        "the whole Library unreachable (a transport error, not a refusal): the Build must still go ahead")),
    pytest.param("unsigned", marks=pytest.mark.variant(
        "the sign-off refused once (429, an answer, not a lost request): the Build goes ahead and the sign-off stays "
        "owed for the next sync instead of counting as sent")),
    pytest.param("gated", marks=pytest.mark.variant(
        "a plan with required reviewers still needs its owner's sign-off: the Library no longer approves on the gate alone"))])
def test_building_a_shared_plan_written_here_claims_it_on_the_library(db, session, library, monkeypatch, answer):
    boss, started = session
    monkeypatch.setattr(shared_docs, "sync", lambda db_, plan_id, **kw: None)
    visual_offers.person_spoke(db, boss, "Make a planning doc.")
    pid = plans.propose(db, boss, PLAN, DECISIONS, split=SCHEMA, plan_id=waiting_draft(db))["id"]
    # No review gate; or "gated": its required reviewer signed, and the Library still counts the plan
    # approved only once its owner signs too (server spec 3.3), so the owner's sign-off goes before the claim.
    reviewers = [{"sub": "a", "required": True}] if answer == "gated" else []
    signed = [{"sub": "a", "rev": 1, "at": 5.0}] if answer == "gated" else []
    _shared(db, pid, {"rev": 1, "reviewers": reviewers, "sign_offs": signed})
    db.conn.execute("UPDATE plan_versions SET library_rev=1 WHERE plan_id=?", (pid,))
    replay, offline, limited = ad._call, [answer == "offline"], [answer == "unsigned"]

    def call(method, path, body=None, **kw):
        if answer == "claimed" and path.endswith("/ownership/build"):
            reply = json.loads((FIXTURES / "build.claimed.json").read_text())     # Priya holds it
            return reply["status"], reply["body"]
        if offline[0]:
            raise auth.TransportError("no route", network=auth.NETWORK_OFFLINE)
        if limited[0] and path.endswith("/sign-offs"):     # rate-limited once: the build route says not_approved
            limited[0] = False
            return 429, {"error": "rate_limited"}
        return replay(method, path, body, **kw)
    monkeypatch.setattr(ad, "_call", call)
    # The app's Approve: the approval, then its Build. The Library counts the plan approved only once signed.
    if answer == "claimed":     # the Library's refusal refuses the Build: nothing is built here
        with pytest.raises(ServiceError) as e:
            plans.decide(db, pid, 1, True, approval=PERSON_IN_APP, then_build=True)
        assert e.value.code == po.CLAIMED and plans.get(db, pid)["state"] == "open" and started == []
        return
    plans.decide(db, pid, 1, True, approval=PERSON_IN_APP, then_build=True)
    assert plans.get(db, pid)["state"] == "approved" and db.plan_versions(pid)[-1]["state"] == "building"
    if answer in ("offline", "unsigned"):     # built without the claim; the next sync signs and claims it
        assert library == [] or answer == "unsigned"
        offline[0], before = False, len(library)
        po.at_sync(db, pid, {"rev": 1, "ownership": mine(ownership("sync"))})
        del library[:before]
    sent = [c[:2] for c in library if c[1] != "design"]
    # The author's votes, the sign-off, then the claim (F1, spec 2.1).
    assert sent[:3] == [("POST", "votes"), ("POST", "sign-offs"), ("POST", "build")]
    review = json.loads(db.conn.execute("SELECT review FROM plan_shares WHERE plan_id=?", (pid,)).fetchone()[0])
    assert plan_progress.builder_of(review) == "me"


@pytest.mark.variant("a block read before a Release applied here, then applied after it: only this test applies "
                     "an older block over a newer one (the stale guard); fails on base")
def test_a_sync_read_before_a_release_landed_leaves_the_build_released(db, session, library):
    boss, _ = session
    pid = built_here(db, boss)
    view = {"rev": 1, "ownership": mine(ownership("progress"))}     # the sync's GET: this machine builds it
    po.release(db, "doc")                                          # a Release lands before the sync goes on
    shared_docs._remember(db, pid, view)
    po.at_sync(db, pid, view)
    review = json.loads(db.conn.execute("SELECT review FROM plan_shares WHERE plan_id=?", (pid,)).fetchone()[0])
    assert (plans.get(db, pid)["state"], review["owner"], plan_progress.claim_of(review)) == (po.TAKEN, None, None)
    assert library[-1][1] == "release"                             # and nothing was sent after it


@pytest.mark.parametrize("sync_from", ["release", pytest.param("retained release", marks=pytest.mark.variant(
    "a release must still send the owner's first sync after the supervisor is deleted")),
    pytest.param("retained background", marks=pytest.mark.variant(
        "the background pass must also send the owner's first sync for a retained copy"))])
def test_release_of_a_plan_awaiting_its_owners_sync_claims_the_build_here_first(db, session, library,
                                                                              monkeypatch, sync_from):
    boss, _ = session
    pid = approved_shared_plan(db, boss)
    plans.build(db, pid, 1, approval=PERSON_IN_APP)      # built here before the release of ownership
    db.conn.execute("UPDATE plan_versions SET library_rev=1 WHERE plan_id=?", (pid,))
    waiting = {**mine(ownership("take")), "awaiting_owner_sync": True}
    po.apply_ownership(db, pid, waiting)
    if sync_from.startswith("retained"):
        db.delete_agent(boss.id)
    monkeypatch.setattr(po, "share_repo_key", lambda p, **kw: "a" * 64)
    if sync_from == "retained background":
        replay = ad._call

        def with_ownership(method, path, body=None, **kw):
            status, view = replay(method, path, body, **kw)
            return status, {**view, "ownership": waiting} if path.endswith("/design") else view

        monkeypatch.setattr(ad, "_call", with_ownership)
        monkeypatch.setattr(shared_docs, "member_names", lambda *a, **kw: {})
        monkeypatch.setattr(shared_docs, "_send", lambda *a, **kw: (False, False))
        background_pass(db, monkeypatch)
        assert shared_docs.link(db, pid)["review"]["awaiting_owner_sync"] is False
    po.release(db, "doc")
    # The approval's sign-off, the claim and its progress, the sync, and only then the build given up.
    sent = [c for c in library if c[1] != "design"]
    assert [(m, a) for m, a, _ in sent] == [("POST", "sign-offs"), ("POST", "build"), ("PUT", "progress"),
                                            ("POST", "sync"), ("POST", "release")]
    assert sent[1][2] == {"rev": 1} and sent[3][2] == {"repo_key": "a" * 64}
    assert plans.get(db, pid)["state"] == po.TAKEN


@pytest.mark.parametrize("action,body", [
    pytest.param("take", {}, marks=pytest.mark.variant(
        "take's own route must map the sign-in refusal too: it shares every line with release and assign, "
        "and a route left out of the mapping answers 500 only for that action")),
    ("release", {}), ("assign", {"to": "u_jon"}), ("build", {"rev": 1})])
def test_a_signed_out_persons_card_action_is_refused_as_the_library_refuses_it_never_a_500(db, session, action,
                                                                                         body):
    """No sign-in held: the Library's own entitlement check refuses before anything is sent, and
    every ownership route answers what the rest of the Library answers then, which the app shows
    as its sign-in prompt."""
    from starlette.testclient import TestClient

    from brindle.daemon.app import build_app
    from test_plans import AUTH, TOKEN

    with TestClient(build_app(TOKEN), headers=AUTH) as app:
        got = app.post(f"/v1/library/designs/doc_1/ownership/{action}", json=body)
    assert (got.status_code, got.json()["error"]["code"]) == (402, "not_entitled")
