"""Ghost Admin API email-only posts: https://docs.ghost.org/admin-api/posts/email-only-posts."""

import base64
import hmac
import json
import re
from datetime import datetime, timezone
from urllib.parse import quote, urlencode, urlsplit, urlunsplit

from .base import (
    Audience, AuthKind, Capabilities, CampaignContent, CampaignRef, CampaignStatus,
    Credentials, EmailProvider, EmailTransport, ProviderError, ProviderInfo,
)


def _jwt_part(value: dict) -> str:
    return base64.urlsafe_b64encode(json.dumps(value, separators=(",", ":")).encode()).decode().rstrip("=")


class GhostProvider(EmailProvider):
    info = ProviderInfo("ghost", "Ghost", "ghost",
                        "In Ghost Admin → Integrations, create a custom integration. Paste its HTTPS API URL, "
                        "a vertical bar, and its Admin API key.", "API URL|Admin API key")
    # The documented post response exposes opens, but has no unique click count.
    capabilities = Capabilities(True, False, False, AuthKind.API_KEY)
    # Ghost errors can reference the signed token, which differs from the stored credential.
    show_error_details = False

    def __init__(self, transport: EmailTransport | None, credentials: Credentials | None, *, dry_run: bool = True) -> None:
        super().__init__(transport, credentials, dry_run=dry_run)
        self._admin_url = ""
        if credentials:
            origin, _, key = credentials.reveal().partition("|")
            try:
                url = urlsplit(origin)
                if (url.scheme != "https" or not url.hostname or url.username is not None or url.query
                        or url.fragment or not re.fullmatch(r"[A-Za-z0-9.-]+", url.hostname)
                        or not re.fullmatch(r"[a-fA-F0-9]{24}:[a-fA-F0-9]{64}", key)):
                    raise ValueError
                # Validate the port before using the exact origin the operator configured.
                if url.port is not None and not 0 < url.port < 65536:
                    raise ValueError
            except ValueError:
                raise ProviderError("invalid", "Enter the Ghost HTTPS API URL and Admin API key separated by |.") from None
            path = url.path.rstrip("/")
            if not path.endswith("/ghost/api/admin"):
                path += "/ghost/api/admin"
            self._admin_url = urlunsplit(("https", url.netloc, path, "", ""))

    def host_ok(self, host: str) -> bool:
        return bool(host) and host == urlsplit(self._admin_url).hostname

    def _base_url(self) -> str:
        return self._admin_url

    def _headers(self) -> dict:
        key_id, secret = self._credentials.reveal().split("|", 1)[1].split(":")
        now = int(datetime.now(timezone.utc).timestamp())
        prefix = ".".join((
            _jwt_part({"alg": "HS256", "typ": "JWT", "kid": key_id}),
            _jwt_part({"iat": now, "exp": now + 300, "aud": "/admin/"}),
        ))
        signature = hmac.digest(bytes.fromhex(secret), prefix.encode(), "sha256")
        token = f"{prefix}.{base64.urlsafe_b64encode(signature).decode().rstrip('=')}"
        return {"Authorization": f"Ghost {token}", "Accept-Version": "v5.0", "Content-Type": "application/json"}

    def _list_audiences(self) -> list[Audience]:
        audiences = []
        page = 1
        while page:
            body = self._need_dict(self._call("GET", f"{self._base_url()}/newsletters/?limit=50&page={page}"),
                                   "newsletters")
            audiences.extend(
                Audience(row["slug"], row["name"], from_name=row.get("sender_name") or "",
                         from_email=row.get("sender_email") or "")
                for row in self._rows_of(body["newsletters"], slug=str, name=str, status=str)
                if row["status"] == "active"
            )
            meta = self._object(body.get("meta", {}))
            page = self._object(meta.get("pagination", {})).get("next")
            if page is not None and type(page) is not int:
                raise self._shape_error()
        return audiences

    def _post(self, ref: CampaignRef) -> str:
        return f"{self._base_url()}/posts/{quote(ref.campaign_id, safe='')}/"

    def _create_campaign(self, content: CampaignContent, audience_id: str, segment_id: str | None) -> CampaignRef:
        response = self._call("POST", f"{self._base_url()}/posts/",
                              {"posts": [{"title": content.subject, "status": "draft"}]})
        post = self._single_post(response.body)
        return CampaignRef(self.info.key, self._campaign_id(post.get("id")), extra={"newsletter": audience_id})

    def _read_post(self, ref: CampaignRef) -> dict:
        return self._single_post(self._call("GET", self._post(ref)).body)

    def _single_post(self, body: dict) -> dict:
        posts = self._rows_of(self._object(body, posts=list)["posts"], status=str)
        if len(posts) != 1:
            raise self._shape_error()
        return posts[0]

    def _update(self, ref: CampaignRef, fields: dict, query: dict) -> dict:
        post = self._read_post(ref)
        if post.get("status") != "draft":
            raise ProviderError("invalid", "Only a Ghost draft can be changed from here.", ref=ref)
        body = {"posts": [{**fields, "updated_at": self._object(post, updated_at=str)["updated_at"]}]}
        response = self._call("PUT", f"{self._post(ref)}?{urlencode(query)}", body)
        return self._single_post(response.body)

    def _upload_content(self, ref: CampaignRef, content: CampaignContent) -> CampaignRef:
        try:
            self._update(ref, {"title": content.subject, "html": content.html}, {"source": "html"})
        except ProviderError as error:
            error.ref = ref
            raise
        return ref

    def _discard(self, ref: CampaignRef) -> None:
        if self._read_status(ref).state != "draft":
            raise ProviderError("invalid", "Only a Ghost draft can be discarded.")
        self._call("DELETE", self._post(ref))

    def _read_status(self, ref: CampaignRef) -> CampaignStatus:
        post = self._read_post(ref)
        at = self._iso_time(post.get("published_at"))
        if post.get("status") == "sent":
            email = self._object(post["email"], status=str) if post.get("email") is not None else {}
            state = {"submitted": "sent", "pending": "sending", "submitting": "sending"}.get(
                email.get("status"), "unknown",
            )
            return CampaignStatus(state, at)
        return CampaignStatus({"draft": "draft", "scheduled": "scheduled"}.get(post.get("status"), "unknown"), at)

    def _schedule(self, ref: CampaignRef, at: datetime) -> datetime:
        self._update(ref, {"status": "scheduled", "published_at": at.isoformat(), "email_only": True},
                     {"newsletter": ref.extra["newsletter"]})
        return at

    def _send_now(self, ref: CampaignRef) -> None:
        post = self._update(ref, {"status": "published", "email_only": True}, {"newsletter": ref.extra["newsletter"]})
        if not post.get("email") or self._object(post["email"], status=str)["status"] == "failed":
            raise ProviderError("unconfirmed", "Ghost did not confirm that the newsletter was queued.", ref=ref)
