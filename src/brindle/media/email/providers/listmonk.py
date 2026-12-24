"""listmonk's JSON API on the customer's own installation.

https://listmonk.app/docs/apis/apis/
https://listmonk.app/docs/apis/lists/
https://listmonk.app/docs/apis/campaigns/
https://listmonk.app/docs/apis/templates/
https://listmonk.app/docs/templating/

The API uses the installation's default campaign template. The stock template renders the HTML as supplied.
The campaign counters do not document the unique engagement and delivery totals Media needs for stats.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from email.errors import HeaderParseError
from email.headerregistry import Address

from brindle.media.email.providers.base import (
    Audience, AuthKind, CampaignContent, CampaignRef, CampaignStatus, Capabilities, ProviderError, ProviderInfo,
    BasicEmailProvider,
)

_UNSUBSCRIBE = "{{ UnsubscribeURL }}"
_STATES = {"draft": "draft", "scheduled": "scheduled", "running": "sending", "finished": "sent", "cancelled": "stopped"}


def _literal(value: str) -> str:
    # listmonk treats these fields as Go templates. Media content is literal apart from its unsubscribe link.
    return value.replace("{{", '{{ "{{" }}')


def _list_id(value: str) -> int:
    if not re.fullmatch(r"[1-9][0-9]{0,9}", value):
        raise ProviderError("invalid", "Choose a valid listmonk list.")
    return int(value)


def _timestamp(value: object) -> datetime | None:
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value)
        except ValueError:
            return None
        if parsed.tzinfo is not None:
            return parsed
    return None


class ListmonkProvider(BasicEmailProvider):
    info = ProviderInfo(
        "listmonk", "listmonk", "listmonk", "Create an API user under Admin → Users and paste its username:token.",
        key_label="API username and token", requires_url=True,
    )
    capabilities = Capabilities(can_schedule=True, segments=False, stats=False, auth=AuthKind.API_KEY)
    unsubscribe_html = f'<p><a href="{_UNSUBSCRIBE}">Unsubscribe</a></p>'
    unsubscribe_text = f"Unsubscribe: {_UNSUBSCRIBE}"

    def _list_audiences(self) -> list[Audience]:
        response = self._call("GET", f"{self._base_url()}/lists?status=active&per_page=all")
        data = self._need_dict(response, "data")["data"]
        if not isinstance(data, dict) or "results" not in data:
            raise ProviderError("unavailable", "listmonk did not return its lists.")
        rows = data["results"]
        if rows is None and data.get("total", 0) == 0:
            return []
        if not isinstance(rows, list) or any(not isinstance(row, dict) or type(row.get("id")) is not int
                                             or not isinstance(row.get("name"), str) for row in rows):
            raise ProviderError("unavailable", "listmonk did not return its lists.")
        return [Audience(str(row["id"]), row["name"], row.get("subscriber_count")) for row in rows]

    def _campaign_url(self, ref: CampaignRef) -> str:
        return f"{self._base_url()}/campaigns/{_list_id(ref.campaign_id)}"

    def _campaign(self, method: str, url: str, body: dict | None = None, *, mutating: bool | None = None) -> dict:
        response = self._call(method, url, body, mutating=mutating)
        data = self._need_dict(response, "data")["data"]
        if not isinstance(data, dict):
            raise ProviderError("unconfirmed", "listmonk did not return the campaign.")
        return data

    def _payload(self, content: CampaignContent, audience: str, *, empty: bool) -> dict:
        sender = content.sender
        try:
            from_email = str(Address(display_name=sender.name, addr_spec=sender.email)) if sender.email else ""
        except (HeaderParseError, ValueError):
            raise ProviderError("invalid", "Enter a valid sender name and email address for listmonk.") from None
        headers = [{"Reply-To": _literal(sender.reply_to)}] if sender.reply_to else []
        html = _literal(content.html).replace(_literal(self.unsubscribe_html), self.unsubscribe_html)
        plain = _literal(content.text).replace(_literal(self.unsubscribe_text), self.unsubscribe_text)
        return {
            "name": content.name, "subject": _literal(content.subject), "from_email": _literal(from_email),
            "lists": [_list_id(audience)], "type": "regular", "messenger": "email", "content_type": "html",
            "body": "" if empty else html, "altbody": "" if empty else plain, "headers": headers,
        }

    def _create_campaign(self, content: CampaignContent, audience_id: str, segment_id: str | None) -> CampaignRef:
        data = self._campaign("POST", f"{self._base_url()}/campaigns", self._payload(content, audience_id, empty=True))
        campaign_id = data.get("id")
        if type(campaign_id) is not int or campaign_id <= 0:
            raise ProviderError("unconfirmed", "listmonk did not confirm the new campaign ID.")
        return CampaignRef(self.info.key, str(campaign_id), extra={"audience": audience_id})

    def _upload_content(self, ref: CampaignRef, content: CampaignContent) -> CampaignRef:
        try:
            self._campaign("PUT", self._campaign_url(ref), self._payload(content, ref.extra.get("audience", ""), empty=False))
        except ProviderError as error:
            error.ref = ref
            raise
        return ref

    def _discard(self, ref: CampaignRef) -> None:
        status = self.read_status(ref)
        if status is not None and status.state == "gone":
            return
        if status is None or status.state != "draft":
            raise ProviderError("not_ready", "Only a listmonk draft can be discarded.")
        self._call("DELETE", self._campaign_url(ref))

    def _read_status(self, ref: CampaignRef) -> CampaignStatus:
        data = self._campaign("GET", self._campaign_url(ref))
        status = data.get("status")
        state = _STATES.get(status, "unknown") if isinstance(status, str) else "unknown"
        at = _timestamp(data.get("send_at" if state == "scheduled" else "started_at"))
        return CampaignStatus(state, at if state in ("scheduled", "sent") else None)

    def _send_now(self, ref: CampaignRef) -> None:
        data = self._campaign("PUT", f"{self._campaign_url(ref)}/status", {"status": "running"})
        if data.get("status") not in ("running", "finished"):
            raise ProviderError("unconfirmed", "listmonk did not confirm that sending started.")

    def _schedule(self, ref: CampaignRef, at: datetime) -> datetime:
        url = self._campaign_url(ref)
        current = self._campaign("GET", url)
        if current.get("status") != "draft":
            raise ProviderError("not_ready", "Only a listmonk draft can be scheduled.")
        at = at.astimezone(timezone.utc)
        if at.microsecond:
            at = at.replace(microsecond=0) + timedelta(seconds=1)
        fields = ("name", "subject", "from_email", "type", "messenger", "content_type", "body", "altbody",
                  "headers", "template_id", "tags", "attribs", "archive", "archive_template_id", "archive_meta", "archive_slug")
        body = {key: current[key] for key in fields if current.get(key) is not None}
        body.update(lists=[_list_id(ref.extra.get("audience", ""))], send_at=at.strftime("%Y-%m-%dT%H:%M:%SZ"))
        updated = self._campaign("PUT", url, body, mutating=False)
        if updated.get("status") != "draft" or _timestamp(updated.get("send_at")) != at:
            raise ProviderError("not_ready", "listmonk did not save the requested send time on the draft.")
        planned = self._campaign("PUT", f"{url}/status", {"status": "scheduled"})
        scheduled = _timestamp(planned.get("send_at"))
        if planned.get("status") != "scheduled" or scheduled != at:
            raise ProviderError("unconfirmed", "listmonk did not confirm the requested schedule.")
        return at
