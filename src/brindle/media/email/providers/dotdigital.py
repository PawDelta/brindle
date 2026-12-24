"""Dotdigital Marketing campaigns using a customer-created API user.

https://dotdigital.com/terms/ (sections 4.6 and 5)
https://dotdigital.com/terms/permission-based-marketing-policy/
https://marketing.developer.dotdigital.com/docs/api-end-points
https://marketing.developer.dotdigital.com/reference/get-address-books
https://marketing.developer.dotdigital.com/reference/create-campaign
https://marketing.developer.dotdigital.com/reference/update-campaign
https://marketing.developer.dotdigital.com/reference/delete-campaign
https://marketing.developer.dotdigital.com/reference/get-campaign-with-details
https://marketing.developer.dotdigital.com/reference/get-all-campaigns-with-filters
https://marketing.developer.dotdigital.com/reference/send-campaign
https://marketing.help.dotdigital.com/en/articles/8198938-link-placeholders-in-easyeditor

The send call returns a separate send ID. The campaign filters expose the scheduled date by campaign ID,
including when Media lost the send response. Cancellation alone does not establish whether anyone received it.
Customers supply permissioned lists and the sender details required by section 5.3 of the terms in their email.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlencode

from brindle.media.email.providers.base import (
    Audience, AuthKind, BasicEmailProvider, CampaignContent, CampaignRef, CampaignStatus, Capabilities, Credentials,
    EmailTransport, ProviderError, ProviderInfo,
)

_HOSTS = {"r1-api.dotdigital.com", "r2-api.dotdigital.com", "r3-api.dotdigital.com"}
_ORIGINS = {f"https://{host}" for host in _HOSTS}
_BODY = re.compile(r"<body(?:\s[^>]*)?>(.*)</body\s*>", re.IGNORECASE | re.DOTALL)
_STATES = {"Sending": "sending", "Sent": "sent", "Cancelled": "stopped", "Paused": "stopped"}


def _id(value: str) -> int:
    if re.fullmatch(r"[1-9][0-9]{0,9}", value) and int(value) <= 2_147_483_647:
        return int(value)
    raise ProviderError("invalid", "Dotdigital requires a numeric campaign or list ID.")


def _date(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        stamp = datetime.fromisoformat(value)
    except ValueError:
        return None
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    return stamp if stamp.year > 1970 else None


class DotdigitalProvider(BasicEmailProvider):
    info = ProviderInfo(
        "dotdigital", "Dotdigital", "dotdigital",
        "In Settings › Access › API users, make an API user. Enter its username:password and your regional API URL.",
        key_label="API username and password", requires_url=True, url_label="Regional API URL",
    )
    capabilities = Capabilities(can_schedule=True, segments=False, stats=False, auth=AuthKind.API_KEY)
    unsubscribe_html = '<a href="https://$UNSUB$">Unsubscribe</a>'
    unsubscribe_text = "Unsubscribe: $UNSUB$"

    def __init__(self, transport: EmailTransport | None, credentials: Credentials | None, *, dry_run: bool = True) -> None:
        super().__init__(transport, credentials, dry_run=dry_run)
        if credentials and credentials.base_url not in _ORIGINS:
            raise ProviderError("invalid", "Enter your Dotdigital regional API URL from API users in Settings.")

    @classmethod
    def host_ok(cls, host: str) -> bool:
        return host in _HOSTS

    def _base_url(self) -> str:
        assert self._credentials is not None
        return f"{self._credentials.base_url}/v2"

    def _account_scope(self) -> str:
        if self._credentials is None:
            return ""
        username = self._credentials.reveal().partition(":")[0]
        return f"{self._credentials.base_url}|{username}"

    def _rows(self, path: str, filters: dict[str, str] | None = None) -> Iterator[dict]:
        seen: set[int] = set()
        offset = 0
        while True:
            params = {"select": 1000, **(filters or {})}
            if offset:
                params["skip"] = offset
            try:
                body = self._call("GET", f"{self._base_url()}/{path}?{urlencode(params)}").items
            except ProviderError as error:
                if error.http == 404:
                    raise ProviderError("unavailable", "Dotdigital did not return the requested records.") from None
                raise
            if not isinstance(body, list):
                raise ProviderError("unavailable", "Dotdigital did not return the requested records.")
            if not body:
                return
            for row in body:
                if not isinstance(row, dict) or type(row.get("id")) is not int or row["id"] in seen:
                    raise ProviderError("unavailable", "Dotdigital did not return distinct records.")
                seen.add(row["id"])
                yield row
            offset += len(body)

    def _list_audiences(self) -> list[Audience]:
        audiences = []
        for row in self._rows("address-books"):
            if not isinstance(row.get("name"), str):
                raise ProviderError("unavailable", "Dotdigital did not return its lists.")
            if row["id"] > 0:
                count = row.get("contacts")
                audiences.append(Audience(str(row["id"]), row["name"], count if type(count) is int else None))
        return audiences

    def _create_campaign(self, content: CampaignContent, audience_id: str, segment_id: str | None) -> CampaignRef:
        _id(audience_id)
        payload: dict[str, Any] = {
            "name": content.name, "subject": content.subject, "fromName": content.sender.name,
            "htmlContent": self.unsubscribe_html, "plainTextContent": self.unsubscribe_text, "type": "Standard",
        }
        if content.sender.email:
            payload["fromAddress"] = {"email": content.sender.email}
        if content.sender.reply_to:
            payload.update(replyAction="Delete", replyToAddress=content.sender.reply_to)
        campaign = self._need_dict(self._call("POST", f"{self._base_url()}/campaigns", payload), "id", "status")
        number = campaign["id"]
        if type(number) is not int or not 0 < number <= 2_147_483_647 or campaign["status"] != "Unsent":
            raise ProviderError("unconfirmed", "Dotdigital did not confirm the draft campaign.")
        return CampaignRef(self.info.key, str(number), extra={"audience": audience_id})

    def _campaign_url(self, ref: CampaignRef) -> str:
        return f"{self._base_url()}/campaigns/{_id(ref.campaign_id)}"

    def _upload_content(self, ref: CampaignRef, content: CampaignContent) -> CampaignRef:
        try:
            self._need_draft(ref)
            body = _BODY.search(content.html)
            html = body.group(1) if body else content.html
            text = content.text
            if self.unsubscribe_html not in html:
                html = f"{html}{self.unsubscribe_html}"
            if not text.endswith(self.unsubscribe_text):
                text = f"{text}\n\n{self.unsubscribe_text}"
            response = self._call("PUT", self._campaign_url(ref), {
                "name": content.name, "subject": content.subject, "fromName": content.sender.name,
                "htmlContent": html, "plainTextContent": text,
            })
            updated = self._need_dict(response, "id", "status")
            if updated["id"] != _id(ref.campaign_id) or updated["status"] != "Unsent":
                raise ProviderError("unconfirmed", "Dotdigital did not confirm the update to the draft.")
        except ProviderError as error:
            error.ref = ref
            raise
        return ref

    def _read_status(self, ref: CampaignRef) -> CampaignStatus:
        campaign = self._need_dict(self._call("GET", f"{self._campaign_url(ref)}/with-details"), "id", "status", "type")
        number, state = _id(ref.campaign_id), campaign["status"]
        if campaign["id"] != number or campaign["type"] != "Standard" or not isinstance(state, str):
            return CampaignStatus("unknown")
        if state != "Unsent":
            return CampaignStatus(_STATES.get(state, "unknown"), _date(campaign.get("sentDate")) if state == "Sent" else None)

        schedules = self._rows("campaigns/filtered", {"~scheduledDateFrom": "1970-01-01T00:00:00Z"})
        scheduled = next((row for row in schedules if row["id"] == number), None)
        if scheduled is None:
            return CampaignStatus("draft")
        at = _date(scheduled.get("scheduledDate"))
        return CampaignStatus("scheduled", at) if at else CampaignStatus("unknown")

    def _need_draft(self, ref: CampaignRef) -> None:
        if self._read_status(ref).state != "draft":
            raise ProviderError("not_ready", "Only an unsent Dotdigital draft can be edited or sent.")

    def _discard(self, ref: CampaignRef) -> None:
        status = self.read_status(ref)
        if status is not None and status.state == "gone":
            return
        if status is None or status.state != "draft":
            raise ProviderError("not_ready", "Only an unsent Dotdigital draft can be discarded.")
        self._call("DELETE", self._campaign_url(ref))

    def _send(self, ref: CampaignRef, at: datetime | None) -> None:
        self._need_draft(ref)
        payload: dict[str, Any] = {
            "campaignID": _id(ref.campaign_id), "addressBookIDs": [_id(ref.extra.get("audience", ""))],
        }
        if at is not None:
            payload["sendDate"] = at.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
        result = self._need_dict(self._call("POST", f"{self._base_url()}/campaigns/send", payload),
                                 "id", "campaignId", "status")
        if result["campaignId"] == payload["campaignID"] and isinstance(result["id"], str) and result["id"]:
            if at is None and result["status"] in ("Sending", "Sent"):
                return
            if at is not None and result["status"] == "Scheduled" and _date(result.get("sendDate")) == at:
                return
        raise ProviderError("unconfirmed", "Dotdigital did not confirm the requested send. Check the campaign in Dotdigital.")

    def _send_now(self, ref: CampaignRef) -> None:
        self._send(ref, None)

    def _schedule(self, ref: CampaignRef, at: datetime) -> datetime:
        self._send(ref, at)
        return at
