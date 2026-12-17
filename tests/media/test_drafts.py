from dataclasses import replace

from brindle.media import batch, drafts, voice
from brindle.media.types import DraftState, Platform, Stakes

from media.media_fixtures import Clock, Writer, add_account, add_story, media_store


def test_release_creates_reviewed_drafts_for_each_platform(media_store):
    source = add_story(media_store, "release", "Exports now support CSV.")
    accounts = [add_account(media_store, platform) for platform in Platform]
    voice.save(media_store, voice.Voice(audience="Analysts", tone="Plain"), Clock())

    saved = drafts.write_drafts(media_store, items=[source], accounts=accounts,
                                voice=voice.load(media_store), writer=Writer(), clock=Clock())

    assert {draft.platform for draft in saved} == set(Platform)
    assert all(draft.text == source.text and draft.stakes is Stakes.MEDIUM for draft in saved)
    assert all(draft.state is DraftState.AWAITING_APPROVAL for draft in saved)
    assert len(drafts.list_drafts(media_store, state=DraftState.AWAITING_APPROVAL.value)) == len(accounts)
    assert drafts.write_drafts(media_store, items=[source], accounts=accounts,
                               voice=voice.load(media_store), writer=Writer(), clock=Clock()) == []


def test_review_holds_excluded_or_overlong_platform_copy(media_store):
    source = add_story(media_store, "release", " ".join(["game changer"] * 30) + ". `private_code()`")
    accounts = [add_account(media_store, platform) for platform in (Platform.X, Platform.LINKEDIN)]
    style = voice.Voice(banned_phrases=("game changer",))

    saved = drafts.write_drafts(media_store, items=[source], accounts=accounts, voice=style,
                                writer=Writer(source.text), clock=Clock())

    by_platform = {draft.platform: draft for draft in saved}
    assert all(draft.state is DraftState.EMBARGOED for draft in saved)
    # The same draft fails the X length check as well as the shared review checks.
    assert len(by_platform[Platform.X].reasons) == len(by_platform[Platform.LINKEDIN].reasons) + 1
    assert len(by_platform[Platform.LINKEDIN].reasons) == 3


def test_changed_page_gets_a_draft_with_current_claims(media_store):
    source = add_story(media_store, "docs", "CSV export is in beta.")
    media_store.conn.execute("UPDATE media_source_items SET kind = 'page'")
    source = replace(source, kind="page")
    account = add_account(media_store, Platform.X)
    style = voice.Voice()

    drafts.write_drafts(media_store, items=[source], accounts=[account], voice=style,
                        writer=Writer(), clock=Clock())
    batch.build_daily_batch(media_store, Clock())
    updated = replace(source, text="CSV export is generally available.")
    media_store.conn.execute(
        "UPDATE media_source_items SET text = ?, fetched_at = ? WHERE id = ?",
        (updated.text, "2026-12-15T10:00:00+00:00", source.source_id),
    )
    current, = drafts.write_drafts(media_store, items=[updated], accounts=[account], voice=style,
                                   writer=Writer(), clock=Clock())

    built = batch.build_daily_batch(media_store, Clock())
    assert built.groups[0].draft_ids == (current.id,)
    item, = batch.inbox_items(media_store, Clock())
    assert [draft.text for draft in item.groups[0].drafts] == [updated.text]
