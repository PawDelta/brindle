"""Document history keeps actions after mutable review state moves on."""

from types import SimpleNamespace

import pytest
from starlette.testclient import TestClient

from brindle import plan_docs, plans, visual_offers
from brindle.daemon.app import build_app
from brindle.pro import live_docs, shared_docs
from test_plans import AUTH, DECISIONS, TOKEN, session  # noqa: F401
from plan_drafts import waiting_draft


@pytest.fixture(autouse=True)
def signed_in(monkeypatch):
    """The account that shared these plans is the one signed in."""
    monkeypatch.setattr(shared_docs, "signed_in", lambda store=None: SimpleNamespace(sub="owner", org_id="org"))


def test_timeline_and_revision_changes_through_daemon(db, session):
    boss, _ = session
    visual_offers.person_spoke(db, boss, "Make a planning doc.")
    pid = plans.propose(db, boss, "# Design", DECISIONS, sections=[
        {"id": "summary", "title": "Summary", "markdown": "The old text."},
        {"id": "removed", "title": "Removed", "markdown": "Keep in history."},
    ], plan_id=waiting_draft(db))["id"]
    plan_docs.edit(db, pid, 1, "summary", 4, "old", "new")
    with db.tx() as c:
        c.execute("INSERT INTO plan_shares (plan_id, owner, doc_id, remote_rev, local_rev) VALUES (?,?,?,?,?)",
                  (pid, "owner", "shared-doc", 8, 2))
    shared_docs.record_freeze(db, "shared-doc", 8, False, 20)
    view = {"rev": 8, "sign_offs": [{"sub": "dana", "rev": 8, "at": 21}]}
    shared_docs._remember(db, pid, view)
    shared_docs._remember(db, pid, view)
    live_docs._frozen_version(db, "shared-doc", 8, {
        "rev": 8, "sign_offs": [{"sub": "lee", "rev": 8, "at": 21.5}]})
    shared_docs.record_freeze(db, "shared-doc", 8, True, 22)
    shared_docs._remember(db, pid, {"rev": 8, "sign_offs": []})
    shared_docs._remember(db, pid, {"rev": 9, "draft": {"frozen": 9}})
    shared_docs._remember(db, pid, {"rev": 9, "draft": {"frozen": None}})
    with TestClient(build_app(TOKEN), headers=AUTH) as client:
        events = client.get(f"/v1/plans/{pid}/history").json()["events"]
        observed = [e for e in events if e["version"] == 9]
        assert {e["kind"] for e in observed} == {"freeze", "reopen"}
        assert all(e["rev"] is None and e["observed"] and e["at"] > 0 for e in observed)
        actions = [e for e in events if e["version"] == 8]
        assert [(e["kind"], e["actor"], e["at"], e["rev"], e["version"]) for e in actions] == [
            ("reopen", "person", 22, 2, 8), ("sign_off", "teammate:lee", 21.5, 2, 8),
            ("sign_off", "teammate:dana", 21, 2, 8),
            ("freeze", "person", 20, 2, 8)]
        assert len([e for e in events if e["kind"] == "revision"]) == 2
        comparison = client.get(f"/v1/plans/{pid}/revisions/2/changes").json()
        change = comparison["changes"][0]
        assert change["section"] == "summary"
        assert change["spans"] == [{"kind": "replace", "before_start": 4, "before_end": 7,
                                     "start": 4, "end": 7, "before": "old", "after": "new"}]
        assert comparison["previous"]["sections"][0]["markdown"] == "The old text."
        assert comparison["revision"]["sections"][0]["markdown"] == "The new text."
        first = client.get(f"/v1/plans/{pid}/revisions/1/changes").json()
        assert first["previous"] is None
        assert "decision:d1" in {c["section"] for c in first["changes"]}
        assert client.get(f"/v1/plans/{pid}/revisions/999/changes").status_code == 404
        assert client.get("/v1/plans/missing/history").status_code == 404
        assert plans.get(db, pid)["rev"] == 2
        with db.tx() as c:
            visual_offers._grant(c, "boss", "plan")      # the revision a redirect asks for
        plans.propose(db, boss, "# Design", [{**DECISIONS[0], "mine": "repo"}], plan_id=pid, base="r2",
                      sections=[{"id": "summary", "title": "Renamed", "markdown": "The new text."}])
        structural = client.get(f"/v1/plans/{pid}/revisions/3/changes").json()
        changed = {c["section"]: c for c in structural["changes"]}
        assert changed["removed"]["after"] is None
        assert changed["summary"]["before"]["title"] != changed["summary"]["after"]["title"]
        assert changed["decision:d1"]["spans"]
        assert "removed" not in {s["id"] for s in structural["document"]}

        changes = f"/v1/plans/{pid}/revisions/3/changes"
        assert structural["previous"]["rev"] == 2
        chosen = client.get(changes, params={"against": 1}).json()
        assert (chosen["revision"]["rev"], chosen["previous"]["rev"]) == (3, 1)
        summary = next(c for c in chosen["changes"] if c["section"] == "summary")
        assert (summary["before"]["markdown"], summary["after"]["markdown"]) == ("The old text.", "The new text.")
        assert client.get(changes, params={"against": 2}).json() == structural
        refused = {raw: client.get(changes, params={"against": raw}).status_code
                   for raw in ("", "x", "0", "-1", "1.5", "\u00b2", "9" * 5000, "3", "999",
                               str(2**53 - 1), str(2**53))}
        assert refused == {**dict.fromkeys(refused, 400), "999": 404, str(2**53 - 1): 404}
        # A revision that exists but is later than the one compared.
        assert client.get(f"/v1/plans/{pid}/revisions/2/changes", params={"against": 3}).status_code == 400
        assert client.get(f"/v1/plans/{pid}/revisions/999/changes", params={"against": 1}).status_code == 404


def test_relay_records_confirmed_actions_and_not_refusals(db, session, monkeypatch):
    import asyncio

    boss, _ = session
    visual_offers.person_spoke(db, boss, "Make a planning doc.")
    pid = plans.propose(db, boss, "# Design", sections=[{"title": "Summary", "markdown": "Text"}], plan_id=waiting_draft(db))["id"]
    with db.tx() as c:
        c.execute("INSERT INTO plan_shares (plan_id, owner, doc_id, remote_rev, local_rev) VALUES (?,?,?,?,?)",
                  (pid, "owner", "shared-doc", 5, 1))
    state = {"frozen": None, "refuse": False}

    def library(doc_id, reopen):
        if state["refuse"]:
            raise RuntimeError("refused")
        state["frozen"] = None if reopen else 5
        return state["frozen"]

    monkeypatch.setattr(live_docs, "_library_freeze", library)

    async def run():
        manager = live_docs.Manager(db_factory=lambda: db, drive=False, clock=lambda: 30,
                                   review=lambda doc_id: {"rev": 5, "sign_offs": []})
        # Use the actual dispatch while keeping the test database on its owning thread.
        async def work(fn, *args):
            return fn(db, *args)

        manager.work = work
        link = manager.link("shared-doc")
        assert await manager.freeze("shared-doc") is None
        assert await manager.freeze("shared-doc") is None
        state["refuse"] = True
        assert await manager.freeze("shared-doc", reopen=True) is not None
        assert link.frozen == 5
        state["refuse"] = False
        assert await manager.freeze("shared-doc", reopen=True) is None
        manager._pool.shutdown(wait=True)

    asyncio.run(run())
    shared_docs.remember_live_state(db, "shared-doc", 5, "owner", 40)
    shared_docs.remember_live_state(db, "shared-doc", None, "owner", 41)
    actions = [e for e in plan_docs.timeline(db, pid)["events"] if e["kind"] != "revision"]
    assert sorted(e["kind"] for e in actions) == ["freeze", "reopen"]
    assert all(e["at"] == 30 and not e["observed"] for e in actions)


@pytest.mark.variant("A retained share of the same Library document can take the relay's updates from the live reimport")
def test_relay_updates_reach_the_live_reimport_not_an_older_retained_share(db, session, monkeypatch):
    """A document reimported after its session was removed has two local plans: the
    relay's freeze, sign-offs and offline edits belong to the live one, and only for
    the account that shared it."""
    import time

    from brindle.db import Agent

    boss, _ = session
    sections = [{"id": "body", "title": "Body", "markdown": "World"}]
    visual_offers.person_spoke(db, boss, "Make a planning doc.")
    retained = plans.propose(db, boss, "# Design", sections=sections, plan_id=waiting_draft(db))["id"]
    db.delete_agent(boss.id)                                  # the session goes; its plan is retained
    again = Agent("boss2", boss.workspace_id, "supervisor", "claude", None, "interactive", "idle", "%2", None,
                  time.time(), headless=1)
    db.add_agent(again)
    visual_offers.person_spoke(db, again, "Make a planning doc.")
    live = plans.propose(db, again, "# Design", sections=sections, plan_id=waiting_draft(db))["id"]
    with db.tx() as c:
        for pid in (retained, live):
            c.execute("INSERT INTO plan_shares (plan_id, owner, doc_id, remote_rev, local_rev) VALUES (?,?,?,?,?)",
                      (pid, "owner", "shared-doc", 5, 1))
            c.execute("INSERT INTO live_doc_offline (doc_id, section, base, start, before, after, key)"
                      " VALUES ('shared-doc', 'body', 'World', 0, 'World', 'Earth', ?)", (pid,))
        c.execute("INSERT INTO plan_versions (plan_id, version, rev, state, asked_by, asked_at, library_rev)"
                  " VALUES (?, 4, 1, 'asking', 'person', 38, 5)", (live,))
    db.conn.execute("UPDATE plan_shares SET org_id='org' WHERE doc_id='shared-doc'")
    identity = SimpleNamespace(sub=None, org_id="other")
    monkeypatch.setattr(shared_docs, "signed_in", lambda store=None: identity)

    def actions(pid):
        return [(e["kind"], e["actor"]) for e in plan_docs.timeline(db, pid)["events"] if e["kind"] != "revision"]

    review = {"rev": 5, "sign_offs": [{"sub": "lee", "rev": 5, "at": 41}],
              "versions": [{"rev": 5, "version": 5, "state": "withdrawn"}, {"rev": 5, "version": 6, "state": "asking"}]}
    shared_docs.remember_live_state(db, "shared-doc", 5, "dana", 40)       # nobody verified: nothing is kept
    identity.sub = "lee"
    teammate_version = live_docs._frozen_version(db, "shared-doc", 5, review)
    assert (teammate_version["id"], teammate_version["approvalNumber"]) == (5, 6)
    assert actions(live) == actions(retained) == []
    identity.sub = "owner"
    assert live_docs._frozen_version(db, "shared-doc", 5, review)["localVersion"] is None
    assert live_docs._frozen_version(db, "shared-doc", 5)["localVersion"] is None
    assert actions(live) == []
    identity.org_id = "org"
    shared_docs.remember_live_state(db, "shared-doc", 5, "dana", 40)
    author_version = live_docs._frozen_version(db, "shared-doc", 5, review)
    assert (author_version["id"], author_version["approvalNumber"]) == (5, 6)
    # The Library's 6 is this copy's 4: the reader tells they are one freeze by this.
    assert (author_version["localVersion"], teammate_version["localVersion"]) == (4, None)
    assert live_docs._frozen_version(db, "shared-doc", 5)["approvalNumber"] == 4
    shared_docs.record_freeze(db, "shared-doc", 5, True, 42)
    assert live_docs._file_offline(db, "shared-doc") == 0
    assert actions(retained) == []
    assert actions(live) == [("reopen", "person"), ("sign_off", "teammate:lee"), ("freeze", "teammate:dana")]
    filed = {pid: db.conn.execute("SELECT COUNT(*) FROM plan_threads WHERE plan_id=? AND kind='suggestion'",
                                  (pid,)).fetchone()[0] for pid in (retained, live)}
    assert filed == {retained: 0, live: 2}


def test_live_join_and_reconcile_archive_remote_freeze_and_reopen_without_sync(db, session):
    import asyncio

    from test_live_docs import Clock, FakeRelay, REVISION

    boss, _ = session
    visual_offers.person_spoke(db, boss, "Make a planning doc.")
    pid = plans.propose(db, boss, REVISION["lede"], sections=[
        {"id": "body", "title": "Body", "markdown": REVISION["body"]}], plan_id=waiting_draft(db))["id"]
    with db.tx() as c:
        c.execute("INSERT INTO plan_shares (plan_id, owner, doc_id, remote_rev, local_rev) VALUES (?,?,?,?,?)",
                  (pid, "owner", "doc1", 8, 1))
    clock = Clock()

    async def run():
        relay = FakeRelay(clock, author="remote-author")
        relay.frozen = 8
        manager = live_docs.Manager(relay.transport("owner"), db_factory=lambda: db, drive=False, clock=clock,
                                   review=lambda doc_id: {"rev": 8, "sign_offs": [
                                       {"sub": "dana", "rev": 8, "at": clock() - 1}]})

        async def work(fn, *args):
            return fn(db, *args)

        manager.work = work
        try:
            link = manager.link("doc1")
            await link.connect()
            await link.note_version()
            clock.now += 10
            relay.frozen = None
            await link.reconcile()
            assert link.frozen is None
            await link.note_version()
        finally:
            await manager.stop()

    asyncio.run(run())
    events = [e for e in plan_docs.timeline(db, pid)["events"] if e["kind"] != "revision"]
    assert [(e["kind"], e["actor"], e["at"], e["observed"]) for e in events] == [
        ("reopen", "teammate:remote-author", clock(), True),
        ("freeze", "teammate:remote-author", clock() - 10, True),
        ("sign_off", "teammate:dana", clock() - 11, False)]
