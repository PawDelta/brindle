"""The daemon's Team chat routes for the app (card c1; docs/design/team-chat/spec.md, section 5.6)."""

from __future__ import annotations

import pytest
from starlette.applications import Starlette
from starlette.testclient import TestClient

from brindle import chat_cache
from brindle.daemon.routes_chat import CHAT_ROUTES
from brindle.db import DB

ORG = "org_a"


def synced(db: DB, conv: str, events: list[dict]) -> None:
    """What the chat link writes when the server's events arrive (card f3)."""
    chat_cache.apply_events(db, ORG, conv, events)


@pytest.mark.team_chat("c1")
def test_c1_a_posted_message_shows_once_a_reply_is_in_its_thread_and_search_finds_only_synced():
    db = DB()
    client = TestClient(Starlette(routes=CHAT_ROUTES))
    sent = client.post("/v1/chat/conversations/c_general/messages",
                       json={"text": "the cache is warm", "client_id": "k1"})
    assert sent.status_code == 202
    assert sent.json()["state"] == "waiting"
    page = client.get("/v1/chat/conversations/c_general/messages").json()
    assert [p["client_id"] for p in page["pending"]] == ["k1"] and page["messages"] == []

    by = {"kind": "person", "sub": "usr_me", "device": "d1"}
    synced(db, "c_general", [
        {"t": "message", "seq": 1, "id": "m1", "at": 1, "by": by, "text": "the cache is warm", "client_id": "k1"},
        {"t": "message", "seq": 2, "id": "m2", "at": 2, "by": by, "text": "it is", "root": 1},
    ])
    page = client.get("/v1/chat/conversations/c_general/messages").json()
    assert [m["text"] for m in page["messages"]] == ["the cache is warm"]      # once, and the pending row gone
    assert page["pending"] == []
    thread = client.get("/v1/chat/conversations/c_general/threads/1").json()
    assert [m["text"] for m in thread["messages"]] == ["it is"]

    client.post("/v1/chat/conversations/c_general/messages", json={"text": "warm but unsent", "client_id": "k2"})
    hits = client.get("/v1/chat/search", params={"q": "warm"}).json()
    assert hits["source"] == "device"
    assert [h["seq"] for h in hits["hits"]] == [1]                              # the unsent message is not found
