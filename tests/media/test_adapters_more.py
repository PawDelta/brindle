"""Instagram, Facebook, YouTube and TikTok adapters, with a fake transport and no network."""

import json
from io import BytesIO
from datetime import datetime, timedelta, timezone

import pytest

from brindle.media import batch, drafts, networks, queue, voice
from brindle.media.adapters import HttpResponse
from brindle.media.adapters.bluesky import BlueskyAdapter
from brindle.media.adapters.facebook import FacebookAdapter
from brindle.media.adapters.instagram import InstagramAdapter
from brindle.media.adapters.tiktok import TikTokAdapter
from brindle.media.adapters.youtube import YouTubeAdapter
from brindle.media.types import Account, Draft, DraftKind, DraftState, Media, MediaKind, Platform

from media.media_fixtures import Clock, Writer, add_account, add_story, media_store  # noqa: F401

PHOTO = Media(MediaKind.IMAGE, "https://cdn.example.com/launch.jpg", 1080, 1350)
CLIP = Media(MediaKind.VIDEO, "https://cdn.example.com/launch.mp4", 1080, 1920, 30)


class FakeClock:
    def now(self):
        return datetime(2026, 12, 15, 12, tzinfo=timezone.utc)


class FakeTransport:
    """Answers by the first matching URL fragment and records every call."""

    def __init__(self, *replies):
        self.replies = list(replies)
        self.requests = []
        self.uploads = []

    def request(self, method, url, *, account, json, headers):
        self.requests.append((method, url, json, headers))
        for fragment, response in self.replies:
            if fragment in url:
                if isinstance(response, list):  # one answer per call, the last one repeats
                    return response.pop(0) if len(response) > 1 else response[0]
                return response
        return HttpResponse(404)

    def put_media(self, account, upload_url, source_url, content_type):
        self.uploads.append((upload_url, source_url, content_type))
        return HttpResponse(200, {"id": "vid1"})


def draft_for(adapter, *, text="We shipped CSV export.", media=(), title=None, kind=DraftKind.POST):
    account = Account("acct", adapter.platform, "acct", dry_run=False)
    return account, Draft("d1", account.id, adapter.platform, kind, text, state=DraftState.APPROVED,
                          media=media, title=title)


def adapters(client=None, *, dry_run=True):
    return {
        Platform.INSTAGRAM: InstagramAdapter(client, dry_run=dry_run, ig_user_id="17841"),
        Platform.FACEBOOK: FacebookAdapter(client, dry_run=dry_run, page_id="555"),
        Platform.YOUTUBE: YouTubeAdapter(client, dry_run=dry_run),
        Platform.TIKTOK: TikTokAdapter(client, dry_run=dry_run),
    }


MEDIA_FOR = {Platform.INSTAGRAM: PHOTO, Platform.FACEBOOK: PHOTO, Platform.YOUTUBE: CLIP, Platform.TIKTOK: CLIP}


@pytest.mark.parametrize("platform", [
    pytest.param(Platform.INSTAGRAM, marks=pytest.mark.variant(
        "The Instagram constructor default must never create or publish a photo container.")),
    pytest.param(Platform.FACEBOOK, marks=pytest.mark.variant(
        "The Facebook constructor default must never publish a photo to the page.")),
    pytest.param(Platform.YOUTUBE, marks=pytest.mark.variant(
        "The YouTube constructor default must never start or stream a resumable upload.")),
    pytest.param(Platform.TIKTOK, marks=pytest.mark.variant(
        "The TikTok constructor default must never query creator info or start a URL-pull post.")),
])
def test_default_is_dry_run_and_never_touches_the_transport(platform):
    client = FakeTransport()
    adapter = {
        Platform.INSTAGRAM: lambda: InstagramAdapter(client, ig_user_id="17841"),
        Platform.FACEBOOK: lambda: FacebookAdapter(client, page_id="555"),
        Platform.YOUTUBE: lambda: YouTubeAdapter(client),
        Platform.TIKTOK: lambda: TikTokAdapter(client),
    }[platform]()  # dry_run omitted: the constructor default must be a preview
    account, draft = draft_for(adapter, media=(MEDIA_FOR[platform],), title="Launch")

    receipt = adapter.send(account, draft, FakeClock())

    assert receipt.dry_run and receipt.remote_id is None and not receipt.problems
    assert [p.text for p in adapter.previews] == [draft.text]
    assert adapter.read_stats(["x"]) == []
    assert client.requests == [] and client.uploads == []


@pytest.mark.variant("An Instagram photo without alt text must still publish its container and return the resulting permalink.")
def test_instagram_image_goes_through_container_then_publish():
    client = FakeTransport(
        ("/17841/media_publish", HttpResponse(200, {"id": "999"})),
        ("/17841/media", HttpResponse(200, {"id": "ctr"})),
        ("/999?fields=permalink", HttpResponse(200, {"permalink": "https://www.instagram.com/p/abc/"})),
    )
    adapter = adapters(client, dry_run=False)[Platform.INSTAGRAM]
    account, draft = draft_for(adapter, media=(PHOTO,))

    receipt = adapter.send(account, draft, FakeClock())

    assert (receipt.remote_id, receipt.permalink) == ("999", "https://www.instagram.com/p/abc/")
    (_, create_url, create_body, _), (_, publish_url, publish_body, _), _ = client.requests
    assert create_url.endswith("/17841/media")
    assert create_body == {"caption": draft.text, "image_url": PHOTO.url}
    assert publish_url.endswith("/17841/media_publish") and publish_body == {"creation_id": "ctr"}


def test_facebook_posts_link_text_to_feed_and_images_to_photos():
    client = FakeTransport(
        ("/555/feed", HttpResponse(200, {"id": "555_1"})),
        ("/555/photos", HttpResponse(200, {"id": "77", "post_id": "555_2"})),
    )
    adapter = adapters(client, dry_run=False)[Platform.FACEBOOK]

    account, linked = draft_for(adapter, text="Read it: https://example.com/post.")
    first = adapter.send(account, linked, FakeClock())
    account, pictured = draft_for(adapter, media=(PHOTO,))
    second = adapter.send(account, pictured, FakeClock())

    assert (first.remote_id, first.permalink) == ("555_1", "https://www.facebook.com/555_1")
    assert client.requests[0][2] == {"message": linked.text, "link": "https://example.com/post"}
    assert second.remote_id == "555_2"
    assert client.requests[1][2] == {"url": PHOTO.url, "caption": pictured.text, "published": True}


def test_a_description_written_for_a_picture_goes_to_the_networks_that_take_one():
    described = Media(MediaKind.IMAGE, PHOTO.url, 1080, 1350, 0, "A bag of Winter Blend beside a cup.")
    client = FakeTransport(
        ("/17841/media_publish", HttpResponse(200, {"id": "999"})),
        ("/17841/media", HttpResponse(200, {"id": "ctr"})),
        ("/999?fields=permalink", HttpResponse(200, {"permalink": "https://www.instagram.com/p/abc/"})),
        ("/555/photos", HttpResponse(200, {"id": "77", "post_id": "555_2"})),
    )
    everything = adapters(client, dry_run=False)
    account, draft = draft_for(everything[Platform.INSTAGRAM], media=(described,))
    everything[Platform.INSTAGRAM].send(account, draft, FakeClock())
    account, draft = draft_for(everything[Platform.FACEBOOK], media=(described,))
    everything[Platform.FACEBOOK].send(account, draft, FakeClock())

    sent = {url.rsplit("/", 1)[-1]: body for _, url, body, _ in client.requests}
    assert sent["media"]["alt_text"] == described.alt
    assert sent["photos"]["alt_text_custom"] == described.alt


def test_youtube_sends_title_description_visibility_then_streams_the_video():
    upload = "https://www.googleapis.com/upload/youtube/v3/videos?uploadType=resumable&upload_id=u1"
    client = FakeTransport(("/upload/youtube/v3/videos", HttpResponse(200, headers={"Location": upload})))
    adapter = adapters(client, dry_run=False)[Platform.YOUTUBE]
    account, draft = draft_for(adapter, text="Notes on CSV export.", media=(CLIP,), title="CSV export")

    receipt = adapter.send(account, draft, FakeClock())

    assert (receipt.remote_id, receipt.permalink) == ("vid1", "https://www.youtube.com/watch?v=vid1")
    assert client.requests[0][2] == {
        "snippet": {"title": "CSV export", "description": "Notes on CSV export."},
        "status": {"privacyStatus": "private", "selfDeclaredMadeForKids": False},
    }
    assert client.uploads == [(upload, CLIP.url, "video/*")]


def test_youtube_refuses_an_upload_url_off_google():
    client = FakeTransport(("/upload/youtube", HttpResponse(200, headers={"Location": "https://evil.example/u"})))
    adapter = adapters(client, dry_run=False)[Platform.YOUTUBE]
    account, draft = draft_for(adapter, media=(CLIP,), title="Launch")

    assert adapter.send(account, draft, FakeClock()).problems == ("blocked",)
    assert client.uploads == []


def test_youtube_remote_video_stream_cannot_exceed_the_upload_size(media_store, monkeypatch):  # noqa: F811
    import http.client

    from brindle.media.adapters.local import _Transport

    class Response(BytesIO):
        status = 200

        def getheader(self, name, default=None):
            return "5" if name == "Content-Length" else default

    class Connection:
        def __init__(self, *args, **kwargs):
            pass

        def request(self, *args):
            pass

        close = request

        def getresponse(self):
            return Response(b"video" + b"extra")

    monkeypatch.setattr(http.client, "HTTPSConnection", Connection)
    account = Account("acct", Platform.YOUTUBE, "@t", dry_run=False)
    transport = _Transport(media_store, account, "https://www.googleapis.com", "test-token")
    sent = bytearray()

    def consume(method, target, pieces, length, headers):
        for piece in pieces:
            sent.extend(piece)
        return HttpResponse(201, {"id": "vid1"})

    monkeypatch.setattr(transport, "_send", consume)
    transport.put_media(account, "https://www.googleapis.com/upload/youtube/v3/videos", CLIP.url, "video/mp4")
    assert sent == b"video"


CREATOR = ("/creator_info/query/", HttpResponse(200, {
    "data": {"privacy_level_options": ["SELF_ONLY", "PUBLIC_TO_EVERYONE"], "max_video_post_duration_sec": 60},
    "error": {"code": "ok"}}))
INIT = ("/video/init/", HttpResponse(200, {"data": {"publish_id": "v_pub_1"}, "error": {"code": "ok"}}))


@pytest.mark.variant("TikTok must query the creator before pulling a video as SELF_ONLY and keep the publish ID pending.")
def test_tiktok_asks_the_creator_then_pulls_the_video_and_stays_pending():
    client = FakeTransport(CREATOR, INIT)
    adapter = adapters(client, dry_run=False)[Platform.TIKTOK]
    account, draft = draft_for(adapter, media=(CLIP,))

    receipt = adapter.send(account, draft, FakeClock())

    assert receipt.remote_id is None and json.loads(receipt.pending)["publish_id"] == "v_pub_1"
    assert ["creator_info" in url for _, url, _, _ in client.requests] == [True, False]  # asked before posting
    assert client.requests[1][2] == {
        "post_info": {"title": draft.text, "privacy_level": "SELF_ONLY"},
        "source_info": {"source": "PULL_FROM_URL", "video_url": CLIP.url},
    }


@pytest.mark.parametrize("creator", [
    pytest.param({"privacy_level_options": ["PUBLIC_TO_EVERYONE"], "max_video_post_duration_sec": 60},
                 marks=pytest.mark.variant("TikTok must refuse if the creator offers only public posting and the draft uses the private default.")),
    pytest.param({"privacy_level_options": ["SELF_ONLY"], "max_video_post_duration_sec": 10},
                 marks=pytest.mark.variant("this creator's longest video is shorter than the clip")),
    pytest.param({"privacy_level_options": ["SELF_ONLY"]},
                 marks=pytest.mark.variant("no usable creator limit means the clip cannot be checked")),
])
def test_tiktok_refuses_what_the_creators_account_does_not_allow(creator):
    client = FakeTransport(("/creator_info/query/", HttpResponse(200, {"data": creator, "error": {"code": "ok"}})))
    adapter = adapters(client, dry_run=False)[Platform.TIKTOK]
    account, draft = draft_for(adapter, media=(CLIP,))

    assert adapter.send(account, draft, FakeClock()).problems == ("blocked",)
    assert len(client.requests) == 1  # only the creator lookup went out


def test_tiktok_error_object_on_a_200_is_a_blocked_post():
    client = FakeTransport(CREATOR, ("/init/", HttpResponse(200, {"error": {"code": "unaudited_client_can_only_post_to_private_accounts"}})))
    adapter = adapters(client, dry_run=False)[Platform.TIKTOK]
    account, draft = draft_for(adapter, media=(CLIP,))

    receipt = adapter.send(account, draft, FakeClock())

    assert receipt.problems == ("blocked",) and receipt.remote_id is None


@pytest.mark.parametrize(("platform", "kwargs", "reason"), [
    pytest.param(Platform.INSTAGRAM, {}, "needs an image or video", marks=pytest.mark.variant(
        "A text-only Instagram draft must be blocked before creating a media container.")),
    pytest.param(Platform.TIKTOK, {}, "needs a video", marks=pytest.mark.variant(
        "A text-only TikTok draft must be blocked before querying the creator or starting a post.")),
    pytest.param(Platform.YOUTUBE, {"title": "Launch"}, "needs a video", marks=pytest.mark.variant(
        "A valid title without a clip must never start a YouTube upload.")),
    pytest.param(Platform.FACEBOOK, {}, "need a link or an image", marks=pytest.mark.variant(
        "A Facebook draft without a link or media must never be posted to the page.")),
    pytest.param(Platform.YOUTUBE, {"media": (CLIP,)}, "needs a title", marks=pytest.mark.variant(
        "A valid clip without a title must never start a YouTube upload.")),
    pytest.param(Platform.INSTAGRAM, {"media": (Media(MediaKind.IMAGE, "https://x.example/w.jpg", 3000, 1000),)},
                 "shape", marks=pytest.mark.variant("wide images are outside Instagram's feed ratio")),
    pytest.param(Platform.YOUTUBE, {"media": (PHOTO,), "title": "Launch"}, "does not take images",
                 marks=pytest.mark.variant("YouTube takes video only")),
    pytest.param(Platform.YOUTUBE, {"media": (CLIP,), "title": "t" * 101}, "over 100",
                 marks=pytest.mark.variant("YouTube titles stop at 100 characters")),
])
def test_media_rules_refuse_a_post_the_network_would_reject(platform, kwargs, reason):
    problems = networks.media_problems(platform, "No link here", kwargs.get("media", ()), kwargs.get("title"))
    assert any(reason in problem for problem in problems)

    # The live adapter refuses the same draft before any request goes out.
    client = FakeTransport()
    adapter = adapters(client, dry_run=False)[platform]
    account, draft = draft_for(adapter, text="No link here", **kwargs)
    receipt = adapter.send(account, draft, FakeClock())
    assert receipt.problems == ("blocked",) and client.requests == []


@pytest.mark.variant("A source video must carry its story title into the saved YouTube draft so it stays eligible for review.")
def test_drafter_prepares_a_youtube_title_for_a_source_with_video(media_store, monkeypatch):  # noqa: F811
    story = add_story(media_store, "release", "Exports now support CSV.")
    account = add_account(media_store, Platform.YOUTUBE)
    monkeypatch.setattr(drafts, "_source_media", lambda row: (CLIP,))

    [saved] = drafts.write_drafts(media_store, items=[story], accounts=[account], voice=voice.Voice(),
                                  writer=Writer(), clock=Clock())

    assert saved.title == story.title
    assert saved.media == (CLIP,) and saved.state is DraftState.AWAITING_APPROVAL


def test_stats_map_each_networks_counts_and_ignore_other_ids():
    ig = FakeTransport(
        ("/999/insights", HttpResponse(200, {"data": [{"name": "views", "values": [{"value": 500}]},
                                                      {"name": "shares", "values": [{"value": 4}]}]})),
        ("/999?", HttpResponse(200, {"id": "999", "timestamp": "2026-12-14T10:00:00+0000",
                                     "like_count": 12, "comments_count": 3})),
    )
    fb = FakeTransport(
        ("/555_1/insights", HttpResponse(200, {"data": [{"values": [{"value": 900}]}]})),
        ("/555_1?", HttpResponse(200, {"id": "555_1", "created_time": "2026-12-14T10:00:00+0000",
                                       "reactions": {"summary": {"total_count": 20}}, "shares": {"count": 2},
                                       "comments": {"summary": {"total_count": 5}}})),
    )
    yt = FakeTransport(("/youtube/v3/videos?", HttpResponse(200, {"items": [
        {"id": "vid1", "snippet": {"publishedAt": "2026-12-14T10:00:00Z"},
         "statistics": {"viewCount": "1200", "likeCount": "30", "commentCount": "7"}},
        {"id": "stranger", "snippet": {"publishedAt": "2026-12-14T10:00:00Z"}, "statistics": {}},
    ]})))
    tt = FakeTransport(
        ("/post/publish/status/fetch/", HttpResponse(200, {"data": {"publicaly_available_post_id": [7001]}, "error": {"code": "ok"}})),
        ("/video/query/", HttpResponse(200, {"error": {"code": "ok"}, "data": {"videos": [
            {"id": 7001, "create_time": 1797242400, "view_count": 800, "like_count": 40,
             "comment_count": 6, "share_count": 9}]}})),
    )
    live = {
        Platform.INSTAGRAM: InstagramAdapter(ig, dry_run=False, ig_user_id="17841"),
        Platform.FACEBOOK: FacebookAdapter(fb, dry_run=False, page_id="555"),
        Platform.YOUTUBE: YouTubeAdapter(yt, dry_run=False),
        Platform.TIKTOK: TikTokAdapter(tt, dry_run=False),
    }

    got = {platform: live[platform].read_stats([post_id])
           for platform, post_id in ((Platform.INSTAGRAM, "999"), (Platform.FACEBOOK, "555_1"),
                                     (Platform.YOUTUBE, "vid1"), (Platform.TIKTOK, "v_pub_1"))}

    expected = {
        Platform.INSTAGRAM: ("999", dict(impressions=500, likes=12, reposts=4, replies=3)),
        Platform.FACEBOOK: ("555_1", dict(impressions=900, likes=20, reposts=2, replies=5)),
        Platform.YOUTUBE: ("vid1", dict(impressions=1200, likes=30, reposts=None, replies=7)),
        Platform.TIKTOK: ("v_pub_1", dict(impressions=800, likes=40, reposts=9, replies=6)),
    }
    for platform, (post_id, counts) in expected.items():
        stat, = got[platform]
        assert (stat.post_id, stat.platform, stat.posted_at.tzinfo) == (post_id, platform, timezone.utc)
        assert {name: getattr(stat, name) for name in counts} == counts


def test_youtube_description_limit_counts_bytes_in_drafter_and_adapter():
    text = "é" * 2500  # 2,500 characters, 5,000 bytes: at the limit
    assert drafts._length(text, Platform.YOUTUBE) == 5000
    assert drafts._length(text + "é", Platform.YOUTUBE) > drafts.platform_limit(Platform.YOUTUBE)

    client = FakeTransport()
    adapter = adapters(client, dry_run=False)[Platform.YOUTUBE]
    account, draft = draft_for(adapter, text=text + "é", media=(CLIP,), title="Launch")
    assert adapter.send(account, draft, FakeClock()).problems == ("blocked",)
    assert client.requests == []


class Stepping:
    """A clock that moves forward between passes."""

    def __init__(self):
        self.current = datetime(2026, 12, 15, 12, tzinfo=timezone.utc)

    def now(self):
        return self.current


def live_delivery(store, platform, adapter, *, media):
    store.write_setting("dry_run", "0")
    store.conn.execute("INSERT INTO media_accounts (id, platform, handle, dry_run, created_at) VALUES ('acct', ?, '@t', 0, ?)",
                       (platform.value, "2026-12-01T00:00:00+00:00"))
    store.conn.execute(
        """INSERT INTO media_drafts (id, account_id, platform, kind, text, content_hash, stakes, state,
                                     created_at, updated_at, media_json)
           VALUES ('d1', 'acct', ?, 'post', 'We shipped CSV.', 'h', 'low', 'approved', ?, ?, ?)""",
        (platform.value, "2026-12-01", "2026-12-01",
         json.dumps([[media.kind.value, media.url, media.width, media.height, media.seconds] for media in media])),
    )
    clock = Stepping()
    queue.schedule(store, "d1", clock)
    return clock, {"acct": adapter}


def run_passes(store, clock, adapters_, passes):
    states = []
    for _ in range(passes):
        queue.send_due(store, clock, adapters_)
        clock.current += timedelta(minutes=5)
        states.append(store.conn.execute("SELECT state FROM media_deliveries").fetchone()[0])
    return states


def test_instagram_reel_is_resumed_from_its_saved_container_and_published_once(media_store):  # noqa: F811
    status = [HttpResponse(200, {"status_code": "IN_PROGRESS"}), HttpResponse(200, {"status_code": "IN_PROGRESS"}),
              HttpResponse(200, {"status_code": "FINISHED"})]
    client = FakeTransport(
        ("/17841/media_publish", HttpResponse(200, {"id": "999"})),
        ("/17841/media", HttpResponse(200, {"id": "ctr"})),
        ("/ctr?fields=status_code", status),
        ("/999?fields=permalink", HttpResponse(200, {"permalink": "https://www.instagram.com/reel/abc/"})),
    )
    adapter = InstagramAdapter(client, dry_run=False, ig_user_id="17841")
    clock, by_account = live_delivery(media_store, Platform.INSTAGRAM, adapter, media=(CLIP,))

    states = run_passes(media_store, clock, by_account, 3)
    media_store.write_setting("dry_run", "1")
    assert run_passes(media_store, clock, by_account, 1) == ["pending"]
    media_store.write_setting("dry_run", "0")
    states += run_passes(media_store, clock, by_account, 2)

    assert states == ["pending", "pending", "pending", "sent", "sent"]
    urls = [url for _, url, _, _ in client.requests]
    assert sum(url.endswith("/17841/media") for url in urls) == 1  # one container, never re-created
    assert sum(url.endswith("/media_publish") for url in urls) == 1
    row = media_store.conn.execute("SELECT remote_id, permalink, pending_json FROM media_deliveries").fetchone()
    assert tuple(row) == ("999", "https://www.instagram.com/reel/abc/", None)
    assert media_store.conn.execute("SELECT state FROM media_drafts").fetchone()[0] == "sent"


@pytest.mark.parametrize(("status", "publish", "expected"), [
    (HttpResponse(200, {"status_code": "ERROR"}), None, "blocked"),
    pytest.param(HttpResponse(200, {"status_code": "FINISHED"}), HttpResponse(500), "reconcile_required",
                 marks=pytest.mark.variant("a publish that may have gone out is never repeated")),
])
def test_instagram_reel_failure_and_ambiguous_publish_end_differently(media_store, status, publish, expected):  # noqa: F811
    client = FakeTransport(("/17841/media_publish", publish or HttpResponse(404)),
                           ("/17841/media", HttpResponse(200, {"id": "ctr"})), ("/ctr?fields=status_code", status))
    adapter = InstagramAdapter(client, dry_run=False, ig_user_id="17841")
    clock, by_account = live_delivery(media_store, Platform.INSTAGRAM, adapter, media=(CLIP,))

    states = run_passes(media_store, clock, by_account, 4)

    assert states == ["pending", expected, expected, expected]
    assert sum(url.endswith("/media_publish") for _, url, _, _ in client.requests) == (1 if publish else 0)


@pytest.mark.parametrize(("statuses", "expected"), [
    (["PROCESSING_DOWNLOAD", "PUBLISH_COMPLETE"], ["pending", "pending", "sent"]),
    pytest.param(["PROCESSING_DOWNLOAD", "FAILED"], ["pending", "pending", "blocked"],
                 marks=pytest.mark.variant("A TikTok download that later reports FAILED must end blocked without a remote post or a second init.")),
])
def test_tiktok_post_stays_pending_until_status_says_published_or_failed(media_store, statuses, expected):  # noqa: F811
    client = FakeTransport(CREATOR, INIT, ("/status/fetch/", [
        HttpResponse(200, {"data": {"status": status}, "error": {"code": "ok"}}) for status in statuses]))
    adapter = TikTokAdapter(client, dry_run=False)
    clock, by_account = live_delivery(media_store, Platform.TIKTOK, adapter, media=(CLIP,))

    states = run_passes(media_store, clock, by_account, 1)
    media_store.write_setting("dry_run", "1")
    states += run_passes(media_store, clock, by_account, 2)

    assert states == expected
    assert sum("/video/init/" in url for _, url, _, _ in client.requests) == 1
    remote = media_store.conn.execute("SELECT remote_id FROM media_deliveries").fetchone()[0]
    assert remote == ("v_pub_1" if expected[-1] == "sent" else None)


@pytest.mark.variant("An unreadable Instagram reel status must retain its container for reconciliation.")
def test_giving_up_on_an_unreadable_status_keeps_tracking_instead_of_failing(media_store):  # noqa: F811
    client = FakeTransport(("/17841/media", HttpResponse(200, {"id": "ctr"})),
                           ("/ctr?fields=status_code", HttpResponse(503)))
    adapter = InstagramAdapter(client, dry_run=False, ig_user_id="17841")
    clock, by_account = live_delivery(media_store, Platform.INSTAGRAM, adapter, media=(CLIP,))
    assert run_passes(media_store, clock, by_account, 1) == ["pending"]
    media_store.conn.execute("UPDATE media_deliveries SET pending_json = json_set(pending_json, '$.checks', 288)")

    assert run_passes(media_store, clock, by_account, 1) == ["reconcile_required"]
    kept = json.loads(media_store.conn.execute("SELECT pending_json FROM media_deliveries").fetchone()[0])
    assert kept["container"] == "ctr"


@pytest.mark.parametrize(("offered", "expected"), [
    pytest.param(["SELF_ONLY", "PUBLIC_TO_EVERYONE"], "PUBLIC_TO_EVERYONE", marks=pytest.mark.variant(
        "The queued TikTok post must send to the audience approved in review even when the private default is offered.")),
    pytest.param(["SELF_ONLY"], None, marks=pytest.mark.variant("TikTok withdrew the approved audience after approval")),
])
def test_approved_tiktok_audience_travels_from_approval_through_the_queue(media_store, offered, expected, monkeypatch):  # noqa: F811
    story = add_story(media_store, "release", "Exports now support CSV.")
    account = add_account(media_store, Platform.TIKTOK)
    monkeypatch.setattr(drafts, "_source_media", lambda row: (CLIP,))
    saved, = drafts.write_drafts(media_store, items=[story], accounts=[account], voice=voice.Voice(),
                                 writer=Writer(), clock=Clock())
    media_store.conn.execute("UPDATE media_accounts SET dry_run = 0")
    media_store.write_setting("dry_run", "0")
    built = batch.build_daily_batch(media_store, Clock())

    with pytest.raises(batch.DraftConflict):
        batch.approve(media_store, saved.id, 1, Clock(), batch_id=built.id, privacy="EVERYONE")
    batch.approve(media_store, saved.id, 1, Clock(), batch_id=built.id, privacy="PUBLIC_TO_EVERYONE")
    clock = Stepping()
    queue.schedule(media_store, saved.id, clock)
    creator = ("/creator_info/query/", HttpResponse(200, {
        "data": {"privacy_level_options": offered, "max_video_post_duration_sec": 60}, "error": {"code": "ok"}}))
    client = FakeTransport(creator, INIT)

    queue.send_due(media_store, clock, {account.id: TikTokAdapter(client, dry_run=False)})

    inits = [body for _, url, body, _ in client.requests if "/video/init/" in url]
    if expected:
        [init] = inits
        assert init["post_info"]["privacy_level"] == expected
    else:
        assert inits == []  # never quietly falls back to another audience
        assert media_store.conn.execute("SELECT state FROM media_deliveries").fetchone()[0] == "blocked"


@pytest.mark.parametrize(("platform", "body", "upload", "paused"), [
    pytest.param(Platform.BLUESKY, {"error": "ExpiredToken"}, False, True, id="bluesky-expired",
                 marks=pytest.mark.variant("An expired Bluesky token during record creation must pause that account for sign-in.")),
    pytest.param(Platform.BLUESKY, {"error": "InvalidToken"}, True, True, id="bluesky-blob-invalid"),
    pytest.param(Platform.FACEBOOK, {"error": {"type": "OAuthException", "code": 190}}, False, True, id="facebook-expired",
                 marks=pytest.mark.variant("Facebook Graph error 190 during page photo publishing must pause the page for sign-in.")),
    pytest.param(Platform.INSTAGRAM, {"error": {"type": "OAuthException", "code": 190}}, False, True, id="instagram-expired"),
    pytest.param(Platform.FACEBOOK, {"error": {"type": "OAuthException", "code": 200}}, False, False, id="facebook-permission",
                 marks=pytest.mark.variant("Facebook Graph error 200 is a publishing permission failure and must not trigger a sign-in pause.")),
    pytest.param(Platform.BLUESKY, b"<html>Bad request</html>", False, False, id="non-json-error"),
])
def test_live_publish_pauses_only_for_confirmed_credential_errors(media_store, monkeypatch, platform, body, upload, paused):  # noqa: F811
    import http.client

    from brindle.media.adapters.local import _Transport

    class Response(BytesIO):
        status = 400

        def getheaders(self):
            return []

    class Connection:
        def __init__(self, *args, **kwargs):
            pass

        def request(self, *args):
            pass

        putrequest = putheader = endheaders = send = close = request

        def getresponse(self):
            return Response(body if isinstance(body, bytes) else json.dumps(body).encode())

    monkeypatch.setattr(http.client, "HTTPSConnection", Connection)
    account = Account("acct", platform, "@t", dry_run=False)
    origin = "https://bsky.social" if platform is Platform.BLUESKY else "https://graph.facebook.com"
    transport = _Transport(media_store, account, origin, "test-token")
    if upload:
        monkeypatch.setattr(transport, "fetch_media", lambda *_: BytesIO(b"\xff\xd8\xff" + b"image"))
    adapter = (BlueskyAdapter(transport, dry_run=False, did="did:plc:team") if platform is Platform.BLUESKY
               else adapters(transport, dry_run=False)[platform])
    media = (PHOTO,) if upload or platform in (Platform.FACEBOOK, Platform.INSTAGRAM) else ()
    clock, by_account = live_delivery(media_store, platform, adapter, media=media)
    assert run_passes(media_store, clock, by_account, 1) == ["blocked"]
    pause = media_store.conn.execute("SELECT kind FROM media_pauses WHERE account_id = ?", (account.id,)).fetchone()
    assert (pause["kind"] if pause else None) == ("sign-in" if paused else None)


@pytest.mark.variant("TikTok rejects creator-info requests with a body or without the UTF-8 JSON header on the wire.")
def test_real_adapter_asks_tiktok_for_creator_info_with_the_documented_header(media_store, monkeypatch):  # noqa: F811
    import http.client

    from brindle.media.adapters.local import _Transport

    seen = []

    class Response(BytesIO):
        status = 200

        def getheaders(self):
            return []

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    class Connection:
        def __init__(self, host, port, **kwargs):
            pass

        def request(self, method, path, body, headers):
            seen.append((path, headers))
            self.path, self.headers, self.body = path, headers, body

        def getresponse(self):
            if "creator_info" in self.path:
                if self.body:  # the documented request has no body
                    return _Bad(b"{}")
                # The wire contract: TikTok refuses creator info without the charset header.
                if self.headers.get("Content-Type") != "application/json; charset=UTF-8":
                    return _Bad(b"{}")
                return Response(json.dumps({"data": {"privacy_level_options": ["SELF_ONLY"],
                                                     "max_video_post_duration_sec": 60},
                                            "error": {"code": "ok"}}).encode())
            return Response(json.dumps({"data": {"publish_id": "v_pub_1"}, "error": {"code": "ok"}}).encode())

        def close(self):
            pass

    class _Bad(Response):
        status = 400

    monkeypatch.setattr(http.client, "HTTPSConnection", Connection)
    account = Account("acct", Platform.TIKTOK, "@t", dry_run=False)
    adapter = TikTokAdapter(_Transport(media_store, account, "https://open.tiktokapis.com", "tok"),
                            dry_run=False, account=account)
    _, draft = draft_for(adapter, media=(CLIP,))

    receipt = adapter.send(account, draft, FakeClock())

    assert receipt.problems == () and json.loads(receipt.pending)["publish_id"] == "v_pub_1"
    assert [path for path, _ in seen][0].endswith("/creator_info/query/")


@pytest.mark.variant("An exhausted TikTok post must block a second post until a definitive failure frees the account.")
def test_exhausted_tiktok_status_recovers_from_the_saved_id_and_frees_the_account(media_store):  # noqa: F811
    from brindle.media import results

    client = FakeTransport(CREATOR, INIT, ("/status/fetch/", HttpResponse(503)))
    clock, by_account = live_delivery(media_store, Platform.TIKTOK, TikTokAdapter(client, dry_run=False), media=(CLIP,))
    assert run_passes(media_store, clock, by_account, 1) == ["pending"]
    media_store.conn.execute("UPDATE media_deliveries SET pending_json = json_set(pending_json, '$.checks', 288)")
    assert run_passes(media_store, clock, by_account, 1) == ["reconcile_required"]
    tracked = media_store.conn.execute("SELECT id, pending_json FROM media_deliveries WHERE draft_id = 'd1'").fetchone()
    assert json.loads(tracked["pending_json"])["publish_id"] == "v_pub_1"
    with pytest.raises(PermissionError):
        results.reconcile(media_store, tracked["id"], {"answer": "missing"}, clock)
    assert run_passes(media_store, clock, by_account, 2) == ["reconcile_required", "reconcile_required"]
    assert sum("/video/init/" in url for _, url, _, _ in client.requests) == 1
    media_store.conn.execute(
        """INSERT INTO media_drafts (id, account_id, platform, kind, text, content_hash, stakes, state,
                                     created_at, updated_at, media_json)
           SELECT 'd2', account_id, platform, kind, 'Second post.', 'h2', stakes, 'approved', created_at,
                  updated_at, media_json FROM media_drafts WHERE id = 'd1'""")
    queue.schedule(media_store, "d2", clock)
    clock.current += timedelta(days=2)

    # Still unknown: nothing is sent again and the second post waits behind it.
    queue.send_due(media_store, clock, by_account)
    assert sum("/video/init/" in url for _, url, _, _ in client.requests) == 1

    # A reply of the wrong shape is just as unknown: the saved id survives and "missing" stays refused.
    client.replies.insert(0, ("/status/fetch/", HttpResponse(200, {"data": ["PROCESSING_DOWNLOAD"], "error": {"code": "ok"}})))
    queue.send_due(media_store, clock, by_account)
    kept = media_store.conn.execute("SELECT id, state, pending_json FROM media_deliveries WHERE draft_id = 'd1'").fetchone()
    assert kept["state"] == "reconcile_required" and "v_pub_1" in kept["pending_json"]
    with pytest.raises(PermissionError):
        results.reconcile(media_store, kept["id"], {"answer": "missing"}, clock)

    client.replies.insert(0, ("/status/fetch/", HttpResponse(200, {"data": {"status": "FAILED"}, "error": {"code": "ok"}})))
    queue.send_due(media_store, clock, by_account)
    first = media_store.conn.execute("SELECT state, pending_json FROM media_deliveries WHERE draft_id = 'd1'").fetchone()
    assert tuple(first) == ("blocked", None)
    clock.current += timedelta(days=2)
    queue.send_due(media_store, clock, by_account)

    assert sum("/video/init/" in url for _, url, _, _ in client.requests) == 2  # the second post went out


@pytest.mark.parametrize(("seconds", "longest"), [
    pytest.param(0, 60, marks=pytest.mark.variant("A clip with no recorded duration must never reach TikTok video init.")),
    pytest.param(float("nan"), 60, marks=pytest.mark.variant(
        "A NaN clip duration must be rejected even though it does not compare greater than the creator limit.")),
    pytest.param(1, True, marks=pytest.mark.variant("a boolean creator limit is not a duration")),
])
def test_tiktok_refuses_a_clip_or_limit_that_cannot_be_verified(seconds, longest):
    creator = ("/creator_info/query/", HttpResponse(200, {
        "data": {"privacy_level_options": ["SELF_ONLY"], "max_video_post_duration_sec": longest}, "error": {"code": "ok"}}))
    client = FakeTransport(creator, INIT)
    adapter = adapters(client, dry_run=False)[Platform.TIKTOK]
    account, draft = draft_for(adapter, media=(Media(MediaKind.VIDEO, CLIP.url, 1080, 1920, seconds),))

    assert adapter.send(account, draft, FakeClock()).problems == ("blocked",)
    assert not any("/init/" in url for _, url, _, _ in client.requests)


def test_unexpected_failure_after_a_reel_publish_is_never_replayed(media_store):  # noqa: F811
    publishes = []

    class Escaping(InstagramAdapter):
        def _publish_container(self, account, container):
            publishes.append(container)  # the media_publish write went out...
            raise RuntimeError("transport blew up afterwards")  # ...and then something unexpected escaped

    client = FakeTransport(("/17841/media", HttpResponse(200, {"id": "ctr"})),
                           ("/ctr?fields=status_code", HttpResponse(200, {"status_code": "FINISHED"})))
    adapter = Escaping(client, dry_run=False, ig_user_id="17841")
    clock, by_account = live_delivery(media_store, Platform.INSTAGRAM, adapter, media=(CLIP,))

    states = run_passes(media_store, clock, by_account, 4)

    assert states == ["pending", "reconcile_required", "reconcile_required", "reconcile_required"]
    assert publishes == ["ctr"]  # exactly one publish, never repeated by a later pass


@pytest.mark.variant("a stop, not an exception, after the publish write: the next start must not publish again")
def test_a_stop_during_a_reel_publish_is_never_replayed(media_store):  # noqa: F811
    publishes = []

    class Stopped(InstagramAdapter):
        def _publish_container(self, account, container):
            publishes.append(container)  # the media_publish write went out...
            raise SystemExit  # ...and brindle stopped before the receipt was saved

    client = FakeTransport(("/17841/media", HttpResponse(200, {"id": "ctr"})),
                           ("/ctr?fields=status_code", HttpResponse(200, {"status_code": "FINISHED"})))
    adapter = Stopped(client, dry_run=False, ig_user_id="17841")
    clock, by_account = live_delivery(media_store, Platform.INSTAGRAM, adapter, media=(CLIP,))
    assert run_passes(media_store, clock, by_account, 1) == ["pending"]
    with pytest.raises(SystemExit):
        run_passes(media_store, clock, by_account, 1)

    queue.recover_interrupted(media_store)  # the next start

    assert run_passes(media_store, clock, by_account, 2) == ["reconcile_required", "reconcile_required"]
    assert publishes == ["ctr"]
