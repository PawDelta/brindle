from contextlib import closing
from datetime import timedelta
import json

import pytest

from brindle.daemon.routes_media_launch import post_launch_slot
from brindle.media import calendar, entry, missed
from brindle.media.drafts import WriterOutput
from brindle.media.store import MediaStore
from brindle.media.types import DraftKind, Platform, Stakes
from brindle.service.errors import ServiceError

from media.media_fixtures import Clock, add_account, add_delivery, add_story
from media.test_api import api  # noqa: F401


@pytest.fixture
def media_store(tmp_path):
    with closing(MediaStore(tmp_path / "media.db")) as store:
        store.set_switch(True)
        yield store


class FakeClock(Clock):
    elapsed = timedelta()

    def now(self):
        return super().now() + self.elapsed

    def advance(self, **parts):
        self.elapsed += timedelta(**parts)


class Writer:
    def write(self, request):
        text = "Thanks for reaching out." if request.kind is DraftKind.REPLY else request.quotable[0].text
        return WriterOutput(text, Stakes.HIGH)


def _slot(store, clock, account_id, *, hours, scheduled=False, launch=False):
    when = clock.now() + timedelta(hours=hours)
    body = {
        "text": f"Launch notes for {hours}.", "date": when.date().isoformat(),
        "status": "scheduled" if scheduled else "draft",
        "slots": [{"accountId": account_id, "dueAt": when.isoformat()}],
    }
    if launch:
        if store.conn.execute("SELECT 1 FROM media_sources WHERE id = 'launch'").fetchone() is None:
            add_story(store, "launch", "Launch announcement.", rule=json.dumps({
                "text": "Wait for release v3.0", "mode": "after_event",
                "unlock": {"kind": "release_published", "ref": "v3.0"},
            }))
        return post_launch_slot(store, clock, {"id": "launch"}, body)
    return calendar.save(store, None, body, clock)


def _target(store, account_id, key, at, text, **details):
    discovered = at + timedelta(hours=12)
    store.conn.execute(
        "INSERT INTO media_outreach_targets (id, account_id, external_id, handle, text, channels_json, "
        "details_json, discovered_at) VALUES (?, ?, ?, ?, ?, '[\"replies\"]', ?, ?)",
        (key, account_id, key, f"@{key}", text, json.dumps({"publishedAt": at.isoformat(), **details}),
         discovered.isoformat()),
    )


@pytest.mark.variant(
    "An offline gap with only already-handled posts and out-of-window launch slots must not produce a missed report."
)
def test_empty_gap_has_no_report(media_store):
    clock = FakeClock()
    account = add_account(media_store, Platform.X)
    missed.heartbeat(media_store, clock)
    _slot(media_store, clock, account.id, hours=3, scheduled=True, launch=True)
    _slot(media_store, clock, account.id, hours=4)
    _slot(media_store, clock, account.id, hours=7, launch=True)
    add_story(media_store, "posted", "Exports now support CSV.")
    clock.advance(hours=2)
    media_store.conn.execute("UPDATE media_source_items SET published_at = ? WHERE id = 'posted'", (clock.now().isoformat(),))
    clock.advance(hours=1)
    add_delivery(media_store, Platform.X, "posted-draft", clock.now().isoformat())
    media_store.conn.execute("UPDATE media_drafts SET source_item_ids_json = '[\"posted\"]' WHERE id = 'posted-draft'")
    clock.advance(hours=3)
    assert missed.heartbeat(media_store, clock)
    assert missed.report(media_store)["report"] is None


def test_overnight_report_and_local_drafting(media_store, monkeypatch):
    clock = FakeClock()
    account = add_account(media_store, Platform.X)
    add_story(media_store, "release", "Exports now support CSV.")
    start = clock.now()
    missed.heartbeat(media_store, clock)
    slot = _slot(media_store, clock, account.id, hours=4, launch=True)
    calendar.save(media_store, slot["id"], {
        "text": "The launch notes are ready.", "date": slot["date"], "status": "draft",
        "revision": slot["revision"], "slots": slot["accountSlots"],
    }, clock)
    _target(media_store, account.id, "question", start + timedelta(hours=1), "Can I export to CSV?")
    _target(media_store, account.id, "mention", start + timedelta(minutes=10), "I use this every day.", followers=10_000)
    _target(media_store, account.id, "small", start + timedelta(minutes=20), "Good launch.", followers=9_000)
    _target(media_store, account.id, "answered", start + timedelta(minutes=30), "Is there a guide?")
    media_store.conn.execute("UPDATE media_outreach_targets SET disposition = 'sent', resolved_at = ? WHERE id = 'answered'",
                             ((start + timedelta(hours=1)).isoformat(),))
    clock.advance(hours=6)
    assert missed.heartbeat(media_store, clock)
    # The source is collected after wake with its original publication timestamp.
    released = start + timedelta(hours=2)
    media_store.conn.execute("UPDATE media_source_items SET published_at = ? WHERE id = 'release'",
                             (released.isoformat(),))
    report = missed.report(media_store)["report"]
    assert [event["kind"] for event in report["events"]] == ["launch", "question", "release", "mention"]
    assert report["events"][2]["time"] == released.isoformat()
    assert report["start"] == start.isoformat()
    assert report["end"] == clock.now().isoformat()
    media_store.write_setting("large_account_followers", "8000")
    assert sum(event["kind"] == "mention" for event in missed.report(media_store)["report"]["events"]) == 2
    media_store.write_setting("large_account_followers", "10000")

    class CompetingWriter(Writer):
        checked = False

        def write(self, request):
            if not self.checked:
                self.checked = True
                with closing(MediaStore(media_store.path)) as other, pytest.raises(ServiceError) as error:
                    entry.draft_missed(other, report["id"], clock)
                assert error.value.http_status == 409
            return super().write(request)

    writer = CompetingWriter()
    monkeypatch.setattr(entry, "ModelDraftWriter", lambda store: writer)
    result = entry.draft_missed(media_store, report["id"], clock)
    assert result["drafted"] == 4
    assert not result["report"]["canDraft"]
    review = media_store.review_data(clock)
    assert len(review["stories"]) == 2
    assert len(media_store.outreach_data(clock)["replies"]) == 2
    assert media_store.conn.execute("SELECT COUNT(*) FROM media_deliveries").fetchone()[0] == 0
    assert entry.draft_missed(media_store, report["id"], clock)["drafted"] == 0


def test_short_gap_cannot_report_even_if_question_clock_ends_inside_it(media_store):
    clock = FakeClock()
    account = add_account(media_store, Platform.X)
    _target(media_store, account.id, "question", clock.now() - timedelta(minutes=40), "What changed?")
    missed.heartbeat(media_store, clock)
    clock.advance(hours=1)
    assert missed.heartbeat(media_store, clock)
    assert missed.report(media_store)["report"] is None


def test_dismissal_persists_and_only_applies_to_its_gap(media_store):
    clock = FakeClock()
    account = add_account(media_store, Platform.X)
    missed.heartbeat(media_store, clock)
    _slot(media_store, clock, account.id, hours=1, launch=True)
    clock.advance(hours=2)
    missed.heartbeat(media_store, clock)
    old = missed.report(media_store)["report"]["id"]
    missed.dismiss(media_store, old)

    with closing(MediaStore(media_store.path)) as reopened:
        assert missed.report(reopened)["report"] is None
        _slot(reopened, clock, account.id, hours=1, launch=True)
        clock.advance(hours=2)
        missed.heartbeat(reopened, clock)
        missed.dismiss(reopened, old)
        assert missed.report(reopened)["report"]["id"] != old


def test_hosted_interest_creates_one_dismissible_local_inbox_note(api):
    def notes():
        response = api("GET", "/v1/inbox")
        assert response.status_code == 200
        return [item for item in response.json() if item["kind"] == "media_hosting_interest"]

    with closing(MediaStore()) as store:
        store.set_switch(True)
        add_account(store, Platform.X)

    assert not notes()
    assert api("POST", "/v1/media/missed/interest").status_code == 200
    [note] = notes()
    assert api("POST", "/v1/media/missed/interest").status_code == 200
    assert notes() == [note]
    assert api("POST", f"/v1/inbox/{note['request_id']}/dismiss", json={"item": note}).status_code == 200
    assert not notes()
    with closing(MediaStore()) as store:
        assert missed.hosted_interest(store) == note["request_id"]
