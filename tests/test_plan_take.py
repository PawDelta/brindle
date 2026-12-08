"""Build a shared plan from the board on a machine it was not written on
(docs/design/plan-ownership-spec.md, w6): the server's claim, the import as an approved plan,
and a linked assign that starts at once."""

import asyncio
import json

import pytest

from brindle import mcp_server, plan_docs, plans
from brindle import plan_ownership as po
from test_plan_taken import ownership
from test_plans import DECISIONS, PLAN, session  # noqa: F401 - session is a fixture

DOC = "doc_plan1"
# The approved revision as the Library's design detail gives it (the parts an import reads).
# ``confirmed`` is the viewer's own vote (the builder, Priya); the author's pick is in ``votes``.
VIEW = {"rev": 3, "title": "Org presets", "markdown": PLAN, "ask": "Presets per org.",
        "decisions": [{**DECISIONS[0], "votes": {"org": ["u_priya"], "repo": ["u_maya"]}, "confirmed": "org"}],
        "split": [{"id": "schema", "title": "Schema"}], "created_by": "u_maya"}


@pytest.mark.xfail(strict=True, raises=NotImplementedError, reason="w6 replaces plan_ownership.import_plan")
def test_build_imports_the_approved_plan_and_a_linked_assign_starts(db, session):
    boss, started = session
    pid = po.import_plan(db, DOC, VIEW, ownership("build"), root_id=boss.id)
    assert plans.get(db, pid)["root_id"] == boss.id
    assert plans.get(db, pid)["state"] == "approved"
    origin = json.loads(db.conn.execute("SELECT origin FROM plans WHERE id=?", (pid,)).fetchone()["origin"])
    assert (origin["doc_id"], origin["rev"], origin["author"]) == (DOC, 3, "u_maya")
    # The author's approval picks reach the build (F1), not the builder's own vote.
    assert plan_docs.confirmed(db, plans.get(db, pid)) == {"d1": "repo"}
    asyncio.run(mcp_server.assign("developer", "schema", plan_worker=f"{pid}:schema"))
    assert started == ["schema"]
