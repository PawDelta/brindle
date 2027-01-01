import base64
import json
from contextlib import nullcontext
from datetime import datetime, timedelta
from hashlib import sha256
from io import BytesIO
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest

from brindle.media import batch, calendar, files, hosted, onboarding, queue, results, review
from brindle.media.agent import run_once
from brindle.media.types import MediaKind, Platform, Receipt
from brindle.service.errors import ServiceError
from media.media_fixtures import Clock, Writer, add_account, add_delivery, add_story, media_store


class PostingServer:
    def __init__(self):
        self.uploads = []
        self.items = {}
        self.item_receipts = {}
        self.receipts = []
        self.queries = []
        self.pages = {}
        self.drop_reply = False
        self.refusal = None
        self.second_withdrawal_started = False
        self.withdrawn = []
        self.disconnected = []
        self.account_missing = False
        self.resolutions = []

    def request(self, method, path, body):
        uri = urlsplit(path)
        if uri.path.startswith("/orgs/team/media/posting/items/") and method == "PUT":
            item_id = uri.path.rsplit("/", 1)[1]
            self.uploads.append(item_id)
            if self.refusal is not None:
                return self.refusal, {}
            if item_id in self.items:
                if self.items[item_id] != body:
                    return 409, {}
                return 200, {"created": False, "receipt": self.item_receipts[item_id]}
            if sha256(body["text"].encode()).hexdigest() != body["text_sha256"]:
                return 422, {}
            self.items[item_id] = dict(body)
            self.item_receipts[item_id] = {
                "item_id": item_id, "draft_id": body["draft_id"], "revision": body["revision"],
                "state": "queued", "remote_id": None, "permalink": None, "sent_at": None,
                "problem": None, "changed": f"{body['due_at'] * 1000 - 1}#{item_id}",
            }
            if self.drop_reply:
                raise ConnectionResetError
            return 201, {"created": True, "receipt": self.item_receipts[item_id]}
        if uri.path == "/orgs/team/media/posting/receipts" and method == "GET":
            query = parse_qs(uri.query, keep_blank_values=True)
            self.queries.append(query)
            if "page" in query:
                return 200, self.pages[query["page"][0]]
            return 200, self.pages.get("first", {"receipts": self.receipts, "next_cursor": None})
        if method == "DELETE" and uri.path.startswith("/orgs/team/media/posting/items/"):
            item_id = uri.path.rsplit("/", 1)[1]
            self.withdrawn.append(item_id)
            receipt = self.item_receipts.get(item_id)
            if receipt is None:
                return 404, {"error": "not_found"}
            if self.second_withdrawal_started and len(self.withdrawn) == 2:
                return 409, {"receipt": self._close(item_id, "sending")}
            if receipt["state"] != "queued":
                return 409, {"receipt": receipt}
            return 200, {"receipt": self._close(item_id)}
        if method == "DELETE" and uri.path.startswith("/orgs/team/media/posting/accounts/"):
            if self.account_missing:
                return 404, {"error": "not_found"}
            self.disconnected.append(uri.path.rsplit("/", 1)[1])
            return 200, {}
        if method == "POST" and uri.path.endswith("/resolve"):
            item_id = uri.path.split("/")[-2]
            self.resolutions.append((item_id, body["outcome"]))
            if body["outcome"] == "not_posted":
                return 200, {"receipt": self._close(item_id)}
            receipt = self._close(item_id, "sent")
            receipt.update(permalink=body["permalink"], sent_at=Clock().now().timestamp())
            return 200, {"receipt": receipt}
        raise AssertionError((method, path))

    def _close(self, item_id, state="cancelled"):
        receipt = self.item_receipts[item_id]
        tick = int(receipt["changed"].split("#")[0]) + 1
        receipt = {**receipt, "state": state, "changed": f"{tick}#{item_id}"}
        self.item_receipts[item_id] = receipt
        return receipt

    def post_receipt(self, state, sent_at, item_id=None, *, problem=None):
        if item_id is None:
            [item_id] = self.items
        body = self.items[item_id]
        receipt = {
            "item_id": item_id, "draft_id": body["draft_id"], "revision": body["revision"],
            "state": state, "remote_id": "remote-post" if state == "sent" else None,
            "permalink": "https://example.com/remote-post" if state == "sent" else None,
            "sent_at": int(sent_at.timestamp()) if state == "sent" else None,
            "problem": "unclear" if state == "needs_checking" else problem,
            "changed": f"{int(sent_at.timestamp() * 1000)}#{item_id}",
        }
        self.item_receipts[item_id] = receipt
        self.receipts.append(receipt)


class LocalAdapter:
    def __init__(self):
        self.sent = []

    def send(self, account, draft, clock):
        self.sent.append(draft.text)
        return Receipt(draft.platform, draft.id, draft.revision, False, remote_id="local", sent_at=clock.now())

    def read_stats(self, post_ids):
        return []


@pytest.fixture
def posting(media_store, monkeypatch):
    server = PostingServer()
    monkeypatch.setattr(hosted, "_client", lambda: hosted.HostedClient("team", "scope", server.request))
    account = add_account(media_store, Platform.X)
    media_store.conn.execute("UPDATE media_accounts SET dry_run = 0 WHERE id = ?", (account.id,))
    media_store.write_setting("dry_run", "0")
    return media_store, server, account.id, Clock()


def _approve(store, account_id, clock, *, delay=0, upload=True):
    when = clock.now() + timedelta(hours=delay)
    calendar.save(store, None, {
        "date": when.date().isoformat(), "status": "scheduled", "text": "A release with café ☕",
        "slots": [{"accountId": account_id, "dueAt": when.isoformat()}],
    }, clock)
    if upload:
        hosted.flush(store, clock)
    return _delivery(store)


def _delivery(store):
    return store.conn.execute("SELECT * FROM media_deliveries").fetchone()


@pytest.mark.variant(
    "A delayed approval must transfer to the server once and stay out of local dispatch after its due time."
)
def test_approval_uploads_once_before_due_and_local_dispatch_leaves_it_alone(posting):
    store, server, account_id, clock = posting
    store.write_setting("hosted_posting", "1")
    row = _approve(store, account_id, clock, delay=1)
    assert row["state"] == "hosted"
    [item_id] = server.uploads
    body = server.items[item_id]
    assert item_id == row["id"]
    assert body["text"] == "A release with café ☕"
    assert body["text_sha256"] == sha256(body["text"].encode("utf-8")).hexdigest()
    assert body["approval_id"] == row["approval_id"]
    assert body["account_id"] == account_id
    assert body["due_at"] == int((clock.now() + timedelta(hours=1)).timestamp())

    adapter = LocalAdapter()
    after_due = SimpleNamespace(now=lambda: clock.now() + timedelta(hours=2))
    assert queue.send_due(store, after_due, {account_id: adapter}) == []
    # The user can turn the preference off while the server still owns this approval.
    store.write_setting("hosted_posting", "0")
    run_once(store, clock=after_due, writer=Writer(), connectors=[], adapters={account_id: adapter})
    assert not adapter.sent
    assert server.uploads == [item_id]


@pytest.mark.variant("The service publishes without rechecking, so handing it source-drafted copy would skip the rule.")
def test_a_calendar_source_draft_is_never_left_with_the_service(posting, monkeypatch):
    store, server, account_id, clock = posting
    store.write_setting("hosted_posting", "1")
    add_story(store, "release", "A release with café ☕")
    due = clock.now() + timedelta(hours=1)
    calendar.save(store, None, {
        "date": due.date().isoformat(), "status": "scheduled", "text": "A release with café ☕",
        "slots": [{"accountId": account_id, "dueAt": due.isoformat()}], "sourceItemIds": ["release"],
        "sourceRules": {"release": None},
    }, clock)
    hosted.flush(store, clock)
    # The rule tightens and the service cannot be reached to cancel anything until after the due time.
    store.conn.execute("UPDATE media_sources SET paused = 1")

    def unreachable(*_):
        raise ConnectionResetError

    monkeypatch.setattr(server, "request", unreachable)
    adapter = LocalAdapter()
    after_due = SimpleNamespace(now=lambda: due + timedelta(hours=1))
    run_once(store, clock=after_due, writer=Writer(), connectors=[], adapters={account_id: adapter})
    assert not server.uploads and not adapter.sent


def test_moving_a_held_post_to_another_account_keeps_its_sources_rule(posting):
    store, _, account_id, clock = posting
    other = "second"
    store.conn.execute("INSERT INTO media_accounts (id, platform, handle, created_at) VALUES (?, 'x', '@second', ?)",
                       (other, clock.now().isoformat()))
    add_story(store, "release", "A release with café ☕")
    calendar.save(store, None, {
        "date": clock.now().date().isoformat(), "status": "scheduled", "text": "A release with café ☕",
        "slots": [{"accountId": account_id, "dueAt": clock.now().isoformat()}], "sourceItemIds": ["release"],
        "sourceRules": {"release": None},
    }, clock)

    def decide(action, **body):
        draft = store.conn.execute("SELECT id, revision FROM media_drafts").fetchone()
        review.decide(store, draft["id"], {"action": action, "revision": draft["revision"], **body}, clock)

    # A rule that still allows these words is not the one they were drafted under.
    store.conn.execute("UPDATE media_sources SET rule_json = ?", (json.dumps({"text": "New", "mode": "quote_freely"}),))
    assert queue.due(store, SimpleNamespace(now=lambda: clock.now() + timedelta(hours=1))) == []
    decide("plan", accountId=other)
    with pytest.raises(batch.DraftConflict):
        decide("approve")


def test_a_post_held_before_its_time_keeps_that_time(posting):
    store, server, account_id, clock = posting
    store.write_setting("hosted_posting", "1")
    row = _approve(store, account_id, clock, delay=24, upload=False)
    store.conn.execute("UPDATE media_drafts SET source_item_ids_json = '[\"gone\"]'")
    hosted.flush(store, clock)
    assert not server.uploads and _delivery(store)["state"] == "cancelled"
    assert batch.draft_plan(store, row["draft_id"])["at"] == row["due_at"]


@pytest.mark.parametrize(("remote_state", "local_state"), [
    pytest.param("sent", "sent", marks=pytest.mark.variant(
        "A successful hosted receipt must persist the remote ID, permalink and send time and mark the draft sent.")),
    pytest.param("needs_checking", "reconcile_required",
                 marks=pytest.mark.variant("an unclear receipt must never allow another send")),
])
def test_wake_applies_hosted_receipt(posting, remote_state, local_state):
    store, server, account_id, clock = posting
    store.write_setting("hosted_posting", "1")
    row = _approve(store, account_id, clock)
    server.post_receipt(remote_state, clock.now())
    adapter = LocalAdapter()
    run_once(store, clock=clock, writer=Writer(), connectors=[], adapters={account_id: adapter})
    updated = _delivery(store)
    assert updated["state"] == local_state
    if remote_state == "sent":
        assert updated["remote_id"] == "remote-post"
        assert updated["permalink"] == "https://example.com/remote-post"
        assert datetime.fromisoformat(updated["sent_at"]) == clock.now()
        assert store.conn.execute("SELECT state FROM media_drafts WHERE id = ?", (row["draft_id"],)).fetchone()[0] == "sent"
    else:
        assert updated["remote_id"] is None and updated["sent_at"] is None
    assert server.queries == [{"after": [""]}]
    assert store.read_setting("hosted_receipts:scope") == server.receipts[-1]["changed"]
    assert not adapter.sent


@pytest.mark.parametrize("inbox", [
    pytest.param(False, marks=pytest.mark.variant(
        "A calendar approval with hosting unset must stay in the local queue and never contact the posting service.")),
    True,
])
def test_default_off_sends_locally_without_contacting_posting_service(posting, inbox):
    store, server, account_id, clock = posting
    if inbox:
        from brindle.media import drafts, types, voice

        text = "A release with café ☕"
        [draft] = drafts.write_drafts(
            store, items=[add_story(store, "release", text)],
            accounts=[types.Account(account_id, Platform.X, "@team", dry_run=False)],
            voice=voice.load(store), writer=Writer(), clock=clock,
        )
        changed = review.decide(store, draft.id, {
            "action": "plan", "revision": draft.revision, "at": (clock.now() + timedelta(days=7)).isoformat(),
        }, clock)
        batch.approve(store, draft.id, changed["revision"], clock)
    else:
        _approve(store, account_id, clock)
    adapter = LocalAdapter()
    run_once(store, clock=clock, writer=Writer(), connectors=[], adapters={account_id: adapter})
    assert adapter.sent == ["A release with café ☕"]
    assert not server.uploads and not server.queries


def test_lost_upload_response_can_settle_from_a_receipt_without_a_second_send(posting):
    store, server, account_id, clock = posting
    store.write_setting("hosted_posting", "1")
    server.drop_reply = True
    _approve(store, account_id, clock)
    assert _delivery(store)["state"] == "hosted_pending"
    adapter = LocalAdapter()
    assert queue.send_due(store, clock, {account_id: adapter}) == []
    server.post_receipt("sent", clock.now())
    run_once(store, clock=clock, writer=Writer(), connectors=[], adapters={account_id: adapter})
    assert _delivery(store)["state"] == "sent"
    assert len(server.uploads) == 1
    assert not adapter.sent


def test_receipt_pages_use_opaque_tokens_and_overlap_without_regressing(posting):
    store, server, account_id, clock = posting
    store.write_setting("hosted_posting", "1")
    _approve(store, account_id, clock)
    server.post_receipt("needs_checking", clock.now())
    first = server.receipts[-1]
    token = "opaque/+page="
    server.pages["first"] = {"receipts": [first], "next_cursor": token}
    server.pages[token] = {"receipts": [first], "next_cursor": None}
    hosted.flush(store, clock)
    assert _delivery(store)["state"] == "reconcile_required"
    assert server.queries == [{"after": [""]}, {"page": [token]}]

    server.post_receipt("sent", clock.now() + timedelta(seconds=1))
    latest = server.receipts[-1]
    server.pages["first"] = {"receipts": [{"state": "sent", "changed": "bad"}, latest, first], "next_cursor": None}
    hosted.flush(store, clock)
    assert server.queries[-1] == {"after": [first["changed"]]}
    assert _delivery(store)["state"] == "sent"
    assert store.read_setting("hosted_receipts:scope") == latest["changed"]


@pytest.mark.variant(
    "Turning hosting off must still reconcile receipts for deliveries previously transferred to the server."
)
def test_disabling_hosting_still_syncs_a_handed_off_post(posting):
    store, server, account_id, clock = posting
    store.write_setting("hosted_posting", "1")
    _approve(store, account_id, clock)
    server.post_receipt("sent", clock.now())
    store.write_setting("hosted_posting", "0")
    hosted.flush(store, clock)
    assert _delivery(store)["state"] == "sent"
    assert len(server.uploads) == 1


@pytest.mark.variant(
    "An approval whose upload has never been attempted must return to local dispatch when hosting is disabled."
)
def test_disabling_hosting_returns_unattempted_approval_to_local_queue(posting):
    store, server, account_id, clock = posting
    store.write_setting("hosted_posting", "1")
    row = _approve(store, account_id, clock, upload=False)
    assert row["state"] == "hosted_pending"
    assert not server.uploads
    store.write_setting("hosted_posting", "0")
    adapter = LocalAdapter()
    run_once(store, clock=clock, writer=Writer(), connectors=[], adapters={account_id: adapter})
    assert adapter.sent == ["A release with café ☕"]
    assert not server.uploads


@pytest.mark.variant(
    "A first-attempt permanent upload refusal must surface in the inbox without locking the calendar post."
)
def test_definitive_upload_refusal_is_visible_and_composition_can_be_edited(posting):
    from brindle.service.inbox import _media_items

    store, server, account_id, clock = posting
    store.write_setting("hosted_posting", "1")
    server.refusal = 422
    row = _approve(store, account_id, clock, delay=48)
    assert row["state"] == "blocked"
    assert row["hosted_scope"] is None
    assert row["id"] in queue.deliveries_needing_attention(store, clock.now())
    assert any(item.request_id == row["id"] for item in _media_items(set()))
    hosted.flush(store, clock)
    assert len(server.uploads) == 1
    post_id = store.conn.execute("SELECT id FROM media_calendar_posts").fetchone()[0]
    assert calendar.delete(store, post_id, 1)["removed"] == post_id


@pytest.mark.variant(
    "A server rate limit must leave the approval pending and preserve its delivery ID on the next submission."
)
def test_transient_refusal_keeps_the_approval_pending_until_it_is_accepted(posting):
    store, server, account_id, clock = posting
    store.write_setting("hosted_posting", "1")
    server.refusal = 429
    row = _approve(store, account_id, clock)
    assert row["state"] == "hosted_pending"
    server.refusal = None
    hosted.flush(store, clock)
    assert _delivery(store)["state"] == "hosted"
    assert server.uploads == [row["id"], row["id"]]


def test_calendar_can_remove_an_attempt_the_server_never_accepted(posting):
    store, server, account_id, clock = posting
    store.write_setting("hosted_posting", "1")
    server.refusal = 429
    row = _approve(store, account_id, clock)
    post_id = store.conn.execute("SELECT id FROM media_calendar_posts").fetchone()[0]
    store.write_setting("hosted_posting", "0")
    assert calendar.delete(store, post_id, 1, clock)["removed"] == post_id
    assert server.withdrawn == [row["id"]]
    assert _delivery(store)["state"] == "cancelled"


@pytest.mark.variant(
    "A permanent refusal after a lost reply must retain server ownership so a later send receipt still reconciles."
)
def test_definitive_refusal_after_lost_reply_keeps_receipt_ownership(posting):
    store, server, account_id, clock = posting
    store.write_setting("hosted_posting", "1")
    server.drop_reply = True
    _approve(store, account_id, clock)
    server.refusal = 403
    hosted.flush(store, clock)
    assert _delivery(store)["state"] == "blocked"
    assert _delivery(store)["hosted_scope"] == "scope"
    server.post_receipt("sent", clock.now())
    hosted.flush(store, clock)
    assert _delivery(store)["state"] == "sent"


def test_account_can_pause_while_media_is_being_staged(posting, monkeypatch):
    store, server, _, clock = posting
    account = add_account(store, Platform.INSTAGRAM)
    store.conn.execute("UPDATE media_accounts SET dry_run = 0 WHERE id = ?", (account.id,))
    store.write_setting("hosted_posting", "1")
    composition = {
        "date": clock.now().date().isoformat(), "status": "scheduled", "text": "A photo",
        "media": [{"kind": "image", "url": "https://example.com/picture.png", "width": 1080, "height": 1080}],
        "slots": [{"accountId": account.id, "dueAt": clock.now().isoformat()}],
    }
    ref = {"key": "org/team/picture", "sha256": "0" * 64, "kind": "image", "alt": ""}
    monkeypatch.setattr(hosted.HostedClient, "media_ref", lambda client, media: ref)
    calendar.save(store, None, composition, clock)
    hosted.flush(store, clock)
    [accepted] = server.uploads
    calendar.save(store, None, {**composition, "text": "Another photo"}, clock)

    def stage(client, media):
        # Withdraw a different, already accepted post on the same account while staging.
        onboarding.set_pause(store, account.id, {"paused": True}, clock)
        return ref

    monkeypatch.setattr(hosted.HostedClient, "media_ref", stage)
    hosted.flush(store, clock)
    assert store.conn.execute("SELECT paused FROM media_accounts WHERE id = ?", (account.id,)).fetchone()[0]
    assert server.uploads == [accepted]
    assert server.withdrawn == [accepted]


@pytest.mark.parametrize(("kind", "url"), [
    ("image", "https://localhost/picture.png"),
    ("video", "https://example.com/unmeasured.mp4"),
    ("image", "https://example.com/redirect.png"),
])
def test_bad_media_blocks_without_asking_the_posting_service_to_send(posting, monkeypatch, kind, url):
    store, server, _, clock = posting
    account = add_account(store, Platform.INSTAGRAM)
    store.conn.execute("UPDATE media_accounts SET dry_run = 0 WHERE id = ?", (account.id,))
    store.write_setting("hosted_posting", "1")
    calendar.save(store, None, {
        "date": clock.now().date().isoformat(), "status": "scheduled", "text": "A photo",
        "media": [{"kind": kind, "url": url, "width": 1080, "height": 1080}],
        "slots": [{"accountId": account.id, "dueAt": clock.now().isoformat()}],
    }, clock)
    def media_response(_url):
        if not url.endswith("/redirect.png"):
            raise AssertionError("Invalid media must be rejected before download")
        redirect = SimpleNamespace(status=302, getheader=lambda _name: None)
        return nullcontext(SimpleNamespace(request=lambda *_: None, getresponse=lambda: nullcontext(redirect)))

    monkeypatch.setattr(hosted, "_public_connection", media_response)
    hosted.flush(store, clock)
    assert _delivery(store)["state"] == "blocked"
    assert not server.uploads


@pytest.mark.variant(
    "Editing a hosted calendar post must withdraw the old approved delivery before replacing its composition."
)
def test_calendar_edit_cancels_the_old_hosted_post(posting):
    store, server, account_id, clock = posting
    store.write_setting("hosted_posting", "1")
    row = _approve(store, account_id, clock)
    post_id = store.conn.execute("SELECT id FROM media_calendar_posts").fetchone()[0]
    changed = calendar.save(store, post_id, {
        "revision": 1, "date": clock.now().date().isoformat(), "status": "draft", "text": "New text",
        "slots": [{"accountId": account_id}],
    }, clock)
    assert changed["text"] == "New text"
    assert server.withdrawn == [row["id"]]
    assert _delivery(store)["state"] == "cancelled"


@pytest.mark.variant(
    "A refused withdrawal must preserve the calendar revision and delivery when the server is already sending."
)
def test_calendar_keeps_the_composition_when_the_server_has_started_sending(posting):
    store, server, account_id, clock = posting
    store.write_setting("hosted_posting", "1")
    row = _approve(store, account_id, clock)
    server.post_receipt("sending", clock.now())
    post_id = store.conn.execute("SELECT id FROM media_calendar_posts").fetchone()[0]
    with pytest.raises(ServiceError) as conflict:
        calendar.delete(store, post_id, 1, clock)
    assert conflict.value.http_status == 409
    assert server.withdrawn == [row["id"]]
    assert _delivery(store)["state"] == "hosted"
    assert store.conn.execute("SELECT revision FROM media_calendar_posts WHERE id = ?", (post_id,)).fetchone()[0] == 1


def test_calendar_preserves_confirmed_withdrawal_when_another_slot_has_started(posting):
    store, server, account_id, clock = posting
    other = "second"
    store.conn.execute(
        "INSERT INTO media_accounts (id, platform, handle, dry_run, created_at) VALUES (?, 'x', '@second', 0, ?)",
        (other, clock.now().isoformat()),
    )
    store.write_setting("hosted_posting", "1")
    post = calendar.save(store, None, {
        "date": clock.now().date().isoformat(), "status": "scheduled", "text": "Two accounts",
        "slots": [{"accountId": account_id, "dueAt": clock.now().isoformat()},
                  {"accountId": other, "dueAt": clock.now().isoformat()}],
    }, clock)
    hosted.flush(store, clock)
    rows = {row["id"]: row for row in store.conn.execute("SELECT * FROM media_deliveries")}
    server.second_withdrawal_started = True
    with pytest.raises(ServiceError):
        calendar.delete(store, post["id"], post["revision"], clock)
    cancelled, sending = server.withdrawn
    assert store.conn.execute("SELECT state FROM media_deliveries WHERE id = ?", (cancelled,)).fetchone()[0] == "cancelled"
    draft = queue._draft(store.conn, rows[cancelled]["draft_id"])
    assert (draft.state.value, draft.revision, draft.text) == ("awaiting_approval", 2, "Two accounts")
    assert queue._draft(store.conn, rows[sending]["draft_id"]).state.value == "scheduled"
    assert store.conn.execute("SELECT revision FROM media_calendar_posts WHERE id = ?", (post["id"],)).fetchone()[0] == 1


@pytest.mark.parametrize("disconnect", [
    False,
    pytest.param(True, marks=pytest.mark.variant("disconnect withdraws before revoking the account")),
])
def test_account_action_withdraws_its_hosted_post(posting, disconnect):
    store, server, account_id, clock = posting
    store.write_setting("hosted_posting", "1")
    row = _approve(store, account_id, clock, delay=7 * 24)
    if disconnect:
        add_delivery(store, Platform.X, "older-post", clock.now().isoformat(), account_id=account_id)
        store.conn.execute("UPDATE media_deliveries SET hosted_scope = 'old-sign-in' WHERE id = 'older-post'")
        onboarding.disconnect(store, account_id, clock)
        assert server.disconnected == [account_id]
    else:
        store.conn.execute("UPDATE media_drafts SET plan_json = ? WHERE id = ?", (
            json.dumps({"at": (clock.now() + timedelta(days=1)).isoformat()}), row["draft_id"],
        ))
        onboarding.set_pause(store, account_id, {"paused": True}, clock)
        onboarding.set_pause(store, account_id, {"paused": False}, clock)
        draft = queue._draft(store.conn, row["draft_id"])
        assert (draft.state.value, draft.revision, draft.text) == ("awaiting_approval", 2, row["text"])
        [story] = review.review_data(store, clock)["stories"]
        assert story["versions"][0]["plan"]["at"] == row["due_at"]
        changed = review.decide(store, draft.id, {
            "action": "plan", "revision": draft.revision, "at": row["due_at"],
        }, clock)
        [story] = review.review_data(store, clock)["stories"]
        assert story["versions"][0]["revision"] == changed["revision"]
        store.write_setting("hosted_posting", "0")
        batch.approve(store, draft.id, changed["revision"], clock)
        delivery = queue.schedule(store, draft.id, clock)
        assert delivery.due_at == datetime.fromisoformat(row["due_at"])
    assert server.withdrawn == [row["id"]]
    assert _delivery(store)["state"] == "cancelled"
    adapter = LocalAdapter()
    assert queue.send_due(store, clock, {account_id: adapter}) == []


def test_missing_remote_account_under_another_sign_in_preserves_the_connection(posting, monkeypatch):
    store, server, account_id, clock = posting
    store.write_setting("hosted_posting", "1")
    _approve(store, account_id, clock)
    server.post_receipt("sent", clock.now())
    hosted.flush(store, clock)
    server.account_missing = True
    monkeypatch.setattr(hosted, "_client", lambda: hosted.HostedClient("team", "different-scope", server.request))
    with pytest.raises(ServiceError) as conflict:
        onboarding.disconnect(store, account_id, clock)
    assert conflict.value.http_status == 409
    assert store.conn.execute("SELECT disconnected FROM media_accounts WHERE id = ?", (account_id,)).fetchone()[0] == 0


@pytest.mark.parametrize(("answer", "outcome", "terminal"), [
    ("missing", "not_posted", "cancelled"), ("page", "posted", "sent"),
])
def test_hosted_results_answer_settles_the_server_item(posting, answer, outcome, terminal):
    store, server, account_id, clock = posting
    store.write_setting("hosted_posting", "1")
    row = _approve(store, account_id, clock)
    server.post_receipt("needs_checking", clock.now())
    hosted.flush(store, clock)
    if answer == "page":
        with pytest.raises(ValueError):
            results.reconcile(store, row["id"], {"answer": answer, "link": "http://example.com/post"}, clock)
        assert server.resolutions == []
    results.reconcile(store, row["id"], {"answer": answer, "link": "https://example.com/post"}, clock)
    assert server.resolutions == [(row["id"], outcome)]
    assert _delivery(store)["state"] == terminal
    assert queue.send_due(store, clock, {account_id: LocalAdapter()}) == []


@pytest.mark.variant(
    "A server cancellation caused by account disconnection must identify the affected delivery in the inbox."
)
def test_server_disconnect_cancellation_appears_in_inbox(posting):
    from brindle.service.inbox import _media_items

    store, server, account_id, clock = posting
    store.write_setting("hosted_posting", "1")
    row = _approve(store, account_id, clock)
    server.post_receipt("cancelled", clock.now(), problem="disconnected")
    hosted.flush(store, clock)
    assert _delivery(store)["state"] == "cancelled"
    [notice] = [item for item in _media_items(set()) if item.kind == "media_post_blocked"]
    assert notice.request_id == row["id"] and notice.detail == row["text"]


def test_inbox_approval_queues_without_uploading_and_can_be_withdrawn(posting):
    from brindle.daemon.routes_actions import _media_inbox_action
    from brindle.media import batch, drafts, types, voice

    store, server, account_id, clock = posting
    store.write_setting("hosted_posting", "1")
    story = add_story(store, "release", "Coldframe 2.14 is out.")
    [draft] = drafts.write_drafts(
        store, items=[story], accounts=[types.Account(account_id, Platform.X, "@team", dry_run=False)],
        voice=voice.load(store), writer=Writer(), clock=clock,
    )
    store.conn.execute(
        "INSERT INTO media_accounts (id, platform, handle, paused, disconnected, created_at) VALUES (?, ?, ?, 1, 1, ?)",
        ("disconnected", draft.platform.value, "@disconnected", clock.now().isoformat()),
    )
    assert [account["id"] for account in review.review_data(store, clock)["accounts"]] == [account_id]
    with pytest.raises(batch.DraftConflict):
        review.decide(store, draft.id, {"action": "plan", "revision": draft.revision, "accountId": "disconnected"}, clock)
    inbox_batch = batch.build_daily_batch(store, clock)
    _media_inbox_action(inbox_batch.id, "media-approve", {"draft_id": draft.id, "revision": draft.revision})
    assert _delivery(store)["state"] == "hosted_pending"
    assert not server.uploads
    hosted.flush(store, clock)
    row = _delivery(store)
    assert row["state"] == "hosted"
    review.decide(store, draft.id, {"action": "unapprove", "revision": draft.revision}, clock)
    assert server.withdrawn == [row["id"]]
    assert _delivery(store)["state"] == "cancelled"
    assert drafts.list_drafts(store)[0].state is types.DraftState.AWAITING_APPROVAL


@pytest.mark.variant("a replayed PUT can report a send after its original acknowledgement was lost")
def test_replayed_upload_applies_current_server_receipt(posting):
    store, server, account_id, clock = posting
    store.write_setting("hosted_posting", "1")
    server.drop_reply = True
    _approve(store, account_id, clock)
    server.post_receipt("sent", clock.now())
    server.receipts.clear()
    hosted.flush(store, clock)
    assert _delivery(store)["remote_id"] == "remote-post"
    assert _delivery(store)["state"] == "sent"
    assert len(server.items) == 1


def test_connect_finish_sends_the_persons_iana_timezone():
    def connect(method, path, body):
        if method == "POST" and path == "/orgs/team/media/posting/connect/finish" and body == {
            "state": "server-state", "code": "network-code", "timezone": "America/New_York",
        }:
            return 200, {"account_id": "remote-account"}
        return 422, {}

    client = hosted.HostedClient("team", "scope", connect)
    account = client.finish_connect(state="server-state", code="network-code", timezone="America/New_York")
    assert account["account_id"] == "remote-account"


@pytest.mark.parametrize(("kind", "content_type", "seconds", "added"), [
    pytest.param(MediaKind.IMAGE, "image/png", 0.0, False, marks=pytest.mark.variant(
        "A remote image must retain its exact uploaded bytes and alt text with no video-duration field.")),
    (MediaKind.VIDEO, "video/mp4", 12.5, False),
    pytest.param(MediaKind.IMAGE, "image/png", 0.0, True, marks=pytest.mark.variant("bytes read from a kept file")),
])
def test_media_reference_points_to_the_exact_bytes_uploaded(posting, monkeypatch, kind, content_type, seconds, added):
    store, server, _, clock = posting
    content = b"\x89PNG\r\n\x1a\nattachment contents" if added else b"attachment contents"
    digest = sha256(content)
    key = f"org/team/{digest.hexdigest()}"
    source = "https://media.example.com/attachment"
    if added:
        upload = files.Upload()
        upload.write(content)
        source = upload.keep()
    dest = "https://objects.example.com/staged?presigned"
    objects = {}

    class Response(BytesIO):
        status = 200

        def getheader(self, name):
            return content_type if name == "Content-Type" else None

    class Connection:
        def __init__(self, url):
            self.url = url

        def request(self, method, path, file=None, headers=None):
            if self.url == dest and method == "PUT" and path == "/staged?presigned":
                data = file.read()
                if headers["x-amz-checksum-sha256"] == base64.b64encode(sha256(data).digest()).decode():
                    objects[key] = data
            elif self.url != source or method != "GET" or path != "/attachment":
                raise AssertionError((method, path))

        def getresponse(self):
            return Response(content if self.url == source else b"")

    def request(method, path, body):
        if method == "POST" and path == "/orgs/team/media/posting/media-uploads":
            if body != {"sha256": digest.hexdigest(), "size": len(content), "content_type": content_type}:
                return 422, {}
            return 200, {"upload_url": dest, "key": key}
        return server.request(method, path, body)

    monkeypatch.setattr(hosted, "_public_connection", lambda url: nullcontext(Connection(url.geturl())))
    monkeypatch.setattr(hosted, "_client", lambda: hosted.HostedClient("team", "scope", request))
    account = add_account(store, Platform.TIKTOK if kind is MediaKind.VIDEO else Platform.INSTAGRAM)
    store.conn.execute("UPDATE media_accounts SET dry_run = 0 WHERE id = ?", (account.id,))
    store.write_setting("hosted_posting", "1")
    calendar.save(store, None, {
        "date": clock.now().date().isoformat(), "status": "scheduled", "text": "A new post",
        "media": [{"kind": kind.value, "url": source, "width": 1080, "height": 1080, "seconds": seconds, "alt": "Cover"}],
        "slots": [{"accountId": account.id, "dueAt": clock.now().isoformat()}],
    }, clock)
    hosted.flush(store, clock)
    [item_id] = server.uploads
    [ref] = server.items[item_id]["media"]
    assert ref["key"] == key
    assert objects[ref["key"]] == content
    assert ref["sha256"] == digest.hexdigest() and ref["alt"] == "Cover"
    if kind is MediaKind.VIDEO:
        assert ref["duration_s"] == seconds
    else:
        assert "duration_s" not in ref
