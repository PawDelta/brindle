"""The interface every email tool plugs into.

Media writes the email; the customer's own email tool (Mailchimp, Klaviyo, ...) sends it to their own list.
brindle never sends mail itself and never stores the list: it only creates a campaign in the tool, schedules or
sends it there, and reads the numbers back.

A provider is a subclass of :class:`EmailProvider` that fills in the ``_`` methods (one HTTP call or two each) and
declares its ``info`` and ``capabilities``. The base class does the rest the same way for every provider:

* **dry run** (the default): nothing is created, scheduled or sent. The call is recorded in ``previews`` and answers
  with a reference marked ``dry_run``. Reads (audiences, stats) still go to the tool when it is connected.
* **capabilities**: asking for something the tool cannot do (scheduling, say) is refused up front with the code
  ``unsupported``, so the app can hide the control instead of failing at send time.
* **errors**: every failure becomes a :class:`ProviderError` with a short code and a plain sentence. The sentence is
  built here from the status and the tool's own ``detail`` text only: never from headers, the request, or the key.
* **secrets**: :class:`Credentials` hides its value from ``repr``, logs and errors.

How to add a provider is in ``providers/__init__.py``.
"""

from __future__ import annotations

import base64
import hashlib
import json
import re
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from enum import Enum
from typing import Any, ClassVar, Protocol
from urllib.parse import unquote, urlsplit

from brindle.media.adapters import HttpResponse
from brindle.media.sources.website import public_web_url


class AuthKind(str, Enum):
    API_KEY = "api_key"     # the person pastes a key from their tool
    OAUTH = "oauth"         # the person signs in to their tool and allows brindle


@dataclass(frozen=True)
class Capabilities:
    can_schedule: bool      # the tool can send at a chosen time (otherwise approving sends at once)
    segments: bool          # the tool can send to part of an audience
    stats: bool             # the tool can report opens and clicks
    auth: AuthKind
    publishing_requirement: str = ""   # plan or entitlement required for the publishing capabilities


@dataclass(frozen=True)
class ProviderInfo:
    key: str                # the registry key, stable: "mailchimp"
    name: str               # what the person sees: "Mailchimp"
    icon: str               # the app's icon key for it
    setup_help: str         # one plain line: where to find the key, or what Connect does
    key_label: str = "API key"
    requires_url: bool = False
    url_label: str = "Installation URL"


class ProviderError(Exception):
    """A failure with a code the app can act on and a sentence a person can read."""

    CODES = ("auth", "invalid", "rate_limited", "unavailable", "unconfirmed", "unsupported", "not_ready", "blocked",
             "other_account", "stale_draft")

    def __init__(self, code: str, message: str, *, ref: CampaignRef | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.ref = ref      # a campaign that was created before the failure, so it is not created twice
        self.http: int | None = None     # the tool's own answer code, where it gave one


class Credentials:
    """A secret that never prints. ``reveal`` is the one way to read it, used only to build a request header."""

    __slots__ = ("_secret", "base_url")

    def __init__(self, secret: str, *, base_url: str | None = None, basic_auth: bool = False) -> None:
        if not isinstance(secret, str) or not secret.strip() or len(secret) > 2048:
            raise ProviderError("invalid", "That credential does not look right. Paste it again.")
        if basic_auth:
            if re.search(r"[\x00-\x1f\x7f]", secret):
                raise ProviderError("invalid", "That username and password contains control characters.")
            self._secret = secret
        else:
            self._secret = secret.strip()
            if re.search(r"\s", self._secret):
                raise ProviderError("invalid", "That key does not look right. Paste it again, without spaces.")
        self.base_url = ""
        if base_url is not None:
            try:
                raw = base_url.strip()
                url = public_web_url(raw)
                path = unquote(urlsplit(url).path)
                if (not url.startswith("https://") or "?" in raw or "#" in raw or path.startswith("//")
                        or any(char in path for char in "\\%?#") or {".", ".."}.intersection(path.split("/"))):
                    raise ValueError
                self.base_url = url.rstrip("/")
            except ValueError:
                raise ProviderError("invalid", "Enter the public HTTPS URL of your email tool.") from None

    def reveal(self) -> str:
        return self._secret

    def __repr__(self) -> str:
        return "Credentials(<hidden>)"

    __str__ = __repr__

    def __reduce__(self):
        raise TypeError("credentials are not copied")


@dataclass(frozen=True)
class Segment:
    id: str
    name: str
    size: int | None = None


@dataclass(frozen=True)
class Audience:
    """A list or segment in the customer's tool. Only its name and size are read: never who is on it."""

    id: str
    name: str
    size: int | None = None
    kind: str = "list"                       # "list" or "segment"
    segments: tuple[Segment, ...] = ()       # parts of this audience it can be narrowed to
    from_name: str = ""                      # the tool's own default sender for it, where it has one
    from_email: str = ""


@dataclass(frozen=True)
class Sender:
    name: str = ""
    email: str = ""
    reply_to: str = ""

    def complete(self) -> bool:
        return bool(self.name.strip() and self.email.strip())


@dataclass(frozen=True)
class CampaignContent:
    name: str               # the campaign's own title in the tool
    subject: str
    preview_text: str
    html: str
    text: str
    sender: Sender


@dataclass(frozen=True)
class CampaignRef:
    provider: str
    campaign_id: str
    dry_run: bool = False
    extra: dict[str, str] = field(default_factory=dict)   # ids the tool needs again (Klaviyo's message id)

    def to_json(self) -> str:
        return json.dumps({"provider": self.provider, "campaignId": self.campaign_id, "dryRun": self.dry_run,
                           "extra": self.extra})

    @staticmethod
    def from_json(raw: str | None) -> CampaignRef | None:
        try:
            data = json.loads(raw or "")
            return CampaignRef(data["provider"], data["campaignId"], bool(data.get("dryRun")),
                               {str(k): str(v) for k, v in data.get("extra", {}).items()})
        except (ValueError, KeyError, TypeError, AttributeError):
            return None


@dataclass(frozen=True)
class Delivery:
    ref: CampaignRef
    status: str             # "scheduled", "sent" or "previewed" (a dry run)
    at: datetime | None     # when it goes, for "scheduled"
    dry_run: bool


@dataclass(frozen=True)
class CampaignStatus:
    """Where the tool says a campaign stands. ``state`` is one of:

    - ``draft``: made, not going out.
    - ``scheduled``: waiting for its time.
    - ``sending``: going out now (a tool that is still cancelling counts as sending until it says it has stopped).
    - ``sent``: finished going out.
    - ``cancelled``: a schedule taken back before any delivery, so nothing reached anyone.
    - ``stopped``: cancelled while going out, so some people may have it and the rest do not. Never sent again to
      everyone.
    - ``gone``: the tool no longer has the campaign (it answered 404). Set here, from the answer, by every provider
      alike. It does not mean nothing was delivered: a campaign that went out can be deleted afterwards.

    A tool's own word that fits none of them is reported as ``unknown`` and never guessed at."""

    state: str
    at: datetime | None = None     # when it goes (scheduled) or went (sent), where the tool says

    STATES = ("draft", "scheduled", "sending", "sent", "cancelled", "stopped", "gone", "unknown")


@dataclass(frozen=True)
class CampaignStats:
    """What the tool says a sent campaign did. Rates are fractions from 0 to 1, worked out here from the counts."""

    sent: int
    delivered: int
    opens: int              # people who opened (unique)
    clicks: int             # people who clicked (unique)
    unsubscribes: int
    bounces: int
    open_rate: float
    click_rate: float

    @staticmethod
    def from_counts(*, sent: int, bounces: int, opens: int, clicks: int, unsubscribes: int,
                    delivered: int | None = None) -> CampaignStats:
        sent, bounces = max(sent, 0), max(bounces, 0)
        delivered = max(sent - bounces, 0) if delivered is None else max(delivered, 0)
        rate = (lambda n: min(max(n, 0) / delivered, 1.0) if delivered else 0.0)
        return CampaignStats(sent, delivered, max(opens, 0), max(clicks, 0), max(unsubscribes, 0), bounces,
                             round(rate(opens), 4), round(rate(clicks), 4))

    def to_json(self) -> dict[str, Any]:
        return {"sent": self.sent, "delivered": self.delivered, "opens": self.opens, "clicks": self.clicks,
                "unsubscribes": self.unsubscribes, "bounces": self.bounces,
                "openRate": self.open_rate, "clickRate": self.click_rate}


@dataclass(frozen=True)
class Preview:
    """What a dry run would have done."""

    action: str             # "create", "schedule" or "send"
    campaign_id: str
    subject: str = ""
    at: datetime | None = None


class EmailTransport(Protocol):
    def request(self, method: str, url: str, *, headers: dict[str, str],
                json: dict[str, Any] | None) -> HttpResponse:
        """One HTTPS call to the tool. Any status comes back as a response; only a connection failure raises."""
        ...


def quarter_hour(at: datetime) -> datetime:
    """``at`` in UTC, moved forward to the next quarter hour (some tools only send on them)."""
    at = at.astimezone(timezone.utc)
    if at.second or at.microsecond:
        at += timedelta(minutes=1)
    at = at.replace(second=0, microsecond=0)
    return at + timedelta(minutes=(-at.minute) % 15)


def email_body_html(html: str) -> str:
    """Extract the rendered email body for providers that supply their own HTML document."""
    body = re.search(r"<body\b[^>]*>(.*)</body\s*>", html, re.IGNORECASE | re.DOTALL)
    return body[1] if body else html


def detail_of(body: dict[str, Any], secrets: tuple[str, ...] = ()) -> str:
    """The tool's own explanation from an error body, as one short line of text. Nothing else of the body is kept."""
    candidates: list[Any] = [body.get("detail"), body.get("title"), body.get("message")]
    errors = body.get("errors")
    if isinstance(errors, list) and errors and isinstance(errors[0], dict):
        candidates = [errors[0].get("detail"), errors[0].get("title"), errors[0].get("message"), *candidates]
    for item in candidates:
        if isinstance(item, str) and item.strip():
            for secret in secrets:
                if secret:
                    item = item.replace(secret, "…")
            return " ".join(item.split())[:200]
    return ""


class EmailProvider(ABC):
    """One customer's connection to one email tool."""

    info: ClassVar[ProviderInfo]
    capabilities: ClassVar[Capabilities]
    unsubscribe_html: ClassVar[str] = ""    # what the tool needs in every email's footer, in its own merge syntax
    unsubscribe_text: ClassVar[str] = ""    # the same for the plain-text version
    show_error_details: ClassVar[bool] = True

    def __init__(self, transport: EmailTransport | None, credentials: Credentials | None, *,
                 dry_run: bool = True) -> None:
        self.transport = transport
        self._credentials = credentials
        self.dry_run = dry_run
        self.previews: list[Preview] = []

    # -- what a provider fills in ------------------------------------------------------------------------------
    def host_ok(self, host: str) -> bool:
        """Whether ``host`` is one of the tool's own API hosts: the transport sends nothing anywhere else."""
        return False

    def request_host_ok(self, host: str) -> bool:
        if self.info.requires_url:
            return bool(host and self._credentials and host == urlsplit(self._credentials.base_url).hostname)
        return self.host_ok(host)

    @abstractmethod
    def _base_url(self) -> str: ...

    @abstractmethod
    def _headers(self) -> dict[str, str]:
        """The headers every call carries, the authorization among them."""

    @abstractmethod
    def _list_audiences(self) -> list[Audience]: ...

    @abstractmethod
    def _create_campaign(self, content: CampaignContent, audience_id: str, segment_id: str | None) -> CampaignRef:
        """Make an unsent draft. Upload content separately after the draft has been written down, unless the API
        requires it at creation and has no draft update operation."""

    @abstractmethod
    def _upload_content(self, ref: CampaignRef, content: CampaignContent) -> CampaignRef:
        """Put ``content`` into a campaign that exists, whatever it holds now. Safe to call again after a failure. A
        failure carries ``ref`` (with anything a later call needs in ``extra``). Answers the reference to keep."""

    @abstractmethod
    def _discard(self, ref: CampaignRef) -> None:
        """Delete a campaign that has not gone out."""

    @abstractmethod
    def _read_status(self, ref: CampaignRef) -> CampaignStatus:
        """Where the tool says the campaign stands."""

    def _schedule(self, ref: CampaignRef, at: datetime) -> datetime:
        """Schedule it; answers the time the tool will use (it may round)."""
        raise ProviderError("unsupported", f"{self.info.name} cannot schedule from here.")

    @abstractmethod
    def _send_now(self, ref: CampaignRef) -> CampaignRef | None:
        """Send the draft and optionally return the broadcast reference supplied by the provider."""
        ...

    def _read_stats(self, ref: CampaignRef) -> CampaignStats | None:
        return None

    # OAuth providers fill these in; an API-key provider never has them called.
    def authorize_url(self, redirect_uri: str, state: str) -> str:
        raise NotImplementedError(f"{self.info.name} does not sign in this way yet.")

    def exchange_code(self, code: str, redirect_uri: str) -> str:
        raise NotImplementedError(f"{self.info.name} does not sign in this way yet.")

    # -- the operations the rest of Media calls ---------------------------------------------------------------
    def connected(self) -> bool:
        return self._credentials is not None and self.transport is not None

    def account_id(self) -> str:
        scope = self._account_scope()
        if not scope:
            return self.info.key
        return f"{self.info.key}-{hashlib.sha256(scope.encode()).hexdigest()[:24]}"

    def _account_scope(self) -> str:
        return self._credentials.base_url if self.info.requires_url and self._credentials else ""

    def verify(self) -> None:
        """Raises ProviderError when the key is not accepted."""
        self._need_live()
        self._list_audiences()

    def list_audiences(self) -> list[Audience]:
        return self._list_audiences() if self.connected() else []

    def create_campaign(self, content: CampaignContent, audience_id: str, segment_id: str | None = None) -> CampaignRef:
        if not audience_id:
            raise ProviderError("invalid", "Choose who this email goes to.")
        if segment_id and not self.capabilities.segments:
            raise ProviderError("unsupported", f"{self.info.name} cannot send to part of an audience from here.")
        if self.dry_run:
            digest = hashlib.sha256(f"{audience_id}|{segment_id}|{content.subject}".encode()).hexdigest()[:12]
            ref = CampaignRef(self.info.key, f"dry-run-{digest}", dry_run=True)
            self.previews.append(Preview("create", ref.campaign_id, content.subject))
            return ref
        self._need_live()
        made = self._create_campaign(content, audience_id, segment_id)
        return CampaignRef(made.provider, made.campaign_id, made.dry_run, {**made.extra, "connection": self.connection_id()})

    def _own(self, ref: CampaignRef) -> None:
        """A campaign's id means something only in the account that made it. Every call that names one checks first
        that this connection is that account, so an id is never looked up, changed or deleted through another key (where
        it could be missing, or be a different customer's campaign)."""
        if ref.extra.get("connection") != self.connection_id():
            raise ProviderError("other_account", f"This campaign was made through a different {self.info.name} account "
                                                 "than the one connected now, so brindle does not touch it.")

    def schedule(self, ref: CampaignRef, at: datetime) -> Delivery:
        if not self.capabilities.can_schedule:
            raise ProviderError("unsupported", f"{self.info.name} cannot schedule from here. It sends when you approve.")
        if at.tzinfo is None:
            raise ProviderError("invalid", "The time to send needs a time zone.")
        if self.dry_run or ref.dry_run:
            self.previews.append(Preview("schedule", ref.campaign_id, at=at))
            return Delivery(ref, "previewed", at, True)
        self._need_live()
        self._own(ref)
        return Delivery(ref, "scheduled", self._schedule(ref, at), False)

    def send_now(self, ref: CampaignRef) -> Delivery:
        if self.dry_run or ref.dry_run:
            self.previews.append(Preview("send", ref.campaign_id))
            return Delivery(ref, "previewed", None, True)
        self._need_live()
        self._own(ref)
        broadcast = self._send_now(ref)
        return Delivery(broadcast or ref, "sent", None, False)

    def finish_content(self, ref: CampaignRef, content: CampaignContent) -> CampaignRef:
        """Put the content into a campaign that exists, whether or not it holds anything yet."""
        if self.dry_run or ref.dry_run:
            return ref
        self._need_live()
        self._own(ref)
        return self._upload_content(ref, content)

    def discard(self, ref: CampaignRef) -> None:
        """Delete a campaign that was made but must not go out (the email changed since)."""
        if self.dry_run or ref.dry_run:
            return
        self._need_live()
        self._own(ref)
        self._discard(ref)

    def read_status(self, ref: CampaignRef) -> CampaignStatus | None:
        """Where the tool says the campaign stands, or None for a preview that never reached the tool. A read, so it
        goes to the tool even in dry run."""
        if ref.dry_run:
            return None
        self._need_live()
        self._own(ref)
        try:
            return self._read_status(ref)
        except ProviderError as error:
            if error.http == 404:
                return CampaignStatus("gone")       # the tool no longer has it, so nothing can go out from it
            raise

    def owns(self, ref: CampaignRef) -> bool:
        """Whether ``ref`` was made through the account connected now."""
        return ref.dry_run or ref.extra.get("connection") == self.connection_id()

    def connection_id(self) -> str:
        """A short fingerprint of the key in use, so a campaign made through one key is never sent through another.
        It is a one-way hash: the key cannot be read back from it."""
        if not self._credentials:
            return ""
        scope = f"{self._credentials.base_url}|" if self.info.requires_url else ""
        secret = self._credentials.reveal()
        return hashlib.sha256(f"brindle-email|{self.info.key}|{scope}{secret}".encode()).hexdigest()[:16]

    def read_stats(self, ref: CampaignRef) -> CampaignStats | None:
        if not self.capabilities.stats or ref.dry_run or not self.connected():
            return None
        self._own(ref)
        return self._read_stats(ref)

    # -- the one way every provider talks -----------------------------------------------------------------------
    def _need_live(self) -> None:
        if not self.connected():
            raise ProviderError("auth", f"Connect {self.info.name} first.")

    def _request_secret(self) -> str:
        return self._credentials.reveal() if self._credentials else ""

    def _call(self, method: str, url: str, body: dict[str, Any] | None = None, *,
              extra_headers: dict[str, str] | None = None, mutating: bool | None = None) -> HttpResponse:
        """One call, any failure turned into a ProviderError. A write that fails in a way that leaves it unknown
        whether it happened (a dropped connection, a server error) says ``unconfirmed``: it is never repeated."""
        if self.transport is None:
            raise ProviderError("auth", f"Connect {self.info.name} first.")
        writes = method != "GET" if mutating is None else mutating
        target = urlsplit(url)
        if target.scheme != "https" or target.username is not None or not self.request_host_ok(target.hostname or ""):
            raise ProviderError("blocked", f"brindle only talks to {self.info.name}'s own address.")
        if self.info.requires_url and not url.startswith(f"{self._credentials.base_url}/"):
            raise ProviderError("blocked", f"brindle only talks to the connected {self.info.name} installation.")
        headers = {**self._headers(), **(extra_headers or {})}
        try:
            response = self.transport.request(method, url, headers=headers, json=body)
        except Exception:   # the cause may carry request details: say only that it did not get through
            raise ProviderError("unconfirmed" if writes else "unavailable",
                                f"Could not reach {self.info.name}. Check your connection.") from None
        if 200 <= response.status < 300:
            return response
        secret = self._credentials.reveal() if self._credentials else ""
        error = _error_for(self.info.name, response, writes, (secret, self._request_secret()),
                           show_detail=self.show_error_details and not self.info.requires_url)
        error.http = response.status
        raise error

    def _need_dict(self, response: HttpResponse, *keys: str) -> dict[str, Any]:
        body = response.body
        if not isinstance(body, dict) or any(key not in body for key in keys):
            raise self._shape_error()
        return body

    def _shape_error(self) -> ProviderError:
        return ProviderError("unconfirmed", f"{self.info.name} answered in a way brindle did not expect.")

    def _object(self, value: Any, **fields: type) -> dict[str, Any]:
        if not isinstance(value, dict) or any(type(value.get(key)) is not kind for key, kind in fields.items()):
            raise self._shape_error()
        return value

    def _rows_of(self, value: Any, **fields: type) -> list[dict[str, Any]]:
        if not isinstance(value, list):
            raise self._shape_error()
        return [self._object(item, **fields) for item in value]

    def _iso_time(self, value: Any) -> datetime | None:
        if value is None:
            return None
        try:
            at = datetime.fromisoformat(value)
        except (TypeError, ValueError):
            raise self._shape_error() from None
        if at.tzinfo is None:
            raise self._shape_error()
        return at

    def _campaign_id(self, value: Any) -> str:
        if not isinstance(value, (str, int)) or isinstance(value, bool) or not re.fullmatch(r"[A-Za-z0-9_-]+", str(value)):
            raise ProviderError("unconfirmed", f"{self.info.name} did not return a campaign ID.")
        return str(value)


class BasicEmailProvider(EmailProvider):
    """A JSON API with a username and secret in the Basic header."""

    def __init__(self, transport: EmailTransport | None, credentials: Credentials | None, *, dry_run: bool = True) -> None:
        super().__init__(transport, credentials, dry_run=dry_run)
        if credentials:
            username, _, secret = credentials.reveal().partition(":")
            if not username or not secret:
                raise ProviderError("invalid", f"Enter your {self.info.name} username followed by a colon and its secret.")

    def _base_url(self) -> str:
        assert self._credentials is not None
        return f"{self._credentials.base_url}/api"

    def _headers(self) -> dict[str, str]:
        assert self._credentials is not None
        encoded = base64.b64encode(self._credentials.reveal().encode()).decode("ascii")
        return {"Authorization": f"Basic {encoded}", "Content-Type": "application/json", "Accept": "application/json"}


def _error_for(name: str, response: HttpResponse, writes: bool, secrets: tuple[str, ...],
               *, show_detail: bool) -> ProviderError:
    status = response.status
    detail = detail_of(response.body, secrets) if show_detail and isinstance(response.body, dict) else ""
    suffix = f" ({detail})" if detail else ""
    if status in (401, 403):
        return ProviderError("auth", f"{name} did not accept the key. Paste it again, or check what it may do.{suffix}")
    if status == 429:
        return ProviderError("rate_limited", f"{name} says too many requests. Try again in a minute.")
    if status >= 500:
        return ProviderError("unconfirmed" if writes else "unavailable",
                             f"{name} had a problem on its side.{' Check there before sending again.' if writes else ''}")
    return ProviderError("invalid", f"{name} refused this.{suffix}")
