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


@pytest.mark.variant("the regression test for the cap: it fails on base, but the uncapped read sits on lines "
                     "(one-line conditionals) that every other request already runs")
def test_a_library_read_larger_than_the_old_limit_returns_the_whole_document(server, tmp_path, monkeypatch):
    srv, base = server
    srv.bodies[DOC_PATH] = json.dumps(LARGE).encode()
    store = credentials.FileStore(tmp_path / "pro")
    store.save({"access_token": "at_1", "refresh_token": "rt_1", "access_expires_at": time.time() + 900,
                "base_url": base})
    monkeypatch.setattr(ad, "require_entitlement", lambda store: None)
    # The read goes on a pooled kept-alive connection (which has its own cap, besides the
    # transport's), and that connection goes back to the pool for the next call.
    assert ad.api("GET", "/me", store=store) == {"ok": True}
    assert ad.api("GET", DOC_PATH, store=store) == LARGE
    assert ad.api("GET", "/me", store=store) == {"ok": True}
    assert len(srv.connections) == 1


def test_a_token_refresh_a_library_read_starts_keeps_the_cap(server, tmp_path, monkeypatch):
    srv, base = server
    srv.bodies["/token/refresh"] = json.dumps({
        "access_token": "at_2", "refresh_token": "rt_2", "token_type": "Bearer", "expires_in": 900,
        "pad": "x" * (auth.MAX_RESPONSE + 4096)}).encode()
    store = credentials.FileStore(tmp_path / "pro")
    store.save({"access_token": "at_1", "refresh_token": "rt_1", "access_expires_at": 0, "base_url": base})
    monkeypatch.setattr(ad, "require_entitlement", lambda store: None)
    with pytest.raises(auth.TransportError):
        ad.api("GET", DOC_PATH, store=store)
    assert store.load()["refresh_token"] == "rt_1"   # the over-size answer was refused, not saved
    assert "GET" not in srv.requests                 # and the Library read was never sent
