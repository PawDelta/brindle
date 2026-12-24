"""Omnisend's versioned Campaigns API (https://api-docs.omnisend.com/reference/campaigns).

Connect with KEY:TEMPLATE_ID using a blank starter template. Omnisend imports the composed HTML to its own
email-content format, which is then installed on the draft (https://api-docs.omnisend.com/reference/email-content).
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from hashlib import sha256
from urllib.parse import quote, urlencode

from brindle.media.email.providers.base import (
    Audience, AuthKind, Capabilities, CampaignContent, CampaignRef, CampaignStatus, EmailProvider,
    ProviderError, ProviderInfo,
)

_HOST = "api.omnisend.com"
_STATUS = {"draft": "draft", "scheduled": "scheduled", "started": "sending", "paused": "sending",
           "sent": "sent", "canceled": "stopped", "stopped": "stopped"}


class OmnisendProvider(EmailProvider):
    info = ProviderInfo(
        "omnisend", "Omnisend", "omnisend",
        "Enter an Omnisend API key followed by a colon and the ID of a blank email template.",
        key_label="API key:template ID",
    )
    capabilities = Capabilities(can_schedule=True, segments=False, stats=False, auth=AuthKind.API_KEY)
    unsubscribe_html = '<a href="[[unsubscribe_link]]">Unsubscribe</a>'
    unsubscribe_text = "Unsubscribe: [[unsubscribe_link]]"
    show_error_details = False

    @classmethod
    def host_ok(cls, host: str) -> bool:
        return host == _HOST

    def _base_url(self) -> str:
        return f"https://{_HOST}/api"

    def _key_and_template(self) -> tuple[str, str]:
        key, _, template = (self._credentials.reveal() if self._credentials else "").partition(":")
        if not key or not re.fullmatch(r"[a-fA-F0-9]{24}", template):
            raise ProviderError("auth", "Enter the Omnisend API key and starter template ID.")
        return key, template

    def _headers(self) -> dict[str, str]:
        key, _ = self._key_and_template()
        return {"Authorization": f"Omnisend-API-Key {key}", "Omnisend-Version": "2026-03-15",
                "Content-Type": "application/json"}

    def _list_audiences(self) -> list[Audience]:
        audiences = []
        query = "limit=50"
        seen = set()
        while query and query not in seen:
            seen.add(query)
            row = self._need_dict(self._call("GET", f"{self._base_url()}/segments?{query}"), "segments")
            audiences.extend(Audience(item["id"], item["name"], kind="segment") for item in row["segments"]
                             if item.get("status") == "ready")
            paging = row.get("paging") or {}
            cursor = (paging.get("cursors") or {}).get("after")
            query = urlencode({"after": cursor}) if paging.get("hasMore") and cursor else ""
        return audiences

    def _campaign_url(self, ref: CampaignRef) -> str:
        return f"{self._base_url()}/campaigns/{quote(ref.campaign_id, safe='')}"

    def _create_campaign(self, content: CampaignContent, audience_id: str, segment_id: str | None) -> CampaignRef:
        _, template = self._key_and_template()
        email = {"subject": content.subject, "senderName": content.sender.name, "templateID": template,
                 "senderEmail": content.sender.email, "preheader": content.preview_text}
        if content.sender.reply_to:
            email["replyToEmail"] = content.sender.reply_to
        row = self._need_dict(self._call("POST", f"{self._base_url()}/campaigns", {
            "name": content.name, "channel": "email", "type": "regular",
            "content": {"email": email}, "audience": {"includedSegmentIDs": [audience_id]},
        }), "id")
        return CampaignRef(self.info.key, str(row["id"]))

    def _upload_content(self, ref: CampaignRef, content: CampaignContent) -> CampaignRef:
        digest = sha256(content.html.encode()).hexdigest()
        try:
            row = self._need_dict(self._call("GET", self._campaign_url(ref)), "content")
            content_id = (row["content"].get("email") or {}).get("contentID")
            if not content_id:
                raise ProviderError("not_ready", "Omnisend has no email design for this draft.")
            templates = f"{self._base_url()}/email-templates"
            if ref.extra.get("imported_html") != digest or not ref.extra.get("imported_template"):
                imported = self._need_dict(self._call("POST", f"{templates}/import", {
                    "name": content.name, "html": content.html,
                }), "id")
                ref = CampaignRef(ref.provider, ref.campaign_id, extra={
                    **ref.extra, "imported_template": imported["id"], "imported_html": digest,
                })
            template_url = f"{templates}/{quote(ref.extra['imported_template'], safe='')}"
            template = self._need_dict(self._call("GET", template_url), "generalSettings", "sections")
            self._call("PUT", f"{self._base_url()}/email-content/{quote(content_id, safe='')}",
                       {key: template[key] for key in ("generalSettings", "sections")})
        except ProviderError as error:
            raise ProviderError(error.code, error.message, ref=ref) from None
        return ref

    def _discard(self, ref: CampaignRef) -> None:
        self._call("DELETE", self._campaign_url(ref))

    def _read_status(self, ref: CampaignRef) -> CampaignStatus:
        row = self._need_dict(self._call("GET", self._campaign_url(ref)), "status")
        state = _STATUS.get(row["status"], "unknown")
        at = (row.get("sendingSettings") or {}).get("scheduledAt") if state == "scheduled" else row.get("sentAt")
        return CampaignStatus(state, datetime.fromisoformat(at) if at else None)

    def _schedule(self, ref: CampaignRef, at: datetime) -> datetime:
        url = self._campaign_url(ref)
        self._call("PATCH", url, {"sendingSettings": {
            "strategy": "scheduled", "scheduledAt": at.astimezone(timezone.utc).isoformat(),
            "isTZOptimizationEnabled": False,
        }})
        self._call("POST", f"{url}/send")
        return at

    def _send_now(self, ref: CampaignRef) -> None:
        url = self._campaign_url(ref)
        self._call("PATCH", url, {"sendingSettings": {"strategy": "immediate", "isTZOptimizationEnabled": False}})
        self._call("POST", f"{url}/send")
