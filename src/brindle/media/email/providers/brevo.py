"""Brevo marketing campaigns (https://developers.brevo.com/reference/create-email-campaign).

Brevo requires HTML even for a draft. Create it with placeholder content and
upload the approved HTML after Media has recorded the campaign ID.
"""

from __future__ import annotations

from datetime import datetime, timezone

from brindle.media.adapters import parse_stamp
from brindle.media.email.providers.base import (
    Audience, AuthKind, CampaignContent, CampaignRef, CampaignStats, CampaignStatus,
    Capabilities, EmailProvider, ProviderError, ProviderInfo,
)


class BrevoProvider(EmailProvider):
    info = ProviderInfo("brevo", "Brevo", "brevo", "Create a key under SMTP & API in Brevo.")
    capabilities = Capabilities(can_schedule=True, segments=False, stats=True, auth=AuthKind.API_KEY)
    unsubscribe_html = '<a href="{{ unsubscribe }}">Unsubscribe</a>'

    @classmethod
    def host_ok(cls, host: str) -> bool:
        return host == "api.brevo.com"

    def _base_url(self) -> str:
        return "https://api.brevo.com/v3"

    def _headers(self) -> dict[str, str]:
        return {"api-key": self._credentials.reveal() if self._credentials else "",
                "Accept": "application/json", "Content-Type": "application/json"}

    def _list_audiences(self) -> list[Audience]:
        audiences = []
        while True:
            body = self._need_dict(self._call(
                "GET", f"{self._base_url()}/contacts/lists?limit=50&offset={len(audiences)}"), "lists")
            batch = body["lists"]
            audiences.extend(Audience(str(item["id"]), item["name"], item.get("totalSubscribers")) for item in batch)
            total = body.get("count")
            if len(batch) < 50 or (isinstance(total, int) and len(audiences) >= total):
                return audiences

    def _url(self, ref: CampaignRef) -> str:
        return f"{self._base_url()}/emailCampaigns/{ref.campaign_id}"

    def _create_campaign(self, content: CampaignContent, audience_id: str, segment_id: str | None) -> CampaignRef:
        if not audience_id.isascii() or not audience_id.isdecimal() or not content.sender.complete():
            raise ProviderError("invalid", "Choose a Brevo list and enter the sender name and email address.")
        body = self._need_dict(self._call("POST", f"{self._base_url()}/emailCampaigns", {
            "name": content.name, "subject": content.subject, "previewText": content.preview_text,
            "sender": {"name": content.sender.name, "email": content.sender.email},
            "replyTo": content.sender.reply_to or content.sender.email,
            "recipients": {"listIds": [int(audience_id)]}, "htmlContent": "<p>Draft</p>",
        }), "id")
        return CampaignRef(self.info.key, str(body["id"]))

    def _upload_content(self, ref: CampaignRef, content: CampaignContent) -> CampaignRef:
        try:
            self._call("PUT", self._url(ref), {"htmlContent": content.html})
        except ProviderError as error:
            raise ProviderError(error.code, error.message, ref=ref) from None
        return ref

    def _discard(self, ref: CampaignRef) -> None:
        self._call("DELETE", self._url(ref))

    def _read_status(self, ref: CampaignRef) -> CampaignStatus:
        body = self._need_dict(self._call("GET", self._url(ref)), "status")
        status = {"draft": "draft", "queued": "sending", "in_process": "sending",
                  "sent": "sent", "suspended": "stopped"}
        at = parse_stamp(body.get("scheduledAt"))
        if body["status"] == "queued" and at:
            return CampaignStatus("scheduled", at)
        return CampaignStatus(status.get(body["status"], "unknown"), at)

    def _schedule(self, ref: CampaignRef, at: datetime) -> datetime:
        when = at.astimezone(timezone.utc)
        self._call("PUT", self._url(ref), {"scheduledAt": when.isoformat().replace("+00:00", "Z")})
        return when

    def _send_now(self, ref: CampaignRef) -> None:
        self._call("POST", self._url(ref) + "/sendNow")

    def _read_stats(self, ref: CampaignRef) -> CampaignStats | None:
        body = self._need_dict(self._call("GET", self._url(ref) + "?statistics=globalStats"), "statistics")
        stats = (body["statistics"] or {}).get("globalStats")
        if not stats:
            return None
        return CampaignStats.from_counts(
            sent=stats["sent"], delivered=stats["delivered"],
            bounces=stats["hardBounces"] + stats["softBounces"],
            opens=stats["uniqueViews"], clicks=stats["clickers"], unsubscribes=stats["unsubscriptions"],
        )
