"""beehiiv v2 Send API: https://developers.beehiiv.com/api-reference/posts/create."""

from datetime import datetime, timezone
from urllib.parse import quote

from .base import (
    Audience, AuthKind, Capabilities, CampaignContent, CampaignRef, CampaignStats, CampaignStatus,
    EmailProvider, ProviderError, ProviderInfo,
)


class BeehiivProvider(EmailProvider):
    info = ProviderInfo("beehiiv", "beehiiv", "beehiiv",
                        "Create an API key in Settings → API. Sending requires Pro or Enterprise.")
    capabilities = Capabilities(True, False, True, AuthKind.API_KEY, "Pro or Enterprise")

    @classmethod
    def host_ok(cls, host: str) -> bool:
        return host == "api.beehiiv.com"

    def _base_url(self) -> str:
        return "https://api.beehiiv.com/v2/publications"

    def _headers(self) -> dict:
        return {"Authorization": f"Bearer {self._credentials.reveal()}", "Content-Type": "application/json"}

    def _list_audiences(self) -> list[Audience]:
        audiences = []
        page = 1
        while True:
            body = self._need_dict(self._call("GET", f"{self._base_url()}?page={page}"), "data")
            audiences.extend(Audience(row["id"], row["name"]) for row in self._rows_of(body["data"], id=str, name=str))
            pages = body.get("total_pages", page)
            if type(pages) is not int:
                raise self._shape_error()
            if page >= pages:
                return audiences
            page += 1

    def _posts(self, publication: str) -> str:
        return f"{self._base_url()}/{quote(publication, safe='')}/posts"

    def _post(self, ref: CampaignRef) -> str:
        return f"{self._posts(ref.extra['publication'])}/{quote(ref.campaign_id, safe='')}"

    def _create_campaign(self, content: CampaignContent, audience_id: str, segment_id: str | None) -> CampaignRef:
        body = self._need_dict(self._call("POST", self._posts(audience_id), {
            "title": content.name or content.subject, "body_content": "<p></p>", "status": "draft",
            "recipients": {"email": {"tier_ids": ["free", "premium"]}, "web": {"tier_ids": []}},
        }), "data")
        return CampaignRef(self.info.key, self._campaign_id(self._object(body["data"]).get("id")),
                           extra={"publication": audience_id})

    def _read_post(self, ref: CampaignRef, *, stats: bool = False) -> dict:
        response = self._call("GET", self._post(ref) + ("?expand=stats" if stats else ""))
        if response.status == 202:
            raise ProviderError("not_ready", "beehiiv is still creating this draft.", ref=ref)
        return self._object(self._need_dict(response, "data")["data"])

    def _upload_content(self, ref: CampaignRef, content: CampaignContent) -> CampaignRef:
        try:
            self._read_post(ref)
            self._call("PATCH", self._post(ref), {
                "title": content.name or content.subject, "body_content": content.html,
                "email_settings": {"email_subject_line": content.subject, "email_preview_text": content.preview_text,
                                   "from_address": content.sender.email},
            })
        except ProviderError as error:
            error.ref = ref
            raise
        return ref

    def _discard(self, ref: CampaignRef) -> None:
        if self._read_status(ref).state != "draft":
            raise ProviderError("invalid", "Only a beehiiv draft can be discarded.")
        self._call("DELETE", self._post(ref))

    def _read_status(self, ref: CampaignRef) -> CampaignStatus:
        post = self._read_post(ref)
        publish_date = post.get("publish_date")
        at = None
        if publish_date is not None:
            if type(publish_date) is not int:
                raise self._shape_error()
            try:
                at = datetime.fromtimestamp(publish_date, timezone.utc)
            except (OverflowError, OSError, ValueError):
                raise self._shape_error() from None
        status = self._object(post, status=str)["status"]
        if status == "confirmed":
            return CampaignStatus("scheduled" if at and at > datetime.now(timezone.utc) else "sent", at)
        return CampaignStatus("draft" if status == "draft" else "unknown", at)

    def _schedule(self, ref: CampaignRef, at: datetime) -> datetime:
        self._call("PATCH", self._post(ref), {"status": "confirmed", "scheduled_at": at.isoformat()})
        return at

    def _send_now(self, ref: CampaignRef) -> None:
        self._read_post(ref)
        self._call("PATCH", self._post(ref), {"status": "confirmed"})

    def _read_stats(self, ref: CampaignRef) -> CampaignStats | None:
        stats = self._read_post(ref, stats=True).get("stats")
        email = self._object(stats).get("email") if stats is not None else None
        if email is None:
            return None
        self._object(email, recipients=int, delivered=int, unique_opens=int, unique_clicks=int, unsubscribes=int)
        return CampaignStats.from_counts(
            sent=email["recipients"], delivered=email["delivered"], bounces=0,
            opens=email["unique_opens"], clicks=email["unique_clicks"], unsubscribes=email["unsubscribes"],
        )
