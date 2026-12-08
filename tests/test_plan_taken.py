"""A local copy of a shared plan its person no longer owns (docs/design/plan-ownership-spec.md, w7):
the author's copy, once someone else owns the plan, becomes ``taken`` and cannot be built."""

import json
from pathlib import Path

import pytest

from brindle import plan_ownership as po
from brindle import plans, visual_offers
from brindle.approval_sources import PERSON_IN_APP
from brindle.service.errors import ServiceError
from test_plans import PLAN, _shared, session  # noqa: F401 - session is a fixture

FIXTURES = Path(__file__).parent / "fixtures" / "plan_ownership"


def ownership(name: str) -> dict:
    """The ownership block of a server reply fixture (``take``: Priya owns the plan)."""
    return json.loads((FIXTURES / f"{name}.reply.json").read_text())["body"]["ownership"]


def approved_shared_plan(db, boss) -> str:
    """A plan written on this machine, approved here and linked to its Library document."""
    visual_offers.person_spoke(db, boss, "Make a planning doc.")
    pid = plans.propose(db, boss, PLAN, split=[{"id": "schema", "title": "Schema"}])["id"]
    plans.decide(db, pid, 1, True, approval=PERSON_IN_APP)
    _shared(db, pid, {"rev": 1, "reviewers": [], "sign_offs": []})
    return pid


@pytest.mark.xfail(strict=True, raises=NotImplementedError, reason="w7 replaces plan_ownership.apply_ownership")
def test_authors_copy_cannot_be_built_once_someone_else_owns_the_plan(db, session):
    boss, started = session
    pid = approved_shared_plan(db, boss)
    po.apply_ownership(db, pid, ownership("take"))          # a sync learns Priya owns it now
    assert plans.get(db, pid)["state"] == po.TAKEN
    with pytest.raises(ServiceError):
        plans.build(db, pid, 1, approval=PERSON_IN_APP)
    assert started == []
