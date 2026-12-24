from contextlib import closing
from datetime import datetime

import pytest

from brindle.daemon import routes_media_support
from brindle.media import batch, drafts, voice
from brindle.media.store import MediaStore
from brindle.media.types import Platform

from .media_fixtures import Clock, Writer, add_account, add_story, assert_media_ok
from .test_api import api


@pytest.mark.variant("Approval from a stale review must enqueue nothing, and repeating approval of the edited revision must enqueue once")
def test_review_edit_invalidates_the_revision_previously_shown(api, monkeypatch):
    clock = Clock()
    monkeypatch.setattr(routes_media_support, "SystemClock", Clock)
    with closing(MediaStore()) as store:
        store.set_switch(True)
        account = add_account(store, Platform.X)
        add_story(store, "release", "CSV export is available. Exports can include headers.")
        [draft] = drafts.write_drafts(store, accounts=[account], voice=voice.load(store),
                                      writer=Writer(), clock=clock)
        batch.build_daily_batch(store, clock)

    review = api("GET", "/v1/media/review")
    assert_media_ok(review)
    [story] = review.json()["stories"]
    [version] = story["versions"]
    assert (version["draftId"], version["revision"]) == (draft.id, draft.revision)
    # the claim check passed, so the story says so
    assert "check" in [note["kind"] for note in story["sources"]]

    path = f"/v1/media/review/drafts/{draft.id}/decision"
    edited = api("POST", path, json={"action": "edit", "revision": draft.revision,
                                     "text": "CSV export is available."})
    assert_media_ok(edited)
    assert edited.json()["revision"] > draft.revision
    stale = api("POST", path, json={"action": "approve", "revision": draft.revision})
    assert stale.status_code == 409
    with closing(MediaStore()) as store:
        assert store.conn.execute("SELECT id FROM media_deliveries WHERE draft_id = ?", (draft.id,)).fetchone() is None

    approve = {"action": "approve", "revision": edited.json()["revision"]}
    approved = api("POST", path, json=approve)
    assert_media_ok(approved)
    repeated = api("POST", path, json=approve)
    assert_media_ok(repeated)
    with closing(MediaStore()) as store:
        [delivery] = store.conn.execute("SELECT * FROM media_deliveries WHERE draft_id = ?", (draft.id,)).fetchall()
        assert delivery["text"] == "CSV export is available."
        assert approved.json()["deliveryId"] == repeated.json()["deliveryId"] == delivery["id"]


def test_approving_at_a_chosen_time_does_not_send_before_it(api, monkeypatch):
    clock = Clock()
    monkeypatch.setattr(routes_media_support, "SystemClock", Clock)
    with closing(MediaStore()) as store:
        store.set_switch(True)
        account = add_account(store, Platform.X)
        add_story(store, "release", "CSV export is available.")
        [draft] = drafts.write_drafts(store, accounts=[account], voice=voice.load(store),
                                      writer=Writer(), clock=clock)
        batch.build_daily_batch(store, clock)
    path = f"/v1/media/review/drafts/{draft.id}/decision"

    # a time with no offset is not a time the engine can keep
    naive = api("POST", path, json={"action": "approve", "revision": draft.revision, "at": "2026-12-18T17:30"})
    assert naive.status_code == 400

    chosen = "2026-12-18T17:30:00+00:00"
    approved = api("POST", path, json={"action": "approve", "revision": draft.revision, "at": chosen})
    assert_media_ok(approved)
    with closing(MediaStore()) as store:
        [delivery] = store.conn.execute("SELECT due_at FROM media_deliveries WHERE draft_id = ?", (draft.id,)).fetchall()
    assert datetime.fromisoformat(delivery["due_at"]) >= datetime.fromisoformat(chosen)


def test_a_plan_made_in_change_is_kept_and_used_on_approval(api, monkeypatch):
    clock = Clock()
    monkeypatch.setattr(routes_media_support, "SystemClock", Clock)
    with closing(MediaStore()) as store:
        store.set_switch(True)
        account = add_account(store, Platform.X)
        add_account(store, Platform.BLUESKY)
        store.conn.execute("INSERT INTO media_accounts (id, platform, handle, created_at) VALUES ('x-second', 'x', '@second', ?)",
                           (clock.now().isoformat(),))
        add_story(store, "release", "CSV export is available.")
        [draft] = drafts.write_drafts(store, accounts=[account], voice=voice.load(store),
                                      writer=Writer(), clock=clock)
        batch.build_daily_batch(store, clock)
    path = f"/v1/media/review/drafts/{draft.id}/decision"
    chosen = "2026-12-18T17:30:00+00:00"

    # an account of another network is not one this post can go from
    wrong = api("POST", path, json={"action": "plan", "revision": draft.revision, "accountId": "bluesky"})
    assert wrong.status_code == 409

    planned = api("POST", path, json={"action": "plan", "revision": draft.revision, "at": chosen, "accountId": "x-second"})
    assert_media_ok(planned)
    # a plan is a new revision: another window that showed the version before it can neither save over it nor approve it
    assert planned.json()["revision"] == draft.revision + 1
    stale_plan = api("POST", path, json={"action": "plan", "revision": draft.revision, "accountId": "x"})
    assert stale_plan.status_code == 409
    stale_approval = api("POST", path, json={"action": "approve", "revision": draft.revision})
    assert stale_approval.status_code == 409

    # reopening the review shows the plan, not the draft's first state
    [story] = api("GET", "/v1/media/review").json()["stories"]
    [version] = story["versions"]
    assert version["plan"] == {"at": chosen}
    assert version["accountId"] == "x-second"

    # approving with no time of its own uses the planned one
    approved = api("POST", path, json={"action": "approve", "revision": planned.json()["revision"]})
    assert_media_ok(approved)
    with closing(MediaStore()) as store:
        [delivery] = store.conn.execute("SELECT due_at, account_id FROM media_deliveries WHERE draft_id = ?", (draft.id,)).fetchall()
    assert datetime.fromisoformat(delivery["due_at"]) >= datetime.fromisoformat(chosen)
    assert delivery["account_id"] == "x-second"


def test_a_versions_picture_is_changed_in_review_kept_by_the_engine_and_a_switched_off_one_cannot_be_approved(api, monkeypatch):
    clock = Clock()
    monkeypatch.setattr(routes_media_support, "SystemClock", Clock)
    with closing(MediaStore()) as store:
        store.set_switch(True)
        account = add_account(store, Platform.X)
        add_account(store, Platform.INSTAGRAM)
        add_story(store, "release", "CSV export is available.")
        [draft] = drafts.write_drafts(store, accounts=[account], voice=voice.load(store),
                                      writer=Writer(), clock=clock)
        # the same draft, written for a network that cannot post without a picture, with the one it was drafted with
        first = '[["image", "https://fernhill.coffee/img/first.jpg", 1080, 1350, 0.0]]'
        store.conn.execute("UPDATE media_drafts SET platform = 'instagram', account_id = 'instagram', media_json = ? WHERE id = ?",
                           (first, draft.id))
        batch.build_daily_batch(store, clock)
    path = f"/v1/media/review/drafts/{draft.id}/decision"
    picture = {"kind": "image", "url": "https://fernhill.coffee/img/winter-blend.jpg", "width": 1080, "height": 1350, "seconds": 0.0, "alt": "A bag"}

    # a picture that is not a public https address is refused, and changes nothing
    bad = api("POST", path, json={"action": "plan", "revision": draft.revision, "media": [{**picture, "url": "http://x.test/a.jpg"}]})
    assert bad.status_code == 409

    swapped = api("POST", path, json={"action": "plan", "revision": draft.revision, "media": [picture]})
    assert_media_ok(swapped)
    [story] = api("GET", "/v1/media/review").json()["stories"]
    [version] = story["versions"]
    assert version["media"] == [picture] and version["revision"] == swapped.json()["revision"]

    # a picture taken away leaves a version the engine will not approve
    bare = api("POST", path, json={"action": "plan", "revision": version["revision"], "media": []})
    assert_media_ok(bare)
    assert api("POST", path, json={"action": "approve", "revision": bare.json()["revision"]}).status_code == 409
    # ...and it stays in its story, where the picture can be put back, not in the held list that has no way to
    review = api("GET", "/v1/media/review").json()
    [story] = review["stories"]
    assert story["versions"][0]["media"] == [] and review["held"] == []

    # switched off in Change, it is kept off: no way of approving it, in Review or in the Inbox, lets it out
    off = api("POST", path, json={"action": "plan", "revision": bare.json()["revision"], "media": [picture], "off": True})
    assert_media_ok(off)
    assert api("POST", path, json={"action": "approve", "revision": off.json()["revision"]}).status_code == 409
    with closing(MediaStore()) as store:
        try:
            batch.approve(store, draft.id, off.json()["revision"], clock)
        except batch.DraftConflict:
            pass
        else:
            raise AssertionError("an Inbox approval let a switched-off version out")
        assert store.conn.execute("SELECT id FROM media_deliveries WHERE draft_id = ?", (draft.id,)).fetchone() is None


def test_a_draft_held_for_its_picture_is_repaired_with_its_words_in_one_review_and_then_approved(api, monkeypatch):
    clock = Clock()
    monkeypatch.setattr(routes_media_support, "SystemClock", Clock)
    with closing(MediaStore()) as store:
        store.set_switch(True)
        account = add_account(store, Platform.X)
        add_account(store, Platform.INSTAGRAM)
        add_story(store, "release", "CSV export is available. Exports can include headers.")
        [draft] = drafts.write_drafts(store, accounts=[account], voice=voice.load(store),
                                      writer=Writer(), clock=clock)
        # written for Instagram with no picture: the engine holds it for that, and for nothing else
        store.conn.execute("UPDATE media_drafts SET platform = 'instagram', account_id = 'instagram', state = 'embargoed', "
                           "media_json = '[]' WHERE id = ?", (draft.id,))
    path = f"/v1/media/review/drafts/{draft.id}/decision"
    picture = {"kind": "image", "url": "https://fernhill.coffee/img/winter-blend.jpg", "width": 1080, "height": 1350, "seconds": 0.0}

    review = api("GET", "/v1/media/review").json()
    [story] = review["stories"]
    [version] = story["versions"]
    assert version["media"] == [] and review["held"] == []

    # the words are changed first and the picture after, as the editor saves them: the words are not refused for the
    # missing picture, and the picture does not need the words to be approved first
    edited = api("POST", path, json={"action": "edit", "revision": version["revision"], "text": "CSV export is available."})
    assert_media_ok(edited)
    repaired = api("POST", path, json={"action": "plan", "revision": edited.json()["revision"], "media": [picture]})
    assert_media_ok(repaired)
    # reopening the review after the repair: it is still in its story, with the picture, not turned into a held draft
    reopened = api("GET", "/v1/media/review").json()
    [story] = reopened["stories"]
    [again] = story["versions"]
    assert again["media"] == [picture] and reopened["held"] == []
    approved = api("POST", path, json={"action": "approve", "revision": again["revision"]})
    assert_media_ok(approved)
    assert approved.json()["deliveryId"]


@pytest.mark.variant("Editing an unsupported model claim can unblock approval, but human edits must still reject private source text")
def test_a_persons_own_words_save_and_approve_while_an_unsourced_model_claim_stays_held(api, monkeypatch):
    clock = Clock()
    monkeypatch.setattr(routes_media_support, "SystemClock", Clock)
    private_fact = "Exports will launch on January 14."
    with closing(MediaStore()) as store:
        store.set_switch(True)
        account = add_account(store, Platform.X)
        add_story(store, "release", "CSV export is available.")
        add_story(store, "unreleased", private_fact, visibility="private")
        written = drafts.write_drafts(store, accounts=[account], voice=voice.load(store),
                                      writer=Writer("CSV export is twice as fast."), clock=clock)
    by_source = {draft.source_item_ids[0]: draft for draft in written}

    def decide(source, revision, action, **body):
        return api("POST", f"/v1/media/review/drafts/{by_source[source].id}/decision",
                   json={"action": action, "revision": revision, **body})

    # nobody has touched it: the writer's claim has no source, so it cannot be approved
    assert decide("release", 1, "approve").status_code == 409
    # the person's words are still checked against what may not be said yet
    assert decide("unreleased", 1, "edit", text=private_fact).status_code == 409
    edited = decide("release", 1, "edit", text="CSV export is available. See you at the counter.")
    assert_media_ok(edited)
    approved = decide("release", edited.json()["revision"], "approve")
    assert_media_ok(approved)
    assert approved.json()["deliveryId"]


def test_held_reply_in_the_persons_own_words_is_handed_off(api, monkeypatch):
    clock = Clock()
    monkeypatch.setattr(routes_media_support, "SystemClock", Clock)
    with closing(MediaStore()) as store:
        store.set_switch(True)
        account = add_account(store, Platform.X)
        add_story(store, "release", "CSV export is available. Exports can include headers.")
        [draft] = drafts.write_drafts(store, accounts=[account], voice=voice.load(store),
                                      writer=Writer(), clock=clock)
        store.conn.execute("UPDATE media_drafts SET kind = 'reply', target = '@reader' WHERE id = ?", (draft.id,))
        batch.build_daily_batch(store, clock)

    path = f"/v1/media/review/drafts/{draft.id}/decision"
    hold = api("POST", path, json={"action": "hold", "revision": draft.revision})
    assert_media_ok(hold)
    with closing(MediaStore()) as store:
        assert batch.build_daily_batch(store, clock) is None

    review = api("GET", "/v1/media/review").json()
    assert review["stories"] == []
    [held] = review["held"]
    assert held["id"] == draft.id and held["revision"] > draft.revision
    assert api("POST", path, json={"action": "approve", "revision": draft.revision}).status_code == 409
    replacement = "Thanks for asking. It is on the way."
    edited = api("POST", path, json={"action": "edit", "revision": held["revision"], "text": replacement})
    assert_media_ok(edited)
    approved = api("POST", path, json={"action": "approve", "revision": edited.json()["revision"]})
    assert_media_ok(approved)
    assert approved.json()["state"] == "you_send" and approved.json()["deliveryId"] is None
    [handoff] = api("GET", "/v1/media/review").json()["replies"]
    assert handoff["copy"] == replacement
    with closing(MediaStore()) as store:
        assert not store.conn.execute("SELECT id FROM media_deliveries").fetchall()
