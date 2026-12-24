"""Mailjet campaign drafts (https://dev.mailjet.com/docs/email-api/send-campaign-draft/overview).

Use PUBLIC_KEY:PRIVATE_KEY for Basic auth. The public API documents canceling a schedule, but no deletion
of an unscheduled campaign draft. Drafts that need to be removed must be removed in Mailjet.
"""

from __future__ import annotations

import base64
from collections.abc import Iterator
from datetime import datetime, timezone
from math import ceil
from urllib.parse import quote, urlencode

from brindle.media.email.providers.base import (
    Audience, AuthKind, Capabilities, CampaignContent, CampaignRef, CampaignStats, CampaignStatus, EmailProvider,
    ProviderError, ProviderInfo, Segment,
)

_HOST = "api.mailjet.com"
_STATUS = {"": "draft", "draft": "draft", "0": "draft", "programmed": "scheduled", "1": "scheduled",
           "sending": "sending", "sent": "sent", "2": "sent", "deleted": "gone", "-2": "gone"}
_PAGE = 100


class MailjetProvider(EmailProvider):
    info = ProviderInfo(
        "mailjet", "Mailjet", "mailjet", "Enter the public and private keys from Mailjet, separated by a colon.",
        key_label="Public key:private key",
    )
    capabilities = Capabilities(can_schedule=True, segments=True, stats=True, auth=AuthKind.API_KEY)
    unsubscribe_html = '<a href="[[UNSUB_LINK_EN]]">Unsubscribe</a>'
    unsubscribe_text = "Unsubscribe: [[UNSUB_LINK_EN]]"
    show_error_details = False

    @classmethod
    def host_ok(cls, host: str) -> bool:
        return host == _HOST

    def _base_url(self) -> str:
        return f"https://{_HOST}/v3/REST"

    def _headers(self) -> dict[str, str]:
        secret = self._credentials.reveal() if self._credentials else ""
        key, _, private = secret.partition(":")
        if not key or not private or ":" in private:
            raise ProviderError("auth", "Enter both Mailjet keys, separated by one colon.")
        token = base64.b64encode(secret.encode()).decode()
        return {"Authorization": f"Basic {token}", "Content-Type": "application/json"}

    def _rows(self, method: str, path: str, body: dict | None = None) -> list[dict]:
        return self._need_dict(self._call(method, f"{self._base_url()}/{path}", body), "Data")["Data"]

    def _pages(self, resource: str) -> Iterator[dict]:
        offset = 0
        while True:
            rows = self._rows("GET", f"{resource}?Limit={_PAGE}&Offset={offset}")
            yield from rows
            if len(rows) < _PAGE:
                return
            offset += _PAGE

    def _list_audiences(self) -> list[Audience]:
        lists = list(self._pages("contactslist"))
        segments = tuple(Segment(str(row["ID"]), row["Name"]) for row in self._pages("contactfilter")
                         if row.get("Status") != "deleted")
        return [Audience(str(row["ID"]), row["Name"], row.get("SubscriberCount"), segments=segments) for row in lists
                if not row.get("IsDeleted")]

    def _path(self, ref: CampaignRef) -> str:
        return f"campaigndraft/{quote(ref.campaign_id, safe='')}"

    def _create_campaign(self, content: CampaignContent, audience_id: str, segment_id: str | None) -> CampaignRef:
        if any(not value.isascii() or not value.isdecimal() or int(value) == 0
               for value in (audience_id, segment_id) if value is not None):
            raise ProviderError("invalid", "Choose a Mailjet list and a valid segment if needed.")
        body = {
            "Locale": "en_US", "Title": content.name, "Subject": content.subject, "ContactsListID": int(audience_id),
            "Sender": content.sender.name, "SenderEmail": content.sender.email,
        }
        if content.sender.reply_to:
            body["ReplyEmail"] = content.sender.reply_to
        if segment_id:
            body["SegmentationID"] = int(segment_id)
        rows = self._rows("POST", "campaigndraft", body)
        if not rows or not rows[0].get("ID"):
            raise ProviderError("unconfirmed", "Mailjet did not return a draft ID.")
        return CampaignRef(self.info.key, str(rows[0]["ID"]))

    def _upload_content(self, ref: CampaignRef, content: CampaignContent) -> CampaignRef:
        try:
            self._call("POST", f"{self._base_url()}/{self._path(ref)}/detailcontent",
                       {"Html-part": content.html, "Text-part": content.text})
        except ProviderError as error:
            raise ProviderError(error.code, error.message, ref=ref) from None
        return ref

    def _discard(self, ref: CampaignRef) -> None:
        raise ProviderError("unsupported", "Remove this draft in Mailjet before creating another one.")

    def _read_status(self, ref: CampaignRef) -> CampaignStatus:
        rows = self._rows("GET", self._path(ref))
        if not rows:
            raise ProviderError("unavailable", "Mailjet did not return the draft's status.")
        row = rows[0]
        state = _STATUS.get(str(row.get("Status")).lower(), "unknown")
        if state == "scheduled":
            try:
                schedule = self._rows("GET", f"{self._path(ref)}/schedule")
            except ProviderError as error:
                if error.http == 404:
                    return CampaignStatus("sending")
                raise
            stamp = schedule[0].get("Date") if schedule else None
            if not stamp:
                return CampaignStatus("sending")
            at = datetime.fromisoformat(stamp)
            return CampaignStatus(state, at if at.tzinfo else at.replace(tzinfo=timezone.utc))
        return CampaignStatus(state)

    def _schedule(self, ref: CampaignRef, at: datetime) -> datetime:
        when = datetime.fromtimestamp(ceil(at.timestamp()), timezone.utc)
        self._call("POST", f"{self._base_url()}/{self._path(ref)}/schedule",
                   {"Date": when.isoformat(timespec="seconds")})
        return when

    def _send_now(self, ref: CampaignRef) -> None:
        self._call("POST", f"{self._base_url()}/{self._path(ref)}/send", {})

    def _read_stats(self, ref: CampaignRef) -> CampaignStats | None:
        drafts = self._rows("GET", self._path(ref))
        campaign_id = drafts[0].get("CampaignID") if drafts else None
        if not campaign_id:
            return None
        query = urlencode({"SourceId": campaign_id, "CounterSource": "Campaign",
                           "CounterTiming": "Message", "CounterResolution": "Lifetime"})
        rows = self._rows("GET", f"statcounters?{query}")
        if not rows:
            return None
        row = rows[0]
        try:
            delivered = row["MessageSentCount"]
            bounces = row["MessageHardBouncedCount"] + row["MessageSoftBouncedCount"]
            return CampaignStats.from_counts(
                sent=delivered + bounces, delivered=delivered, bounces=bounces, opens=row["MessageOpenedCount"],
                clicks=row["MessageClickedCount"], unsubscribes=row["MessageUnsubscribedCount"],
            )
        except (KeyError, TypeError):
            raise ProviderError("unavailable", "Mailjet returned incomplete campaign statistics.") from None
