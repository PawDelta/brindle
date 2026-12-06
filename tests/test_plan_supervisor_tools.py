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
from test_plans import session  # noqa: F401 - fixture
from test_shared_plan_docs import BASE, DESIGN, TEAM, parts, sent  # noqa: F401 - parts is a fixture


def state(pid: str) -> dict:
    return json.loads(mcp_server.read_plan_state(pid))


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
    assert stuck["gate"]["state"] == "refused" and posts() == 1
    assert stuck["library"]["behind"] and stuck["library"]["text_refused"]["status"] == 403

    # Another send is in flight: resending respects it and posts nothing more.
    db.conn.execute("UPDATE plan_shares SET claimed_at=? WHERE plan_id=?", (time.time(), pid))
    mcp_server.resend_plan_sync(pid)
    assert state(pid)["gate"]["state"] == "refused" and posts() == 1

    db.conn.execute("UPDATE plan_shares SET claimed_at=NULL WHERE plan_id=?", (pid,))
    backend.routes[f"POST {DESIGN}/revisions"] = revise
    mcp_server.resend_plan_sync(pid)
    landed = state(pid)
    assert (landed["gate"]["state"], posts()) == ("waiting", 2)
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
