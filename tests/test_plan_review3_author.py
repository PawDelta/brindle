"""An author who builds their own plan on another machine (review 3 of PR #640, item 3): the
picks the import keeps are the person's own, and a sync sends none of them again."""
from types import SimpleNamespace

import pytest

from brindle import plans
from brindle import plan_ownership as po
from brindle.pro import analysis_docs as ad
from brindle.pro import license, shared_docs, shared_reader
from test_plan_take import DOC, VIEW
from test_plan_taken import ownership
from test_plans import session  # noqa: F401 - session is a fixture


@pytest.mark.variant(
    "the builder is the author: the import's voter is a one-line conditional, so the regression (picks shown as "
    "teammate:<author>, or re-sent as new votes) adds no line or branch coverage over the teammate-builder tests")
def test_author_builds_own_plan_elsewhere_sees_own_picks_and_sync_sends_none(db, session, monkeypatch):
    boss, _ = session
    maya = {"id": "u_maya", "name": "Maya"}
    block = ownership("build")
    block = {**block, "owner": {**block["owner"], **maya}, "build": {**block["build"], "by": maya}}
    # The Library answers the author, Maya: ``confirmed`` is her own vote, the same as hers in ``votes``.
    head = {**VIEW, "decisions": [{**VIEW["decisions"][0], "confirmed": "repo"}], "ownership": block}
    pid = po.import_plan(db, DOC, head, block, root_id=boss.id)
    d = plans.to_dto(db, plans.get(db, pid))["decisions"][0]
    assert (d["confirmed"], d["votes"]) == ("repo", {"repo": ["person"]})
    sent = []

    def call(method, path, body=None, **kw):
        sent.append((method, path))
        return 200, (head if method == "GET" else {})
    monkeypatch.setattr(ad, "_call", call)
    monkeypatch.setattr(ad, "_session", lambda client=None, store=None: (None, None))
    monkeypatch.setattr(license, "current", lambda **kw: SimpleNamespace(
        sub="u_maya", org_id="org_1", in_grace=False, features=frozenset((ad.FEATURE, shared_docs.TEAM_FEATURE))))
    monkeypatch.setattr(shared_docs, "save_owed", lambda *a, **kw: None)
    monkeypatch.setattr(shared_docs, "_send_unshares", lambda *a, **kw: None)
    monkeypatch.setattr(shared_reader, "drain_pending", lambda *a, **kw: None)
    assert shared_docs.sync_open(db) == 1
    # Her picks are already her votes on the Library: the sync posts none of them again.
    assert [p for m, p in sent if m == "POST" and p.endswith("/votes")] == []
