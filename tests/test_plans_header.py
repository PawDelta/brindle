"""The Library server keeps shipping plans by itself for an app that has no Mark shipped, and tells the
two apart by this header."""

import pytest

from brindle.pro import auth


@pytest.mark.variant("the server ships plans by itself for an app that stops sending this header")
def test_requests_say_this_app_marks_plans_shipped_by_hand(monkeypatch):
    sent = []

    class Opener:
        def open(self, req, timeout):
            sent.append(req)
            raise OSError("stop here")

    transport = auth.UrllibTransport()
    transport.opener = Opener()
    monkeypatch.setattr(auth, "check_url", lambda url: None)
    try:
        transport.request("PUT", "https://example.invalid/progress", None, {})
    except Exception:  # noqa: BLE001 - only what was sent matters
        pass
    assert sent[0].get_header("X-brindle-plans") == "ship-by-hand"
