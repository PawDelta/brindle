"""Files and the Library in Team chat (card l2; docs/design/team-chat/spec.md, sections 5.6 and 5.16)."""

from __future__ import annotations

import pytest
from starlette.applications import Starlette
from starlette.testclient import TestClient
from test_chat_link import ORG, FakeApi
from test_routes_chat import ME, signed_in, synced

from brindle import agents, chat_verbs, permission_grants, plan_outbox
from brindle.daemon.routes_chat import CHAT_ROUTES
from brindle.db import Agent, Workspace
from brindle.pro import analysis_docs, chat_link, session_log
from brindle.pro.team_policy import OrgControl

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
