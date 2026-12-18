"""Files and the Library in Team chat (card l2; docs/design/team-chat/spec.md, sections 5.6 and 5.16)."""

from __future__ import annotations

import base64
from pathlib import Path

import pytest
from starlette.applications import Starlette
from starlette.testclient import TestClient
from test_chat_link import ORG, FakeApi
from test_routes_chat import ME, signed_in, synced

from brindle import agents, bus, chat_cache, chat_verbs, permission_grants, plan_outbox
from brindle.daemon import events, holds
from brindle.daemon.routes_chat import CHAT_ROUTES
from brindle.db import DB, Agent, Workspace
from brindle.pro import analysis_docs, chat_link, session_log
from brindle.pro.team_policy import OrgControl
from brindle.service import inbox

CONV = "c" * 32
SECRET = "ghp_" + "A1" * 18


class LibraryApi(FakeApi):
    """The server's side, with the Library's back-links and file uploads (server.md, "Routes: files and
    Library links"). The outbox's dispatch and the file upload are ``ChatApi``'s own."""

    outbox_send = chat_link.ChatApi.outbox_send
    send_file = chat_link.ChatApi.send_file

    def __init__(self, **kw) -> None:
        super().__init__(**kw)
        self.uploads: dict[str, bytes] = {}
        self.sent: list[dict] = []

    def library_links(self, doc: str) -> dict:
        return {"links": [{"conv": CONV, "name": "general", "seq": 1, "root": None, "at": 1, "by": ME}]}

    def file(self, conv: str, file: str) -> bytes:
        return self.uploads[file]

    def upload_file(self, conv: str, name: str, data: bytes, type: str, key: str | None = None) -> dict:
        assert key                                               # the outbox row's key, so a resend is one file
        file = f"{len(self.uploads) + 1:032x}"
        self.uploads[file] = data
        return {"file": {"id": file, "name": name, "size": len(data), "type": type}}

    def send(self, conv: str, send: dict) -> dict:
        self.sent.append(send)
        return {"seq": len(self.sent)}


def _refused(method, path, body=None, **kw):
    raise analysis_docs.Refused("not shared with you", 403, "forbidden")


def test_deleted_reply_evicts_only_its_attachment_at_the_same_seq(db, monkeypatch):
    main, reply, other = ("1" * 32, "2" * 32, "3" * 32)
    first = {"t": "message", "seq": 1, "files": [{"id": main}]}
    api = LibraryApi(convs={CONV: [first, {"t": "message", "seq": 2}]})
    signed_in(monkeypatch, api)
    synced(db, CONV, api.log[CONV])
    client = TestClient(Starlette(routes=CHAT_ROUTES))
    for root, file in enumerate((reply, other), 1):
        chat_cache.apply_thread(db, ORG, CONV, root, {"replies": [{"seq": 1, "files": [{"id": file}]}]})
    for file in (main, reply, other):
        api.uploads[file] = file.encode()
        assert client.get(f"/v1/chat/files/{file}").status_code == 200
    folder = chat_cache.files_dir(ORG, CONV)
    assert (folder / reply).is_file()
    synced(db, CONV, [{"t": "delete", "seq": 3, "root": 1, "target": 1}])
    assert client.get(f"/v1/chat/files/{reply}").status_code == 404
    assert not (folder / reply).exists()
    assert (folder / main).read_bytes() == main.encode()
    synced(db, CONV, [{"t": "delete", "seq": 4, "target": 1}])
    assert not (folder / main).exists()
    assert (folder / other).read_bytes() == other.encode()
    chat_cache.apply_thread(db, ORG, CONV, 2, {"replies": [{"seq": 1, "deleted": True}]})
    assert not (folder / other).exists()


def test_deleted_reply_during_download_cannot_repopulate_cache(db, monkeypatch):
    file = "4" * 32
    api = LibraryApi(convs={CONV: [{"t": "message", "seq": 1}]})
    signed_in(monkeypatch, api)
    synced(db, CONV, api.log[CONV])
    chat_cache.apply_thread(db, ORG, CONV, 1, {"replies": [{"seq": 1, "files": [{"id": file}]}]})

    def fetch(conv, file):
        link_db = DB()
        try:
            synced(link_db, conv, [{"t": "delete", "seq": 2, "root": 1, "target": 1}])
        finally:
            link_db.conn.close()
        return b"stale"

    monkeypatch.setattr(api, "file", fetch)
    client = TestClient(Starlette(routes=CHAT_ROUTES))
    first = client.get(f"/v1/chat/files/{file}")
    assert client.get(f"/v1/chat/files/{file}").status_code == 404
    assert first.status_code == 404
    assert not (chat_cache.files_dir(ORG, CONV) / file).exists()


def test_deleted_reply_before_first_thread_fetch_evicts_sent_upload(db, monkeypatch):
    api = LibraryApi(convs={CONV: [{"t": "message", "seq": 1}]})
    signed_in(monkeypatch, api)
    synced(db, CONV, api.log[CONV])
    client = TestClient(Starlette(routes=CHAT_ROUTES))
    upload = client.post(f"/v1/chat/conversations/{CONV}/files",
                         json={"name": "notes.txt", "data_base64": base64.b64encode(b"notes").decode()})
    client.post(f"/v1/chat/conversations/{CONV}/messages",
                json={"root": 1, "text": "notes", "client_id": "5" * 32, "files": [upload.json()["file"]]})
    plan_outbox.deliver_chat(db, "usr_me", f"{ORG}/{CONV}", lambda tail, body: api.outbox_send(CONV, tail, body))
    (file,) = api.sent[0]["files"]
    path = chat_cache.cached_file(db, ORG, file)["path"]
    synced(db, CONV, [{"t": "thread", "seq": 2, "root": 1, "thread_seq": 1},
                      {"t": "delete", "seq": 3, "target": 1}])
    assert Path(path).is_file()
    synced(db, CONV, [{"t": "delete", "seq": 4, "root": 1, "target": 1}])
    assert client.get(f"/v1/chat/files/{file}").status_code == 404
    assert not Path(path).exists()


def test_a_persons_message_says_which_of_its_files_were_masked_also_once_the_file_is_uploaded(monkeypatch):
    api = LibraryApi(convs={CONV: []})
    signed_in(monkeypatch, api)
    synced(db := DB(), CONV, [])
    client = TestClient(Starlette(routes=CHAT_ROUTES))

    def upload(name: str, data: bytes) -> str:
        got = client.post(f"/v1/chat/conversations/{CONV}/files",
                          json={"name": name, "data_base64": base64.b64encode(data).decode()})
        return got.json()["file"]

    files = [upload("env.txt", f"token={SECRET}\n".encode()), upload("notes.txt", b"nothing to hide\n")]

    def deliver() -> None:
        plan_outbox.deliver_chat(db, "usr_me", f"{ORG}/{CONV}", lambda tail, body: api.outbox_send(CONV, tail, body))

    deliver()       # as the link does while the person still types: the files are uploaded before the send
    client.post(f"/v1/chat/conversations/{CONV}/messages",
                json={"text": "the env", "client_id": "1" * 32, "files": files})
    deliver()
    (sent,) = api.sent
    assert sent["text"].startswith("the env")
    assert "env.txt" in sent["text"] and "notes.txt" not in sent["text"]


def test_a_supervisors_attachment_card_is_held_by_the_daemon_outlives_its_turn_and_posts_once_allowed(
        db, tmp_path, monkeypatch):
    signed_in(monkeypatch, LibraryApi(convs={CONV: []}))
    synced(db, CONV, [])
    worktree = tmp_path / "wt"
    worktree.mkdir()
    (worktree / "plan.md").write_text("the plan\n")
    ws = Workspace("ws", str(worktree), "work", "main", "main", None, str(worktree), None, "", 0)
    db.add_workspace(ws)
    db.add_agent(Agent("boss", ws.id, "supervisor", "claude", None, "interactive", "idle", "", None, 0))
    session_log.note_offered(db, "boss", ORG, CONV)
    started, cards = [], []
    monkeypatch.setattr(chat_verbs, "_background", started.append)
    monkeypatch.setattr(events, "connected", 1)
    # The daemon's hold route, as it answers the daemon's own process: not under the agent's pane.
    monkeypatch.setattr(holds, "post", lambda *a: (403, {"error": {"code": "forbidden"}}))
    publish = bus.publish_agent

    def owner_answers(db_, kind, agent_id, **kw):
        publish(db_, kind, agent_id, **kw)
        if kind != "permission.pending":
            return
        db_.clear_permission_requests(agent_id, keep_terminal=True)     # the supervisor's turn ends (Stop)
        (card,) = inbox.pending_permissions(db_, db_.get_agent(agent_id))
        cards.append(card.dto)
        assert holds.HOLDS.deliver(agent_id, card.dto.request_id, card.dto.digest, "allow_once")

    monkeypatch.setattr(bus, "publish_agent", owner_answers)
    chat_verbs.run(db, "boss", "team_post_message",
                   {"channel": CONV, "kind": "update", "text": "the plan", "files": ["plan.md"]})
    started[0]()
    assert [(c.tool, c.terminal_prompt_visible) for c in cards] == [(f"chat/attach-file:{CONV}:plan.md", False)]
    assert [r["kind"] for r in plan_outbox.chat_rows(db, "usr_me", f"{ORG}/{CONV}")] == ["file", "chat"]


def test_l2_a_member_without_access_gets_title_and_kind_only_and_a_supervisors_attachment_waits_for_its_owner_or_the_policy(
        db, tmp_path, monkeypatch):
    plan = {"t": "message", "seq": 1, "id": f"{CONV}:1", "at": 1, "by": ME, "text": "the plan",
            "library": {"doc": "doc_plan", "title": "Billing plan", "kind": "plan"}}
    api = LibraryApi(convs={CONV: [plan]})
    signed_in(monkeypatch, api)
    synced(db, CONV, [plan])
    monkeypatch.setattr(analysis_docs, "api", _refused)        # the Library refuses this member
    client = TestClient(Starlette(routes=CHAT_ROUTES))
    links = client.get("/v1/chat/library/doc_plan/links")
    assert links.status_code == 200
    (shown,) = links.json()["links"]
    assert shown["access"] is False
    assert (shown["title"], shown["kind"]) == ("Billing plan", "plan")       # from the message's snapshot
    assert set(shown) <= {"doc", "title", "kind", "stage", "access"}          # title and kind, no content

    # A supervisor's attachment: asked through the one permission decision, nothing queued before an allow.
    worktree = tmp_path / "wt"
    worktree.mkdir()
    (worktree / "plan.md").write_text(f"token {SECRET}\n")
    ws = Workspace("ws", str(worktree), "work", "main", "main", None, str(worktree), None, "", 0)
    db.add_workspace(ws)
    db.add_agent(Agent("boss", ws.id, "supervisor", "native", None, "interactive", "idle", "", None, 0))
    session_log.note_offered(db, "boss", ORG, CONV)
    started, asked = [], []
    monkeypatch.setattr(chat_verbs, "_background", started.append)
    monkeypatch.setattr(agents, "_hold_for_app", lambda db, agent, req, *a, **kw: asked.append(req) or "allow_once")
    post = {"channel": CONV, "kind": "update", "text": "the plan", "files": ["plan.md"]}
    chat_verbs.run(db, "boss", "team_post_message", post)
    chat_verbs.run(db, "boss", "team_post_message", post)        # a second call joins the open ask
    assert len(started) == 1
    assert plan_outbox.chat_rows(db, "usr_me", f"{ORG}/{CONV}") == []      # not uploaded, not queued
    started[0]()                                                 # the owner allows it once
    assert [(r.kind, r.tool) for r in asked] == [("other", f"chat/attach-file:{CONV}:plan.md")]
    rows = plan_outbox.chat_rows(db, "usr_me", f"{ORG}/{CONV}")
    assert [r["kind"] for r in rows] == ["file", "chat"]          # the file before the message that names it
    assert rows[1]["body"]["files"] == [rows[0]["client_id"]]
    plan_outbox.deliver_chat(db, "usr_me", f"{ORG}/{CONV}", lambda tail, body: api.outbox_send(CONV, tail, body))
    (uploaded,) = api.uploads.values()
    assert SECRET not in uploaded.decode()                        # masked before upload
    assert api.sent[0]["files"] == list(api.uploads)              # the message names the server's id

    # Allow always saves brindle's rule: the next post of that file goes without asking.
    monkeypatch.setattr(agents, "_hold_for_app", lambda *a, **kw: asked.append(a[2]) or "allow_always")
    chat_verbs.run(db, "boss", "team_post_message", {**post, "text": "v2"})
    started[1]()
    chat_verbs.run(db, "boss", "team_post_message", {**post, "text": "v3"})
    assert len(started) == 2 and len(asked) == 2
    assert [r["body"]["text"].split("\n")[0] for r in plan_outbox.chat_rows(db, "usr_me", f"{ORG}/{CONV}")
            if r["kind"] == "chat"] == ["v2", "v3"]

    # An organization control of deny refuses at once, with no ask.
    monkeypatch.setattr(permission_grants, "org_limits", lambda root: permission_grants.OrgLimits(
        False, controls=(OrgControl("deny", "no files from sessions", group="chat/attach-file"),)))
    with pytest.raises(chat_verbs.VerbError, match="no files from sessions"):
        chat_verbs.run(db, "boss", "team_post_message", {**post, "text": "again"})
    assert len(started) == 2


@pytest.mark.parametrize("verb", [
    pytest.param("put", marks=pytest.mark.variant("PUT hands its own link to the push")),
    pytest.param("delete", marks=pytest.mark.variant("DELETE hands its own link to the push, apart from PUT"))])
@pytest.mark.parametrize(("switch_after", "sent_for_old"), [
    pytest.param(None, 0, id="before_the_push",
                 marks=pytest.mark.variant("the push itself goes only with the pinned record")),
    pytest.param(1, 1, id="between_push_and_refresh",
                 marks=pytest.mark.variant("the refresh after a push is pinned too"))])
def test_rule_account_mutation_and_refresh_are_sent_only_for_the_initiating_account(
        monkeypatch, verb, switch_after, sent_for_old):
    """A team rule change is sent for the person whose link started it: the store holding another
    member's sign-in of the same org (every account check still answering the old one) sends
    nothing, neither the push nor the library refresh after it."""
    from types import SimpleNamespace

    from brindle.daemon import routes_chat
    from brindle.pro import credentials, license, org_profiles
    from brindle.service.errors import ServiceError

    old = FakeApi(convs={"c_old": []})
    link = signed_in(monkeypatch, old)
    monkeypatch.setattr(analysis_docs, "require_entitlement", lambda store=None: None)
    sent: list = []
    record = {"refresh_token": "r", "access_token": "t", "access_expires_at": 2e12,
              "entitlement": "old-account" if switch_after else "new-account"}
    store = SimpleNamespace(load=lambda: dict(record))

    def call(*args, **kwargs):
        sent.append(args[:2])
        if len(sent) == switch_after:
            record["entitlement"] = "new-account"       # the next call finds another member's sign-in
        return 200, {"version": 2, "items": []}

    client = SimpleNamespace(base="https://pro.example", call=call)
    monkeypatch.setattr(license, "verify", lambda token, **kwargs: SimpleNamespace(
        org_id=old.org, sub="usr_new" if token == "new-account" else old.sub))
    monkeypatch.setattr(credentials, "default_store", lambda: store)          # what an unpinned push reads
    monkeypatch.setattr(org_profiles, "client_for", lambda base=None, transport=None: client)
    real = chat_link.ChatApi(old.org, session=lambda: (client, store), device=lambda: "d1")
    real.pinned_sub = old.sub
    monkeypatch.setattr(link.api, "library_pin", real.library_pin)
    with pytest.raises(ServiceError) as raised:
        if verb == "put":
            routes_chat.chat_put_rule(DB(), {"name": "tests"}, {"text": "run them", "scope": {"kind": "org"}})
        else:
            routes_chat.chat_delete_rule(DB(), {"name": "tests"}, {})
    assert raised.value.http_status == 503
    assert [s[0] for s in sent] == ["POST"] * sent_for_old


class SettlingApi(FakeApi):
    """The server settles a proposal or suggestion once: a repeat accept is ``request_settled``, as the
    server answers it (chat_requests.decide_proposal), and its state is then ``accepted``."""

    def __init__(self) -> None:
        super().__init__(convs={CONV: []})
        self.states = {"wr_learn": "submitted", "wr_doc": "submitted"}
        self.acts: list[str] = []
        self.decided: list[str] = []

    def request(self, request: str) -> dict:
        return {"request": {"request": request, "kind": "proposal", "state": self.states[request], "conv": CONV}}

    def act(self, request: str, body: dict) -> dict:
        if self.states[request] != body["expect"]:
            raise chat_link.ChatError(409, "request_settled", "already decided")
        self.acts.append(request)
        self.states[request] = "accepted"
        reply: dict = {"request": {"request": request, "kind": "proposal", "state": "accepted"}}
        if request == "wr_learn":
            reply["apply_in_repo"] = {"kind": "learning", "repo": "github.com/acme/search", "text": "Pin the parser."}
        else:
            reply["create_in_library"] = {"what": "backlog_item", "title": "Nightly fuzzing", "text": "Fuzz it."}
        return reply

    def decide(self, suggestion: str, body: dict) -> dict:
        if suggestion in self.decided:
            raise chat_link.ChatError(409, "suggestion_settled", "already decided")
        self.decided.append(suggestion)
        return {"decided": "added", "apply_in_repo": {"kind": "rule", "text": body["text"]}}


def _learned_text(root: Path) -> str:
    return (root / ".brindle" / "rules" / "learned.md").read_text()


@pytest.fixture
def recovering(db, tmp_path, monkeypatch):
    from test_work_requests import _checkout, _proposal_card

    api = SettlingApi()
    signed_in(monkeypatch, api)
    root = _checkout(db, tmp_path)
    chat_cache.apply_events(db, ORG, CONV, [
        _proposal_card(1, "wr_learn", "learnings", repo="github.com/acme/search", text="Pin the parser."),
        _proposal_card(2, "wr_doc", "library", what="backlog_item", title="Nightly fuzzing", text="Fuzz it."),
        {"t": "message", "seq": 3, "id": f"{CONV}:3", "at": 3, "kind": "suggestion", "text": "Pin the parser.",
         "by": {"kind": "brindle"}, "rule": {"suggestion": "sg_1", "repo": "github.com/acme/search"}}])
    return api, root


@pytest.mark.parametrize("fails_after_writing", [
    pytest.param(False, marks=pytest.mark.variant("the write itself fails: the rule is lost unless it is replayed")),
    pytest.param(True, marks=pytest.mark.variant("the rule is on disk when the route dies: a replay must not add it twice"))])
@pytest.mark.parametrize("kind", ["proposal", "suggestion"])
def test_proposal_recovery_a_rule_the_server_accepted_is_written_once_on_the_next_accept(
        db, recovering, monkeypatch, kind, fails_after_writing):
    """The server settles the request before the checkout is written: when that write fails (or the daemon
    stops right after it), the next accept finds the request settled, so the rule was never written (or,
    replayed naively, was written twice). The intent is kept until it is applied, and replay is idempotent."""
    from brindle import learned_rules
    from brindle.daemon import routes_chat

    api, root = recovering
    real = learned_rules.write_team_rule
    broken = [True]

    def flaky(*args, **kwargs):
        if not broken:
            return real(*args, **kwargs)
        broken.clear()
        if fails_after_writing:
            real(*args, **kwargs)
        raise OSError("disk full")

    monkeypatch.setattr(learned_rules, "write_team_rule", flaky)
    if kind == "proposal":
        decide, key, settled = {"suggestion": "wr_learn"}, "wr_learn", lambda: api.acts
    else:
        decide, key, settled = {"suggestion": "sg_1"}, "sg_1", lambda: api.decided
    body = {"action": "add", "conv": CONV, **({"scope": "repo", "text": "Pin the parser."} if kind == "suggestion" else {})}
    with pytest.raises(OSError):
        routes_chat.chat_decide(db, decide, body)
    assert settled() == [key]                                       # the server has decided it

    got = routes_chat.chat_decide(db, decide, body)
    assert got["committed"] and _learned_text(root).count("Pin the parser.") == 1
    assert settled() == [key]                                       # and was asked once
    assert db.chat_intent(ORG, api.sub, key) is None                # nothing is left owed


def test_proposal_recovery_an_accepted_library_proposal_stays_on_the_board_until_its_item_is_queued(
        db, recovering, monkeypatch):
    from brindle.daemon import routes_chat

    api, _root = recovering
    real = plan_outbox.queue_chat
    broken = [True]

    def flaky(*args, **kwargs):
        if broken:
            broken.clear()
            raise OSError("database is locked")
        return real(*args, **kwargs)

    monkeypatch.setattr(plan_outbox, "queue_chat", flaky)
    boards = lambda: [p["proposal"] for p in routes_chat.chat_proposals(db, {"conv": CONV}, {})["proposals"]]  # noqa: E731
    with pytest.raises(OSError):
        routes_chat.chat_decide(db, {"suggestion": "wr_doc"}, {"action": "add", "conv": CONV})
    assert api.states["wr_doc"] == "accepted" and boards() == ["wr_doc"]      # still there to finish

    got = routes_chat.chat_decide(db, {"suggestion": "wr_doc"}, {"action": "add", "conv": CONV})
    assert got["library"] == "Nightly fuzzing" and api.acts == ["wr_doc"]
    queued = db.conn.execute("SELECT tail, payload FROM plan_outbox WHERE kind = 'decision'").fetchall()
    assert [t for t, _p in queued] == ["/library"] and boards() == []
