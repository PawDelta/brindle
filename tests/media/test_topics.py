import asyncio
import json
from contextlib import ExitStack, closing
from dataclasses import replace
from datetime import timedelta
from functools import partial
from io import BytesIO
from urllib.parse import parse_qs, urlsplit

import pytest
from typer.testing import CliRunner

from brindle import bus, model_access
from brindle.db import DB
from brindle.media import agent, batch, cli, entry, queue, settings, sources
from brindle.media.drafts import list_drafts
from brindle.media.learner import PostFormat, PostingChoices
from brindle.media.sources import transport
from brindle.media.sources.github import GitHubConnector
from brindle.media.sources.rss import RSSConnector
from brindle.media.sources.website import WebsiteConnector
from brindle.media.store import MediaStore
from brindle.media.topics.ranking import CompanyContext, TopicOption, rank_topics, save_shortlist
from brindle.media.topics.sources import (
    LOCAL_TEAM_ID, BlueskyTopics, GDELTTopics, HackerNewsTopics, TopicKind, XTrendsTopics, discover_topics,
)
from brindle.media.topics.suggestions import read_topics, record_decision
from brindle.media.types import DraftState, Platform, Receipt
from brindle.service.dto import MediaTopicDecisionDTO
from brindle.service.errors import ServiceError

from .media_fixtures import Clock, Writer, add_account, add_delivery, media_store
from .test_learner import collect_24h, collect_snapshot


class MovingClock(Clock):
    elapsed = timedelta()

    def now(self):
        return super().now() + self.elapsed


def test_official_feed_topics_rank_by_company_fit(media_store):
    clock = Clock()
    api = "https://hacker-news.firebaseio.com/v0"
    stories = {
        f"{api}/topstories.json": [1, 2],
        f"{api}/item/1.json": {"id": 1, "type": "story", "title": "Holiday recipes", "time": int(clock.now().timestamp())},
        f"{api}/item/2.json": {"id": 2, "type": "story", "title": "SQLite backup patterns", "time": int(clock.now().timestamp())},
    }

    def http_get(url):
        return (200, json.dumps(stories[url]).encode()) if url in stories else (404, b"")

    topics = discover_topics(media_store, LOCAL_TEAM_ID, sources=[HackerNewsTopics()],
                             http_get=http_get, clock=clock)
    assert {topic.signals[0].external_id for topic in topics} == {"1", "2"}
    choices = PostingChoices(topics[0].kind, Platform.X, 1, 9, PostFormat.TEXT, 100, 0, 0, None)
    options = [TopicOption(topic, replace(choices, topic_kind=topic.kind)) for topic in topics]
    ranked = rank_topics(media_store, LOCAL_TEAM_ID, options, company=CompanyContext(industry_terms=("sqlite", "backup")),
                         clock=clock)
    assert ranked[0].option.topic.signals[0].external_id == "2"


def test_gdelt_corroborates_hacker_news_by_canonical_url(media_store):
    clock = MovingClock()
    url = "https://example.test/sqlite"
    observed = clock.now() - timedelta(days=1)
    payload = {"articles": [{"title": "SQLite restores", "url": url + "?utm_source=feed",
                             "seendate": observed.strftime("%Y%m%dT%H%M%SZ"), "socialimage": "ignored"}]}

    def get(request):
        parsed = urlsplit(request)
        if parsed.hostname == "api.gdeltproject.org" and parse_qs(parsed.query).get("mode") == ["artlist"]:
            return 200, json.dumps(payload).encode()
        if parsed.path == "/v0/topstories.json":
            return 200, b"[3]"
        if parsed.path == "/v0/item/3.json":
            return 200, json.dumps({"type": "story", "title": "SQLite recovery", "url": url,
                                    "time": int(clock.now().timestamp())}).encode()
        return 404, b""

    [topic] = discover_topics(media_store, LOCAL_TEAM_ID, sources=[HackerNewsTopics(), GDELTTopics()],
                              http_get=get, clock=clock)
    assert {signal.source: signal.url for signal in topic.signals} == {"gdelt": url, "hacker_news": url}
    choice = PostingChoices(topic.kind, Platform.X, 1, 9, PostFormat.TEXT, 100, 0, 0, None)
    [ranked] = rank_topics(media_store, LOCAL_TEAM_ID, [TopicOption(topic, choice)],
                           company=CompanyContext(industry_terms=("sqlite",)), clock=clock)
    assert ranked.reason.count("https://www.gdeltproject.org/") == 1
    clock.elapsed += timedelta(days=1)
    [remaining] = discover_topics(media_store, LOCAL_TEAM_ID, sources=[], http_get=get, clock=clock)
    assert remaining.id == topic.id
    assert remaining.title == "SQLite recovery"
    assert "restores" not in remaining.tags


def test_bluesky_reuses_active_labels_during_outage_then_purges_them(media_store):
    clock = MovingClock()
    payload = {"topics": [{"topic": "sqlite", "displayName": "SQLite backups", "link": "/search?q=SQLite+backups",
                           "description": "unlicensed context", "did": "did:plc:private"}], "suggested": []}
    url = "https://public.api.bsky.app/xrpc/app.bsky.unspecced.getTrendingTopics?limit=10"
    online = True

    def get(request):
        return (200, json.dumps(payload).encode()) if online and request == url else (503, b"")

    def discover():
        return discover_topics(media_store, LOCAL_TEAM_ID, sources=[BlueskyTopics()], http_get=get, clock=clock)

    [topic] = discover()
    [signal] = topic.signals
    assert (signal.source, signal.title, signal.url) == ("bluesky", "SQLite backups", "https://bsky.app/search?q=SQLite+backups")
    choices = PostingChoices(topic.kind, Platform.X, 1, 9, PostFormat.TEXT, 100, 0, 0, None)
    [suggestion] = rank_topics(media_store, LOCAL_TEAM_ID, [TopicOption(topic, choices)],
                               company=CompanyContext(industry_terms=("sqlite",)), clock=clock)
    save_shortlist(media_store, LOCAL_TEAM_ID, "first", [suggestion])
    add_delivery(media_store, Platform.X, "sent-post", clock.now().isoformat())
    media_store.conn.execute("UPDATE media_drafts SET topic_suggestion_id = ? WHERE id = 'sent-post'", (suggestion.id,))
    media_store.conn.execute("INSERT INTO media_learning_choices VALUES ('sent-post', ?, ?, '{}')",
                             (LOCAL_TEAM_ID, suggestion.id))
    online = False
    clock.elapsed += timedelta(hours=1)
    assert discover() == [topic]
    clock.elapsed += timedelta(days=1)
    assert discover() == []
    # Expiry drops the text and link but keeps the history behind a sent post.
    assert tuple(media_store.conn.execute("SELECT title, url FROM media_topic_signals").fetchone()) == ("", None)
    assert media_store.conn.execute("SELECT title FROM media_topics").fetchone()[0] == ""
    assert media_store.conn.execute("SELECT COUNT(*) FROM media_topic_suggestions").fetchone()[0] == 1
    assert tuple(media_store.conn.execute("SELECT delivery_id, suggestion_id FROM media_learning_choices").fetchone()) == ("sent-post", suggestion.id)
    assert media_store.conn.execute("SELECT topic_suggestion_id FROM media_drafts WHERE id = 'sent-post'").fetchone()[0] == suggestion.id


def test_local_pass_discovers_wikipedia_articles(media_store, monkeypatch):
    clock = Clock()
    add_account(media_store, Platform.X)
    monkeypatch.delenv("BRINDLE_MEDIA_X_BEARER_TOKEN", raising=False)
    articles = [
        {"article": page, "views": views} for page, views in (
            ("Main_Page", 2000000), ("Special:Search", 1000000), ("-", 800000),
            ("Category:Databases", 700000), ("User_talk:Editor", 600000),
            ("Artificial_spike", 500000), ("SQLite", 100000), ("Star_Trek:_First_Contact", 90000),
        )
    ]
    root = "/api/rest_v1/metrics/pageviews/top/en.wikipedia"
    requests = []

    def get(url, **kwargs):
        parsed = urlsplit(url)
        if parsed.netloc != "wikimedia.org":
            return 404, b""
        requests.append(parsed.path)
        if parsed.path == f"{root}/all-access/2026/12/14":
            return 200, json.dumps({"items": [{"articles": articles}]}).encode()
        if parsed.path == f"{root}/desktop/2026/12/14":
            return 200, json.dumps({"items": [{"articles": [
                {"article": "Artificial_spike", "views": 499900}, {"article": "SQLite", "views": 40000},
            ]}]}).encode()
        return 404, b""

    for _ in range(2):
        agent.run_once(media_store, clock=clock, connectors=[], writer=Writer(), topic_get=get)

    rows = media_store.conn.execute("SELECT source, title, url FROM media_topic_signals").fetchall()
    assert {tuple(row) for row in rows} == {
        ("wikipedia", "SQLite", "https://en.wikipedia.org/wiki/SQLite"),
        ("wikipedia", "Star Trek: First Contact", "https://en.wikipedia.org/wiki/Star_Trek%3A_First_Contact"),
    }
    assert requests == [f"{root}/all-access/2026/12/14", f"{root}/desktop/2026/12/14"]


def test_wikimedia_transport_honors_throttle_window(monkeypatch):
    now = 100
    requests = []

    class ThrottledResponse(BytesIO):
        status = 429

        def getheader(self, name):
            return {"Retry-After": "120"}.get(name)

    class FakeConnection:
        def __init__(self, host, port, **kwargs):
            pass

        def request(self, method, path, *, headers):
            requests.append(headers["User-Agent"])

        def getresponse(self):
            return ThrottledResponse(b"")

        def close(self):
            pass

    monkeypatch.setattr(transport.http.client, "HTTPSConnection", FakeConnection)
    monkeypatch.setattr(transport, "time", lambda: now)
    monkeypatch.setattr(transport, "_wikimedia_allowed_at", 0)
    url = "https://wikimedia.org/api/rest_v1/metrics/pageviews/top/en.wikipedia/all-access/2026/12/14"
    assert transport.get_source(url)[0] == 429
    now += 119
    assert transport.get_source(url)[0] == 429
    [agent_header] = requests
    assert "https://github.com/PawDelta/brindle" in agent_header
    now += 1
    assert transport.get_source(url)[0] == 429
    assert len(requests) == 2


@pytest.mark.variant(
    "A positive spending cap must not trigger a Trends request before a bearer credential is configured."
)
def test_x_trends_skip_without_token(media_store, monkeypatch):
    monkeypatch.delenv("BRINDLE_MEDIA_X_BEARER_TOKEN", raising=False)
    media_store.write_setting("x_trends_monthly_cap_cents", "1")
    calls = []

    def get(url, **kwargs):
        calls.append(url)
        return 200, b'{"data": [{"trend_name": "SQLite"}]}'

    source = XTrendsTopics(media_store)
    assert source.fetch(http_get=get, now=Clock().now()) == []
    assert not calls
    monkeypatch.setenv("BRINDLE_MEDIA_X_BEARER_TOKEN", "fake-token")
    [signal] = source.fetch(http_get=get, now=Clock().now())
    assert signal.title == "SQLite"


def test_x_trends_cap_counts_failed_calls_across_store_instances(media_store, monkeypatch, caplog):
    monkeypatch.setenv("BRINDLE_MEDIA_X_BEARER_TOKEN", "fake-token")
    media_store.write_setting("x_trends_monthly_cap_cents", "1")
    calls = []
    clock = MovingClock()

    def unavailable(url, **kwargs):
        calls.append(url)
        return 503, b""

    assert discover_topics(media_store, LOCAL_TEAM_ID, sources=[XTrendsTopics(media_store)],
                           http_get=unavailable, clock=clock) == []
    with closing(MediaStore(media_store.path)) as reopened:
        source = XTrendsTopics(reopened)
        assert source.fetch(http_get=unavailable, now=clock.now()) == []
        assert len(calls) == 1
        assert any("spending cap" in record.message for record in caplog.records)
        clock.elapsed += timedelta(days=31)
        assert discover_topics(reopened, LOCAL_TEAM_ID, sources=[source], http_get=unavailable, clock=clock) == []
        assert len(calls) == 2


def test_x_discovery_only_reads_trend_names(media_store, monkeypatch):
    monkeypatch.setenv("BRINDLE_MEDIA_X_BEARER_TOKEN", "fake-developer-token")
    requests = []

    class Response(BytesIO):
        status = 200

    class FakeConnection:
        def __init__(self, host, port, **kwargs):
            self.host = host

        def request(self, method, target, *, headers):
            requests.append((self.host, method, target))
            if self.host == "api.x.com":
                assert headers["Authorization"] == "Bearer fake-developer-token"

        def getresponse(self):
            if self.host == "api.x.com":
                return Response(b'{"data": [{"trend_name": "#SQLite", "tweet_count": 200, "url": "https://x.com/private"}]}')
            response = Response(b"")
            response.status = 404
            return response

        def close(self):
            pass

    monkeypatch.setattr(transport.http.client, "HTTPSConnection", FakeConnection)
    add_account(media_store, Platform.X)
    agent.run_once(media_store, clock=Clock(), connectors=[], writer=Writer(), topic_get=partial(entry._get, media_store))
    assert [(method, target) for host, method, target in requests if host == "api.x.com"] == [
        ("GET", "/2/trends/by/woeid/1?max_trends=10&trend.fields=trend_name"),
    ]
    [signal] = media_store.conn.execute("SELECT source, title, url FROM media_topic_signals").fetchall()
    assert tuple(signal) == ("x_trends", "#SQLite", None)


@pytest.mark.parametrize("kind", [
    pytest.param("github", marks=pytest.mark.variant(
        "A public GitHub release must seed an evergreen topic whose signal is removed when its connector is paused.")),
    pytest.param("rss", marks=pytest.mark.variant("an undated RSS entry uses its fetch date")),
    pytest.param("website", marks=pytest.mark.variant("approved HTML page snapshots can seed a topic")),
])
def test_company_connectors_seed_evergreen_topics_with_approved_metadata(brindle_home, kind):
    clock = Clock()
    url = "https://company.test/guide"
    release = {"tag_name": "v1", "name": "SQLite backups", "body": "A private detail for this test",
               "draft": False, "published_at": clock.now().isoformat(), "html_url": url}
    feed = b"<rss><channel><item><guid>guide</guid><title>SQLite backups</title><description>Article body</description></item></channel></rss>"
    page = b"<html><head><title>SQLite backups</title></head><body>Page body</body></html>"
    github = "https://api.github.com/repos/team/project"

    def get(request, **kwargs):
        if kind in ("rss", "website") and request == url:
            return 200, feed if kind == "rss" else page
        path = request.split("?", 1)[0]
        data = {github: {"private": False, "default_branch": "main"}, f"{github}/releases": [release],
                f"{github}/pulls": []}
        return (200, json.dumps(data[path]).encode()) if path in data else (404, b"")

    connector = {"github": GitHubConnector("company", "team/project", get), "rss": RSSConnector("company", url, get),
                 "website": WebsiteConnector("company", url, get)}[kind]
    with closing(MediaStore()) as store:
        settings.set_enabled(store, True)
        store.conn.execute("INSERT INTO media_sources (id, kind, name, created_at) VALUES ('company', ?, 'Company', ?)",
                           (kind, clock.now().isoformat()))
        sources.collect(store, [connector], clock)
        [topic] = discover_topics(store, LOCAL_TEAM_ID, sources=[], http_get=get, clock=clock)
        assert (topic.title, topic.kind, topic.signals[0].source) == ("SQLite backups", TopicKind.EVERGREEN, kind)
        store.conn.execute("UPDATE media_sources SET paused = 1 WHERE id = 'company'")
        assert discover_topics(store, LOCAL_TEAM_ID, sources=[], http_get=get, clock=clock) == []


def test_local_pass_ranks_topic_and_can_draft_it_after_acceptance(media_store, monkeypatch):
    from brindle.daemon.routes_media_insights import post_topic_draft

    clock = MovingClock()
    account = add_account(media_store, Platform.X)
    feed = b"""<rss><channel><item><guid>guide</guid><title>SQLite backups</title>
        <description>Backups now run automatically.</description></item></channel></rss>"""
    media_store.conn.execute("INSERT INTO media_sources (id, kind, name, created_at) VALUES ('feed', 'rss', 'Feed', ?)",
                             (clock.now().isoformat(),))
    connector = RSSConnector("feed", "https://company.test/feed", lambda _: (200, feed))

    def get(url):
        values = {"/v0/topstories.json": [3], "/v0/item/3.json": {"type": "story", "title": "SQLite BACKUPS!",
                                                                 "time": int(clock.now().timestamp())}}
        path = urlsplit(url).path
        return (200, json.dumps(values[path]).encode()) if path in values else (503, b"")

    agent.run_once(media_store, clock=clock, connectors=[connector], writer=Writer(), topic_get=get)
    [suggestion] = media_store.conn.execute("SELECT id FROM media_topic_suggestions")
    [topic] = media_store.conn.execute("SELECT id FROM media_topics")
    assert media_store.conn.execute("SELECT COUNT(*) FROM media_topic_signals WHERE topic_id = ?", (topic["id"],)).fetchone()[0] == 2
    assert len(list_drafts(media_store)) == 1
    decision = MediaTopicDecisionDTO(id=suggestion["id"], decision="accepted")
    with pytest.raises(ServiceError) as hidden:
        record_decision(media_store, LOCAL_TEAM_ID, decision, clock=clock)
    assert hidden.value.http_status == 404
    [shown] = read_topics(media_store, LOCAL_TEAM_ID, clock=clock).suggestions
    assert shown.id == suggestion["id"]
    first_shown = clock.now()
    clock.elapsed += timedelta(minutes=1)
    read_topics(media_store, LOCAL_TEAM_ID, clock=clock)
    assert record_decision(media_store, LOCAL_TEAM_ID, decision, clock=clock) == decision
    first_decision = clock.now()
    clock.elapsed += timedelta(minutes=1)
    assert record_decision(media_store, LOCAL_TEAM_ID, decision, clock=clock) == decision
    agent.run_once(media_store, clock=clock, connectors=[connector], writer=Writer(), topic_get=get)
    assert [(s.id, s.decision) for s in read_topics(media_store, LOCAL_TEAM_ID, clock=clock).suggestions] == [
        (shown.id, "accepted")]
    with pytest.raises(ServiceError) as conflict:
        record_decision(media_store, LOCAL_TEAM_ID,
                        MediaTopicDecisionDTO(id=shown.id, decision="dismissed"), clock=clock)
    assert conflict.value.http_status == 409
    assert tuple(media_store.conn.execute("SELECT shown_at, decided_at FROM media_topic_suggestions").fetchone()) == (
        first_shown.isoformat(), first_decision.isoformat(),
    )

    prompts = []

    def ask(_binary, _model, prompt, _cwd, _env, **_kwargs):
        prompts.append(prompt)
        return "Backups now run automatically."

    monkeypatch.setattr(model_access, "ask", ask)
    monkeypatch.setattr(cli, "SystemClock", lambda: clock)
    with ExitStack() as current_pass:
        current_pass.enter_context(entry._run_lock(media_store))
        busy = CliRunner().invoke(cli.app, ["draft-topic", shown.id])
        assert busy.exit_code == 1 and isinstance(busy.exception, SystemExit)
        assert busy.stderr.strip()
        queued = post_topic_draft(media_store, clock, {"id": shown.id}, {})
        assert queued.status_code == 202
        assert json.loads(queued.body)["status"] == "queued"
        assert len(list_drafts(media_store)) == 1

        async def write_reply(message):
            if message["type"] == "http.response.body":
                assert len(list_drafts(media_store)) == 1
                current_pass.close()

        asyncio.run(queued({"type": "http"}, None, write_reply))
    assert len(list_drafts(media_store)) == 2

    with ExitStack() as current_pass:
        current_pass.enter_context(entry._run_lock(media_store))
        queued = post_topic_draft(media_store, clock, {"id": shown.id}, {})

        async def pause_account_before_dispatch(message):
            if message["type"] == "http.response.body":
                media_store.conn.execute("UPDATE media_accounts SET paused = 1 WHERE id = ?", (account.id,))
                current_pass.close()

        asyncio.run(queued({"type": "http"}, None, pause_account_before_dispatch))
    db = DB()
    with closing(db.conn):
        success, failed = bus.tail(db, kinds=("media.topic_draft_finished",))
    assert success["payload"] == {"suggestionId": shown.id, "error": None}
    assert failed["payload"]["suggestionId"] == shown.id and failed["payload"]["error"]
    media_store.conn.execute("UPDATE media_accounts SET paused = 0 WHERE id = ?", (account.id,))

    result = CliRunner().invoke(cli.app, ["draft-topic", suggestion["id"]])
    assert result.exit_code == 0, result.exception
    [draft] = [draft for draft in list_drafts(media_store) if draft.id == result.stdout.strip()]
    assert draft.state is DraftState.AWAITING_APPROVAL and draft.account_id == account.id and draft.source_item_ids
    assert draft.batch_id
    assert draft.id == entry.draft_topic(media_store, suggestion["id"], clock).id
    [prompt] = prompts
    assert "SQLite BACKUPS!" not in prompt
    assert media_store.conn.execute("SELECT COUNT(*) FROM media_deliveries").fetchone()[0] == 0

    # A later accepted suggestion for the same topic must not take credit for this draft.
    media_store.conn.execute(
        """INSERT INTO media_topic_suggestions
               (team_id, id, topic_id, batch_id, position, choices_json, relevance, score, reason, suggested_at,
                shown_at, decision, decided_at)
           SELECT team_id, 'later-suggestion', topic_id, 'later-batch', position, choices_json, relevance, score,
                  reason, suggested_at, shown_at, decision, ? FROM media_topic_suggestions WHERE team_id = ? AND id = ?""",
        (clock.now().isoformat(), LOCAL_TEAM_ID, shown.id),
    )
    media_store.write_setting("dry_run", "0")
    media_store.conn.execute("UPDATE media_accounts SET dry_run = 0 WHERE id = ?", (account.id,))
    sent_at = clock.now()
    for days in [3, 2, 1]:
        collect_24h(media_store, f"baseline-{days}", sent_at - timedelta(days=days), 100, account_id=account.id)

    class LiveAdapter:
        def send(self, account, draft, clock):
            return Receipt(account.platform, draft.id, draft.revision, False, "posted-topic", sent_at=clock.now())

    batch.approve(media_store, draft.id, draft.revision, clock, batch_id=draft.batch_id)
    queue.schedule(media_store, draft.id, clock)
    [receipt] = queue.send_due(media_store, clock, {account.id: LiveAdapter()})
    assert receipt.remote_id
    collect_snapshot(media_store, account.id, receipt.remote_id, sent_at, 200)
    row = media_store.conn.execute(
        """SELECT c.suggestion_id, c.choices_json, r.visibility_ratio
           FROM media_learning_choices c JOIN media_deliveries d ON d.id = c.delivery_id
           JOIN media_learning_rewards r ON r.delivery_id = c.delivery_id
           WHERE d.draft_id = ? AND c.team_id = ?""", (draft.id, LOCAL_TEAM_ID),
    ).fetchone()
    assert row["suggestion_id"] == shown.id
    assert row["visibility_ratio"] == 2
    assert json.loads(row["choices_json"])["length"] == len(draft.text)
