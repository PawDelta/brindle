"""Iterable's server-side API for marketing blast email campaigns.

https://api.iterable.com/api-docs
https://support.iterable.com/hc/en-us/articles/204780579-Iterable-API-Endpoints-and-Sample-Payloads
https://support.iterable.com/hc/en-us/articles/204780549-Lists-Overview
https://iterable.com/legal/master-services-agreement-060826/

Iterable archives unsent campaigns to remove them from use. Its campaign metrics endpoint returns CSV rather than
the JSON accepted by Media's email transport.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from brindle.media.email.providers.base import (
    Audience, AuthKind, CampaignContent, CampaignRef, CampaignStatus, Capabilities, Credentials, EmailProvider,
    EmailTransport, ProviderError, ProviderInfo,
)

_HOSTS = {"api.iterable.com", "api.eu.iterable.com"}
_SEND_LISTS = {"Standard", "Dynamic"}
_STATES = {"Draft": "draft", "Ready": "draft", "Running": "sending", "Scheduled": "scheduled",
           "Finished": "sent", "Aborted": "stopped"}
_UNSUBSCRIBE = "{{unsubscribeUrl}}"


class IterableProvider(EmailProvider):
    info = ProviderInfo(
        "iterable", "Iterable", "iterable",
        "Create a server-side key under Integrations → API Keys. Use https://api.iterable.com or https://api.eu.iterable.com.",
        key_label="server-side API key", requires_url=True, url_label="Data center URL",
    )
    capabilities = Capabilities(can_schedule=True, segments=False, stats=False, auth=AuthKind.API_KEY)
    unsubscribe_html = f'<a href="{_UNSUBSCRIBE}">Unsubscribe</a>'
    unsubscribe_text = f"Unsubscribe: {_UNSUBSCRIBE}"

    def __init__(self, transport: EmailTransport | None, credentials: Credentials | None, *, dry_run: bool = True) -> None:
        super().__init__(transport, credentials, dry_run=dry_run)
        if credentials and credentials.base_url not in {f"https://{host}" for host in _HOSTS}:
            raise ProviderError("invalid", "Choose the US or EU Iterable API URL shown in setup.")

    @classmethod
    def host_ok(cls, host: str) -> bool:
        return host in _HOSTS

    def request_host_ok(self, host: str) -> bool:
        return self.host_ok(host) and super().request_host_ok(host)

    def _base_url(self) -> str:
        assert self._credentials is not None
        return f"{self._credentials.base_url}/api"

    def _key(self) -> tuple[str, int | None]:
        assert self._credentials is not None
        key, colon, message_type = self._credentials.reveal().partition(":")
        if not key or (colon and not re.fullmatch(r"[1-9][0-9]{0,18}", message_type)):
            raise ProviderError("invalid", "Enter a server-side Iterable API key and, if needed, append :message-type-ID.")
        return key, int(message_type) if colon else None

    def _account_scope(self) -> str:
        # A data center hosts many projects. Only the API key identifies the selected project.
        return f"{self._base_url()}|{self._key()[0]}" if self._credentials else ""

    def _headers(self) -> dict[str, str]:
        return {"Api-Key": self._key()[0], "Content-Type": "application/json", "Accept": "application/json"}

    def verify(self) -> None:
        self._need_live()
        self._key()
        self._marketing_type()

    def _json(self, method: str, path: str, body: dict | None = None) -> dict:
        return self._need_dict(self._call(method, f"{self._base_url()}/{path}", body))

    def _confirmed(self, path: str, body: dict | None = None) -> None:
        answer = self._json("POST", path, body)
        if answer.get("code") != "Success" and answer.get("success") is not True:
            raise ProviderError("unconfirmed", "Iterable did not confirm the request.")

    def _rows(self, path: str, field: str) -> list[dict]:
        rows = self._json("GET", path).get(field)
        if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
            raise ProviderError("unavailable", "Iterable did not return the expected records.")
        return rows

    def _lists(self) -> list[dict]:
        rows = self._rows("lists", "lists")
        if any(type(row.get("id")) is not int or not isinstance(row.get("name"), str)
               or not isinstance(row.get("listType"), str) for row in rows):
            raise ProviderError("unavailable", "Iterable did not return its list metadata.")
        return rows

    def _list_audiences(self) -> list[Audience]:
        return [Audience(str(row["id"]), row["name"]) for row in self._lists() if row["listType"] in _SEND_LISTS]

    def _marketing_type(self) -> int:
        _, requested = self._key()
        channels = {row.get("id") for row in self._rows("channels", "channels")
                    if row.get("messageMedium") == "Email" and row.get("channelType") == "Marketing"
                    and type(row.get("id")) is int}
        choices = [row["id"] for row in self._rows("messageTypes", "messageTypes")
                   if type(row.get("channelId")) is int and row["channelId"] in channels
                   and type(row.get("id")) is int and (requested is None or row["id"] == requested)]
        if len(choices) != 1:
            raise ProviderError("invalid", "Choose an Iterable marketing email message type. Add its numeric ID after "
                                "the API key, separated by a colon.")
        return choices[0]

    def _plain_field(self, text: str) -> str:
        if "{{" in text.replace(self.unsubscribe_text, ""):
            raise ProviderError("invalid", "Remove Handlebars expressions from the plain email fields for Iterable.")
        return text

    def _envelope(self, content: CampaignContent) -> dict:
        return {"fromName": self._plain_field(content.sender.name), "fromEmail": content.sender.email,
                "replyToEmail": content.sender.reply_to or content.sender.email,
                "subject": self._plain_field(content.subject), "preheaderText": self._plain_field(content.preview_text)}

    def _create_campaign(self, content: CampaignContent, audience_id: str, segment_id: str | None) -> CampaignRef:
        rows = self._lists()
        selected = next((row["id"] for row in rows if str(row["id"]) == audience_id and row["listType"] in _SEND_LISTS), None)
        if selected is None:
            raise ProviderError("invalid", "Choose an Iterable send list.")
        exclusions = [row for row in rows if row["listType"] == "Suppression"]
        if any(type(row.get("isGlobalSuppressionEnabled")) is not bool for row in exclusions):
            raise ProviderError("not_ready", "Iterable did not confirm which suppression lists are global.")
        suppressed = [row["id"] for row in exclusions if row["isGlobalSuppressionEnabled"]]
        client_id = uuid4().hex
        self._confirmed("templates/email/upsert", {
            **self._envelope(content), "clientTemplateId": client_id, "name": f"brindle draft {client_id}",
            "html": "<html><body></body></html>", "messageTypeId": self._marketing_type(),
        })
        templates = self._rows(f"templates/getByClientTemplateId?clientTemplateId={client_id}", "templates")
        if len(templates) != 1 or type(templates[0].get("templateId")) is not int:
            raise ProviderError("unconfirmed", "Iterable did not identify the new base template.")
        template = templates[0]["templateId"]
        made = self._json("POST", "campaigns/create", {
            "name": content.name, "templateId": template, "listIds": [selected], "suppressionListIds": suppressed,
            "scheduleSend": False,
        })
        if type(made.get("campaignId")) is not int or made["campaignId"] <= 0:
            raise ProviderError("unconfirmed", "Iterable did not confirm the new campaign ID.")
        return CampaignRef(self.info.key, str(made["campaignId"]), extra={
            "audience": audience_id, "base_template": str(template), "suppression_lists": ",".join(map(str, suppressed)),
        })

    @staticmethod
    def _id(value: str) -> int:
        if not re.fullmatch(r"[1-9][0-9]{0,18}", value):
            raise ProviderError("invalid", "Iterable requires a numeric campaign or template ID.")
        return int(value)

    def _campaign(self, ref: CampaignRef) -> dict:
        return self._json("GET", f"campaigns/{self._id(ref.campaign_id)}")

    def _draft(self, ref: CampaignRef) -> dict:
        campaign = self._campaign(ref)
        if campaign.get("campaignState") not in ("Ready", "Draft"):
            raise ProviderError("not_ready", "Only an Iterable draft can be edited or sent from here.")
        required = [self._id(value) for value in ref.extra.get("suppression_lists", "").split(",") if value]
        suppressed = campaign.get("suppressionListIds", [])
        if (campaign.get("messageMedium") != "Email" or campaign.get("listIds") != [self._id(ref.extra.get("audience", ""))]
                or not isinstance(suppressed, list) or any(value not in suppressed for value in required)):
            raise ProviderError("not_ready", "Iterable did not confirm the approved audience and suppression lists.")
        template = ref.extra.get("template")
        if template and campaign.get("templateId") != self._id(template):
            raise ProviderError("not_ready", "The Iterable draft now uses a different template.")
        return campaign

    def _upload_content(self, ref: CampaignRef, content: CampaignContent) -> CampaignRef:
        try:
            draft = self._draft(ref)
            template = draft.get("templateId")
            base = ref.extra.get("base_template")
            if type(template) is not int or template <= 0 or str(template) == base:
                raise ProviderError("unconfirmed", "Iterable did not confirm the draft’s own template.")
            marker = "&#123;&#123;"
            html = content.html.replace("{{", marker).replace(self.unsubscribe_html.replace("{{", marker), self.unsubscribe_html)
            self._confirmed("templates/email/update", {
                **self._envelope(content), "templateId": template, "html": html, "plainText": self._plain_field(content.text),
            })
        except ProviderError as error:
            error.ref = ref
            raise
        self._drop_base_template(ref)
        extra = {key: value for key, value in ref.extra.items() if key != "base_template"}
        return CampaignRef(ref.provider, ref.campaign_id, ref.dry_run, {**extra, "template": str(template)})

    def _drop_base_template(self, ref: CampaignRef) -> None:
        base = ref.extra.get("base_template")
        if base:
            try:
                self._json("POST", "templates/bulkDelete", {"ids": [self._id(base)]})
            except ProviderError:
                pass  # The unused base is independent from the campaign's copy.

    def _discard(self, ref: CampaignRef) -> None:
        status = self.read_status(ref)
        if status is not None and status.state == "gone":
            return
        if status is None or status.state != "draft":
            raise ProviderError("not_ready", "Only an Iterable draft can be discarded.")
        self._json("POST", "campaigns/archive", {"campaignIds": [self._id(ref.campaign_id)]})
        self._drop_base_template(ref)

    def _read_status(self, ref: CampaignRef) -> CampaignStatus:
        campaign = self._campaign(ref)
        raw_state = campaign.get("campaignState")
        state = _STATES.get(raw_state, "unknown") if isinstance(raw_state, str) else "unknown"
        start = campaign.get("startAt")
        at = datetime.fromtimestamp(start / 1000, timezone.utc) if type(start) is int and 0 < start < 253402300799000 else None
        return CampaignStatus(state, at if state in ("scheduled", "sent") else None)

    def _send_now(self, ref: CampaignRef) -> None:
        self._ready(ref)
        self._confirmed(f"campaigns/{self._id(ref.campaign_id)}/send")

    def _schedule(self, ref: CampaignRef, at: datetime) -> datetime:
        self._ready(ref)
        at = at.astimezone(timezone.utc)
        if at.microsecond:
            at = at.replace(microsecond=0) + timedelta(seconds=1)
        self._confirmed(f"campaigns/{self._id(ref.campaign_id)}/schedule", {"sendAt": at.strftime("%Y-%m-%dT%H:%M:%SZ")})
        status = self._read_status(ref)
        if status.state != "scheduled" or status.at != at:
            raise ProviderError("unconfirmed", "Iterable did not confirm the requested schedule.")
        return at

    def _ready(self, ref: CampaignRef) -> None:
        campaign = self._draft(ref)
        if campaign.get("campaignState") != "Ready" or not ref.extra.get("template"):
            raise ProviderError("not_ready", "Only a prepared Iterable campaign can go out.")
