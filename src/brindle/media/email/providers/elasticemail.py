"""Elastic Email Marketing campaigns (https://docs.elasticemail.com/docs/api-reference/v4/campaigns/add-campaign).

The published v4 endpoints create and update campaigns and their account-owned templates. Campaign names are
the API identifiers, so each new draft gets a distinct name. Dispatch changes the draft to Active, optionally
with a UTC ScheduleFor (https://docs.elasticemail.com/docs/sending/scheduled-sending).
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import datetime, timezone
from email.utils import formataddr
from hashlib import sha256
from urllib.parse import quote, urlencode
from uuid import uuid4

from brindle.media.adapters import parse_stamp
from brindle.media.email.providers.base import (
    Audience, AuthKind, Capabilities, CampaignContent, CampaignRef, CampaignStatus, EmailProvider,
    ProviderError, ProviderInfo,
)

_HOST = "api.elasticemail.com"
_PAGE = 100
_STATUS = {"Draft": "draft", "Processing": "sending", "Sending": "sending", "Completed": "sent",
           "Paused": "stopped", "Cancelled": "stopped", "Deleted": "gone"}
_RECIPIENT_FIELDS = {"list": "ListNames", "segment": "SegmentNames"}


class ElasticEmailProvider(EmailProvider):
    info = ProviderInfo(
        "elasticemail", "Elastic Email", "elasticemail",
        "In Elastic Email, open Settings, then Manage API Keys, and create a key for your Email Marketing account.",
    )
    capabilities = Capabilities(can_schedule=True, segments=False, stats=False, auth=AuthKind.API_KEY)
    unsubscribe_html = '<a href="{unsubscribe}">Unsubscribe</a>'
    unsubscribe_text = "Unsubscribe: {unsubscribe}"
    show_error_details = False

    @classmethod
    def host_ok(cls, host: str) -> bool:
        return host == _HOST

    def _base_url(self) -> str:
        return f"https://{_HOST}/v4"

    def _headers(self) -> dict[str, str]:
        key = self._credentials.reveal() if self._credentials else ""
        return {"X-ElasticEmail-ApiKey": key, "Content-Type": "application/json"}

    def _pages(self, resource: str) -> Iterator[dict]:
        offset = 0
        while True:
            query = urlencode({"limit": _PAGE, "offset": offset})
            response = self._call("GET", f"{self._base_url()}/{resource}?{query}")
            if response.items is None or any(not isinstance(item, dict) for item in response.items):
                raise ProviderError("unavailable", "Elastic Email returned an unexpected audience response.")
            yield from response.items
            if len(response.items) < _PAGE:
                return
            offset += _PAGE

    def _list_audiences(self) -> list[Audience]:
        lists = [Audience(f"list:{name}", name) for row in self._pages("lists")
                 if (name := row.get("ListName"))]
        segments = [Audience(f"segment:{name}", name, kind="segment") for row in self._pages("segments")
                    if (name := row.get("Name"))]
        return [*lists, *segments]

    def _campaign_url(self, ref: CampaignRef) -> str:
        return f"{self._base_url()}/campaigns/{quote(ref.campaign_id, safe='')}"

    def _recipients(self, audience_id: str) -> dict:
        kind, _, name = audience_id.partition(":")
        if kind not in _RECIPIENT_FIELDS or not name.strip():
            raise ProviderError("invalid", "Choose an Elastic Email list or segment.")
        return {_RECIPIENT_FIELDS[kind]: [name]}

    def _create_campaign(self, content: CampaignContent, audience_id: str, segment_id: str | None) -> CampaignRef:
        title = content.name.replace("/", "-")
        name = f"{title} - {uuid4().hex[:12]}"
        response = self._call("POST", f"{self._base_url()}/campaigns", {
            "Name": name, "Status": "Draft", "Recipients": self._recipients(audience_id),
        })
        created = self._need_dict(response, "Name", "Status")
        if created["Name"] != name or created["Status"] != "Draft":
            raise ProviderError("unconfirmed", "Elastic Email did not confirm the expected draft.")
        return CampaignRef(self.info.key, name, extra={"audience": audience_id})

    def _draft(self, ref: CampaignRef) -> dict:
        row = self._need_dict(self._call("GET", self._campaign_url(ref)), "Name", "Status")
        if row["Name"] != ref.campaign_id or row["Status"] != "Draft":
            raise ProviderError("not_ready", "Elastic Email no longer reports this campaign as an editable draft.")
        return row

    def _template_name(self, ref: CampaignRef) -> str:
        return "brindle-" + sha256(ref.campaign_id.encode()).hexdigest()[:24]

    def _upload_content(self, ref: CampaignRef, content: CampaignContent) -> CampaignRef:
        try:
            self._draft(ref)
            name = self._template_name(ref)
            templates = f"{self._base_url()}/templates"
            template_url = f"{templates}/{name}"
            template = {"Name": name, "TemplateScope": "Personal", "Subject": content.subject, "Body": [
                {"ContentType": "HTML", "Content": content.html}, {"ContentType": "PlainText", "Content": content.text},
            ]}
            # A lost response can leave the named template in place. Look up the same name before writing.
            try:
                self._call("GET", template_url)
            except ProviderError as error:
                if error.http != 404:
                    raise
                self._call("POST", templates, template)
            else:
                self._call("PUT", template_url, template)
            message = {"TemplateName": name, "From": formataddr((content.sender.name, content.sender.email)),
                       "Subject": content.subject}
            if content.sender.reply_to:
                message["ReplyTo"] = content.sender.reply_to
            self._call("PUT", self._campaign_url(ref), {
                "Name": ref.campaign_id, "Status": "Draft", "Recipients": self._recipients(ref.extra["audience"]),
                "Content": [message],
            })
        except ProviderError as error:
            raise ProviderError(error.code, error.message, ref=ref) from None
        return ref

    def _discard(self, ref: CampaignRef) -> None:
        self._call("DELETE", self._campaign_url(ref))

    def _read_status(self, ref: CampaignRef) -> CampaignStatus:
        row = self._need_dict(self._call("GET", self._campaign_url(ref)), "Status")
        status = row["Status"]
        if status == "Active":
            at = parse_stamp((row.get("Options") or {}).get("ScheduleFor"))
            if at is not None and at > datetime.now(timezone.utc):
                return CampaignStatus("scheduled", at)
            return CampaignStatus("sending")
        return CampaignStatus(_STATUS.get(status, "unknown"))

    def _activate(self, ref: CampaignRef, at: datetime | None) -> None:
        row = self._draft(ref)
        content = row.get("Content") or []
        if len(content) != 1 or content[0].get("TemplateName") != self._template_name(ref):
            raise ProviderError("not_ready", "Attach the Elastic Email template before sending this campaign.")
        options = {"SendAtLocalTime": False}
        if at is not None:
            options["ScheduleFor"] = at.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
        self._call("PUT", self._campaign_url(ref), {
            "Name": ref.campaign_id, "Status": "Active", "Recipients": self._recipients(ref.extra["audience"]),
            "Content": content, "Options": options,
        })

    def _schedule(self, ref: CampaignRef, at: datetime) -> datetime:
        if at <= datetime.now(timezone.utc):
            raise ProviderError("invalid", "Choose a future time for this Elastic Email campaign.")
        self._activate(ref, at)
        return at

    def _send_now(self, ref: CampaignRef) -> None:
        self._activate(ref, None)
