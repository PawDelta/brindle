"""A plan that isn't shared yet, linked to one of the person's Library tasks
(plan_ownership.attach_task): linking stays on this machine, and the plan's first
share writes it into the task's own document (shared_docs._into_task)."""

import copy
import json

import pytest
from starlette.testclient import TestClient

from brindle import plan_ownership, task_plan_suggestions
from brindle.daemon.app import build_app
from brindle.db import DB
from brindle.pro import auth, share_access, shared_docs
from brindle.service.errors import ServiceError

from test_plan_library_save import NOW, ROOT, Library, doc_of, library, new_plan, revise, session  # noqa: F401

TEAM = {"kind": "group", "id": "t_1"}
TASK = "task1"
PLAN = "v_00000000000a"


def text(body: str) -> dict:
    return {"lede": "", "sections": [{"id": "goal", "title": "Goal", "kind": "markdown", "markdown": body,
                                      "caption": None}], "decisions": [], "split": [], "ask": None}


class Tasks(Library):
    """The Library with a task in it: David's document, given to this account. ``lose``: the plan lands in it
    and the answer never comes. A document's ``refuses`` is how it answers a plan, whatever it was read as."""

    def __init__(self):
        super().__init__()
        self.lose, self.lose_share, self.refuse_delete, self.refuse_share = False, False, False, False
        self.publish_attempts = 0
        self.docs[TASK] = {"scope": {"kind": "user", "id": "david"}, "scopes": [dict(TEAM)], "source": {},
                           "heads": [text("Cold start is slow.")], "owner": "me"}

    def __call__(self, method, path, body=None, *, client=None, store=None, expect=None, keys=None):
        parts = path.split("?")[0].split("/")
        doc = self.docs.get(parts[2]) if len(parts) > 2 else None
        if self.down is None and len(parts) > 2:
            if doc is None:
                self.calls.append((method, path.split("?")[0]))
                return 404, {"error": "not_found"}
            if parts[3:] == ["share"] and self.refuse_share:
                return 403, {"error": "forbidden"}
            if method == "POST" and parts[3:] == ["share"]:
                self.calls.append((method, path.split("?")[0]))
                if body["scope"] not in doc["scopes"]:
                    doc["scopes"].append(body["scope"])
                if self.lose_share:
                    raise auth.TransportError("no answer")
                return 200, {}
            if parts[3:] == ["design", "task", "publish"]:
                self.publish_attempts += 1
                if "refuses" in doc:
                    return doc["refuses"]
                if body["expect"] != {"task_version": len(doc["heads"])}:
                    return 409, {"error": "task_changed"}
                self.calls.append((method, path))
                doc["heads"].append(body["design"])
                doc["title"] = body["title"]
                if self.lose:
                    raise auth.TransportError("no answer")
                return 200, {"id": parts[2], "version": len(doc["heads"])}
            if method == "DELETE":
                self.calls.append((method, path.split("?")[0]))
                if self.refuse_delete:
                    return 503, {"error": "unavailable"}
                if len(parts) == 6 and parts[3] == "share":
                    scope = {"kind": parts[4], "id": parts[5]}
                    doc["scopes"] = [s for s in doc["scopes"] if s != scope]
                    return 200, {"deleted": parts[2]}
                del self.docs[parts[2]]
                return 200, {"deleted": parts[2]}
            if method == "GET" and "revisions" in parts:
                return 200, {**copy.deepcopy(doc["heads"][int(parts[-1]) - 1]), "rev": int(parts[-1])}
            if method == "GET" and parts[-1] == "design":
                return 200, self.view(doc)
            if method == "GET" and len(parts) == 3:
                return 200, {"id": parts[2], "kind": "backlog_item", "title": doc.get("title", "Cold start"),
                             "version": len(doc["heads"]), "scope": doc["scope"], "scopes": doc["scopes"]}
        return super().__call__(method, path, body, client=client, store=store, expect=expect)

    def view(self, doc):
        return {**copy.deepcopy(doc["heads"][-1]), "rev": len(doc["heads"]), "author": "david", "draft": None,
                "permissions": {"ana": {"can_comment": True}}, "reviewers": [],
                "ownership": {"owner": {"id": doc.get("owner", "me")}}}

    def writes(self):
        return [c for c in self.calls if c[0] != "GET"]


@pytest.fixture
def tasks(library, monkeypatch):  # noqa: F811
    from brindle.pro import analysis_docs, shared_reader

    fake = Tasks()
    fake.account = library.account
    monkeypatch.setattr(analysis_docs, "_call", fake)
    monkeypatch.setattr(shared_docs, "account", lambda store=None: "me")
    monkeypatch.setattr(shared_reader, "people", lambda *a, **kw: {"people": [
        {"id": "david", "display_name": "David", "email": ""}, {"id": "ana", "display_name": "Ana", "email": ""}]})
    return fake


@pytest.fixture
def plan(db, session, tasks):  # noqa: F811
    """A plan the background pass has saved privately already, as it usually has."""
    pid = new_plan(db, PLAN, "Answer from the snapshot.")
    assert shared_docs.save_private(db, pid, now=NOW) != TASK
    tasks.calls.clear()
    return pid


def refused(code, call, *args, **kw):
    with pytest.raises(ServiceError) as e:
        call(*args, **kw)
    assert (e.value.code, e.value.http_status) == (code, 409)


def test_a_linked_plan_is_shared_as_its_task_and_leaves_no_second_card(db, plan, tasks):
    app = TestClient(build_app("t" * 43), headers={"Authorization": f"Bearer {'t' * 43}"})
    link = {"task": TASK, "expect": {"plan_rev": 1, "task_version": 1}}

    first = app.post(f"/v1/plans/{plan}/task", json=link)
    assert first.status_code == 200 and first.json()["state"] == "paired"
    assert app.post(f"/v1/plans/{plan}/task", json=link).json() == first.json()
    gone = app.delete(f"/v1/plans/{plan}/task")
    assert (gone.status_code, gone.content) == (204, b"")
    assert task_plan_suggestions.link_of(db, plan) is None
    assert [tuple(r) for r in db.conn.execute("SELECT DISTINCT account, task_doc FROM task_link_answers")] == [("me", TASK)]
    assert app.post(f"/v1/plans/{plan}/task", json=link).status_code == 200
    linked = app.get(f"/v1/plans/{plan}/task-suggestion").json()["linked"]
    assert (linked["task"]["doc"], linked["task"]["title"], linked["can_unlink"]) == (TASK, "Cold start", True)
    assert tasks.writes() == []                         # linking and unlinking told the Library nothing

    # Who will read the plan: the task's teams and people, David included though it is David's document.
    readers = share_access.plan_access(db, plan)["task"]
    assert readers["scopes"] == [TEAM] and {p["name"] for p in readers["people"]} == {"David", "Ana"}

    private = doc_of(db, plan)
    tasks.refuse_delete = True
    shared_docs.share(db, plan, TEAM, now=NOW)

    assert tasks.text(TASK) == "Answer from the snapshot." and len(tasks.docs[TASK]["heads"]) == 2
    assert tasks.docs[TASK]["title"] == "Org presets"   # the plan's own
    assert shared_docs.link(db, plan)["doc_id"] == doc_of(db, plan) == TASK
    assert shared_docs.link(db, plan)["remote_rev"] == 2
    writes = [path for _, path in tasks.writes()]
    assert writes.index(f"/analysis-docs/{TASK}/design/task/publish") < writes.index(f"/analysis-docs/{private}")
    assert set(tasks.docs) == {TASK, private}           # its deletion failed: the background pass finishes it
    tasks.refuse_delete = False
    shared_docs.sync_open(db, now=NOW)
    assert set(tasks.docs) == {TASK}

    assert app.get(f"/v1/plans/{plan}/task-suggestion").json()["linked"]["can_unlink"] is False
    refused("plan_shared", plan_ownership.detach_task, db, plan)

    # Another copy of the plan knows only the document: what was answered here holds for it.
    with db.tx() as c:
        c.execute("DELETE FROM plans WHERE id=?", (plan,))
    again = new_plan(db, "v_00000000000b", "Answer from the snapshot.")
    with db.tx() as c:
        c.execute("UPDATE plans SET library_doc_id=? WHERE id=?", (TASK, again))
    assert task_plan_suggestions._open(db, again, "me") is None
    assert task_plan_suggestions._said_no(db, "me", task_plan_suggestions._plan(db, again)) == {TASK}


def test_a_share_whose_answer_was_lost_finishes_in_the_same_document(db, plan, tasks):
    plan_ownership.attach_task(db, plan, TASK)
    tasks.lose = True
    with pytest.raises(auth.TransportError):
        shared_docs.share(db, plan, TEAM, now=NOW)
    tasks.lose = False
    assert len(tasks.docs) == 2                         # unknown whether it landed: the private copy stays
    refused("plan_busy", plan_ownership.detach_task, db, plan)
    # Meanwhile the plan moved on here, and a teammate wrote on what landed.
    revise(db, plan, 2, "Answer from the newest snapshot.")
    tasks.docs[TASK]["heads"].append(text("Answer from the snapshot, says Ana."))

    shared_docs.share(db, plan, TEAM, now=NOW + shared_docs.CLAIM_FOR + 1)

    share = shared_docs.link(db, plan)
    assert (share["doc_id"], share["local_rev"], share["remote_rev"]) == (TASK, 1, 2)
    assert tasks.text(TASK) == "Answer from the snapshot, says Ana."
    assert set(tasks.docs) == {TASK}


def test_stopping_a_task_linked_share_preserves_the_task_scopes(db, plan, tasks):
    plan_ownership.attach_task(db, plan, TASK)
    added = {"kind": "group", "id": "t_2"}
    later = {"kind": "group", "id": "t_3"}
    newest = {"kind": "group", "id": "t_4"}
    tasks.docs[TASK]["refuses"] = (409, {"error": "live_draft"})
    refused("live_draft", shared_docs.share, db, plan, added, now=NOW)
    tasks.docs[TASK].pop("refuses")
    tasks.docs[TASK]["scopes"].append(later)
    shared_docs.share(db, plan, added, now=NOW)
    scopes_before_stop = [TEAM, later, added]
    assert tasks.docs[TASK]["scopes"] == scopes_before_stop
    assert json.loads(db.conn.execute("SELECT task_scopes FROM plan_task_links WHERE plan_id=?", (plan,)).fetchone()[0]) == [TEAM, later]
    tasks.docs[TASK]["scopes"].append(newest)

    row = shared_docs.link(db, plan)
    with db.tx() as c:
        shared_docs.drop_share(c, row)
    shared_docs._send_unshares(db, "me", None, None)

    assert tasks.docs[TASK]["scopes"] == [TEAM, later, newest]


def test_stopping_after_a_lost_scope_grant_reply_removes_only_that_scope(db, plan, tasks):
    plan_ownership.attach_task(db, plan, TASK)
    added = {"kind": "group", "id": "t_2"}
    independent = {"kind": "group", "id": "t_3"}
    tasks.lose_share = True

    with pytest.raises(auth.TransportError):
        shared_docs.share(db, plan, added, now=NOW)
    assert tasks.docs[TASK]["scopes"] == [TEAM, added]
    tasks.docs[TASK]["scopes"].append(independent)
    tasks.lose_share = False

    with db.tx() as c:
        shared_docs.drop_share(c, shared_docs.link(db, plan))
    shared_docs._send_unshares(db, "me", None, None)

    assert tasks.docs[TASK]["scopes"] == [TEAM, independent]


def test_definitive_scope_refusal_does_not_revoke_a_later_task_grant(db, plan, tasks):
    plan_ownership.attach_task(db, plan, TASK)
    independent = {"kind": "group", "id": "t_2"}
    tasks.refuse_share = True
    with pytest.raises(shared_docs.ad.Refused) as refusal:
        shared_docs.share(db, plan, independent, now=NOW)
    assert refusal.value.status == 403
    tasks.refuse_share = False
    tasks.docs[TASK]["scopes"].append(independent)

    with db.tx() as c:
        shared_docs.drop_share(c, shared_docs.link(db, plan))
    shared_docs._send_unshares(db, "me", None, None)

    assert tasks.docs[TASK]["scopes"] == [TEAM, independent]


def test_overlapping_scope_share_waits_for_the_first_refusal(db, plan, tasks, monkeypatch):
    from brindle.pro import analysis_docs

    plan_ownership.attach_task(db, plan, TASK)
    scope = {"kind": "group", "id": "t_2"}
    tasks.refuse_share = True
    original = tasks.__call__
    nested = []

    def overlapping_call(method, path, body=None, **kw):
        if method == "POST" and path.endswith("/share") and not nested:
            nested.append("started")
            tasks.refuse_share = False
            with pytest.raises(shared_docs.CreateInFlight):
                shared_docs.share(db, plan, scope, now=NOW)
            tasks.refuse_share = True
        return original(method, path, body, **kw)

    monkeypatch.setattr(analysis_docs, "_call", overlapping_call)
    with pytest.raises(shared_docs.ad.Refused):
        shared_docs.share(db, plan, scope, now=NOW)
    assert nested == ["started"]

    tasks.refuse_share = False
    shared_docs.share(db, plan, scope, now=NOW)
    assert tasks.docs[TASK]["scopes"] == [TEAM, scope]
    with db.tx() as c:
        shared_docs.drop_share(c, shared_docs.link(db, plan))
    shared_docs._send_unshares(db, "me", None, None)

    assert tasks.docs[TASK]["scopes"] == [TEAM]


def test_cancel_during_first_task_publish_does_not_share_the_task(db, plan, tasks, monkeypatch):
    plan_ownership.attach_task(db, plan, TASK)
    publish = tasks.__call__
    cancelled = []
    added = {"kind": "group", "id": "t_2"}

    def cancel_during_publish(method, path, body=None, **kw):
        if path.endswith("/task/publish"):
            from brindle import plans
            cancelled.append(plans.cancel(db, plan, 1, person=True))
        return publish(method, path, body, **kw)

    from brindle.pro import analysis_docs
    monkeypatch.setattr(analysis_docs, "_call", cancel_during_publish)
    result = shared_docs.share(db, plan, added, now=NOW)

    assert result is None
    assert cancelled and cancelled[0]["state"] == "cancelled"
    assert shared_docs.link(db, plan) is None
    assert db.conn.execute("SELECT 1 FROM plan_shares WHERE plan_id=?", (plan,)).fetchone() is None
    assert tasks.text(TASK) == "Answer from the snapshot."
    assert tasks.docs[TASK]["scopes"] == [TEAM]
    assert not any("/share/" in path for _, path in tasks.writes())


def test_cancel_while_reading_task_stops_before_publish(db, plan, tasks, monkeypatch):
    from brindle import plans

    plan_ownership.attach_task(db, plan, TASK)
    read_task = plan_ownership.read_task

    def cancel_during_read(*args, **kwargs):
        plans.cancel(db, plan, 1, person=True)
        return read_task(*args, **kwargs)

    monkeypatch.setattr(plan_ownership, "read_task", cancel_during_read)
    assert shared_docs.share(db, plan, TEAM, now=NOW) is None
    assert not any(path.endswith("/task/publish") for _, path in tasks.writes())
    assert tasks.docs[TASK]["scopes"] == [TEAM]
    assert db.conn.execute("SELECT 1 FROM plan_shares WHERE plan_id=?", (plan,)).fetchone() is None


def test_cancel_an_unlinked_first_create_does_not_share_it(db, session, tasks, monkeypatch):  # noqa: F811
    from brindle import plans
    from brindle.pro import analysis_docs

    plan = new_plan(db, "v_00000000000c", "Unshared first upload.")
    create = tasks.__call__

    def cancel_during_create(method, path, body=None, **kw):
        if method == "POST" and path == "/analysis-docs":
            plans.cancel(db, plan, 1, person=True)
        return create(method, path, body, **kw)

    monkeypatch.setattr(analysis_docs, "_call", cancel_during_create)
    assert shared_docs.share(db, plan, TEAM, now=NOW) is None
    assert db.conn.execute("SELECT 1 FROM plan_shares WHERE plan_id=?", (plan,)).fetchone() is None
    assert not any("/share" in path for _, path in tasks.writes())


def test_cancelled_lost_publish_answer_is_cleared_by_recovery(db, plan, tasks, monkeypatch):
    from brindle import plans
    from brindle.pro import analysis_docs

    plan_ownership.attach_task(db, plan, TASK)
    tasks.lose = True
    publish = tasks.__call__

    def cancel_during_publish(method, path, body=None, **kw):
        if path.endswith("/task/publish"):
            plans.cancel(db, plan, 1, person=True)
        return publish(method, path, body, **kw)

    monkeypatch.setattr(analysis_docs, "_call", cancel_during_publish)
    with pytest.raises(auth.TransportError):
        shared_docs.share(db, plan, TEAM, now=NOW)
    assert db.conn.execute("SELECT 1 FROM plan_shares WHERE plan_id=? AND doc_id IS NULL", (plan,)).fetchone()

    tasks.lose = False
    shared_docs.sync_open(db, now=NOW + shared_docs.CLAIM_FOR + 1)

    assert db.conn.execute("SELECT 1 FROM plan_shares WHERE plan_id=?", (plan,)).fetchone() is None
    assert tasks.publish_attempts == 1
    assert tasks.text(TASK) == "Answer from the snapshot."


def test_relinking_an_old_pair_fills_its_missing_task_version(db, plan, tasks):
    plan_ownership.attach_task(db, plan, TASK)
    with db.tx() as c:
        c.execute("UPDATE plan_task_links SET task_version=NULL WHERE plan_id=?", (plan,))

    plan_ownership.attach_task(db, plan, TASK)

    assert db.conn.execute("SELECT task_version FROM plan_task_links WHERE plan_id=?", (plan,)).fetchone()[0] == 1


def test_linking_again_answers_nothing_once_another_account_is_signed_in(db, plan, tasks, monkeypatch):
    plan_ownership.attach_task(db, plan, TASK)
    read = plan_ownership.read_task

    def switched(*a, **kw):
        doc = read(*a, **kw)
        monkeypatch.setattr(shared_docs, "account", lambda store=None: "someone_else")
        return doc

    monkeypatch.setattr(plan_ownership, "read_task", switched)
    with pytest.raises(ServiceError) as e:
        plan_ownership.attach_task(db, plan, TASK)
    assert e.value.code == "signed_out"


@pytest.mark.parametrize("change, code", [
    pytest.param({"owner": "ana"}, "not_yours", id="given to someone else"),
    pytest.param({"heads": [text("Cold start is slow."), text("Ana's words.")]}, "task_changed", id="a teammate wrote",
                 marks=pytest.mark.variant("still this person's task, so only its version shows the teammate's text")),
    pytest.param({"refuses": (409, {"error": "task_changed"})}, "task_changed", id="changed after it was read",
                 marks=pytest.mark.variant("only the Library's own check of the write can see it")),
    pytest.param({"refuses": (409, {"error": "live_draft"})}, "live_draft", id="being edited",
                 marks=pytest.mark.variant("neither owner nor version moved, and the person needs another reason")),
    pytest.param({"refuses": (404, {"detail": "Not Found"})}, "library_outdated", id="a Library without the route",
                 marks=pytest.mark.variant("must not be read as a missing task, nor written another way")),
])
def test_a_task_that_changed_stops_the_share_and_keeps_everything(db, plan, tasks, change, code):
    plan_ownership.attach_task(db, plan, TASK)
    private = doc_of(db, plan)
    tasks.docs[TASK].update(change)
    before = copy.deepcopy(tasks.docs)

    refused(code, shared_docs.share, db, plan, TEAM, now=NOW)

    assert tasks.docs == before and tasks.writes() == []
    assert shared_docs.link(db, plan) is None and doc_of(db, plan) == private
    assert task_plan_suggestions.link_of(db, plan)["state"] == "paired"
    plan_ownership.detach_task(db, plan)                # the way out: shared on its own, as any plan
    shared_docs.share(db, plan, TEAM, now=NOW)
    assert shared_docs.link(db, plan)["doc_id"] == private


def test_access_refused_after_the_plan_went_in_is_finished_by_sharing_again(db, plan, tasks):
    plan_ownership.attach_task(db, plan, TASK)
    other = {"kind": "group", "id": "t_2"}
    tasks.refuse_share = True
    with pytest.raises(RuntimeError):
        shared_docs.share(db, plan, other, now=NOW)
    assert shared_docs.link(db, plan)["doc_id"] == TASK and tasks.docs[TASK]["scopes"] == [TEAM]
    tasks.refuse_share = False

    shared_docs.share(db, plan, other, now=NOW)

    assert tasks.docs[TASK]["scopes"] == [TEAM, other]
    assert set(tasks.docs) == {TASK} and len(tasks.docs[TASK]["heads"]) == 2     # published once, in one document


def test_a_database_from_before_the_link_kept_a_version_still_opens(tmp_path):
    path = tmp_path / "old.db"
    old = DB(path)
    old.conn.execute("DROP TABLE plan_task_links")
    old.conn.execute("CREATE TABLE plan_task_links (plan_id TEXT PRIMARY KEY REFERENCES plans(id) ON DELETE CASCADE,"
                     " task_doc TEXT NOT NULL UNIQUE, account TEXT NOT NULL, state TEXT NOT NULL,"
                     " because TEXT NOT NULL, linked_at INTEGER NOT NULL)")
    old.conn.close()

    db = DB(path)

    assert shared_docs._paired_task(db, PLAN, "me") is None         # what every first share asks
    shared_docs._drop_private_copies(db, "me", None, None)          # and every background pass
    db.conn.close()


def test_offline_only_a_task_known_to_be_the_persons_is_linked(db, plan, tasks):
    tasks.down = auth.TransportError("no route to the Library")
    refused("library_unreachable", plan_ownership.attach_task, db, plan, TASK, task_version=1)
    task_plan_suggestions.task_is_mine(db, "me", {"doc_id": TASK, "title": "Cold start", "kind": "backlog_item",
                                                  "ownership": {"owner": {"id": "me"}}})

    got = plan_ownership.attach_task(db, plan, TASK, task_version=1)

    assert (got["state"], got["task"]["title"], got["task"]["version"]) == ("paired", "Cold start", 1)


def test_a_shared_plan_or_a_teammates_task_is_not_linked(db, plan, tasks):
    tasks.docs[TASK]["owner"] = "ana"
    refused("not_yours", plan_ownership.attach_task, db, plan, TASK)
    tasks.docs[TASK]["owner"] = "me"
    shared_docs.share(db, plan, TEAM, now=NOW)
    refused("plan_shared", plan_ownership.attach_task, db, plan, TASK)
    assert task_plan_suggestions.link_of(db, plan) is None
