"""MailerLite campaigns (https://developers.mailerlite.com/api/campaigns).

Live HTML uploads require a MailerLite plan that allows custom HTML via API.
Groups are selectable audiences. MailerLite segments are independent of groups.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from brindle.media.email.providers.base import (
    Audience, AuthKind, CampaignContent, CampaignRef, CampaignStats, CampaignStatus,
    Capabilities, EmailProvider, ProviderError, ProviderInfo,
)


class MailerLiteProvider(EmailProvider):
    info = ProviderInfo("mailerlite", "MailerLite", "mailerlite", "Generate a token under Integrations → MailerLite API.")
    capabilities = Capabilities(can_schedule=True, segments=False, stats=True, auth=AuthKind.API_KEY)
    unsubscribe_html = '<a href="{$unsubscribe}">Unsubscribe</a>'

    @classmethod
    def host_ok(cls, host: str) -> bool:
        return host == "connect.mailerlite.com"

    def _base_url(self) -> str:
        return "https://connect.mailerlite.com/api"

    def _headers(self) -> dict[str, str]:
        token = self._credentials.reveal() if self._credentials else ""
        return {"Authorization": f"Bearer {token}", "Accept": "application/json", "Content-Type": "application/json"}

    def _list_audiences(self) -> list[Audience]:
        audiences = []
        page = 1
        while True:
            body = self._need_dict(self._call("GET", f"{self._base_url()}/groups?limit=100&page={page}"), "data")
            audiences.extend(Audience(str(item["id"]), item["name"], item.get("active_count")) for item in body["data"])
            if page >= (body.get("meta") or {}).get("last_page", page):
                return audiences
            page += 1

    def _url(self, ref: CampaignRef) -> str:
        return f"{self._base_url()}/campaigns/{ref.campaign_id}"

    def _create_campaign(self, content: CampaignContent, audience_id: str, segment_id: str | None) -> CampaignRef:
        if not audience_id.isascii() or not audience_id.isdecimal() or not content.sender.complete():
            raise ProviderError("invalid", "Choose a MailerLite group and enter the sender name and email address.")
        body = self._need_dict(self._call("POST", self._base_url() + "/campaigns", {
            "name": content.name, "type": "regular", "groups": [audience_id], "emails": [_email_fields(content)],
        }), "data")
        return CampaignRef(self.info.key, str(body["data"]["id"]))

    def _upload_content(self, ref: CampaignRef, content: CampaignContent) -> CampaignRef:
        try:
            self._call("PUT", self._url(ref), {
                "name": content.name, "emails": [{**_email_fields(content), "content": content.html}],
            })
        except ProviderError as error:
            raise ProviderError(error.code, error.message, ref=ref) from None
        return ref

    def _discard(self, ref: CampaignRef) -> None:
        self._call("DELETE", self._url(ref))

    def _campaign(self, ref: CampaignRef) -> dict:
        return self._need_dict(self._call("GET", self._url(ref)), "data")["data"]

    def _read_status(self, ref: CampaignRef) -> CampaignStatus:
        data = self._campaign(ref)
        if data.get("is_stopped"):
            return CampaignStatus("stopped")
        if data.get("is_currently_sending_out"):
            return CampaignStatus("sending")
        status = {"draft": "draft", "ready": "scheduled", "sent": "sent", "sending": "sending"}
        return CampaignStatus(status.get(data["status"], "unknown"))

    def _schedule(self, ref: CampaignRef, at: datetime) -> datetime:
        timezones = self._need_dict(self._call("GET", self._base_url() + "/timezones"), "data")
        utc = next((zone["id"] for zone in timezones["data"]
                    if zone["name"] in ("UTC", "Etc/UTC", "Etc/GMT")), None)
        if utc is None:
            raise ProviderError("unavailable", "MailerLite did not provide a UTC time zone for scheduling.")
        when = at.astimezone(timezone.utc)
        if when.second or when.microsecond:
            when = (when + timedelta(minutes=1)).replace(second=0, microsecond=0)
        self._call("POST", self._url(ref) + "/schedule", {
            "delivery": "scheduled",
            "schedule": {"date": when.strftime("%Y-%m-%d"), "hours": when.strftime("%H"),
                         "minutes": when.strftime("%M"), "timezone_id": int(utc)},
        })
        return when

    def _send_now(self, ref: CampaignRef) -> None:
        self._call("POST", self._url(ref) + "/schedule", {"delivery": "instant"})

    def _read_stats(self, ref: CampaignRef) -> CampaignStats | None:
        stats = self._campaign(ref).get("stats")
        if not stats:
            return None
        return CampaignStats.from_counts(
            sent=stats["sent"], bounces=stats["hard_bounces_count"] + stats["soft_bounces_count"],
            opens=stats["unique_opens_count"], clicks=stats["unique_clicks_count"],
            unsubscribes=stats["unsubscribes_count"],
        )


def _email_fields(content: CampaignContent) -> dict[str, str]:
    email = {"subject": content.subject, "from": content.sender.email, "from_name": content.sender.name}
    if content.sender.reply_to:
        email["reply_to"] = content.sender.reply_to
    return email
