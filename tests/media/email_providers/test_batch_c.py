"""Documented API shapes for the Media campaign adapters in this batch."""

import json
from dataclasses import replace
from datetime import datetime
from urllib.parse import parse_qs, unquote, urlsplit

import pytest

from brindle.media.adapters import HttpResponse
from brindle.media.email import transport as email_transport
from brindle.media.email.providers import elasticemail
from brindle.media.email.providers.base import Credentials, ProviderError
from brindle.media.email.providers.customerio import CustomerIOProvider
from brindle.media.email.providers.elasticemail import ElasticEmailProvider
from brindle.media.email.providers.mailjet import MailjetProvider
from brindle.media.email.providers.moosend import MoosendProvider
from brindle.media.email.providers.omnisend import OmnisendProvider
from brindle.media.email.providers.sendgrid import SendGridProvider
from media.email_contract import AT, CONTENT, Case, FakeTransport, ok, run_contract

KEY = "fake-provider-key"
TEMPLATE_ID = "a" * 24


def customerio_case():
    state = "drafted"

    def schedule(entry):
        nonlocal state
        state = "scheduled"
        return newsletter(entry)

    def newsletter(_):
        return ok({"newsletter": {"id": 100, "send_state": state, "content_ids": [8],
                                  "scheduled_at": int(AT.timestamp()) if state == "scheduled" else None}})

    return Case(CustomerIOProvider, f"eu:{KEY}:12", [
        ("GET", r"/segments$", ok({"segments": [{"id": 2, "name": "Readers"}]})),
        ("POST", r"/newsletters$", newsletter),
        ("GET", r"/newsletters/100$", newsletter),
        ("GET", r"/sender_identities$", ok({"sender_identities": [{"email": "hello@acme.test", "id": 9}]})),
        ("PUT", r"/newsletters/100/contents/8$", ok()),
        ("DELETE", r"/newsletters/100$", ok(status=204)),
        ("POST", r"/newsletters/100/send$", ok()),
        ("POST", r"/newsletters/100/schedule$", schedule),
        ("GET", r"/newsletters/100/metrics\?type=email$", ok({"metric": {"series": {
            "sent": [20, 4], "delivered": [19, 4], "opened": [9, 1], "clicked": [5, 1],
            "bounced": [1, 0], "unsubscribed": [1, 0],
        }, "type": "email"}})),
    ], "2", ["2"], auth_key=KEY)


def sendgrid_case():
    state = "draft"

    def create(_):
        nonlocal state
        state = "draft"
        return ok({"id": "send-1", "status": state}, 201)

    def dispatch(entry):
        nonlocal state
        state = "triggered" if entry["json"]["send_at"] == "now" else "scheduled"
        return ok({"id": "send-1", "status": state})

    return Case(SendGridProvider, f"{KEY}:7", [
        ("GET", r"/marketing/lists$", ok({"result": [{"id": "list-1", "name": "Readers", "contact_count": 10}]})),
        ("GET", r"/marketing/segments/2\.0$", ok({"results": [{"id": "seg-1", "name": "Buyers"}]})),
        ("POST", r"/marketing/singlesends$", create),
        ("GET", r"/marketing/singlesends/send-1$", lambda _: ok({
            "id": "send-1", "status": state, "send_at": AT.isoformat() if state == "scheduled" else None,
        })),
        ("GET", r"/verified_senders$", ok({"results": [{
            "id": 4, "from_email": "news@acme.test", "reply_to": "hello@acme.test", "verified": True,
        }]})),
        ("PATCH", r"/marketing/singlesends/send-1$", ok()),
        ("DELETE", r"/marketing/singlesends/send-1$", ok(status=204)),
        ("PUT", r"/marketing/singlesends/send-1/schedule$", dispatch),
        ("GET", r"/marketing/stats/singlesends/send-1\?aggregated_by=total$", ok({"results": [{
            "stats": {"requests": 15, "delivered": 14, "bounces": 1, "unique_opens": 9, "unique_clicks": 3,
                      "opens": 11, "clicks": 5, "unsubscribes": 2},
        }]})),
    ], "list-1", ["list-1", "segment:seg-1"], auth_key=KEY)


def omnisend_case():
    strategy = "immediate"
    scheduled = False

    def settings(entry):
        nonlocal strategy
        strategy = entry["json"]["sendingSettings"]["strategy"]
        return ok()

    def dispatch(_):
        nonlocal scheduled
        scheduled = strategy == "scheduled"
        return ok(status=204)

    def campaign(_):
        return ok({"id": "campaign-1", "status": "scheduled" if scheduled else "draft",
                   "sendingSettings": {"scheduledAt": AT.isoformat()} if scheduled else {},
                   "content": {"email": {"contentID": "content-1"}}})

    return Case(OmnisendProvider, f"{KEY}:{TEMPLATE_ID}", [
        ("GET", r"/segments\?limit=50$", ok({"segments": [{"id": "seg-1", "name": "Readers", "status": "ready"}],
                                              "paging": {"hasMore": True, "cursors": {"after": "next/="}}})),
        ("GET", r"/segments\?after=next%2F%3D$", ok({
            "segments": [{"id": "seg-2", "name": "VIPs", "status": "ready"},
                         {"id": "skip-me", "name": "Old", "status": "archived"}],
            "paging": {"hasMore": False},
        })),
        ("POST", r"/campaigns$", campaign),
        ("GET", r"/campaigns/campaign-1$", campaign),
        ("POST", r"/email-templates/import$", ok({"id": "import-1"}, 201)),
        ("GET", r"/email-templates/import-1$", ok({"id": "import-1", "generalSettings": {"content": {"width": "600px"}},
                                                  "sections": [{"rows": [{"columns": [{"blocks": [
                                                      {"type": "text", "text": CONTENT.html},
                                                  ]}]}]}]})),
        ("PUT", r"/email-content/content-1$", ok()),
        ("DELETE", r"/campaigns/campaign-1$", ok(status=204)),
        ("PATCH", r"/campaigns/campaign-1$", settings),
        ("POST", r"/campaigns/campaign-1/send$", dispatch),
    ], "seg-1", ["seg-1", "seg-2"], auth_key=KEY)


def mailjet_envelope(*rows):
    return ok({"Count": len(rows), "Data": list(rows), "Total": len(rows)})


def mailjet_case():
    scheduled = None

    def schedule(entry):
        nonlocal scheduled
        scheduled = entry["json"]["Date"]
        return mailjet_envelope({"Date": scheduled, "Status": "Programmed"})

    return Case(MailjetProvider, f"public:{KEY}", [
        ("GET", r"/contactslist\?Limit=100&Offset=0$", mailjet_envelope(
            {"ID": 31, "Name": "Readers", "SubscriberCount": 33, "IsDeleted": False})),
        ("GET", r"/contactfilter\?Limit=100&Offset=0$", mailjet_envelope({"ID": 42, "Name": "Buyers"})),
        ("POST", r"/campaigndraft$", mailjet_envelope({"ID": 71, "Status": ""})),
        ("GET", r"/campaigndraft/71$", lambda _: mailjet_envelope({
            "ID": 71, "CampaignID": 72, "Status": "Programmed" if scheduled else "",
        })),
        ("POST", r"/campaigndraft/71/detailcontent$", mailjet_envelope(
            {"Html-part": CONTENT.html, "Text-part": CONTENT.text})),
        ("POST", r"/campaigndraft/71/send$", mailjet_envelope({"Status": "Programmed"})),
        ("POST", r"/campaigndraft/71/schedule$", schedule),
        ("GET", r"/campaigndraft/71/schedule$", lambda _: mailjet_envelope({
            "Date": scheduled, "Status": "Programmed",
        })),
        ("GET", r"/statcounters\?SourceId=72&CounterSource=Campaign&CounterTiming=Message&CounterResolution=Lifetime$",
         mailjet_envelope({"MessageSentCount": 15, "MessageOpenedCount": 8, "MessageClickedCount": 3,
                           "MessageHardBouncedCount": 5, "MessageSoftBouncedCount": 0, "MessageUnsubscribedCount": 2})),
    ], "31", ["31"], auth_key=KEY, discard_supported=False)


def elastic_case():
    campaigns = {}
    templates = {}

    def campaign_name(entry):
        return unquote(urlsplit(entry["url"]).path.rsplit("/", 1)[1])

    def write_campaign(entry):
        row = entry["json"]
        campaigns[row["Name"]] = row
        return ok(row, 201 if entry["method"] == "POST" else 200)

    def delete_campaign(entry):
        del campaigns[campaign_name(entry)]
        return ok(status=204)

    def write_template(entry):
        row = entry["json"]
        templates[row["Name"]] = row
        return ok(row, 201 if entry["method"] == "POST" else 200)

    def read_template(entry):
        row = templates.get(campaign_name(entry))
        return ok(row) if row is not None else ok({"Error": "Template not found"}, 404)

    return Case(ElasticEmailProvider, KEY, [
        ("GET", r"/lists\?limit=100&offset=0$", HttpResponse(200, items=[
            {"ListName": "Weekly readers", "PublicListID": "list-1"},
        ])),
        ("GET", r"/segments\?limit=100&offset=0$", HttpResponse(200, items=[{"Name": "Buyers / R&D"}])),
        ("POST", r"/campaigns$", write_campaign),
        ("GET", r"/campaigns/[^/]+$", lambda entry: ok(campaigns[campaign_name(entry)])),
        ("PUT", r"/campaigns/[^/]+$", write_campaign),
        ("DELETE", r"/campaigns/[^/]+$", delete_campaign),
        ("GET", r"/templates/[^/]+$", read_template),
        ("POST", r"/templates$", write_template),
        ("PUT", r"/templates/[^/]+$", write_template),
    ], "list:Weekly readers", ["list:Weekly readers", "segment:Buyers / R&D"])


def moosend_envelope(context=None):
    return ok({"Code": 0, "Error": None, "Context": context})


def moosend_case():
    return Case(MoosendProvider, KEY, [
        ("GET", r"/lists/1/100\.json\?", moosend_envelope({
            "Paging": {"TotalPageCount": 1}, "MailingLists": [{"ID": "list-1", "Name": "Readers", "ActiveMemberCount": 50}],
        })),
        ("GET", r"/lists/list-1/segments\.json\?", moosend_envelope({"Segments": [{"ID": 27, "Name": "Buyers"}]})),
        ("POST", r"/campaigns/create\.json\?", moosend_envelope("campaign-1")),
        ("GET", r"/campaigns/campaign-1/view\.json\?", moosend_envelope({"Status": 0})),
        ("POST", r"/campaigns/campaign-1/update\.json\?", moosend_envelope()),
        ("DELETE", r"/campaigns/campaign-1/delete\.json\?", moosend_envelope()),
        ("POST", r"/campaigns/campaign-1/send\.json\?", moosend_envelope()),
        ("GET", r"/campaigns/campaign-1/view-summary\.json\?", moosend_envelope({
            "Sent": 50, "TotalBounces": 10, "UniqueOpens": 20, "TotalOpens": 55, "UniqueLinkClicks": 8,
            "TotalUnsubscribes": 2,
        })),
    ], "list-1", ["list-1"], auth_query="apikey")


@pytest.mark.parametrize("make_case", [
    omnisend_case, customerio_case, sendgrid_case, mailjet_case, moosend_case, elastic_case,
])
def test_provider_contract(make_case, monkeypatch):
    case = make_case()
    if case.cls is ElasticEmailProvider:
        monkeypatch.setattr(elasticemail, "datetime", BeforeDelivery)
    run_contract(case)


class BeforeDelivery(datetime):
    @classmethod
    def now(cls, tz=None):
        return AT.replace(day=19).astimezone(tz)


def _connected(case):
    transport = FakeTransport(case.routes)
    return case.cls(transport, Credentials(case.secret), dry_run=False), transport


def test_omnisend_copies_imported_html_to_campaign_design():
    provider, transport = _connected(omnisend_case())
    ref = provider.create_campaign(CONTENT, "seg-2")
    attached = provider.finish_content(ref, CONTENT)
    provider.finish_content(attached, CONTENT)
    [imported] = transport.calls("POST", "/email-templates/import$")
    assert imported["json"]["html"] == CONTENT.html
    [first, repeated] = transport.calls("PUT", "/email-content/content-1$")
    assert first["json"] == repeated["json"]
    assert first["json"]["sections"][0]["rows"][0]["columns"][0]["blocks"][0]["text"] == CONTENT.html


@pytest.mark.variant("Customer.io must preserve the EU host, target segment and subscription topic when updating the default variant.")
def test_customerio_creates_scoped_eu_draft_then_updates_default_variant():
    provider, transport = _connected(customerio_case())
    ref = provider.create_campaign(CONTENT, "2")
    provider.finish_content(ref, CONTENT)
    [create] = transport.calls("POST", "/newsletters$")
    [variant] = transport.calls("PUT", "/newsletters/100/contents/8$")
    assert urlsplit(create["url"]).hostname == "api-eu.customer.io"
    assert create["json"]["recipients"] == {"and": [{"or": [{"segment": {"id": 2}}]}]}
    assert create["json"]["subscription_topic_id"] == 12
    assert variant["json"]["body"] == CONTENT.html
    assert variant["json"]["reply_to_id"] == 9
    assert provider.read_stats(ref).opens == 10


def test_sendgrid_targets_segment_and_uses_verified_sender_with_unsubscribe_group():
    provider, transport = _connected(sendgrid_case())
    ref = provider.finish_content(provider.create_campaign(CONTENT, "segment:seg-1"), CONTENT)
    [create] = transport.calls("POST", "/singlesends$")
    [update] = transport.calls("PATCH", "/singlesends/send-1$")
    assert create["json"]["send_to"] == {"segment_ids": ["seg-1"]}
    assert update["json"]["email_config"]["sender_id"] == 4
    assert update["json"]["email_config"]["suppression_group_id"] == 7
    assert provider.read_stats(ref).clicks == 3


def test_mailjet_targets_list_segment_and_updates_draft_parts():
    provider, transport = _connected(mailjet_case())
    chosen = provider.list_audiences()[0]
    ref = provider.create_campaign(CONTENT, chosen.id, chosen.segments[0].id)
    provider.finish_content(ref, CONTENT)
    [create] = transport.calls("POST", "/campaigndraft$")
    [body] = transport.calls("POST", "/detailcontent$")
    assert (create["json"]["ContactsListID"], create["json"]["SegmentationID"]) == (31, 42)
    assert body["json"] == {"Html-part": CONTENT.html, "Text-part": CONTENT.text}
    stats = provider.read_stats(ref)
    assert (stats.sent, stats.delivered, stats.bounces) == (20, 15, 5)


@pytest.mark.variant("Elastic Email returns audience arrays and must reuse a campaign template when scheduling a revised HTML upload.")
def test_elastic_email_decodes_wire_audiences_and_schedules_the_uploaded_template(monkeypatch):
    case = elastic_case()
    fake = FakeTransport(case.routes)

    class FakeResponse:
        def __init__(self, response):
            self.status = response.status
            self.payload = response.items if response.items is not None else response.body

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def read(self, size):
            return json.dumps(self.payload).encode()

        def getheaders(self):
            return []

    class FakeConnection:
        def __init__(self, host, *args, **kwargs):
            self.host = host

        def request(self, method, path, body, headers):
            result = fake.request(method, f"https://{self.host}{path}", headers=headers,
                                  json=json.loads(body) if body is not None else None)
            self.response = FakeResponse(result)

        def getresponse(self):
            return self.response

        def close(self):
            pass

    monkeypatch.setattr(elasticemail, "datetime", BeforeDelivery)
    monkeypatch.setattr(email_transport.http.client, "HTTPSConnection", FakeConnection)
    provider = case.cls(email_transport.HttpsTransport(case.cls.host_ok), Credentials(case.secret), dry_run=False)
    _, segment = provider.list_audiences()
    content = replace(CONTENT, name="Weekly update / R&D")
    ref = provider.create_campaign(content, segment.id)
    assert provider.read_status(ref).state == "draft"
    # A repeated upload updates the existing, campaign-scoped template.
    provider.finish_content(ref, content)
    provider.finish_content(ref, replace(content, html="<p>Revised</p>"))
    provider.schedule(ref, AT)
    assert provider.read_status(ref).at == AT
    [created] = fake.calls("POST", "/templates$")
    [updated] = fake.calls("PUT", "/templates/")
    assert updated["json"]["Body"][0]["Content"] == "<p>Revised</p>"
    [active] = [call for call in fake.calls("PUT", "/campaigns/") if call["json"]["Status"] == "Active"]
    assert active["json"]["Recipients"] == {"SegmentNames": ["Buyers / R&D"]}
    assert active["json"]["Content"][0]["TemplateName"] == created["json"]["Name"]
    assert active["json"]["Options"] == {"ScheduleFor": "2026-12-20T09:07:00Z", "SendAtLocalTime": False}
    assert "/" not in ref.campaign_id
    assert fake.unmatched == []


def test_moosend_rejects_http_success_with_api_error_and_redacts_query_key():
    case = replace(moosend_case(), secret="query+secret&more")
    provider, transport = _connected(case)
    ref = provider.create_campaign(CONTENT, "list-1", "27")
    provider.finish_content(ref, CONTENT)
    transport.routes.insert(0, ("POST", r"/send\.json\?", ok({
        "Code": 429, "Error": case.secret, "Context": None,
    })))
    with pytest.raises(ProviderError) as failed:
        provider.send_now(ref)
    assert failed.value.code == "rate_limited"
    assert case.secret not in failed.value.message
    [request] = transport.calls("POST", r"/send\.json\?")
    assert parse_qs(urlsplit(request["url"]).query) == {"apikey": [case.secret]}
    [updated] = transport.calls("POST", r"/update\.json\?")
    assert updated["json"]["MailingLists"] == [{"MailingListID": "list-1", "SegmentID": "27"}]
