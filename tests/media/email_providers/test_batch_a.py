from dataclasses import replace

import pytest

from brindle.media.email.providers.activecampaign import ActiveCampaignProvider
from brindle.media.email.providers.base import Credentials, ProviderError
from brindle.media.email.providers.brevo import BrevoProvider
from brindle.media.email.providers.hubspot import HubSpotProvider
from brindle.media.email.providers.mailerlite import MailerLiteProvider
from media.email_contract import AT, CONTENT, Case, FakeTransport, ok, run_contract

_MAILERLITE_EMAIL = {"subject": CONTENT.subject, "from": CONTENT.sender.email,
                    "from_name": CONTENT.sender.name, "reply_to": CONTENT.sender.reply_to}


def brevo():
    status = {"status": "draft"}

    def update(call):
        if "scheduledAt" in call["json"]:
            status.update(status="queued", scheduledAt=call["json"]["scheduledAt"])
        return ok(status=204)

    root = "/v3/emailCampaigns"
    item = root + "/1"
    return Case(BrevoProvider, "brevo-test-key", [
        ("GET", "/v3/contacts/lists", ok({"lists": [{"id": 42, "name": "Readers", "totalSubscribers": 100}]})),
        ("POST", root + "$", ok({"id": 1}, 201)),
        ("PUT", item + "$", update),
        ("GET", item + "$", lambda _: ok(status)),
        ("GET", item + r"\?statistics=globalStats$", ok({"statistics": {"globalStats": {
            "sent": 100, "delivered": 97, "hardBounces": 2, "softBounces": 1,
            "uniqueViews": 47, "clickers": 12, "unsubscriptions": 1,
        }}})),
        ("POST", item + "/sendNow$", ok(status=204)),
        ("DELETE", item + "$", ok(status=204)),
    ], "42", ["42"], fail_with=lambda _, detail: {"message": detail})


def mailerlite():
    state = {"status": "draft", "stats": {
        "sent": 100, "hard_bounces_count": 2, "soft_bounces_count": 1, "unique_opens_count": 47,
        "unique_clicks_count": 12, "unsubscribes_count": 1,
    }}

    def send(call):
        state["status"] = "ready" if call["json"]["delivery"] == "scheduled" else "sent"
        return ok({"data": state})

    root = "/api/campaigns"
    item = root + "/1"
    return Case(MailerLiteProvider, "mailerlite-test-key." + "a" * 900, [
        ("GET", r"/api/groups\?limit=100&page=1$", ok({
            "data": [{"id": "42", "name": "Readers", "active_count": 100}], "meta": {"last_page": 2},
        })),
        ("GET", r"/api/groups\?limit=100&page=2$", ok({
            "data": [{"id": "43", "name": "Members", "active_count": 60}], "meta": {"last_page": 2},
        })),
        ("GET", "/api/timezones$", ok({"data": [{"id": "9", "name": "Etc/UTC"}]})),
        ("POST", root + "$", ok({"data": {"id": "1"}}, 201)),
        ("GET", item + "$", lambda _: ok({"data": state})),
        ("PUT", item + "$", ok({"data": {"id": "1"}})),
        ("POST", item + "/schedule$", send),
        ("DELETE", item + "$", ok(status=204)),
    ], "42", ["42", "43"])


def hubspot():
    status = {"state": "DRAFT", "content": {"widgets": {
        "module-0-1-1": {"body": {"path": "@hubspot/rich_text", "html": "<p>Placeholder</p>"}},
        "preview_text": {"body": {"value": ""}},
    }}}

    def publish(_):
        status["state"] = "PUBLISHED" if status["sendOnPublish"] else "SCHEDULED"
        return ok(status=204)

    def update(call):
        status.update(call["json"])
        return ok(status)

    root = "/marketing/v3/emails"
    item = root + "/1"
    return Case(HubSpotProvider, "hubspot-test-token|3|4", [
        ("POST", "/crm/v3/lists/search$", ok({"lists": [{"listId": "42", "name": "Readers"}]})),
        ("POST", root + "$", ok({"id": "1"}, 201)),
        ("GET", item + "$", lambda _: ok(status)),
        ("GET", item + r"\?includeStats=true$", ok({"stats": {"counters": {
            "sent": 100, "delivered": 97, "bounce": 3, "open": 47, "click": 12, "unsubscribed": 1,
        }}})),
        ("PATCH", item + "$", update),
        ("POST", item + "/publish$", publish),
        ("DELETE", item + "$", ok(status=204)),
    ], "42", ["42"], wire_secret="hubspot-test-token")


def activecampaign():
    messages = []
    campaign = {"status": "0", "send_amt": "100", "hardbounces": "2", "softbounces": "1",
                "uniqueopens": "47", "subscriberclicks": "12", "unsubscribes": "1"}

    def attach(call):
        messages.append(call["json"]["campaignMessage"])
        return ok({"campaignMessage": messages[-1]}, 201)

    def enable(_):
        campaign["status"] = "1"
        return ok({"succeeded": 1})

    root = "/api/3"
    item = root + "/campaigns/1"
    return Case(ActiveCampaignProvider, "https://test.api-us1.com|activecampaign-test-key", [
        ("GET", root + "/lists", ok({"lists": [{"id": "42", "name": "Readers"}]})),
        ("POST", root + "/campaign$", ok({"id": 1})),
        ("GET", item + "$", lambda _: ok({"campaign": campaign})),
        ("PUT", item + "/edit$", ok({"id": 1})),
        ("GET", item + "/campaignMessages$", lambda _: ok({"campaignMessages": messages})),
        ("POST", root + "/messages$", ok({"message": {"id": "7"}}, 201)),
        ("PUT", root + "/messages/7$", ok({"message": {"id": "7"}})),
        ("POST", root + "/campaignMessages$", attach),
        ("PUT", item + "/enable$", enable),
        ("POST", item + "/finish$", ok()),
        ("DELETE", item + "$", ok()),
    ], "42", ["42"], wire_secret="activecampaign-test-key")


@pytest.mark.parametrize("case_factory", [hubspot, brevo, activecampaign, mailerlite])
def test_provider_contract(case_factory):
    run_contract(case_factory())


@pytest.mark.parametrize(("case_factory", "create_path", "create_body", "content_call", "content_body",
                          "send_call", "send_body"), [
    pytest.param(hubspot, "/marketing/v3/emails$", {
        "name": CONTENT.name, "subject": CONTENT.subject, "subcategory": "batch",
        "templatePath": "@hubspot/email/dnd/plain_text.html",
        "from": {"fromName": CONTENT.sender.name, "replyTo": CONTENT.sender.email,
                 "customReplyTo": CONTENT.sender.reply_to},
        "to": {"contactIlsLists": {"include": ["42"]}},
        "subscriptionDetails": {"subscriptionId": "3", "officeLocationId": "4"},
    }, ("PATCH", "/emails/1$"), {"content": {
        "plainTextVersion": CONTENT.text, "widgets": {
            "module-0-1-1": {"body": {"path": "@hubspot/rich_text", "html": CONTENT.html}},
            "preview_text": {"body": {"value": CONTENT.preview_text}},
        },
    }}, ("PATCH", "/emails/1$"), {"sendOnPublish": True}, marks=pytest.mark.variant(
        "HubSpot must extract the HTML body into its template widget and publish with sendOnPublish.")),
    pytest.param(brevo, "/emailCampaigns$", {
        "name": CONTENT.name, "subject": CONTENT.subject, "previewText": CONTENT.preview_text,
        "sender": {"name": CONTENT.sender.name, "email": CONTENT.sender.email}, "replyTo": CONTENT.sender.reply_to,
        "recipients": {"listIds": [42]}, "htmlContent": "<p>Draft</p>",
    }, ("PUT", "/emailCampaigns/1$"), {"htmlContent": CONTENT.html},
     ("PUT", "/emailCampaigns/1$"), {"scheduledAt": "2026-12-20T09:07:00Z"}, marks=pytest.mark.variant(
         "Brevo must use numeric recipient list IDs and set scheduledAt on the campaign update.")),
    pytest.param(activecampaign, "/api/3/campaign$", {"type": "single", "name": CONTENT.name},
     ("POST", "/messages$"), {"message": {
        "fromname": CONTENT.sender.name, "fromemail": CONTENT.sender.email, "reply2": CONTENT.sender.reply_to,
        "subject": CONTENT.subject, "preheader_text": CONTENT.preview_text, "html": CONTENT.html, "text": CONTENT.text,
    }}, ("POST", "/campaignMessages$"), {"campaignMessage": {"campaignid": 1, "messageid": 7, "percentage": 100}},
        marks=pytest.mark.variant("ActiveCampaign needs a separate message linked to the campaign and its selected list.")),
    pytest.param(mailerlite, "/api/campaigns$", {
        "name": CONTENT.name, "type": "regular", "groups": ["42"], "emails": [_MAILERLITE_EMAIL],
    }, ("PUT", "/campaigns/1$"), {"name": CONTENT.name, "emails": [{**_MAILERLITE_EMAIL, "content": CONTENT.html}]},
     ("POST", "/campaigns/1/schedule$"), {"delivery": "scheduled", "schedule": {
         "date": "2026-12-20", "hours": "09", "minutes": "07", "timezone_id": 9,
     }}, marks=pytest.mark.variant("MailerLite requires date, hour, minute and timezone fields in its schedule object.")),
], ids=["hubspot", "brevo", "activecampaign", "mailerlite"])
def test_live_content_and_delivery_shape(case_factory, create_path, create_body, content_call, content_body,
                                         send_call, send_body):
    case = case_factory()
    transport = FakeTransport(case.routes)
    provider = case.cls(transport, Credentials(case.secret), dry_run=False)
    content = CONTENT
    if case_factory is hubspot:
        content = replace(CONTENT, html=f"<!doctype html><html><body>{CONTENT.html}</body></html>")
    ref = provider.finish_content(provider.create_campaign(content, case.audience), content)
    if case_factory is hubspot:
        provider.send_now(ref)
    elif case_factory is not activecampaign:
        provider.schedule(ref, AT)
    else:
        assert transport.calls("PUT", "/campaigns/1/edit$")[0]["json"] == {"listIds": [42]}
    assert transport.calls("POST", create_path)[0]["json"] == create_body
    assert transport.calls(*content_call)[0]["json"] == content_body
    assert transport.calls(*send_call)[-1]["json"] == send_body
    assert transport.unmatched == []


@pytest.mark.parametrize(("case_factory", "path", "response"), [
    (hubspot, "/emails/1$", {"content": {"widgets": ["unexpected"]}, "state": "DRAFT"}),
    (activecampaign, "/campaignMessages$", {"campaignMessages": [{}]}),
], ids=["hubspot", "activecampaign"])
def test_invalid_upload_response_keeps_the_draft_reference(case_factory, path, response):
    case = case_factory()
    transport = FakeTransport([("GET", path, ok(response)), *case.routes])
    provider = case.cls(transport, Credentials(case.secret), dry_run=False)
    ref = provider.create_campaign(CONTENT, case.audience)
    with pytest.raises(ProviderError) as error:
        provider.finish_content(ref, CONTENT)
    assert error.value.code == "unconfirmed"
    assert error.value.ref == ref
