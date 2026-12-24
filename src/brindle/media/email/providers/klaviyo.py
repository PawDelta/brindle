"""Klaviyo, through its REST API (https://developers.klaviyo.com/en/reference, revision 2026-10-15).

A campaign is made from a template and a campaign: ``POST /api/campaigns`` (audience, subject, sender), ``POST
/api/templates`` (the HTML) and ``POST /api/campaign-message-assign-template`` (the template onto the campaign's one
message). ``POST /api/campaign-send-jobs`` sends it now. A send time is set with ``POST /api/campaign-message-schedule``
(https://developers.klaviyo.com/en/reference/schedule_campaign_message: ``strategy`` "static" and a future
``send_time``). Numbers come from ``POST /api/campaign-values-reports``, and a campaign's message carries its status
(``GET /api/campaigns/{id}?include=campaign-messages``).

Not confirmed against a real account: that the schedule request alone puts the message in the queue (the reference does
not say whether a send job is still needed after it: if Klaviyo answers this wrongly the status check shows the
campaign still a draft, and Media reports that instead of saying it is scheduled), and the exact place the status sits
in the campaign's response. Klaviyo cannot change a message's subject or content in place, so an email that changed
after its campaign was made gets a new campaign and the old one is deleted.

Klaviyo audiences are lists and segments side by side (a segment is not a part of one list), so both come back as
audiences, told apart by ``kind``. Klaviyo's reference gives no member count for either, so ``size`` is None.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlencode

from brindle.media.email.providers.base import (
    Audience, AuthKind, Capabilities, CampaignContent, CampaignRef, CampaignStats, CampaignStatus, Credentials,
    EmailProvider, EmailTransport, ProviderError, ProviderInfo,
)

_BASE = "https://a.klaviyo.com/api"
_REVISION = "2026-10-15"
_JSON_API = "application/vnd.api+json"
_PAGES = 5          # pages of audiences read at most (ten to a page)
_CONVERSION = "Placed Order"


class KlaviyoProvider(EmailProvider):
    info = ProviderInfo(
        key="klaviyo", name="Klaviyo", icon="klaviyo",
        setup_help="In Klaviyo, open Settings, then API keys, and create a private key that can read lists and "
                   "segments, write campaigns and templates, and read campaign reports.",
        key_label="Private API key",
    )
    capabilities = Capabilities(can_schedule=True, segments=False, stats=True, auth=AuthKind.API_KEY)
    # Klaviyo requires an unsubscribe link in every campaign.
    unsubscribe_html = "{% unsubscribe %}<br>{{ organization.full_address }}"
    unsubscribe_text = "Unsubscribe: {% unsubscribe_link %}\n{{ organization.full_address }}"

    def __init__(self, transport: EmailTransport | None, credentials: Credentials | None, *,
                 dry_run: bool = True) -> None:
        super().__init__(transport, credentials, dry_run=dry_run)

    @classmethod
    def host_ok(cls, host: str) -> bool:
        return host.lower() == "a.klaviyo.com"

    def _base_url(self) -> str:
        return _BASE

    def _headers(self) -> dict[str, str]:
        key = self._credentials.reveal() if self._credentials else ""
        return {"Authorization": f"Klaviyo-API-Key {key}", "revision": _REVISION,
                "Accept": _JSON_API, "Content-Type": _JSON_API}

    def _pages(self, path: str) -> list[dict[str, Any]]:
        url = f"{_BASE}/{path}?{urlencode({'page[size]': 10})}"
        found: list[dict[str, Any]] = []
        for _ in range(_PAGES):
            body = self._need_dict(self._call("GET", url), "data")
            found.extend(item for item in body["data"] if isinstance(item, dict))
            link = (body.get("links") or {}).get("next")
            if not isinstance(link, str) or not link:
                break
            url = link
        return found

    def _list_audiences(self) -> list[Audience]:
        audiences = []
        for kind, path in (("list", "lists"), ("segment", "segments")):
            for item in self._pages(path):
                audiences.append(Audience(id=str(item["id"]), name=str((item.get("attributes") or {}).get("name", "")),
                                          kind=kind))
        return audiences

    def _create_campaign(self, content: CampaignContent, audience_id: str, segment_id: str | None) -> CampaignRef:
        if not content.sender.complete():
            raise ProviderError("invalid", "Add the name and address your emails come from, then try again.")
        created = self._need_dict(self._call("POST", f"{_BASE}/campaigns", {"data": {
            "type": "campaign",
            "attributes": {
                "definition": {"name": content.name, "builder": "canvas"},
                "audiences": [{"temporary_id": "audience", "name": "Audience", "included": [audience_id],
                               "excluded": []}],
                "messages": [{
                    "audience_temporary_id": "audience", "name": content.name, "is_add_utm": False,
                    "throttling_type": "NONE",
                    "variations": [{"definition": {"name": content.name, "details": {
                        "channel": "email", "subject": content.subject, "preview_text": content.preview_text,
                        "from_email": content.sender.email, "from_label": content.sender.name,
                        "reply_to_email": content.sender.reply_to or content.sender.email,
                    }}}],
                }],
            },
        }}), "data")
        try:
            campaign = created["data"]
            message_id = str(campaign["relationships"]["campaign-messages"]["data"][0]["id"])
            ref = CampaignRef(self.info.key, str(campaign["id"]), extra={"messageId": message_id})
        except (KeyError, IndexError, TypeError):
            raise ProviderError("unconfirmed", "Klaviyo answered in a way brindle did not expect. "
                                               "Check Klaviyo for a campaign before making another.") from None
        return ref

    def _upload_content(self, ref: CampaignRef, content: CampaignContent) -> CampaignRef:
        """The email's HTML becomes a template, and the template is assigned to the campaign's one message. Each step
        is written down in ``extra`` the moment it is done, so a call after a failure does only what is left."""
        message_id = ref.extra.get("messageId", "")
        if not message_id:
            raise ProviderError("invalid", "This Klaviyo campaign has no message to put the email in.", ref=ref)
        try:
            template_id = ref.extra.get("templateId")
            if not template_id:
                template = self._need_dict(self._call("POST", f"{_BASE}/templates", {"data": {
                    "type": "template",
                    "attributes": {"name": content.name, "editor_type": "CODE", "html": content.html,
                                   "text": content.text},
                }}), "data")
                template_id = str(template["data"]["id"])
                ref = CampaignRef(ref.provider, ref.campaign_id, ref.dry_run, {**ref.extra, "templateId": template_id})
            self._call("POST", f"{_BASE}/campaign-message-assign-template", {"data": {
                "type": "campaign-message", "id": message_id,
                "relationships": {"template": {"data": {"type": "template", "id": template_id}}},
            }}, mutating=True)
        except ProviderError as error:
            raise ProviderError(error.code, error.message, ref=ref) from None
        except (KeyError, TypeError):
            raise ProviderError("unconfirmed", "Klaviyo answered in a way brindle did not expect.", ref=ref) from None
        return ref

    def _discard(self, ref: CampaignRef) -> None:
        self._call("DELETE", f"{_BASE}/campaigns/{ref.campaign_id}")

    def _schedule(self, ref: CampaignRef, at: datetime) -> datetime:
        """Klaviyo's schedule request names the campaign's message and one send time (``strategy`` static). It is sent
        in UTC, and Klaviyo uses the time as given."""
        message_id = ref.extra.get("messageId", "")
        if not message_id:
            raise ProviderError("invalid", "This Klaviyo campaign has no message to schedule.")
        when = at.astimezone(timezone.utc).replace(microsecond=0)
        self._call("POST", f"{_BASE}/campaign-message-schedule", {"data": {
            "type": "campaign-message-schedule",
            "attributes": {"strategy": "static", "send_time": when.strftime("%Y-%m-%dT%H:%M:%S+00:00")},
            "relationships": {"campaign-message": {"data": {"type": "campaign-message", "id": message_id}}},
        }})
        return when

    def _send_now(self, ref: CampaignRef) -> None:
        self._call("POST", f"{_BASE}/campaign-send-jobs",
                   {"data": {"type": "campaign-send-job", "id": ref.campaign_id}})

    def _read_status(self, ref: CampaignRef) -> CampaignStatus:
        """The campaign's one message carries the status (draft, scheduled, sending, sent, cancelled)."""
        body = self._need_dict(self._call(
            "GET", f"{_BASE}/campaigns/{ref.campaign_id}?{urlencode({'include': 'campaign-messages'})}"), "data")
        for item in body.get("included") or []:
            if not isinstance(item, dict) or item.get("type") != "campaign-message":
                continue
            attributes = item.get("attributes") or {}
            definition = attributes.get("definition") or {}
            state = str(definition.get("status") or attributes.get("status") or "").lower()
            options = definition.get("send_options") or {}
            at = None
            try:
                at = datetime.fromisoformat(options["send_time"]) if options.get("send_time") else None
            except (ValueError, TypeError):
                at = None
            return CampaignStatus(state if state in CampaignStatus.STATES else "unknown", at)
        return CampaignStatus("unknown")

    def _conversion_metric(self) -> str | None:
        """Klaviyo's report asks for a conversion metric even to count opens and clicks; use Placed Order, else any."""
        metrics = self._pages("metrics")
        named = [m for m in metrics if (m.get("attributes") or {}).get("name") == _CONVERSION]
        chosen = (named or metrics or [None])[0]
        return str(chosen["id"]) if chosen else None

    def _read_stats(self, ref: CampaignRef) -> CampaignStats | None:
        metric = self._conversion_metric()
        if metric is None:
            return None
        body = self._need_dict(self._call("POST", f"{_BASE}/campaign-values-reports", {"data": {
            "type": "campaign-values-report",
            "attributes": {
                "statistics": ["recipients", "delivered", "opens_unique", "clicks_unique",
                               "unsubscribe_uniques", "bounced"],
                "timeframe": {"key": "last_12_months"}, "conversion_metric_id": metric,
                "filter": f'and(equals(campaign_id,"{ref.campaign_id}"),contains-any(send_channel,["email"]))',
            },
        }}, mutating=False), "data")
        results = (body["data"].get("attributes") or {}).get("results") or []
        stats = (results[0].get("statistics") if results and isinstance(results[0], dict) else None) or {}
        if not stats:
            return None
        number = lambda key: int(stats.get(key) or 0)  # noqa: E731
        return CampaignStats.from_counts(
            sent=number("recipients"), delivered=number("delivered") if "delivered" in stats else None,
            bounces=number("bounced"), opens=number("opens_unique"), clicks=number("clicks_unique"),
            unsubscribes=number("unsubscribe_uniques"),
        )
