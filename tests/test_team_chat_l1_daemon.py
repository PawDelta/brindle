"""Team chat L1, the daemon's half: Team chat talks to people, not to their agents' sessions. Nothing from a
conversation is delivered into a session, nothing is written as one, no session log or permission text leaves
the machine, and the person's presence is said only to a server that offers it."""

import asyncio
import json
import threading
import time

import pytest

from test_chat_link import ORG, FakeApi, FakeConnection, FakeTransport
from test_routes_chat import ME, ThreadApi, link_repo, signed_in, synced

from brindle import chat_cache, chat_verbs, plan_outbox
from brindle.daemon import holds
from brindle.db import DB, Agent, Workspace, _set_up
from brindle.native.events import EventLog
from brindle.pro import chat_link, session_log

CONV = "c" * 32
ADDRESS = "github.com/acme/search"      # the address ``link_repo`` gives the checkout
MAYA = {"kind": "person", "sub": "usr_maya", "device": "d2"}


def lead(db: DB, tmp_path, monkeypatch, provider: str = "claude", **kw) -> None:
    """A running lead session, offered in the channel its repository is linked to."""
    ws = Workspace("ws", str(tmp_path), "work", "main", "main", None, str(tmp_path), None, "", 0)
    db.add_workspace(ws)
    db.add_agent(Agent("boss", ws.id, "supervisor", provider, None, "interactive", "idle", "", None, 0, **kw))
    monkeypatch.setattr(chat_cache, "repo_address", lambda root: ADDRESS)
    session_log.note_offered(db, "boss", ORG, CONV)


class LinkedApi(ThreadApi):
    def bootstrap(self) -> dict:
        boot = super().bootstrap()
        boot["conversations"][0]["links"] = [ADDRESS]
        return boot


@pytest.mark.variant("delivery into a session coming back: once removed, it has no lines left for coverage to show")
def test_l1_a_mention_of_a_session_in_a_message_or_a_reply_is_never_delivered_into_it(db, tmp_path, monkeypatch):
    mention = [{"sub": "usr_me", "session": "boss"}]
    posted = {"t": "message", "id": "m1", "seq": 1, "root": None, "at": 1, "by": MAYA,
              "text": "@boss look", "mentions": mention}
    pointer = {"t": "thread", "seq": 2, "root": 1, "thread_seq": 1, "at": 2, "by": MAYA}
    api = LinkedApi(convs={CONV: [posted, pointer]})
    api.threads[(CONV, 1)] = [{**posted, "id": "r1", "root": 1, "text": "@boss and here"}]
    lead(db, tmp_path, monkeypatch)

    link = chat_link.ChatLink(api, FakeTransport(FakeConnection([])))
    asyncio.run(link.resume())
    for thread in threading.enumerate():
        if thread.name == "brindle-chat-mail":      # where an earlier version delivered from
            thread.join()

    assert [m["seq"] for m in chat_cache.messages(db, ORG, CONV)] == [1, 2]
    assert db.conn.execute("SELECT body FROM inbox WHERE agent_id='boss'").fetchall() == []


def test_l1_a_teammates_mail_an_earlier_version_queued_is_never_delivered(db, tmp_path, monkeypatch):
    lead(db, tmp_path, monkeypatch)
    old = f"[team chat #search chat:{CONV}:1]\n@boss look"
    db.enqueue("boss", old, "remote:person:maya")
    db.enqueue_held("boss", old, "remote:person:maya")
    db.enqueue("boss", "Add a dry-run flag", "remote:agent:planner-bot")     # an accepted work request

    _set_up.clear()                     # the next process to open the database is the upgraded one
    upgraded = DB(db.path)

    assert upgraded.unread("boss") == []
    assert upgraded.pop_pending("boss").body == "Add a dry-run flag"
    assert upgraded.pop_pending("boss") is None


class WritesApi(FakeApi):
    """The server's side of the outbox, with ``ChatApi``'s own dispatch: each write's path and body."""

    outbox_send = chat_link.ChatApi.outbox_send
    send = chat_link.ChatApi.send
    send_request = chat_link.ChatApi.send_request

    def __init__(self, **kw) -> None:
        super().__init__(**kw)
        self.writes: list[tuple[str, dict]] = []

    def _call(self, method, path, body=None, **kw) -> dict:
        self.writes.append((path, body))
        return {"seq": 1}

    def people(self, q, conv=None) -> dict:
        return {"people": [{"handle": "maya", "sub": "usr_maya"}]}


def test_l1_no_chat_write_goes_out_as_a_session(db, tmp_path, monkeypatch):
    api = WritesApi(convs={CONV: []})
    link = signed_in(monkeypatch, api)
    synced(db, CONV, [{"t": "message", "id": "m1", "seq": 1, "at": 1, "by": ME, "text": "hello"}])
    link_repo(db, monkeypatch, CONV)
    lead(db, tmp_path, monkeypatch)
    queued_as = {"session": "boss"}             # what an earlier version left waiting in the outbox
    for key, tail, body, kind in (("k_message_1", "/messages", {"text": "from the session"}, "chat"),
                                  ("k_request_1", "/requests", {"title": "queued earlier"}, "request"),
                                  ("k_passed_01", "/messages/1/passed", {"to": "maya"}, "chat")):   # Pass-on, removed
        plan_outbox.queue_chat(db, api.sub, f"{ORG}/{CONV}",
                               (key, tail, {**body, "as": queued_as, "idempotency_key": key}), kind=kind)

    chat_verbs.run(db, "boss", "team_send_work_request", {"channel": CONV, "to": "maya", "title": "asked now"})
    asyncio.run(link.drain_outbox())

    path = f"/conversations/{CONV}/requests"
    assert [(to, body.get("title"), "as" in body) for to, body in api.writes] == [
        (path, "queued earlier", False), (path, "asked now", False)]
    assert db.conn.execute("SELECT 1 FROM plan_outbox WHERE state='refused' AND tail LIKE '%/passed'").fetchone() is None
    assert db.conn.execute("SELECT 1 FROM plan_outbox WHERE state='waiting' AND tail LIKE '%/passed'").fetchone() is None


class SessionServer:
    """The server's session routes, the removed log one too: everything that arrives."""

    def __init__(self) -> None:
        self.got: list[tuple[str, dict]] = []

    def device_id(self) -> str:
        return "d" * 32

    def session_status(self, session: str, body: dict) -> dict:
        self.got.append(("status", body))
        return {"tag": body["tag"], "session_conv": "e" * 32}

    def log_append(self, session: str, body: dict) -> dict:
        self.got.append(("log", body))
        return {"head": len(body.get("events") or [])}


def test_l1_no_log_or_permission_text_leaves_the_machine(db, tmp_path, monkeypatch):
    chat_cache.save_bootstrap(db, ORG, {"me": {"sub": "usr_me"}, "conversations": [
        {"conv": CONV, "type": "channel", "links": [ADDRESS]}]})
    transcript = tmp_path / "events.jsonl"
    lead(db, tmp_path, monkeypatch, provider="native", transcript_path=str(transcript))
    running = {"boss": db.get_agent("boss")}
    uploader = session_log.Uploader(lambda: db, live=lambda db: running)
    uploader.org = ORG
    uploader.tick(1)
    EventLog(transcript).record("assistant", text="said in the transcript")
    holder = holds.LocalHolder("boss", "req_1", "digest")
    holder.about = {"tool": "bash", "question": "asked for permission"}     # where an earlier version put it
    assert holder.register(time.time() + 60, time.time() + 60)
    uploader.tick(2)
    doc = session_log.doc(ORG, "boss")
    plan_outbox.queue_chat(db, "usr_me", doc, ("k_log_row_1", "/log", {"events": [{"text": "queued earlier"}]}),
                           kind="session")

    server = SessionServer()
    plan_outbox.deliver_chat(db, "usr_me", doc, lambda tail, body: session_log.send_row(db, server, "boss", tail, body),
                             kind="session")

    assert {kind for kind, _ in server.got} == {"status"}
    sent = json.dumps(server.got)
    assert "said in the transcript" not in sent and "asked for permission" not in sent
    assert plan_outbox.chat_rows(db, "usr_me", doc) == []


def test_l1_a_status_says_an_autopilot_goal_only_never_the_first_prompt_or_a_question(db, tmp_path, monkeypatch):
    lead(db, tmp_path, monkeypatch, task="fix the login for acme")
    db.add_autopilot("boss")
    db.update_autopilot("boss", question="which key should I use?")
    body = session_log.status_body(db, "boss", "state")
    assert (body["goal"], body["state"], "blocked_on" in body) == ("", "waiting_owner", False)
    db.update_autopilot("boss", goal="Cache the search index")
    assert session_log.status_body(db, "boss", "state")["goal"] == "Cache the search index"


@pytest.mark.variant("state left by an earlier version: an unmarked goal, queued or remembered, may be the first prompt")
def test_l1_a_status_an_earlier_version_left_behind_never_sends_the_first_prompt(db, tmp_path, monkeypatch):
    chat_cache.save_bootstrap(db, ORG, {"me": {"sub": "usr_me"}, "conversations": [
        {"conv": CONV, "type": "channel", "links": [ADDRESS]}]})
    lead(db, tmp_path, monkeypatch, task="fix the login for acme")
    old = {"repo": ADDRESS, "branch": "main", "tag": "main", "goal": "fix the login for acme", "conv": CONV}
    doc = session_log.doc(ORG, "boss")
    plan_outbox.queue_chat(db, "usr_me", doc, ("k_old_status", "/status", {
        **old, "event": "renew", "state": "idle", "idempotency_key": "k_old_status"}), kind="session")
    server = SessionServer()

    def deliver() -> None:
        plan_outbox.deliver_chat(db, "usr_me", doc, lambda tail, body: session_log.send_row(
            db, server, "boss", tail, body), kind="session")

    deliver()
    with db.tx() as c:      # what an earlier version remembered the server holds
        session_log._save(c, "boss", sent={"published": {**old, "org": ORG}})
    assert session_log.queue_status(db, "boss", "finish")
    deliver()

    assert [(body["event"], body["goal"]) for _, body in server.got] == [("renew", ""), ("finish", "")]


class PresenceApi(FakeApi):
    def __init__(self, features: list[str] | None, **kw) -> None:
        super().__init__(**kw)
        self.features = features

    def bootstrap(self) -> dict:
        boot = super().bootstrap()
        return boot if self.features is None else {**boot, "features": self.features}

    def presence(self) -> None:
        self.calls.append(("presence",))


@pytest.mark.parametrize("features,beats", [
    (["l1", "brindle"], 2),
    pytest.param(None, 0, marks=pytest.mark.variant("an older server has no presence route to call")),
])
def test_l1_presence_is_sent_only_to_a_server_that_offers_it(monkeypatch, features, beats):
    monkeypatch.setattr(session_log, "on_queued", None)     # the upload pass sets it: put back after
    api = PresenceApi(features)

    async def run() -> None:
        waits, done = [], asyncio.Event()

        class Held(FakeConnection):
            async def recv(self):
                await done.wait()       # the connection lasts until the second heartbeat wait
                return None

        async def wait(seconds: float) -> None:
            if seconds != chat_link.PRESENCE_EVERY:
                await link._ended.wait()        # the upload pass: one, then it ends with the connection
                return
            waits.append(seconds)
            if len(waits) >= 2:
                done.set()
                await asyncio.Event().wait()    # cancelled as the connection ends

        link = chat_link.ChatLink(api, FakeTransport(Held([])), wait=wait, upload=True)
        await link.resume()

    asyncio.run(run())

    assert api.calls.count(("presence",)) == beats
