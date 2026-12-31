"""Team chat reaction writes and delivery through the daemon."""

import asyncio
from types import SimpleNamespace

import pytest
from starlette.applications import Starlette
from starlette.testclient import TestClient
from test_chat_link import FakeTransport, message
from test_routes_chat import ThreadApi, signed_in

from brindle import chat_cache
from brindle.daemon.routes_chat import CHAT_ROUTES, _conv_dto
from brindle.db import DB
from brindle.pro.chat_link import ChatApi, ChatError, ChatLink

CONV = "c_general"
EMOJI = "👍"
ROUTE = f"/v1/chat/conversations/{CONV}/messages/1/reactions"


def test_react_and_remove_through_route(db, monkeypatch):
    post = message(CONV, 1, "hello")
    api = ThreadApi(convs={CONV: [post]})
    signed_in(monkeypatch, api)
    chat_cache.set_person(db, api.org, "features", ["reactions"])
    current = set()

    def server(method, tail, body, **_):
        if method != "PUT" or tail != f"/conversations/{CONV}/messages/1/reactions":
            raise ChatError(404, "http_404")
        if body["on"]:
            current.add(body["emoji"])
        else:
            current.discard(body["emoji"])
        return {"message": {**post, **({"reactions": [
            {"emoji": emoji, "count": 1, "me": True, "subs": [api.sub]} for emoji in current
        ]} if current else {})}}

    monkeypatch.setattr(api, "_call", server, raising=False)
    monkeypatch.setattr(api, "react", ChatApi.react.__get__(api), raising=False)
    client = TestClient(Starlette(routes=CHAT_ROUTES))
    for on in (True, True, False):
        reply = client.put(ROUTE, json={"emoji": EMOJI, "on": on})
        assert reply.status_code == 200
        expected = [{"emoji": EMOJI, "count": 1, "me": True, "subs": [api.sub]}] if on else []
        assert reply.json()["message"].get("reactions", []) == expected


def test_missing_reaction_route_is_unavailable(db, monkeypatch):
    api = ThreadApi(convs={CONV: [message(CONV, 1, "hello")]})
    signed_in(monkeypatch, api)
    client = TestClient(Starlette(routes=CHAT_ROUTES))
    assert "reactions" not in client.get("/v1/chat").json()["features"]
    body = {"emoji": EMOJI, "on": True}
    unavailable = client.put(ROUTE, json=body)
    assert unavailable.json()["error"]["code"] == "reactions_unavailable"

    def missing(*args, **_):
        raise ChatError(404, "http_404")

    # The feature list can lag a server rollback.
    chat_cache.set_person(db, api.org, "features", ["reactions"])
    monkeypatch.setattr(api, "_call", missing, raising=False)
    monkeypatch.setattr(api, "react", ChatApi.react.__get__(api), raising=False)
    assert client.put(ROUTE, json=body).json()["error"]["code"] == "reactions_unavailable"


def test_a_reaction_is_not_sent_after_leaving_and_rejoining_while_the_token_is_fetched(db, monkeypatch):
    api = ThreadApi(convs={CONV: [message(CONV, 1, "hello")]})
    link = signed_in(monkeypatch, api)
    chat_cache.set_person(db, api.org, "features", ["reactions"])
    sent = []

    def load():
        link._moved_on(CONV)            # left, then back in under a new membership
        link.members.add(CONV)
        return {"refresh_token": "r", "access_token": "t", "access_expires_at": 2e12}

    client = SimpleNamespace(base="https://pro.example", call=lambda *args, **kwargs: sent.append(args) or (200, {}))
    real = ChatApi(api.org, session=lambda: (client, SimpleNamespace(load=load)), device=lambda: "d1")
    monkeypatch.setattr(api, "react", real.react, raising=False)
    reply = TestClient(Starlette(routes=CHAT_ROUTES)).put(ROUTE, json={"emoji": EMOJI, "on": True})
    assert (reply.status_code, reply.json()["error"]["code"]) == (403, "not_a_member")
    assert sent == []


@pytest.mark.variant("a refusal ends the membership it was for, never the one a rejoin began meanwhile")
@pytest.mark.parametrize("rejoined", [False, True])
def test_a_reaction_refused_for_membership_forgets_the_conversation(db, monkeypatch, rejoined):
    post = message(CONV, 1, "hello")
    api = ThreadApi(convs={CONV: [post]})
    link = signed_in(monkeypatch, api)
    chat_cache.apply_events(db, api.org, CONV, [post])
    chat_cache.set_person(db, api.org, "features", ["reactions"])

    def refuse(*args, **_):
        if rejoined:
            link._moved_on(CONV)
            link.members.add(CONV)
        raise ChatError(403, "not_a_member")

    monkeypatch.setattr(api, "react", refuse, raising=False)
    reply = TestClient(Starlette(routes=CHAT_ROUTES)).put(ROUTE, json={"emoji": EMOJI, "on": True})
    assert (reply.status_code, reply.json()["error"]["code"]) == (403, "not_a_member")
    assert bool(chat_cache.conv_row(db, api.org, CONV)) is rejoined


def test_reactions_an_older_version_applied_are_read_again_once_after_the_upgrade(tmp_path):
    path = tmp_path / "brindle.db"
    post = message(CONV, 1, "hello")
    db = DB(path)
    chat_cache.apply_events(db, "org", CONV, [post, {"t": "reaction", "seq": 2, "target": 1, "by": post["by"]}])
    # The older version moved `have` past the event and owed no read.
    db.conn.execute("DELETE FROM chat_rereads")
    if any(r["name"] == "rereads_reactions" for r in db.conn.execute("PRAGMA table_info(chat_convs)")):
        db.conn.execute("ALTER TABLE chat_convs DROP COLUMN rereads_reactions")
    db.conn.commit()
    db.conn.close()
    db = DB(path)
    assert chat_cache.pending_rereads(db, "org", CONV) == [(0, 1)]
    chat_cache.settle_reread(db, "org", CONV, 0, 1)
    db.conn.close()
    db = DB(path)
    assert chat_cache.pending_rereads(db, "org", CONV) == []
    db.conn.close()


@pytest.mark.parametrize("root", [
    pytest.param(None, marks=pytest.mark.variant("A reaction without a thread root must reread the channel message")),
    pytest.param(1, marks=pytest.mark.variant("Reply reactions reread a different log from the parent channel")),
])
def test_incoming_reaction_refreshes_message_without_unread(root):
    post = message(CONV, 1, "hello")
    reply = {**post, "root": 1, "text": "reply"}
    api = ThreadApi(convs={CONV: [post]})
    db = DB(":memory:")
    notices = []

    class Link(ChatLink):
        async def _db(self, fn, *args, **kwargs):
            return fn(db, *args, **kwargs)

        def _publish(self, db, what, **fields):
            notices.append(what)

    async def receive():
        link = Link(api, FakeTransport())
        await link.refresh()
        try:
            await link.catch_up(CONV)
            if root:
                chat_cache.apply_thread(db, api.org, CONV, root, {"replies": [reply]})
            chat_cache.set_read(db, api.org, CONV, 1, 0)
            chat_cache.set_person(db, api.org, "features", ["reactions"])
            reactions = [{"emoji": EMOJI, "count": 1, "me": True, "subs": [api.sub]}]
            event = {"t": "reaction", "seq": 2, "target": 1, "root": root, "by": post["by"]}
            api.log[CONV].append(event)
            if root:
                api.threads[CONV, root] = [{**reply, "reactions": reactions}]
            else:
                api.current[CONV, 1] = {**post, "reactions": reactions}
            notices.clear()
            chat_cache.note_head(db, api.org, CONV, 2)

            def conversation():
                return _conv_dto(chat_cache.conv_row(db, api.org, CONV), db=db, roots={})

            assert conversation()["unread"] is True  # The thin head is still unclassified.
            await link.catch_up(CONV)
            cached, = chat_cache.messages(db, api.org, CONV, thread=root or 0, limit=1)
            assert cached["message"]["reactions"] == reactions
            assert not cached["message"].get("edited_at")
            row = conversation()
            assert (row["unread"], row["unread_messages"], row["read_seq"]) == (False, 0, 1)
            assert notices and set(notices) == {"message"}
        finally:
            await link.stop()

    asyncio.run(receive())


def test_thread_page_started_before_reaction_keeps_reactions_already_reread():
    db = DB(":memory:")
    org = "org_a"
    post = message(CONV, 1, "root")
    reply = {**post, "root": 1, "text": "reply"}
    reactions = [{"emoji": EMOJI, "count": 1, "me": True, "subs": ["usr_me"]}]
    chat_cache.apply_events(db, org, CONV, [post])
    chat_cache.apply_events(db, org, CONV, [
        {"t": "reaction", "seq": 2, "target": 1},
        {"t": "reaction", "seq": 3, "root": 1, "target": 1},
    ])
    chat_cache.replace_message(db, org, CONV, {**post, "reactions": reactions})
    chat_cache.apply_thread(db, org, CONV, 1, {"replies": [{**reply, "reactions": reactions}]})
    chat_cache.apply_thread(db, org, CONV, 1, {"root": post, "replies": [reply]}, asked=1)
    for thread in (0, 1):
        cached, = chat_cache.messages(db, org, CONV, limit=1, thread=thread)
        assert cached["message"]["reactions"] == reactions
