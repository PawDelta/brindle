"""GetResponse v3: https://apireference.getresponse.com/ (Newsletters).

Draft creation requires the body. Media replaces a stale draft before sending it.
This adapter uses immediate delivery. Scheduling also needs a GetResponse time-zone ID.
"""

import hashlib
import json
import re
from dataclasses import asdict, replace
from urllib.parse import quote, urlencode

from .base import (
    Audience, AuthKind, Capabilities, CampaignContent, CampaignRef, CampaignStats, CampaignStatus,
    EmailProvider, ProviderError, ProviderInfo,
)


def _content_signature(content: CampaignContent) -> str:
    fields = asdict(content)
    fields.pop("name")  # Media derives the draft name from the date of the approval.
    return hashlib.sha256(json.dumps(fields, sort_keys=True).encode()).hexdigest()


def _tracked_links(html: str) -> str:
    """Media's renderer emits double-quoted HTTPS hrefs. GetResponse uses a merge tag to track each one."""
    return re.sub(r'(<a\b[^>]*?\bhref=")(https?://[^"`<>]+)(")', r'\1{{LINK `\2`}}\3', html)


class GetResponseProvider(EmailProvider):
    info = ProviderInfo("getresponse", "GetResponse", "getresponse",
                        "Create an API key in Tools → Integrations and API, and verify your sender address.")
    capabilities = Capabilities(False, False, True, AuthKind.API_KEY)

    @classmethod
    def host_ok(cls, host: str) -> bool:
        return host == "api.getresponse.com"

    def _base_url(self) -> str:
        return "https://api.getresponse.com/v3"

    def _headers(self) -> dict:
        return {"X-Auth-Token": f"api-key {self._credentials.reveal()}", "Content-Type": "application/json"}

    def _rows(self, path: str, **filters):
        page = 1
        while True:
            query = urlencode({"page": page, "perPage": 100, **filters})
            body = self._need_dict(self._call("GET", f"{self._base_url()}/{path}?{query}"), "items")
            rows = self._rows_of(body["items"])
            yield from rows
            if len(rows) < 100:
                return
            page += 1

    def _list_audiences(self) -> list[Audience]:
        rows = (self._object(item, campaignId=str, name=str) for item in self._rows("campaigns"))
        return [Audience(row["campaignId"], row["name"]) for row in rows]

    def _newsletter(self, ref: CampaignRef) -> str:
        return f"{self._base_url()}/newsletters/{quote(ref.campaign_id, safe='')}"

    def _create_campaign(self, content: CampaignContent, audience_id: str, segment_id: str | None) -> CampaignRef:
        from_fields = {}
        for row in self._rows("from-fields", **{"query[isActive]": "true"}):
            if row.get("isActive") in (True, "true"):
                self._object(row, email=str, fromFieldId=str)
                from_fields[row["email"].casefold()] = row["fromFieldId"]
        sender = from_fields.get(content.sender.email.casefold())
        reply_to = from_fields.get(content.sender.reply_to.casefold())
        if not sender or (content.sender.reply_to and not reply_to):
            raise ProviderError("invalid", "Choose verified From and Reply-To addresses in GetResponse.")
        body = {
            "type": "draft", "name": content.name, "subject": content.subject,
            "content": {"html": _tracked_links(content.html), "plain": content.text}, "flags": ["clicktrack"],
            "fromField": {"fromFieldId": sender}, "campaign": {"campaignId": audience_id},
            "sendSettings": {"selectedCampaigns": [audience_id]},
        }
        if reply_to:
            body["replyTo"] = {"fromFieldId": reply_to}
        response = self._call("POST", f"{self._base_url()}/newsletters", body)
        return CampaignRef(self.info.key, self._campaign_id(self._need_dict(response).get("newsletterId")),
                           extra={"audience": audience_id, "content_sha": _content_signature(content)})

    def _upload_content(self, ref: CampaignRef, content: CampaignContent) -> CampaignRef:
        if ref.extra.get("content_sha") != _content_signature(content):
            raise ProviderError("stale_draft", "The GetResponse draft has different content.", ref=ref)
        return ref

    def _discard(self, ref: CampaignRef) -> None:
        if self._read_status(ref).state != "draft":
            raise ProviderError("invalid", "Only a GetResponse draft can be discarded.")
        self._call("DELETE", self._newsletter(ref))

    def _read_status(self, ref: CampaignRef) -> CampaignStatus:
        body = self._object(self._call("GET", self._newsletter(ref)).body, type=str)
        if body["type"] == "draft":
            return CampaignStatus("draft")
        at = self._iso_time(body.get("sendOn"))
        metrics = self._object(body["sendMetrics"], status=str) if body.get("sendMetrics") is not None else {}
        state = {"finished": "sent", "queued": "sending", "sending": "sending"}.get(
            metrics.get("status"), "unknown",
        )
        return CampaignStatus(state, at)

    def _send_now(self, ref: CampaignRef) -> CampaignRef:
        response = self._call("POST", f"{self._base_url()}/newsletters/send-draft", {
            "messageId": ref.campaign_id, "sendSettings": {"selectedCampaigns": [ref.extra["audience"]]},
        })
        body = self._need_dict(response)
        if body.get("type") != "broadcast":
            raise ProviderError("unconfirmed", "GetResponse did not confirm the broadcast.", ref=ref)
        return replace(ref, campaign_id=self._campaign_id(body.get("newsletterId")))

    def _read_stats(self, ref: CampaignRef) -> CampaignStats | None:
        totals = list(self._rows(f"newsletters/{quote(ref.campaign_id, safe='')}/statistics", **{"query[groupBy]": "total"}))
        if not totals:
            return None
        data = self._object(totals[0], sent=int, bounced=int, uniqueOpened=int, uniqueClicked=int, unsubscribed=int)
        return CampaignStats.from_counts(sent=data["sent"], bounces=data["bounced"], opens=data["uniqueOpened"],
                                         clicks=data["uniqueClicked"], unsubscribes=data["unsubscribed"])
