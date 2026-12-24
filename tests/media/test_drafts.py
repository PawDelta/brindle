from contextlib import closing
from dataclasses import replace

import pytest

from brindle.media import batch, calendar, drafts, review, settings, voice
from brindle.media.store import MediaStore
from brindle.media.types import DraftState, Media, MediaKind, Platform, Stakes

from media.media_fixtures import Clock, Writer, add_account, add_story, media_store


def test_release_creates_reviewed_drafts_for_each_platform(media_store):
    source = add_story(media_store, "release", "Exports now support CSV.")
    accounts = [add_account(media_store, platform) for platform in Platform]
    voice.save(media_store, voice.Voice(audience="Analysts", tone="Plain"), Clock())

    saved = drafts.write_drafts(media_store, items=[source], accounts=accounts,
                                voice=voice.load(media_store), writer=Writer(), clock=Clock())

    assert {draft.platform for draft in saved} == {Platform.X, Platform.BLUESKY, Platform.LINKEDIN}
    assert all(draft.text == source.text and draft.stakes is Stakes.MEDIUM for draft in saved)
    assert all(draft.state is DraftState.AWAITING_APPROVAL for draft in saved)
    assert len(drafts.list_drafts(media_store, state=DraftState.AWAITING_APPROVAL.value)) == len(saved)
    assert drafts.write_drafts(media_store, items=[source], accounts=accounts,
                               voice=voice.load(media_store), writer=Writer(), clock=Clock()) == []


def test_a_draft_carries_its_story_link_where_a_link_opens_and_fits(brindle_home, monkeypatch):
    monkeypatch.setattr(drafts, "_source_media", lambda row: (
        Media(MediaKind.IMAGE, "https://example.com/photo.jpg", 1080, 1080),
    ) if row["id"] in {"release", "echo"} else ())
    # the real rules, not the fixture's stand-ins: they strip every address a source's words hold
    with closing(MediaStore()) as store:
        settings.set_enabled(store, True)
        # 265 characters: a link fits after it on Facebook, and would push it over X's limit
        source = add_story(store, "release", "Exports now support CSV, " + "and more, " * 23 + "every week.")
        link = "https://example.com/stories?p=12&utm_source=feed"      # a query every reader of the page sends
        store.conn.execute("UPDATE media_source_items SET link = ?", (link,))
        accounts =[add_account(store, p) for p in (Platform.FACEBOOK, Platform.X, Platform.INSTAGRAM)]

        saved = drafts.write_drafts(store, items=[replace(source, link=link)], accounts=accounts,
                                    voice=voice.Voice(), writer=Writer(), clock=Clock())

        facebook, x, instagram = saved
        assert facebook.text.endswith("\n\n" + link) and facebook.state is DraftState.AWAITING_APPROVAL
        assert x.text == source.text and x.state is DraftState.AWAITING_APPROVAL
        assert instagram.text == source.text      # a caption's link cannot be opened
        # nor is the writer handed it for one, where a model would quote it into the caption
        story = add_story(store, "echo", "Search is faster.")
        store.conn.execute("UPDATE media_source_items SET link = ? WHERE id = ?", (link, "echo"))

        class Linking(Writer):
            def write(self, request):
                item = request.quotable[0]
                return drafts.WriterOutput(" ".join(filter(None, (item.text, item.link))), Stakes.LOW)

        caption, = drafts.write_drafts(store, items=[story], accounts=accounts[2:], voice=voice.Voice(),
                                       writer=Linking(), clock=Clock())
        assert caption.text == story.text
        # only the story's own address gets through, subject lines included
        evidence = drafts.draft_evidence(store, facebook, Clock().now())
        assert not drafts.review_content(facebook.text, voice.Voice(), evidence)
        assert drafts.review_content(f"See {link}/drafts", voice.Voice(), evidence, claims=False)

        # an address inside the company, or one that grants access, is never added
        for key, private in (("wiki", "https://wiki.acme.corp/launch"), ("signed", "https://example.com/a?token=abc123"),
                             # a name that only reads as "token" once decoded
                             ("encoded", "https://example.com/a?%74oken=abc123"),
                             # a query or an anchor that cannot be told to be public
                             ("unlisted", "https://example.com/a?code=abc123"),
                             ("anchor", "https://example.com/a#access%5Ftoken%3Dabc123")):
            story = add_story(store, key, "Search is faster.")
            store.conn.execute("UPDATE media_source_items SET link = ? WHERE id = ?", (private, key))
            saved, = drafts.write_drafts(store, items=[story], accounts=accounts[1:2], voice=voice.Voice(),
                                         writer=Writer(), clock=Clock())
            assert saved.text == story.text
            # nor does it get through review when it is written into the words
            evidence = drafts.draft_evidence(store, saved, Clock().now())
            assert drafts.review_content(f"{story.text} {private}", voice.Voice(), evidence, claims=False)


@pytest.mark.variant(
    "Source text containing both banned language and private code must stay out of approval on each destination."
)
def test_review_holds_excluded_platform_copy(media_store):
    source = add_story(media_store, "release", "This is a game changer. `private_code()`")
    accounts = [add_account(media_store, platform) for platform in (Platform.X, Platform.LINKEDIN)]
    style = voice.Voice(banned_phrases=("game changer",))

    saved = drafts.write_drafts(media_store, items=[source], accounts=accounts, voice=style,
                                writer=Writer(source.text), clock=Clock())

    assert all(draft.state is DraftState.EMBARGOED for draft in saved)
    assert len(saved) == 2 and all(len(draft.reasons) == 3 for draft in saved)


@pytest.mark.variant(
    "The same CJK copy must fall back on X while remaining intact on Bluesky, whose limits use different units."
)
def test_overlong_x_draft_uses_weighted_sentence_fallback(media_store):
    first = "CSV export is available."
    source = add_story(media_store, "release", first + " " + "界" * 140 + ".")
    accounts = [add_account(media_store, p) for p in (Platform.X, Platform.BLUESKY)]

    class Overwriting(Writer):
        rewrites = 0

        def write(self, request):
            if request.rewrite_text is not None:
                self.rewrites += 1
                if self.rewrites > 2:
                    return drafts.WriterOutput(source.title, Stakes.LOW)
            return super().write(request)

    x, bluesky = drafts.write_drafts(media_store, items=[source], accounts=accounts,
                                      voice=voice.Voice(), writer=Overwriting(), clock=Clock())

    assert x.text == first and x.state is DraftState.AWAITING_APPROVAL
    assert bluesky.text == source.text and bluesky.state is DraftState.AWAITING_APPROVAL


@pytest.mark.parametrize("first", [
    pytest.param("CSV export is available.", marks=pytest.mark.variant(
        "A semantically similar rewrite without a verbatim source sentence must fall back to sourced text.")),
    pytest.param('"CSV export is available."', marks=pytest.mark.variant("Claim review recognizes a sentence ending in a closing quote.")),
])
def test_unverified_rewrite_falls_back_to_a_supported_sentence(media_store, first):
    source = add_story(media_store, "release", first + " " + "界" * 140 + ".")
    account = add_account(media_store, Platform.X)

    class Paraphrasing(Writer):
        def write(self, request):
            if request.rewrite_text:
                return drafts.WriterOutput("You can now export CSV.", Stakes.LOW)
            return super().write(request)

    [saved] = drafts.write_drafts(media_store, items=[source], accounts=[account], voice=voice.Voice(),
                                  writer=Paraphrasing(), clock=Clock())

    assert saved.text == first and saved.state is DraftState.AWAITING_APPROVAL


def test_unavailable_rewrites_leave_an_unfittable_post_eligible_for_the_next_pass(media_store):
    source = add_story(media_store, "release", "界" * 141 + ".")
    account = add_account(media_store, Platform.X)

    class Unavailable(Writer):
        def write(self, request):
            return None if request.rewrite_text else super().write(request)

    assert drafts.write_drafts(media_store, items=[source], accounts=[account], voice=voice.Voice(),
                               writer=Unavailable(), clock=Clock()) == []

    [saved] = drafts.write_drafts(media_store, items=[source], accounts=[account], voice=voice.Voice(),
                                  writer=Writer(source.title), clock=Clock())
    assert saved.text == source.title and saved.state is DraftState.AWAITING_APPROVAL


@pytest.mark.parametrize("rewrites", [
    pytest.param(True, marks=pytest.mark.variant(
        "A valid model rewrite that removes an unsupported Instagram link must become the reviewable caption.")),
    pytest.param(False, marks=pytest.mark.variant("Trimming an inline link must drop its unsupported lead-in.")),
])
def test_instagram_draft_rewrites_caption_without_link(media_store, monkeypatch, rewrites):
    source = add_story(media_store, "release", "CSV export is available.")
    account = add_account(media_store, Platform.INSTAGRAM)
    monkeypatch.setattr(drafts, "_source_media", lambda row: (
        Media(MediaKind.VIDEO, "https://example.com/reel.mp4", 1080, 1920, 15),
    ))

    class Linking(Writer):
        def write(self, request):
            text = source.text if rewrites and request.rewrite_text else f"{source.text} Read more at https://example.com/news."
            return drafts.WriterOutput(text, Stakes.LOW)

    caption, = drafts.write_drafts(media_store, items=[source], accounts=[account],
                                   voice=voice.Voice(), writer=Linking(), clock=Clock())

    assert caption.text == source.text and caption.state is DraftState.AWAITING_APPROVAL


def test_instagram_draft_trims_a_sentence_with_too_many_hashtags(media_store, monkeypatch):
    first = "CSV export is available."
    source = add_story(media_store, "release", first + " Find it with #one #two #three #four #five #six.")
    account = add_account(media_store, Platform.INSTAGRAM)
    monkeypatch.setattr(drafts, "_source_media", lambda row: (
        Media(MediaKind.IMAGE, "https://example.com/photo.jpg", 1080, 1080),
    ))

    caption, = drafts.write_drafts(media_store, items=[source], accounts=[account],
                                   voice=voice.Voice(), writer=Writer(), clock=Clock())

    assert caption.text == first and caption.state is DraftState.AWAITING_APPROVAL


def test_tiktok_without_video_is_omitted_from_review_with_reason(brindle_home):
    with closing(MediaStore()) as store:
        settings.set_enabled(store, True)
        source = add_story(store, "release", "CSV export is available.")
        private = add_story(store, "internal", "Exports are changing.", visibility="private")
        accounts = [add_account(store, p) for p in (Platform.X, Platform.TIKTOK)]

        drafts.write_drafts(store, items=[source, private], accounts=accounts, voice=voice.Voice(),
                            writer=Writer(source.text), clock=Clock())
        batch.build_daily_batch(store, Clock())

        payload = review.review_data(store, Clock())
        assert not any(draft.platform is Platform.TIKTOK for draft in drafts.list_drafts(store))
    [story] = payload["stories"]
    assert [version["platform"] for version in story["versions"]] == ["x"]
    assert not any(draft["platform"] == "tiktok" for draft in payload["held"])
    [omission] = payload["omissions"]
    assert omission["platform"] == "tiktok" and "video" in omission["reason"]


def test_review_and_calendar_mark_the_words_the_person_saved(brindle_home):
    with closing(MediaStore()) as store:
        settings.set_enabled(store, True)
        source = add_story(store, "release", "CSV export is available.")
        account = add_account(store, Platform.X)
        [draft] = drafts.write_drafts(store, items=[source], accounts=[account],
                                      voice=voice.Voice(), writer=Writer(), clock=Clock())
        built = batch.build_daily_batch(store, Clock())

        def owned():
            [story] = review.review_data(store, Clock())["stories"]
            [post] = calendar.read(store, Clock())["posts"]
            return story["versions"][0].get("own", False), post.get("own", False)

        assert owned() == (False, False)
        batch.edit(store, draft.id, "CSV export is here.", Clock(), revision=draft.revision, batch_id=built.id)
        assert owned() == (True, True)


@pytest.mark.variant("A person's over-limit edit must be rejected without overwriting the saved draft.")
def test_overlong_person_edit_is_reported_without_replacing_the_text(media_store):
    source = add_story(media_store, "release", "CSV export is available.")
    account = add_account(media_store, Platform.X)
    [draft] = drafts.write_drafts(media_store, items=[source], accounts=[account],
                                  voice=voice.Voice(), writer=Writer(), clock=Clock())
    built = batch.build_daily_batch(media_store, Clock())
    edited = source.text + " " + "界" * 140

    with pytest.raises(batch.DraftConflict):
        batch.edit(media_store, draft.id, edited, Clock(), revision=draft.revision, batch_id=built.id)
    assert drafts.list_drafts(media_store)[0].text == source.text


@pytest.mark.variant(
    "A changed source page must replace the old claims in the inbox with a draft grounded in the current snapshot."
)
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
