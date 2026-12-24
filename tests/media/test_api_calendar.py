import json
from contextlib import closing
from datetime import datetime, timezone

import pytest

from brindle.daemon import routes_media_support
from brindle.media import queue
from brindle.media.store import MediaStore
from brindle.media.types import Platform

from .media_fixtures import Clock, add_account, add_delivery, assert_media_ok
from .test_api import api


def test_saved_composition_is_visible_on_the_calendar_without_queuing_it(api):
    clock = Clock()
    assert api("GET", "/v1/media/calendar").json()["posts"] == []
    assert not MediaStore().exists()
    with closing(MediaStore()) as store:
        store.set_switch(True)
        account = add_account(store, Platform.X)
    saved = api("POST", "/v1/media/calendar/drafts", json={
        "text": "CSV export is available.", "status": "draft", "date": clock.now().date().isoformat(),
        "slots": [{"accountId": account.id}],
    })
    assert_media_ok(saved)

    calendar = api("GET", "/v1/media/calendar")
    assert_media_ok(calendar)
    [post] = [post for post in calendar.json()["posts"] if post["id"] == saved.json()["id"]]
    assert (post["text"], post["status"]) == ("CSV export is available.", "draft")
    with closing(MediaStore()) as store:
        assert store.conn.execute("SELECT id FROM media_deliveries").fetchall() == []


def test_scheduling_uses_platform_text_and_cancel_removes_pending_deliveries(api, monkeypatch):
    monkeypatch.setattr(routes_media_support, "SystemClock", Clock)
    earliest = "2026-12-16T11:30:00+00:00"
    with closing(MediaStore()) as store:
        store.set_switch(True)
        x, _ = add_delivery(store, Platform.X, "first-post", earliest, state="scheduled")
        bluesky = add_account(store, Platform.BLUESKY)
    body = {
        "text": "CSV export is available. It includes headers.", "date": "2026-12-16", "status": "draft",
        "slots": [{"accountId": x, "dueAt": earliest}, {"accountId": bluesky.id, "dueAt": earliest}],
        "edits": {"bluesky": "Export CSVs on Bluesky."},
        "customOpening": "Export your files.",
    }
    saved = api("POST", "/v1/media/calendar/drafts", json=body)
    assert_media_ok(saved)
    post = saved.json()
    path = f"/v1/media/calendar/drafts/{post['id']}"
    schedule = {**body, "status": "scheduled", "revision": post["revision"]}
    queued = api("PUT", path, json=schedule)
    assert_media_ok(queued)
    assert queued.json()["status"] == "scheduled"
    assert api("PUT", path, json=schedule).status_code == 409

    posts = {p["id"]: p for p in api("GET", "/v1/media/calendar").json()["posts"]}
    assert posts["first-post"]["status"] == "scheduled"
    listed = posts[post["id"]]
    assert listed["edits"] == body["edits"]
    assert listed["slots"][0]["date"] != listed["slots"][1]["date"]
    with closing(MediaStore()) as store:
        rows = store.conn.execute("SELECT account_id, due_at, text FROM media_deliveries WHERE id != 'first-post'").fetchall()
        assert {tuple(row) for row in rows} == {
            (x, "2026-12-17T07:00:00+00:00", "Export your files. It includes headers."),
            (bluesky.id, earliest, "Export CSVs on Bluesky."),
        }
        assert queue.due(store, Clock()) == []

    assert_media_ok(api("DELETE", path, json={"revision": listed["revision"]}))
    assert [p["id"] for p in api("GET", "/v1/media/calendar").json()["posts"]] == ["first-post"]
    with closing(MediaStore()) as store:
        assert [r["id"] for r in store.conn.execute("SELECT id FROM media_deliveries")] == ["first-post"]


def test_claimed_composition_cannot_be_edited_or_deleted(api, monkeypatch):
    class DueClock:
        def now(self):
            return datetime(2026, 12, 16, 11, 30, tzinfo=timezone.utc)

    monkeypatch.setattr(routes_media_support, "SystemClock", DueClock)
    with closing(MediaStore()) as store:
        store.set_switch(True)
        account = add_account(store, Platform.X)
    body = {"text": "Ready to publish.", "date": "2026-12-16", "status": "scheduled",
            "slots": [{"accountId": account.id}]}
    saved = api("POST", "/v1/media/calendar/drafts", json=body)
    assert_media_ok(saved)
    post = saved.json()
    path = f"/v1/media/calendar/drafts/{post['id']}"
    with closing(MediaStore()) as store:
        [delivery] = queue.due(store, DueClock())
        assert delivery.draft.text == body["text"]
    revision = {"revision": post["revision"]}
    assert api("PUT", path, json={**body, **revision, "text": "Replacement."}).status_code == 409
    assert api("DELETE", path, json=revision).status_code == 409
    # A post the network is still processing is just as locked: deleting it must not orphan the delivery.
    with closing(MediaStore()) as store:
        store.conn.execute("UPDATE media_deliveries SET state = 'pending', pending_json = '{}'")
    assert api("PUT", path, json={**body, **revision, "text": "Replacement."}).status_code == 409
    assert api("DELETE", path, json=revision).status_code == 409


@pytest.mark.variant("A post without required media or a link must leave no draft, delivery, or calendar row behind")
def test_scheduling_a_post_a_network_would_refuse_is_rejected_before_anything_is_saved(api, monkeypatch):
    monkeypatch.setattr(routes_media_support, "SystemClock", Clock)
    with closing(MediaStore()) as store:
        store.set_switch(True)
        instagram = add_account(store, Platform.INSTAGRAM)
        facebook = add_account(store, Platform.FACEBOOK)

    def schedule(account, text):
        return api("POST", "/v1/media/calendar/drafts", json={
            "text": text, "status": "scheduled", "date": "2026-12-16",
            "slots": [{"accountId": account.id, "dueAt": "2026-12-16T11:30:00+00:00"}],
        })

    refused = schedule(instagram, "CSV export is available.")
    assert refused.status_code >= 400 and "image or video" in refused.text
    refused = schedule(facebook, "CSV export is available.")
    assert refused.status_code >= 400 and "link or an image" in refused.text
    with closing(MediaStore()) as store:
        assert store.conn.execute("SELECT COUNT(*) FROM media_calendar_posts").fetchone()[0] == 0
        assert store.conn.execute("SELECT COUNT(*) FROM media_deliveries").fetchone()[0] == 0
        assert store.conn.execute("SELECT COUNT(*) FROM media_drafts").fetchone()[0] == 0

    # Facebook takes a link on its own.
    assert_media_ok(schedule(facebook, "CSV export is available: https://example.com/csv"))


@pytest.mark.parametrize("lead, accepted", [
    pytest.param("﻿", False, marks=pytest.mark.variant(
        "Stripping a byte order mark from a LinkedIn override would schedule text one unit over the limit",
    )),
    pytest.param(" ", True, marks=pytest.mark.variant(
        "Counting the no-break space that is stripped from a LinkedIn override would reject an exact-fit edit",
    )),
])
def test_scheduling_counts_a_platform_edit_as_stripped(api, monkeypatch, lead, accepted):
    monkeypatch.setattr(routes_media_support, "SystemClock", Clock)
    with closing(MediaStore()) as store:
        store.set_switch(True)
        account = add_account(store, Platform.LINKEDIN)
    scheduled = api("POST", "/v1/media/calendar/drafts", json={
        "text": "Notes.", "edits": {"linkedin": lead + "x" * 3000}, "status": "scheduled", "date": "2026-12-16",
        "slots": [{"accountId": account.id, "dueAt": "2026-12-16T11:30:00+00:00"}],
    })
    if accepted:
        assert_media_ok(scheduled)
    else:
        assert scheduled.status_code >= 400


@pytest.mark.parametrize("link, body_length, accepted", [
    pytest.param("https://example.com/" + "a" * 100, 255, True, marks=pytest.mark.variant(
        "Counting a recognized link appended by the scheduler at raw length would reject a post that exactly fits on X",
    )),
    pytest.param("http://localhost:8080/" + "a" * 60, 200, False, marks=pytest.mark.variant(
        "Giving an unrecognized localhost link X's fixed URL weight would let an oversized post through",
    )),
])
def test_scheduling_weighs_the_link_the_way_x_does(api, monkeypatch, link, body_length, accepted):
    monkeypatch.setattr(routes_media_support, "SystemClock", Clock)
    with closing(MediaStore()) as store:
        store.set_switch(True)
        account = add_account(store, Platform.X)
    scheduled = api("POST", "/v1/media/calendar/drafts", json={
        "text": "x" * body_length, "link": link, "status": "scheduled", "date": "2026-12-16",
        "slots": [{"accountId": account.id, "dueAt": "2026-12-16T11:30:00+00:00"}],
    })
    if accepted:
        assert_media_ok(scheduled)
    else:
        assert scheduled.status_code >= 400
        with closing(MediaStore()) as store:
            assert store.conn.execute("SELECT COUNT(*) FROM media_drafts").fetchone()[0] == 0


def test_scheduling_carries_the_editors_picture_and_title_to_each_network_that_takes_them(api, monkeypatch):
    monkeypatch.setattr(routes_media_support, "SystemClock", Clock)
    with closing(MediaStore()) as store:
        store.set_switch(True)
        instagram = add_account(store, Platform.INSTAGRAM)
        x = add_account(store, Platform.X)
        youtube = add_account(store, Platform.YOUTUBE)
    picture = {"kind": "image", "url": "https://example.com/roast.jpg", "width": 1080, "height": 1350,
               "alt": "A bag of the new roast beside a cup."}
    video = {"kind": "video", "url": "https://example.com/roast.mp4", "seconds": 30}

    def schedule(accounts, **more):
        return api("POST", "/v1/media/calendar/drafts", json={
            "text": "New roast is in.", "status": "scheduled", "date": "2026-12-16",
            "slots": [{"accountId": a.id, "dueAt": "2026-12-16T11:30:00+00:00"} for a in accounts], **more,
        })

    link = "https://example.com/roast"
    saved = schedule([instagram, x], media=[picture], link=link)
    assert_media_ok(saved)
    assert saved.json()["media"] == [{**picture, "seconds": 0}]
    with closing(MediaStore()) as store:
        rows = {r["platform"]: r for r in store.conn.execute("SELECT platform, media_json, text FROM media_drafts")}
    # the description the person wrote stays with the picture all the way to the queued draft
    assert json.loads(rows["instagram"]["media_json"]) == [
        ["image", "https://example.com/roast.jpg", 1080, 1350, 0, "A bag of the new roast beside a cup."]]
    assert json.loads(rows["x"]["media_json"]) == json.loads(rows["instagram"]["media_json"])
    assert rows["instagram"]["text"] == "New roast is in."
    assert rows["x"]["text"] == f"New roast is in.\n\n{link}"

    # YouTube takes a video and cannot go without a title; a picture is not a video.
    assert "title" in schedule([youtube], media=[video]).text
    assert "images" in schedule([youtube], media=[picture], postTitle="Roast day").text
    with closing(MediaStore()) as store:
        before = store.conn.execute("SELECT COUNT(*) FROM media_drafts").fetchone()[0]
    assert_media_ok(schedule([youtube], media=[video], postTitle="Roast day"))
    with closing(MediaStore()) as store:
        row = store.conn.execute("SELECT media_json, title FROM media_drafts WHERE platform = 'youtube'").fetchone()
        assert store.conn.execute("SELECT COUNT(*) FROM media_drafts").fetchone()[0] == before + 1
    assert (json.loads(row["media_json"]), row["title"]) == ([["video", "https://example.com/roast.mp4", 0, 0, 30.0]], "Roast day")

    # Media must be a public https address, not a path or a page of the app.
    assert schedule([instagram], media=[{**picture, "url": "http://example.com/roast.jpg"}]).status_code == 400


@pytest.mark.variant("An unknown TikTok clip duration must leave no draft behind and must not prevent scheduling once supplied")
def test_a_tiktok_video_is_scheduled_only_once_its_length_is_known(api, monkeypatch):
    monkeypatch.setattr(routes_media_support, "SystemClock", Clock)
    with closing(MediaStore()) as store:
        store.set_switch(True)
        tiktok = add_account(store, Platform.TIKTOK)

    def schedule(video):
        return api("POST", "/v1/media/calendar/drafts", json={
            "text": "New roast is in.", "status": "scheduled", "date": "2026-12-16", "media": [video],
            "slots": [{"accountId": tiktok.id, "dueAt": "2026-12-16T11:30:00+00:00"}],
        })

    clip = {"kind": "video", "url": "https://example.com/roast.mp4", "width": 1080, "height": 1920}
    refused = schedule(clip)
    assert refused.status_code == 400 and "how long" in refused.text
    with closing(MediaStore()) as store:
        assert store.conn.execute("SELECT COUNT(*) FROM media_drafts").fetchone()[0] == 0
    assert_media_ok(schedule({**clip, "seconds": 30}))


def test_a_thread_is_kept_for_the_text_networks_and_handed_to_the_person_to_send(api, monkeypatch):
    monkeypatch.setattr(routes_media_support, "SystemClock", Clock)
    with closing(MediaStore()) as store:
        store.set_switch(True)
        x = add_account(store, Platform.X)
        instagram = add_account(store, Platform.INSTAGRAM)

    def schedule(account, **more):
        return api("POST", "/v1/media/calendar/drafts", json={
            "text": "Three things about the new roast.", "status": "scheduled", "date": "2026-12-16",
            "thread": ["It is dark and a little sweet.", "It keeps for weeks."], **more,
            "slots": [{"accountId": account.id, "dueAt": "2026-12-16T11:30:00+00:00"}],
        })

    saved = schedule(x)
    assert_media_ok(saved)
    assert (saved.json()["kind"], saved.json()["parts"]) == ("thread", 3)
    with closing(MediaStore()) as store:
        row = store.conn.execute("SELECT kind, state, text FROM media_drafts").fetchone()
        assert store.conn.execute("SELECT COUNT(*) FROM media_deliveries").fetchone()[0] == 0
    # the queue's own handoff for a thread: the person sends it, every post in order
    assert (row["kind"], row["state"]) == ("thread", "you_send")
    assert row["text"].split("\n\n") == ["Three things about the new roast.", "It is dark and a little sweet.", "It keeps for weeks."]

    # a draft keeps the shape it still wants a picture for, so reopening it asks again
    draft = api("POST", "/v1/media/calendar/drafts", json={
        "text": "A photo goes with this.", "status": "draft", "date": "2026-12-16", "wants": "image",
        "slots": [{"accountId": x.id}],
    })
    assert_media_ok(draft)
    posts = api("GET", "/v1/media/calendar").json()["posts"]
    assert next(p for p in posts if p["id"] == draft.json()["id"])["wants"] == "image"

    [handoff] = api("GET", "/v1/media/review").json()["replies"]
    assert (handoff["kind"], handoff["copy"]) == ("Thread", row["text"])

    # a network that is not text only cannot take it yet, and a post that is too long for the network is refused
    assert "thread" in schedule(instagram, media=[{"kind": "image", "url": "https://example.com/a.jpg"}]).text
    too_long = schedule(x, thread=["a" * 400])
    assert too_long.status_code == 400 and "Post 2" in too_long.text
