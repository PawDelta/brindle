"""Mailchimp, through its Marketing API (https://mailchimp.com/developer/marketing/api/).

A campaign is made in two calls (``POST /campaigns`` with the audience and the subject, then ``PUT
/campaigns/{id}/content`` with the HTML), checked with ``GET /campaigns/{id}/send-checklist`` and then sent
(``POST .../actions/send``) or scheduled (``POST .../actions/schedule``, on a quarter hour, in UTC). Numbers come from
``GET /reports/{id}``. ``GET /campaigns/{id}`` says where a campaign stands (save, schedule, sending, sent...) and
``DELETE /campaigns/{id}`` removes one that has not gone out.

The key is used as HTTP Basic auth with any user name. Mailchimp keys end in ``-usNN``: that suffix names the data
centre, so calls go to ``https://usNN.api.mailchimp.com/3.0``. A key without one uses ``https://api.mailchimp.com/3.0``,
the one root the current reference documents.
"""

from __future__ import annotations

import base64
import re
from datetime import datetime
from urllib.parse import urlencode

from brindle.media.email.providers.base import (
    Audience, AuthKind, Capabilities, CampaignContent, CampaignRef, CampaignStats, CampaignStatus, Credentials,
    EmailProvider, EmailTransport, ProviderError, ProviderInfo, Segment, quarter_hour,
)

_DC = re.compile(r"-([a-z]{2}\d{1,2})$")
_HOST = re.compile(r"^(?:[a-z]{2}\d{1,2}\.)?api\.mailchimp\.com$")
_PAGE = 100
# Mailchimp's campaign statuses (save, paused, schedule, sending, sent, canceling, canceled, archived) by what they mean.
# A schedule taken back returns to ``save``. ``canceling`` and ``canceled`` are a send cancelled while going out, which
# can leave some people with the email already, so they are never read as "nothing went out".
_STATUS = {"save": "draft", "schedule": "scheduled", "sending": "sending", "sent": "sent",
           "canceling": "sending", "canceled": "stopped"}


class MailchimpProvider(EmailProvider):
    info = ProviderInfo(
        key="mailchimp", name="Mailchimp", icon="mailchimp",
        setup_help="In Mailchimp, open your profile, then Extras, then API keys, and choose Create A Key.",
    )
    capabilities = Capabilities(can_schedule=True, segments=True, stats=True, auth=AuthKind.API_KEY)
    # Mailchimp refuses to send a campaign without its unsubscribe link and the list's postal address.
    unsubscribe_html = '<a href="*|UNSUB|*">Unsubscribe</a><br>*|HTML:LIST_ADDRESS_HTML|*'
    unsubscribe_text = "Unsubscribe: *|UNSUB|*\n*|LIST:ADDRESS|*"

    def __init__(self, transport: EmailTransport | None, credentials: Credentials | None, *,
                 dry_run: bool = True) -> None:
        super().__init__(transport, credentials, dry_run=dry_run)

    @classmethod
    def host_ok(cls, host: str) -> bool:
        return bool(_HOST.fullmatch(host.lower()))

    def _base_url(self) -> str:
        found = _DC.search(self._credentials.reveal()) if self._credentials else None
        return f"https://{found[1]}.api.mailchimp.com/3.0" if found else "https://api.mailchimp.com/3.0"

    def _headers(self) -> dict[str, str]:
        key = self._credentials.reveal() if self._credentials else ""
        token = base64.b64encode(f"brindle:{key}".encode()).decode()
        return {"Authorization": f"Basic {token}", "Accept": "application/json", "Content-Type": "application/json"}

    def _list_audiences(self) -> list[Audience]:
        query = urlencode({"count": _PAGE, "fields": "lists.id,lists.name,lists.stats.member_count,"
                           "lists.campaign_defaults.from_name,lists.campaign_defaults.from_email"})
        body = self._need_dict(self._call("GET", f"{self._base_url()}/lists?{query}"), "lists")
        audiences = []
        for item in body["lists"]:
            segments = self._segments(str(item["id"])) if self.capabilities.segments else ()
            defaults = item.get("campaign_defaults") or {}
            audiences.append(Audience(
                id=str(item["id"]), name=str(item.get("name", "")),
                size=_count((item.get("stats") or {}).get("member_count")), segments=segments,
                from_name=str(defaults.get("from_name") or ""), from_email=str(defaults.get("from_email") or ""),
            ))
        return audiences

    def _segments(self, list_id: str) -> tuple[Segment, ...]:
        query = urlencode({"count": _PAGE, "fields": "segments.id,segments.name,segments.member_count"})
        body = self._need_dict(self._call("GET", f"{self._base_url()}/lists/{list_id}/segments?{query}"), "segments")
        return tuple(Segment(str(s["id"]), str(s.get("name", "")), _count(s.get("member_count")))
                     for s in body["segments"])

    def _create_campaign(self, content: CampaignContent, audience_id: str, segment_id: str | None) -> CampaignRef:
        if not content.sender.complete():
            raise ProviderError("invalid", "Add the name and address your emails come from, then try again.")
        recipients: dict = {"list_id": audience_id}
        if segment_id:
            if not segment_id.isdigit():
                raise ProviderError("invalid", "That part of the audience is not one Mailchimp knows.")
            recipients["segment_opts"] = {"saved_segment_id": int(segment_id)}
        created = self._need_dict(self._call("POST", f"{self._base_url()}/campaigns", {
            "type": "regular", "recipients": recipients,
            "settings": {"subject_line": content.subject, "preview_text": content.preview_text,
                         "title": content.name, "from_name": content.sender.name,
                         "reply_to": content.sender.reply_to or content.sender.email},
        }), "id")
        return CampaignRef(self.info.key, str(created["id"]))

    def _upload_content(self, ref: CampaignRef, content: CampaignContent) -> CampaignRef:
        try:
            self._call("PUT", f"{self._base_url()}/campaigns/{ref.campaign_id}/content",
                       {"html": content.html, "plain_text": content.text}, mutating=True)
        except ProviderError as error:
            # the campaign exists, empty: hand it back so it is finished or cleared, not made twice
            raise ProviderError(error.code, error.message, ref=ref) from None
        return ref

    def _discard(self, ref: CampaignRef) -> None:
        self._call("DELETE", f"{self._base_url()}/campaigns/{ref.campaign_id}")

    def _read_status(self, ref: CampaignRef) -> CampaignStatus:
        body = self._need_dict(self._call(
            "GET", f"{self._base_url()}/campaigns/{ref.campaign_id}?{urlencode({'fields': 'status,send_time'})}"),
            "status")
        state = _STATUS.get(str(body["status"]).lower(), "unknown")
        at = None
        if isinstance(body.get("send_time"), str) and body["send_time"]:
            try:
                at = datetime.fromisoformat(body["send_time"])
            except ValueError:
                at = None
        return CampaignStatus(state, at)

    def _check_ready(self, ref: CampaignRef) -> None:
        body = self._need_dict(self._call("GET", f"{self._base_url()}/campaigns/{ref.campaign_id}/send-checklist"),
                               "is_ready")
        if body["is_ready"]:
            return
        problems = [str(item.get("details") or item.get("heading") or "")
                    for item in body.get("items", []) if isinstance(item, dict) and item.get("type") == "error"]
        problems = [" ".join(p.split())[:160] for p in problems if p]
        raise ProviderError("not_ready", "Mailchimp says this email is not ready: "
                            + ("; ".join(problems[:2]) or "open it in Mailchimp to see why."))

    def _schedule(self, ref: CampaignRef, at: datetime) -> datetime:
        self._check_ready(ref)
        when = quarter_hour(at)
        self._call("POST", f"{self._base_url()}/campaigns/{ref.campaign_id}/actions/schedule",
                   {"schedule_time": when.strftime("%Y-%m-%dT%H:%M:%S+00:00")})
        return when

    def _send_now(self, ref: CampaignRef) -> None:
        self._check_ready(ref)
        self._call("POST", f"{self._base_url()}/campaigns/{ref.campaign_id}/actions/send")

    def _read_stats(self, ref: CampaignRef) -> CampaignStats | None:
        body = self._need_dict(self._call("GET", f"{self._base_url()}/reports/{ref.campaign_id}"), "emails_sent")
        bounces = body.get("bounces") or {}
        opens = body.get("opens") or {}
        clicks = body.get("clicks") or {}
        return CampaignStats.from_counts(
            sent=_count(body["emails_sent"]) or 0,
            bounces=(_count(bounces.get("hard_bounces")) or 0) + (_count(bounces.get("soft_bounces")) or 0),
            opens=_count(opens.get("unique_opens")) or 0,
            clicks=_count(clicks.get("unique_subscriber_clicks", clicks.get("unique_clicks"))) or 0,
            unsubscribes=_count(body.get("unsubscribed")) or 0,
        )


def _count(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None
