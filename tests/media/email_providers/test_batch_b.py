import base64
import hmac
import json
from contextlib import nullcontext
from dataclasses import replace
from datetime import datetime, timezone

import pytest

from brindle.media import voice
from brindle.media.email import accounts, delivery, drafting
from brindle.media.email.model import get
from brindle.media.email.providers import beehiiv
from brindle.media.email.providers.base import Credentials, ProviderError
from brindle.media.email.providers.beehiiv import BeehiivProvider
from brindle.media.email.providers.buttondown import ButtondownProvider
from brindle.media.email.providers.getresponse import GetResponseProvider
from brindle.media.email.providers.ghost import GhostProvider
from media.email_contract import AT, CONTENT, Case, FakeTransport, ok, run_contract
from media.media_fixtures import Clock, add_story, media_store
from media.test_email import STORY, Newsletter, approve


def beehiiv_case():
    post = {"id": "post_123", "status": "draft"}

    def create(_):
        post.update(status="draft", publish_date=None)
        return ok({"data": {"id": "post_123"}}, 201)

    def patch(request):
        change = request["json"]
        if change.get("status") == "confirmed":
            post["status"] = "confirmed"
            post["publish_date"] = int(datetime.fromisoformat(change["scheduled_at"]).timestamp()) if (
                "scheduled_at" in change
            ) else None
        return ok({"data": post.copy()})

    return Case(BeehiivProvider, "bee-secret", [
        ("GET", r"/publications[?]", ok({"data": [{"id": "pub_1", "name": "Weekly"}], "total_pages": 1})),
        ("POST", r"/pub_1/posts$", create),
        ("GET", r"/posts/post_123[?]expand=stats", ok({"data": {"stats": {"email": {
            "recipients": 100, "delivered": 99, "unique_opens": 45, "unique_clicks": 8, "unsubscribes": 1,
        }}}})),
        ("GET", r"/posts/post_123$", lambda _: ok({"data": post.copy()})),
        ("PATCH", r"/posts/post_123$", patch),
        ("DELETE", r"/posts/post_123$", ok(status=204)),
    ], "pub_1", ["pub_1"])


GHOST_KEY = "abcdef0123456789abcdef01:" + "ac" * 32
GHOST_SECRET = f"https://newsletter.example.org/blog|{GHOST_KEY}"


def ghost_case():
    post = {"id": "abc123", "status": "draft", "updated_at": "2026-01-01T00:00:00.000Z"}

    def create(_):
        post.update(status="draft", published_at=None, email=None)
        return ok({"posts": [post.copy()]}, 201)

    def update(request):
        change = request["json"]["posts"][0]
        post.update(change)
        if change.get("status") == "published":
            post.update(status="sent", email={"status": "pending"})
        return ok({"posts": [post.copy()]})

    return Case(GhostProvider, GHOST_SECRET, [
        ("GET", r"/blog/ghost/api/admin/newsletters/[?]", ok({"newsletters": [
            {"slug": "weekly", "name": "Weekly", "status": "active"},
            {"slug": "old", "name": "Old", "status": "archived"},
        ]})),
        ("POST", r"/blog/ghost/api/admin/posts/$", create),
        ("GET", r"/posts/abc123/$", lambda _: ok({"posts": [post.copy()]})),
        ("PUT", r"/posts/abc123/[?]", update),
        ("DELETE", r"/posts/abc123/$", ok(status=204)),
    ], "weekly", ["weekly"], credential_in_header=False)


NEWSLETTER = "497f6eca-6276-4993-bfeb-53cbbbba6f08"


def buttondown_case():
    email = {"id": "em_123", "status": "draft", "publish_date": None}

    def create(_):
        email.update(status="draft", publish_date=None)
        return ok(email.copy(), 201)

    def publish(request):
        at = request["json"].get("publish_date")
        email.update(status="scheduled" if at else "about_to_send", publish_date=at)
        return ok(email.copy())

    return Case(ButtondownProvider, "button-secret", [
        ("GET", r"/newsletters[?]", ok({"results": [{"id": NEWSLETTER, "name": "Weekly"}], "count": 1, "next": None})),
        ("POST", r"/emails$", create),
        ("GET", r"/emails/em_123$", lambda _: ok(email.copy())),
        ("PATCH", r"/emails/em_123$", ok(email.copy())),
        ("DELETE", r"/emails/em_123$", ok(status=204)),
        ("POST", r"/emails/em_123/publish$", publish),
        ("GET", r"/emails/em_123/analytics$", ok({"attempts": 100, "deliveries": 99, "opens": 30,
                                                 "clicks": 9, "permanent_failures": 1, "unsubscriptions": 1})),
    ], NEWSLETTER, [NEWSLETTER])


def getresponse_case():
    return Case(GetResponseProvider, "get-secret", [
        ("GET", r"/campaigns[?]", ok({"items": [{"campaignId": "C", "name": "Weekly"}]})),
        ("GET", r"/from-fields[?]", ok({"items": [
            {"fromFieldId": "F", "email": CONTENT.sender.email, "isActive": "true"},
            {"fromFieldId": "R", "email": CONTENT.sender.reply_to, "isActive": "true"},
            {"fromFieldId": "wrong", "email": CONTENT.sender.email, "isActive": "false"},
        ]})),
        ("POST", r"/newsletters$", ok({"newsletterId": "N", "type": "draft"}, 201)),
        ("GET", r"/newsletters/N$", ok({"newsletterId": "N", "type": "draft"})),
        ("DELETE", r"/newsletters/N$", ok(status=204)),
        ("POST", r"/newsletters/send-draft$", ok({"newsletterId": "N", "type": "broadcast"}, 201)),
        ("GET", r"/newsletters/N/statistics[?]", ok({"items": [
            {"sent": 100, "uniqueOpened": 35, "uniqueClicked": 10, "bounced": 1, "unsubscribed": 1},
        ]})),
    ], "C", ["C"], reads_before_create=True)


@pytest.mark.parametrize("case_factory", [
    beehiiv_case, ghost_case, buttondown_case, getresponse_case,
])
def test_provider_contract(case_factory, monkeypatch):
    class BeforeSchedule(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 12, 10, tzinfo=timezone.utc)

    monkeypatch.setattr(beehiiv, "datetime", BeforeSchedule)
    run_contract(case_factory())


def live_provider(case):
    transport = FakeTransport(case.routes)
    return case.cls(transport, Credentials(case.secret), dry_run=False), transport


def test_beehiiv_waits_for_the_same_async_draft_before_uploading():
    case = beehiiv_case()
    provider, transport = live_provider(case)
    ref = provider.create_campaign(CONTENT, case.audience)
    transport.routes.insert(0, ("GET", r"/posts/post_123$", ok(status=202)))
    with pytest.raises(ProviderError) as pending:
        provider.finish_content(ref, CONTENT)
    assert pending.value.ref == ref and pending.value.code == "not_ready"
    assert not transport.calls("PATCH", ".")
    transport.routes.pop(0)
    provider.finish_content(ref, CONTENT)
    assert transport.calls("PATCH", r"/pub_1/posts/post_123$")[0]["json"]["email_settings"] == {
        "email_subject_line": CONTENT.subject, "email_preview_text": CONTENT.preview_text,
        "from_address": CONTENT.sender.email,
    }
    provider.send_now(ref)
    assert provider.read_status(ref).state == "sent"
    transport.routes.insert(0, ("GET", r"/posts/post_123$", ok({"data": []})))
    with pytest.raises(ProviderError) as malformed:
        provider.read_status(ref)
    assert malformed.value.code == "unconfirmed"


@pytest.mark.variant("Ghost must accept the signed Admin request and email the newsletter without publishing a site post.")
def test_ghost_signs_the_admin_request_and_sends_email_only():
    case = ghost_case()
    provider, transport = live_provider(case)
    ref = provider.create_campaign(CONTENT, case.audience)
    provider.finish_content(ref, CONTENT)
    provider.send_now(ref)
    update = transport.calls("PUT", r"newsletter=weekly$")[0]
    assert update["json"]["posts"][0] == {
        "status": "published", "email_only": True, "updated_at": "2026-01-01T00:00:00.000Z",
    }
    header, payload, signature = update["headers"]["Authorization"].removeprefix("Ghost ").split(".")
    key_id, secret = GHOST_KEY.split(":")
    assert json.loads(base64.urlsafe_b64decode(header + "=="))["kid"] == key_id
    claims = json.loads(base64.urlsafe_b64decode(payload + "=="))
    assert claims["aud"] == "/admin/" and claims["exp"] - claims["iat"] == 300
    assert base64.urlsafe_b64decode(signature + "=") == hmac.digest(
        bytes.fromhex(secret), f"{header}.{payload}".encode(), "sha256",
    )


@pytest.mark.variant("Buttondown scheduling must select the newsletter via its context header and keep the archive disabled.")
def test_buttondown_scopes_publish_to_the_selected_newsletter():
    case = buttondown_case()
    provider, transport = live_provider(case)
    ref = provider.create_campaign(CONTENT, case.audience)
    provider.finish_content(ref, CONTENT)
    assert provider.schedule(ref, AT).at == AT
    publish = transport.calls("POST", r"/emails/em_123/publish$")[0]
    assert publish["headers"]["Buttondown-Context"] == NEWSLETTER
    assert publish["headers"]["Authorization"] == f"Token {case.secret}"
    assert datetime.fromisoformat(publish["json"]["publish_date"]) == AT
    assert publish["json"]["archival_mode"] == "disabled"


def test_getresponse_recreates_changed_draft_and_records_broadcast_id(media_store, monkeypatch):
    class Response:
        def __init__(self, status, body):
            self.status = status
            self.body = json.dumps(body).encode()

        def read(self, limit):
            return self.body

        def getheaders(self):
            return []

    class Connection:
        def request(self, method, path, body, headers):
            requests.append((method, path, json.loads(body) if body else None))
            self.response = dispatch[method, path.partition("?")[0]]()

        def getresponse(self):
            return nullcontext(self.response)

        def close(self):
            pass

    requests = []
    draft_ids = iter(("Old", "New"))
    dispatch = {
        ("GET", "/v3/campaigns"): lambda: Response(200, [{"campaignId": "C", "name": "Weekly"}]),
        ("GET", "/v3/from-fields"): lambda: Response(200, [
            {"fromFieldId": "F", "email": CONTENT.sender.email, "isActive": "true"},
            {"fromFieldId": "R", "email": CONTENT.sender.reply_to, "isActive": "true"},
            {"fromFieldId": "inactive", "email": CONTENT.sender.email, "isActive": "false"},
        ]),
        ("POST", "/v3/newsletters"): lambda: Response(201, {"newsletterId": next(draft_ids), "type": "draft"}),
        ("GET", "/v3/newsletters/Old"): lambda: Response(200, {"newsletterId": "Old", "type": "draft"}),
        ("DELETE", "/v3/newsletters/Old"): lambda: Response(204, {}),
        ("POST", "/v3/newsletters/send-draft"): lambda: Response(201, {"newsletterId": "Sent", "type": "broadcast"}),
        ("GET", "/v3/newsletters/Sent/statistics"): lambda: Response(200, [
            {"sent": 100, "uniqueOpened": 35, "uniqueClicked": 10, "bounced": 1, "unsubscribed": 1},
        ]),
    }
    monkeypatch.setattr("brindle.media.email.transport.http.client.HTTPSConnection", lambda *a, **kw: Connection())

    case = getresponse_case()
    clock = Clock()
    store = media_store
    voice.save(store, voice.Voice(audience="Readers", tone="Plain"), clock)
    accounts.connect(store, "getresponse", case.secret, clock)
    accounts.update(store, "getresponse", {"senderName": CONTENT.sender.name, "senderEmail": CONTENT.sender.email,
                                          "replyTo": CONTENT.sender.reply_to, "live": True}, clock)
    add_story(store, "release", STORY)
    url = "https://example.org/release"
    store.conn.execute("UPDATE media_source_items SET link = ? WHERE source_id = 'release'", (url,))
    draft = drafting.draft_newsletter(store, account_id="getresponse", voice=voice.load(store),
                                     writer=Newsletter(link=url), clock=clock)
    provider, row = accounts.provider_for(store, "getresponse", live=True)
    content = delivery._content(draft, row, provider, case.audience, clock.now())
    old_ref = provider.create_campaign(replace(content, html="<p>Old rendering</p>"), case.audience)
    binding = delivery._binding(draft, row, provider, case.audience, None)
    store.conn.execute("UPDATE media_email_drafts SET campaign_json = ? WHERE id = ?",
                       (delivery._stamp(old_ref, binding, done=False).to_json(), draft.id))

    assert approve(store, draft)["state"] == "sent"
    sent = get(store, draft.id).campaign
    assert sent.campaign_id == "Sent"
    assert provider.read_stats(sent).clicks == 10
    writes = [(method, path, body) for method, path, body in requests if method != "GET"]
    assert [(method, path) for method, path, _ in writes] == [
        ("POST", "/v3/newsletters"), ("DELETE", "/v3/newsletters/Old"),
        ("POST", "/v3/newsletters"), ("POST", "/v3/newsletters/send-draft"),
    ]
    assert f'href="{{{{LINK `{url}`}}}}"' in writes[2][2]["content"]["html"]
    assert writes[2][2]["fromField"] == {"fromFieldId": "F"} and writes[2][2]["replyTo"] == {"fromFieldId": "R"}
    assert writes[3][2] == {"messageId": "New", "sendSettings": {"selectedCampaigns": ["C"]}}
