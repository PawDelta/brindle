"""Mautic's segment email REST API with Basic auth on the customer's installation.

https://devdocs.mautic.org/en/7.0/rest_api/emails.html
https://devdocs.mautic.org/en/7.3/rest_api/segments.html
https://devdocs.mautic.org/en/7.3/rest_api/authentication.html
https://docs.mautic.org/en/7.2/configuration/cron_jobs.html#send-scheduled-broadcasts-segment-emails-cron-job
https://docs.mautic.org/en/7.2/channels/emails.html#tokens

The broadcast cron job requires a publish-up date and can send to contacts added later.
Media leaves both dates unset and requests an explicit send.
The email record's counters cannot confirm whether a send finished or delivered to just part of the audience.
"""

from __future__ import annotations

import re

from brindle.media.email.providers.base import (
    Audience, AuthKind, CampaignContent, CampaignRef, CampaignStatus, Capabilities, ProviderError, ProviderInfo,
    BasicEmailProvider,
)

_TOKEN = re.compile(r"\{[a-z][\w-]*(?:[=:/][^{}]*)?\}", re.IGNORECASE)


class MauticProvider(BasicEmailProvider):
    info = ProviderInfo(
        "mautic", "Mautic", "mautic", "Enable HTTP Basic auth in Mautic’s API settings, then paste username:password.",
        key_label="username and password", requires_url=True,
    )
    capabilities = Capabilities(can_schedule=False, segments=False, stats=False, auth=AuthKind.API_KEY)
    unsubscribe_html = '<a href="{unsubscribe_url}">Unsubscribe</a>'
    unsubscribe_text = "Unsubscribe: {unsubscribe_url}"

    def _list_audiences(self) -> list[Audience]:
        url = f"{self._base_url()}/segments?publishedOnly=1&orderBy=id&limit=100"
        audiences: dict[str, Audience] = {}
        start = 0
        while True:
            body = self._need_dict(self._call("GET", f"{url}&start={start}"), "total", "lists")
            rows = body["lists"]
            if isinstance(rows, dict):
                rows = list(rows.values())
            if not isinstance(rows, list) or type(body["total"]) is not int:
                raise ProviderError("unavailable", "Mautic did not return its segments.")
            previous = len(audiences)
            for row in rows:
                if not isinstance(row, dict) or type(row.get("id")) is not int or not isinstance(row.get("name"), str):
                    raise ProviderError("unavailable", "Mautic did not return its segments.")
                audience = str(row["id"])
                audiences[audience] = Audience(audience, row["name"], kind="segment")
            start += len(rows)
            if start >= body["total"]:
                return list(audiences.values())
            if len(audiences) == previous:
                raise ProviderError("unavailable", "Mautic stopped returning segments before the list was complete.")

    def _email(self, method: str, path: str, data: dict | None = None) -> dict:
        response = self._call(method, f"{self._base_url()}/emails/{path}", data)
        email = self._need_dict(response, "email")["email"]
        if not isinstance(email, dict):
            raise ProviderError("unconfirmed", "Mautic did not return the email.")
        return email

    @staticmethod
    def _id(value: str) -> int:
        if not re.fullmatch(r"[1-9][0-9]{0,9}", value):
            raise ProviderError("invalid", "Mautic requires a numeric segment or email ID.")
        return int(value)

    @staticmethod
    def _is_draft(email: dict) -> bool:
        return (email.get("isPublished") is False and email.get("sentCount") == 0
                and email.get("publishUp") is None and email.get("publishDown") is None)

    def _validate_content(self, content: CampaignContent) -> None:
        fields = (content.subject, content.preview_text, content.sender.name,
                  content.html.replace(self.unsubscribe_html, "", 1),
                  content.text.removesuffix(self.unsubscribe_text))
        if any(_TOKEN.search(field) for field in fields):
            raise ProviderError("invalid", "Mautic would replace a token in this email. Remove it before sending.")

    def _create_campaign(self, content: CampaignContent, audience_id: str, segment_id: str | None) -> CampaignRef:
        self._validate_content(content)
        email = self._email("POST", "new", {
            "name": content.name, "subject": content.subject, "language": "en", "lists": [self._id(audience_id)],
            "emailType": "list", "isPublished": False, "template": "mautic_code_mode",
        })
        number = email.get("id")
        if type(number) is not int or number <= 0 or not self._is_draft(email):
            raise ProviderError("unconfirmed", "Mautic did not confirm the new draft email.")
        return CampaignRef(self.info.key, str(number), extra={"audience": audience_id})

    def _upload_content(self, ref: CampaignRef, content: CampaignContent) -> CampaignRef:
        try:
            self._validate_content(content)
            number = self._id(ref.campaign_id)
            if not self._is_draft(self._email("GET", str(number))):
                raise ProviderError("not_ready", "Only an unpublished Mautic draft can be edited.")
            self._email("PATCH", f"{number}/edit", {
                "name": content.name, "subject": content.subject, "preheaderText": content.preview_text,
                "fromName": content.sender.name, "fromAddress": content.sender.email,
                "replyToAddress": content.sender.reply_to or None, "customHtml": content.html, "plainText": content.text,
            })
        except ProviderError as error:
            error.ref = ref
            raise
        return ref

    def _read_status(self, ref: CampaignRef) -> CampaignStatus:
        email = self._email("GET", str(self._id(ref.campaign_id)))
        return CampaignStatus("draft" if self._is_draft(email) else "unknown")

    def _discard(self, ref: CampaignRef) -> None:
        status = self.read_status(ref)
        if status is not None and status.state == "gone":
            return
        if status is None or status.state != "draft":
            raise ProviderError("not_ready", "Only an unpublished Mautic draft can be discarded.")
        self._email("DELETE", f"{self._id(ref.campaign_id)}/delete")

    def _send_now(self, ref: CampaignRef) -> None:
        number = self._id(ref.campaign_id)
        draft = self._email("GET", str(number))
        if not self._is_draft(draft) or not draft.get("customHtml"):
            raise ProviderError("not_ready", "Mautic can only send an unpublished draft with content.")
        audience = self._id(ref.extra.get("audience", ""))
        published = self._email("PATCH", f"{number}/edit", {"isPublished": True, "lists": [audience]})
        targets = published.get("lists")
        if isinstance(targets, dict):
            targets = list(targets.values())
        if isinstance(targets, list):
            targets = [row.get("id") if isinstance(row, dict) else row for row in targets]
        if (published.get("isPublished") is not True or published.get("publishUp") is not None
                or published.get("publishDown") is not None or targets != [audience]):
            raise ProviderError("unconfirmed", "Mautic did not confirm the email was published for immediate sending.")
        try:
            response = self._call("POST", f"{self._base_url()}/emails/{number}/send")
        except ProviderError as error:
            if error.code == "unconfirmed":
                raise
            if error.http not in {400, 401, 403, 404, 429}:
                raise ProviderError("unconfirmed", "Mautic did not confirm the send. Check the email in Mautic.") from None
            try:
                restored = self._email("PATCH", f"{number}/edit", {"isPublished": False})
            except ProviderError:
                restored = {}
            if not self._is_draft(restored):
                raise ProviderError("unconfirmed", "Mautic refused the send but could not confirm that the draft "
                                    "was restored. Check the email in Mautic.") from None
            raise
        body = self._need_dict(response, "success", "sentCount", "failedRecipients")
        sent = body["sentCount"]
        if body["success"] != 1 or type(sent) is not int or sent <= 0 or body["failedRecipients"] != 0:
            raise ProviderError("unconfirmed", "Mautic did not confirm delivery to the segment. Check the email in Mautic.")
