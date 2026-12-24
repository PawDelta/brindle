from contextlib import closing

import pytest

from brindle.daemon import routes_media_support
from brindle.media import agent
from brindle.media.adapters.x import XAdapter
from brindle.media.store import MediaStore
from brindle.media.types import Platform, SourceItem

from .media_fixtures import Clock, Writer, add_account, assert_media_ok
from .test_adapters import FakeHttp
from .test_api import api


@pytest.mark.variant("Review approval and Calendar must agree with the Results receipt for the same dry run, without a network send")
def test_source_change_goes_from_review_to_a_dry_run_receipt(api, monkeypatch):
    clock = Clock()
    monkeypatch.setattr(routes_media_support, "SystemClock", lambda: clock)
    fact = "Exports now support CSV."

    class Releases:
        source_id = "releases"
        kind = "github"

        def fetch(self, since):
            return [SourceItem(self.source_id, "v2.14", "2.14 is out", fact, None, clock.now(), kind="release")]

    with closing(MediaStore()) as store:
        store.set_switch(True)
        account = add_account(store, Platform.X)
        store.conn.execute(
            "INSERT INTO media_sources (id, kind, name, created_at) VALUES (?, ?, ?, ?)",
            (Releases.source_id, Releases.kind, "Releases", clock.now().isoformat()),
        )
        client = FakeHttp()
        adapter = XAdapter(client, dry_run=False)
        run = dict(clock=clock, connectors=[Releases()], writer=Writer(), adapters={account.id: adapter})
        first = agent.run_once(store, **run)
        assert (first.new_items, first.drafts, first.sent) == (1, 1, 0)

        review = api("GET", "/v1/media/review")
        assert_media_ok(review)
        [story] = review.json()["stories"]
        [version] = story["versions"]
        assert version["text"] == fact
        draft_id = version["draftId"]
        approved = api("POST", f"/v1/media/review/drafts/{draft_id}/decision",
                       json={"action": "approve", "revision": version["revision"]})
        assert_media_ok(approved)

        [delivery] = store.conn.execute("SELECT * FROM media_deliveries WHERE draft_id = ?", (draft_id,)).fetchall()
        assert approved.json()["deliveryId"] == delivery["id"]
        assert delivery["state"] == "scheduled"
        assert delivery["approved_at"] and delivery["pacing_json"]
        calendar = api("GET", "/v1/media/calendar")
        assert_media_ok(calendar)
        [post] = calendar.json()["posts"]
        assert (post["id"], post["text"], post["status"]) == (draft_id, fact, "scheduled")

        assert agent.run_once(store, **run).sent == 1
        [preview] = adapter.previews
        assert (preview.draft_id, preview.text) == (draft_id, fact)
        assert client.requests == []

    results = api("GET", "/v1/media/results")
    assert_media_ok(results)
    [receipt] = results.json()["receipts"]["sends"]
    assert (receipt["id"], receipt["draftId"], receipt["state"], receipt["dryRun"]) == (
        delivery["id"], draft_id, "sent", True,
    )
    assert not receipt.get("url") and not receipt.get("stats")
