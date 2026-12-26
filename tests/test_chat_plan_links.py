"""Pasted Library and plan links use the same attachment as the explicit picker."""

import asyncio

import pytest
from starlette.applications import Starlette
from starlette.testclient import TestClient
from test_chat_library import CONV, LibraryApi
from test_chat_link import ORG
from test_routes_chat import signed_in, synced

from brindle import plan_outbox
from brindle.daemon.routes_chat import CHAT_ROUTES
from brindle.pro import analysis_docs, chat_link


TOKEN = "dsl_" + "A" * 43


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
