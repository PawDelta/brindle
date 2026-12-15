from datetime import datetime, timezone

import pytest

from brindle.media.rules import EventKind, Happened, Outcome, decide, default_rule, parse_rule, redact
from brindle.media.types import SourceItem, Visibility


@pytest.fixture
def fact():
    return SourceItem(
        source_id="private", external_id="release-deck", title="Search release deck",
        text="Jane Doe says search is 2x as fast. Customer: Acme Labs. fox inc tested it. "
             "See `run_search()`, src/search.py, https://ops.internal/item and api_key=secret123.",
        link=None, published_at=None, visibility=Visibility.PRIVATE,
    )


def test_rule_filters_items_and_redacts_quotation(fact):
    now = datetime(2026, 12, 15, tzinfo=timezone.utc)
    owner_words = "Quotes from the deck, not the memos, no names"
    rule = parse_rule(owner_words)
    result = decide(rule, fact, events=[], now=now)

    assert rule.text == owner_words
    assert result.outcome is Outcome.QUOTE
    quote = redact(fact.text, result.exclusions, sensitive_values=("Fox Inc",))
    assert "search is 2x as fast" in quote
    for sensitive in ("Jane Doe", "Acme Labs", "fox inc", "run_search", "src/search.py", "ops.internal", "secret123"):
        assert sensitive not in quote

    memo = SourceItem("private", "deck-memos", "Deck memos", "New plans", None, None)
    assert decide(rule, memo, events=[], now=now).outcome is Outcome.BACKGROUND
    assert decide(default_rule(fact.visibility), fact, events=[], now=now).outcome is Outcome.BACKGROUND
    assert decide(parse_rule("Use judgment about disclosures"), fact, events=[], now=now).outcome is Outcome.ASK


def test_private_fact_waits_for_its_public_release(fact):
    release_at = datetime(2026, 12, 15, 10, tzinfo=timezone.utc)
    before = release_at.replace(hour=9)
    after = release_at.replace(hour=11)
    rule = parse_rule("Once 2.15 ships, no names", release_source_id="public")
    official = Happened(EventKind.RELEASE_PUBLISHED, "v2.15", "public", release_at)
    unrelated = Happened(EventKind.RELEASE_PUBLISHED, "v2.15", "other", before)

    assert decide(rule, fact, events=[unrelated, official], now=before).outcome is Outcome.WAIT
    assert decide(rule, fact, events=[unrelated], now=after).outcome is Outcome.WAIT
    assert decide(rule, fact, events=[unrelated, official], now=after).outcome is Outcome.QUOTE
