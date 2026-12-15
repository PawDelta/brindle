"""Publishing adapters with an account-scoped, injected HTTP transport.

The caller supplies authentication through the transport. The adapter keeps
dry-run previews in memory without recording credentials.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import TYPE_CHECKING, Any, ClassVar, Protocol

from brindle.media.clock import Clock
from brindle.media.types import Account, Draft, DraftKind, DraftState, Handoff, Platform, Receipt

if TYPE_CHECKING:
    from brindle.media.metrics import PostStats


@dataclass(frozen=True)
class HttpResponse:
    status: int
    body: dict[str, Any] = field(default_factory=dict)
    headers: dict[str, str] = field(default_factory=dict)


class HttpClient(Protocol):
    def request(self, method: str, url: str, *, account: Account | None,
                json: dict[str, Any] | None, headers: dict[str, str]) -> HttpResponse:
        """Send a request. A public read passes None and uses no account credentials."""
        ...


@dataclass(frozen=True)
class Preview:
    account_id: str
    draft_id: str
    revision: int
    kind: DraftKind
    text: str
    target: str | None


def handoff(draft: Draft) -> Handoff:
    if draft.state is DraftState.YOU_SEND or draft.kind is DraftKind.THREAD:
        return Handoff.YOU_SEND
    if draft.platform is Platform.LINKEDIN and draft.kind in (DraftKind.REPLY, DraftKind.DM):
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
                    headers: dict[str, str] | None = None) -> dict[str, Any]:
        try:
            return self._request(account, "GET", url, headers=headers).body
        except PublishError:
            return {}

    def send(self, account: Account, draft: Draft, clock: Clock) -> Receipt:
        if account.platform != self.platform or draft.platform != self.platform or draft.account_id != account.id:
            raise ValueError("Draft and account must belong to this adapter")
        dry_run = self.dry_run or account.dry_run
        receipt = Receipt(self.platform, draft.id, draft.revision, dry_run)
        if handoff(draft) is Handoff.YOU_SEND:
            return replace(receipt, problems=("you_send",))
        if account.paused or draft.state not in (DraftState.APPROVED, DraftState.SCHEDULED):
            return replace(receipt, problems=("blocked",))
        if dry_run:
            self.previews.append(Preview(account.id, draft.id, draft.revision, draft.kind,
                                         draft.text, draft.target))
            return replace(receipt, sent_at=clock.now())
        try:
            remote_id, permalink = self._publish(account, draft, clock.now())
            if not isinstance(remote_id, str) or not remote_id:
                raise PublishError("reconcile_required")
        except PublishError as error:
            return replace(receipt, problems=(str(error),))
        except (KeyError, IndexError, TypeError, ValueError, AttributeError):
            return replace(receipt, problems=("reconcile_required",))
        return replace(receipt, remote_id=remote_id, permalink=permalink, sent_at=clock.now())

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
        if response.status >= 500 and method == "POST":
            raise PublishError("reconcile_required")
        raise PublishError("blocked")

    def _publish(self, account: Account, draft: Draft, now: datetime) -> tuple[str, str | None]:
        raise NotImplementedError
