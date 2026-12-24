"""SendGrid Marketing Campaigns Single Sends (https://www.twilio.com/docs/sendgrid/api-reference/single-sends).

Connect with KEY:SUPPRESSION_GROUP_ID. The verified Sender Identity supplies the From and Reply-To details.
"""

from __future__ import annotations

from datetime import datetime, timezone
from urllib.parse import quote, urlsplit

from brindle.media.adapters import parse_stamp
from brindle.media.email.providers.base import (
    Audience, AuthKind, Capabilities, CampaignContent, CampaignRef, CampaignStats, CampaignStatus, EmailProvider,
    ProviderError, ProviderInfo,
)

_HOST = "api.sendgrid.com"
# "Triggered" is SendGrid's terminal campaign status after it accepts the send for dispatch.
_STATUS = {"draft": "draft", "scheduled": "scheduled", "triggered": "sent"}


class SendGridProvider(EmailProvider):
    info = ProviderInfo(
        "sendgrid", "SendGrid Marketing Campaigns", "sendgrid",
        "Enter a SendGrid API key followed by a colon and the unsubscribe group's numeric ID.",
        key_label="API key:group ID",
    )
    capabilities = Capabilities(can_schedule=True, segments=False, stats=True, auth=AuthKind.API_KEY)
    unsubscribe_html = '<a href="<%asm_group_unsubscribe_raw_url%>">Unsubscribe</a>'
    unsubscribe_text = "Unsubscribe: <%asm_group_unsubscribe_raw_url%>"
    show_error_details = False

    @classmethod
    def host_ok(cls, host: str) -> bool:
        return host == _HOST

    def _base_url(self) -> str:
        return f"https://{_HOST}/v3"

    def _key_and_group(self) -> tuple[str, int]:
        key, _, group = (self._credentials.reveal() if self._credentials else "").partition(":")
        if not key or not (group.isascii() and group.isdecimal() and int(group) > 0):
            raise ProviderError("auth", "Enter the SendGrid API key and numeric unsubscribe group ID.")
        return key, int(group)

    def _headers(self) -> dict[str, str]:
        key, _ = self._key_and_group()
        return {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}

    def _list_audiences(self) -> list[Audience]:
        audiences = []
        for resource, field, kind in (("lists", "result", "list"), ("segments/2.0", "results", "segment")):
            url = f"{self._base_url()}/marketing/{resource}"
            seen = set()
            while url and url not in seen:
                seen.add(url)
                body = self._need_dict(self._call("GET", url), field)
                size_key = "contacts_count" if kind == "segment" else "contact_count"
                audiences.extend(
                    Audience(f"segment:{row['id']}" if kind == "segment" else row["id"],
                             row["name"], row.get(size_key), kind=kind)
                    for row in body[field]
                )
                next_url = (body.get("_metadata") or {}).get("next") or ""
                parsed = urlsplit(next_url)
                url = next_url if parsed.hostname == _HOST and parsed.path == f"/v3/marketing/{resource}" else ""
        return audiences

    def _campaign_url(self, ref: CampaignRef) -> str:
        return f"{self._base_url()}/marketing/singlesends/{quote(ref.campaign_id, safe='')}"

    def _create_campaign(self, content: CampaignContent, audience_id: str, segment_id: str | None) -> CampaignRef:
        if audience_id.startswith("segment:"):
            chosen = audience_id.removeprefix("segment:")
            if not chosen:
                raise ProviderError("invalid", "Choose a SendGrid segment.")
            targets = {"segment_ids": [chosen]}
        else:
            targets = {"list_ids": [audience_id]}
        response = self._call("POST", f"{self._base_url()}/marketing/singlesends", {
            "name": content.name, "send_to": targets,
        })
        return CampaignRef(self.info.key, str(self._need_dict(response, "id")["id"]))

    def _upload_content(self, ref: CampaignRef, content: CampaignContent) -> CampaignRef:
        try:
            _, group = self._key_and_group()
            response = self._call("GET", f"{self._base_url()}/verified_senders")
            rows = self._need_dict(response, "results")["results"]
            matches = [row for row in rows if row.get("verified") and (
                row.get("from_email", "").casefold() == content.sender.email.casefold()
            ) and (not content.sender.reply_to or row.get("reply_to", "").casefold() == content.sender.reply_to.casefold())]
            if len(matches) != 1:
                raise ProviderError("not_ready", "Choose a unique verified SendGrid Sender with the matching reply address.")
            self._call("PATCH", self._campaign_url(ref), {"email_config": {
                "sender_id": matches[0]["id"], "subject": content.subject, "html_content": content.html,
                "plain_content": content.text, "generate_plain_content": False, "suppression_group_id": group,
            }})
        except ProviderError as error:
            raise ProviderError(error.code, error.message, ref=ref) from None
        return ref

    def _discard(self, ref: CampaignRef) -> None:
        self._call("DELETE", self._campaign_url(ref))

    def _read_status(self, ref: CampaignRef) -> CampaignStatus:
        row = self._need_dict(self._call("GET", self._campaign_url(ref)), "status")
        state = _STATUS.get(row["status"], "unknown")
        at = parse_stamp(row.get("send_at")) if state in ("scheduled", "sent") else None
        return CampaignStatus(state, at)

    def _schedule(self, ref: CampaignRef, at: datetime) -> datetime:
        self._call("PUT", f"{self._campaign_url(ref)}/schedule", {"send_at": at.astimezone(timezone.utc).isoformat()})
        return at

    def _send_now(self, ref: CampaignRef) -> None:
        self._call("PUT", f"{self._campaign_url(ref)}/schedule", {"send_at": "now"})

    def _read_stats(self, ref: CampaignRef) -> CampaignStats:
        url = f"{self._base_url()}/marketing/stats/singlesends/{quote(ref.campaign_id, safe='')}?aggregated_by=total"
        rows = self._need_dict(self._call("GET", url), "results")["results"]
        stats = rows[0]["stats"] if rows else {}
        delivered = stats.get("delivered", 0)
        bounces = stats.get("bounces", 0)
        return CampaignStats.from_counts(
            sent=stats.get("requests", delivered + bounces),
            delivered=delivered, bounces=bounces, opens=stats.get("unique_opens", 0),
            clicks=stats.get("unique_clicks", 0), unsubscribes=stats.get("unsubscribes", 0),
        )
