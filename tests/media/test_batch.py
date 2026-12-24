import json

import pytest

from brindle.daemon.routes_actions import inbox_action
from brindle.media import batch, drafts, voice
from brindle.media.types import DraftState, Platform
from brindle.service import inbox
from brindle.service.errors import ServiceError

from media.media_fixtures import Clock, Writer, add_account, add_story, media_store


def test_daily_batch_projects_stories_and_handles_inbox_actions(db, media_store):
    first = add_story(media_store, "exports", "Exports now support CSV. Reports support filters.")
    second = add_story(media_store, "themes", "Themes sync across devices.")
    accounts = [add_account(media_store, platform) for platform in (Platform.X, Platform.BLUESKY)]
    for story in (first, second):
        drafts.write_drafts(media_store, items=[story], accounts=accounts,
                            voice=voice.Voice(), writer=Writer(), clock=Clock())
        batch.build_daily_batch(media_store, Clock())

    def projected():
        return [item for item in inbox.items(db, None, snapshot_rows=[]) if item.product == "media"]

    item, = projected()
    stories = {story.id: story.drafts for story in item.media_stories}
    assert set(stories) == {first.source_id, second.source_id}
    assert all({draft.platform for draft in group} == {"x", "bluesky"} for group in stories.values())

    edited, skipped = stories[first.source_id]
    body = {"draft_id": edited.id, "revision": edited.revision}
    replacement = "Reports support filters."
    result = inbox_action(db, {"id": item.request_id, "action": "media-edit"}, {**body, "text": replacement})
    assert result["revision"] == edited.revision + 1
    assert voice.load(media_store).examples == (replacement,)
    with pytest.raises(ServiceError) as stale:
        inbox_action(db, {"id": item.request_id, "action": "media-approve"}, body)
    assert stale.value.http_status == 409

    inbox_action(db, {"id": item.request_id, "action": "media-approve"}, {**body, **result})
    inbox_action(db, {"id": item.request_id, "action": "media-skip"},
                 {"draft_id": skipped.id, "revision": skipped.revision})
    remaining, = projected()
    assert [story.id for story in remaining.media_stories] == [second.source_id]
    by_id = {draft.id: draft for draft in drafts.list_drafts(media_store)}
    assert by_id[edited.id].state is DraftState.APPROVED
    assert by_id[edited.id].text == replacement
    assert by_id[skipped.id].state is DraftState.SKIPPED


@pytest.mark.variant("An embargoed private fact must stay outside the inbox until its own release event unlocks it.")
def test_private_fact_waits_for_unlock_outside_inbox(media_store):
    private_fact = "Exports will launch on January 14."
    private = add_story(media_store, "unreleased", private_fact, visibility="private", rule=json.dumps({
        "text": "Quote after the release", "mode": "after_event",
        "unlock": {"kind": "release_published", "ref": "2.15"},
    }))
    account = add_account(media_store, Platform.X)
    held, = drafts.write_drafts(media_store, items=[private], accounts=[account], voice=voice.Voice(),
                                writer=Writer(private_fact), clock=Clock())

    assert held.state is DraftState.EMBARGOED
    assert batch.build_daily_batch(media_store, Clock()) is None
    assert batch.inbox_items(media_store, Clock()) == []
    stored, = drafts.list_drafts(media_store)
    assert stored.state is DraftState.EMBARGOED and stored.batch_id is None

    media_store.conn.execute(
        "INSERT INTO media_events (id, kind, source_id, ref, happened_at) VALUES (?, ?, ?, ?, ?)",
        ("release-event", "release_published", private.source_id, "2.15", Clock().now().isoformat()),
    )
    built = batch.build_daily_batch(media_store, Clock())
    assert built.groups[0].draft_ids == (held.id,)
    inbox_item, = batch.inbox_items(media_store, Clock())
    assert inbox_item.groups[0].drafts[0].state is DraftState.AWAITING_APPROVAL
