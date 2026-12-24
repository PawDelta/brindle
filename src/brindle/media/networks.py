"""What each network accepts: length limits, media rules and title fields.

The drafter, the batch review and the adapters all read this one table, so a
draft that a network would refuse is held with a plain reason instead of
failing at send time. Numbers come from each network's official API docs;
see the notes in the Media report for the ones that could not be confirmed.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from enum import Enum

import regex

from brindle.media.types import Media, MediaKind, Platform

_URL = re.compile(r"https?://\S+", re.I)
CAPTION_LINK = re.compile(r"(?:https?://|(?<![\w@])www\.)[^\s<>]+", re.I)
_HASHTAG = regex.compile(r"(?<![\p{L}\p{M}\p{N}_#])#[\p{L}\p{M}\p{N}_]+")


class MediaNeed(str, Enum):
    NONE = "none"                    # brindle sends text only to this network
    OPTIONAL = "optional"
    REQUIRED = "required"            # an image or video must come with the post
    LINK_OR_IMAGE = "link_or_image"  # a link in the text or an image


@dataclass(frozen=True)
class MediaSpec:
    """Limits for one kind of media. Aspect is width / height; 0 means unchecked."""

    min_aspect: float = 0.0
    max_aspect: float = 0.0
    min_seconds: float = 0.0
    max_seconds: float = 0.0
    length_required: bool = False    # the network's own upload needs the length, so an unknown one is refused


@dataclass(frozen=True)
class NetworkRules:
    max_chars: int                   # the post text (caption, description)
    need: MediaNeed = MediaNeed.NONE
    kinds: frozenset[MediaKind] = frozenset()
    max_items: int = 1
    specs: dict[MediaKind, MediaSpec] = field(default_factory=dict)
    title_max: int = 0               # 0: the network has no separate title
    title_required: bool = False
    name: str = ""
    # The shapes a post can take there with what the adapter sends; the editor previews only these.
    formats: tuple[str, ...] = ("post",)
    caption_links: bool = True
    max_hashtags: int | None = None
    takes_thread: bool = False


TIKTOK_PRIVACY_LEVELS = ("SELF_ONLY", "FOLLOWER_OF_CREATOR", "MUTUAL_FOLLOW_FRIENDS", "PUBLIC_TO_EVERYONE")

_IMAGE = MediaKind.IMAGE
_VIDEO = MediaKind.VIDEO

RULES: dict[Platform, NetworkRules] = {
    # X draws a card from a link in the text.
    Platform.X: NetworkRules(
        280, MediaNeed.OPTIONAL, frozenset({_IMAGE, _VIDEO}), max_items=4,
        name="X", formats=("post", "thread", "linkcard"), takes_thread=True,
    ),
    Platform.BLUESKY: NetworkRules(
        300, MediaNeed.OPTIONAL, frozenset({_IMAGE, _VIDEO}), max_items=4,
        name="Bluesky", formats=("post", "thread"), takes_thread=True,
    ),
    Platform.LINKEDIN: NetworkRules(
        3000, MediaNeed.OPTIONAL, frozenset({_IMAGE, _VIDEO}), name="LinkedIn", takes_thread=True,
    ),
    # Instagram Graph API: one image or video per post, caption up to 2,200
    # characters. Feed images run from 4:5 to 1.91:1; Reels (video) are 3 s to 15 min.
    Platform.INSTAGRAM: NetworkRules(
        2200, MediaNeed.REQUIRED, frozenset({_IMAGE, _VIDEO}),
        specs={_IMAGE: MediaSpec(min_aspect=0.8, max_aspect=1.91),
               _VIDEO: MediaSpec(min_seconds=3, max_seconds=900)},
        name="Instagram", formats=("square", "portrait", "reel"),  # no Stories publishing
        caption_links=False, max_hashtags=5,
    ),
    # Facebook Pages: /feed takes a message and an optional link; /photos takes an image.
    Platform.FACEBOOK: NetworkRules(
        63206, MediaNeed.LINK_OR_IMAGE, frozenset({_IMAGE}), name="Facebook", formats=("feed", "linkshare"),
    ),
    # YouTube Data API videos.insert: title up to 100 characters, description up to 5,000.
    # YouTube itself makes a short upright video a Short.
    Platform.YOUTUBE: NetworkRules(
        5000, MediaNeed.REQUIRED, frozenset({_VIDEO}), title_max=100, title_required=True, name="YouTube",
        formats=("video", "short"), max_hashtags=60,
    ),
    # TikTok Content Posting API: a video with a caption (title) up to 2,200 characters.
    Platform.TIKTOK: NetworkRules(
        2200, MediaNeed.REQUIRED, frozenset({_VIDEO}),
        specs={_VIDEO: MediaSpec(min_seconds=3, max_seconds=600, length_required=True)}, name="TikTok",
        formats=("video",), caption_links=False,
    ),
}

_NOUN = {frozenset({_IMAGE, _VIDEO}): "an image or video", frozenset({_IMAGE}): "an image",
         frozenset({_VIDEO}): "a video"}


def rules_for(platform: Platform) -> NetworkRules:
    return RULES[platform]


def needs_media(platform: Platform) -> bool:
    return RULES[platform].need in (MediaNeed.REQUIRED, MediaNeed.LINK_OR_IMAGE)


def copy_problems(platform: Platform, text: str, title: str | None = None) -> tuple[str, ...]:
    """Network constraints on links and hashtags in the outgoing copy."""
    rules = RULES[platform]
    problems = []
    if not rules.caption_links and CAPTION_LINK.search(text):
        problems.append(f"{rules.name} captions cannot include links.")
    if rules.max_hashtags is not None:
        without_links = CAPTION_LINK.sub(" ", f"{title or ''}\n{text}")
        if len(_HASHTAG.findall(without_links)) > rules.max_hashtags:
            problems.append(f"{rules.name} takes up to {rules.max_hashtags} hashtags.")
    return tuple(problems)


def alt_text_problems(platform: Platform, media: tuple[Media, ...]) -> tuple[str, ...]:
    if platform is Platform.X and any(item.kind is _IMAGE and len(item.alt) > 1000 for item in media):
        return ("X needs picture alt text to be 1,000 characters or fewer.",)
    return ()


def media_problems(platform: Platform, text: str, media: tuple[Media, ...] = (),
                   title: str | None = None) -> tuple[str, ...]:
    """Plain-word reasons a post with this media and title would be refused."""
    rules = RULES[platform]
    name = rules.name
    problems = list(alt_text_problems(platform, media))
    if rules.need is MediaNeed.NONE:
        if media:
            problems.append(f"{name} posts are text only for now.")
    elif not media:
        noun = _NOUN[rules.kinds]
        if rules.need is MediaNeed.REQUIRED:
            problems.append(f"{name} needs {noun} with every post.")
        elif rules.need is MediaNeed.LINK_OR_IMAGE and not _URL.search(text):
            problems.append(f"{name} posts need a link or an image.")
    if media:
        if len(media) > rules.max_items:
            problems.append(f"{name} takes {rules.max_items} per post.")
        elif len(media) > 1 and any(item.kind is _VIDEO for item in media):
            problems.append(f"{name} takes one video on its own.")
        for item in media:
            if rules.need is not MediaNeed.NONE and item.kind not in rules.kinds:
                problems.append(f"{name} does not take {item.kind.value}s here.")
                continue
            spec = rules.specs.get(item.kind)
            if spec is None:
                continue
            if item.width > 0 and item.height > 0:
                ratio = item.width / item.height
                if (spec.min_aspect and ratio < spec.min_aspect) or (spec.max_aspect and ratio > spec.max_aspect):
                    problems.append(f"The {item.kind.value} shape is outside what {name} accepts.")
            if spec.length_required and item.seconds <= 0:
                problems.append(f"{name} needs to know how long the {item.kind.value} is.")
            if item.seconds > 0 and ((spec.min_seconds and item.seconds < spec.min_seconds)
                                     or (spec.max_seconds and item.seconds > spec.max_seconds)):
                problems.append(f"The {item.kind.value} length is outside what {name} accepts.")
    if rules.title_max:
        clean = (title or "").strip()
        if not clean and rules.title_required:
            problems.append(f"{name} needs a title.")
        elif len(clean) > rules.title_max:
            problems.append(f"The {name} title is over {rules.title_max} characters.")
    return tuple(problems)
