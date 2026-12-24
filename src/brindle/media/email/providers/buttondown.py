"""Buttondown v1 emails: https://docs.buttondown.com/api-emails-publish."""

from datetime import datetime
from urllib.parse import quote

from .base import (
    Audience, AuthKind, Capabilities, CampaignContent, CampaignRef, CampaignStats, CampaignStatus,
    EmailProvider, ProviderError, ProviderInfo,
)


class ButtondownProvider(EmailProvider):
    info = ProviderInfo("buttondown", "Buttondown", "buttondown",
                        "Create an API key with newsletter read, email write, and sending access.")
    capabilities = Capabilities(True, False, True, AuthKind.API_KEY)

    @classmethod
    def host_ok(cls, host: str) -> bool:
        return host == "api.buttondown.com"

    def _base_url(self) -> str:
        return "https://api.buttondown.com/v1"

    def _headers(self) -> dict:
        return {"Authorization": f"Token {self._credentials.reveal()}", "Content-Type": "application/json",
                "X-API-Version": "2026-11-10"}

    def _list_audiences(self) -> list[Audience]:
        audiences = []
        page = 1
        while True:
            body = self._need_dict(self._call("GET", f"{self._base_url()}/newsletters?page={page}"), "results")
            audiences.extend(Audience(row["id"], row["name"], from_name=row.get("from_name") or "")
                             for row in self._rows_of(body["results"], id=str, name=str))
            if not body.get("next"):
                return audiences
            page += 1

    def _email(self, ref: CampaignRef) -> str:
        return f"{self._base_url()}/emails/{quote(ref.campaign_id, safe='')}"

    def _context(self, newsletter: str) -> dict:
        return {"Buttondown-Context": newsletter}

    def _create_campaign(self, content: CampaignContent, audience_id: str, segment_id: str | None) -> CampaignRef:
        response = self._call("POST", f"{self._base_url()}/emails", {
            "subject": content.subject, "body": "", "status": "draft", "archival_mode": "disabled",
        }, extra_headers=self._context(audience_id))
        return CampaignRef(self.info.key, self._campaign_id(self._need_dict(response).get("id")),
                           extra={"newsletter": audience_id})

    def _upload_content(self, ref: CampaignRef, content: CampaignContent) -> CampaignRef:
        try:
            self._call("PATCH", self._email(ref), {
                "subject": content.subject, "body": f"<!-- buttondown-editor-mode: fancy -->{content.html}",
            }, extra_headers=self._context(ref.extra["newsletter"]))
        except ProviderError as error:
            error.ref = ref
            raise
        return ref

    def _discard(self, ref: CampaignRef) -> None:
        if self._read_status(ref).state != "draft":
            raise ProviderError("invalid", "Only a Buttondown draft can be discarded.")
        self._call("DELETE", self._email(ref), extra_headers=self._context(ref.extra["newsletter"]))

    def _read_status(self, ref: CampaignRef) -> CampaignStatus:
        response = self._call("GET", self._email(ref), extra_headers=self._context(ref.extra["newsletter"]))
        email = self._object(response.body, status=str)
        at = self._iso_time(email.get("publish_date"))
        state = {
            "draft": "draft", "scheduled": "scheduled", "about_to_send": "sending", "in_flight": "sending",
            "resending": "sending", "throttled": "sending", "sent": "sent", "partially_sent": "stopped",
            "deleted": "gone",
        }.get(email["status"], "unknown")
        return CampaignStatus(state, at)

    def _publish(self, ref: CampaignRef, body: dict) -> dict:
        response = self._call("POST", f"{self._email(ref)}/publish", {"archival_mode": "disabled", **body},
                              extra_headers=self._context(ref.extra["newsletter"]))
        return self._object(response.body, status=str)

    def _schedule(self, ref: CampaignRef, at: datetime) -> datetime:
        email = self._publish(ref, {"publish_date": at.isoformat()})
        scheduled = self._iso_time(email.get("publish_date"))
        if email["status"] != "scheduled" or scheduled is None:
            raise ProviderError("unconfirmed", "Buttondown did not confirm the schedule.", ref=ref)
        return scheduled

    def _send_now(self, ref: CampaignRef) -> None:
        email = self._publish(ref, {})
        if email.get("status") not in ("about_to_send", "in_flight", "throttled", "sent"):
            raise ProviderError("unconfirmed", "Buttondown did not confirm that the email was queued.", ref=ref)

    def _read_stats(self, ref: CampaignRef) -> CampaignStats:
        response = self._call("GET", f"{self._email(ref)}/analytics", extra_headers=self._context(ref.extra["newsletter"]))
        data = self._object(response.body, attempts=int, deliveries=int, opens=int, clicks=int,
                            permanent_failures=int, unsubscriptions=int)
        return CampaignStats.from_counts(
            sent=data["attempts"], delivered=data["deliveries"], opens=data["opens"], clicks=data["clicks"],
            bounces=data["permanent_failures"], unsubscribes=data["unsubscriptions"],
        )
