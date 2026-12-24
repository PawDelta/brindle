import json
from dataclasses import dataclass
from datetime import datetime, time, timedelta, timezone

import pytest

from brindle.media import drafts, queue, review, settings
from brindle.media.adapters.x import XAdapter
from brindle.media.store import MediaStore
from brindle.media.types import Platform, Receipt

from .media_fixtures import add_story


@dataclass
class FakeClock:
    current: datetime

    def now(self):
        return self.current

    def advance(self, **delta):
        self.current += timedelta(**delta)


def add_account(store, name, *, zone=None):
    store.conn.execute(
        "INSERT INTO media_accounts (id, platform, handle, timezone, created_at) VALUES (?, 'x', ?, ?, ?)",
        (name, name, zone, "2026-12-01T00:00:00+00:00"),
    )


def approve(store, draft_id, account, text, *, kind="post"):
    store.conn.execute(
        """INSERT INTO media_drafts
           (id, account_id, platform, kind, text, content_hash, stakes, state, created_at, updated_at)
           VALUES (?, ?, 'x', ?, ?, ?, 'medium', 'approved', ?, ?)""",
        (draft_id, account, kind, text, text, "2026-12-01", "2026-12-01"),
    )


@pytest.mark.variant(
    "An overlapping dispatch using a separate connection must honor an active account claim even after the pacing gap."
)
def test_dispatch_waits_for_quiet_hours_and_gap_and_respects_active_claim(tmp_path):
    store = MediaStore(tmp_path / "media.db")
    settings.set_enabled(store, True)
    add_account(store, "team", zone="America/New_York")
    clock = FakeClock(datetime(2026, 12, 15, 11, 30, tzinfo=timezone.utc))
    policy = queue.Pacing(queue.Cap(3, 3), queue.Cap(0, 0), queue.Cap(0, 0))

    class OverlappingPass(XAdapter):
        def send(self, account, draft, clock):
            with_other_connection = MediaStore(store.path)
            overlapping_clock = FakeClock(clock.now() + timedelta(minutes=45))
            try:
                assert queue.send_due(with_other_connection, overlapping_clock, {"team": XAdapter()}) == []
            finally:
                with_other_connection.close()
            return super().send(account, draft, clock)

    adapter = OverlappingPass()
    adapters = {"team": adapter}
    for draft_id in ("first", "second"):
        approve(store, draft_id, "team", f"Post {draft_id}")
        queue.schedule(store, draft_id, clock, pacing={adapter.platform: policy})

    assert queue.send_due(store, clock, adapters) == []
    clock.advance(minutes=30)
    assert [r.draft_id for r in queue.send_due(store, clock, adapters)] == ["first"]
    assert queue.send_due(store, clock, adapters) == []
    clock.advance(minutes=45)
    assert [r.draft_id for r in queue.send_due(store, clock, adapters)] == ["second"]
    assert [preview.draft_id for preview in adapter.previews] == ["first", "second"]
    assert [row["state"] for row in store.conn.execute("SELECT state FROM media_drafts")] == ["sent", "sent"]


def test_post_cap_defers_next_post_until_next_local_day_per_account(tmp_path):
    store = MediaStore(tmp_path / "media.db")
    settings.set_enabled(store, True)
    for account in ("one", "two"):
        add_account(store, account, zone="America/New_York")
    clock = FakeClock(datetime(2026, 12, 14, 20, tzinfo=timezone.utc))
    adapters = {account: XAdapter() for account in ("one", "two")}
    approve(store, "first", "one", "First")
    queue.schedule(store, "first", clock)
    for draft_id, account in (("capped", "one"), ("other", "two")):
        approve(store, draft_id, account, "Same text on independent accounts")
        queue.schedule(store, draft_id, clock)
    clock.advance(days=1)
    assert [r.draft_id for r in queue.send_due(store, clock, adapters)] == ["first", "other"]
    clock.advance(hours=2)
    assert queue.send_due(store, clock, adapters) == []
    clock.advance(hours=14)
    assert [r.draft_id for r in queue.send_due(store, clock, adapters)] == ["capped"]


@pytest.mark.variant("a skipped local quiet-hours boundary can otherwise resolve to an earlier instant")
def test_spring_clock_change_does_not_end_quiet_hours_early(tmp_path):
    store = MediaStore(tmp_path / "media.db")
    settings.set_enabled(store, True)
    add_account(store, "team", zone="America/New_York")
    clock = FakeClock(datetime(2026, 3, 8, 6, 45, tzinfo=timezone.utc))
    adapter = XAdapter()
    adapters = {"team": adapter}
    policy = queue.Pacing(queue.Cap(1, 1), queue.Cap(0, 0), queue.Cap(0, 0), quiet_end=time(2, 30))
    approve(store, "post", "team", "Release")
    queue.schedule(store, "post", clock, pacing={adapter.platform: policy})

    assert queue.send_due(store, clock, adapters) == []
    clock.advance(minutes=45)
    assert [r.draft_id for r in queue.send_due(store, clock, adapters)] == ["post"]


@pytest.mark.variant("The same text with no picture is still a duplicate, and a cold reply is handed to the person.")
def test_queue_hands_off_cold_outreach_and_skips_duplicate_text(tmp_path):
    store = MediaStore(tmp_path / "media.db")
    settings.set_enabled(store, True)
    add_account(store, "team")
    clock = FakeClock(datetime(2026, 12, 15, 12, tzinfo=timezone.utc))
    approve(store, "post", "team", "Release")
    approve(store, "duplicate", "team", "Release")
    approve(store, "cold", "team", "Hello", kind="reply")
    original = queue.schedule(store, "post", clock)
    assert queue.schedule(store, "post", clock) == original
    assert queue.schedule(store, "duplicate", clock) is None
    assert queue.schedule(store, "cold", clock) is None
    assert [r.draft_id for r in queue.send_due(store, clock, {"team": XAdapter()})] == ["post"]
    assert dict(store.conn.execute("SELECT id, state FROM media_drafts").fetchall()) == {
        "post": "sent", "duplicate": "skipped", "cold": "you_send",
    }


def test_dispatch_holds_a_post_when_the_source_no_longer_allows_quoting(tmp_path):
    store = MediaStore(tmp_path / "media.db")
    settings.set_enabled(store, True)
    add_account(store, "team")
    text = "The update is ready."
    add_story(store, "release", text)
    approve(store, "post", "team", text)
    store.conn.execute(
        "UPDATE media_drafts SET state = 'awaiting_approval', content_hash = ?, source_item_ids_json = ?",
        (drafts.content_hash(text), json.dumps(["release"])),
    )
    clock = FakeClock(datetime(2026, 12, 15, 12, tzinfo=timezone.utc))
    assert review.decide(store, "post", {"action": "approve", "revision": 1}, clock)["deliveryId"]
    store.conn.execute(
        "UPDATE media_sources SET rule_json = ?",
        (json.dumps({"text": "Background only", "mode": "background_only"}),),
    )
    assert queue.send_due(store, clock, {"team": XAdapter()}) == []
    assert drafts.list_drafts(store)[0].state.value == "embargoed"


@pytest.mark.variant("Media switched off between the claim and the receipt: a post that went out must not be left unsettled.")
def test_successful_send_is_recorded_if_media_is_switched_off_in_flight(tmp_path):
    store = MediaStore(tmp_path / "media.db")
    settings.set_enabled(store, True)
    add_account(store, "team")
    store.write_setting("dry_run", "0")
    store.conn.execute("UPDATE media_accounts SET dry_run = 0")
    approve(store, "post", "team", "Release")
    clock = FakeClock(datetime(2026, 12, 15, 12, tzinfo=timezone.utc))
    delivery = queue.schedule(store, "post", clock)

    class SwitchOffAdapter(XAdapter):
        def send(self, account, draft, clock):
            settings.set_enabled(store, False)
            return Receipt(account.platform, draft.id, draft.revision, False, remote_id="published")

    queue.send_due(store, clock, {"team": SwitchOffAdapter()})
    assert not store.switched_on()
    settings.set_enabled(store, True)
    queue.recover_interrupted(store)
    assert tuple(store.conn.execute("SELECT state, remote_id FROM media_deliveries WHERE id = ?",
                                    (delivery.id,)).fetchone()) == ("sent", "published")


def test_delivery_with_the_same_caption_and_a_different_image_is_not_a_duplicate(tmp_path):
    store = MediaStore(tmp_path / "media.db")
    settings.set_enabled(store, True)
    add_account(store, "team")
    clock = FakeClock(datetime(2026, 12, 15, 12, tzinfo=timezone.utc))
    for draft_id, image in (("first", "a"), ("second", "b"), ("duplicate", "b")):
        approve(store, draft_id, "team", "Release")
        store.conn.execute("UPDATE media_drafts SET media_json = ? WHERE id = ?",
                           (json.dumps([["image", f"https://example.com/{image}.jpg", 0, 0, 0]]), draft_id))
    first = queue.schedule(store, "first", clock)
    assert first
    assert queue.schedule(store, "second", clock)
    assert queue.schedule(store, "duplicate", clock) is None
    assert [delivery.draft_id for delivery in queue.due(store, clock)] == ["first"]
    queue.record(store, first.id, Receipt(Platform.X, "first", 1, True), clock)
    clock.advance(days=1)
    assert [delivery.draft_id for delivery in queue.due(store, clock)] == ["second"]
