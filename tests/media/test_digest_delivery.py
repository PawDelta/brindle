from contextlib import closing
from datetime import timedelta

from brindle.media import digest, metrics, settings
from brindle.media.store import MediaStore
from brindle.media.types import Platform
from brindle.service import inbox

from media.media_fixtures import Clock, add_delivery


def test_weekly_digest_lands_in_media_inbox_once_per_week(db):
    clock = Clock()
    now = clock.now()
    published = now - timedelta(days=3)

    class Reader:
        def read_stats(self, post_ids):
            return [metrics.PostStats(post_id, Platform.X, published, impressions=241) for post_id in post_ids]

    def cards():
        return [item for item in inbox.items(db, None, snapshot_rows=[]) if item.product == "media"]

    with closing(MediaStore()) as store:
        settings.set_enabled(store, True)
        account_id, _ = add_delivery(store, Platform.X, "release", published.isoformat())
        digest.build(store, clock=clock, readers={account_id: Reader()})
        assert cards() == []

        digest.deliver_weekly(store, now)
        first, = cards()
        assert first.kind == "media_digest"
        assert first.request_id == "2026-12-07"
        assert "241" in first.detail

        add_delivery(store, Platform.X, "another-release", published.isoformat())
        digest.deliver_weekly(store, now + timedelta(days=1))
        assert cards() == [first]

        digest.deliver_weekly(store, now + timedelta(weeks=1))
        assert [item.request_id for item in cards()] == ["2026-12-14", first.request_id]
