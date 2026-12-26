"""A plan that isn't shared yet, linked to one of the person's Library tasks
(plan_ownership.attach_task): linking stays on this machine, and the plan's first
share writes it into the task's own document (shared_docs._into_task)."""

import copy

import pytest
from starlette.testclient import TestClient

from brindle import plan_ownership, task_plan_questions, task_plan_suggestions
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
    """The Library with a task in it: David's document, given to this account. ``lose``: a write lands
    and its answer never comes."""

    def __init__(self):
        super().__init__()
        self.lose, self.refuse_delete, self.refuse_share = False, False, False
        self.on_share = lambda: None                    # what someone else does right after a share
        self.docs[TASK] = {"scope": {"kind": "user", "id": "david"}, "scopes": [dict(TEAM)], "source": {},
                           "heads": [text("Cold start is slow.")], "owner": "me", "draft": None}

    def __call__(self, method, path, body=None, *, client=None, store=None, expect=None, keys=None):
        parts = path.split("?")[0].split("/")
        doc = self.docs.get(parts[2]) if len(parts) > 2 else None
        if self.down is None and len(parts) > 2:
            if doc is None:
                self.calls.append((method, path.split("?")[0]))
                return 404, {"error": "not_found"}
            if parts[3:4] == ["share"]:
                self.calls.append((method, path))
                if self.refuse_share or doc.get("owner", "me") != "me":
                    return 403, {"error": "forbidden"}
                if method == "DELETE":
                    doc["scopes"] = [s for s in doc["scopes"] if [s["kind"], s["id"]] != parts[4:]]
                else:
                    doc["scopes"].append(body["scope"])
                    self.on_share()
                return 200, {}
            if method == "DELETE":
                self.calls.append((method, path.split("?")[0]))
                if self.refuse_delete:
                    return 503, {"error": "unavailable"}
                del self.docs[parts[2]]
                return 200, {"deleted": parts[2]}
            if method == "GET" and "revisions" in parts:
                return 200, {**copy.deepcopy(doc["heads"][int(parts[-1]) - 1]), "rev": int(parts[-1])}
            if method == "GET" and parts[-1] == "design":
                return 200, self.view(doc)
            if method == "GET" and len(parts) == 3:
                return 200, {"id": parts[2], "kind": "backlog_item", "title": "Cold start", "version": len(doc["heads"]),
                             "scope": doc["scope"], "scopes": doc["scopes"]}
            if method == "POST" and parts[-1] == "revisions" and body["rev"] != len(doc["heads"]):
                return 409, {"error": "stale"}
        got = super().__call__(method, path, body, client=client, store=store, expect=expect)
        if self.lose and method == "POST" and parts[-1] == "revisions":
            raise auth.TransportError("no answer")
        return got

    def view(self, doc):
        return {**copy.deepcopy(doc["heads"][-1]), "rev": len(doc["heads"]), "author": "david", "draft": doc.get("draft"),
                "permissions": {"ana": {"can_comment": True}}, "reviewers": [],
                "ownership": {"owner": {"id": doc.get("owner", "me")}, "assigned": doc.get("assigned")}}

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
    assert shared_docs.link(db, plan)["doc_id"] == doc_of(db, plan) == TASK
    assert shared_docs.link(db, plan)["remote_rev"] == 2
    writes = [path for _, path in tasks.writes()]
    assert writes.index(f"/analysis-docs/{TASK}/design/revisions") < writes.index(f"/analysis-docs/{private}")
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


@pytest.mark.parametrize("change, code", [
    pytest.param({"owner": "ana"}, "not_yours", id="given to someone else"),
    pytest.param({"heads": [text("Cold start is slow."), text("Ana's words.")]}, "task_changed", id="a teammate wrote",
                 marks=pytest.mark.variant("still this person's task, so only its version shows the teammate's text")),
    pytest.param({"draft": {"frozen": None}}, "live_draft", id="open for editing",
                 marks=pytest.mark.variant("neither owner nor version moved, and the person needs another reason")),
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


@pytest.mark.parametrize("share", [
    pytest.param(lambda db, plan: shared_docs.share(db, plan, TEAM, now=NOW), id="with a team"),
    pytest.param(lambda db, plan: share_access.plan_write(
        db, plan, lambda call: share_access.invite(call, "zoe", "view", False), first=("zoe", "view", False)), id="with a person"),
])
def test_a_refused_share_puts_no_plan_text_in_the_task(db, plan, tasks, share):
    plan_ownership.attach_task(db, plan, TASK)
    private = doc_of(db, plan)
    tasks.refuse_share = True
    before = copy.deepcopy(tasks.docs)

    with pytest.raises(RuntimeError):
        share(db, plan)

    assert tasks.docs == before and doc_of(db, plan) == private
    plan_ownership.detach_task(db, plan)                # nothing went out, so it can still be unlinked


def test_a_task_edited_after_the_team_was_added_goes_back_to_who_had_it(db, plan, tasks):
    plan_ownership.attach_task(db, plan, TASK)
    tasks.docs[TASK]["scopes"] = []
    tasks.on_share = lambda: tasks.docs[TASK]["heads"].append(text("Ana's words."))

    refused("task_changed", shared_docs.share, db, plan, TEAM, now=NOW)

    assert tasks.docs[TASK]["scopes"] == [] and tasks.text(TASK) == "Ana's words."


def test_access_given_for_a_write_that_never_landed_is_taken_back_by_the_next_attempt(db, plan, tasks):
    """The write's outcome was unknown, so the access stood; then a teammate's edit ended the share."""
    plan_ownership.attach_task(db, plan, TASK)
    tasks.docs[TASK]["scopes"] = []
    tasks.on_share = lambda: setattr(tasks, "down", auth.TransportError("no route"))
    with pytest.raises(auth.TransportError):
        shared_docs.share(db, plan, TEAM, now=NOW)
    assert tasks.docs[TASK]["scopes"] == [TEAM]
    tasks.down = None
    tasks.docs[TASK]["heads"].append(text("Ana's words."))

    refused("task_changed", shared_docs.share, db, plan, TEAM, now=NOW + shared_docs.CLAIM_FOR + 1)

    assert tasks.docs[TASK]["scopes"] == [] and tasks.text(TASK) == "Ana's words."
    plan_ownership.detach_task(db, plan)


@pytest.mark.parametrize("meanwhile, left", [
    pytest.param([dict(TEAM)], TASK, id="as the share left it"),
    pytest.param([{**TEAM, "access": "edit"}], None, id="changed by its owner"),
])
def test_access_on_a_task_that_changed_hands_is_left_to_a_person(db, plan, tasks, meanwhile, left):
    plan_ownership.attach_task(db, plan, TASK)
    tasks.docs[TASK]["scopes"] = []
    tasks.on_share = lambda: setattr(tasks, "down", auth.TransportError("no route"))
    with pytest.raises(auth.TransportError):
        shared_docs.share(db, plan, TEAM, now=NOW)
    tasks.down = None
    tasks.docs[TASK]["owner"] = "ana"

    refused("not_yours", shared_docs.share, db, plan, TEAM, now=NOW + shared_docs.CLAIM_FOR + 1)

    assert task_plan_questions.state(db, plan).access_left.doc == TASK
    tasks.docs[TASK].update(owner="me", assigned={"at": 9}, scopes=meanwhile)
    task_plan_questions._read(db, "me", TASK)                   # as its new Inbox row does
    tasks.calls.clear()
    shared_docs.sync_open(db, now=NOW)

    assert not [c for c in tasks.writes() if TASK in c[1]] and tasks.docs[TASK]["scopes"] == meanwhile
    assert getattr(task_plan_questions.state(db, plan).access_left, "doc", None) == left
    tasks.docs[TASK]["scopes"] = []                             # closed in the Library
    task_plan_questions._read(db, "me", TASK)
    assert task_plan_questions.state(db, plan).access_left is None


ZOE = {"kind": "user", "id": "zoe"}
EDIT = {"can_edit": True}


@pytest.mark.parametrize("scope, gave, before, now, writes", [
    pytest.param(ZOE, {"access": "comment", "signs": True}, ([], {}, []),
                 ([ZOE], {"zoe": {"can_comment": True}}, [{"sub": "zoe"}]), [("DELETE", "/share/user/zoe", None)],
                 id="new here: all of it goes"),
    pytest.param(ZOE, {"access": "comment", "signs": True}, ([], {}, []),
                 ([ZOE], {"zoe": EDIT}, [{"sub": "zoe"}]), [], id="raised by someone since"),
    pytest.param(ZOE, {"access": "comment", "signs": None}, ([ZOE], {"zoe": EDIT}, [{"sub": "zoe"}]),
                 ([ZOE], {"zoe": {"can_comment": True}}, []),
                 [("PUT", "/design/permissions", {"permissions": {"ana": EDIT, "zoe": EDIT}}),
                  ("PUT", "/design/permissions/zoe", {"sign_off": "required"})], id="had more before"),
    pytest.param(TEAM, {"access": "edit"}, ([TEAM], {}, []), ([TEAM], {"zoe": EDIT}, []),
                 [("PUT", "/design/permissions", {"permissions": {"ana": EDIT}})], id="named beside a team"),
])
def test_undoing_a_share_touches_only_what_it_gave(scope, gave, before, now, writes):
    def doc(scopes, permissions, reviewers):
        return {"scopes": scopes, "design": {"permissions": {"ana": EDIT, **permissions}, "reviewers": reviewers}}

    done = []

    def call(method, tail, body=None):
        if method != "GET":
            done.append((method, tail, body))
        return doc(*now)["design"]

    access = gave["access"] if scope is ZOE else None
    undo = shared_docs.Grant(scope, access, {"zoe": gave}, None).undo(doc(*before))
    for step in shared_docs._undo_steps(call, doc(*now), undo):
        step()

    assert done == writes


def test_a_grant_changed_while_a_share_is_undone_stays():
    before = {"scopes": [TEAM], "design": {"permissions": {}, "reviewers": []}}
    given = {"scopes": [TEAM], "design": {"permissions": {"zoe": {"can_comment": True}}, "reviewers": []}}
    undo = shared_docs.Grant(TEAM, None, {"zoe": {"access": "comment"}}, None).undo(before)
    done = []

    def call(method, tail, body=None):
        done.append(method)
        return {"permissions": {"zoe": EDIT}, "reviewers": []}      # raised after the task was read

    for step in shared_docs._undo_steps(call, given, undo):
        step()

    assert done == ["GET"]


def test_a_later_share_keeps_the_access_a_held_undo_left(db, plan, tasks):
    """The Library refused the undo for a while; the same team was then given the task again on purpose."""
    plan_ownership.attach_task(db, plan, TASK)
    tasks.docs[TASK]["scopes"] = []

    def edited_and_locked():
        tasks.docs[TASK]["heads"].append(text("Ana's words."))
        tasks.refuse_share = True

    tasks.on_share = edited_and_locked
    refused("task_changed", shared_docs.share, db, plan, TEAM, now=NOW)
    assert task_plan_questions.state(db, plan).access_left.doc == TASK
    tasks.refuse_share = False

    refused("task_changed", shared_docs.share, db, plan, TEAM, now=NOW)      # not eligible: still linked at version 1

    assert tasks.docs[TASK]["scopes"] == [TEAM]


def test_access_that_could_not_be_taken_back_at_once_is_taken_back_in_the_background(db, plan, tasks):
    plan_ownership.attach_task(db, plan, TASK)
    tasks.docs[TASK]["scopes"] = []

    def cut_off():
        tasks.down = auth.TransportError("no route")
        raise tasks.down

    tasks.on_share = cut_off
    with pytest.raises(auth.TransportError):
        shared_docs.share(db, plan, TEAM, now=NOW)
    assert tasks.docs[TASK]["scopes"] == [TEAM]
    tasks.down = None

    shared_docs.sync_open(db, now=NOW)

    assert tasks.docs[TASK]["scopes"] == [] and shared_docs.link(db, plan) is None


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
