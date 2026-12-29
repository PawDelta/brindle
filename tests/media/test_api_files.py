"""A picture or video added from this computer: kept by the engine, and sent to the network as bytes."""
from base64 import b64decode
from contextlib import closing

import pytest

from brindle.daemon import routes_media_support
from brindle.media import batch, drafts, files, queue, settings
from brindle.media.adapters import HttpResponse, local
from brindle.media.adapters.bluesky import BlueskyAdapter
from brindle.media.adapters.facebook import FacebookAdapter
from brindle.media.adapters.linkedin import LinkedInAdapter
from brindle.media.adapters.tiktok import TikTokAdapter
from brindle.media.adapters.x import XAdapter
from brindle.media.store import MediaStore
from brindle.media.types import Account, Draft, DraftKind, DraftState, Media, MediaKind, Platform

from media.media_fixtures import Clock, add_account, add_story

from .test_adapters_more import live_delivery, media_store, run_passes  # noqa: F401
from .test_api import api  # noqa: F401

PNG = b"\x89PNG\r\n\x1a\n" + b"a picture's bytes"
MP4 = b"\x00\x00\x00\x18ftypisom" + bytes(range(20))


def kept(data: bytes) -> str:
    upload = files.Upload()
    upload.write(data)
    return upload.keep()


def test_an_added_file_is_kept_by_what_its_bytes_are(api):
    api("PUT", "/v1/media/switch", json={"enabled": True})
    added = api("POST", "/v1/media/files", content=PNG).json()
    assert added["kind"] == "image" and added["url"].endswith(".png")
    assert api("GET", "/v1/media/files/" + added["url"].removeprefix(files.SCHEME)).content == PNG
    refused = api("POST", "/v1/media/files", content=b"<html>not a picture</html>")
    assert refused.status_code == 415
    # nothing of a refused file stays behind
    assert [p.name for p in files.path_of(added["url"]).parent.iterdir()] == [added["url"].removeprefix(files.SCHEME)]


def test_instagram_takes_an_added_picture_only_where_brindle_hosts_it(api, monkeypatch):
    monkeypatch.setattr(routes_media_support, "SystemClock", Clock)
    with closing(MediaStore()) as store:
        store.set_switch(True)
        instagram = add_account(store, Platform.INSTAGRAM)
    body = {"text": "New roast is in.", "status": "scheduled", "date": "2026-12-16",
            "media": [{"kind": "image", "url": kept(PNG), "width": 1080, "height": 1350}],
            "slots": [{"accountId": instagram.id, "dueAt": "2026-12-16T11:30:00+00:00"}]}

    assert api("POST", "/v1/media/calendar/drafts", json={**body, "status": "draft"}).status_code == 200
    refused = api("POST", "/v1/media/calendar/drafts", json=body)
    assert refused.status_code == 400 and files.NEEDS_HOSTING in refused.json()["error"]["message"]

    with closing(MediaStore()) as store:
        store.write_setting("hosted_posting", "1")
    assert api("POST", "/v1/media/calendar/drafts", json=body).status_code == 200
    # copy drafted from a source is sent from this computer even so
    with closing(MediaStore()) as store:
        add_story(store, "release", "Exports now support CSV.")
        queued = store.conn.execute("SELECT COUNT(*) FROM media_deliveries").fetchone()[0]
    sourced = {**body, "text": "Exports now support CSV.", "sourceItemIds": ["release"], "sourceRules": {"release": None}}
    assert api("POST", "/v1/media/calendar/drafts", json=sourced).status_code == 400
    with closing(MediaStore()) as store:
        assert store.conn.execute("SELECT COUNT(*) FROM media_deliveries").fetchone()[0] == queued
    public = {**sourced, "media": [{**body["media"][0], "url": "https://acme.test/roast.png"}]}
    assert api("POST", "/v1/media/calendar/drafts", json=public).status_code == 200


@pytest.mark.variant("Bluesky's upload size limit must preserve editable drafts while blocking them from scheduling")
def test_bluesky_keeps_an_oversized_picture_in_a_draft_but_will_not_schedule_it(api):
    with closing(MediaStore()) as store:
        store.set_switch(True)
        account = add_account(store, Platform.BLUESKY)
        url = kept(PNG + bytes(2_000_000))
        body = {
            "text": "New roast is in.", "date": "2026-12-15",
            "media": [{"kind": "image", "url": url}], "slots": [{"accountId": account.id}],
        }
        refused = api("POST", "/v1/media/calendar/drafts", json={**body, "status": "scheduled"})
        assert refused.status_code == 400
        assert "2 MB" in refused.json()["error"]["message"]
        assert store.conn.execute("SELECT id FROM media_calendar_posts").fetchall() == []
        saved = api("POST", "/v1/media/calendar/drafts", json={**body, "status": "draft"})
        assert saved.status_code == 200
        assert saved.json()["media"][0]["url"] == url
        [post] = store.conn.execute("SELECT id FROM media_calendar_posts").fetchall()
        assert post["id"] == saved.json()["id"]


def test_x_refuses_overlong_alt_text_when_saving_a_draft(api):
    with closing(MediaStore()) as store:
        store.set_switch(True)
        account = add_account(store, Platform.X)
    body = {
        "text": "New roast is in.", "status": "draft", "date": "2026-12-15",
        "media": [{"kind": "image", "url": "https://example.com/roast.png", "alt": "a" * 1001}],
        "slots": [{"accountId": account.id}],
    }
    saved = api("POST", "/v1/media/calendar/drafts", json=body)
    assert saved.status_code == 400
    assert "1,000" in saved.json()["error"]["message"]
    body["media"][0]["alt"] = "a" * 1000
    assert api("POST", "/v1/media/calendar/drafts", json=body).status_code == 200


def test_change_refuses_an_oversized_bluesky_picture_without_changing_the_draft(api):
    with closing(MediaStore()) as store:
        store.set_switch(True)
        account = add_account(store, Platform.BLUESKY)
        store.conn.execute(
            """INSERT INTO media_drafts (id, account_id, platform, kind, text, content_hash, stakes,
                                         state, created_at, updated_at)
               VALUES ('d1', ?, 'bluesky', 'post', 'New roast is in.', 'h', 'low',
                       'awaiting_approval', '2026-12-15', '2026-12-15')""",
            (account.id,),
        )
        saved = api("POST", "/v1/media/review/drafts/d1/decision", json={
            "action": "plan", "revision": 1,
            "media": [{"kind": "image", "url": kept(PNG + bytes(2_000_000))}],
        })
        assert saved.status_code == 409
        assert "2 MB" in saved.json()["error"]["message"]
        row = store.conn.execute("SELECT revision, media_json FROM media_drafts WHERE id = 'd1'").fetchone()
        assert row["revision"] == 1 and not drafts.media_from_json(row["media_json"])


def test_batch_approval_blocks_linkedin_draft_with_a_mov_file(media_store):
    account = add_account(media_store, Platform.LINKEDIN)
    movie = kept(MP4[:8] + b"qt  " + MP4[12:])
    copy = "New roast is in."
    stamp = Clock().now().isoformat()
    digest = drafts.content_hash(copy)
    media_store.conn.execute(
        """INSERT INTO media_drafts (id, account_id, platform, kind, text, content_hash, person_hash, stakes,
                                     state, created_at, updated_at, media_json)
           VALUES ('d1', ?, 'linkedin', 'post', ?, ?, ?, 'low', 'awaiting_approval', ?, ?, ?)""",
        (account.id, copy, digest, digest, stamp, stamp, drafts._media_json((Media(MediaKind.VIDEO, movie),))),
    )
    with pytest.raises(batch.DraftConflict, match="MP4"):
        batch.approve(media_store, "d1", 1, Clock())
    assert media_store.conn.execute("SELECT state FROM media_drafts WHERE id='d1'").fetchone()[0] == "awaiting_approval"


@pytest.mark.parametrize("platform", [
    pytest.param(Platform.X, marks=pytest.mark.variant(
        "An X dry run must carry the local attachment URL and alt text from calendar scheduling into the adapter preview",
    )),
    pytest.param(Platform.BLUESKY, marks=pytest.mark.variant("Bluesky must independently allow attachments in its network rules")),
])
def test_added_picture_is_dispatched_in_a_dry_run(api, monkeypatch, platform):
    monkeypatch.setattr(routes_media_support, "SystemClock", Clock)
    with closing(MediaStore()) as store:
        store.set_switch(True)
        account = add_account(store, platform)
        url = kept(PNG)
        saved = api("POST", "/v1/media/calendar/drafts", json={
            "text": "New roast is in.", "status": "scheduled", "date": "2026-12-15",
            "media": [{"kind": "image", "url": url, "alt": "Coffee beans"}],
            "slots": [{"accountId": account.id, "dueAt": Clock().now().isoformat()}],
        })
        assert saved.status_code == 200, saved.text
        adapters = local.build_adapters([account])
        [receipt] = queue.send_due(store, Clock(), adapters)
        assert receipt.dry_run and receipt.sent_at and not receipt.problems
    [preview] = adapters[account.id].previews
    [picture] = preview.media
    assert (picture.url, picture.alt) == (url, "Coffee beans")


class Sent:
    """A fake transport that records the file sends."""

    def __init__(self):
        self.files, self.ranges, self.requests = [], [], []

    def request(self, method, url, *, account, json, headers):
        self.requests.append(json)
        if "creator_info" in url:
            return HttpResponse(200, {"data": {"privacy_level_options": ["SELF_ONLY"],
                                               "max_video_post_duration_sec": 60}})
        return HttpResponse(200, {"data": {"publish_id": "p1", "upload_url": "https://up.tiktokapis.com/u"}})

    def post_file(self, account, url, fields, source_url):
        self.files.append((url, fields, source_url))
        return HttpResponse(200, {"id": "photo1"})

    def put_range(self, account, url, source_url, first, last):
        self.ranges.append((first, last))
        return HttpResponse(201)


def send(adapter, media: Media):
    account = Account("acct", adapter.platform, "acct", dry_run=False)
    draft = Draft("d1", account.id, adapter.platform, DraftKind.POST, "New roast is in.",
                  state=DraftState.APPROVED, media=(media,))
    return adapter.send(account, draft, Clock())


class UploadService:
    def __init__(self, routes):
        self.routes = {route: iter(responses) for route, responses in routes.items()}
        self.received = {}

    def request(self, method, url, *, account, json, headers):
        return self.receive(url, json)

    def send_media(self, account, method, url, stream, size, content_type):
        return self.receive(url, stream.read(size))

    def receive(self, url, payload):
        self.received.setdefault(url, []).append(payload)
        return next(self.routes[url])


@pytest.mark.parametrize(("adapter", "upload"), [
    (XAdapter(dry_run=False), "https://api.x.com/2/media/upload"),
    pytest.param(BlueskyAdapter(dry_run=False, did="did:plc:acct"),
                 "https://bsky.social/xrpc/com.atproto.repo.uploadBlob",
                 marks=pytest.mark.variant("Bluesky's binary upload failure is safe to block")),
    pytest.param(LinkedInAdapter(dry_run=False, author="urn:li:person:acct", api_version="202611"),
                 "https://api.linkedin.com/rest/images?action=initializeUpload",
                 marks=pytest.mark.variant("LinkedIn's upload initialization failure is safe to block")),
])
def test_upload_failure_blocks_without_an_ambiguous_post(adapter, upload):
    client = UploadService({upload: [HttpResponse(500)]})
    adapter.client = client
    receipt = send(adapter, Media(MediaKind.IMAGE, kept(PNG)))
    assert receipt.problems == ("blocked",) and not receipt.pending
    assert list(client.received) == [upload]


def test_x_uploads_picture_bytes_and_attaches_the_returned_id():
    upload = "https://api.x.com/2/media/upload"
    metadata = "https://api.x.com/2/media/metadata"
    post = "https://api.x.com/2/tweets"
    client = UploadService({upload: [HttpResponse(200, {"data": {"id": "100"}})],
                            metadata: [HttpResponse(200)],
                            post: [HttpResponse(201, {"data": {"id": "200"}})]})
    receipt = send(XAdapter(client, dry_run=False), Media(MediaKind.IMAGE, kept(PNG), alt="Coffee beans"))
    assert receipt.remote_id == "200"
    assert b64decode(client.received[upload][0]["media"]) == PNG
    assert client.received[metadata] == [{"id": "100", "metadata": {"alt_text": {"text": "Coffee beans"}}}]
    assert client.received[post][0]["media"]["media_ids"] == ["100"]


def test_x_resumes_video_processing_before_creating_the_post(media_store, monkeypatch):
    monkeypatch.setattr("brindle.media.adapters.x._SEGMENT", 16)
    base = "https://api.x.com/2/media/upload"
    append = f"{base}/100/append"
    post = "https://api.x.com/2/tweets"
    client = UploadService({
        f"{base}/initialize": [HttpResponse(200, {"data": {"id": "100"}})],
        append: [HttpResponse(200), HttpResponse(200)],
        f"{base}/100/finalize": [HttpResponse(200, {"data": {"processing_info": {"state": "pending"}}})],
        f"{base}?media_id=100&command=STATUS": [
            HttpResponse(200, {"data": {"processing_info": {"state": "succeeded"}}}),
        ],
        post: [HttpResponse(201, {"data": {"id": "200"}})],
    })
    clock, adapters = live_delivery(media_store, Platform.X, XAdapter(client, dry_run=False),
                                    media=(Media(MediaKind.VIDEO, kept(MP4)),))
    assert run_passes(media_store, clock, adapters, 3) == ["pending", "sent", "sent"]
    segments = {part["segment_index"]: b64decode(part["media"]) for part in client.received[append]}
    assert segments == {0: MP4[:16], 1: MP4[16:]}
    assert [body["media"]["media_ids"] for body in client.received[post]] == [["100"]]


@pytest.mark.parametrize(("kind", "data", "embed"), [
    (MediaKind.IMAGE, PNG, "images"),
    pytest.param(MediaKind.VIDEO, MP4, "video",
                 marks=pytest.mark.variant("video uses a single video embed instead of an images array")),
])
def test_bluesky_embeds_the_blob_returned_for_uploaded_bytes(kind, data, embed):
    base = "https://bsky.social/xrpc"
    blob = {"$type": "blob", "ref": {"$link": "blob-cid"}, "size": len(data)}
    upload = f"{base}/com.atproto.repo.uploadBlob"
    create = f"{base}/com.atproto.repo.createRecord"
    uri = "at://did:plc:acct/app.bsky.feed.post/post1"
    client = UploadService({upload: [HttpResponse(200, {"blob": blob})],
                            create: [HttpResponse(200, {"uri": uri})]})
    receipt = send(BlueskyAdapter(client, dry_run=False, did="did:plc:acct"), Media(kind, kept(data), alt="Coffee beans"))
    assert receipt.remote_id == uri
    assert client.received[upload] == [data]
    attachment = {kind.value: blob, "alt": "Coffee beans"}
    content = {"images": [attachment]} if embed == "images" else attachment
    assert client.received[create][0]["record"]["embed"] == {"$type": f"app.bsky.embed.{embed}", **content}


def test_linkedin_finalizes_the_uploaded_video_parts_before_attaching_its_urn(media_store):
    base = "https://api.linkedin.com/rest"
    first = "https://www.linkedin.com/dms-uploads/first"
    second = "https://www.linkedin.com/dms-uploads/second"
    video = "urn:li:video:video1"
    finalize = f"{base}/videos?action=finalizeUpload"
    post = f"{base}/posts"
    client = UploadService({
        f"{base}/videos?action=initializeUpload": [HttpResponse(200, {"value": {
            "video": video, "uploadToken": "grant", "uploadInstructions": [
                {"uploadUrl": first, "firstByte": 0, "lastByte": 15},
                {"uploadUrl": second, "firstByte": 16, "lastByte": len(MP4) - 1},
            ],
        }})],
        first: [HttpResponse(200, headers={"ETag": '"first-id"'})],
        second: [HttpResponse(200, headers={"etag": "second-id"})],
        finalize: [HttpResponse(200)],
        f"{base}/videos/urn%3Ali%3Avideo%3Avideo1": [
            HttpResponse(200, {"status": "PROCESSING"}), HttpResponse(200, {"status": "AVAILABLE"}),
        ],
        post: [HttpResponse(201, headers={"x-restli-id": "urn:li:share:post1"})],
    })
    adapter = LinkedInAdapter(client, dry_run=False, author="urn:li:person:acct", api_version="202611")
    clock, adapters = live_delivery(media_store, Platform.LINKEDIN, adapter,
                                    media=(Media(MediaKind.VIDEO, kept(MP4)),))
    assert run_passes(media_store, clock, adapters, 3) == ["pending", "sent", "sent"]
    assert client.received[first] + client.received[second] == [MP4[:16], MP4[16:]]
    assert client.received[finalize][0]["finalizeUploadRequest"]["uploadedPartIds"] == ["first-id", "second-id"]
    assert [body["content"] for body in client.received[post]] == [{"media": {"id": video}}]


def test_linkedin_attaches_the_image_urn_after_sending_the_picture():
    base = "https://api.linkedin.com/rest"
    upload = "https://www.linkedin.com/dms-uploads/image"
    image = "urn:li:image:image1"
    post = f"{base}/posts"
    client = UploadService({
        f"{base}/images?action=initializeUpload": [HttpResponse(200, {"value": {"image": image, "uploadUrl": upload}})],
        upload: [HttpResponse(201)],
        post: [HttpResponse(201, headers={"x-restli-id": "urn:li:share:post1"})],
    })
    adapter = LinkedInAdapter(client, dry_run=False, author="urn:li:person:acct", api_version="202611")
    receipt = send(adapter, Media(MediaKind.IMAGE, kept(PNG), alt="Coffee beans"))
    assert receipt.remote_id == "urn:li:share:post1"
    assert client.received[upload] == [PNG]
    assert client.received[post][0]["content"] == {"media": {"id": image, "altText": "Coffee beans"}}


def test_facebook_gets_an_added_picture_as_bytes_not_as_an_address():
    client, url = Sent(), kept(PNG)
    receipt = send(FacebookAdapter(client, page_id="555", dry_run=False), Media(MediaKind.IMAGE, url))
    assert receipt.remote_id == "photo1"
    assert client.files == [("https://graph.facebook.com/v26.0/555/photos",
                             {"caption": "New roast is in.", "published": "true"}, url)]


def test_tiktok_uploads_an_added_video_in_parts_that_cover_it(monkeypatch):
    monkeypatch.setattr("brindle.media.adapters.tiktok._WHOLE", 10)
    monkeypatch.setattr("brindle.media.adapters.tiktok._CHUNK", 10)
    client = Sent()
    send(TikTokAdapter(client, dry_run=False), Media(MediaKind.VIDEO, kept(MP4), seconds=5))
    assert client.requests[-1]["source_info"] == {
        "source": "FILE_UPLOAD", "video_size": len(MP4), "chunk_size": 10, "total_chunk_count": 3}
    assert client.ranges == [(0, 9), (10, 19), (20, len(MP4) - 1)]


def test_the_multipart_body_is_as_long_as_it_says_and_holds_the_file(monkeypatch):
    sent = {"headers": {}, "body": b""}

    class Answer:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

        def read(self, _limit):
            return b'{"id": "photo1"}'

        def getheaders(self):
            return []

    class Connection:
        def __init__(self, *_, **__):
            pass

        def putrequest(self, *_):
            pass

        def putheader(self, name, value):
            sent["headers"][name] = value

        def endheaders(self):
            pass

        def send(self, piece):
            sent["body"] += piece

        def getresponse(self):
            return Answer()

        def close(self):
            pass

    monkeypatch.setattr(local.http.client, "HTTPSConnection", Connection)
    account = Account("acct", Platform.FACEBOOK, "acct", dry_run=False)
    with closing(MediaStore()) as store:
        settings.set_enabled(store, True)
        transport = local._Transport(store, account, "https://graph.facebook.com", "token")
        answer = transport.post_file(account, "https://graph.facebook.com/v26.0/555/photos",
                                     {"caption": "Roast"}, kept(PNG))
    assert answer.body == {"id": "photo1"}
    assert int(sent["headers"]["Content-Length"]) == len(sent["body"])
    assert PNG in sent["body"]
    with pytest.raises(ValueError):
        transport.post_file(account, "https://elsewhere.example.com/photos", {}, kept(PNG))
