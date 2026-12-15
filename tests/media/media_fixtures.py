from contextlib import closing
from datetime import datetime, timezone

import pytest

from brindle.media import rules, settings
from brindle.media.drafts import WriterOutput
from brindle.media.store import MediaStore
from brindle.media.types import Account, SourceItem, Stakes


class Clock:
    def now(self):
        return datetime(2026, 12, 15, 9, tzinfo=timezone.utc)


class Writer:
    def __init__(self, text=None):
        self.text = text

    def write(self, request):
        text = self.text if self.text is not None else request.quotable[0].text
        return WriterOutput(text, Stakes.LOW)


@pytest.fixture
def media_store(brindle_home, monkeypatch):
    # The sources worker owns the implementations of these two rule operations.
    # Exercise draft policy enforcement against their public decision contract.
    def decide(rule, item, *, events, now):
        outcome = rules.Outcome.QUOTE
        if rule.mode is rules.QuoteMode.AFTER_EVENT and not any(
            event.ref == rule.unlock.ref and event.source_id == item.source_id for event in events
        ):
            outcome = rules.Outcome.WAIT
        return rules.QuoteDecision(outcome, rule.effective_exclusions, "")

    def redact(text, exclusions):
        return text.replace("`private_code()`", "") if rules.Exclusion.CODE in exclusions else text

    monkeypatch.setattr(rules, "decide", decide)
    monkeypatch.setattr(rules, "redact", redact)
    with closing(MediaStore()) as store:
        settings.set_enabled(store, True)
        yield store


def add_story(store, key, text, *, visibility="public", rule=None):
    now = Clock().now()
    store.conn.execute(
        "INSERT INTO media_sources (id, kind, name, visibility, rule_json, created_at) "
        "VALUES (?, 'github', ?, ?, ?, ?)",
        (key, key, visibility, rule, now.isoformat()),
    )
    store.conn.execute(
        "INSERT INTO media_source_items (id, source_id, external_id, kind, title, text, visibility, fetched_at) "
        "VALUES (?, ?, 'release-tag', 'release', ?, ?, ?, ?)",
        (key, key, key, text, visibility, now.isoformat()),
    )
    return SourceItem(key, "release-tag", key, text, None, None, kind="release")


def add_account(store, platform):
    account = Account(platform.value, platform, "@team")
    store.conn.execute(
        "INSERT INTO media_accounts (id, platform, handle, created_at) VALUES (?, ?, ?, ?)",
        (account.id, account.platform.value, account.handle, Clock().now().isoformat()),
    )
    return account
