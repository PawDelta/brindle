"""How each network counts a post, and where a post can be cut.

The app's counter (app/src/media/emoji/count.ts) and the drafter's limit check
use the same rules, so a draft the person sees as fitting is one the engine
accepts, and the other way round (tests/media/emoji_cases.json holds the shared
cases both suites check):

- X weighs the text as twitter-text does (``xweight``): a link is 23, an emoji
  sequence (a ZWJ family, a flag, a skin tone, a keycap) is 2, other code points
  1 or 2 by range.
- Bluesky counts graphemes, what a person sees as one character.
- YouTube counts UTF-8 bytes; every other network counts UTF-16 code units.

The count is of the text that goes out: when a link travels with a post, it is in
the text handed here. A cut falls between graphemes, and on X never inside a link.
"""

from __future__ import annotations

import regex

from brindle.media import xweight
from brindle.media.types import Platform

_CLUSTER = regex.compile(r"\X")


def graphemes(text: str) -> list[str]:
    """``text`` as what a person sees as characters."""
    return _CLUSTER.findall(text)


def _utf16(text: str) -> int:
    return len(text.encode("utf-16-le", "surrogatepass")) // 2


def _pieces(text: str, platform: Platform) -> list[str]:
    """The parts a cut can fall between: graphemes, and on X each link whole."""
    clusters = graphemes(text)
    if platform is not Platform.X:
        return clusters
    links = {link.start: len(link.text) for link in xweight.urls(text)}
    pieces: list[str] = []
    at = 0
    held = 0
    for cluster in clusters:
        if at in links and held == 0:
            pieces.append("")
            held = links[at]
        if held > 0:
            pieces[-1] += cluster
            held -= len(cluster)
        else:
            pieces.append(cluster)
        at += len(cluster)
    return pieces


def _unit(piece: str, platform: Platform) -> int:
    if platform is Platform.X:
        return xweight.weigh(piece)
    if platform is Platform.BLUESKY:
        return 1
    if platform is Platform.YOUTUBE:
        return len(piece.encode("utf-8", "surrogatepass"))
    return _utf16(piece)


def length(text: str, platform: Platform) -> int:
    """What ``platform`` counts ``text`` as, against its limit."""
    if platform is Platform.X:
        return xweight.weigh(text)
    if platform is Platform.BLUESKY:
        return len(graphemes(text))
    if platform is Platform.YOUTUBE:
        return len(text.encode("utf-8", "surrogatepass"))
    return _utf16(text)


def fit(text: str, platform: Platform, limit: int) -> str:
    """The longest start of ``text`` that counts at most ``limit`` on ``platform``,
    cut between graphemes: never inside an emoji, a ZWJ sequence or an X link."""
    used = 0
    kept: list[str] = []
    for piece in _pieces(text, platform):
        used += _unit(piece, platform)
        if used > limit:
            break
        kept.append(piece)
    # a piece beside its neighbours can weigh differently than alone (a link needs what comes before it)
    while kept and length("".join(kept), platform) > limit:
        kept.pop()
    return "".join(kept)
