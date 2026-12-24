import asyncio
import json
from contextlib import nullcontext
from datetime import datetime, timezone
from io import BytesIO
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest

from brindle.media import entry, onboarding, release_link
from brindle.media.sources import SourceError, collect
from brindle.media.sources.github import GitHubConnector
from brindle.media.sources.rss import RSSConnector
from brindle.media.sources.website import WebsiteConnector
from brindle.media.store import MediaStore
from brindle.media.types import Visibility
from brindle.service.errors import ServiceError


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


@pytest.fixture
def release_link_sources(brindle_home, monkeypatch):
    release = {"tag_name": "v2.15", "name": "Faster search", "body": "New index",
               "html_url": "https://github.com/team/public/releases/tag/v2.15",
               "published_at": "2026-12-16T10:00:00Z", "draft": False}
    requests = []
    releases = [release]

    def github(url, **_):
        _, _, _, repo, *resource = urlsplit(url).path.split("/")
        requests.append((repo, resource))
        if not resource:
            answer = {"private": repo == "private", "default_branch": "main"}
        elif resource == ["releases"]:
            answer = releases
        else:
            raise AssertionError(resource)
        return 200, json.dumps(answer).encode()

    class Vault:
        record = None
        error = None

        def load(self):
            if self.error is not None:
                raise self.error
            return self.record

        def save(self, record):
            self.record = record

    vault = Vault()
    monkeypatch.setattr(release_link.keystore, "backend_name", lambda: "keychain")
    monkeypatch.setattr(release_link, "_vault", lambda: vault)
    monkeypatch.setattr(release_link, "get_source", github)
    return SimpleNamespace(vault=vault, requests=requests, releases=releases)


@pytest.fixture
def release_link_server(monkeypatch):
    class Server:
        def __init__(self):
            self.requests = []
            self.response = 201

        def connection(self, host, port, **_):
            def request(method, path, *, body, headers):
                self.requests.append((host, method, path, headers["Authorization"], json.loads(body)))

            def getresponse():
                if isinstance(self.response, Exception):
                    raise self.response
                return nullcontext(SimpleNamespace(status=self.response))

            return SimpleNamespace(request=request, getresponse=getresponse, close=lambda: None)

    server = Server()
    monkeypatch.setattr(release_link.http.client, "HTTPSConnection", server.connection)
    return server


@pytest.mark.parametrize("response", [
    pytest.param(201, marks=pytest.mark.variant(
        "A successful release forward while local Media is off must save its cursor and avoid sending the release twice.")),
    pytest.param(409, marks=pytest.mark.variant("An already-received release must not show a failure")),
])
def test_release_link_forwards_new_public_release_with_team_key(
    release_link_sources, release_link_server, media_staff, response,
):
    from brindle.daemon.lifecycle import _release_link_sweep

    store = MediaStore()
    store.set_switch(False)
    release_link_server.response = response
    release_link.connect("team-key-for-test", "https://media.example.org", clock=_Clock())
    release_link.set_repos(["Team/Public"])
    media_staff(False)
    _release_link_sweep()
    assert not release_link_sources.requests
    assert not release_link_server.requests
    media_staff(True)
    with entry._run_lock(store):
        _release_link_sweep()
        _release_link_sweep()
    assert release_link.status()["failure"] is None
    assert not store.switched_on()
    assert not store.exists()
    assert release_link_sources.requests == [("public", []), ("public", ["releases"])] * 2

    [(host, method, path, auth, payload)] = release_link_server.requests
    assert (host, method, path, auth) == ("media.example.org", "POST", "/api/v1/releases", "Bearer team-key-for-test")
    assert payload == {
        "repo": "team/public", "tag": "v2.15", "title": "Faster search",
        "url": "https://github.com/team/public/releases/tag/v2.15",
        "published_at": "2026-12-16T10:00:00+00:00", "body": "New index",
        "idempotency_key": "team/public:v2.15",
    }


@pytest.mark.variant("A saved repository list must not trigger discovery or forwarding without a team credential.")
def test_release_link_has_no_send_without_team_key(release_link_sources, release_link_server):
    release_link.set_repos(["team/public"])
    release_link.tick()
    assert not release_link_server.requests
    assert not release_link_sources.requests


@pytest.fixture
def launch_handoff_server(release_link_sources, db, monkeypatch, tmp_path):
    from brindle.db import Agent, Workspace

    path = str(tmp_path.resolve())
    db.add_workspace(Workspace("home", path, "home", "main", "main", None, path, None, "", 0))
    db.add_agent(Agent("boss", "home", "supervisor", "claude", None, "interactive",
                       "idle", "", None, 0))
    monkeypatch.setenv("BRINDLE_AGENT_ID", "boss")
    server = SimpleNamespace(requests=[], launches={}, error=None)

    def connection(host, port, **_):
        def request(method, path, *, body, headers):
            server.requests.append((host, method, path, headers["Authorization"], json.loads(body)))

        def getresponse():
            if server.error is not None:
                raise server.error
            payload = server.requests[-1][-1]
            key = payload["idempotency_key"]
            status = 409 if key in server.launches else 201
            url = server.launches.setdefault(key, f"https://media.example.org/launches/{len(server.launches) + 1}")
            response = BytesIO(json.dumps({"launch_url": url}).encode())
            response.status = status
            return response

        return SimpleNamespace(request=request, getresponse=getresponse, close=lambda: None)

    monkeypatch.setattr(release_link.http.client, "HTTPSConnection", connection)
    return server


def test_launch_handoff_shows_link_in_supervisor_tool(launch_handoff_server, media_staff):
    from brindle.mcp_server import ToolError, launch_with_media, mcp

    release_link.connect("team-key-for-test", "https://media.example.org/instance")
    args = {"name": "Faster search", "day": "2026-12-18", "notes": "New index\nBuild is ready",
            "page_url": "https://example.org/search", "idempotency_key": "index-v2"}
    reply = asyncio.run(mcp.call_tool("launch_with_media", args))

    assert reply.content[0].text == "https://media.example.org/launches/1"
    assert launch_handoff_server.requests == [
        ("media.example.org", "POST", "/instance/api/v1/launches", "Bearer team-key-for-test", args),
    ]
    media_staff(False)
    with pytest.raises(ToolError):
        asyncio.run(launch_with_media(**args))
    assert len(launch_handoff_server.requests) == 1


def test_launch_handoff_missing_team_key_sends_nothing(launch_handoff_server, release_link_sources):
    from brindle.mcp_server import launch_with_media

    release_link.connect("team-key-for-test", "https://media.example.org")
    release_link_sources.vault.record = None
    assert asyncio.run(launch_with_media("Faster search", "2026-12-18", "New index")) == "Connect Media in Settings"
    assert not launch_handoff_server.requests


@pytest.mark.variant("Media returns a conflict for the same launch and the tool must return the original link")
def test_launch_handoff_repeated_call_uses_same_key(launch_handoff_server):
    from brindle.mcp_server import launch_with_media

    release_link.connect("team-key-for-test", "https://media.example.org")
    brief = ("Faster search", "2026-12-18", "New index")
    first = asyncio.run(launch_with_media(*brief))
    second = asyncio.run(launch_with_media(*brief))

    assert first == second == "https://media.example.org/launches/1"
    assert len(launch_handoff_server.requests) == 2
    assert len(launch_handoff_server.launches) == 1
    assert launch_handoff_server.requests[0][-1]["page_url"] is None


def test_launch_handoff_transport_error_keeps_team_key_private(launch_handoff_server, caplog):
    from mcp.server.mcpserver.exceptions import ToolError

    from brindle.mcp_server import launch_with_media

    key = "team-key-for-test"
    release_link.connect(key, "https://media.example.org")
    launch_handoff_server.error = OSError(f"Connection failed with Bearer {key}")

    with pytest.raises(ToolError) as error:
        asyncio.run(launch_with_media("Faster search", "2026-12-18", "New index"))

    assert key not in str(error.value)
    assert key not in caplog.text
    assert len(launch_handoff_server.requests) == 1


def test_release_link_excludes_private_repos(release_link_sources, release_link_server):
    release_link.connect("team-key-for-test", "", clock=_Clock())
    release_link.set_repos(["team/private"])
    release_link.tick()
    assert release_link_sources.requests == [("private", [])]
    assert not release_link_server.requests


def test_release_link_skips_releases_published_before_connection(release_link_sources, release_link_server):
    [release] = release_link_sources.releases
    release_link_sources.releases += [
        {**release, "tag_name": "old", "published_at": "2026-12-15T23:59:59Z"},
        {**release, "tag_name": "at-cutoff", "published_at": "2026-12-16T00:00:00Z"},
    ]
    release_link.set_repos(["team/public"])
    release_link.connect("original-team-key", "", clock=_Clock())
    tomorrow = SimpleNamespace(now=lambda: datetime(2026, 12, 17, tzinfo=timezone.utc))
    release_link.connect("replacement-team-key", "", clock=tomorrow)
    release_link.tick()
    assert [(auth, payload["tag"]) for _, _, _, auth, payload in release_link_server.requests] == [
        ("Bearer replacement-team-key", "v2.15"), ("Bearer replacement-team-key", "at-cutoff"),
    ]
    # Another server starts over: nothing from before it was connected.
    release_link_server.requests.clear()
    release_link.connect("other-team-key", "https://other.example.org", clock=tomorrow)
    release_link_sources.releases[:] = [
        {**release, "tag_name": "between", "published_at": "2026-12-16T12:00:00Z"},
        {**release, "tag_name": "new", "published_at": "2026-12-17T10:00:00Z"},
    ]
    release_link.tick()
    assert [(host, payload["tag"]) for host, *_, payload in release_link_server.requests] == [("other.example.org", "new")]


def test_release_link_is_unavailable_without_an_os_keychain(brindle_home, monkeypatch):
    monkeypatch.setattr(release_link.keystore, "backend_name", lambda: "file")
    assert not release_link.status()["available"]
    with pytest.raises(ServiceError):
        release_link.connect("team-key-for-test", "")
    assert not release_link.status()["connected"]


def test_release_link_failure_is_sanitized_and_dismissed_once(release_link_sources, release_link_server, caplog):
    key = "team-key-server-echo"
    release_link.set_repos(["team/public"])
    release_link.connect(key, "", clock=_Clock())
    release_link_server.response = OSError(f"Server echoed {key}")
    release_link.tick()

    status = release_link.status()
    assert status["failure"]
    assert key not in json.dumps(status)
    assert key not in caplog.text
    assert release_link.dismiss_failure(status["failure"])["failure"] is None
    release_link.tick()
    assert release_link.status()["failure"] is None
    assert len(release_link_server.requests) == 1


def test_release_link_keychain_read_failure_is_visible_in_settings(release_link_sources, release_link_server, caplog):
    key = "team-key-vault-echo"
    release_link.set_repos(["team/public"])
    release_link.connect(key, "", clock=_Clock())
    release_link_sources.vault.error = OSError(f"Vault error: {key}")
    release_link.tick()
    status = release_link.status()
    assert status["keychainFailed"] and status["failure"] and status["failureKind"] == "keychain"
    assert key not in json.dumps(status)
    assert key not in caplog.text
    assert not release_link_server.requests
    release_link.dismiss_failure(status["failure"])
    release_link.tick()
    assert release_link.status()["failure"] is None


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
    pytest.param(
        b"""<rss version="2.0"><channel><item><guid>entry-1</guid>
    <title>Launch</title><description>&lt;p&gt;Improved search&lt;/p&gt;</description>
    <link>https://example.com/launch</link><author>Team</author>
    <pubDate>Tue, 15 Dec 2026 10:00:00 GMT</pubDate></item></channel></rss>""",
        marks=pytest.mark.variant("RSS must parse RFC 822 dates and exclude an entry exactly at the since boundary."),
    ),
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


def test_a_typed_address_becomes_what_it_answers_with(store, monkeypatch):
    feed = b"""<rss version="2.0"><channel><item><guid>ep-1</guid><title>Episode one</title>
    <description>Beans.</description><link>https://acme.example/1</link></item></channel></rss>"""
    answers = {"https://acme.example/podcast?format=rss": feed, "https://acme.example/news": b"<title>News</title><p>Hi</p>"}
    monkeypatch.setattr(entry, "get_source", lambda url, **_: (200, answers[url]))
    typed = {"accounts": [{"platform": "x", "handle": "acme"}], "voice": "Plain", "approve": True,
             "sources": [{"kind": "site", "name": name} for name in
                         ("acme.example/podcast?format=rss", "acme.example/news", "https://github.com/acme/coldframe")]}

    def saved():
        return [(s["kind"], s["name"]) for s in onboarding.save_setup(store, typed, _Clock())["sources"]]

    saved()
    store.conn.execute("UPDATE media_sources SET paused = 1 WHERE kind = 'github'")
    collect(store, entry._connectors(store), _Clock())

    # after the read, and after typing the same addresses again
    assert sorted(saved()) == [("feed", "acme.example/podcast?format=rss"), ("github", "acme/coldframe"),
                               ("site", "acme.example/news")]
    titles = [r[0] for r in store.conn.execute("SELECT title FROM media_source_items ORDER BY title")]
    assert titles == ["Episode one", "News"]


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
