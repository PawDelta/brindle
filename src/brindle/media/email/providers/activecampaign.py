"""ActiveCampaign v3 campaigns (https://developers.activecampaign.com/reference/campaign).

The account's API URL and token come from Settings → Developer. The message
ID is recorded with the campaign when the upload completes, or when linking
fails after ActiveCampaign has already created the message.
"""

from __future__ import annotations

import re
from dataclasses import replace
from datetime import datetime, timezone

from brindle.media.adapters import parse_stamp
from brindle.media.email.providers.base import (
    Audience, AuthKind, CampaignContent, CampaignRef, CampaignStats, CampaignStatus,
    Capabilities, EmailProvider, ProviderError, ProviderInfo,
)

_HOST = r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.api-(?:us1|eu1|au1)\.com"
_SETUP = re.compile(rf"https://({_HOST})/?\|([^|]+)")


class ActiveCampaignProvider(EmailProvider):
    info = ProviderInfo(
        "activecampaign", "ActiveCampaign", "activecampaign",
        "In Settings → Developer, copy your API URL and key and enter them as URL|key.", "API URL and key",
    )
    capabilities = Capabilities(can_schedule=True, segments=False, stats=True, auth=AuthKind.API_KEY)
    unsubscribe_html = '<a href="%UNSUBSCRIBELINK%">Unsubscribe</a><br>%SENDER-INFO%'
    unsubscribe_text = "Unsubscribe: %UNSUBSCRIBELINK%\n%SENDER-INFO%"

    @classmethod
    def host_ok(cls, host: str) -> bool:
        return bool(re.fullmatch(_HOST, host))

    def _setup(self) -> re.Match[str]:
        found = _SETUP.fullmatch(super()._request_secret())
        if not found:
            raise ProviderError("invalid", "Enter your ActiveCampaign API URL followed by | and the API key.")
        return found

    def _request_secret(self) -> str:
        return self._setup()[2]

    def _base_url(self) -> str:
        return f"https://{self._setup()[1]}/api/3"

    def _headers(self) -> dict[str, str]:
        return {"Api-Token": self._request_secret(), "Accept": "application/json", "Content-Type": "application/json"}

    def _list_audiences(self) -> list[Audience]:
        audiences = []
        while True:
            body = self._need_dict(self._call(
                "GET", self._base_url() + f"/lists?limit=100&offset={len(audiences)}"), "lists")
            batch = body["lists"]
            audiences.extend(Audience(str(item["id"]), item["name"]) for item in batch)
            if len(batch) < 100:
                return audiences

    def _url(self, ref: CampaignRef) -> str:
        return f"{self._base_url()}/campaigns/{ref.campaign_id}"

    def _create_campaign(self, content: CampaignContent, audience_id: str, segment_id: str | None) -> CampaignRef:
        if not audience_id.isascii() or not audience_id.isdecimal() or not content.sender.complete():
            raise ProviderError("invalid", "Choose an ActiveCampaign list and enter the sender name and email address.")
        body = self._need_dict(self._call("POST", self._base_url() + "/campaign", {
            "type": "single", "name": content.name,
        }), "id")
        return CampaignRef(self.info.key, str(body["id"]), extra={"list": audience_id})

    def _upload_content(self, ref: CampaignRef, content: CampaignContent) -> CampaignRef:
        message = {"message": {
            "fromname": content.sender.name, "fromemail": content.sender.email,
            "reply2": content.sender.reply_to or content.sender.email, "subject": content.subject,
            "preheader_text": content.preview_text, "html": content.html, "text": content.text,
        }}
        try:
            self._call("PUT", self._url(ref) + "/edit", {"listIds": [int(ref.extra["list"])]})
            links = self._need_dict(self._call("GET", self._url(ref) + "/campaignMessages"), "campaignMessages")
            linked_ids = [str(item["messageid"]) for item in links["campaignMessages"]]
            message_id = ref.extra.get("message")
            if len(linked_ids) > 1 or (linked_ids and message_id and linked_ids != [message_id]):
                raise ProviderError("not_ready", "The ActiveCampaign draft has an unexpected message attached.")
            if linked_ids:
                message_id = linked_ids[0]
            if message_id:
                ref = replace(ref, extra={**ref.extra, "message": message_id})
                self._call("PUT", f"{self._base_url()}/messages/{message_id}", message)
            else:
                body = self._need_dict(self._call("POST", self._base_url() + "/messages", message), "message")
                message_id = str(body["message"]["id"])
                ref = replace(ref, extra={**ref.extra, "message": message_id})
            if not linked_ids:
                self._call("POST", self._base_url() + "/campaignMessages", {"campaignMessage": {
                    "campaignid": int(ref.campaign_id), "messageid": int(message_id), "percentage": 100,
                }})
        except ProviderError as error:
            raise ProviderError(error.code, error.message, ref=ref) from None
        except (KeyError, TypeError, ValueError):
            raise ProviderError("unconfirmed", "ActiveCampaign returned an unexpected message response.", ref=ref) from None
        return ref

    def _discard(self, ref: CampaignRef) -> None:
        self._call("DELETE", self._url(ref))

    def _campaign(self, ref: CampaignRef) -> dict:
        return self._need_dict(self._call("GET", self._url(ref)), "campaign")["campaign"]

    def _read_status(self, ref: CampaignRef) -> CampaignStatus:
        data = self._campaign(ref)
        states = {"0": "draft", "1": "scheduled", "2": "sending", "3": "sending", "4": "stopped", "5": "sent"}
        at = parse_stamp(data.get("sdate"))
        return CampaignStatus(states.get(str(data["status"]), "unknown"), at)

    def _schedule(self, ref: CampaignRef, at: datetime) -> datetime:
        when = at.astimezone(timezone.utc)
        self._call("PUT", self._url(ref) + "/edit", {"scheduledDate": when.isoformat()})
        result = self._need_dict(self._call("PUT", self._url(ref) + "/enable"), "succeeded")
        if result["succeeded"] not in (1, "1"):
            raise ProviderError("not_ready", "ActiveCampaign could not schedule this campaign.")
        return when

    def _send_now(self, ref: CampaignRef) -> None:
        self._call("POST", self._url(ref) + "/finish")

    def _read_stats(self, ref: CampaignRef) -> CampaignStats:
        stats = self._campaign(ref)
        return CampaignStats.from_counts(
            sent=int(stats["send_amt"]), bounces=int(stats["hardbounces"]) + int(stats["softbounces"]),
            opens=int(stats["uniqueopens"]), clicks=int(stats["subscriberclicks"]),
            unsubscribes=int(stats["unsubscribes"]),
        )
