"""Types shared by the Media parts. Each part owns its own module; what more
than one part reads lives here so the parallel workers agree on it."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum


class Platform(str, Enum):
    X = "x"
    BLUESKY = "bluesky"
    LINKEDIN = "linkedin"
    INSTAGRAM = "instagram"
    FACEBOOK = "facebook"
    YOUTUBE = "youtube"
    TIKTOK = "tiktok"


class MediaKind(str, Enum):
    IMAGE = "image"
    VIDEO = "video"


@dataclass(frozen=True)
class Media:
    """An image or video a draft carries. ``url`` is a public https address the
    network (or brindle's transport) fetches; sizes are 0 when unknown."""

    kind: MediaKind
    url: str
    width: int = 0
    height: int = 0
    seconds: float = 0.0
    alt: str = ""             # the description the person wrote for people who cannot see it


class Visibility(str, Enum):
    PUBLIC = "public"
    PRIVATE = "private"


class DraftKind(str, Enum):
    POST = "post"
    THREAD = "thread"
    REPLY = "reply"
    DM = "dm"


class Stakes(str, Enum):
    """How much a message could hurt if it went wrong. LOW kinds can be offered
    for automation at setup, MEDIUM after about ten unchanged approvals, HIGH
    always asks."""

    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"


class DraftState(str, Enum):
    AWAITING_APPROVAL = "awaiting_approval"   # in today's Inbox batch
    EMBARGOED = "embargoed"                   # waits for its source's unlock event
    HELD = "held"                             # the reviewer chose to keep this draft back
    APPROVED = "approved"                     # the person approved this revision
    SCHEDULED = "scheduled"                   # has a delivery in the queue
    SENT = "sent"
    SKIPPED = "skipped"
    YOU_SEND = "you_send"                     # handed to the person to send themselves


class Handoff(str, Enum):
    """Who sends an approved message."""

    BRINDLE = "brindle"      # brindle sends through the platform's official API
    YOU_SEND = "you_send"    # cold replies/DMs, LinkedIn DMs: the person sends it natively


@dataclass(frozen=True)
class SourceItem:
    """One thing a connector read: a release, a post, a page, a merged PR."""

    source_id: str
    external_id: str          # stable per source (feed entry id, release tag, URL)
    title: str
    text: str
    link: str | None
    published_at: datetime | None
    author: str | None = None
    kind: str = "post"        # "release", "post", "page", "pull_request", ...
    visibility: Visibility = Visibility.PUBLIC
    images: tuple[str, ...] = ()


@dataclass(frozen=True)
class Account:
    id: str
    platform: Platform
    handle: str
    dry_run: bool = True      # adapters never call the network for a dry-run account
    paused: bool = False


@dataclass
class Draft:
    id: str
    account_id: str
    platform: Platform
    kind: DraftKind
    text: str
    source_item_ids: tuple[str, ...] = ()
    stakes: Stakes = Stakes.HIGH            # unknown stakes ask
    state: DraftState = DraftState.AWAITING_APPROVAL
    revision: int = 1
    reasons: tuple[str, ...] = ()           # why its stakes, why held
    target: str | None = None               # the post replied to, or the DM recipient
    created_at: datetime | None = None
    batch_id: str | None = None
    warm: bool = False                     # established contact, verified by the caller
    media: tuple[Media, ...] = ()          # images or videos to post with the text
    title: str | None = None               # the title field of networks that have one (YouTube)
    privacy: str | None = None             # who may see it, chosen at approval (TikTok); None means the safest level
    item_id: str | None = None             # delivery identity, also supplied by the hosted sender
    own: bool = False                      # the text is what the person saved, so it is theirs to state


@dataclass(frozen=True)
class Receipt:
    """What an adapter returns for one send. A dry run has no remote id."""

    platform: Platform
    draft_id: str
    revision: int
    dry_run: bool
    remote_id: str | None = None
    permalink: str | None = None
    sent_at: datetime | None = None
    problems: tuple[str, ...] = field(default_factory=tuple)
    pending: str | None = None   # accepted but not finished: the adapter's JSON state for resuming
