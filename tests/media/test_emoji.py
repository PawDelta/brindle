import json
from pathlib import Path

import pytest

from brindle.media import calendar, drafts, emoji
from brindle.media.types import Platform, SourceItem
from brindle.media.voice import Voice

# The strings both suites check (app/src/media/emoji/emoji.test.tsx reads the same file): counts per platform, and
# the exact text kept when a post is cut at each platform's limit.
CASES = json.loads((Path(__file__).parent / "emoji_cases.json").read_text(encoding="utf-8"))
FAMILY = "\U0001F468‍\U0001F469‍\U0001F467"
THUMB = "\U0001F44D\U0001F3FD"


def test_counts_match_the_shared_cases():
    for case in CASES["counts"]:
        for platform in ("x", "bluesky", "linkedin", "youtube"):
            assert emoji.length(case["text"], Platform(platform)) == case[platform], (case["name"], platform)


@pytest.mark.variant("JavaScript and Python trim different characters, so the platform text must keep BOM and strip NEL")
def test_a_platform_text_is_stripped_the_way_the_app_counts_it():
    for case in CASES["strip"]:
        assert calendar._platform_text(case["text"], {}, None, "x") == case["stripped"], case["name"]


@pytest.mark.parametrize("platform", [
    pytest.param(Platform.X, marks=pytest.mark.variant(
        "An X cut must preserve whole weighted URLs and distinguish recognized emoji from heavier clusters",
    )),
    pytest.param(Platform.BLUESKY, marks=pytest.mark.variant(
        "A Bluesky cut must count a regional-indicator flag, decomposed Hangul, and a combining accent as one grapheme each",
    )),
    pytest.param(Platform.LINKEDIN, marks=pytest.mark.variant(
        "A LinkedIn cut must budget UTF-16 units without dropping a whole exact-fit emoji or splitting off its skin tone",
    )),
    pytest.param(Platform.YOUTUBE, marks=pytest.mark.variant(
        "A YouTube cut must budget UTF-8 bytes while keeping accents and joined emoji intact",
    )),
    pytest.param(Platform.INSTAGRAM, marks=pytest.mark.variant(
        "An Instagram cut must reject a four-unit flag when only two UTF-16 units remain",
    )),
])
def test_a_cut_at_the_limit_keeps_exactly_the_whole_pieces_that_fit(platform):
    for case in CASES["cuts"]:
        if case["platform"] != platform.value:
            continue
        name = case["name"]
        pad = "x" * case["pad"]
        kept = emoji.fit(pad + case["text"], platform, case["limit"])
        assert kept == pad + case["kept"], name
        assert emoji.length(kept, platform) == case["used"], name
        # The engine must agree with the cut: one more whole piece does not fit.
        assert drafts.fits_platform(kept, platform), name
        assert not drafts.fits_platform(kept + case["next"], platform), name


@pytest.mark.variant("The old code-point limit refused a full X post of 140 family emoji")
def test_x_family_fits_where_the_old_code_point_count_refused_it():
    # 140 families weigh 280 on X: at the limit they fit, one more does not
    assert drafts.fits_platform(FAMILY * 140, Platform.X)
    assert not drafts.fits_platform(FAMILY * 141, Platform.X)
    # the same text on Bluesky is 140 graphemes, on LinkedIn 1,120 UTF-16 units
    assert drafts.fits_platform(FAMILY * 140, Platform.BLUESKY) and drafts.fits_platform(FAMILY * 140, Platform.LINKEDIN)
    assert not drafts.fits_platform("\U0001F1FA\U0001F1F8" * 301, Platform.BLUESKY)


@pytest.mark.variant("YouTube title truncation must keep or drop the thumbs-up and skin tone together at its title limit")
def test_a_title_is_cut_between_whole_emoji():
    for pad, kept in ((98, ""), (96, THUMB)):
        quote = SourceItem("s", "e", "x" * pad + THUMB + " tail", "", None, None)
        assert drafts._title(quote, Platform.YOUTUBE) == "x" * pad + kept


@pytest.mark.parametrize("matches", [
    pytest.param(
        (("\U0001F44D", f"Great {THUMB}", False), (THUMB, "Great \U0001F44D", False)),
        id="skin-tone",
        marks=pytest.mark.variant("A banned thumbs-up must match only its own skin tone, in either direction"),
    ),
    pytest.param(
        (("❤", "We love it ❤️", True),),
        id="presentation",
        marks=pytest.mark.variant("Adding an emoji presentation selector must not bypass a heart ban"),
    ),
    pytest.param(
        (("\U0001F468", f"Family time {FAMILY}", False),),
        id="joined-emoji",
        marks=pytest.mark.variant("Banning a standalone person emoji must not reject a joined family emoji containing it"),
    ),
    pytest.param(
        (("ship", "We are shipping it", False),),
        id="whole-word",
        marks=pytest.mark.variant("Banning a whole word must not reject a longer word with that prefix"),
    ),
])
def test_banned_phrases_are_matched_whole(matches):
    for banned, text, caught in matches:
        reasons = drafts.review(text, Platform.X, Voice(banned_phrases=(banned,)), ())
        assert ("The draft uses a banned phrase." in reasons) is caught, (banned, text)
