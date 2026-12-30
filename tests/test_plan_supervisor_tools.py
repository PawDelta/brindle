"""The supervisor's plan tools (brindle.mcp_server): read a plan's state, ask for approval, resend its
Library sync and share it for viewing or commenting. Approving, building and a required reviewer stay
the person's, in the app."""

import json
import time

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from brindle import mcp_server, plan_docs, plans
from brindle.pro import analysis_docs as ad
from brindle.pro import shared_docs as sd
from brindle.service.errors import ServiceError
from pro_fixtures import backend, fixed_identity, pro_env, signing_key  # noqa: F401 - fixtures
from test_plans import git_session, session  # noqa: F401 - fixtures
from test_shared_plan_docs import BASE, DESIGN, TEAM, parts, sent  # noqa: F401 - parts is a fixture
from plan_drafts import waiting_draft


def state(pid: str) -> dict:
    return json.loads(mcp_server.read_plan_state(pid))


def test_plan_recovery_lifecycle(db, git_session, monkeypatch):
    """Release an abandoned wait without crossing the human gate, then finish the other card locally."""
    import asyncio
    from dataclasses import replace

    from brindle import inbox, supervisor_recovery, tasks, visual_offers, wake
    from brindle.approval_sources import PERSON_IN_APP
    from test_plans import PLAN

    boss, started = git_session
    visual_offers.person_spoke(db, boss, "Make a planning doc.")
    pid = mcp_server.propose_plan(PLAN, split=[
        {"id": "api", "title": "API", "test": "pytest tests/test_api.py"},
        {"id": "docs", "title": "Docs", "test": "make docs"},
    ], plan_id=waiting_draft(db)).split()[2]
    asyncio.run(mcp_server.assign("developer", "Implement API", files=["api.py"], plan_worker=f"{pid}:api"))
    [task] = db.list_tasks()
    db.add_task(replace(task, id="old", caller_id="removed", caller_ws_id="gone", branch=None))
    db.update_task(task.id, depends_on=json.dumps(["task:old"]))
    tasks.note_cross_wait(db, task.id, "task:old")
    supervisor_recovery.resolve_orphan_assignment(task.id, "old")
    assert not started and db.get_task(task.id).state == "pending"

    plans.decide(db, pid, 1, True, approval=PERSON_IN_APP, then_build=True)
    assert len(started) == 1
    db.update_agent(boss.id, headless=0)
    monkeypatch.setattr(wake, "enabled", lambda agent: False)
    monkeypatch.setattr(wake, "pokeable", lambda agent: False)
    monkeypatch.setattr(inbox, "usable", lambda agent: True)
    delivered = []
    monkeypatch.setattr(inbox, "send", lambda agent, text, sender: delivered.append(text) or True)
    supervisor_recovery.recover_plan_delivery(pid)
    assert delivered

    # The local completion lands between the caller's precheck and the assignment claim.
    link = mcp_server._Request.link_plan

    def finish(req, *args):
        result = link(req, *args)
        supervisor_recovery.complete_plan_card(pid, "docs", 1, "Built the docs locally.")
        return result

    with monkeypatch.context() as race:
        race.setattr(mcp_server._Request, "link_plan", finish)
        with pytest.raises(ToolError):
            asyncio.run(mcp_server.assign("developer", "Duplicate docs", plan_worker=f"{pid}:docs"))
    asyncio.run(mcp_server.assign("developer", "Repeat docs", plan_worker=f"{pid}:docs"))
    assert len(started) == 1 and "docs" in state(pid)["direct_completions"]
    assert [c["state"] for c in plans._board(db, plans.get(db, pid))] == ["working", "merged"]


@pytest.mark.variant("a cancelled task link leaves the card available for direct completion")
def test_direct_completion_recovers_a_cancelled_card(db, git_session):
    import asyncio

    from brindle import supervisor_recovery, visual_offers
    from brindle.approval_sources import PERSON_IN_APP
    from test_plans import PLAN

    boss, _ = git_session
    visual_offers.person_spoke(db, boss, "Make a planning doc.")
    pid = plans.propose(db, boss, PLAN, split=[{"id": "docs", "title": "Docs"}], plan_id=waiting_draft(db))["id"]
    asyncio.run(mcp_server.assign("developer", "Build docs", plan_worker=f"{pid}:docs"))
    [task] = db.list_tasks()
    db.update_task(task.id, state="cancelled")
    plans.decide(db, pid, 1, True, approval=PERSON_IN_APP, then_build=True)

    supervisor_recovery.complete_plan_card(pid, "docs", 1, "Built the docs locally.")
    assert plans._board(db, plans.get(db, pid))[0]["state"] == "merged"
    asyncio.run(mcp_server.assign("developer", "Duplicate docs", plan_worker=f"{pid}:docs"))
    assert [t.id for t in db.list_tasks()] == [task.id]


def test_card_head_switch_during_completion(db, git_session, repo, monkeypatch):
    from brindle import git, supervisor_recovery, visual_offers
    from brindle.approval_sources import PERSON_IN_APP
    from test_plans import PLAN

    boss, _ = git_session
    visual_offers.person_spoke(db, boss, "Make a planning doc.")
    pid = plans.propose(db, boss, PLAN, split=[{"id": "docs", "title": "Docs"}], plan_id=waiting_draft(db))["id"]
    plans.decide(db, pid, 1, True, approval=PERSON_IN_APP, then_build=True)
    dirty = git.dirty_files

    def switch(path):
        files = dirty(path)
        git.run(["checkout", "-qb", "unrelated"], repo)
        return files

    monkeypatch.setattr(git, "dirty_files", switch)
    with pytest.raises(ToolError):
        supervisor_recovery.complete_plan_card(pid, "docs", 1, "Built docs")
    assert not plans.direct_completions(db, pid)


@pytest.mark.variant("a credential in a supervisor's summary is masked before storage and return")
def test_direct_completion_masks_secrets(db, git_session):
    from brindle import supervisor_recovery, visual_offers
    from brindle.approval_sources import PERSON_IN_APP
    from test_plans import PLAN

    boss, _ = git_session
    visual_offers.person_spoke(db, boss, "Make a planning doc.")
    pid = plans.propose(db, boss, PLAN, split=[{"id": "docs", "title": "Docs"}], plan_id=waiting_draft(db))["id"]
    plans.decide(db, pid, 1, True, approval=PERSON_IN_APP, then_build=True)

    token = "ghp_" + "ab" * 18
    result = supervisor_recovery.complete_plan_card(pid, "docs", 1, f"Checked with {token}")
    stored = db.conn.execute("SELECT summary FROM plan_card_completions WHERE plan_id=?", (pid,)).fetchone()[0]
    assert token not in stored and token not in result


@pytest.mark.parametrize("build_next", [
    pytest.param(False, id="paused-draft", marks=pytest.mark.variant(
        "while a draft is open, a card finished directly in the built version must stay finished")),
    pytest.param(True, id="next-build", marks=pytest.mark.variant(
        "a rebuilt split carries the completion to a renamed card but leaves changed work assignable")),
])
def test_direct_completion_follows_unchanged_work(db, git_session, build_next):
    import asyncio

    from brindle import supervisor_recovery, visual_offers
    from brindle.approval_sources import PERSON_IN_APP
    from test_plans import PLAN

    boss, started = git_session
    visual_offers.person_spoke(db, boss, "Make a planning doc.")
    pid = plans.propose(db, boss, PLAN, split=[{"id": "docs", "title": "Docs"}], plan_id=waiting_draft(db))["id"]
    plans.decide(db, pid, 1, True, approval=PERSON_IN_APP, then_build=True)
    supervisor_recovery.complete_plan_card(pid, "docs", 1, "Built the docs locally.")
    plans.start_draft(db, pid, author="supervisor")
    plans.edit(db, boss, pid, [{"op": "lede", "markdown": "# Revised plan"}],
               split=[{"id": "manual", "title": "Docs"}, {"id": "docs", "title": "New docs"}])

    if build_next:
        rev = plans.get(db, pid)["rev"]
        plans.decide(db, pid, rev, True, approval=PERSON_IN_APP, then_build=True)
        assert [c["state"] for c in plans._board(db, plans.get(db, pid))] == ["merged", "queued"]
        asyncio.run(mcp_server.assign("developer", "Duplicate docs", plan_worker=f"{pid}:manual"))
        assert not db.list_tasks()
        asyncio.run(mcp_server.assign("developer", "Build new docs", plan_worker=f"{pid}:docs"))
        assert len(started) == 1
        with pytest.raises(ToolError):
            supervisor_recovery.complete_plan_card(pid, "docs", 2, "Different work")
    else:
        # This id still names the completed card of the build while the draft is open.
        asyncio.run(mcp_server.assign("developer", "Duplicate docs", plan_worker=f"{pid}:docs"))
        assert not db.list_tasks()


def test_supervisor_reads_plan_state(db, parts):
    pid, _lib, _net = parts
    first = state(pid)
    assert (first["label"], first["phase"], first["versions"], first["gate"], first["paused"],
            first["library"]) == ("Draft", "draft", [], None, None, None)

    mcp_server.ask_plan_approval(pid)
    asked = state(pid)
    assert (asked["label"], asked["phase"], [v["state"] for v in asked["versions"]]) == \
        ("Version 1", "asking", ["asking"])

    # The person approved and built version 1; the supervisor's next revision opens a draft that pauses it.
    db.conn.execute("UPDATE plan_versions SET state='building' WHERE plan_id=?", (pid,))
    db.conn.execute("UPDATE plans SET state='approved' WHERE id=?", (pid,))
    plans.start_draft(db, pid, author="supervisor")
    paused = state(pid)
    assert (paused["label"], paused["phase"]) == ("Draft", "paused")
    assert paused["paused"]["version"] == 1 and paused["paused"]["ways_out"] == ["build_next", "discard_draft"]

    with pytest.raises(ToolError):      # a plan of no session of this supervisor's
        mcp_server.read_plan_state("not-a-plan")


def test_supervisor_resend(db, parts, backend, monkeypatch):
    pid, lib, net = parts
    monkeypatch.setattr(ad, "_session", lambda client=None, store=None: (net["client"], net["store"]))
    sd.share(db, pid, TEAM, reviewers=[{"sub": "user_1", "required": True}], **net)
    revise = lib.revise
    backend.routes[f"POST {DESIGN}/revisions"] = lambda f, h: (403, {})
    plan_docs.edit(db, pid, 1, "summary", 0, "Workers", "Hosts")
    sd.sync_open(db, **net)
    posts = lambda: len(sent(backend, f"POST {DESIGN}/revisions"))      # noqa: E731

    stuck = state(pid)
    assert stuck["gate"] is None and posts() == 1      # a draft: no gate, but its Library copy is behind
    assert stuck["library"]["behind"] and stuck["library"]["text_refused"]["status"] == 403

    # Another send is in flight: resending respects it and posts nothing more.
    db.conn.execute("UPDATE plan_shares SET claimed_at=? WHERE plan_id=?", (time.time(), pid))
    mcp_server.resend_plan_sync(pid)
    assert state(pid)["library"]["behind"] and posts() == 1

    db.conn.execute("UPDATE plan_shares SET claimed_at=NULL WHERE plan_id=?", (pid,))
    backend.routes[f"POST {DESIGN}/revisions"] = revise
    mcp_server.resend_plan_sync(pid)
    landed = state(pid)
    assert posts() == 2
    assert not landed["library"]["behind"] and landed["library"]["text_refused"] is None


def test_supervisor_share_viewer_only(db, parts, backend, monkeypatch):
    pid, _lib, net = parts
    monkeypatch.setattr(ad, "_session", lambda client=None, store=None: (net["client"], net["store"]))
    shares = lambda: sent(backend, f"POST {BASE}/share")      # noqa: E731

    # Edit access and any required reviewer (named so, or by default) are refused before the Library is asked.
    for refused in ({"access": "edit"}, {"reviewers": [{"sub": "user_1", "required": True}]},
                    {"reviewers": [{"sub": "user_1"}]}):
        with pytest.raises(ToolError):
            mcp_server.share_plan(pid, "t_1", **refused)
    assert sd.link(db, pid) is None and shares() == []

    mcp_server.share_plan(pid, "t_1")
    mcp_server.share_plan(pid, "t_1", access="comment")
    assert [form["access"] for form in shares()] == ["view", "comment"]

    # Asking is as far as the supervisor goes: the engine refuses a build without the person's approval,
    # and the version stays asking.
    mcp_server.ask_plan_approval(pid)
    with pytest.raises(ServiceError):
        plans.build(db, pid, 1, approval=None)
    assert [v["state"] for v in state(pid)["versions"]] == ["asking"]
