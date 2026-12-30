"""Progress for the plan this machine builds, published to the Library (docs/design/plan-ownership/spec.md,
w8): each split worker's state from ``plans._board``, with the build claim it belongs to."""

import asyncio
import json
from types import SimpleNamespace

import pytest

from brindle import mcp_server, plan_docs, plan_progress, plans, visual_offers
from brindle import plan_ownership as po
from brindle.approval_sources import PERSON_IN_APP
from brindle.pro import analysis_docs as ad
from brindle.pro import auth, license, shared_docs, shared_reader
from test_plan_taken import FIXTURES, ownership
from test_plans import PLAN, _shared, session  # noqa: F401 - session is a fixture
from plan_drafts import waiting_draft


def _building(db, boss, by: str = "u_priya") -> tuple[str, dict, str]:
    """An approved shared plan whose stored ownership block says ``by`` owns and builds it,
    and its one split worker's task, started: ``(plan id, the block, task id)``."""
    visual_offers.person_spoke(db, boss, "Make a planning doc.")
    pid = plans.propose(db, boss, PLAN, split=[{"id": "schema", "title": "Schema"}], plan_id=waiting_draft(db))["id"]
    plans.decide(db, pid, 1, True, approval=PERSON_IN_APP, then_build=True)
    _shared(db, pid, {"rev": 1, "reviewers": [], "sign_offs": []})
    block = ownership("build")                  # a sync stored this build claim
    block["owner"]["id"] = block["build"]["by"]["id"] = by
    with db.tx() as c:
        c.execute("UPDATE plan_shares SET review=json_set(review, '$.owner', json(?), '$.build', json(?))"
                  " WHERE plan_id=?", (json.dumps(block["owner"]), json.dumps(block["build"]), pid))
    asyncio.run(mcp_server.assign("developer", "schema", plan_worker=f"{pid}:schema"))
    (link,) = db.conn.execute("SELECT task_id FROM plan_tasks WHERE plan_id=?", (pid,)).fetchall()
    return pid, block, link["task_id"]


def _server(monkeypatch, answers: list) -> list:
    """A fake Library: each call takes the next answer (an exception is raised); the calls are returned."""
    sent = []

    def call(method, path, body=None, **kw):
        sent.append((method, path, body))
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(ad, "_call", call)
    return sent


def _fixture(name: str) -> tuple[int, dict]:
    reply = json.loads((FIXTURES / f"{name}.json").read_text())
    return reply["status"], reply["body"]


@pytest.mark.variant("the progress request itself: its method and path, the claim of the build held and the session; "
                     "the other publish tests check only the workers, so a report under a stale claim passes them")
def test_merging_a_plan_task_publishes_its_state_to_the_library(db, session, monkeypatch):
    boss, _ = session
    pid, block, task_id = _building(db, boss)
    db.update_task(task_id, state="merged")
    sent = _server(monkeypatch, [_fixture("progress.reply")])
    assert plan_progress.publish_progress(db, pid) is True
    ((method, path, body),) = sent
    assert (method, path) == (po.SERVER_METHOD[po.PROGRESS], po.SERVER_PATH.format(doc_id="doc", action=po.PROGRESS))
    assert body["claim"] == block["build"]["at"]
    assert body["workers"] == [{"id": "schema", "state": "merged"}]
    assert body["session"] == boss.id


@pytest.mark.parametrize("failure", [pytest.param("offline", marks=pytest.mark.variant(
    "a report that didn't arrive is sent again at the next pass with the board unchanged (publish_due), unlike a "
    "refused one; the release tests send one failed report once and never ask publish_due")), "invalid_worker"])
def test_a_publish_that_fails_is_sent_again_at_the_next_event(db, session, monkeypatch, failure):
    boss, _ = session
    pid, _, task_id = _building(db, boss)
    offline = failure == "offline"
    first = auth.TransportError("no route to 10.0.0.1") if offline else _fixture("progress.invalid_worker")
    sent = _server(monkeypatch, [first, _fixture("progress.reply"), _fixture("progress.reply")])
    assert plan_progress.publish_due(db, pid) is False          # the task started: not taken, recorded
    # The next pass, the board unchanged: a failure is sent again as it is (a last merge must land);
    # a body the Library refused waits for a change, since it would be refused again.
    assert plan_progress.publish_due(db, pid) is (True if offline else None)
    db.update_task(task_id, state="merged")                     # the next event: it merges
    assert plan_progress.publish_due(db, pid) is True
    working, merged = [{"id": "schema", "state": "working"}], [{"id": "schema", "state": "merged"}]
    assert [b["workers"] for _, _, b in sent] == ([working, working, merged] if offline else [working, merged])
    assert plan_progress.publish_due(db, pid) is None           # nothing new: nothing sent


@pytest.mark.variant("a draft reopens the building plan and changes its split: progress must still go out, "
                     "with the built version's workers")
def test_progress_is_published_while_a_draft_revises_the_building_plan(db, session, monkeypatch):
    boss, _ = session
    pid, _, task_id = _building(db, boss)
    monkeypatch.setattr(plans, "_library_draft", lambda *a, **kw: None)     # the Library opens its draft
    plans.start_draft(db, pid, author=plan_docs.PERSON)         # the plan is open again; its worker runs on
    plans.propose(db, boss, PLAN, split=[{"id": "schema", "title": "Schema"}, {"id": "ui", "title": "UI"}],
                  plan_id=pid)                                  # the draft adds a worker the build doesn't have
    db.update_task(task_id, state="merged")
    sent = _server(monkeypatch, [_fixture("progress.reply")])
    assert plan_progress.sweep(db, "u_priya") == 1
    assert [b["workers"] for _, _, b in sent] == [[{"id": "schema", "state": "merged"}]]


def test_a_stale_claim_refusal_stops_publishing_for_that_claim(db, session, monkeypatch):
    boss, _ = session
    pid, _, task_id = _building(db, boss)
    sent = _server(monkeypatch, [_fixture("progress.forbidden")])
    assert plan_progress.publish_due(db, pid) is False          # the build was released meanwhile
    db.update_task(task_id, state="merged")
    assert plan_progress.publish_due(db, pid) is None
    assert plan_progress.publish_progress(db, pid) is False
    assert len(sent) == 1


@pytest.mark.parametrize("builder", [pytest.param("me", marks=pytest.mark.variant(
    "sync_open's query (SQL, no line of its own) must take an approved plan this account builds")), pytest.param("someone else", marks=pytest.mark.variant(
    "an approved plan another account builds must be neither synced nor published from here"))])
def test_background_sync_covers_the_approved_plans_this_account_builds(db, session, monkeypatch, builder):
    boss, _ = session
    pid, _, _ = _building(db, boss, by="u_priya" if builder == "me" else "u_maya")
    synced = []
    monkeypatch.setattr(shared_docs, "sync", lambda db_, plan_id, **kw: synced.append(plan_id) or {})
    monkeypatch.setattr(shared_docs, "save_owed", lambda *a, **kw: None)
    monkeypatch.setattr(shared_docs, "_send_unshares", lambda *a, **kw: None)
    monkeypatch.setattr(shared_reader, "drain_pending", lambda *a, **kw: None)
    monkeypatch.setattr(ad, "_session", lambda client=None, store=None: (None, None))
    monkeypatch.setattr(license, "current", lambda **kw: SimpleNamespace(
        sub="u_priya", org_id="org_1", in_grace=False, features=frozenset((ad.FEATURE, shared_docs.TEAM_FEATURE))))
    sent = _server(monkeypatch, [_fixture("progress.reply")])
    shared_docs.sync_open(db)
    mine = builder == "me"
    assert synced == ([pid] if mine else [])
    assert [b["workers"] for _, _, b in sent] == ([[{"id": "schema", "state": "working"}]] if mine else [])


@pytest.mark.parametrize("claimed", [
    pytest.param(1, marks=pytest.mark.variant(
        "this copy builds a newer version than the claim (its Build couldn't reach the Library): the next sync must "
        "claim it, and nothing be reported under the old claim before")),
    pytest.param(3, marks=pytest.mark.variant(
        "another copy builds a newer version: this one must neither report its own work under that claim, which "
        "shipped the new version, nor claim the build back"))])
def test_a_copy_reports_only_on_the_version_it_builds(db, session, monkeypatch, claimed):
    boss, _ = session
    pid, block, _task = _building(db, boss, "me")
    signed = [{"sub": "me", "rev": 2, "at": 5.0}]
    block["build"]["rev"] = claimed
    with db.tx() as c:
        c.execute("UPDATE plan_versions SET library_rev=2 WHERE plan_id=?", (pid,))
        c.execute("UPDATE plan_shares SET review=json_set(review, '$.build.rev', ?, '$.sign_offs', json(?))"
                  " WHERE plan_id=?", (claimed, json.dumps(signed), pid))
    sent = _server(monkeypatch, [])
    assert plan_progress.sweep(db, "me") == 0 and sent == []
    if claimed == 3:        # nor a copy approved here and built only on another machine
        with db.tx() as c:
            c.execute("UPDATE plan_versions SET state='approved' WHERE plan_id=?", (pid,))
        assert plan_progress.sweep(db, "me") == 0 and sent == [] and not po._holds_build(db, pid)
        with db.tx() as c:
            c.execute("UPDATE plan_versions SET state='building' WHERE plan_id=?", (pid,))

    moved = {**block, "build": {**block["build"], "rev": 2, "at": block["build"]["at"] + 1}}
    monkeypatch.setattr(po, "share_repo_key", lambda p, **kw: None)
    monkeypatch.setattr(po, "_key_missing", lambda *a, **kw: False)
    sent = _server(monkeypatch, [(200, {"ownership": moved})] * 3)
    po.at_sync(db, pid, {"ownership": block})

    if claimed == 3:
        assert sent == []
        return
    assert [(path.rsplit("/", 1)[1], body.get("rev"), body.get("claim")) for _, path, body in sent] == [
        ("build", 2, None), ("progress", None, moved["build"]["at"]), ("sync", None, None)]
