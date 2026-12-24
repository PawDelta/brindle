"""HubSpot Marketing Emails (https://developers.hubspot.com/docs/api-reference/legacy/marketing/marketing-emails/guide).

Use a private app token with content and crm.lists.read scopes. The account
owner chooses the subscription type and office location used for all sends
on the connection. Publishing requires Enterprise or the transactional email
add-on, even for regular marketing emails.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone

from brindle.media.adapters import parse_stamp
from brindle.media.email.providers.base import (
    Audience, AuthKind, CampaignContent, CampaignRef, CampaignStats, CampaignStatus,
    Capabilities, EmailProvider, ProviderError, ProviderInfo, email_body_html,
)

_TEMPLATE = "@hubspot/email/dnd/plain_text.html"
_BODY_WIDGET = "module-0-1-1"
_SETUP = re.compile(r"([^|]+)\|([0-9]+)\|([0-9]+)")


class HubSpotProvider(EmailProvider):
    info = ProviderInfo(
        "hubspot", "HubSpot", "hubspot",
        "Enter private-app-token|subscription-type-id|office-location-id from your HubSpot account. "
        "Sending requires Marketing Hub Enterprise or the Transactional Email add-on.",
        "Token and email settings",
    )
    capabilities = Capabilities(can_schedule=True, segments=False, stats=True, auth=AuthKind.API_KEY)

    @classmethod
    def host_ok(cls, host: str) -> bool:
        return host == "api.hubapi.com"

    def _base_url(self) -> str:
        return "https://api.hubapi.com"

    def _setup(self) -> re.Match[str]:
        found = _SETUP.fullmatch(super()._request_secret())
        if not found:
            raise ProviderError("invalid", "Enter the HubSpot token, subscription type ID and office location ID.")
        return found

    def _request_secret(self) -> str:
        return self._setup()[1]

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self._request_secret()}", "Accept": "application/json",
                "Content-Type": "application/json"}

    def _list_audiences(self) -> list[Audience]:
        self._setup()
        audiences = []
        offset = 0
        while True:
            body = self._need_dict(self._call("POST", self._base_url() + "/crm/v3/lists/search", {
                "objectTypeId": "0-1", "count": 100, "offset": offset,
            }, mutating=False), "lists")
            audiences.extend(Audience(str(item["listId"]), item["name"]) for item in body["lists"])
            if not body.get("hasMore"):
                return audiences
            if body.get("offset", 0) <= offset:
                raise ProviderError("unavailable", "HubSpot did not provide the next page of contact lists.")
            offset = body["offset"]

    def _url(self, ref: CampaignRef) -> str:
        return f"{self._base_url()}/marketing/v3/emails/{ref.campaign_id}"

    def _create_campaign(self, content: CampaignContent, audience_id: str, segment_id: str | None) -> CampaignRef:
        if not audience_id.isascii() or not audience_id.isdecimal() or not content.sender.complete():
            raise ProviderError("invalid", "Choose a HubSpot list and enter the sender name and email address.")
        _, subscription, office = self._setup().groups()
        sender = {"fromName": content.sender.name, "replyTo": content.sender.email}
        if content.sender.reply_to:
            sender["customReplyTo"] = content.sender.reply_to
        body = self._need_dict(self._call("POST", self._base_url() + "/marketing/v3/emails", {
            "name": content.name, "subject": content.subject, "subcategory": "batch",
            "templatePath": _TEMPLATE, "from": sender, "to": {"contactIlsLists": {"include": [audience_id]}},
            "subscriptionDetails": {"subscriptionId": subscription, "officeLocationId": office},
        }), "id")
        return CampaignRef(self.info.key, str(body["id"]))

    def _upload_content(self, ref: CampaignRef, content: CampaignContent) -> CampaignRef:
        try:
            email = self._need_dict(self._call("GET", self._url(ref)), "content")
            design = email["content"]
            widgets = design.get("widgets") or {}
            widget = widgets.get(_BODY_WIDGET) or {}
            if widget.get("body", {}).get("path") != "@hubspot/rich_text":
                raise ProviderError("not_ready", "HubSpot did not return the email template’s rich text module.")
            preview = widgets.get("preview_text") or {}
            self._call("PATCH", self._url(ref), {"content": {
                **design, "plainTextVersion": content.text, "widgets": {
                    **widgets, _BODY_WIDGET: {**widget, "body": {**widget["body"], "html": email_body_html(content.html)}},
                    "preview_text": {**preview, "body": {**preview.get("body", {}), "value": content.preview_text}},
                },
            }})
        except ProviderError as error:
            raise ProviderError(error.code, error.message, ref=ref) from None
        except (AttributeError, KeyError, TypeError):
            raise ProviderError("unconfirmed", "HubSpot returned an unexpected email design.", ref=ref) from None
        return ref

    def _discard(self, ref: CampaignRef) -> None:
        self._call("DELETE", self._url(ref))

    def _read_status(self, ref: CampaignRef) -> CampaignStatus:
        body = self._need_dict(self._call("GET", self._url(ref)), "state")
        status = {"DRAFT": "draft", "SCHEDULED": "scheduled", "PRE_PROCESSING": "sending",
                  "PROCESSING": "sending", "PUBLISHED": "sent"}
        at = parse_stamp(body.get("publishDate"))
        return CampaignStatus(status.get(body["state"], "unknown"), at)

    def _schedule(self, ref: CampaignRef, at: datetime) -> datetime:
        when = at.astimezone(timezone.utc)
        self._call("PATCH", self._url(ref), {"sendOnPublish": False, "publishDate": when.isoformat()})
        self._call("POST", self._url(ref) + "/publish")
        return when

    def _send_now(self, ref: CampaignRef) -> None:
        self._call("PATCH", self._url(ref), {"sendOnPublish": True})
        self._call("POST", self._url(ref) + "/publish")

    def _read_stats(self, ref: CampaignRef) -> CampaignStats | None:
        body = self._need_dict(self._call("GET", self._url(ref) + "?includeStats=true"))
        counters = (body.get("stats") or {}).get("counters") or {}
        counts = {key.lower(): value for key, value in counters.items()}
        if "sent" not in counts:
            return None
        return CampaignStats.from_counts(
            sent=counts["sent"], delivered=counts.get("delivered"), bounces=counts.get("bounce", 0),
            opens=counts.get("open", 0), clicks=counts.get("click", 0),
            unsubscribes=counts.get("unsubscribed", 0),
        )
