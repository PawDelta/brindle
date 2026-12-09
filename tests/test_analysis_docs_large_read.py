"""A Library read is not cut off at the transport's response cap: a plan with
its revisions and threads can be far larger than the cap kept for sign-in."""
import json
import time

import pytest

from brindle.pro import analysis_docs as ad
from brindle.pro import auth, credentials
from test_pro_transport_keepalive import server  # noqa: F401 - the local HTTP server fixture

DOC_PATH = "/analysis-docs/d1"
LARGE = {"id": "d1", "version": 3,
         "files": [{"name": "plan.md", "md": "x" * (auth.MAX_RESPONSE + 4096)}]}


@pytest.mark.parametrize("pooled", [
    False,
    pytest.param(True, marks=pytest.mark.variant(
        "the read goes on a pooled kept-alive connection, which has its own cap, and returns it to the pool")),
])
def test_a_library_read_larger_than_the_old_limit_returns_the_whole_document(server, tmp_path, monkeypatch,
                                                                            pooled):
    srv, base = server
    srv.bodies[DOC_PATH] = json.dumps(LARGE).encode()
    store = credentials.FileStore(tmp_path / "pro")
    store.save({"access_token": "at_1", "refresh_token": "rt_1", "access_expires_at": time.time() + 900,
                "base_url": base})
    monkeypatch.setattr(ad, "require_entitlement", lambda store: None)
    if pooled:
        assert ad.api("GET", "/me", store=store) == {"ok": True}
    assert ad.api("GET", DOC_PATH, store=store) == LARGE
    if pooled:
        assert ad.api("GET", "/me", store=store) == {"ok": True}
        assert len(srv.connections) == 1
