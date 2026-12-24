"""Customer.io App API one-time sends (https://docs.customer.io/integrations/api/app/createnewsletter/).

Create requires an HTML body, so the draft starts with a placeholder. The variant endpoint replaces it.
For EU workspaces prefix the private key with eu:. If a subscription center is enabled, append :TOPIC_ID.
"""

from __future__ import annotations

from datetime import datetime, timezone
from math import ceil
from urllib.parse import quote

from brindle.media.email.providers.base import (
    Audience, AuthKind, Capabilities, CampaignContent, CampaignRef, CampaignStats, CampaignStatus, EmailProvider,
    ProviderError, ProviderInfo,
)

_HOSTS = {"api.customer.io", "api-eu.customer.io"}
_STATUS = {"drafted": "draft", "scheduled": "scheduled", "sending": "sending", "sent": "sent"}


class CustomerIOProvider(EmailProvider):
    info = ProviderInfo(
        "customerio", "Customer.io", "customerio",
        "Use a private App API key. Prefix it with eu: for EU workspaces and append :TOPIC_ID if using subscription topics.",
    )
    capabilities = Capabilities(can_schedule=True, segments=False, stats=True, auth=AuthKind.API_KEY)
    unsubscribe_html = '<a href="{% unsubscribe_url %}">Unsubscribe</a>'
    unsubscribe_text = "Unsubscribe: {% unsubscribe_url %}"
    show_error_details = False

    @classmethod
    def host_ok(cls, host: str) -> bool:
        return host in _HOSTS

    def _base_url(self) -> str:
        secret = self._credentials.reveal() if self._credentials else ""
        return "https://api-eu.customer.io/v1" if secret.startswith("eu:") else "https://api.customer.io/v1"

    def _key_and_topic(self) -> tuple[str, int | None]:
        secret = self._credentials.reveal() if self._credentials else ""
        key, delimiter, topic = secret.removeprefix("eu:").partition(":")
        if not key or (delimiter and not (topic.isascii() and topic.isdecimal() and int(topic) > 0)):
            raise ProviderError("auth", "Enter a Customer.io private key and a numeric topic ID if required.")
        return key, int(topic) if delimiter else None

    def _headers(self) -> dict[str, str]:
        key, _ = self._key_and_topic()
        return {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}

    def _list_audiences(self) -> list[Audience]:
        rows = self._need_dict(self._call("GET", f"{self._base_url()}/segments"), "segments")["segments"]
        return [Audience(str(item["id"]), item["name"], kind="segment") for item in rows]

    def _campaign_url(self, ref: CampaignRef) -> str:
        return f"{self._base_url()}/newsletters/{quote(ref.campaign_id, safe='')}"

    def _create_campaign(self, content: CampaignContent, audience_id: str, segment_id: str | None) -> CampaignRef:
        if not (audience_id.isascii() and audience_id.isdecimal() and int(audience_id) > 0):
            raise ProviderError("invalid", "Choose a Customer.io segment.")
        _, topic = self._key_and_topic()
        body = {
            "type": "email", "name": content.name, "subject": content.subject, "body": "<p>Draft</p>",
            "from": f"{content.sender.name} <{content.sender.email}>",
            "recipients": {"and": [{"or": [{"segment": {"id": int(audience_id)}}]}]},
        }
        if topic is not None:
            body["subscription_topic_id"] = topic
        row = self._need_dict(self._call("POST", f"{self._base_url()}/newsletters", body), "newsletter")["newsletter"]
        return CampaignRef(self.info.key, str(row["id"]))

    def _upload_content(self, ref: CampaignRef, content: CampaignContent) -> CampaignRef:
        try:
            url = self._campaign_url(ref)
            ids = self._need_dict(self._call("GET", url), "newsletter")["newsletter"].get("content_ids", [])
            if len(ids) != 1:
                raise ProviderError("not_ready", "Customer.io must have one editable message variant for this email.")
            body = {
                "subject": content.subject, "body": content.html, "body_plain": content.text,
                "preheader_text": content.preview_text, "reply_to_id": None,
            }
            if content.sender.reply_to:
                response = self._call("GET", f"{self._base_url()}/sender_identities")
                senders = self._need_dict(response, "sender_identities")["sender_identities"]
                matches = [row["id"] for row in senders
                           if row.get("email", "").casefold() == content.sender.reply_to.casefold()]
                if len(matches) != 1:
                    raise ProviderError("not_ready", "Choose a unique Customer.io sender identity for replies.")
                body["reply_to_id"] = matches[0]
            self._call("PUT", f"{url}/contents/{quote(str(ids[0]), safe='')}", body)
        except ProviderError as error:
            raise ProviderError(error.code, error.message, ref=ref) from None
        return ref

    def _discard(self, ref: CampaignRef) -> None:
        self._call("DELETE", self._campaign_url(ref))

    def _read_status(self, ref: CampaignRef) -> CampaignStatus:
        row = self._need_dict(self._call("GET", self._campaign_url(ref)), "newsletter")["newsletter"]
        state = _STATUS.get(row.get("send_state"), "unknown")
        stamp = row.get("scheduled_at") if state == "scheduled" else row.get("sent_at")
        return CampaignStatus(state, datetime.fromtimestamp(stamp, timezone.utc) if isinstance(stamp, int) else None)

    def _schedule(self, ref: CampaignRef, at: datetime) -> datetime:
        stamp = ceil(at.timestamp())
        self._call("POST", f"{self._campaign_url(ref)}/schedule",
                   {"scheduled_at": stamp, "timezone": "UTC", "tz_match_enabled": False})
        return datetime.fromtimestamp(stamp, timezone.utc)

    def _send_now(self, ref: CampaignRef) -> None:
        self._call("POST", f"{self._campaign_url(ref)}/send", {})

    def _read_stats(self, ref: CampaignRef) -> CampaignStats:
        body = self._need_dict(self._call("GET", f"{self._campaign_url(ref)}/metrics?type=email"), "metric")
        try:
            series = body["metric"]["series"]
            return CampaignStats.from_counts(
                sent=sum(series.get("sent", [])), delivered=sum(series.get("delivered", [])),
                opens=sum(series.get("opened", [])), clicks=sum(series.get("clicked", [])),
                bounces=sum(series.get("bounced", [])), unsubscribes=sum(series.get("unsubscribed", [])),
            )
        except (AttributeError, KeyError, TypeError):
            raise ProviderError("unavailable", "Customer.io returned incomplete campaign statistics.") from None
