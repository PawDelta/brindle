"""The daemon's Team chat routes for the app (card c1; docs/design/team-chat/spec.md, section 5.6)."""

from __future__ import annotations

import asyncio

from starlette.applications import Starlette
from starlette.testclient import TestClient
from test_chat_link import ORG, FakeApi, FakeTransport

from brindle import chat_cache
from brindle.daemon.routes_chat import CHAT_ROUTES
from brindle.db import DB
from brindle.pro import chat_link

K1, K2 = "1" * 32, "2" * 32       # idempotency keys, as the app makes them
ME = {"kind": "person", "sub": "usr_me", "device": "d1"}


class ThreadApi(FakeApi):
    """The server's side, with threads: a reply lives in its thread's own log (server.md), and the
    conversation's log holds only a ``thread`` pointer to it."""

    def __init__(self, **kw) -> None:
        super().__init__(**kw)
        self.threads: dict[tuple[str, int], list[dict]] = {}

    def thread(self, conv: str, root: int, after: int = 0, limit: int = 50) -> dict:
        self.calls.append(("thread", conv, root, after))
        replies = [r for r in self.threads.get((conv, root), []) if r["seq"] > after]
        head = next(e for e in self.log[conv] if e["seq"] == root)
        return {"root": {**head, "replies": len(self.threads.get((conv, root), []))}, "replies": replies[:limit],
                "more": len(replies) > limit, "head": len(self.threads.get((conv, root), []))}


def signed_in(monkeypatch, api: FakeApi) -> chat_link.ChatLink:
    """The daemon's link for ``api``'s account, having read the bootstrap (who is signed in, and the
    conversations), as the local routes find it."""
    link = chat_link.ChatLink(api, FakeTransport())
    asyncio.run(link.refresh())
    monkeypatch.setattr(chat_link, "_active", link)
    return link


def synced(db: DB, conv: str, events: list[dict]) -> None:
    """What the chat link writes when the server's events arrive (card f3)."""
    chat_cache.apply_events(db, ORG, conv, events)


def test_c1_a_posted_message_shows_once_a_reply_is_in_its_thread_and_search_finds_only_synced(monkeypatch):
    first = {"t": "message", "seq": 1, "id": "c_general:1", "at": 1, "by": ME, "text": "the cache is warm",
             "client_id": K1}      # the server echoes the key to the message's sender
    api = ThreadApi(convs={"c_general": [first]})
    api.threads[("c_general", 1)] = [{"t": "message", "seq": 1, "id": "c_general:1:1", "root": 1, "at": 2, "by": ME,
                                      "text": "it is"}]
    signed_in(monkeypatch, api)
    db = DB()
    client = TestClient(Starlette(routes=CHAT_ROUTES))

    sent = client.post("/v1/chat/conversations/c_general/messages", json={"text": "the cache is warm", "client_id": K1})
    assert sent.status_code == 202
    assert sent.json()["state"] == "waiting"
    page = client.get("/v1/chat/conversations/c_general/messages").json()
    assert [p["client_id"] for p in page["pending"]] == [K1] and page["messages"] == []

    pointer = {"t": "thread", "seq": 2, "at": 2, "by": ME, "root": 1, "thread_seq": 1}
    synced(db, "c_general", [first, pointer])
    page = client.get("/v1/chat/conversations/c_general/messages").json()
    assert [m["text"] for m in page["messages"]] == ["the cache is warm"]      # once, and the pending row gone
    assert page["pending"] == []
    assert page["messages"][0]["replies"] == 1                                 # from the pointer, before opening
    assert not [c for c in api.calls if c[0] == "thread"]                      # opening a channel reads no replies
    thread = client.get("/v1/chat/conversations/c_general/threads/1").json()
    assert [m["text"] for m in thread["messages"]] == ["it is"]
    assert not thread["stale"]

    client.post("/v1/chat/conversations/c_general/messages", json={"text": "warm but unsent", "client_id": K2})
    hits = client.get("/v1/chat/search", params={"q": "warm"}).json()
    assert hits["source"] == "device"
    assert [h["seq"] for h in hits["hits"]] == [1]                              # the unsent message is not found


class VersionedApi(FakeApi):
    """A conversation changed by versioned puts (server.md: ``if_version``, else 409 ``conflict``)."""

    def __init__(self, **kw) -> None:
        super().__init__(**kw)
        self.conv = {"conv": "c_general", "type": "channel", "name": "general", "topic": "", "version": 3}

    def conversation(self, conv: str) -> dict:
        self.calls.append(("conversation", conv))
        return {"conversation": dict(self.conv), "members": 2}

    def patch_conv(self, conv: str, body: dict) -> dict:
        self.calls.append(("patch", conv, body["if_version"]))
        if body["if_version"] != self.conv["version"]:
            raise chat_link.ChatError(409, "conflict", "the conversation changed; read it again")
        self.conv.update({k: v for k, v in body.items() if k != "if_version"}, version=self.conv["version"] + 1)
        return {"conversation": dict(self.conv)}


def test_c1_a_change_from_a_stale_version_is_refused_with_the_conversation_as_it_is_now(monkeypatch):
    api = VersionedApi(convs={"c_general": []})
    signed_in(monkeypatch, api)
    client = TestClient(Starlette(routes=CHAT_ROUTES))

    stale = client.patch("/v1/chat/conversations/c_general", json={"topic": "mine", "if_version": 2})
    assert stale.status_code == 409
    assert stale.json()["error"]["conversation"]["version"] == 3                # what changed, to show
    assert [c for c in api.calls if c[0] == "patch"] == [("patch", "c_general", 2)]   # and never retried
    assert api.conv["topic"] == ""

    shown = client.get("/v1/chat").json()["conversations"][0]["version"]       # the version the app now shows
    done = client.patch("/v1/chat/conversations/c_general", json={"topic": "mine", "if_version": shown})
    assert done.status_code == 200 and done.json()["topic"] == "mine"
