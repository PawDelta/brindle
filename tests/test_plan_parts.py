"""Parts of a shared plan, each built by whoever took it (brindle.plan_parts): what this machine takes,
starts, reports, gives back and cleans up, against a Library faked at ``analysis_docs._call``."""

import asyncio
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from brindle import agents, git, mcp_server, plan_parts, plan_progress, plans, tasks, visual_offers, workspaces
from brindle import plan_ownership as po
from brindle.daemon.app import build_app
from brindle.db import Task
from brindle.pro import analysis_docs as ad
from brindle.pro import auth, shared_docs
from brindle.service.errors import ServiceError
from conftest import sh
from test_chat_link import FakeApi
from test_plan_link import reach_goal
from test_plan_take import DOC, KEY, VIEW
from test_plan_taken import GIT, approved_shared_plan, checkout, launch  # noqa: F401 - checkout is a fixture
from test_plans import AUTH, TOKEN, _shared, messages, session  # noqa: F401 - session is a fixture
from test_routes_chat import signed_in
from plan_drafts import waiting_draft

SPLIT = [{"id": "schema", "title": "Schema"}, {"id": "api", "title": "API", "after": ["schema"]},
         {"id": "docs", "title": "Docs"}]
NAMES = {"me": "Me", "u_jon": "Jon", "u_maya": "Maya"}
AT = 1796000300


def person(sub):
    return {"id": sub, "name": NAMES[sub]} if sub else None


class Library:
    """The server's plan record and its routes: the whole-plan ones and, with ``parts`` on, the parts'."""

    def __init__(self):
        # ``parts``: "on", or a Library without them: "null" in its block, or "missing" from it
        self.parts, self.me, self.doc, self.rev = "on", "me", DOC, 3
        self.owner, self.by, self.claims = "u_maya", None, {}
        self.reported, self.code, self.shipped = {}, {}, False
        self.offers = []        # the parts of each request a teammate can accept
        self.calls, self.refuse, self.before_put_back = [], {}, lambda: None
        self.review = {}

    def held_by(self, sub, *ids):
        self.by = self.by or sub
        self.claims.update(dict.fromkeys(ids, sub))

    def items(self):
        out = []
        for w in SPLIT:
            i, holder = w["id"], self.claims.get(w["id"])
            state = self.reported.get(i, "queued") if holder else "free"
            unmerged = [a for a in w.get("after", []) if self.reported.get(a) != "merged"]
            mine = holder == self.me and state != "merged"
            out.append({"id": i, "title": w["title"], "after": w.get("after", []), "holder": person(holder),
                        "since": AT if holder else None, "state": state,
                        "ready": state in ("free", "queued") and not unmerged,
                        "waits_on": [{"id": a, "holder": person(self.claims.get(a))} for a in unmerged],
                        "code": self.code.get(i), "can": {"take": not holder, "put_back": mine, "offer": mine}})
        return out

    def block(self):
        build = {"by": person(self.by), "at": AT, "state": "claimed", "rev": self.rev,
                 "merged": 0, "total": 3, "last_heard": None, "session": None} if self.by else None
        done = all(self.reported.get(w["id"]) == "merged" for w in SPLIT)
        parts = {"rev": self.rev, "items": self.items(), "ready_to_ship": done, "newer_rev": None,
                 "can": {"build": True}}
        block = {"author": person("u_maya"), "owner": {**person(self.owner), "member": True, "since": AT - 100},
                "assigned": None, "build": build, "last_release": None, "awaiting_owner_sync": False,
                # only a person marks a plan shipped: its build stays as it was
                "moved": {"stage": "shipped", "by": person("u_maya"), "at": AT} if self.shipped else None,
                "can": dict.fromkeys(("take", "assign", "build", "release", "admin_release"), False)}
        return block if self.parts == "missing" else {**block, "parts": parts if self.parts == "on" else None}

    def split(self):
        """A build shared out: a part of it is free or held by another than its builder."""
        return self.parts == "on" and self.by is not None and {
            self.claims.get(w["id"]) for w in SPLIT} != {self.by}

    def sent(self, tail):
        return [body for _, t, body in self.calls if t == tail]

    def call(self, method, path, body=None, **kw):
        tail = path.removeprefix(f"/analysis-docs/{self.doc}").removeprefix("/design").removeprefix("/ownership/")
        self.calls.append((method, tail, body))
        if tail in self.refuse:
            return self.refuse[tail]
        if path == f"/analysis-docs/{self.doc}":
            return 200, {"id": self.doc, "title": "Org presets", "repo_key": KEY}
        if method == "GET":
            return 200, {**VIEW, "rev": self.rev, "split": SPLIT, "ownership": self.block(), **self.review}
        if tail in ("/votes", "/sign-offs"):
            return 200, {**VIEW, "rev": self.rev, "reviewers": [], "policy_reviewers": [],
                         "sign_offs": [{"sub": self.me, "rev": self.rev, "at": 5.0}]}
        assert self.parts == "on" or not tail.startswith("parts/"), "a parts route on a Library without parts"
        if tail == "build":
            if self.split() or self.by not in (None, self.me):
                return 409, {"error": "claimed", "holder": person(self.by), "since": AT}
            self.owner = self.by = self.me
            self.claims = {w["id"]: self.me for w in SPLIT}
        elif tail == "parts/take":
            assert set(body) <= {"rev", "parts"} and body["rev"] == self.rev
            for i in body.get("parts") or []:
                if self.claims.get(i, self.me) != self.me:
                    return 409, {"error": "part_taken", "part": i, "holder": person(self.claims[i]), "since": AT}
            self.held_by(self.me, *(body.get("parts") or [w["id"] for w in SPLIT if w["id"] not in self.claims]))
        elif tail == "parts/put-back":
            self.before_put_back()
            for i in body["parts"]:
                del self.claims[i]
            if not self.claims:         # the last claim gone, the build goes
                self.by = None
        elif tail == "parts/progress":
            assert body["claim"] == AT
            for w in body["workers"]:
                if self.claims.get(w["id"]) != self.me:
                    return 403, {"error": "forbidden"}
                if w["state"] == "merged" and not w.get("code"):
                    return 409, {"error": "part_unpushed", "parts": [w["id"]]}
            for w in body["workers"]:
                self.reported[w["id"]] = w["state"]
                if (code := w.get("code")) and not self.code.get(w["id"], {}).get("merged"):     # merged code is final
                    self.code[w["id"]] = {**code, "merged": w["state"] == "merged"}
        elif tail == "progress" and self.split():
            return 403, {"error": "forbidden"}
        return 200, {"ownership": self.block()}


@pytest.fixture
def library(db, session, checkout, monkeypatch):  # noqa: F811 - fixtures
    lib = Library()
    monkeypatch.setattr(ad, "_call", lib.call)
    monkeypatch.setattr(ad, "_session", lambda client=None, store=None: (None, None))
    monkeypatch.setattr(po, "_account", lambda client=None, store=None: ("me", "org_1"))
    monkeypatch.setattr(po, "_signed_in_first", lambda client=None, store=None: "me")
    monkeypatch.setattr(po, "repo_key_of", lambda *a, **kw: KEY)
    monkeypatch.setattr(po, "_start_session", lambda db_, repo_root: "boss")
    monkeypatch.setattr(agents, "flush", lambda db_, agent_id: False)
    monkeypatch.setattr(plan_parts, "_tidied", set())
    return lib


def sync(db, pid, lib):
    po.at_sync(db, pid, {"ownership": lib.block()})


def test_channel_plan_event_syncs_the_local_build(db, library, monkeypatch):
    pid = po.take_parts(db, DOC, 3, ["api"])["plan_id"]
    api = FakeApi(org="org_1", convs={"general": []})
    api.sub = library.me
    link = signed_in(monkeypatch, api)
    async def notice(seq):
        api.log["general"].append({"seq": seq, "t": "plan", "doc": DOC})
        await link.on_thin_event({"org": api.org, "conv": "general", "seq": seq})
        await link._catching["general"]

    async def receive():
        loop = asyncio.get_running_loop()

        def read(connection, plan_id, **kwargs):
            block = library.block()
            if "schema" not in library.claims:
                # The first answer is already on its way when a second take arrives.
                library.held_by("u_jon", "schema")
                asyncio.run_coroutine_threadsafe(notice(2), loop).result()
            po.at_sync(connection, plan_id, {"ownership": block})

        monkeypatch.setattr(shared_docs, "sync", read)
        await notice(1)
        await asyncio.gather(*link._tasks)

    asyncio.run(receive())
    schema = next(w for w in plans._board(db, plans._row(db, pid)) if w["id"] == "schema")
    assert schema["holder"] == person("u_jon")


def assign(pid, part):
    return asyncio.run(mcp_server.assign("developer", part, plan_worker=f"{pid}:{part}"))


def push_part(origin: Path, at: Path, part: str) -> dict:
    """Another builder's machine: commit ``part`` in its own clone and push it to the part's branch."""
    branch = plan_parts.branch_of(DOC, part)
    sh(f"git clone -q {origin} {at} && cd {at} && echo theirs > {part}.txt && git add -A && {GIT} commit -qm {part}"
       f" && git push -q origin HEAD:refs/heads/{branch}", origin)
    return {"branch": branch, "sha": git.head(at)}


def tip(root, part):
    return git.remote_tip(root, plan_parts.branch_of(DOC, part))


def test_second_builder_merges_the_first_builders_pushed_part_before_starting(db, session, library, checkout,  # noqa: F811
                                                                              monkeypatch, tmp_path_factory):
    _, started = session
    library.held_by("u_jon", "schema")
    pid = po.take_parts(db, DOC, 3, ["api"])["plan_id"]
    assert [(w["id"], w["held"], (w["holder"] or {}).get("id")) for w in plans._board(db, plans._row(db, pid))] == [
        ("schema", False, "u_jon"), ("api", True, "me"), ("docs", False, None)]
    for part in ("schema", "docs"):         # Jon's part and one nobody has are never assigned here
        assert "Not started" in assign(pid, part)
    assign(pid, "api")
    tasks.sweep(db)
    assert started == []                    # it comes after Jon's part, which isn't merged

    code = push_part(checkout / "origin.git", tmp_path_factory.mktemp("jon") / "clone", "schema")
    library.reported["schema"], library.code["schema"] = "merged", {**code, "merged": True}
    launched, had = agents.delegate, []

    def delegate(*a, **kw):
        had.append((checkout / "schema.txt").exists())
        return launched(*a, **kw)
    monkeypatch.setattr(agents, "delegate", delegate)
    sync(db, pid, library)
    tasks.sweep(db)
    assert (started, had) == (["api"], [True])
    assert git.is_ancestor(checkout, code["sha"], "main")


@pytest.mark.parametrize("remote", [False, pytest.param(True, marks=pytest.mark.variant(
    "a remote-only worker branch is also reused on a later attempt"))])
def test_existing_worker_branch_must_contain_prerequisite(db, session, library, checkout, tmp_path_factory, remote):
    library.held_by("u_jon", "schema")
    pid = po.take_parts(db, DOC, 3, ["api"])["plan_id"]
    assign(pid, "api")
    task = next(t for t in db.list_tasks() if t.task_text == "api")
    branch = tasks._queued_branch(task, task.profile)
    sh(f"git branch {branch}", checkout)
    if remote:
        sh(f"git push origin {branch}", checkout)
        sh(f"git branch -D {branch}", checkout)
    previous = git.head(checkout)
    code = push_part(checkout / "origin.git", tmp_path_factory.mktemp("jon") / "clone", "schema")
    library.reported["schema"], library.code["schema"] = "merged", {**code, "merged": True}
    sync(db, pid, library)
    tasks.sweep(db)
    assert not session[1]
    assert git.head(checkout) == previous
    ref = f"refs/remotes/origin/{branch}" if remote else f"refs/heads/{branch}"
    assert git.is_ancestor(checkout, previous, ref)


def test_missing_parts_preserves_split_claim(db, session, library, checkout):
    library.held_by("u_jon", "schema")
    pid = po.take_parts(db, DOC, 3, ["api"])["plan_id"]
    library.parts = "missing"
    sync(db, pid, library)
    assert plan_parts.refusal(db, pid, "schema") is not None


def test_each_builder_reports_only_their_own_parts_and_pushes_what_merged(db, session, library, checkout):  # noqa: F811
    library.held_by("u_jon", "schema")
    library.reported["schema"] = "working"
    pid = po.take_parts(db, DOC, 3, ["docs"])["plan_id"]
    ws = launch(db, pid, "docs", checkout)
    assert plan_progress.sweep(db, "me") == 1
    workspaces.merge_back(db, ws)
    db.update_task("t_docs", state="merged")
    sync(db, pid, library)
    assert plan_progress.sweep(db, "me") == 1
    code = {"branch": plan_parts.branch_of(DOC, "docs"), "sha": git.head(checkout)}
    assert [r["workers"] for r in library.sent("parts/progress")] == [
        [{"id": "docs", "state": "working", "since": AT}],
        [{"id": "docs", "state": "merged", "code": code, "since": AT}]]
    assert library.sent("progress") == []           # never the whole plan's route
    assert tip(checkout, "docs") == code["sha"]     # pushed before it was reported merged
    assert library.reported["schema"] == "working"
    assert plan_progress.sweep(db, "me") == 0       # nothing new: nothing sent


def test_work_merged_here_never_replaces_the_code_of_whoever_took_the_part_since(db, session, library, checkout,  # noqa: F811
                                                                                 tmp_path_factory):
    library.held_by("u_jon", "schema")
    pid = po.take_parts(db, DOC, 3, ["docs"])["plan_id"]
    ws = launch(db, pid, "docs", checkout)
    workspaces.merge_back(db, ws)
    db.update_task("t_docs", state="merged")
    # The part moved to Jon, who pushed their work; this machine hasn't read that yet.
    library.claims["docs"] = "u_jon"
    theirs = push_part(checkout / "origin.git", tmp_path_factory.mktemp("jon") / "clone", "docs")
    plan_progress.sweep(db, "me")
    assert tip(checkout, "docs") == theirs["sha"]


@pytest.mark.parametrize("parts", [pytest.param("null", marks=pytest.mark.variant(
    "today's Library sends a null for a plan with no parts: reading the key's presence as parts breaks its build")), pytest.param("missing", marks=pytest.mark.variant(
    "a Library from before parts sends no key at all: reading it as a block with parts breaks today's build"))])
def test_a_library_without_parts_gets_exactly_todays_build(db, session, library, parts):  # noqa: F811
    _, started = session
    library.parts = parts
    with pytest.raises(ServiceError) as e:
        po.take_parts(db, DOC, 3, ["api"])
    assert e.value.code == po.PARTS_OFF and library.by is None
    pid = po.take_parts(db, DOC, 3)["plan_id"]      # none named: Build
    assert library.sent("build") == [{"rev": 3}]
    assign(pid, "api")
    assert started == ["api"]                       # any part, whatever it comes after
    assert plan_progress.publish_progress(db, pid) is True
    assert [w["id"] for w in library.sent("progress")[0]["workers"]] == ["schema", "api", "docs"]
    assert not any("held" in w for w in plans._board(db, plans._row(db, pid)))
    with pytest.raises(ServiceError):
        po.put_back_parts(db, DOC, ["api"])
    assert not [t for _, t, _ in library.calls if t.startswith("parts/")]


def test_a_refused_take_starts_nothing(db, session, library):  # noqa: F811
    library.held_by("u_jon", "schema")
    with pytest.raises(ServiceError) as e:
        po.take_parts(db, DOC, 3, ["schema"])
    assert (e.value.code, e.value.to_json()["error"]["holder"]["id"]) == (po.PART_TAKEN, "u_jon")
    assert db.conn.execute("SELECT COUNT(*) FROM plans").fetchone()[0] == 0
    assert messages(db) == []


def test_queued_part_offer_returns_its_chat_request_identity(db, session, library):  # noqa: F811
    from starlette.responses import JSONResponse
    from brindle.daemon.routes_visuals import _ownership_reply

    library.held_by("me", "docs")
    reply = po.offer_parts(db, DOC, ["docs"],
                           lambda _doc, _parts, _title: JSONResponse(
                               {"client_id": "request-1", "conv": "c_team", "state": "waiting"}, 202))
    serialized = _ownership_reply(reply)
    assert {key: serialized[key] for key in ("client_id", "conv", "state")} == {
        "client_id": "request-1", "conv": "c_team", "state": "waiting"}


def give(db, how, lib, parts=("docs",), **kw):
    """Put ``parts`` back, or offer them: ``send`` then stands for the chat request."""
    if how == "put back":
        return po.put_back_parts(db, DOC, list(parts), **kw)
    return po.offer_parts(db, DOC, list(parts), lambda doc, ids, title: lib.before_put_back())


@pytest.mark.parametrize("how", ["put back", pytest.param("offer", marks=pytest.mark.variant(
    "the offer goes out through chat, not the put-back route: it must stop and push first too"))])
def test_a_part_is_stopped_and_pushed_before_it_leaves(db, session, library, checkout, how):  # noqa: F811
    pid = po.take_parts(db, DOC, 3, ["docs", "schema"])["plan_id"]
    docs, _ = launch(db, pid, "docs", checkout), launch(db, pid, "schema", checkout)
    work, at_the_time = git.head(docs.path), []
    plan_progress.sweep(db, "me")
    if how == "put back":
        with pytest.raises(ServiceError) as e:      # not without the person's word
            give(db, how, library)
        assert e.value.code == po.TASK_RUNNING and library.sent("parts/put-back") == []
        assert db.get_workspace(docs.id) is not None
    library.before_put_back = lambda: at_the_time.append(
        (db.get_agent("a_docs").status, tip(checkout, "docs"), library.reported["docs"], library.code["docs"]["sha"]))
    give(db, how, library, **({"stop_workers": True} if how == "put back" else {}))
    assert at_the_time == [("paused", work, "queued", work)]
    assert db.get_workspace(docs.id) is None and git.branch_exists(checkout, docs.branch)
    assert plans._task_state(db, db.get_task("t_schema")) == "working"      # the other part runs on
    assert (plan_parts.refusal(db, pid, "docs") is None) == (how == "offer")    # offered, it is still theirs


@pytest.mark.parametrize("how", ["put back", pytest.param("offer", marks=pytest.mark.variant(
    "the chat refusing the offer, after the stop, must leave the worker going like a refused put-back"))])
def test_a_refused_put_back_or_offer_changes_nothing_here(db, session, library, checkout, monkeypatch, how):  # noqa: F811
    pid = po.take_parts(db, DOC, 3, ["docs"])["plan_id"]
    ws = launch(db, pid, "docs", checkout)
    db.conn.execute("UPDATE tasks SET depends_on='[\"t_before\"]', done_when='it passes' WHERE id='t_docs'")
    (Path(ws.path) / "staged.txt").write_text("staged")
    sh("git add staged.txt && echo edited > docs.txt && echo new > untracked.txt", Path(ws.path))
    resumed = []

    def relaunch(db_, a, its, *, resume=None, **kw):
        resumed.append((a.id, its.id))
        db_.set_status(a.id, "processing")
    monkeypatch.setattr(agents, "_launch", relaunch)

    def here():
        return ([tuple(row) for t in ("tasks", "plan_tasks") for row in db.conn.execute(f"SELECT * FROM {t}")],
                db.get_agent("a_docs").status, git.head(ws.path), git.head(checkout),
                git.run(["status", "--porcelain"], ws.path).stdout, git.out(["diff"], ws.path), len(messages(db)))

    def refuse():
        raise ServiceError("recipient_not_a_member", "gone", 403)
    library.before_put_back = refuse
    assert plan_progress.publish_progress(db, pid) is True
    block = plan_parts._share(db, pid)[2]
    before, kw = here(), {"stop_workers": True} if how == "put back" else {}
    with pytest.raises(ServiceError):
        give(db, how, library, **kw)
    assert here() == before and resumed == [("a_docs", ws.id)]
    assert library.reported["docs"] == "working" and plan_parts.refusal(db, pid, "docs") is None
    with pytest.raises(ServiceError) as e:          # someone else's part: refused with nothing asked of the server
        give(db, how, library, ["schema"] if how == "offer" else ["nope"])
    assert e.value.code == (po.FORBIDDEN if how == "offer" else po.INVALID_WORKER)

    refused = library.code["docs"]["sha"]           # what was pushed for it isn't in what the worker does next
    after = plan_parts._share(db, pid)[2]           # the block kept is the Library's: only the code it has now is new
    after.pop(plan_parts.HERE), block.pop(plan_parts.HERE, None)
    plan_parts.items(block)["docs"]["code"] = library.code["docs"]
    assert after == block
    assert [tuple(w) for w in db.conn.execute("SELECT worker_id, pushed, handed_on FROM plan_task_work")] == [
        ("docs", refused, None)]                    # the commit the Library accepted, and no hand-over
    (Path(ws.path) / "untracked.txt").write_text("newer")
    before, library.refuse = here(), {"parts/progress": (500, {})}
    with pytest.raises(ServiceError) as e:          # pushed again, and the Library never hears of that push
        give(db, how, library, **kw)
    assert e.value.code == po.PROGRESS_UNSENT and here() == before
    assert library.code["docs"]["sha"] == refused != tip(checkout, "docs")
    sh(f"{GIT} commit -qam more", Path(ws.path))
    done = git.head(ws.path)
    library.before_put_back = lambda: None
    (Path(ws.path) / "untracked.txt").unlink()
    tips = []
    for _ in range(2):
        with pytest.raises(ServiceError):
            give(db, how, library, **kw)
        tips.append(tip(checkout, "docs"))
    library.refuse = {}
    give(db, how, library, **kw)
    now = tip(checkout, "docs")
    assert tips == [now, now]                       # one commit joins the two, however often it is tried
    assert library.code["docs"]["sha"] == now and git.is_ancestor(checkout, refused, now)      # never forced
    assert git.is_ancestor(checkout, done, now) and git.out(["diff", done, now], checkout) == ""


@pytest.mark.variant("merged before any sync, the push goes by the block kept here: one without the code the Library "
                     "still shows would have the part's branch replaced by force")
def test_a_part_merged_straight_after_a_refusal_keeps_what_its_branch_had(db, session, library, checkout, monkeypatch):  # noqa: F811
    pid = po.take_parts(db, DOC, 3, ["docs"])["plan_id"]
    ws = launch(db, pid, "docs", checkout)
    (Path(ws.path) / "docs.txt").write_text("edited")
    monkeypatch.setattr(agents, "_launch", lambda db_, a, its, **kw: db_.set_status(a.id, "processing"))
    library.refuse = {"parts/put-back": (409, {"error": "conflict"})}
    with pytest.raises(ServiceError):
        po.put_back_parts(db, DOC, ["docs"], stop_workers=True)
    refused = tip(checkout, "docs")
    sh(f"{GIT} commit -qam more", Path(ws.path))
    workspaces.merge_back(db, ws)
    db.update_task("t_docs", state="merged")
    assert plan_progress.publish_progress(db, pid) is True
    now = tip(checkout, "docs")
    assert library.code["docs"] == {"branch": plan_parts.branch_of(DOC, "docs"), "sha": now, "merged": True}
    assert git.is_ancestor(checkout, refused, now) and git.is_ancestor(checkout, git.head(checkout), now)


@pytest.mark.parametrize("how", ["put back", pytest.param("offer", marks=pytest.mark.variant(
    "the request is there to accept though its answer was lost, and the Library still shows the part as the sender's"))])
def test_a_put_back_or_offer_whose_answer_is_lost_starts_nothing(db, session, library, checkout, monkeypatch, how):  # noqa: F811
    pid = po.take_parts(db, DOC, 3, ["docs"])["plan_id"]
    ws, resumed = launch(db, pid, "docs", checkout), []
    monkeypatch.setattr(agents, "_launch", lambda db_, a, its, **kw: resumed.append(a.id))

    def offline(*a, **kw):
        raise auth.TransportError("no route", network=auth.NETWORK_OFFLINE)

    def lost():         # it lands, and its answer doesn't come; after a put-back no read does either
        if how == "put back":
            library.claims, library.by = {}, None
            monkeypatch.setattr(ad, "_call", offline)
        else:
            library.offers.append(["docs"])
        offline()
    library.before_put_back = lost
    with pytest.raises((ServiceError, auth.TransportError)):
        give(db, how, library, **({"stop_workers": True} if how == "put back" else {}))
    assert resumed == [] and db.get_workspace(ws.id) is None and ws.branch in messages(db)[-1]
    if how == "offer":
        assert library.offers == [["docs"]] and library.claims == {"docs": "me"}       # still there to accept,
        library.claims = dict.fromkeys(library.offers.pop(), "u_jon")                  # as Jon now does
        sync(db, pid, library)
        assert resumed == [] and "Not started" in assign(pid, "docs")


def test_an_offered_part_waiting_in_the_queue_does_not_start(db, session, library, checkout, tmp_path_factory):  # noqa: F811
    library.held_by("u_jon", "schema")
    pid = po.take_parts(db, DOC, 3, ["api"])["plan_id"]
    assign(pid, "api")
    give(db, "offer", library, ["api"])     # still this account's until the teammate accepts
    code = push_part(checkout / "origin.git", tmp_path_factory.mktemp("jon") / "clone", "schema")
    library.reported["schema"], library.code["schema"] = "merged", {**code, "merged": True}
    sync(db, pid, library)
    tasks.sweep(db)
    assert session[1] == []


def externally_approved_plan(db, boss, library):
    library.owner, library.doc, library.rev = "me", "doc", 1
    library.review = {"ready": True, "reviewers": [{"sub": "u_jon", "required": True}], "policy_reviewers": [],
                      "sign_offs": [{"sub": "u_jon", "rev": 1, "at": 5.0}]}
    visual_offers.person_spoke(db, boss, "Make a planning doc.")
    pid = plans.propose(db, boss, "# Search plan", split=SPLIT, plan_id=waiting_draft(db))["id"]
    _shared(db, pid, {"rev": 1, **library.review})
    db.conn.execute("UPDATE plan_versions SET library_rev=1 WHERE plan_id=?", (pid,))
    return pid


@pytest.mark.parametrize("has_version", [True, pytest.param(False, marks=pytest.mark.variant(
    "a Library sign-off can approve the current text before a local version exists"))])
def test_author_takes_part_of_a_plan_approved_in_the_library(db, session, library, has_version, monkeypatch):
    boss, _ = session
    pid = externally_approved_plan(db, boss, library)
    if not has_version:
        db.conn.execute("DELETE FROM plan_versions WHERE plan_id=?", (pid,))

    def call(method, path, body=None, **kwargs):
        if path.endswith("/parts/take"):
            with closing(sqlite3.connect(db.path)) as other:
                other.execute("PRAGMA busy_timeout(0)")
                other.execute("BEGIN IMMEDIATE")
                other.rollback()
        return library.call(method, path, body, **kwargs)

    monkeypatch.setattr(ad, "_call", call)
    assert po.take_parts(db, library.doc, library.rev, ["schema"])["plan_id"] == pid
    assert db.latest_plan_version(pid)["state"] == plans.V_BUILDING
    assert library.claims == {"schema": "me"}


def test_author_cannot_claim_an_older_version_over_a_local_draft(db, session, library):
    boss, _ = session
    pid = externally_approved_plan(db, boss, library)
    db.conn.execute("UPDATE plans SET rev=2 WHERE id=?", (pid,))

    with pytest.raises(ServiceError) as refused:
        po.take_parts(db, library.doc, library.rev, ["schema"])
    assert refused.value.code == "draft_open"
    assert library.sent("parts/take") == [] and library.claims == {}


@pytest.mark.parametrize("took", [pytest.param(["schema"], marks=pytest.mark.variant(
    "the only part held of a build already split: with it gone, the rest must not start as a whole build")),
    pytest.param(["schema", "api", "docs"], marks=pytest.mark.variant(
    "a build held whole and put back at once never looked split: only the claim that went says so"))])
def test_the_owners_last_part_put_back_leaves_nothing_to_start_until_a_take(db, session, library, took):  # noqa: F811
    boss, started = session
    library.owner, library.doc, library.rev = "me", "doc", 1
    pid = approved_shared_plan(db, boss, SPLIT)
    db.conn.execute("UPDATE plan_versions SET library_rev=1 WHERE plan_id=?", (pid,))
    assert po.take_parts(db, "doc", 1, took)["plan_id"] == pid     # the copy written here, no import of it
    assert plan_progress.building(db, pid) is not None
    if "docs" not in took:
        assert "Not started" in assign(pid, "docs")
    queued = Task("t_q", str(db.get_workspace("ws1").repo_root), None, "boss", "ws1", "developer", "schema", "assign", 1,
                  None, None, None, None, "pending", 1.0)
    db.add_task(queued)
    po.put_back_parts(db, "doc", took)
    assert library.block()["build"] is None and plans.get(db, pid)["state"] != po.TAKEN
    for part in ("schema", "docs"):
        assert "Not started" in assign(pid, part)
    db.conn.execute("INSERT INTO plan_tasks (plan_id, worker_id, task_id) VALUES (?, 'schema', 't_q')", (pid,))
    assert plan_parts.waits(db, queued)             # one queued before it left waits too
    with pytest.raises(agents.AgentError):
        plan_parts.before_start(db, queued, db.get_workspace("ws1"), None)
    sync(db, pid, library)
    assert library.sent("build") == [] and library.by is None      # nor does a sync claim the build whole again
    db.update_task("t_q", state="cancelled")
    po.take_parts(db, "doc", 1, ["schema"])
    assign(pid, "schema")
    assert started == ["schema"]


def test_parts_moved_to_someone_else_stop_here_and_only_those(db, session, library, checkout):  # noqa: F811
    pid = po.take_parts(db, DOC, 3, ["docs", "schema"])["plan_id"]
    docs, schema = launch(db, pid, "docs", checkout), launch(db, pid, "schema", checkout)
    library.claims["docs"] = "u_jon"                # Jon accepted it: the next report is refused 403
    assert plan_progress.publish_progress(db, pid) is True
    assert db.get_workspace(docs.id) is None and db.get_workspace(schema.id) is not None
    assert library.reported == {"schema": "working"}
    assert git.branch_exists(checkout, docs.branch) and docs.branch in messages(db)[-1]
    assert "Not started" in assign(pid, "docs")
    library.claims.clear()      # every claim gone and the build with it, which nothing in the block dates
    library.by = None
    sync(db, pid, library)
    assert db.get_workspace(schema.id) is None and plans.get(db, pid)["state"] == po.TAKEN


def test_a_sync_read_before_a_take_stops_no_worker(db, session, library, checkout):  # noqa: F811
    pid = po.take_parts(db, DOC, 3, ["docs"])["plan_id"]
    stale = library.block()
    po.take_parts(db, DOC, 3, ["schema"])
    ws = launch(db, pid, "schema", checkout)
    po.at_sync(db, pid, {"ownership": stale})
    assert db.get_workspace(ws.id) is not None and plan_parts.refusal(db, pid, "schema") is None


@pytest.mark.parametrize("then", ["gone", pytest.param("branch moved", marks=pytest.mark.variant(
    "a branch someone pushed onto since is theirs: it must never be deleted")), pytest.param("base rewritten", marks=(
        pytest.mark.variant("the shipped branch was rewritten since the last fetch and lost the commit: the part's "
                            "branch is all that holds it")))])
def test_a_part_branch_nobody_needs_is_deleted_only_at_the_tip_pushed_here(db, session, library, checkout, then):  # noqa: F811
    pid = po.take_parts(db, DOC, 3, ["docs"])["plan_id"]
    ws, before = launch(db, pid, "docs", checkout), git.head(checkout)
    workspaces.merge_back(db, ws)
    db.update_task("t_docs", state="merged")
    assert plan_progress.publish_progress(db, pid) is True
    sync(db, pid, library)
    assert tip(checkout, "docs") is not None        # the block shows it as the part's code: kept
    library.shipped = True
    sync(db, pid, library)
    assert tip(checkout, "docs") is not None        # shipped, but not on the remote's base yet
    if then == "branch moved":
        sh(f"{GIT} commit -q --allow-empty -m more && git push -q origin main:{plan_parts.branch_of(DOC, 'docs')}",
           checkout)
    sh("git push -q origin main", checkout)
    if then == "base rewritten":                    # on the remote alone: this checkout still sees the old one
        sh(f"git update-ref refs/heads/main {before}", checkout / "origin.git")
    sync(db, pid, library)
    assert (tip(checkout, "docs") is None) == (then == "gone")


@pytest.mark.variant("fails before the fix: a commit the Library answered 200 to but didn't record was taken as accepted, "
                     "and the part branch at it deleted")
def test_a_merged_commit_the_library_did_not_record_is_not_taken_for_the_parts_code(db, session, library, checkout):  # noqa: F811
    pid = po.take_parts(db, DOC, 3, ["docs"])["plan_id"]
    ws, first = launch(db, pid, "docs", checkout), git.head(checkout)
    workspaces.merge_back(db, ws)
    db.update_task("t_docs", state="merged")
    # Another copy of this account's reported the part merged first, and this one hasn't read that yet.
    recorded = {"branch": plan_parts.branch_of(DOC, "docs"), "sha": first, "merged": True}
    library.reported["docs"], library.code["docs"] = "merged", recorded
    assert plan_progress.publish_progress(db, pid) is True
    assert library.sent("parts/progress")[-1]["workers"][0]["code"]["sha"] != first
    assert plan_progress.publish_progress(db, pid) is True
    assert library.sent("parts/progress")[-1]["workers"][0]["code"]["sha"] == first     # the block's from then on
    sh("git push -q origin main", checkout)
    library.owner, library.shipped = "u_maya", True
    sync(db, pid, library)
    assert tip(checkout, "docs") is not None        # its tip was never accepted, so it isn't this machine's to delete


def test_a_plan_marked_shipped_refuses_to_give_up_a_part_before_its_worker_is_stopped(db, session, library, checkout):  # noqa: F811
    pid = po.take_parts(db, DOC, 3, ["docs"])["plan_id"]
    ws, library.shipped = launch(db, pid, "docs", checkout), True
    with pytest.raises(ServiceError) as e:
        po.put_back_parts(db, DOC, ["docs"], stop_workers=True)
    assert e.value.code == po.SHIPPED and library.sent("parts/progress") == []
    assert db.get_task("t_docs").state == "started" and db.get_workspace(ws.id) is not None


def test_a_shared_out_plan_is_ready_to_ship_only_once_everyones_parts_are_merged(db, session, library):  # noqa: F811
    library.owner = "me"
    library.held_by("u_jon", "schema")
    pid = po.take_parts(db, DOC, 3, ["api", "docs"])["plan_id"]
    reach_goal(db, plans._row(db, pid)["root_id"])      # this session's own parts are done, Jon's isn't
    library.reported = {"api": "merged", "docs": "merged"}
    sync(db, pid, library)
    assert po.ship_inbox_items(db, None, "me") == []
    library.reported["schema"] = "merged"
    sync(db, pid, library)
    assert [(i.plan_id, i.merged, i.total) for i in po.ship_inbox_items(db, None, "me")] == [(pid, 3, 3)]


def test_owner_builds_the_rest_only_through_take(db, session, library):  # noqa: F811
    """Today's Build is refused by the Library on a split build; every free part is a take with none named."""
    library.held_by("u_jon", "schema")
    with pytest.raises(ServiceError) as e:
        po.build_from_board(db, DOC, 3)
    assert e.value.code == po.CLAIMED and library.claims == {"schema": "u_jon"} and library.by == "u_jon"
    assert db.conn.execute("SELECT COUNT(*) FROM plans").fetchone()[0] == 0
    pid = po.take_parts(db, DOC, 3)["plan_id"]
    assert library.sent("parts/take") == [{"rev": 3}] and library.claims["schema"] == "u_jon"
    assert plan_parts.refusal(db, pid, "docs") is None and plan_parts.refusal(db, pid, "schema") is not None


@pytest.mark.variant("the offer as Team chat gets it, and a teammate who can't be asked refused before the stop: "
                     "the other offer tests stand in for the sender")
def test_an_offer_goes_out_as_a_work_request_naming_its_parts(db, session, library, checkout, monkeypatch):  # noqa: F811
    api, sent = FakeApi(convs={"c_general": []}), []
    signed_in(monkeypatch, api)
    api.members = lambda conv: {"members": [{"sub": "u_jon"}]}
    api.outbox_send = lambda conv, tail, body: sent.append((conv, tail, body)) or {"request": {"request": "r_1"}}
    pid = po.take_parts(db, DOC, 3, ["docs"])["plan_id"]
    ws = launch(db, pid, "docs", checkout)
    with TestClient(build_app(TOKEN), headers=AUTH) as app:
        def ask(to):
            return app.post(f"/v1/library/designs/{DOC}/ownership/parts/offer",
                            json={"parts": ["docs"], "conv": "c_general", "to": to})
        assert ask("u_gone").status_code == 403
        assert db.get_workspace(ws.id) is not None and sent == []
        assert ask("u_jon").status_code == 200
    ((conv, tail, body),) = sent
    assert (conv, tail, body["to"], body["offer"], body["about"]) == (
        "c_general", "/requests", {"sub": "u_jon"}, "part", {"plan": DOC, "parts": ["docs"]})
    assert db.get_workspace(ws.id) is None
    assert db.conn.execute("SELECT i.sender_id FROM inbox i JOIN plan_messages p ON p.message_id=i.id "
                           "WHERE p.plan_id=? ORDER BY i.id DESC LIMIT 1", (pid,)).fetchone()["sender_id"] is None
