"""Publishing adapters with an account-scoped, injected HTTP transport.

The caller supplies authentication through the transport. The adapter keeps
dry-run previews in memory without recording credentials.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, BinaryIO, ClassVar, Protocol

from brindle.media import files, networks
from brindle.media.clock import Clock
from brindle.media.types import Account, Draft, DraftKind, DraftState, Handoff, Media, Platform, Receipt

if TYPE_CHECKING:
    from brindle.media.metrics import PostStats


@dataclass(frozen=True)
class HttpResponse:
    status: int
    body: dict[str, Any] = field(default_factory=dict)
    headers: dict[str, str] = field(default_factory=dict)
    items: list[Any] | None = None


class HttpClient(Protocol):
    def request(self, method: str, url: str, *, account: Account | None,
                json: dict[str, Any] | None, headers: dict[str, str]) -> HttpResponse:
        """Send a request. A public read passes None and uses no account credentials."""
        ...


def parse_stamp(value: Any) -> datetime | None:
    """A timezone-aware time from an ISO string (Z or +0000 accepted) or epoch seconds."""
    try:
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return datetime.fromtimestamp(value, timezone.utc)
        text = str(value).replace("Z", "+00:00")
        if len(text) > 5 and text[-5] in "+-" and text[-3] != ":":
            text = f"{text[:-2]}:{text[-2:]}"
        parsed = datetime.fromisoformat(text)
    except (TypeError, ValueError, OverflowError, OSError):
        return None
    return parsed if parsed.tzinfo is not None else None


def count(value: Any) -> int | None:
    """A metric as an int when the network reports one (YouTube sends strings)."""
    try:
        return None if value is None or isinstance(value, bool) else int(value)
    except (TypeError, ValueError):
        return None


@dataclass(frozen=True)
class Preview:
    account_id: str
    draft_id: str
    revision: int
    kind: DraftKind
    text: str
    target: str | None
    media: tuple[Media, ...] = ()


# Networks where brindle publishes new posts only; replies and DMs are the person's.
_POST_ONLY = frozenset({Platform.LINKEDIN, Platform.INSTAGRAM, Platform.FACEBOOK, Platform.YOUTUBE, Platform.TIKTOK})


def handoff(draft: Draft) -> Handoff:
    if draft.state is DraftState.YOU_SEND or draft.kind is DraftKind.THREAD:
        return Handoff.YOU_SEND
    if draft.platform in _POST_ONLY and draft.kind in (DraftKind.REPLY, DraftKind.DM):
        return Handoff.YOU_SEND
    if not draft.warm and draft.kind in (DraftKind.REPLY, DraftKind.DM):
        return Handoff.YOU_SEND
    return Handoff.BRINDLE


class Adapter(Protocol):
    platform: ClassVar[Platform]

    def send(self, account: Account, draft: Draft, clock: Clock) -> Receipt: ...

    def read_stats(self, post_ids: list[str]) -> list[PostStats]: ...


class PublishError(Exception):
    """A sanitized adapter failure suitable for a receipt."""


SIGN_IN_REQUIRED = "sign_in_required"


class SignInRequired(PublishError):
    def __init__(self) -> None:
        super().__init__(SIGN_IN_REQUIRED)


def sign_in_rejected(platform: Platform, response: HttpResponse) -> bool:
    if response.status == 401:
        return True
    if response.status != 400:
        return False
    error = response.body.get("error")
    if platform is Platform.BLUESKY:
        return error in ("ExpiredToken", "InvalidToken")
    return (platform in (Platform.FACEBOOK, Platform.INSTAGRAM) and isinstance(error, dict)
            and error.get("type") == "OAuthException" and error.get("code") == 190)


class Unresolved(PublishError):
    """The outcome could not be confirmed (it may be live): keep tracking it for reconciliation."""

    def __init__(self, state: dict[str, Any]) -> None:
        super().__init__("reconcile_required")
        self.state = state


class PendingPublish(Exception):
    """The network accepted the post and is still processing it; ``state`` resumes it."""

    def __init__(self, state: dict[str, Any]) -> None:
        super().__init__("pending")
        self.state = state


class PublishingAdapter:
    platform: ClassVar[Platform]

    def __init__(self, client: HttpClient | None = None, *, dry_run: bool = True,
                 account: Account | None = None) -> None:
        """Bind the account used for authenticated reads through the injected client."""
        if account is not None and account.platform is not self.platform:
            raise ValueError("Stats account must belong to this adapter's platform")
        self.client = client
        self.dry_run = dry_run
        self.account = account
        self.previews: list[Preview] = []

    def read_stats(self, post_ids: list[str]) -> list[PostStats]:
        """Read observations when live; failed lookups leave existing snapshots alone."""
        if self.dry_run or self.client is None or not post_ids:
            return []
        if self.account is not None and (self.account.dry_run or self.account.paused):
            return []
        return self._read_stats(list(dict.fromkeys(post_ids)))

    def _read_stats(self, post_ids: list[str]) -> list[PostStats]:
        return []

    def _stats_body(self, url: str, *, account: Account | None = None,
                    headers: dict[str, str] | None = None, method: str = "GET",
                    body: dict[str, Any] | None = None) -> dict[str, Any]:
        try:
            return self._request(account, method, url, body=body, headers=headers).body
        except PublishError:
            return {}

    def _upload(self, account: Account, upload_url: str, source_url: str, content_type: str) -> HttpResponse:
        """Stream a media file to a network's upload URL through the injected client."""
        return self._sent(getattr(self.client, "put_media", None), account, upload_url, source_url, content_type)

    def _sent(self, send: Callable[..., HttpResponse] | None, *args: Any) -> HttpResponse:
        if send is None:
            raise PublishError("blocked")
        try:
            response = send(*args)
        except SignInRequired:
            raise
        except Exception:
            raise PublishError("reconcile_required") from None
        if not 200 <= response.status < 300:
            raise PublishError("reconcile_required" if response.status >= 500 else "blocked")
        return response

    def _post_file(self, account: Account, url: str, fields: dict[str, str], source_url: str) -> HttpResponse:
        """Send a file kept here with its fields, as multipart, through the injected client."""
        return self._sent(getattr(self.client, "post_file", None), account, url, fields, source_url)

    def _put_range(self, account: Account, url: str, source_url: str, first: int, last: int) -> HttpResponse:
        return self._sent(getattr(self.client, "put_range", None), account, url, source_url, first, last)

    @contextmanager
    def _media_file(self, media: Media) -> Iterator[tuple[BinaryIO, int, str]]:
        """Open a seekable copy of the attachment and check its actual type and size."""
        limit = files.upload_limit(self.platform, media.kind)
        try:
            if files.is_local(media.url):
                source = files.path_of(media.url).open("rb")
            else:
                fetch = getattr(self.client, "fetch_media", None)
                if fetch is None:
                    raise PublishError("blocked")
                source = fetch(media.url, limit)
        except (OSError, ValueError):
            raise PublishError("blocked") from None
        with source as stream:
            size = stream.seek(0, 2)
            stream.seek(0)
            content_type = files.TYPES.get(files._extension(stream.read(12)))
            stream.seek(0)
            if not 0 < size <= limit or not content_type or not files.upload_accepts(self.platform, media.kind, content_type):
                raise PublishError("blocked")
            yield stream, size, content_type

    @contextmanager
    def _preparing_media(self) -> Iterator[None]:
        """Failures before the final post write cannot leave a published post behind."""
        try:
            yield
        except SignInRequired:
            raise
        except (PublishError, OSError, KeyError, IndexError, TypeError, ValueError, AttributeError):
            raise PublishError("blocked") from None

    def _send_media(self, account: Account, method: str, url: str, stream: BinaryIO, size: int,
                    content_type: str) -> HttpResponse:
        return self._sent(getattr(self.client, "send_media", None), account, method, url, stream, size, content_type)

    def send(self, account: Account, draft: Draft, clock: Clock) -> Receipt:
        if account.platform != self.platform or draft.platform != self.platform or draft.account_id != account.id:
            raise ValueError("Draft and account must belong to this adapter")
        dry_run = self.dry_run or account.dry_run
        receipt = Receipt(self.platform, draft.id, draft.revision, dry_run)
        if handoff(draft) is Handoff.YOU_SEND:
            return replace(receipt, problems=("you_send",))
        if account.paused or draft.state not in (DraftState.APPROVED, DraftState.SCHEDULED):
            return replace(receipt, problems=("blocked",))
        if ((draft.kind is DraftKind.DM and draft.media)
                or networks.media_problems(self.platform, draft.text, draft.media, draft.title)
                or (self.platform is Platform.YOUTUBE and len(draft.text.encode("utf-8")) > networks.RULES[self.platform].max_chars)):
            return replace(receipt, problems=("blocked",))
        if dry_run:
            self.previews.append(Preview(account.id, draft.id, draft.revision, draft.kind,
                                         draft.text, draft.target, draft.media))
            return replace(receipt, sent_at=clock.now())
        return self._finish(receipt, lambda: self._publish(account, draft, clock.now()), clock)

    def resume(self, account: Account, draft: Draft, pending: str, clock: Clock) -> Receipt:
        """Continue a post the network accepted but was still processing."""
        receipt = Receipt(self.platform, draft.id, draft.revision, False)
        try:
            state = json.loads(pending)
        except ValueError:
            state = None
        if (not isinstance(state, dict) or account.platform != self.platform or account.dry_run or account.paused
                or draft.platform != self.platform or draft.account_id != account.id):
            return replace(receipt, problems=("reconcile_required",))
        return self._finish(receipt, lambda: self._resume(account, draft, state, clock.now()), clock)

    def _finish(self, receipt: Receipt, action: Callable[[], tuple[str, str | None]], clock: Clock) -> Receipt:
        """Run one publish step and turn how it ended into a receipt: done, still
        processing (pending), terminal failure (blocked) or unknown (reconcile)."""
        try:
            remote_id, permalink = action()
            if not isinstance(remote_id, str) or not remote_id:
                raise PublishError("reconcile_required")
        except PendingPublish as pending:
            return replace(receipt, pending=json.dumps(pending.state))
        except Unresolved as unresolved:
            return replace(receipt, problems=("reconcile_required",), pending=json.dumps(unresolved.state))
        except PublishError as error:
            return replace(receipt, problems=(str(error),))
        except (KeyError, IndexError, TypeError, ValueError, AttributeError):
            return replace(receipt, problems=("reconcile_required",))
        return replace(receipt, remote_id=remote_id, permalink=permalink, sent_at=clock.now())

    def _resume(self, account: Account, draft: Draft, state: dict[str, Any], now: datetime) -> tuple[str, str | None]:
        raise PublishError("reconcile_required")

    def _request(self, account: Account | None, method: str, url: str, *,
                 body: dict[str, Any] | None = None,
                 headers: dict[str, str] | None = None) -> HttpResponse:
        if self.client is None:
            raise PublishError("blocked")
        try:
            response = self.client.request(method, url, account=account, json=body, headers=headers or {})
        except Exception:
            raise PublishError("reconcile_required" if method == "POST" else "blocked") from None
        if 200 <= response.status < 300:
            return response
        if account is not None and sign_in_rejected(account.platform, response):
            raise SignInRequired
        if response.status >= 500 and method == "POST":
            raise PublishError("reconcile_required")
        raise PublishError("blocked")

    def _publish(self, account: Account, draft: Draft, now: datetime) -> tuple[str, str | None]:
        raise NotImplementedError
