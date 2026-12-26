"""Pasted Library and plan links use the same attachment as the explicit picker."""

import pytest
from starlette.applications import Starlette
from starlette.testclient import TestClient
from test_chat_library import CONV, LibraryApi
from test_chat_link import ORG
from test_routes_chat import signed_in, synced

from brindle import plan_outbox
from brindle.daemon.routes_chat import CHAT_ROUTES
from brindle.pro import analysis_docs


TOKEN = "dsl_" + "A" * 43


@pytest.mark.variant("a reply keeps its root, and missing or foreign links must not stop the send")
@pytest.mark.parametrize("url,root,attached,expected", [
    (f"brindle://doc/doc_1?org={ORG}", None, None, "doc_1"),
    (f"https://plans.pawdelta.com/acme/rebuild/{TOKEN}", 1, None, "doc_1"),
    (f"brindle://doc/doc_1?org={ORG}", None, "already-attached", "already-attached"),
    (f"brindle://doc/missing?org={ORG}", None, None, None),
    ("brindle://doc/doc_1?org=org_other", None, None, None),
])
def test_pasted_library_link(db, monkeypatch, url, root, attached, expected):
    api = LibraryApi(convs={CONV: [{"t": "message", "seq": 1}]})
    signed_in(monkeypatch, api)
    synced(db, CONV, api.log[CONV])

    def library(method, path, **kwargs):
        if path == f"/share-links/{TOKEN}/design":
            return {"doc_id": "doc_1"}
        if path == "/analysis-docs/doc_1":
            return {"doc_id": "doc_1", "kind": "plan"}
        raise analysis_docs.Refused("missing document", 404, "not_found")

    monkeypatch.setattr(analysis_docs, "api", library)
    client = TestClient(Starlette(routes=CHAT_ROUTES))
    text = f"See [{url}]({url})."
    got = client.post(f"/v1/chat/conversations/{CONV}/messages", json={
        "text": text, "client_id": "a" * 32, "root": root, "library": attached,
    })
    assert got.status_code == 202
    plan_outbox.deliver_chat(db, api.sub, f"{ORG}/{CONV}", lambda tail, body: api.outbox_send(CONV, tail, body))
    (send,) = api.sent
    assert (send["text"], send.get("root"), send.get("library")) == (text, root, expected)
