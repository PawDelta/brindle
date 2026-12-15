import json
from datetime import datetime, timezone
from urllib.parse import urlsplit

import pytest

from brindle.media.sources import SourceError, collect
from brindle.media.sources.github import GitHubConnector
from brindle.media.sources.rss import RSSConnector
from brindle.media.sources.website import WebsiteConnector
from brindle.media.store import MediaStore
from brindle.media.types import Visibility


class _Clock:
    def now(self):
        return datetime(2026, 12, 16, tzinfo=timezone.utc)


@pytest.fixture
def store(tmp_path):
    store = MediaStore(tmp_path / "media.db")
    store.set_switch(True)
    yield store
    store.close()


def _source(store, source_id, kind, *, paused=False):
    store.conn.execute(
        "INSERT INTO media_sources (id, kind, name, paused, created_at) VALUES (?, ?, ?, ?, ?)",
        (source_id, kind, source_id, paused, _Clock().now().isoformat()),
    )


def test_collect_reads_github_and_records_only_public_release_events(store):
    release = {"tag_name": "v2.15", "name": "Faster search", "body": "Search is twice as fast.",
               "published_at": "2026-12-15T10:00:00Z", "draft": False}
    pull = {"number": 12, "title": "Search improvements", "merged_at": "2026-12-14T13:00:00Z"}

    def github(url, *, token_ref=None):
        path = urlsplit(url).path
        private = path.startswith("/repos/team/private")
        if private and token_ref != "private-ref":
            return 404, b""
        suffix = path.split("/", 4)[-1]
        data = {
            "public": {"private": False, "default_branch": "main"},
            "private": {"private": True, "default_branch": "main"},
            "releases": [release, {**release, "tag_name": "v3.0", "draft": True}],
            "pulls": [{"number": 12}, {"number": 13, "merged_at": None}],
            "pulls/12": pull,
        }[suffix]
        return 200, json.dumps(data).encode()

    _source(store, "public", "github")
    _source(store, "private", "github")
    _source(store, "paused", "github", paused=True)
    connectors = [
        GitHubConnector("public", "team/public", github),
        GitHubConnector("private", "team/private", github, token_ref="private-ref"),
        GitHubConnector("paused", "team/paused", github),
    ]

    items = collect(store, connectors, _Clock())
    assert [(item.source_id, item.external_id, item.visibility) for item in items] == [
        ("public", "pr-12", Visibility.PUBLIC),
        ("public", "v2.15", Visibility.PUBLIC),
        ("private", "pr-12", Visibility.PRIVATE),
        ("private", "v2.15", Visibility.PRIVATE),
    ]
    events = store.conn.execute("SELECT kind, source_id, ref FROM media_events").fetchall()
    assert [tuple(event) for event in events] == [("release_published", "public", "v2.15")]
    assert collect(store, connectors, _Clock()) == []
    assert store.conn.execute("SELECT COUNT(*) FROM media_source_items").fetchone()[0] == len(items)
    assert store.conn.execute("SELECT COUNT(*) FROM media_events").fetchone()[0] == 1


@pytest.mark.parametrize("body", [
    b"""<rss version="2.0"><channel><item><guid>entry-1</guid>
    <title>Launch</title><description>&lt;p&gt;Improved search&lt;/p&gt;</description>
    <link>https://example.com/launch</link><author>Team</author>
    <pubDate>Tue, 15 Dec 2026 10:00:00 GMT</pubDate></item></channel></rss>""",
    b"""<feed xmlns="http://www.w3.org/2005/Atom"><entry><id>entry-1</id>
    <title>Launch</title><content type="html">&lt;p&gt;Improved search&lt;/p&gt;</content>
    <link rel="self" href="/feed/entry-1"/><link href="/launch"/>
    <author><name>Team</name></author><published>2026-12-15T10:00:00Z</published></entry></feed>""",
], ids=["rss", "atom"])
def test_feed_extracts_entries_and_respects_since(body):
    connector = RSSConnector("feed", "https://example.com/feed", lambda _url: (200, body))
    [item] = connector.fetch(datetime(2026, 12, 15, tzinfo=timezone.utc))
    assert (item.external_id, item.title, item.text, item.author, item.link) == (
        "entry-1", "Launch", "Improved search", "Team", "https://example.com/launch",
    )
    assert connector.fetch(item.published_at) == []


def test_website_collects_only_in_scope_and_emits_changed_pages(store):
    _source(store, "docs", "website")
    start = "https://example.com/docs"
    guide = start + "/guide"
    pages = {
        start: b"""<title>Documentation</title><p>Welcome</p><script>ignore()</script>
        <a href='/docs/guide#install'>Guide</a><a href='/docs-other'>Unrelated</a>
        <a href='https://outside.example/docs'>Outside</a>""",
        guide: b"<title>Guide</title><p>Search is faster.</p>",
    }

    def connector():
        return WebsiteConnector("docs", start, lambda url: (200, pages[url]))

    assert [item.external_id for item in collect(store, [connector()], _Clock())] == [start, guide]
    assert collect(store, [connector()], _Clock()) == []
    pages[guide] = b"<title>Guide</title><p>Search is twice as fast.</p>"
    [changed] = collect(store, [connector()], _Clock())
    assert changed.external_id == guide
    assert changed.text == "Search is twice as fast."
    row = store.conn.execute("SELECT text FROM media_source_items WHERE external_id = ?", (guide,)).fetchone()
    assert row["text"] == changed.text


def test_website_refuses_private_addresses_and_redirects():
    def unexpected_get(url):
        pytest.fail(f"Requested rejected URL {url}")

    with pytest.raises(SourceError):
        WebsiteConnector("site", "http://127.0.0.1/docs", unexpected_get).fetch(None)
    with pytest.raises(SourceError):
        WebsiteConnector("site", "https://example.com/docs", lambda _url: (302, b"")).fetch(None)
