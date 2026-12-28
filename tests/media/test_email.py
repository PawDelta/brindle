import json
import re
from contextlib import closing
from datetime import datetime, timedelta, timezone

import pytest

from brindle import keystore
from brindle.daemon import routes_media_email, routes_media_support
from brindle.media import batch, calendar, digest, drafts, entry, review, voice
from brindle.media.agent import RunResult
from brindle.media.batch import DraftConflict
from brindle.media.email import accounts, blocks, delivery, drafting
from brindle.media.email.model import get
from brindle.media.email.providers import REGISTRY
from brindle.media.email.providers.base import (
    AuthKind, Capabilities, Credentials, ProviderError, ProviderInfo, quarter_hour,
)
from brindle.media.email.providers.klaviyo import KlaviyoProvider
from brindle.media.email.providers.mailchimp import MailchimpProvider
from brindle.media.store import MediaStore
from brindle.media.types import DraftState, Platform
from brindle.service.errors import ServiceError

from .email_contract import CONTENT, Case, FakeTransport, ok, run_contract
from .media_fixtures import Clock, Writer, add_account, add_story, assert_media_ok, media_store
from .test_api import api

MC_KEY = "0123456789abcdef" * 2 + "-us21"     # made up; written so secret scanners don't take it for a key
KL_KEY = "pk_0123456789abcdef"
STORY = "Exports now support CSV. Headers are included."


def _tail(entry, pattern):
    return re.search(pattern, entry["url"])[1]


def mailchimp_routes(*, ready=True, world=None, made=None):
    """Mailchimp's documented calls, answered like the real tool. Each data centre is its own account with its own
    campaigns (ids repeat across them): ``world`` maps a data centre to each campaign's status there, ``made`` to how
    many campaigns it has made."""
    world = {} if world is None else world
    made = {} if made is None else made

    def states(entry):
        return world.setdefault(_tail(entry, r"https://([^.]+)\.api"), {})

    def create(entry):
        host = _tail(entry, r"https://([^.]+)\.api")
        made[host] = made.get(host, 0) + 1
        name = f"cmp{made[host]}"
        states(entry)[name] = "save"
        return ok({"id": name, "web_id": 1, "status": "save"})

    def mark(value):
        def reply(entry):
            states(entry)[_tail(entry, r"/campaigns/(cmp\d+)/")] = value
            return ok(status=204)
        return reply

    def status(entry):
        found = states(entry).get(_tail(entry, r"/campaigns/(cmp\d+)\?"))
        return ok({"status": found}) if found else ok({"title": "Resource Not Found"}, 404)

    def delete(entry):
        states(entry).pop(_tail(entry, r"/campaigns/(cmp\d+)$"))
        return ok(status=204)

    return [
        ("GET", r"/lists\?", ok({"lists": [{"id": "L1", "name": "Readers", "stats": {"member_count": 120},
                                            "campaign_defaults": {"from_name": "Acme", "from_email": "news@acme.test"}}]})),
        ("GET", r"/lists/L1/segments", ok({"segments": [{"id": 7, "name": "Customers", "member_count": 40}]})),
        ("POST", r"/campaigns$", create),
        ("PUT", r"/campaigns/cmp\d+/content", ok({})),
        ("GET", r"/send-checklist", ok({"is_ready": ready, "items": [] if ready else [
            {"type": "error", "heading": "Subject", "details": "Add a subject line."}]})),
        ("POST", r"/actions/schedule", mark("schedule")),
        ("POST", r"/actions/send", mark("sent")),
        ("GET", r"/campaigns/cmp\d+\?", status),
        ("DELETE", r"/campaigns/cmp\d+$", delete),
        ("GET", r"/reports/cmp\d+", ok({"emails_sent": 100, "opens": {"unique_opens": 40},
                                        "clicks": {"unique_clicks": 10}, "unsubscribed": 1,
                                        "bounces": {"hard_bounces": 2, "soft_bounces": 3}})),
    ]


def klaviyo_routes(*, states=None):
    states = {} if states is None else states
    made = []

    def create(entry):
        made.append(1)
        name = f"C{len(made)}"
        states[name] = "draft"
        return ok({"data": {"id": name, "relationships": {"campaign-messages": {"data": [{"id": "M" + name[1:]}]}}}}, 201)

    def schedule(entry):
        message = entry["json"]["data"]["relationships"]["campaign-message"]["data"]["id"]
        states["C" + message[1:]] = "scheduled"
        return ok({"data": {"id": message}}, 201)

    def send(entry):
        states[entry["json"]["data"]["id"]] = "sent"
        return ok({"data": {"attributes": {"status": "queued"}}}, 202)

    def status(entry):
        name = _tail(entry, r"/api/campaigns/(C\d+)\?")
        return ok({"data": {"id": name}, "included": [{"type": "campaign-message", "id": "M" + name[1:],
                                                       "attributes": {"definition": {"status": states[name]}}}]})

    def delete(entry):
        states.pop(_tail(entry, r"/api/campaigns/(C\d+)$"))
        return ok(status=204)

    return [
        ("GET", r"/api/lists", ok({"data": [{"id": "L1", "attributes": {"name": "Readers"}}]})),
        ("GET", r"/api/segments", ok({"data": [{"id": "S1", "attributes": {"name": "Buyers"}}]})),
        ("POST", r"/api/templates$", ok({"data": {"id": "T1"}}, 201)),
        ("POST", r"/api/campaigns$", create),
        ("GET", r"/api/campaigns/C\d+\?", status),
        ("DELETE", r"/api/campaigns/C\d+$", delete),
        ("POST", r"/campaign-message-assign-template", ok({"data": {"id": "M1"}})),
        ("POST", r"/campaign-message-schedule", schedule),
        ("POST", r"/campaign-send-jobs", send),
        ("GET", r"/api/metrics", ok({"data": [{"id": "MET", "attributes": {"name": "Placed Order"}}]})),
        ("POST", r"/campaign-values-reports", ok({"data": {"attributes": {"results": [{"statistics": {
            "recipients": 100, "delivered": 95, "opens_unique": 38, "clicks_unique": 9,
            "unsubscribe_uniques": 1, "bounced": 5}}]}}})),
    ]


def cases():
    return {
        "mailchimp": Case(MailchimpProvider, MC_KEY, mailchimp_routes(), "L1", ["L1"]),
        "klaviyo": Case(KlaviyoProvider, KL_KEY, klaviyo_routes(), "L1", ["L1", "S1"],
                        fail_with=lambda status, text: {"errors": [{"detail": text}]}),
    }


@pytest.mark.parametrize("name", [
    pytest.param("klaviyo", marks=pytest.mark.variant(
        "Klaviyo must honor the campaign contract while routing sends through campaign jobs and attaching a message template.")),
    pytest.param("mailchimp", marks=pytest.mark.variant(
        "Mailchimp must route credentials to their data center and upload both content formats before sending or scheduling.")),
])
def test_every_provider_passes_the_contract(name):
    transport = run_contract(cases()[name])
    if name == "mailchimp":
        assert_mailchimp_requests(transport)
    else:
        assert_klaviyo_requests(transport)


def assert_mailchimp_requests(transport):
    assert {r["url"].split("/3.0")[0] for r in transport.requests} == {"https://us21.api.mailchimp.com"}
    [scheduled] = transport.calls("POST", "/actions/schedule")
    assert scheduled["json"] == {"schedule_time": "2026-12-20T09:15:00+00:00"}
    [content] = transport.calls("PUT", "/content")[:1]
    assert content["json"]["html"] == "<p>Hello</p>" and content["json"]["plain_text"] == "Hello"
    created = transport.calls("POST", "/campaigns$")[0]["json"]
    assert created["recipients"] == {"list_id": "L1"} and created["settings"]["reply_to"] == "hello@acme.test"


def test_mailchimp_does_not_send_what_its_own_checklist_refuses():
    transport = FakeTransport(mailchimp_routes(ready=False))
    provider = MailchimpProvider(transport, Credentials(MC_KEY), dry_run=False)
    ref = provider.create_campaign(CONTENT, "L1")
    with pytest.raises(ProviderError) as refused:
        provider.send_now(ref)
    assert refused.value.code == "not_ready" and "subject line" in refused.value.message
    assert transport.calls("POST", "/actions/send") == []


def assert_klaviyo_requests(transport):
    assert transport.calls("POST", "/campaign-message-assign-template")[0]["json"]["data"]["relationships"][
        "template"]["data"]["id"] == "T1"
    campaign = transport.calls("POST", "/api/campaigns$")[0]
    assert campaign["json"]["data"]["attributes"]["audiences"][0]["included"] == ["L1"]
    assert campaign["headers"]["revision"] == "2026-10-15"
    report = transport.calls("POST", "/campaign-values-reports")[0]["json"]["data"]["attributes"]
    assert report["conversion_metric_id"] == "MET" and '"C1"' in report["filter"]


def test_quarter_hour_moves_forward_and_across_the_hour():
    assert quarter_hour(datetime(2026, 12, 20, 9, 46, 5, tzinfo=timezone.utc)) == datetime(
        2026, 12, 20, 10, 0, tzinfo=timezone.utc)
    assert quarter_hour(datetime(2026, 12, 20, 9, 45, tzinfo=timezone.utc)).minute == 45


def test_blocks_render_only_escaped_text_and_https_links():
    parsed = blocks.parse_blocks([
        {"type": "heading", "text": "<script>alert(1)</script> News"},
        {"type": "paragraph", "text": 'See https://acme.test/docs?a=1&b=2. "Quoted"'},
        {"type": "button", "label": "Read <more>", "url": "https://acme.test/post"},
    ])
    html = blocks.render_html("A <b>subject</b>", "Preview", parsed, footer_html="*|UNSUB|*")
    assert "<script>" not in html and "<b>subject" not in html and "&lt;script&gt;" in html
    assert 'href="https://acme.test/docs?a=1&amp;b=2"' in html and "Read &lt;more&gt;" in html
    assert html.count("*|UNSUB|*") == 1
    assert "Read <more>: https://acme.test/post" in blocks.render_text(parsed)
    for bad in ([{"type": "button", "label": "Go", "url": "javascript:alert(1)"}],
                [{"type": "image", "url": "http://insecure.test/a.png"}], [], [{"type": "html", "text": "x"}]):
        with pytest.raises(ValueError):
            blocks.parse_blocks(bad)


class Newsletter:
    failed = False

    def __init__(self, *, subject="What shipped", extra=None, link=None):
        self.extra, self.link, self.subject = extra, link, subject
        self.requests = []

    def write(self, request):
        self.requests.append(request)
        body = [blocks.Block("paragraph", text=item.text) for item in request.quotable]
        if self.extra:
            body.append(blocks.Block("paragraph", text=self.extra))
        if self.link:
            body.append(blocks.Block("button", label="Read it", url=self.link))
        return drafting.NewsletterOutput(self.subject, "Three things", tuple(body))


@pytest.fixture
def mailchimp(media_store, monkeypatch):
    """A connected Mailchimp account whose tool is a fake; yields (store, transport)."""
    world, made = {}, {}
    transport = FakeTransport(mailchimp_routes(world=world, made=made))
    transport.world, transport.made = world, made
    transport.states = world.setdefault("us21", {})      # each campaign's status in the fake tool, for MC_KEY's account
    monkeypatch.setattr(accounts, "transport_for", lambda cls: transport)
    voice.save(media_store, voice.Voice(audience="Readers", tone="Plain", banned_phrases=("game changer",)), Clock())
    accounts.connect(media_store, "mailchimp", MC_KEY, Clock())
    accounts.update(media_store, "mailchimp", {"audienceId": "L1", "audienceName": "Readers",
                                               "senderName": "Acme", "senderEmail": "news@acme.test"}, Clock())
    return media_store, transport


class After(Clock):
    """The fixed test clock, some minutes later."""

    def __init__(self, minutes):
        self.minutes = minutes

    def now(self):
        return super().now() + timedelta(minutes=self.minutes)


def make_draft(store, writer=None, **kwargs):
    add_story(store, "release", STORY)
    return drafting.draft_newsletter(store, account_id="mailchimp", voice=voice.load(store),
                                     writer=writer or Newsletter(**kwargs), clock=Clock())


def test_a_newsletter_is_drafted_from_quotable_sources_and_checked(mailchimp):
    store, _ = mailchimp
    draft = make_draft(store)
    assert draft.state is DraftState.AWAITING_APPROVAL and draft.reasons == ()
    assert [b.text for b in draft.blocks] == [STORY]
    # the same stories are never drafted into a second email, and asking again returns the one that exists
    assert drafting.draft_newsletter(store, account_id="mailchimp", voice=voice.load(store),
                                     writer=Newsletter(), clock=Clock()) is None
    assert len(drafting.draft_newsletter(store, account_id="mailchimp", voice=voice.load(store), writer=Newsletter(),
                                         clock=Clock(), item_ids=("release",)).blocks) == 1


@pytest.mark.parametrize("kwargs, why", [
    pytest.param({"extra": "Our new export is the fastest on earth."}, "a claim no source makes",
                 marks=pytest.mark.variant("An unsupported claim in otherwise sourced newsletter copy must hold the draft and block approval.")),
    ({"link": "https://elsewhere.test/page"}, "a button leading outside the sources"),
    ({"extra": "This is a game changer."}, "a banned phrase"),
    pytest.param({"subject": "A game changer for exports"}, "a banned phrase in the subject",
                 marks=pytest.mark.variant("Banned phrases must block approval when they appear only in the subject.")),
])
def test_a_newsletter_that_fails_its_checks_is_held_with_the_reason(mailchimp, kwargs, why):
    draft = make_draft(mailchimp[0], **kwargs)
    assert draft.state is DraftState.EMBARGOED and draft.reasons, why
    with pytest.raises(DraftConflict):
        delivery.decide(mailchimp[0], draft.id, {"action": "approve", "revision": draft.revision}, Clock())
    assert mailchimp[1].calls("POST", "/campaigns$") == []


def test_connecting_checks_the_key_and_keeps_it_only_in_the_keystore(media_store, monkeypatch):
    transport = FakeTransport(mailchimp_routes())
    monkeypatch.setattr(accounts, "transport_for", lambda cls: transport)
    refused = FakeTransport([("GET", ".", ok({"detail": "bad key"}, 401))])
    monkeypatch.setattr(accounts, "transport_for", lambda cls: refused)
    with pytest.raises(Exception) as bad:
        accounts.connect(media_store, "mailchimp", MC_KEY, Clock())
    assert bad.value.http_status == 401 and MC_KEY not in bad.value.message
    assert keystore.default_store("brindle-media-email-mailchimp", "mailchimp").load() in (None, {})

    monkeypatch.setattr(accounts, "transport_for", lambda cls: transport)
    view = accounts.connect(media_store, "mailchimp", MC_KEY, Clock())
    assert view["state"] == "connected" and not view["live"] and view["audienceId"] == "L1"
    assert keystore.default_store("brindle-media-email-mailchimp", "mailchimp").load() == {"value": MC_KEY}
    assert MC_KEY not in json.dumps([dict(r) for r in media_store.conn.execute("SELECT * FROM media_email_accounts")])
    assert accounts.audiences(media_store, "mailchimp")["audiences"][0]["segments"] == [
        {"id": "7", "name": "Customers", "size": 40}]
    accounts.disconnect(media_store, "mailchimp")
    assert keystore.default_store("brindle-media-email-mailchimp", "mailchimp").load() in (None, {})
    assert accounts.list_accounts(media_store)["accounts"][0]["state"] == "not-connected"

    accounts.connect(media_store, "mailchimp", MC_KEY, Clock())
    accounts.update(media_store, "mailchimp", {
        "audienceId": "L1", "audienceName": "Old readers", "senderName": "Old sender",
        "senderEmail": "old@acme.test", "replyTo": "old-replies@acme.test", "live": True,
    }, Clock())
    at = "2026-12-20T09:00:00+00:00"
    plan = json.dumps({"at": at, "binding": "old-account"})
    rows = [
        ("review", "awaiting_approval", None), ("held", "embargoed", None),
        ("approved", "approved", None), ("queued", "scheduled", "queued"),
        ("previewed", "scheduled", "previewed"), ("scheduled", "scheduled", "scheduled"),
        ("sending", "approved", "sending"), ("unconfirmed", "approved", "unconfirmed"),
        ("sent", "sent", "sent"),
    ]
    media_store.conn.executemany(
        """INSERT INTO media_email_drafts (id, account_id, subject, blocks_json, content_hash, state, delivery_state,
                  audience_id, audience_name, segment_id, segment_name, plan_json, due_at, created_at, updated_at)
           VALUES (?, 'mailchimp', 'Update', '[{"type":"paragraph","text":"Update"}]', 'hash', ?, ?,
                   'L1', 'Old readers', '7', 'Customers', ?, ?, ?, ?)""",
        [(*row, plan, at, at, at) for row in rows],
    )

    def emails():
        return {row["id"]: dict(row) for row in media_store.conn.execute("SELECT * FROM media_email_drafts")}

    before = emails()
    accounts.disconnect(media_store, "mailchimp")
    same = accounts.connect(media_store, "mailchimp", MC_KEY, Clock())
    assert same["audienceName"] == "Old readers" and same["senderEmail"] == "old@acme.test"
    assert emails() == before
    accounts.update(media_store, "mailchimp", {"live": True}, Clock())
    other = accounts.connect(media_store, "mailchimp", MC_KEY.replace("-us21", "-us22"), Clock())
    assert not other["live"] and other["audienceId"] is None and other["audienceName"] is None
    assert not any(other[field] for field in ("senderName", "senderEmail", "replyTo"))
    after = emails()
    for draft_id in ("review", "held", "approved", "queued", "previewed"):
        row = after[draft_id]
        assert row["revision"] == before[draft_id]["revision"] + 1
        assert row["state"] == ("embargoed" if draft_id == "held" else "awaiting_approval")
        assert row["delivery_state"] is None and row["due_at"] is None
        assert json.loads(row["plan_json"]) == {"at": at}
        assert all(row[field] is None for field in ("audience_id", "audience_name", "segment_id", "segment_name"))
    for draft_id in ("scheduled", "sending", "unconfirmed", "sent"):
        assert after[draft_id] == before[draft_id]
    with pytest.raises(DraftConflict):
        delivery.decide(media_store, "queued", {"action": "approve", "revision": before["queued"]["revision"]}, Clock())


def approve(store, draft, revision=None):
    return delivery.decide(store, draft.id, {"action": "approve", "revision": revision or draft.revision}, Clock())


@pytest.mark.variant("A person's edits may add their own text to a draft and must survive approval of the new revision.")
def test_an_email_in_the_persons_own_words_saves_and_is_approved(mailchimp):
    store, _ = mailchimp
    draft = make_draft(store)
    blocks = [*(b.to_json() for b in draft.blocks), {"type": "paragraph", "text": "See you at the counter."}]
    edited = delivery.decide(store, draft.id, {"action": "edit", "revision": draft.revision, "blocks": blocks}, Clock())
    assert approve(store, draft, edited["revision"])["state"] == "scheduled"
    assert [block.to_json() for block in get(store, draft.id).blocks] == blocks


@pytest.mark.variant("Approving with the connected account's default preview setting must issue no provider writes.")
def test_approving_in_dry_run_previews_and_sends_nothing(mailchimp):
    store, transport = mailchimp
    draft = make_draft(store)
    shown = approve(store, draft)
    assert shown["state"] == "scheduled" and shown["delivery"] == "previewed" and shown["note"]
    assert transport.calls("POST", "/campaigns$") == [] and transport.calls("POST", "/actions") == []
    assert {r["method"] for r in transport.requests} == {"GET"}      # reads of the audience, never a write


@pytest.mark.parametrize("change", [
    pytest.param({"live": True}, marks=pytest.mark.variant("an approved preview must not become a real send")),
    pytest.param({"paused": True}, marks=pytest.mark.variant("a pause must stop an approval already on its way")),
])
def test_an_account_changed_after_approval_sends_nothing(mailchimp, monkeypatch, change):
    store, transport = mailchimp
    if "paused" in change:
        accounts.update(store, "mailchimp", {"live": True}, Clock())
    draft, deliver = make_draft(store), delivery._deliver

    def changed_first(*args):
        accounts.update(store, "mailchimp", change, Clock())
        return deliver(*args)

    monkeypatch.setattr(delivery, "_deliver", changed_first)
    shown = approve(store, draft)
    assert shown["state"] == "awaiting_approval" and shown["note"]
    assert not transport.calls("POST", "/campaigns$") and not transport.calls("POST", "/actions")


@pytest.mark.variant("A preview opened before the account went live must still require preview approval.")
def test_a_preview_cannot_approve_an_account_that_has_gone_live(mailchimp):
    store, transport = mailchimp
    draft = make_draft(store)
    shown = delivery.view(store, draft.id, Clock())
    accounts.update(store, "mailchimp", {"live": True}, Clock())

    with pytest.raises(DraftConflict):
        delivery.decide(store, draft.id, {
            "action": "approve", "revision": shown["revision"], "expectedLive": shown["live"],
        }, Clock())

    assert get(store, draft.id).state is DraftState.AWAITING_APPROVAL
    assert not transport.calls("POST", "/campaigns$")


@pytest.mark.variant("a pause while the campaign is being made must stop it before the tool is asked to send")
def test_an_account_paused_while_the_campaign_is_made_sends_nothing(mailchimp):
    store, transport = mailchimp
    accounts.update(store, "mailchimp", {"live": True}, Clock())
    draft = make_draft(store)

    def pause(entry):
        accounts.update(store, "mailchimp", {"paused": True}, Clock())
        return ok()

    transport.routes.insert(0, ("PUT", r"/content", pause))
    shown = approve(store, draft)
    assert shown["state"] == "awaiting_approval" and shown["note"]
    assert transport.calls("POST", "/campaigns$") and not transport.calls("POST", "/actions")


def test_switching_media_off_while_the_campaign_is_made_sends_nothing(mailchimp):
    store, transport = mailchimp
    accounts.update(store, "mailchimp", {"live": True}, Clock())
    draft = make_draft(store)

    def turn_off(entry):
        store.set_switch(False)
        return ok()

    transport.routes.insert(0, ("PUT", r"/content", turn_off))
    with pytest.raises(DraftConflict):
        approve(store, draft)
    assert not transport.calls("POST", "/actions")
    store.set_switch(True)
    assert get(store, draft.id).state is DraftState.AWAITING_APPROVAL


@pytest.mark.parametrize("crash", [
    pytest.param(False, marks=pytest.mark.variant(
        "A send that fails after the account was replaced must come back without the old account's audience.")),
    pytest.param(True, marks=pytest.mark.variant(
        "Reconciliation of a crashed approval must also clear the replaced account's audience.")),
])
def test_reopened_email_discards_the_replaced_accounts_audience(mailchimp, crash):
    store, transport = mailchimp
    accounts.update(store, "mailchimp", {"live": True}, Clock())
    draft = make_draft(store)
    planned = delivery.decide(store, draft.id, {"action": "plan", "revision": draft.revision,
                                              "audienceId": "L1", "segmentId": "7"}, Clock())

    def replace_account(entry):
        accounts.connect(store, "mailchimp", MC_KEY.replace("-us21", "-us22"), Clock())
        assert get(store, draft.id).segment_id == "7"
        if crash:
            raise Crash
        return ok()

    transport.routes.insert(0, ("PUT", r"/content", replace_account))
    if crash:
        with pytest.raises(Crash):
            approve(store, draft, planned["revision"])
        delivery.reconcile(store, After(60))
    else:
        approve(store, draft, planned["revision"])

    reopened = get(store, draft.id)
    assert reopened.state is DraftState.AWAITING_APPROVAL
    assert (reopened.audience_id, reopened.segment_id) == (None, None)
    assert reopened.revision > planned["revision"]
    assert not transport.calls("POST", "/actions")


@pytest.mark.variant("A stale Mailchimp plan revision must refuse approval before the current one queues one campaign at the rounded time.")
def test_approving_live_makes_one_campaign_and_schedules_it(mailchimp):
    store, transport = mailchimp
    accounts.update(store, "mailchimp", {"live": True}, Clock())
    draft = make_draft(store)
    planned = delivery.decide(store, draft.id, {"action": "plan", "revision": draft.revision,
                                                "at": "2026-12-20T09:07:00+00:00"}, Clock())
    assert planned["revision"] == draft.revision + 1 and planned["at"] == "2026-12-20T09:07:00+00:00"
    with pytest.raises(DraftConflict):          # the window that showed the old plan cannot approve it
        approve(store, draft)
    shown = approve(store, draft, planned["revision"])
    assert shown["state"] == "scheduled" and shown["delivery"] == "scheduled"
    assert shown["dueAt"] == "2026-12-20T09:15:00+00:00" and shown["note"]       # told it moved to the quarter hour
    [created] = transport.calls("POST", "/campaigns$")
    assert created["json"]["settings"]["subject_line"] == "What shipped"
    html = transport.calls("PUT", "/content")[0]["json"]["html"]
    assert "*|UNSUB|*" in html and STORY.split(".")[0] in html


@pytest.mark.variant("A click during the active send must reuse its pending state and create neither a second campaign nor a second send.")
def test_a_second_approval_during_sending_does_not_make_a_second_campaign(mailchimp):
    store, transport = mailchimp
    accounts.update(store, "mailchimp", {"live": True}, Clock())
    draft = make_draft(store)
    seen = []

    def again(entry):
        seen.append(delivery.decide(store, draft.id, {"action": "approve", "revision": draft.revision}, Clock()))
        return ok(status=204)

    transport.routes.insert(0, ("POST", r"/actions/send", again))
    first = approve(store, draft)
    assert seen[0]["state"] == "approved" and first["state"] == "sent"
    assert len(transport.calls("POST", "/campaigns$")) == 1 and len(transport.calls("POST", "/actions/send")) == 1


def test_a_refusal_puts_the_email_back_in_review_and_an_unknown_outcome_waits(mailchimp):
    store, transport = mailchimp
    accounts.update(store, "mailchimp", {"live": True}, Clock())
    draft = make_draft(store)
    transport.routes.insert(0, ("PUT", r"/content", ok({"detail": "Content is empty"}, 400)))
    back = approve(store, draft)
    assert back["state"] == "awaiting_approval" and "Content is empty" in back["note"]
    assert transport.calls("POST", "/actions/send") == []         # nothing is sent while the content is not in
    # the campaign it did make is remembered, so approving again puts the content into the same one
    transport.routes.pop(0)
    transport.routes.insert(0, ("POST", r"/actions/send", ok({}, 500)))
    stuck = approve(store, draft, back["revision"])
    assert stuck["state"] == "approved" and stuck["delivery"] == "unconfirmed"
    assert len(transport.calls("POST", "/campaigns$")) == 1 and len(transport.calls("PUT", "/content")) == 2
    with pytest.raises(DraftConflict):
        delivery.decide(store, draft.id, {"action": "skip", "revision": back["revision"]}, Clock())


def connect_tool(store, monkeypatch, provider, key, routes, *, audience_id="L1"):
    """Connect ``provider`` to a fake tool and switch it to live sending."""
    transport = FakeTransport(routes)
    monkeypatch.setattr(accounts, "transport_for", lambda cls: transport)
    voice.save(store, voice.Voice(audience="Readers", tone="Plain"), Clock())
    accounts.connect(store, provider, key, Clock())
    accounts.update(store, provider, {"audienceId": audience_id, "audienceName": "Readers", "senderName": "Acme",
                                      "senderEmail": "news@acme.test", "live": True}, Clock())
    add_story(store, "release", STORY)
    draft = drafting.draft_newsletter(store, account_id=provider, voice=voice.load(store), writer=Newsletter(),
                                      clock=Clock())
    return transport, draft


def plan(store, draft, **changes):
    return delivery.decide(store, draft.id, {"action": "plan", "revision": delivery.view(store, draft.id, Clock())[
        "revision"], **changes}, Clock())


@pytest.mark.variant("SendGrid's triggered status must settle a scheduled Single Send with the provider's send time and click count.")
def test_sendgrid_reconciles_a_triggered_single_send(media_store, monkeypatch):
    from .email_providers.test_batch_c import sendgrid_case

    case = sendgrid_case()
    transport, draft = connect_tool(media_store, monkeypatch, "sendgrid", case.secret, case.routes,
                                    audience_id=case.audience)
    at = Clock().now() + timedelta(minutes=30)
    planned = plan(media_store, draft, at=at.isoformat())
    scheduled = approve(media_store, draft, planned["revision"])
    assert scheduled["state"] == DraftState.SCHEDULED.value
    transport.routes.insert(0, ("GET", r"/marketing/singlesends/send-1$", ok({
        "id": "send-1", "status": "triggered", "send_at": at.isoformat(),
    })))

    delivery.reconcile(media_store, After(60))

    settled = get(media_store, draft.id)
    assert settled.state is DraftState.SENT
    assert datetime.fromisoformat(settled.sent_at) == at
    assert settled.stats["clicks"] == 3


@pytest.mark.parametrize("answer, outcome", [
    pytest.param(None, "scheduled", marks=pytest.mark.variant(
        "A successful Klaviyo plan must schedule the campaign message at the chosen time without starting a send job.")),
    (ok({"errors": [{"detail": "send_time must be in the future"}]}, 400), "awaiting_approval"),
])
def test_klaviyo_schedules_with_its_own_request_and_never_sends_right_away_in_its_place(
        media_store, monkeypatch, answer, outcome):
    transport, draft = connect_tool(media_store, monkeypatch, "klaviyo", KL_KEY, klaviyo_routes())
    if answer is not None:
        transport.routes.insert(0, ("POST", r"/campaign-message-schedule", answer))
    plan(media_store, draft, at="2026-12-31T09:00:00+00:00")
    shown = approve(media_store, draft, delivery.view(media_store, draft.id, Clock())["revision"])
    assert shown["state"] == outcome
    assert transport.calls("POST", "/campaign-send-jobs") == []
    [asked] = transport.calls("POST", "/campaign-message-schedule")
    assert asked["json"]["data"]["attributes"] == {"strategy": "static", "send_time": "2026-12-31T09:00:00+00:00"}
    assert asked["json"]["data"]["relationships"]["campaign-message"]["data"]["id"] == "M1"
    if outcome == "scheduled":
        assert shown["delivery"] == "scheduled" and shown["dueAt"] == "2026-12-31T09:00:00+00:00"
    else:
        assert shown["note"]


def test_a_tool_that_cannot_schedule_refuses_a_chosen_time_rather_than_sending_now(media_store, monkeypatch):
    class Plain(MailchimpProvider):
        info = ProviderInfo("plain", "Plain", "plain", "Paste a key")
        capabilities = Capabilities(False, False, False, AuthKind.API_KEY)

    monkeypatch.setitem(REGISTRY, "plain", Plain)
    transport, draft = connect_tool(media_store, monkeypatch, "plain", MC_KEY, mailchimp_routes())
    timed = plan(media_store, draft, at="2026-12-31T09:00:00+00:00")
    with pytest.raises(DraftConflict):
        approve(media_store, draft, timed["revision"])
    assert transport.calls("POST", "/campaigns$") == [] and transport.calls("POST", "/actions") == []
    cleared = plan(media_store, draft, at=None)
    assert approve(media_store, draft, cleared["revision"])["state"] == "sent"
    assert len(transport.calls("POST", "/actions/send")) == 1


def test_a_time_that_has_passed_is_refused_not_sent_now(mailchimp):
    store, transport = mailchimp
    accounts.update(store, "mailchimp", {"live": True}, Clock())
    draft = make_draft(store)
    late = plan(store, draft, at="2026-12-14T09:00:00+00:00")
    with pytest.raises(DraftConflict):
        approve(store, draft, late["revision"])
    assert transport.calls("POST", "/campaigns$") == []


def change_audience(store, draft):
    return plan(store, draft, audienceId="L2", audienceName="Customers")


def change_words(store, draft):
    return delivery.decide(store, draft.id, {"action": "edit", "revision": delivery.view(store, draft.id, Clock())[
        "revision"], "subject": "A different subject"}, Clock())


@pytest.mark.parametrize("change, was_changed", [
    (change_audience, lambda made: made["json"]["recipients"]["list_id"] == "L2"),
    pytest.param(change_words, lambda made: made["json"]["settings"]["subject_line"] == "A different subject",
                 marks=pytest.mark.variant("A subject-only edit must invalidate a refused campaign and send only its replacement.")),
])
def test_a_change_after_a_refusal_replaces_the_unsent_campaign_and_never_sends_the_old_one(
        mailchimp, change, was_changed):
    store, transport = mailchimp
    accounts.update(store, "mailchimp", {"live": True}, Clock())
    draft = make_draft(store)
    transport.routes.insert(0, ("GET", r"/send-checklist", ok({"is_ready": False, "items": []})))
    back = approve(store, draft)
    assert back["state"] == "awaiting_approval" and transport.states == {"cmp1": "save"}
    transport.routes.pop(0)
    change(store, draft)
    shown = approve(store, draft, delivery.view(store, draft.id, Clock())["revision"])
    assert shown["state"] == "sent"
    # the first campaign was deleted unsent, and what went out is the new one, made from what is approved now
    assert transport.states == {"cmp2": "sent"}
    first, second = transport.calls("POST", "/campaigns$")
    assert not was_changed(first) and was_changed(second)
    assert [r["url"].split("/campaigns/")[1] for r in transport.calls("POST", "/actions/send")] == ["cmp2/actions/send"]


@pytest.mark.parametrize("ambiguous_send", [False, True])
def test_a_campaign_made_through_another_account_is_never_touched_through_the_new_key(mailchimp, ambiguous_send):
    store, transport = mailchimp
    accounts.update(store, "mailchimp", {"live": True}, Clock())
    draft = make_draft(store)
    transport.routes.insert(0, ("POST", r"/actions/send", ok({}, 500)) if ambiguous_send
                            else ("GET", r"/send-checklist", ok({"is_ready": False, "items": []})))
    first = approve(store, draft)
    assert first["delivery"] == ("unconfirmed" if ambiguous_send else None)
    assert transport.world["us21"] == {"cmp1": "save"}
    transport.routes.pop(0)
    # the new key is another account, which has campaigns of its own: the same id there is somebody else's campaign
    transport.world["us22"], transport.made["us22"] = {"cmp1": "save"}, 1
    accounts.connect(store, "mailchimp", MC_KEY.replace("us21", "us22"), Clock())
    if not ambiguous_send:
        accounts.update(store, "mailchimp", {
            "audienceId": "L1", "audienceName": "Readers", "senderName": "Acme",
            "senderEmail": "news@acme.test", "live": True,
        }, Clock())
    asked = len(transport.requests)
    revision = delivery.view(store, draft.id, Clock())["revision"]
    if ambiguous_send:
        delivery.reconcile(store, After(60))          # may have gone out: not settled by asking another account
        shown = approve(store, draft, revision)
        assert shown["state"] == "approved" and shown["delivery"] == "unconfirmed"
        assert len(transport.requests) == asked
    else:
        shown = approve(store, draft, revision)
        assert shown["state"] == "sent" and transport.world["us22"] == {"cmp1": "save", "cmp2": "sent"}
        assert [r["url"] for r in transport.requests[asked:] if "us21" in r["url"]] == []
    assert transport.world["us21"] == {"cmp1": "save"}        # never read, sent or deleted through the new key
    assert [r for r in transport.requests[asked:] if r["method"] == "DELETE"] == []


class Crash(BaseException):
    """The process dying in the middle of a call, which no handler catches."""


@pytest.mark.parametrize("where, went_out", [
    ("POST", False),        # before the campaign is on record: nothing can have been sent
    pytest.param("PUT", False, marks=pytest.mark.variant(
        "On record with its content not in yet: a crash there has still sent nothing.")),
    pytest.param("send", True, marks=pytest.mark.variant(
        "After a crash during dispatch, Mailchimp's confirmation must settle the original send without repeating it.")),
    pytest.param("send", False, marks=pytest.mark.variant(
        "After a crash during dispatch, a draft status cannot establish that nothing went out or enable a second send.")),
])
def test_an_approval_left_sending_by_a_crash_is_settled_without_ever_sending_on_a_guess(mailchimp, where, went_out):
    store, transport = mailchimp
    accounts.update(store, "mailchimp", {"live": True}, Clock())
    draft = make_draft(store)

    def crash(entry):
        if went_out:
            transport.states["cmp1"] = "sent"
        raise Crash

    pattern = {"POST": r"/campaigns$", "PUT": r"/content", "send": r"/actions/send"}[where]
    transport.routes.insert(0, ("POST" if where == "send" else where, pattern, crash))
    with pytest.raises(Crash):
        approve(store, draft)
    delivery.reconcile(store, After(5))     # a few minutes on, it may still be being delivered: left alone
    assert delivery.view(store, draft.id, Clock())["state"] == "approved"
    delivery.reconcile(store, After(20))
    shown = delivery.view(store, draft.id, Clock())
    dispatched = where == "send" and not went_out       # the tool was asked, and has not said it went out
    assert shown["state"] == ("sent" if went_out else "approved" if dispatched else "awaiting_approval")
    assert len(transport.calls("POST", "/actions/send")) == (where == "send")
    if dispatched:
        # never put back in review by a pass or by approving again: the request may still be on its way
        assert shown["delivery"] == "unconfirmed" and shown["note"]
        assert approve(store, draft, shown["revision"])["state"] == "approved"
        assert len(transport.calls("POST", "/actions/send")) == 1
        return
    if not went_out:
        assert shown["revision"] > draft.revision                         # back in review, never sent on a guess
        transport.routes.pop(0)
        assert approve(store, draft, shown["revision"])["state"] == "sent"      # and approving again goes through
        assert len(transport.calls("POST", "/actions/send")) == 1 + (where == "send")
        assert len(transport.calls("PUT", "/content")) == (2 if where == "PUT" else 1)


def schedule_for_the_20th(store, transport):
    accounts.update(store, "mailchimp", {"live": True}, Clock())
    draft = make_draft(store)
    plan(store, draft, at="2026-12-20T09:07:00+00:00")
    assert approve(store, draft, delivery.view(store, draft.id, Clock())["revision"])["state"] == "scheduled"
    return draft


def test_a_scheduled_email_is_sent_only_when_the_tool_says_it_has_finished_going_out(mailchimp):
    store, transport = mailchimp
    draft = schedule_for_the_20th(store, transport)
    later = After(6 * 24 * 60)
    for going_out in ("sending", "canceling"):      # still in progress, one way or the other: nothing is concluded
        transport.states["cmp1"] = going_out
        delivery.reconcile(store, later)
        assert delivery.view(store, draft.id, Clock())["state"] == "scheduled"
    transport.states["cmp1"] = "sent"
    delivery.reconcile(store, later)
    shown = delivery.view(store, draft.id, Clock())
    assert shown["state"] == "sent" and shown["sentAt"]
    assert shown["stats"]["openRate"] == pytest.approx(40 / 95, abs=1e-3)
    [post] = [p for p in calendar.read(store, Clock())["posts"] if p["kind"] == "email"]
    assert post["status"] == "sent" and post["stat"] == "42% opened"


@pytest.mark.parametrize("tool_says, minutes, state, delivery_state", [
    pytest.param("save", 60, "awaiting_approval", None, marks=pytest.mark.variant(
        "Canceling before the scheduled time must allow a fresh approval of the same unsent Mailchimp campaign.")),
    ("canceled", 6 * 24 * 60, "approved", "unconfirmed"),   # stopped while going out: some may have it already
])
def test_a_cancelled_schedule_is_reopened_only_when_nothing_can_have_gone_out(
        mailchimp, tool_says, minutes, state, delivery_state):
    store, transport = mailchimp
    draft = schedule_for_the_20th(store, transport)
    transport.states["cmp1"] = tool_says
    delivery.reconcile(store, After(minutes))
    shown = delivery.view(store, draft.id, Clock())
    assert shown["state"] == state and shown["delivery"] == delivery_state and shown["note"]
    if state == "awaiting_approval":
        # approving again schedules the same campaign: it is still there and unsent
        again = approve(store, draft, shown["revision"])
        assert again["state"] == "scheduled" and len(transport.calls("POST", "/campaigns$")) == 1
    else:
        # the full audience is never sent to again from here, whatever is clicked
        assert approve(store, draft, shown["revision"])["state"] == "approved"
        assert len(transport.calls("POST", "/campaigns$")) == 1 and len(transport.calls("POST", "/actions")) == 1


def once(transport, method, pattern, during):
    """Answer one call by running ``during`` at that moment (the rest of the world moves on while the caller waits),
    then with what it returns."""
    def reply(entry):
        transport.routes.remove(handler)
        return during(entry)

    handler = (method, pattern, reply)
    transport.routes.insert(0, handler)


def test_an_approval_still_on_its_way_when_it_is_reopened_and_approved_again_can_change_and_send_nothing(mailchimp):
    store, transport = mailchimp
    accounts.update(store, "mailchimp", {"live": True}, Clock())
    draft = make_draft(store)

    def meanwhile(entry):
        # the first approval is stuck inside creating its campaign; a pass finds it abandoned and reopens it, and the
        # person approves again, which goes all the way through
        delivery.reconcile(store, After(20))
        reopened = delivery.view(store, draft.id, Clock())
        assert reopened["state"] == "awaiting_approval"
        assert approve(store, draft, reopened["revision"])["state"] == "sent"
        return ok({"id": "cmp-from-the-first-approval"})        # and then the first one's call returns

    once(transport, "POST", r"/campaigns$", meanwhile)
    first = approve(store, draft)
    assert first["state"] == "sent"                              # what the second approval recorded stands
    assert [r["url"].split("/campaigns/")[1] for r in transport.calls("POST", "/actions/send")] == ["cmp1/actions/send"]
    assert len(transport.calls("PUT", "/content")) == 1          # the first approval never got as far as the upload


@pytest.mark.variant("A second process must leave an in-flight Mailchimp send alone even if the provider still shows a draft a day later.")
def test_a_send_still_in_flight_is_not_reopened_by_a_pass_that_still_sees_a_draft(mailchimp):
    store, transport = mailchimp
    accounts.update(store, "mailchimp", {"live": True}, Clock())
    draft = make_draft(store)

    def meanwhile(entry):
        # the request has been made and is taking its time: a pass a long while later sees a draft in the tool, and the
        # person clicks Approve again
        delivery.reconcile(store, After(20))
        waiting = delivery.view(store, draft.id, Clock())
        assert waiting["state"] == "approved" and waiting["delivery"] == "unconfirmed"
        assert approve(store, draft, waiting["revision"])["state"] == "approved"
        # however long it has been, another process looking at the same database cannot put it back in review or send
        # again while the tool only shows a draft: that request is still outstanding, and nothing proves it is over
        other = MediaStore(store.path)
        delivery.reconcile(other, After(24 * 60))
        assert approve(other, draft, waiting["revision"])["state"] == "approved"
        assert delivery.view(other, draft.id, Clock())["state"] == "approved"
        assert transport.calls("POST", "/actions/send")[-1]["url"] == entry["url"]      # no second request was made
        transport.states["cmp1"] = "sent"
        return ok(status=204)

    once(transport, "POST", r"/actions/send", meanwhile)
    assert approve(store, draft)["state"] == "sent"             # the request that was in flight records how it ended
    assert len(transport.calls("POST", "/actions/send")) == 1 and len(transport.calls("POST", "/campaigns$")) == 1


@pytest.mark.parametrize("tool_says, outcome", [
    pytest.param("canceled", "approved", marks=pytest.mark.variant(
        "Cancellation after a failed response may represent partial delivery and must leave approval unresolved without a resend.")),
    pytest.param("sent", "sent", marks=pytest.mark.variant(
        "A confirmed send must resolve a failed response immediately without issuing another send.")),
])
def test_an_unknown_outcome_is_settled_only_by_the_tool_saying_so(mailchimp, tool_says, outcome):
    store, transport = mailchimp
    accounts.update(store, "mailchimp", {"live": True}, Clock())
    draft = make_draft(store)
    transport.routes.insert(0, ("POST", r"/actions/send", ok({}, 500)))
    stuck = approve(store, draft)
    assert stuck["delivery"] == "unconfirmed"
    transport.states["cmp1"] = tool_says
    transport.routes.pop(0)
    if tool_says == "sent":
        delivery.reconcile(store, After(1))
        assert delivery.view(store, draft.id, Clock())["state"] == "sent"
        assert len(transport.calls("POST", "/actions/send")) == 1
    delivery.reconcile(store, After(24 * 60))
    shown = delivery.view(store, draft.id, Clock())
    assert shown["state"] == outcome and len(transport.calls("POST", "/actions/send")) == 1


@pytest.mark.variant("A campaign deleted after an ambiguous send must never be recreated just because Mailchimp now returns 404.")
def test_a_send_that_went_out_despite_a_failed_answer_is_not_sent_again_once_it_is_deleted_in_the_tool(mailchimp):
    store, transport = mailchimp
    accounts.update(store, "mailchimp", {"live": True}, Clock())
    draft = make_draft(store)

    def went_out_but_the_answer_failed(entry):
        transport.states["cmp1"] = "sent"
        return ok({}, 500)

    transport.routes.insert(0, ("POST", r"/actions/send", went_out_but_the_answer_failed))
    stuck = approve(store, draft)
    assert stuck["delivery"] == "unconfirmed"
    transport.states.pop("cmp1")                    # then they delete the finished campaign in the tool
    delivery.reconcile(store, After(24 * 60))
    transport.routes.pop(0)
    shown = approve(store, draft, delivery.view(store, draft.id, Clock())["revision"])
    assert shown["state"] == "approved" and shown["delivery"] == "unconfirmed"
    assert len(transport.calls("POST", "/actions/send")) == 1 and len(transport.calls("POST", "/campaigns$")) == 1


def test_a_campaign_that_was_never_sent_and_is_gone_from_the_tool_is_made_again(mailchimp):
    store, transport = mailchimp
    accounts.update(store, "mailchimp", {"live": True}, Clock())
    draft = make_draft(store)
    transport.routes.insert(0, ("PUT", r"/content", ok({"detail": "Content is empty"}, 400)))
    back = approve(store, draft)
    assert back["state"] == "awaiting_approval"
    transport.routes.pop(0)
    transport.states.pop("cmp1")                    # deleted in the tool before anything was sent
    assert approve(store, draft, back["revision"])["state"] == "sent"
    assert len(transport.calls("POST", "/campaigns$")) == 2 and len(transport.calls("POST", "/actions/send")) == 1


@pytest.mark.variant("A stale cancellation read must never undo a newer approval that rescheduled the same campaign.")
def test_a_reconciliation_that_read_a_cancelled_schedule_cannot_undo_what_happened_since(mailchimp):
    store, transport = mailchimp
    draft = schedule_for_the_20th(store, transport)
    transport.states["cmp1"] = "save"                            # taken back in the tool before its time

    def meanwhile(entry):
        # a second pass (the stats route does the same) reopens it, and the person schedules it again, while the first
        # pass is still holding the status it read
        delivery.reconcile(store, After(60))
        again = delivery.view(store, draft.id, Clock())
        assert again["state"] == "awaiting_approval"
        assert approve(store, draft, again["revision"])["state"] == "scheduled"
        return ok({"status": "save"})

    once(transport, "GET", r"/campaigns/cmp1\?", meanwhile)
    delivery.reconcile_one(store, After(60), draft.id)
    shown = delivery.view(store, draft.id, Clock())
    assert shown["state"] == "scheduled" and shown["delivery"] == "scheduled"
    assert get(store, draft.id).campaign.extra["stage"] == "dispatch"


@pytest.mark.variant("A Media tick with a connected email account must not turn unselected stories into a newsletter or calendar item.")
def test_the_media_pass_leaves_unselected_stories_out_of_email(mailchimp, monkeypatch):
    store, _ = mailchimp
    add_story(store, "release", STORY)
    add_story(store, "post", "Reports can be scheduled.")
    monkeypatch.setattr(entry, "_connectors", lambda store: [])
    monkeypatch.setattr(entry, "run_once", lambda *args, **kwargs: RunResult(ran=True))
    monkeypatch.setattr(digest, "deliver_weekly", lambda store, now: None)
    assert entry.tick(store, Clock()).ran
    assert review.review_data(store, Clock())["emails"] == []
    assert calendar.read(store, Clock())["posts"] == []


def test_failed_email_version_drafting_preserves_the_post(mailchimp, monkeypatch):
    store, _ = mailchimp
    post = calendar.save(store, None, {"text": STORY, "date": "2026-12-18", "status": "draft", "slots": []}, Clock())
    body = {"kind": "post", "accountId": "mailchimp", "parentId": post["id"], "revision": post["revision"]}

    def failed(*args, **kwargs):
        raise RuntimeError("private diagnostic")

    monkeypatch.setattr(entry.model_access, "ask", failed)
    with pytest.raises(ServiceError) as error:
        routes_media_email.post_version(store, Clock(), {}, body)
    assert error.value.http_status == 409 and "private diagnostic" not in str(error.value)
    assert calendar.read(store, Clock())["posts"] == [post]

    reply = {"subject": "What shipped", "blocks": [{"type": "paragraph", "text": STORY}]}
    monkeypatch.setattr(entry.model_access, "ask", lambda *a, **kw: json.dumps(reply))
    version = routes_media_email.post_version(store, Clock(), {}, body)
    [saved] = calendar.read(store, Clock())["posts"]
    assert saved["email"] == version and saved["text"] == STORY
    assert version["state"] == "awaiting_approval"
    assert routes_media_email.post_version(store, Clock(), {}, body)["id"] == version["id"]
    scheduled = calendar.save(store, post["id"], {
        "text": STORY, "date": post["date"], "revision": post["revision"], "status": "scheduled", "slots": [],
        "email": {"id": version["id"], "revision": version["revision"]},
    }, Clock())
    assert scheduled["email"]["dueAt"] == version["at"]
    [listed] = calendar.read(store, Clock())["posts"]
    assert listed["id"] == post["id"] and listed["status"] == "scheduled"
    assert listed["email"]["id"] == version["id"] and listed["slots"][0]["platform"] == "email"


def test_an_email_made_from_a_source_drafted_post_follows_the_sources_rule(mailchimp, monkeypatch):
    store, _ = mailchimp
    add_story(store, "release", STORY)
    [item] = [row["id"] for row in store.conn.execute("SELECT id FROM media_source_items")]
    post = calendar.save(store, None, {"text": STORY, "date": "2026-12-18", "status": "draft", "slots": [],
                                       "sourceItemIds": [item], "sourceRules": {item: None}}, Clock())
    writer = Newsletter()
    monkeypatch.setattr(routes_media_email, "_writer", lambda store: writer)
    body = {"kind": "post", "accountId": "mailchimp", "parentId": post["id"], "revision": post["revision"]}
    store.conn.execute("UPDATE media_sources SET paused = 1")
    with pytest.raises(ServiceError) as error:
        routes_media_email.post_version(store, Clock(), {}, body)
    assert error.value.http_status == 409 and not writer.requests
    store.conn.execute("UPDATE media_sources SET paused = 0")
    version = routes_media_email.post_version(store, Clock(), {}, body)
    store.conn.execute("UPDATE media_sources SET paused = 1")
    with pytest.raises(ServiceError) as error:
        calendar.save(store, post["id"], {
            "text": STORY, "date": post["date"], "revision": post["revision"], "status": "scheduled", "slots": [],
            "email": {"id": version["id"], "revision": version["revision"]},
        }, Clock())
    assert error.value.http_status == 409


def test_a_review_story_email_keeps_its_calendar_source_rule_snapshot(mailchimp, monkeypatch):
    store, _ = mailchimp
    clock = Clock()
    account = add_account(store, Platform.X)
    add_story(store, "release", STORY)
    [item] = [row["id"] for row in store.conn.execute("SELECT id FROM media_source_items")]
    post = calendar.save(store, None, {
        "text": STORY, "date": "2026-12-18", "status": "scheduled", "slots": [{"accountId": account.id}],
        "sourceItemIds": [item], "sourceRules": {item: None},
    }, clock)
    [draft_id] = [row["draft_id"] for row in store.conn.execute(
        "SELECT draft_id FROM media_calendar_slots WHERE post_id = ?", (post["id"],))]
    store.conn.execute("UPDATE media_drafts SET state = ? WHERE id = ?", (DraftState.AWAITING_APPROVAL.value, draft_id))
    batch.build_daily_batch(store, clock)
    monkeypatch.setattr(routes_media_email, "_writer", lambda store: Newsletter())
    email = routes_media_email.post_version(store, clock, {}, {
        "kind": "story", "accountId": "mailchimp", "parentId": draft_id, "revision": 1,
    })
    store.conn.execute("UPDATE media_sources SET rule_json = ?", (json.dumps({
        "text": "Numbers only", "mode": "quote_freely", "exclusions": ["all_but_numbers"],
    }),))
    evidence = drafting.draft_evidence(store, get(store, email["id"]), clock.now())
    assert next(source for source in evidence if source.id == item).rule_changed


@pytest.mark.parametrize("post_deleted", [pytest.param(False, marks=pytest.mark.variant(
    "A rule tightened while the campaign is being made must be rechecked just before the send.")),
    pytest.param(True, marks=pytest.mark.variant(
        "The email must know its own sources: once the post is gone there is nothing else to ask."))])
def test_a_rule_that_tightens_while_the_campaign_is_made_stops_the_send(mailchimp, monkeypatch, post_deleted):
    store, transport = mailchimp
    clock = Clock()
    accounts.update(store, "mailchimp", {"live": True}, clock)
    add_story(store, "release", STORY)
    body = {"text": STORY, "date": "2026-12-18", "status": "draft", "slots": [],
            "sourceItemIds": ["release"], "sourceRules": {"release": None}}
    post = calendar.save(store, None, body, clock)
    monkeypatch.setattr(routes_media_email, "_writer", lambda store: Newsletter())
    email = routes_media_email.post_version(store, clock, {}, {
        "kind": "post", "accountId": "mailchimp", "parentId": post["id"], "revision": post["revision"]})
    scheduled = calendar.save(store, post["id"], {
        **body, "status": "scheduled", "revision": post["revision"],
        "email": {"id": email["id"], "revision": email["revision"]},
    }, clock)
    create = MailchimpProvider.create_campaign

    def tightened(*args, **kwargs):
        store.conn.execute("UPDATE media_sources SET paused = 1")
        if post_deleted:
            calendar.delete(store, post["id"], scheduled["revision"], clock)
        return create(*args, **kwargs)

    monkeypatch.setattr(MailchimpProvider, "create_campaign", tightened)
    past = datetime.fromisoformat(email["at"]) + timedelta(minutes=1)
    delivery.reconcile(store, After((past - clock.now()).total_seconds() / 60))
    assert transport.states == {"cmp1": "save"}      # made, never sent


def test_a_source_drafted_thread_is_offered_to_copy_only_while_its_source_allows_it(media_store):
    store, clock = media_store, Clock()
    add_story(store, "release", STORY)
    account = add_account(store, Platform.X)
    first, second = "One " * 50, "Two " * 50      # each fits X, together they do not
    calendar.save(store, None, {
        "date": "2026-12-18", "status": "scheduled", "text": first, "thread": [second],
        "slots": [{"accountId": account.id}], "sourceItemIds": ["release"],
        "sourceRules": {"release": None},
    }, clock)
    assert len(review.review_data(store, clock)["replies"]) == 1
    store.conn.execute("UPDATE media_sources SET paused = 1")
    assert review.review_data(store, clock)["replies"] == []


@pytest.mark.parametrize("skip_email", [False, pytest.param(True, marks=pytest.mark.variant(
    "Skipping the email must leave the social version pending and must never queue the email."))])
def test_review_decides_an_email_with_its_story_or_skips_it_alone(mailchimp, monkeypatch, skip_email):
    store, transport = mailchimp
    clock = Clock()
    accounts.update(store, "mailchimp", {"live": True}, clock)
    account = add_account(store, Platform.X)
    add_story(store, "release", STORY)
    [post] = drafts.write_drafts(store, accounts=[account], voice=voice.load(store), writer=Writer(), clock=clock)
    batch.build_daily_batch(store, clock)
    writer = Newsletter()
    monkeypatch.setattr(routes_media_email, "_writer", lambda store: writer)
    email = routes_media_email.post_version(store, clock, {}, {
        "kind": "story", "accountId": "mailchimp", "parentId": post.id, "revision": post.revision,
    })
    grouped = review.review_data(store, clock)
    [story] = grouped["stories"]
    assert story["email"] == email and not grouped["emails"]
    assert writer.requests[0].post_text and {item.text for item in writer.requests[0].quotable} == {STORY}

    approval = {"id": post.id, "revision": post.revision, "action": "approve"}
    if skip_email:
        routes_media_email.post_decision(store, clock, {"id": email["id"]}, {"revision": email["revision"], "action": "skip"})
        [waiting] = review.review_data(store, clock)["stories"]
        assert "email" not in waiting
        assert review.decide(store, post.id, approval, clock)["state"] == "scheduled"
        assert get(store, email["id"]).state is DraftState.SKIPPED
        assert not transport.states
        return

    identity = {"id": email["id"], "revision": email["revision"]}
    with pytest.raises(DraftConflict):
        review.decide_story(store, [approval], {**identity, "revision": email["revision"] + 1}, clock)
    assert store.conn.execute("SELECT 1 FROM media_deliveries WHERE draft_id = ?", (post.id,)).fetchone() is None
    [approved] = review.decide_story(store, [approval], identity, clock)
    assert approved["state"] == "scheduled"
    assert review.decide_story(store, [approval], identity, clock) == [approved]
    scheduled = get(store, email["id"])
    assert scheduled.state is DraftState.SCHEDULED and scheduled.due_at == email["at"]
    delivery.reconcile(store, clock)
    assert not transport.states
    later = After((datetime.fromisoformat(email["at"]) - clock.now()).total_seconds() / 60)
    delivery.reconcile(store, later)
    delivery.reconcile(store, later)
    assert transport.states == {"cmp1": "sent"}
    assert get(store, email["id"]).state is DraftState.SENT


@pytest.mark.variant("Skipping a story email after approval must prevent the queued send even when its due time passes.")
def test_skipping_a_queued_story_email_cancels_its_send(mailchimp, monkeypatch):
    store, transport = mailchimp
    clock = Clock()
    accounts.update(store, "mailchimp", {"live": True}, clock)
    account = add_account(store, Platform.X)
    add_story(store, "release", STORY)
    [post] = drafts.write_drafts(store, accounts=[account], voice=voice.load(store), writer=Writer(), clock=clock)
    batch.build_daily_batch(store, clock)
    monkeypatch.setattr(routes_media_email, "_writer", lambda store: Newsletter())
    email = routes_media_email.post_version(store, clock, {}, {
        "kind": "story", "accountId": "mailchimp", "parentId": post.id, "revision": post.revision,
    })
    with pytest.raises(DraftConflict):
        delivery.decide(store, email["id"], {
            "action": "approve", "revision": email["revision"], "expectedLive": False,
        }, clock)
    assert get(store, email["id"]).state is DraftState.AWAITING_APPROVAL
    review.decide_story(store, [{"id": post.id, "revision": post.revision, "action": "approve"}],
                        {"id": email["id"], "revision": email["revision"]}, clock)
    scheduled = get(store, email["id"])
    assert scheduled.state is DraftState.SCHEDULED
    delivery.decide(store, scheduled.id, {"action": "skip", "revision": scheduled.revision}, clock)
    past = datetime.fromisoformat(scheduled.due_at) + timedelta(minutes=1)
    delivery.reconcile(store, After((past - clock.now()).total_seconds() / 60))
    assert get(store, scheduled.id).state is DraftState.SKIPPED
    assert not transport.states


def test_email_for_a_scheduled_post_uses_its_linked_source_and_flags_changed_copy(mailchimp, monkeypatch):
    store, _ = mailchimp
    clock = Clock()
    account = add_account(store, Platform.X)
    link = "https://acme.test/export"
    add_story(store, "release", STORY)
    store.conn.execute("UPDATE media_source_items SET link = ? WHERE id = 'release'", (link,))
    body = {"text": "Exports now support CSV.", "link": link, "date": "2026-12-18", "status": "scheduled",
            "slots": [{"accountId": account.id}]}
    post = calendar.save(store, None, body, clock)
    monkeypatch.setattr(routes_media_email, "_writer", lambda store: Newsletter())
    email = routes_media_email.post_version(store, clock, {}, {
        "kind": "post", "accountId": "mailchimp", "parentId": post["id"], "revision": post["revision"],
    })
    pending = next(item for item in calendar.read(store, clock)["posts"] if item["id"] == email["id"])
    assert pending["status"] == "held" and any(STORY == block.get("text") for block in email["blocks"])
    saved = calendar.save(store, post["id"], {**body, "revision": post["revision"], "text": "Exports are ready."}, clock)
    assert saved["email"]["sourceChanged"]
    with pytest.raises(DraftConflict):
        delivery.decide(store, email["id"], {"action": "approve", "revision": email["revision"]}, clock)
    assert get(store, email["id"]).state is DraftState.AWAITING_APPROVAL


@pytest.mark.parametrize(("status", "text", "social"), [
    pytest.param("scheduled", "The CSV release moved to next week.", True, marks=pytest.mark.variant(
        "Edited copy must withdraw the queued email even while the social version stays scheduled.")),
    pytest.param("draft", STORY, True, marks=pytest.mark.variant(
        "Unscheduling must withdraw the approved email even when its source words are unchanged.")),
    pytest.param("scheduled", "The CSV release moved to next week.", False, marks=pytest.mark.variant(
        "Editing an email-only post must save without trying to schedule a social destination.")),
])
def test_changing_a_scheduled_calendar_post_withdraws_its_email(mailchimp, monkeypatch, status, text, social):
    store, transport = mailchimp
    clock = Clock()
    accounts.update(store, "mailchimp", {"live": True}, clock)
    slots = [{"accountId": add_account(store, Platform.X).id}] if social else []
    body = {"text": STORY, "date": "2026-12-18", "status": "draft", "slots": slots}
    post = calendar.save(store, None, body, clock)
    monkeypatch.setattr(routes_media_email, "_writer", lambda store: Newsletter())
    email = routes_media_email.post_version(store, clock, {}, {
        "kind": "post", "accountId": "mailchimp", "parentId": post["id"], "revision": post["revision"],
    })
    scheduled = calendar.save(store, post["id"], {
        **body, "status": "scheduled", "revision": post["revision"],
        "email": {"id": email["id"], "revision": email["revision"]},
    }, clock)
    assert scheduled["email"]["delivery"] == "queued"
    changed = calendar.save(store, post["id"], {
        **body, "status": status, "text": text, "revision": scheduled["revision"],
    }, clock)
    past = datetime.fromisoformat(scheduled["email"]["dueAt"]) + timedelta(minutes=1)
    delivery.reconcile(store, After((past - clock.now()).total_seconds() / 60))
    assert not transport.states
    assert changed["email"]["state"] == "awaiting_approval"
    assert changed["email"]["dueAt"] is None
    assert changed["email"].get("sourceChanged", False) is (text != STORY)
    [waiting] = review.review_data(store, clock)["emails"]
    assert waiting["id"] == email["id"] and waiting["note"]


def test_stats_are_read_from_the_tool_and_shown_on_the_calendar(mailchimp):
    store, transport = mailchimp
    accounts.update(store, "mailchimp", {"live": True}, Clock())
    draft = make_draft(store)
    approve(store, draft)
    assert delivery.refresh_stats(store, Clock(), draft.id)["openRate"] == pytest.approx(40 / 95, abs=1e-3)
    [post] = [p for p in calendar.read(store, Clock())["posts"] if p["kind"] == "email"]
    assert post["status"] == "sent" and post["title"] == "What shipped" and post["stat"] == "42% opened"
    assert post["slots"][0]["platform"] == "email"


def test_waiting_emails_are_in_the_morning_review(mailchimp):
    store, _ = mailchimp
    draft = make_draft(store)
    [waiting] = review.review_data(store, Clock())["emails"]
    assert waiting["id"] == draft.id and waiting["audienceName"] == "Readers" and waiting["sender"]["email"]
    delivery.decide(store, draft.id, {"action": "skip", "revision": draft.revision}, Clock())
    assert review.review_data(store, Clock())["emails"] == []
    assert all(p["kind"] != "email" for p in calendar.read(store, Clock())["posts"])


def test_the_email_routes_connect_draft_and_decide(api, monkeypatch):
    transport = FakeTransport(mailchimp_routes())
    monkeypatch.setattr(accounts, "transport_for", lambda cls: transport)
    monkeypatch.setattr(routes_media_support, "SystemClock", Clock)
    from brindle.daemon import routes_media_email
    monkeypatch.setattr(routes_media_email, "_writer", lambda store: Newsletter())
    with closing(MediaStore()) as store:
        store.set_switch(True)
        add_story(store, "release", STORY)
        voice.save(store, voice.Voice(audience="Readers", tone="Plain"), Clock())

    listing = api("GET", "/v1/media/email")
    assert_media_ok(listing)
    assert {p["key"] for p in listing.json()["providers"]} == set(REGISTRY)
    assert_media_ok(api("POST", "/v1/media/email/accounts", json={"provider": "mailchimp", "key": MC_KEY}))
    assert_media_ok(api("PUT", "/v1/media/email/accounts/mailchimp", json={
        "audienceId": "L1", "audienceName": "Readers", "senderName": "Acme", "senderEmail": "news@acme.test"}))
    assert api("POST", "/v1/media/email/accounts", json={"provider": "nope", "key": "x"}).status_code == 400
    made = api("POST", "/v1/media/email/drafts", json={"accountId": "mailchimp"})
    assert_media_ok(made)
    draft = made.json()
    path = f"/v1/media/email/drafts/{draft['id']}/decision"
    assert api("POST", path, json={"action": "approve", "revision": draft["revision"] + 1}).status_code == 409
    approved = api("POST", path, json={"action": "approve", "revision": draft["revision"]})
    assert_media_ok(approved)
    assert approved.json()["delivery"] == "previewed"
    assert api("POST", "/v1/media/email/providers/mailchimp/oauth/start", json={}).status_code == 400


def test_an_oauth_provider_answers_501_until_it_can_sign_in(api, monkeypatch):
    class Stub(MailchimpProvider):
        info = ProviderInfo("stub", "Stub", "stub", "Sign in")
        capabilities = Capabilities(True, False, False, AuthKind.OAUTH)

    monkeypatch.setitem(REGISTRY, "stub", Stub)
    response = api("POST", "/v1/media/email/providers/stub/oauth/start", json={})
    assert response.status_code == 501 and response.json()["error"]["code"] == "not_implemented"
