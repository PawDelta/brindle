"""Exercise the batch D providers' documented JSON with fake transports."""

import base64
import http.client
from contextlib import nullcontext
from dataclasses import replace
from datetime import datetime
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit
from uuid import UUID

import pytest
from media.email_contract import AT, CONTENT, Case, FakeTransport, ok, run_contract
from media.media_fixtures import Clock, media_store  # noqa: F401

from brindle.daemon.routes_media_email import post_account
from brindle.media.email import accounts
from brindle.media.email.providers.base import CampaignRef, Credentials, ProviderError
from brindle.media.email.providers.dotdigital import DotdigitalProvider
from brindle.media.email.providers.iterable import IterableProvider
from brindle.media.email.providers.listmonk import ListmonkProvider
from brindle.media.email.providers.mautic import MauticProvider
from brindle.media.email.transport import HttpsTransport

URL = "https://news.example.com/listmonk"
KEY = "brindle-api:draft-only-fake-key"
LISTS = {"data": {"results": [{"id": 7, "name": "Readers", "subscriber_count": 3}],
                  "total": 1, "per_page": 1, "page": 1}}


def test_listmonk_campaign_contract():
    campaigns = {}
    revision = replace(CONTENT, html="<p>Show {{ .Subscriber.Email }} literally</p>" + ListmonkProvider.unsubscribe_html,
                       text=CONTENT.text + "\n" + ListmonkProvider.unsubscribe_text)

    def campaign_id(request):
        return int(urlsplit(request["url"]).path.split("/")[4])

    def read(state):
        return ok({"data": {**state, "lists": [{"id": number, "name": "Readers"} for number in state["lists"]]}})

    def create(request):
        data = request["json"]
        assert not data["body"] and not data["altbody"]
        number = len(campaigns) + 10
        campaigns[number] = {**data, "id": number, "status": "draft", "send_at": None, "started_at": None}
        return read(campaigns[number])

    def update(request):
        state = campaigns[campaign_id(request)]
        state.update(request["json"])
        return read(state)

    def status(request):
        state = campaigns[campaign_id(request)]
        requested = request["json"]["status"]
        assert state["status"] == "draft" and state["body"] and state["lists"] == [7]
        assert (requested == "scheduled") == (state["send_at"] is not None)
        return update(request)

    routes = [
        ("GET", r"/api/lists\?status=active&per_page=all$", ok(LISTS)),
        ("POST", r"/api/campaigns$", create),
        ("GET", r"/api/campaigns/\d+$", lambda req: read(campaigns[campaign_id(req)])),
        ("PUT", r"/api/campaigns/\d+$", update),
        ("PUT", r"/api/campaigns/\d+/status$", status),
        ("DELETE", r"/api/campaigns/\d+$", lambda req: ok({"data": bool(campaigns.pop(campaign_id(req)))})),
    ]
    transport = run_contract(Case(ListmonkProvider, KEY, routes, "7", ["7"], base_url=URL,
                                  fail_with=lambda _, message: {"message": message}))
    assert sorted(state["status"] for state in campaigns.values()) == ["running", "scheduled"]
    live = ListmonkProvider(transport, Credentials(KEY, base_url=URL), dry_run=False)
    draft = live.create_campaign(revision, "7")
    live.finish_content(draft, revision)
    planned = live.schedule(draft, AT.replace(microsecond=1))
    saved = campaigns[int(draft.campaign_id)]
    assert planned.at == AT.replace(second=1)
    assert saved["body"] == '<p>Show {{ "{{" }} .Subscriber.Email }} literally</p>' + live.unsubscribe_html
    assert saved["altbody"] == revision.text and saved["headers"] == [{"Reply-To": CONTENT.sender.reply_to}]
    with pytest.raises(ProviderError) as failed:
        live.discard(draft)
    assert failed.value.code == "not_ready" and int(draft.campaign_id) in campaigns


@pytest.mark.variant("Listmonk installations using the same key must keep separate campaign identities and default to preview.")
def test_listmonk_connection_keeps_installations_separate(media_store, monkeypatch):
    routes = [
        ("GET", r"^https://news\.example\.com/listmonk/api/lists\?", ok(LISTS)),
        ("GET", r"^https://news\.example\.org/api/lists\?", ok(LISTS)),
        ("POST", r"^https://news\.example\.com/listmonk/api/campaigns$", ok({"data": {"id": 3}})),
    ]
    transport = FakeTransport(routes)
    monkeypatch.setattr(accounts, "transport_for", lambda provider: transport)
    body = {"provider": "listmonk", "key": KEY}
    first = post_account(media_store, Clock(), {}, {**body, "baseUrl": URL + "/"})
    second = post_account(media_store, Clock(), {}, {**body, "baseUrl": "https://news.example.org"})
    assert first["id"] != second["id"]
    assert not first["live"] and not second["live"]
    accounts.update(media_store, first["id"], {"senderName": "Acme", "senderEmail": "news@acme.test", "live": True}, Clock())
    provider, _ = accounts.provider_for(media_store, first["id"], live=True)
    other, _ = accounts.provider_for(media_store, second["id"], live=True)
    assert provider.list_audiences()[0].size == 3
    campaign = provider.create_campaign(CONTENT, "7")
    with pytest.raises(ProviderError) as failed:
        other.read_status(campaign)
    assert failed.value.code == "other_account" and transport.unmatched == []


@pytest.mark.parametrize("url", ["http://news.example.com", "https://192.168.1.10"])
def test_self_hosted_email_requires_a_public_https_installation(url):
    with pytest.raises(ProviderError) as failed:
        Credentials(KEY, base_url=url)
    assert failed.value.code == "invalid"


@pytest.mark.variant("An IPv6 HTTPS URL must keep all address segments and decode a top-level JSON array.")
def test_email_transport_keeps_the_full_ipv6_address_and_json_array(monkeypatch):
    host = "2606:4700:4700::1111"

    def request(connection, *_args):
        assert (connection.host, connection.port) == (host, 443)

    reply = SimpleNamespace(status=200, read=lambda _: b'[{"id": 7}]', getheaders=lambda: [])

    monkeypatch.setattr(http.client.HTTPSConnection, "request", request)
    monkeypatch.setattr(http.client.HTTPSConnection, "getresponse", lambda _: nullcontext(reply))
    result = HttpsTransport(lambda value: value == host).request("GET", f"https://[{host}]/api", headers={}, json=None)
    assert result.items == [{"id": 7}]


def test_listmonk_does_not_arm_a_draft_without_the_requested_time():
    draft = ok({"data": {"id": 3, "status": "draft", "name": CONTENT.name, "subject": CONTENT.subject,
                         "body": CONTENT.html, "lists": [{"id": 7, "name": "Readers"}], "send_at": None}})
    transport = FakeTransport([("GET", r"/api/campaigns/3$", draft), ("PUT", r"/api/campaigns/3$", draft)])
    provider = ListmonkProvider(transport, Credentials(KEY, base_url=URL), dry_run=False)
    ref = CampaignRef("listmonk", "3", extra={"audience": "7", "connection": provider.connection_id()})
    with pytest.raises(ProviderError) as failed:
        provider.schedule(ref, AT)
    assert failed.value.code == "not_ready" and transport.unmatched == []


def test_mautic_segment_campaign_contract():
    emails = {}
    new_id = iter(range(1, 10))

    def number(request):
        return int(urlsplit(request["url"]).path.split("/")[3])

    def list_segments(request):
        segment = 7 if request["url"].endswith("start=0") else 8
        return ok({"total": 2, "lists": {str(segment): {"id": segment, "name": "Readers", "isPublished": True}}})

    def create(request):
        key = next(new_id)
        data = request["json"]
        assert not data.get("customHtml") and data["isPublished"] is False
        emails[key] = {**data, "id": key, "sentCount": 0, "publishUp": None, "publishDown": None}
        return ok({"email": emails[key]}, 201)

    def edit(request):
        email = emails[number(request)]
        email.update(request["json"])
        return ok({"email": dict(email)})

    def send(request):
        email = emails[number(request)]
        assert email["isPublished"] is True and email["publishUp"] is None and email["publishDown"] is None
        assert email["lists"] == [7] and email["customHtml"] == CONTENT.html
        email["sentCount"] = 4
        return ok({"success": 1, "sentCount": 4, "failedRecipients": 0})

    routes = [
        ("GET", r"/api/segments\?", list_segments),
        ("POST", r"/api/emails/new$", create),
        ("GET", r"/api/emails/\d+$", lambda req: ok({"email": emails[number(req)]})),
        ("PATCH", r"/api/emails/\d+/edit$", edit),
        ("DELETE", r"/api/emails/\d+/delete$", lambda req: ok({"email": emails.pop(number(req))})),
        ("POST", r"/api/emails/\d+/send$", send),
    ]
    run_contract(Case(MauticProvider, "brindle:mautic-fake-key", routes, "7", ["7", "8"],
                      base_url="https://mautic.example.com"))
    (sent,) = emails.values()
    assert sent["sentCount"] == 4 and sent["replyToAddress"] == CONTENT.sender.reply_to


def test_mautic_connection_preserves_spaces_in_basic_password(media_store, monkeypatch):
    secret = "brindle:fake key "

    def segments(request):
        scheme, value = request["headers"]["Authorization"].split(" ", 1)
        if scheme != "Basic" or base64.b64decode(value).decode() != secret:
            return ok(status=401)
        return ok({"total": 1, "lists": [{"id": 7, "name": "Readers"}]})

    transport = FakeTransport([("GET", r"/api/segments\?", segments)])
    monkeypatch.setattr(accounts, "transport_for", lambda provider: transport)
    account = post_account(media_store, Clock(), {}, {
        "provider": "mautic", "key": secret, "baseUrl": "https://mautic.example.com",
    })
    provider, _ = accounts.provider_for(media_store, account["id"])
    assert [audience.id for audience in provider.list_audiences()] == ["7"]


def test_mautic_refuses_content_that_would_expand_contact_tokens():
    draft = {"id": 3, "isPublished": False, "publishUp": None, "publishDown": None, "sentCount": 0}
    transport = FakeTransport([
        ("GET", r"/api/emails/3$", ok({"email": draft})),
        ("PATCH", r"/api/emails/3/edit$", ok({"email": draft})),
    ])
    provider = MauticProvider(transport, Credentials("brindle:fake-key", base_url="https://mautic.example.com"), dry_run=False)
    ref = CampaignRef("mautic", "3", extra={"audience": "7", "connection": provider.connection_id()})
    contents = replace(CONTENT, html=f"<p>Show {{contactfield=email}} literally</p>{provider.unsubscribe_html}")
    with pytest.raises(ProviderError) as failed:
        provider.finish_content(ref, contents)
    assert failed.value.code == "invalid"


def test_mautic_partial_send_cannot_be_reported_as_sent():
    draft = {"id": 3, "isPublished": False, "publishUp": None, "sentCount": 0, "customHtml": CONTENT.html}
    transport = FakeTransport([
        ("GET", r"/api/emails/3$", ok({"email": draft})),
        ("PATCH", r"/api/emails/3/edit$", ok({"email": {**draft, "isPublished": True, "lists": [{"id": 7}]}})),
        ("POST", r"/api/emails/3/send$", ok({"success": 1, "sentCount": 1, "failedRecipients": 1})),
    ])
    provider = MauticProvider(transport, Credentials("brindle:fake-key", base_url="https://mautic.example.com"), dry_run=False)
    ref = CampaignRef("mautic", "3", extra={"audience": "7", "connection": provider.connection_id()})
    with pytest.raises(ProviderError) as failed:
        provider.send_now(ref)
    assert failed.value.code == "unconfirmed" and transport.unmatched == []


def test_mautic_refused_send_restores_the_draft_for_a_second_approval():
    email = {"id": 3, "isPublished": False, "publishUp": None, "publishDown": None, "sentCount": 0,
             "customHtml": CONTENT.html, "lists": [{"id": 7}]}
    attempts = iter([ok(status=429), ok({"success": 1, "sentCount": 1, "failedRecipients": 0})])

    def patch(request):
        email["isPublished"] = request["json"]["isPublished"]
        return ok({"email": dict(email)})

    def send(_):
        assert email["isPublished"] and email["publishUp"] is None and email["publishDown"] is None
        return next(attempts)

    transport = FakeTransport([
        ("GET", r"/api/emails/3$", lambda _: ok({"email": dict(email)})),
        ("PATCH", r"/api/emails/3/edit$", patch),
        ("POST", r"/api/emails/3/send$", send),
    ])
    provider = MauticProvider(transport, Credentials("brindle:fake-key", base_url="https://mautic.example.com"), dry_run=False)
    ref = CampaignRef("mautic", "3", extra={"audience": "7", "connection": provider.connection_id()})
    with pytest.raises(ProviderError) as failed:
        provider.send_now(ref)
    assert failed.value.code == "rate_limited" and provider.read_status(ref).state == "draft"
    assert provider.send_now(ref).status == "sent" and not transport.unmatched


def test_mautic_cannot_confirm_a_refused_send_if_restoring_the_draft_fails():
    draft = {"id": 3, "isPublished": False, "publishUp": None, "publishDown": None, "sentCount": 0,
             "customHtml": CONTENT.html, "lists": [7]}

    def patch(request):
        if request["json"]["isPublished"]:
            return ok({"email": {**draft, "isPublished": True}})
        return ok(status=503)

    transport = FakeTransport([
        ("GET", r"/api/emails/3$", ok({"email": draft})),
        ("PATCH", r"/api/emails/3/edit$", patch),
        ("POST", r"/api/emails/3/send$", ok(status=429)),
    ])
    provider = MauticProvider(transport, Credentials("brindle:fake-key", base_url="https://mautic.example.com"), dry_run=False)
    ref = CampaignRef("mautic", "3", extra={"audience": "7", "connection": provider.connection_id()})
    with pytest.raises(ProviderError) as failed:
        provider.send_now(ref)
    assert failed.value.code == "unconfirmed"


ITERABLE_URL = "https://api.iterable.com"
ITERABLE_KEY = "iterable-fake-server-key"


def test_iterable_blast_contract_applies_global_suppression():
    bases, campaigns, content_by_template = {}, {}, {}
    list_rows = [
        {"id": 7, "name": "Readers", "listType": "Standard"},
        {"id": 8, "name": "Global exclusions", "listType": "Suppression", "isGlobalSuppressionEnabled": True},
        {"id": 9, "name": "Other exclusions", "listType": "Suppression", "isGlobalSuppressionEnabled": False},
    ]
    ids = iter(range(10, 40))

    def create_template(request):
        template = request["json"]
        assert template["messageTypeId"] == 42 and CONTENT.html not in template["html"]
        bases[template["clientTemplateId"]] = next(ids)
        return ok({"code": "Success", "msg": "Template created"})

    def lookup_template(request):
        client_ids = parse_qs(urlsplit(request["url"]).query)["clientTemplateId"]
        return ok({"templates": [{"templateId": bases[client_id]} for client_id in client_ids]})

    def create_campaign(request):
        data = request["json"]
        number = next(ids)
        state = "Ready" if data.get("scheduleSend") is False else "Running"
        campaigns[number] = {"id": number, "campaignState": state, "templateId": next(ids), "messageMedium": "Email",
                             "listIds": data["listIds"], "suppressionListIds": data.get("suppressionListIds", [])}
        return ok({"campaignId": number})

    def lookup_campaign(request):
        number = int(urlsplit(request["url"]).path.split("/")[3])
        return campaigns[number]

    def edit(request):
        data = request["json"]
        assert data["templateId"] not in bases.values()
        content_by_template[data["templateId"]] = data["html"]
        return ok({"code": "Success", "msg": "Template updated"})

    def archive(request):
        for number in request["json"]["campaignIds"]:
            assert campaigns[number]["campaignState"] == "Ready"
            campaigns[number]["campaignState"] = "Archived"
        return ok()

    def dispatch(request):
        campaign = lookup_campaign(request)
        assert campaign["campaignState"] == "Ready" and content_by_template[campaign["templateId"]] == CONTENT.html
        assert campaign["listIds"] == [7] and campaign["suppressionListIds"] == [8]
        if urlsplit(request["url"]).path.endswith("/schedule"):
            at = datetime.fromisoformat(request["json"]["sendAt"])
            campaign.update(campaignState="Scheduled", startAt=int(at.timestamp() * 1000))
        else:
            campaign["campaignState"] = "Running"
        return ok({"success": True, "messageId": "12345"})

    routes = [
        ("GET", r"/api/lists$", ok({"lists": list_rows})),
        ("GET", r"/api/channels$", ok({"channels": [{"id": 4, "channelType": "Marketing", "messageMedium": "Email"},
                                                    {"id": 5, "channelType": "Transactional", "messageMedium": "Email"}]})),
        ("GET", r"/api/messageTypes$", ok({"messageTypes": [{"id": 42, "channelId": 4}, {"id": 43, "channelId": 5}]})),
        ("POST", r"/api/templates/email/upsert$", create_template),
        ("GET", r"/api/templates/getByClientTemplateId\?", lookup_template),
        ("POST", r"/api/campaigns/create$", create_campaign),
        ("GET", r"/api/campaigns/\d+$", lambda req: ok(dict(lookup_campaign(req)))),
        ("POST", r"/api/templates/email/update$", edit),
        ("POST", r"/api/templates/bulkDelete$", ok()),
        ("POST", r"/api/campaigns/archive$", archive),
        ("POST", r"/api/campaigns/\d+/(send|schedule)$", dispatch),
    ]
    run_contract(Case(IterableProvider, ITERABLE_KEY, routes, "7", ["7"], base_url=ITERABLE_URL,
                      discarded=lambda ref: campaigns[int(ref.campaign_id)]["campaignState"] == "Archived"))
    assert sorted(campaign["campaignState"] for campaign in campaigns.values()) == ["Archived", "Running", "Scheduled"]


def test_iterable_refuses_a_draft_when_suppression_metadata_is_missing():
    lists = {"lists": [{"id": 7, "name": "Readers", "listType": "Standard"},
                       {"id": 8, "name": "Exclusions", "listType": "Suppression"}]}
    transport = FakeTransport([("GET", r"/api/lists$", ok(lists))])
    provider = IterableProvider(transport, Credentials(ITERABLE_KEY, base_url=ITERABLE_URL), dry_run=False)
    with pytest.raises(ProviderError) as failed:
        provider.create_campaign(CONTENT, "7")
    assert failed.value.code == "not_ready" and transport.unmatched == []


def test_iterable_projects_sharing_a_data_center_keep_separate_drafts():
    transport = FakeTransport()
    first = IterableProvider(transport, Credentials(ITERABLE_KEY, base_url=ITERABLE_URL), dry_run=False)
    second = IterableProvider(transport, Credentials("other-project-key", base_url=ITERABLE_URL), dry_run=False)
    assert first.account_id() != second.account_id()
    ref = CampaignRef("iterable", "3", extra={"connection": first.connection_id()})
    with pytest.raises(ProviderError) as failed:
        second.read_status(ref)
    assert failed.value.code == "other_account" and not transport.requests


def test_dotdigital_campaign_contract_recovers_schedule_by_campaign_id():
    campaigns = {}
    origin = "https://r2-api.dotdigital.com"
    secret = "public-api-user:fake-password"

    def create(request):
        fields = request["json"]
        assert CONTENT.html not in fields["htmlContent"]
        assert fields["fromAddress"]["email"] == CONTENT.sender.email
        assert fields["replyToAddress"] == CONTENT.sender.reply_to
        number = max(campaigns, default=0) + 1
        campaigns[number] = {**fields, "id": number, "status": "Unsent", "scheduledDate": None}
        return ok(dict(campaigns[number]))

    def get_campaign(request):
        number = int(urlsplit(request["url"]).path.split("/")[3])
        return campaigns[number]

    def update(request):
        campaign = get_campaign(request)
        campaign.update(request["json"])
        return ok(dict(campaign))

    def send(request):
        fields = request["json"]
        number = fields["campaignID"]
        campaign = campaigns[number]
        assert fields["addressBookIDs"] == [7]
        assert CONTENT.html in campaign["htmlContent"] and "https://$UNSUB$" in campaign["htmlContent"]
        assert campaign["scheduledDate"] is None and campaign["status"] == "Unsent"
        campaign["scheduledDate"] = fields.get("sendDate")
        status = "Scheduled" if campaign["scheduledDate"] else "Sending"
        if status == "Sending":
            campaign["status"] = status
        return ok({"id": str(UUID(int=number)), "campaignId": number, "addressBookIds": [7],
                   "contactIds": None, "sendDate": campaign["scheduledDate"], "status": status})

    def lists(request):
        query = parse_qs(urlsplit(request["url"]).query)
        return ok([] if "skip" in query else [{"id": 7, "name": "Readers", "contacts": 3, "visibility": "Private"}])

    def filtered(request):
        query = parse_qs(urlsplit(request["url"]).query)
        assert "~scheduledDateFrom" in query
        return ok([] if "skip" in query else [dict(row) for row in campaigns.values() if row["scheduledDate"]])

    routes = [
        ("GET", r"/v2/address-books\?", lists),
        ("GET", r"/v2/campaigns/filtered\?", filtered),
        ("GET", r"/v2/campaigns/\d+/with-details$", lambda req: ok(dict(get_campaign(req)))),
        ("POST", r"/v2/campaigns$", create),
        ("PUT", r"/v2/campaigns/\d+$", update),
        ("DELETE", r"/v2/campaigns/\d+$", lambda req: ok(campaigns.pop(get_campaign(req)["id"]))),
        ("POST", r"/v2/campaigns/send$", send),
    ]
    transport = run_contract(Case(DotdigitalProvider, secret, routes, "7", ["7"], base_url=origin))
    (scheduled,) = [row for row in campaigns.values() if row["scheduledDate"]]
    # A restarted Media process can recover from a lost send response using just the original campaign reference.
    provider = DotdigitalProvider(transport, Credentials(secret, base_url=origin), dry_run=False)
    ref = CampaignRef("dotdigital", str(scheduled["id"]), extra={"audience": "7", "connection": provider.connection_id()})
    status = provider.read_status(ref)
    assert status.state == "scheduled" and status.at == AT
    with pytest.raises(ProviderError) as refused:
        provider.discard(ref)
    assert refused.value.code == "not_ready" and scheduled["id"] in campaigns

    document = replace(CONTENT, html=f'<!doctype html><html><head><title>News</title></head>'
                                     f'<body style="margin:0">{CONTENT.html}{provider.unsubscribe_html}</body></html>')
    draft = provider.create_campaign(document, "7")
    provider.finish_content(draft, document)
    assert campaigns[int(draft.campaign_id)]["htmlContent"] == CONTENT.html + provider.unsubscribe_html


def test_dotdigital_does_not_confirm_a_schedule_if_the_service_sends_immediately():
    transport = FakeTransport([
        ("GET", r"/v2/campaigns/7/with-details$", ok({"id": 7, "type": "Standard", "status": "Unsent"})),
        ("GET", r"/v2/campaigns/filtered\?", ok([])),
        ("POST", r"/v2/campaigns/send$", ok({"id": str(UUID(int=7)), "campaignId": 7, "status": "Sending"})),
    ])
    provider = DotdigitalProvider(transport, Credentials("test:fake-key", base_url="https://r1-api.dotdigital.com"),
                                  dry_run=False)
    ref = CampaignRef("dotdigital", "7", extra={"audience": "2", "connection": provider.connection_id()})
    with pytest.raises(ProviderError) as failed:
        provider.schedule(ref, AT)
    assert failed.value.code == "unconfirmed" and not transport.unmatched


def test_dotdigital_api_users_on_the_same_region_get_separate_accounts(media_store, monkeypatch):
    def lists(request):
        if "skip" in parse_qs(urlsplit(request["url"]).query):
            return ok([])
        value = request["headers"]["Authorization"].removeprefix("Basic ")
        username = base64.b64decode(value).decode().partition(":")[0]
        return ok([{"id": 7, "name": username, "contacts": 3, "visibility": "Private"}])

    transport = FakeTransport([("GET", r"/v2/address-books\?", lists)])
    monkeypatch.setattr(accounts, "transport_for", lambda provider: transport)
    body = {"provider": "dotdigital", "baseUrl": "https://r2-api.dotdigital.com"}
    first = post_account(media_store, Clock(), {}, {**body, "key": "first:fake-password"})
    second = post_account(media_store, Clock(), {}, {**body, "key": "second:fake-password"})
    assert first["id"] != second["id"]
    for account, username in [(first, "first"), (second, "second")]:
        provider, _ = accounts.provider_for(media_store, account["id"])
        assert provider.list_audiences()[0].name == username
