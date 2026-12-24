"""Moosend v3 campaign drafts (https://docs.moosend.com/api-documentation/articles/KnowledgeBase/54599-Create-a-draft-campaign).

The API requires the key in the HTTPS query string and reports some failures inside HTTP 200 responses.
Scheduling is disabled because its date format depends on the account's Time and date settings.
"""

from __future__ import annotations

from urllib.parse import quote, urlencode

from brindle.media.email.providers.base import (
    Audience, AuthKind, Capabilities, CampaignContent, CampaignRef, CampaignStats, CampaignStatus, EmailProvider,
    ProviderError, ProviderInfo, Segment,
)

_HOST = "api.moosend.com"
_STATUS = {0: "draft", 1: "sending", 3: "sent", 5: "scheduled", 6: "sending", 10: "gone", 11: "sending"}


class MoosendProvider(EmailProvider):
    info = ProviderInfo("moosend", "Moosend", "moosend", "Copy your API key from Moosend's Settings.")
    capabilities = Capabilities(can_schedule=False, segments=True, stats=True, auth=AuthKind.API_KEY)
    unsubscribe_html = '<a href="#unsubscribeLink#">Unsubscribe</a>'
    unsubscribe_text = "Unsubscribe: #unsubscribeLink#"
    show_error_details = False

    @classmethod
    def host_ok(cls, host: str) -> bool:
        return host == _HOST

    def _base_url(self) -> str:
        return f"https://{_HOST}/v3"

    def _headers(self) -> dict[str, str]:
        return {"Accept": "application/json", "Content-Type": "application/json"}

    def _request(self, method: str, path: str, payload: dict | None = None):
        key = self._credentials.reveal() if self._credentials else ""
        url = f"{self._base_url()}/{path}.json?{urlencode({'apikey': key})}"
        body = self._need_dict(self._call(method, url, payload), "Code", "Context")
        code = body["Code"]
        if code != 0:
            kind = {401: "auth", 403: "auth", 429: "rate_limited"}.get(code, "invalid")
            if isinstance(code, int) and code >= 500:
                kind = "unavailable" if method == "GET" else "unconfirmed"
            error = ProviderError(kind, "Moosend refused the email campaign request.")
            error.http = code if isinstance(code, int) else None
            raise error
        return body["Context"]

    def _list_audiences(self) -> list[Audience]:
        page = 1
        audiences = []
        while True:
            row = self._request("GET", f"lists/{page}/100")
            for item in row["MailingLists"]:
                list_id = quote(item["ID"], safe="")
                groups = self._request("GET", f"lists/{list_id}/segments")
                segments = tuple(Segment(str(segment["ID"]), segment["Name"]) for segment in groups["Segments"])
                audiences.append(Audience(item["ID"], item["Name"], item.get("ActiveMemberCount"), segments=segments))
            if page >= row["Paging"]["TotalPageCount"]:
                return audiences
            page += 1

    def _create_campaign(self, content: CampaignContent, audience_id: str, segment_id: str | None) -> CampaignRef:
        mailing_list = {"MailingListID": audience_id}
        if segment_id is not None:
            if not segment_id.isascii() or not segment_id.isdecimal() or int(segment_id) == 0:
                raise ProviderError("invalid", "Choose a Moosend segment.")
            mailing_list["SegmentID"] = segment_id
        new_id = self._request("POST", "campaigns/create", {
            "Name": content.name, "CampaignType": "Regular", "Subject": content.subject,
            "SenderEmail": content.sender.email, "ReplyToEmail": content.sender.reply_to or content.sender.email,
            "HTMLContent": f"<html><body>{self.unsubscribe_html}</body></html>", "MailingLists": [mailing_list],
        })
        if not isinstance(new_id, str) or not new_id:
            raise ProviderError("unconfirmed", "Moosend did not return a campaign ID.")
        return CampaignRef(self.info.key, new_id, extra={"list": audience_id, "segment": segment_id or ""})

    def _campaign_path(self, ref: CampaignRef) -> str:
        return f"campaigns/{quote(ref.campaign_id, safe='')}"

    def _upload_content(self, ref: CampaignRef, content: CampaignContent) -> CampaignRef:
        mailing_list = {"MailingListID": ref.extra["list"]}
        if ref.extra["segment"]:
            mailing_list["SegmentID"] = ref.extra["segment"]
        try:
            self._request("POST", f"{self._campaign_path(ref)}/update", {
                "Name": content.name, "Subject": content.subject, "SenderEmail": content.sender.email,
                "ReplyToEmail": content.sender.reply_to or content.sender.email, "HTMLContent": content.html,
                "MailingLists": [mailing_list],
            })
        except ProviderError as error:
            raise ProviderError(error.code, error.message, ref=ref) from None
        return ref

    def _discard(self, ref: CampaignRef) -> None:
        self._request("DELETE", f"{self._campaign_path(ref)}/delete")

    def _read_status(self, ref: CampaignRef) -> CampaignStatus:
        row = self._request("GET", f"{self._campaign_path(ref)}/view")
        return CampaignStatus(_STATUS.get(row["Status"], "unknown"))

    def _send_now(self, ref: CampaignRef) -> None:
        self._request("POST", f"{self._campaign_path(ref)}/send")

    def _read_stats(self, ref: CampaignRef) -> CampaignStats:
        row = self._request("GET", f"{self._campaign_path(ref)}/view-summary")
        try:
            return CampaignStats.from_counts(
                sent=row["Sent"], bounces=row["TotalBounces"], opens=row["UniqueOpens"],
                clicks=row["UniqueLinkClicks"], unsubscribes=row["TotalUnsubscribes"],
            )
        except (KeyError, TypeError):
            raise ProviderError("unavailable", "Moosend returned incomplete campaign statistics.") from None
