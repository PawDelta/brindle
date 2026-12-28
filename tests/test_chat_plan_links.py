"""Pasted Library and plan links use the same attachment as the explicit picker."""

import asyncio

import pytest
from starlette.applications import Starlette
from starlette.testclient import TestClient
from test_chat_library import CONV, LibraryApi
from test_chat_link import ORG
from test_routes_chat import signed_in, synced

from brindle import bus, chat_cache, plan_outbox
from brindle.daemon.routes_chat import CHAT_ROUTES, _conv_dto
from brindle.pro import analysis_docs, auth, chat_link


TOKEN = "dsl_" + "A" * 43


def test_plan_events_refresh_once_without_unread(db, monkeypatch):
    api = LibraryApi(convs={CONV: []})
    link = signed_in(monkeypatch, api)
    api.log[CONV] = [{"t": "plan", "doc": "doc_1", "seq": seq} for seq in (1, 2)]

    async def catch_up():
        notice = {"org": ORG, "conv": CONV, "seq": 2}
        await link.on_thin_event(notice)
        await link._catching[CONV]
        await link.on_thin_event(notice)
        await asyncio.gather(*link._tasks)

    asyncio.run(catch_up())
    changes = [e["payload"] for e in bus.tail(db, kinds=("chat.changed",))
               if e["payload"]["what"] in ("plan", "here", "message")]
    assert changes == [{"org": ORG, "what": "plan", "conv": CONV, "doc": "doc_1"}]
    assert not _conv_dto(chat_cache.conv_row(db, ORG, CONV), db=db)["unread"]
    mixed = {"events": [{"t": "message", "seq": 3}, {"t": "plan", "doc": "doc_1", "seq": 4}]}
    assert link._apply(db, CONV, link._epoch_of(CONV), mixed) == 2
    assert _conv_dto(chat_cache.conv_row(db, ORG, CONV), db=db)["unread"]


@pytest.mark.variant("retention raised the floor past the last read: only plan notices were left, and the channel "
                     "stayed unread with nothing in it to read")
def test_retained_plan_notices_do_not_leave_channel_unread(db, monkeypatch):
    api = LibraryApi(convs={CONV: []})
    link = signed_in(monkeypatch, api)
    link._apply(db, CONV, link._epoch_of(CONV), {
        "floor": 3, "events": [{"t": "plan", "doc": "doc_1", "seq": 3}]})
    assert not _conv_dto(chat_cache.conv_row(db, ORG, CONV), db=db)["unread"]


@pytest.mark.variant("real non-message event kinds advance the channel head without adding unread messages")
@pytest.mark.parametrize("kind", ["member", "conv", "session", "work", "status"])
def test_non_message_events_do_not_leave_channel_unread(db, monkeypatch, kind):
    api = LibraryApi(convs={CONV: []})
    signed_in(monkeypatch, api)
    chat_cache.apply_events(db, ORG, CONV, [
        {"t": "message", "seq": 1, "by": {"kind": "person", "sub": "u_other"}, "text": "already read"},
    ], head=1)
    chat_cache.set_read(db, ORG, CONV, 1, 0)
    chat_cache.apply_events(db, ORG, CONV, [{"t": kind, "seq": 2}], head=2)
    assert not _conv_dto(chat_cache.conv_row(db, ORG, CONV), db=db)["unread"]


def test_deleting_a_read_message_does_not_leave_channel_unread(db, monkeypatch):
    api = LibraryApi(convs={CONV: []})
    signed_in(monkeypatch, api)
    chat_cache.apply_events(db, ORG, CONV, [
        {"t": "message", "seq": 1, "by": {"kind": "person", "sub": "u_other"}, "text": "already read"},
    ], head=1)
    chat_cache.set_read(db, ORG, CONV, 1, 0)
    chat_cache.apply_events(db, ORG, CONV, [{"t": "delete", "seq": 2, "target": 1}], head=2)
    assert not _conv_dto(chat_cache.conv_row(db, ORG, CONV), db=db)["unread"]


@pytest.mark.variant("a reply keeps its root, and missing or foreign links must not stop the send")
@pytest.mark.parametrize("url,root,attached,expected", [
    (f"brindle://doc/doc_1?org={ORG}", None, None, "doc_1"),
    (f"https://plans.pawdelta.com/acme/rebuild/{TOKEN}", 1, None, "doc_1"),
    (f"brindle://doc/doc_1?org={ORG}", None, "already-attached", "already-attached"),
    (" ".join(f"brindle://doc/missing_{n}?org={ORG}" for n in range(8)), None, None, None),
    ("brindle://doc/doc_1?org=org_other", None, None, None),
])
def test_pasted_library_link(db, monkeypatch, url, root, attached, expected):
    api = LibraryApi(convs={CONV: [{"t": "message", "seq": 1}]})
    link = signed_in(monkeypatch, api)
    synced(db, CONV, api.log[CONV])
    reads = []

    def library(method, path, **kwargs):
        reads.append(path)
        if path == f"/share-links/{TOKEN}/design":
            return {"doc_id": "doc_1"}
        if path == "/analysis-docs/doc_1":
            return {"doc_id": "doc_1", "kind": "plan"}
        raise analysis_docs.Refused("missing document", 404, "not_found")

    monkeypatch.setattr(analysis_docs, "api", library)
    client = TestClient(Starlette(routes=CHAT_ROUTES))
    urls = url.split()
    text = "See " + " ".join(f"[{u}]({u})" for u in urls) + "."
    got = client.post(f"/v1/chat/conversations/{CONV}/messages", json={
        "text": text, "client_id": "a" * 32, "root": root, "library": attached,
    })
    assert got.status_code == 202
    assert plan_outbox.chat_rows(db, api.sub, f"{ORG}/{CONV}")[0]["state"] == "waiting"
    assert reads == []
    asyncio.run(link._deliver_rows(CONV))
    (send,) = api.sent
    assert (send["text"], send.get("root"), send.get("library")) == (text, root, expected)
    if len(urls) > 1:
        assert 0 < len(reads) < len(urls)


@pytest.mark.variant("offline, a server error and a temporary 403 are told from a final answer in different ways")
@pytest.mark.parametrize("failure", [
    auth.TransportError("offline", network=auth.NETWORK_OFFLINE),
    analysis_docs.Refused("try later", 503, "unavailable"),
    analysis_docs.Refused("locked for now", 403, "key_unavailable"),
])
def test_pasted_link_waits_out_a_passing_lookup_failure(db, monkeypatch, failure):
    api = LibraryApi(convs={CONV: []})
    link = signed_in(monkeypatch, api)
    synced(db, CONV, [])
    failures = [failure]

    def library(method, path, **kwargs):
        if failures:
            raise failures.pop()
        return {"doc_id": "doc_1"}

    monkeypatch.setattr(analysis_docs, "api", library)
    client = TestClient(Starlette(routes=CHAT_ROUTES))
    texts = [f"See brindle://doc/doc_1?org={ORG}", "and then this"]
    for n, text in enumerate(texts):
        got = client.post(f"/v1/chat/conversations/{CONV}/messages", json={"text": text, "client_id": str(n) * 32})
        assert got.status_code == 202
    asyncio.run(link._deliver_rows(CONV))
    assert api.sent == []
    asyncio.run(link._deliver_rows(CONV))
    assert [(m["text"], m.get("library")) for m in api.sent] == [(texts[0], "doc_1"), (texts[1], None)]


@pytest.mark.variant("a resend after a lost answer must not look the plan up again and change its body")
def test_pasted_link_delivery_keeps_the_same_body_after_a_lost_answer(db, monkeypatch):
    api = LibraryApi(convs={CONV: []})
    link = signed_in(monkeypatch, api)
    synced(db, CONV, [])

    def library(method, path, **kwargs):
        if not api.sent:
            return {"doc_id": "doc_1"}
        raise analysis_docs.Refused("missing document", 404, "not_found")

    def send(conv, payload):
        api.sent.append(payload)
        if len(api.sent) == 1:
            raise chat_link.ChatError(502, "gateway_error")
        return {"seq": 1}

    monkeypatch.setattr(analysis_docs, "api", library)
    monkeypatch.setattr(api, "send", send)
    client = TestClient(Starlette(routes=CHAT_ROUTES))
    text = f"See **brindle://doc/doc_1?org={ORG}**:"
    got = client.post(f"/v1/chat/conversations/{CONV}/messages", json={"text": text, "client_id": "b" * 32})
    assert got.status_code == 202
    asyncio.run(link._deliver_rows(CONV))
    asyncio.run(link._deliver_rows(CONV))
    first, second = api.sent
    assert first == second
    assert second["text"] == text and second["library"] == "doc_1"
