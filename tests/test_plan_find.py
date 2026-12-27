import json
from types import SimpleNamespace

import pytest
from mcp.server.mcpserver.exceptions import ToolError
from typer.testing import CliRunner

from brindle import cli, identity_lock, mcp_server, plan_find, plan_ownership, plans, tmux, visuals
from brindle.approval_sources import PERSON_IN_APP
from brindle.db import Agent, Workspace
from brindle.pro import analysis_docs, auth, credentials, local_library, shared_docs
from pro_fixtures import backend, pro_env, signing_key  # noqa: F401 - fixtures
from test_pro_remote_learning import login_as
from test_shared_plan_docs import DOC as TEAM_DOC, TEAM_LOGIN, Library

MARKDOWN = "## Scope\n\nRecover the saved roadmap."
PLAN_ID = "v_0123456789ab"
DOC_ID = "doc_saved"


@pytest.fixture
def setup(db, monkeypatch, tmp_path):
    monkeypatch.setenv("BRINDLE_VISUALS", "1")
    repo = str(tmp_path / "repo")
    other_repo = str(tmp_path / "other")

    def session(agent_id, repo=repo, status="idle", pane=""):
        ws = Workspace("ws-" + agent_id, repo, agent_id, "main", "main", None,
                       str(tmp_path / agent_id), None, agent_id, 1)
        db.add_workspace(ws)
        db.add_agent(Agent(agent_id, ws.id, "supervisor", "claude", None, "interactive", status, pane, None, 1))
        return db.get_agent(agent_id)

    boss = session("boss")
    monkeypatch.setenv("BRINDLE_AGENT_ID", boss.id)
    monkeypatch.setattr(cli, "_helper_db", lambda: db)
    monkeypatch.setattr(cli.git, "main_repo_root", lambda _: repo)
    monkeypatch.setattr(shared_docs, "account", lambda store=None: "me")
    return boss, session, repo, other_repo


def seed(db, holder, *, plan_id=PLAN_ID, title="Release roadmap", state="open", library_id=DOC_ID, owner="me"):
    repo = db.get_workspace(holder.workspace_id).repo_root
    with db.tx() as c:
        c.execute("INSERT INTO visuals (id, root_id, repo_root, by_agent, kind, title, rev, created_at, updated_at)"
                  " VALUES (?,?,?,?,'plan',?,1,1,1)", (plan_id, holder.id, repo, holder.id, title))
        c.execute("INSERT INTO plans (id, root_id, rev, markdown, decisions, split, state,"
                  " created_at, updated_at, library_doc_id, owner) VALUES (?,?,1,?,'[]','[]',?,1,1,?,?)",
                  (plan_id, holder.id, MARKDOWN, state, library_id, owner))
    return plan_id


def test_lists_session_and_repo_plans(db, setup, monkeypatch):
    boss, session, _, other_repo = setup
    monkeypatch.setattr(analysis_docs, "_call", lambda *a, **kw: (200, {}))     # the team plan's doc is readable
    seed(db, boss)
    same_repo = seed(db, session("past"), plan_id="v_aaaaaaaaaaaa")
    outside = seed(db, session("outside", other_repo), plan_id="v_bbbbbbbbbbbb")
    with db.tx() as c:
        c.execute("UPDATE plans SET library_doc_id=NULL WHERE id=?", (PLAN_ID,))
        c.execute("INSERT INTO plan_shares (plan_id, doc_id, owner) VALUES (?,?,?)", (PLAN_ID, DOC_ID, "me"))
    progress = mcp_server.get_progress()
    assert all(part in progress for part in (PLAN_ID, "Release roadmap", "draft", DOC_ID))
    assert same_repo not in progress
    runner = CliRunner()
    result = runner.invoke(cli.app, ["plans", "list"])
    assert result.exit_code == 0
    assert all(part in result.stdout for part in (PLAN_ID, same_repo, "Release roadmap", "draft", "boss", DOC_ID))
    assert outside not in result.stdout
    show = runner.invoke(cli.app, ["plans", "show", PLAN_ID])
    assert show.exit_code == 0
    assert MARKDOWN in show.stdout


def test_finds_own_plan_by_title_when_library_is_unavailable(db, setup, monkeypatch):
    boss, _, _, _ = setup
    seed(db, boss)

    def signed_out(store=None):
        raise analysis_docs.NotEntitled("signed out")

    monkeypatch.setattr(analysis_docs, "require_entitlement", signed_out)
    assert json.loads(mcp_server.find_plan("release ROAD"))["id"] == PLAN_ID


@pytest.mark.variant("Adopting a closed plan must reopen it, leave the old session's other plans, and move its saved pages.")
def test_adopts_closed_local_plan_and_moves_its_pages(db, setup):
    _, session, repo, other_repo = setup
    old = session("old", other_repo, status="done")
    seed(db, old, state="closed")
    unrelated = seed(db, old, plan_id="v_aaaaaaaaaaaa", state="approved")
    with db.tx() as c:
        mail = plans._queue_message(c, old.id, "Check existing approvals.", plan_id=PLAN_ID)
        other_mail = plans._queue_message(c, old.id, f"Planning draft {PLAN_ID} is open.", plan_id=unrelated)
    page = visuals.page_path(other_repo, old.id, PLAN_ID, 1)
    page.parent.mkdir(parents=True)
    page.write_text("Saved page")
    adopted = json.loads(mcp_server.find_plan(PLAN_ID))
    assert adopted["id"] == PLAN_ID and adopted["session"] == "boss"
    assert json.loads(mcp_server.read_plan(PLAN_ID))["base"] == "r1"
    assert plans.get(db, PLAN_ID)["state"] == "open"
    assert plans.get(db, unrelated)["root_id"] == old.id
    recipients = dict(db.conn.execute("SELECT id, agent_id FROM inbox").fetchall())
    assert (recipients[mail], recipients[other_mail]) == ("boss", old.id)
    assert visuals.page_path(repo, "boss", PLAN_ID, 1).read_text() == "Saved page"


@pytest.mark.variant("A plan only the Library holds must come back readable and revisable, and be found again by its doc id.")
def test_adopts_library_only_plan_and_revises_it(db, setup, monkeypatch):
    boss, _, _, _ = setup
    monkeypatch.setattr(analysis_docs, "require_entitlement", lambda store=None: SimpleNamespace(sub="me"))
    monkeypatch.setattr(local_library, "records", lambda: [])

    def library(method, path, body=None, **kwargs):
        if path.startswith("/analysis-docs?"):
            # As the server lists a design: its reader's kind, and this reader's grants on it.
            return 200, {"docs": [{"doc_id": DOC_ID, "kind": "feature", "title": "Library roadmap",
                                   "can_edit": True, "can_comment": True,
                                   "source": {"kind": "goal", "ref": PLAN_ID}}]}
        if path == f"/analysis-docs/{DOC_ID}/design":
            return 200, {"rev": 4, "markdown": MARKDOWN}
        if path == f"/analysis-docs/{DOC_ID}":
            return 200, {}
        raise AssertionError((method, path))

    monkeypatch.setattr(analysis_docs, "_call", library)
    adopted = json.loads(mcp_server.find_plan(PLAN_ID))
    plan_id = adopted["id"]
    assert adopted["session"] == boss.id and adopted["library_doc_id"] == DOC_ID
    recovered = json.loads(mcp_server.read_plan(plan_id))
    assert recovered["sections"][0]["markdown"] == "Recover the saved roadmap."
    assert db.plan_versions(plan_id) == []
    revised = plans.propose(db, boss, MARKDOWN + " Updated.", plan_id=plan_id, base=recovered["base"])
    assert revised["rev"] == 2
    assert json.loads(mcp_server.find_plan(DOC_ID))["id"] == plan_id


def test_kept_plan_record_is_offered_and_server_goal_write_up_is_not(db, setup, monkeypatch):
    monkeypatch.setattr(analysis_docs, "require_entitlement", lambda store=None: SimpleNamespace(sub="me"))
    monkeypatch.setattr(local_library, "records", lambda: [{
        "doc_id": "local-doc", "title": "Release roadmap", "source": {"kind": "goal", "ref": PLAN_ID},
        "files": [{"name": "plan.md", "md": MARKDOWN}],
    }])

    def library(method, path, body=None, **kwargs):
        if path.startswith("/analysis-docs?"):
            return 200, {"docs": [{"doc_id": DOC_ID, "kind": "feature", "title": "Release roadmap",
                                   "source": {"kind": "goal", "ref": PLAN_ID}}]}
        if path.endswith("/design"):
            return 404, {}
        return 200, {"version": 1, "files": [{"name": "plan.md", "md": MARKDOWN}]}

    monkeypatch.setattr(analysis_docs, "_call", library)
    with pytest.raises(ToolError):
        mcp_server.find_plan(DOC_ID)
    # The write-up shares the title: offered, it would make this ambiguous.
    assert json.loads(mcp_server.find_plan("Release roadmap"))["library_doc_id"] == "local-doc"


def test_refused_kept_copy_leaves_no_draft_behind(db, setup, monkeypatch):
    boss, _, _, _ = setup
    monkeypatch.setattr(analysis_docs, "require_entitlement", lambda store=None: SimpleNamespace(sub="me"))
    monkeypatch.setattr(local_library, "records", lambda: [{
        "doc_id": "local-doc", "server_id": "server-doc", "title": "Release roadmap",
        "source": {"kind": "goal", "ref": PLAN_ID}, "files": [{"name": "plan.md", "md": MARKDOWN}],
    }])
    monkeypatch.setattr(analysis_docs, "_call", lambda method, path, *a, **kw:
                        (200, {"docs": []}) if path.startswith("/analysis-docs?") else (403, {}))

    with pytest.raises(ToolError):
        mcp_server.find_plan("local-doc")

    assert plans.open_plan(db, boss.id) is None


def test_recovered_team_plan_keeps_its_required_reviewer(db, setup, monkeypatch, tmp_path, backend):
    boss, _, _, _ = setup
    store = credentials.FileStore(tmp_path / "pro")
    login_as(backend, store, features=TEAM_LOGIN)
    client = auth.Client(None, backend)
    monkeypatch.setattr(analysis_docs, "_session", lambda client_=None, store_=None, **kw: (client, store))
    monkeypatch.setattr(analysis_docs, "require_entitlement",
                        lambda _=None: SimpleNamespace(sub="user_1", org_id="org_1", features=TEAM_LOGIN))
    monkeypatch.setattr(shared_docs, "account", lambda store=None: "user_1")
    monkeypatch.setattr(local_library, "records", lambda: [])
    lib = Library(backend)
    lib.rev, lib.reviewers = 3, [{"sub": "u_a", "required": True}]
    lib.content = {"markdown": "# Cloud workers\n\n" + MARKDOWN, "lede": "# Cloud workers", "decisions": [],
                   "split": [], "ask": None,
                   "sections": [{"id": "scope", "title": "Scope", "kind": "markdown",
                                 "markdown": "Recover the saved roadmap.", "caption": None}]}
    backend.routes["GET /analysis-docs?scope_kind=user&scope_id=user_1"] = (
        lambda f, h: (200, {"docs": [{"doc_id": TEAM_DOC, "kind": "design", "title": "Cloud workers"}]}))

    plan_id = json.loads(mcp_server.find_plan(TEAM_DOC))["id"]
    plans.decide(db, plan_id, 1, True, approval=PERSON_IN_APP, then_build=True)     # held for u_a

    assert plans.gate(db, plans.get(db, plan_id))["state"] == "waiting"
    assert [v["state"] for v in db.plan_versions(plan_id)] == ["asking"]


@pytest.mark.variant("A direct local document ID must respect live ownership before Library lookup.")
def test_refuses_plan_with_live_supervisor(db, setup, monkeypatch):
    _, session, _, _ = setup
    old = session("live-owner", pane="%9")
    seed(db, old)
    panes = tmux.PaneSnapshot(old.tmux_server)
    panes["%9"] = True
    monkeypatch.setattr(tmux, "list_panes", lambda *a, **kw: panes)
    with pytest.raises(ToolError, match=old.id):
        mcp_server.find_plan(DOC_ID)
    assert plans.get(db, PLAN_ID)["root_id"] == old.id


@pytest.mark.parametrize("status, owner, shared_by, locked", [
    pytest.param("done", "other", None, False, id="kept",
                 marks=pytest.mark.variant("The reported case: an ended session's plan from another account.")),
    pytest.param("idle", "other", None, False, id="live-session",
                 marks=pytest.mark.variant("The account boundary also holds before the session ends.")),
    pytest.param("done", None, None, False, id="unknown-owner",
                 marks=pytest.mark.variant("Only the kept-plan rule hides an ended session's ownerless plan.")),
    pytest.param("idle", None, "other", False, id="shared-by-other",
                 marks=pytest.mark.variant("The share's owner stands in for a missing plan owner.")),
    pytest.param("idle", "me", None, True, id="other-identity",
                 marks=pytest.mark.variant("A same-account plan can belong to another Claude identity.")),
])
def test_another_owners_plan_is_neither_found_nor_listed(db, setup, monkeypatch, status, owner, shared_by, locked):
    _, session, _, _ = setup
    old = session("theirs", status=status)
    seed(db, old, owner=owner)
    if shared_by:
        with db.tx() as c:
            c.execute("INSERT INTO plan_shares (plan_id, doc_id, owner) VALUES (?,?,?)", (PLAN_ID, DOC_ID, shared_by))
    if locked:
        monkeypatch.setattr(identity_lock, "locked_by",
                            lambda agent_id, fresh=False: "them" if agent_id == old.id else None)
    monkeypatch.setattr(analysis_docs, "require_entitlement", lambda store=None: SimpleNamespace(sub="me"))
    monkeypatch.setattr(local_library, "records", lambda: [])

    def library(method, path, body=None, **kwargs):
        if path.startswith("/analysis-docs?"):
            return 200, {"docs": [{"doc_id": DOC_ID, "kind": "design", "title": "Release roadmap",
                                   "source": {"kind": "goal", "ref": PLAN_ID}}]}
        return 200, {"rev": 4, "markdown": MARKDOWN}

    monkeypatch.setattr(analysis_docs, "_call", library)
    with pytest.raises(ToolError):
        mcp_server.find_plan(PLAN_ID)
    assert [tuple(row) for row in db.conn.execute("SELECT id, root_id FROM plans")] == [(PLAN_ID, old.id)]
    runner = CliRunner()
    assert PLAN_ID not in runner.invoke(cli.app, ["plans", "list"]).stdout
    assert runner.invoke(cli.app, ["plans", "show", PLAN_ID]).exit_code != 0


@pytest.mark.parametrize("answer", [
    pytest.param(403, id="refused", marks=pytest.mark.variant("Lost team access must hide the plan saved on this Mac.")),
    pytest.param(500, id="unreachable", marks=pytest.mark.variant("Access that can't be checked must not show a team plan.")),
])
def test_team_plan_the_library_does_not_confirm_is_left_out(db, setup, monkeypatch, answer):
    boss, _, _, _ = setup
    seed(db, boss)
    personal = seed(db, boss, plan_id="v_aaaaaaaaaaaa", state="closed", library_id=None)
    with db.tx() as c:
        c.execute("INSERT INTO plan_shares (plan_id, doc_id, owner) VALUES (?,?,?)", (PLAN_ID, DOC_ID, "me"))
    monkeypatch.setattr(analysis_docs, "_call", lambda *a, **kw: (answer, {}))

    listed = [plan["id"] for plan in plan_find.listed(db, root_id=boss.id)]

    assert listed == [personal]


def test_adoption_rechecks_the_account(db, setup, monkeypatch):
    _, session, _, _ = setup
    old = session("old", status="done")
    seed(db, old)
    single = plan_find._single

    def switch_account_after_matching(hits):
        monkeypatch.setattr(shared_docs, "account", lambda store=None: None)
        return single(hits)

    monkeypatch.setattr(plan_find, "_single", switch_account_after_matching)
    with pytest.raises(ToolError):
        mcp_server.find_plan(PLAN_ID)
    assert plans.get(db, PLAN_ID)["root_id"] == old.id


@pytest.mark.parametrize("linked_during_read", [
    pytest.param(False, id="already-linked"),
    pytest.param(True, id="linked-during-read", marks=pytest.mark.variant(
        "A share linked while the record is being read must reuse that plan, not copy it.")),
])
def test_local_library_alias_cannot_duplicate_a_live_supervisors_plan(db, setup, monkeypatch, linked_during_read):
    _, session, _, _ = setup
    old = session("live-owner", pane="%9")
    recovered_id = "v_aaaaaaaaaaaa"
    if linked_during_read:
        content = plan_ownership._content

        def link_while_reading(view):
            seed(db, old, plan_id=recovered_id, library_id="server-doc")
            return content(view)

        monkeypatch.setattr(plan_ownership, "_content", link_while_reading)
    else:
        seed(db, old, plan_id=recovered_id, library_id="server-doc")
    panes = tmux.PaneSnapshot(old.tmux_server)
    panes["%9"] = True
    monkeypatch.setattr(tmux, "list_panes", lambda *a, **kw: panes)
    monkeypatch.setattr(analysis_docs, "require_entitlement", lambda store=None: SimpleNamespace(sub="me"))
    monkeypatch.setattr(analysis_docs, "_call", lambda *a, **kw: (200, {"docs": []}))
    monkeypatch.setattr(local_library, "records", lambda: [{
        "doc_id": "local-doc", "server_id": "server-doc", "title": "Release roadmap",
        "source": {"kind": "goal", "ref": PLAN_ID}, "files": [{"name": "plan.md", "md": MARKDOWN}],
    }])

    with pytest.raises(ToolError, match=old.id):
        mcp_server.find_plan("local-doc")
    assert [tuple(row) for row in db.conn.execute("SELECT id, root_id FROM plans")] == [(recovered_id, old.id)]


@pytest.mark.parametrize("source, query, found", [
    pytest.param("plan", "release ROAD", False,
                 marks=pytest.mark.variant("The reported case: a partial plan match was adopted over an unread Library.")),
    pytest.param("kept-record", "release ROAD", False,
                 marks=pytest.mark.variant("A partial match among the Library's records on this Mac is no better.")),
    pytest.param("plan", "Release Roadmap", False,
                 marks=pytest.mark.variant("Another document in the unread Library may carry the same title.")),
    pytest.param("kept-record", "Release Roadmap", False,
                 marks=pytest.mark.variant("An exact title among this Mac's records is just as unconfirmed.")),
    pytest.param("kept-record", "local-doc", True,
                 marks=pytest.mark.variant("An exact id needs no answer from the Library.")),
])
def test_failed_library_call_leaves_only_an_exact_id_match(db, setup, monkeypatch, source, query, found):
    boss, session, _, _ = setup
    old = session("old", status="done")
    records = []
    if source == "plan":
        seed(db, old, state="closed", library_id=None)
    else:
        records = [{"doc_id": "local-doc", "title": "Release roadmap", "source": {"kind": "goal", "ref": PLAN_ID},
                    "files": [{"name": "plan.md", "md": MARKDOWN}]}]
    monkeypatch.setattr(analysis_docs, "require_entitlement", lambda store=None: SimpleNamespace(sub="me"))
    monkeypatch.setattr(local_library, "records", lambda: records)
    monkeypatch.setattr(analysis_docs, "_call", lambda *a, **kw: (500, {}))
    if found:
        assert json.loads(mcp_server.find_plan(query))["session"] == boss.id
        return
    with pytest.raises(ToolError):
        mcp_server.find_plan(query)
    assert [row["root_id"] for row in db.conn.execute("SELECT root_id FROM plans")] == (
        [old.id] if source == "plan" else [])


def test_exact_library_title_beats_partial_local_title(db, setup, monkeypatch):
    boss, session, _, _ = setup
    old = session("old", status="done")
    unrelated = seed(db, old, title="Old roadmap", state="closed", library_id=None)
    monkeypatch.setattr(analysis_docs, "require_entitlement", lambda store=None: SimpleNamespace(sub="me"))
    monkeypatch.setattr(local_library, "records", lambda: [])

    def library(method, path, body=None, **kwargs):
        if path.startswith("/analysis-docs?"):
            return 200, {"docs": [{"doc_id": DOC_ID, "kind": "design", "title": "Roadmap"}]}
        if path == f"/analysis-docs/{DOC_ID}/design":
            return 200, {"rev": 4, "markdown": MARKDOWN}
        raise AssertionError((method, path))

    monkeypatch.setattr(analysis_docs, "_call", library)
    found = json.loads(mcp_server.find_plan("Roadmap"))
    assert found["session"] == boss.id and found["library_doc_id"] == DOC_ID
    assert plans.get(db, unrelated)["root_id"] == old.id
