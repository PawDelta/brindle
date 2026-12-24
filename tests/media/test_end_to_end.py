import json
from contextlib import closing
from datetime import timedelta
from urllib.parse import urlsplit

from brindle.media import agent, batch, drafts, metrics
from brindle.media.adapters.x import XAdapter
from brindle.media.queue import DeliveryState
from brindle.media.sources import collect
from brindle.media.sources.github import GitHubConnector
from brindle.media.store import MediaStore
from brindle.media.types import DraftState, Platform, Stakes

from media.media_fixtures import Clock, add_account


def test_release_goes_through_inbox_approval_and_dry_run(tmp_path):
    clock = Clock()
    public_fact = "Exports now support CSV."
    private_fact = "Exports now support spreadsheets."
    release = {"tag_name": "v2.14", "body": public_fact, "draft": False,
               "published_at": clock.now().isoformat()}
    releases = [release]

    def github(url, *, token_ref=None):
        _, _, _, repo, *endpoint = urlsplit(url).path.split("/")
        private = repo == "private"
        if not endpoint:
            data = {"private": private, "default_branch": "main"}
        elif endpoint == ["releases"]:
            data = [] if private else releases
        elif endpoint == ["pulls"]:
            data = [{"number": 12, "body": private_fact, "title": "Spreadsheets",
                     "merged_at": clock.now().isoformat()}] if private else []
        else:
            raise AssertionError(f"Unexpected GitHub path: {url}")
        return 200, json.dumps(data).encode()

    class Model:
        def write(self, request):
            text = request.quotable[0].text if request.quotable else private_fact
            return drafts.WriterOutput(text, Stakes.LOW)

    connectors = [GitHubConnector("public", "team/public", github),
                  GitHubConnector("private", "team/private", github, token_ref="private-ref")]
    rule = json.dumps({"text": "Once 2.15 ships", "mode": "after_event",
                       "unlock": {"kind": "release_published", "ref": "2.15", "source_id": "public"}})
    with closing(MediaStore(tmp_path / "media.db")) as store:
        store.set_switch(True)
        store.conn.executemany(
            "INSERT INTO media_sources (id, kind, name, visibility, rule_json, created_at) "
            "VALUES (?, 'github', ?, ?, ?, ?)",
            [("public", "Public releases", "public", None, clock.now().isoformat()),
             ("private", "Internal changes", "private", rule, clock.now().isoformat())],
        )
        account = add_account(store, Platform.X)
        adapter = XAdapter()
        adapters = {account.id: adapter}
        model = Model()

        first = agent.run_once(store, clock=clock, connectors=connectors, writer=model, adapters=adapters)
        assert (first.new_items, first.drafts, first.sent) == (2, 2, 0)
        [item] = batch.inbox_items(store, clock)
        [story] = item.groups
        [draft] = story.drafts
        assert draft.text == public_fact
        [held] = drafts.list_drafts(store, state=DraftState.EMBARGOED.value)
        assert held.text == private_fact and held.batch_id is None
        assert adapter.previews == []

        batch.approve(store, draft.id, draft.revision, clock, batch_id=item.batch_id)
        assert agent.run_once(store, clock=clock, connectors=connectors, writer=model, adapters=adapters).sent == 1
        assert agent.run_once(store, clock=clock, connectors=connectors, writer=model, adapters=adapters).sent == 0
        [preview] = adapter.previews
        assert (preview.draft_id, preview.revision, preview.text) == (draft.id, draft.revision, public_fact)
        [delivery] = store.conn.execute("SELECT state, dry_run, remote_id FROM media_deliveries").fetchall()
        assert tuple(delivery) == (DeliveryState.SENT.value, 1, None)
        assert batch.inbox_items(store, clock) == []
        assert metrics.read(store, start=clock.now() - timedelta(days=1),
                            end=clock.now() + timedelta(days=1), as_of=clock.now()) == []

        shipped = "Spreadsheet exports have shipped."
        releases.append({**release, "tag_name": "v2.15", "body": shipped})
        # Resume after a pass that saved the release before reaching the writer.
        collect(store, connectors, clock)
        resumed = agent.run_once(store, clock=clock, connectors=connectors, writer=model)
        assert (resumed.new_items, resumed.drafts, resumed.sent) == (0, 1, 0)
        [item] = batch.inbox_items(store, clock)
        assert {pending.text for group in item.groups for pending in group.drafts} == {private_fact, shipped}
