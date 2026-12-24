import http.client
import json
import os
import socket
from contextlib import closing
from datetime import timedelta
from io import BytesIO
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from typer.testing import CliRunner

from brindle import keystore, model_access, provider_homes
from brindle.daemon import lifecycle
from brindle.media import batch, cli, composer, digest, entry, voice
from brindle.media import clock as media_clock
from brindle.media.drafts import WriterInput
from brindle.media.email.drafting import NewsletterRequest
from brindle.media.email.writer import ModelNewsletterWriter
from brindle.media.queue import DeliveryState
from brindle.media.sources import SourceError
from brindle.media.sources import transport
from brindle.media.store import MediaStore
from brindle.media.types import Account, DraftKind, Platform, SourceItem

from media.media_fixtures import Clock, add_account, add_delivery, media_store  # noqa: F401 - pytest finds the fixture by this name


def test_tick_leaves_disabled_store_unopened(tmp_path, monkeypatch):
    def unexpected(*args, **kwargs):
        raise AssertionError("Media is off")

    monkeypatch.setattr(entry, "run_once", unexpected)
    monkeypatch.setattr(digest, "deliver_weekly", unexpected)
    store_path = tmp_path / "media.db"
    monkeypatch.setattr(cli, "MediaStore", lambda: MediaStore(store_path))
    with closing(MediaStore(store_path)) as store:
        store.set_switch(False)
        assert not entry.tick(store, Clock()).ran
        assert CliRunner().invoke(cli.app, ["run"]).exit_code == 0
        assert list(tmp_path.iterdir()) == [store.switch_path]


def test_tick_drafts_from_saved_release_and_sends_due_approval(brindle_home, monkeypatch):
    class FakeClock(Clock):
        elapsed = timedelta()

        def now(self):
            return super().now() + self.elapsed

    clock = FakeClock()
    fact = "Exports now support CSV."
    release = {"tag_name": "v2.14", "body": fact, "draft": False,
               "published_at": clock.now().isoformat()}
    root = "/repos/team/project"
    responses = {root: {"private": False, "default_branch": "main"},
                 f"{root}/releases": [release], f"{root}/pulls": []}

    def get(url, **kwargs):
        return 200, json.dumps(responses[urlsplit(url).path]).encode()

    competing_results = []

    def ask(binary, model, prompt, cwd, env, **kwargs):
        if not competing_results:
            competing_results.append(None)
            with closing(MediaStore()) as competing_store:
                competing_results[0] = entry.tick(competing_store, clock).ran
        return fact if fact in prompt else None

    deliveries = []
    monkeypatch.setattr(entry, "get_source", get)
    monkeypatch.setattr(model_access, "ask", ask)
    monkeypatch.setattr(digest, "deliver_weekly", lambda store, now: deliveries.append(now))
    monkeypatch.setattr(media_clock, "SystemClock", lambda: clock)
    with closing(MediaStore()) as store:
        store.set_switch(True)
        add_account(store, Platform.X)
        store.conn.execute(
            "INSERT INTO media_sources (id, kind, name, config_json, created_at) VALUES (?, ?, ?, ?, ?)",
            ("releases", "github", "Releases", json.dumps({"repo": "team/project"}), clock.now().isoformat()),
        )

        first = entry.tick(store, clock)
        assert (first.new_items, first.drafts, first.sent) == (1, 1, 0)
        assert competing_results == [False]
        [item] = batch.inbox_items(store, clock)
        [group] = item.groups
        [draft] = group.drafts
        assert draft.text == fact
        batch.approve(store, draft.id, draft.revision, clock, batch_id=item.batch_id)

        responses[root] = {"error": "source is unavailable"}
        lifecycle._media_sweep()
        [delivery] = store.conn.execute("SELECT state, dry_run, remote_id FROM media_deliveries")
        assert tuple(delivery) == (DeliveryState.SENT.value, 1, None)
        assert entry.tick(store, clock).sent == 0
        assert deliveries == [clock.now()]
        clock.elapsed += timedelta(days=7)
        entry.tick(store, clock)
        assert deliveries == [Clock().now(), clock.now()]


_STORY = SourceItem("news", "1", "Open at seven", "We open at seven.", None, None, kind="post")


@pytest.mark.parametrize("call", [
    pytest.param(
        lambda store: entry.ModelDraftWriter(store).write(WriterInput(
            Account("x", Platform.X, "@team"), DraftKind.POST, voice.Voice(), (_STORY,), (), 280, None)),
        marks=pytest.mark.variant("Social drafting must use the Brindle Claude sign-in even when CLAUDE_CONFIG_DIR is set."),
    ),
    lambda store: composer.ModelRewriter().rewrite("We open at seven.", "shorter", "x", 280),
    lambda store: ModelNewsletterWriter(store).write(NewsletterRequest(voice.Voice(), (_STORY,))),
], ids=["draft", "ask-media", "newsletter"])
def test_media_calls_claude_with_the_sign_in_made_inside_brindle(brindle_home, tmp_path, monkeypatch, call):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "their-own"))       # where they never signed in
    home = Path(os.environ["BRINDLE_CLAUDE_CONFIG_HOME"])
    home.mkdir(parents=True)
    (home / provider_homes.SIGNED_IN).write_text("1")
    homes = []
    monkeypatch.setattr(model_access, "ask", lambda binary, model, prompt, cwd, env, **kwargs:
                        homes.append(env.get("CLAUDE_CONFIG_DIR")))
    with closing(MediaStore()) as store:
        store.set_switch(True)
        call(store)
    assert homes == [str(home)]


def test_media_transport_rejects_private_dns_answers(monkeypatch):
    peer = (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("127.0.0.1", 443))
    monkeypatch.setattr(socket, "getaddrinfo", lambda *args, **kwargs: [peer])

    def unexpected_socket(*args, **kwargs):
        raise AssertionError("The transport tried to connect to a private peer")

    monkeypatch.setattr(socket, "socket", unexpected_socket)
    with pytest.raises(SourceError):
        transport.get_source("http://example.com")


def test_live_tick_publishes_and_cli_refreshes_weekly_inbox(brindle_home, monkeypatch):
    class FakeClock(Clock):
        elapsed = timedelta()

        def now(self):
            return super().now() + self.elapsed

    class Response(BytesIO):
        status = 200

        def getheaders(self):
            return []

    class FakeHTTPSConnection:
        def __init__(self, host, port, **kwargs):
            assert host == "api.x.com"

        def request(self, method, path, body, headers):
            requests.append((method, path))
            assert headers["Authorization"] == "Bearer fake-live-token"
            assert urlsplit(path).path == "/2/tweets"
            if method == "POST":
                assert json.loads(body)["text"] == "A live post"
                self.payload = {"data": {"id": "42"}}
            else:
                self.payload = {"data": [{"id": "42", "created_at": posted_at.isoformat(),
                                          "public_metrics": {"impression_count": impressions}}]}

        def getresponse(self):
            return Response(json.dumps(self.payload).encode())

        def close(self):
            pass

    clock = FakeClock()
    posted_at = clock.now()
    impressions = 3
    requests = []
    monkeypatch.setenv(keystore.FORCE_ENV, "file")
    monkeypatch.setattr(http.client, "HTTPSConnection", FakeHTTPSConnection)
    monkeypatch.setattr(media_clock, "SystemClock", lambda: clock)
    monkeypatch.setattr(cli, "SystemClock", lambda: clock)

    with closing(MediaStore()) as store:
        store.set_switch(True)
        store.write_setting("dry_run", "0")
        stamp = posted_at.isoformat()
        for account_id, dry_run, post in (
            ("live", 0, "A live post"), ("dry", 1, "A preview"), ("missing", 0, "A post without credentials"),
        ):
            store.conn.execute(
                "INSERT INTO media_accounts (id, platform, handle, dry_run, created_at) VALUES (?, 'x', ?, ?, ?)",
                (account_id, f"@{account_id}", dry_run, stamp),
            )
            store.conn.execute(
                """INSERT INTO media_drafts
                     (id, account_id, platform, kind, text, stakes, state, content_hash, created_at, updated_at)
                   VALUES (?, ?, 'x', 'post', ?, 'low', 'approved', ?, ?, ?)""",
                (account_id, account_id, post, account_id, stamp, stamp),
            )
        keystore.default_store("brindle-media-x", "live").save({"value": "fake-live-token"})
        keystore.default_store("brindle-media-x", "dry").save({"value": "fake-dry-token"})

        lifecycle._media_sweep()
        assert [tuple(row) for row in store.conn.execute(
            "SELECT account_id, state, dry_run, remote_id FROM media_deliveries ORDER BY account_id"
        )] == [("dry", "sent", 1, None), ("live", "sent", 0, "42"), ("missing", "sent", 1, None)]
        assert [method for method, _ in requests] == ["POST", "GET"]

        impressions = 17
        clock.elapsed += timedelta(days=7)
        result = CliRunner().invoke(cli.app, ["run"])
        assert result.exit_code == 0, result.exception
        assert [method for method, _ in requests] == ["POST", "GET", "GET"]
        [report] = [item for item in digest.inbox_items(store) if item.totals.posts]
        assert (report.totals.posts, report.totals.impressions) == (1, impressions)


@pytest.mark.variant("offline, a live post was recorded as sent without going out")
def test_a_live_post_due_while_offline_stays_scheduled(media_store, monkeypatch):  # noqa: F811
    clock = Clock()
    add_delivery(media_store, Platform.X, "due", clock.now().isoformat(), state="scheduled")
    monkeypatch.setattr(entry.airgap, "enabled", lambda: True)

    assert entry.tick(media_store, clock).ran

    assert tuple(media_store.conn.execute(
        "SELECT q.state, d.state FROM media_deliveries q JOIN media_drafts d ON d.id = q.draft_id"
    ).fetchone()) == ("scheduled", "scheduled")
