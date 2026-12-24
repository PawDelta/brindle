"""Read topic signals through injected, read-only Media transports."""

import hashlib
import json
import logging
import os
import re
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from enum import StrEnum
from typing import Protocol
from urllib.parse import parse_qsl, quote, urlencode, urljoin, urlsplit, urlunsplit

from brindle.media import drafts, rules
from brindle.media.clock import Clock
from brindle.media.sources import HttpGet, SourceError, iso_time, read_body, utc
from brindle.media.sources.website import public_web_url
from brindle.media.store import MediaStore
from brindle.media.types import Visibility

LOCAL_TEAM_ID = "local"  # One company per current Media store.
GDELT_CREDIT = "The GDELT Project (https://www.gdeltproject.org/)"
_HN = "https://hacker-news.firebaseio.com/v0"
_GDELT = "https://api.gdeltproject.org/api/v2/doc/doc"
_BLUESKY = "https://public.api.bsky.app/xrpc/app.bsky.unspecced.getTrendingTopics?limit=10"
_WIKIMEDIA_TOP = "https://wikimedia.org/api/rest_v1/metrics/pageviews/top/en.wikipedia"
_WIKIPEDIA_NAMESPACES = frozenset({
    "special", "media", "talk", "user", "wikipedia", "wp", "wt", "project", "file", "image",
    "mediawiki", "template", "help", "category", "portal", "draft", "timedtext", "module", "gadget",
    "gadget definition", "topic", "book", "education program",
})
_X_TRENDS = "https://api.x.com/2/trends/by/woeid"
_COMPANY_LIFETIME = timedelta(days=30)
_TREND_LIFETIME = timedelta(days=2)
_LABEL_LIFETIME = timedelta(hours=6)
log = logging.getLogger(__name__)


class TopicKind(StrEnum):
    TRENDING = "trending"
    EVERGREEN = "evergreen"


@dataclass(frozen=True)
class TopicSignal:
    source: str
    external_id: str
    title: str
    url: str | None = None
    published_at: datetime | None = None
    source_item_id: str | None = None
    expires_at: datetime | None = None


@dataclass(frozen=True)
class Topic:
    id: str
    title: str
    kind: TopicKind
    tags: tuple[str, ...]
    signals: tuple[TopicSignal, ...]
    first_seen_at: datetime
    last_seen_at: datetime
    expires_at: datetime | None = None


class TopicHttpGet(Protocol):
    def __call__(self, url: str, *, x_bearer_token: str | None = None) -> tuple[int, bytes]: ...


class TopicSource(Protocol):
    def fetch(self, *, http_get: TopicHttpGet, now: datetime) -> list[TopicSignal]:
        """Fetch signals with the source's terms and retention limits applied."""
        ...


class HackerNewsTopics:
    def fetch(self, *, http_get: HttpGet, now: datetime) -> list[TopicSignal]:
        """Read top stories from the official read-only Hacker News API."""
        ids = _read_json(http_get, f"{_HN}/topstories.json")
        if not isinstance(ids, list):
            raise SourceError("Invalid Hacker News story list.")
        signals = []
        for item_id in ids[:10]:
            if type(item_id) is not int or item_id <= 0:
                continue
            try:
                item = _read_json(http_get, f"{_HN}/item/{item_id}.json")
            except SourceError:
                continue
            if not isinstance(item, dict) or item.get("type") != "story" or item.get("deleted") or item.get("dead"):
                continue
            title = _label(item.get("title"))
            try:
                published = datetime.fromtimestamp(item["time"], timezone.utc)
            except (KeyError, ValueError, TypeError, OverflowError, OSError):
                continue
            if title and now - _TREND_LIFETIME < published <= now:
                url = _link(item.get("url")) or f"https://news.ycombinator.com/item?id={item_id}"
                signals.append(TopicSignal("hacker_news", str(item_id), title, url, published,
                                           expires_at=published + _TREND_LIFETIME))
        return signals


class GDELTTopics:
    def __init__(self, query: str = '(technology OR business OR science)') -> None:
        self.query = query

    def fetch(self, *, http_get: HttpGet, now: datetime) -> list[TopicSignal]:
        params = urlencode({"query": self.query, "mode": "artlist", "format": "json", "maxrecords": 25,
                            "timespan": "2d", "sort": "datedesc"})
        signals = []
        for article in _objects(_read_json(http_get, f"{_GDELT}?{params}"), "articles", 25):
            title = _label(article.get("title"))
            url = _link(article.get("url"))
            try:
                published = datetime.strptime(article["seendate"], "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
            except (KeyError, ValueError, TypeError):
                continue
            if title and url and now - _TREND_LIFETIME < published <= now:
                signals.append(TopicSignal("gdelt", _digest(_url_key(url)), title, url, published,
                                           expires_at=published + _TREND_LIFETIME))
        return signals


class BlueskyTopics:
    def fetch(self, *, http_get: HttpGet, now: datetime) -> list[TopicSignal]:
        signals = []
        for item in _objects(_read_json(http_get, _BLUESKY), "topics", 10):
            label = _label(item.get("displayName")) or _label(item.get("topic"))
            link = item.get("link")
            if not label or not isinstance(link, str):
                continue
            try:
                url = _link(urljoin("https://bsky.app", link))
            except ValueError:
                continue
            if url and urlsplit(url).netloc == "bsky.app" and urlsplit(url).path == "/search":
                query_label = next((value for key, value in parse_qsl(urlsplit(url).query) if key == "q"), label)
                query = urlencode({"q": _label(query_label) or label})
                signals.append(TopicSignal("bluesky", _digest(_label_key(label)), label,
                                           urlunsplit(("https", "bsky.app", "/search", query, "")),
                                           expires_at=now + _LABEL_LIFETIME))
        return signals


class WikipediaTopics:
    """Read yesterday's CC0 pageview rankings for English Wikipedia."""

    def fetch(self, *, http_get: HttpGet, now: datetime) -> list[TopicSignal]:
        day = utc(now).replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=1)
        articles = self._top(http_get, "all-access", day)
        if not articles:
            return []
        desktop_views = {item.get("article"): item.get("views") for item in self._top(http_get, "desktop", day)
                         if isinstance(item.get("article"), str) and type(item.get("views")) is int}
        signals = []
        for item in articles:
            page = item.get("article")
            views = item.get("views")
            if not isinstance(page, str) or type(views) is not int or views <= 0:
                continue
            title = page.replace("_", " ").strip()
            namespace = title.partition(":")[0].strip().casefold().removesuffix(" talk")
            if title.casefold() in {"main page", "-"} or (":" in title and namespace in _WIKIPEDIA_NAMESPACES):
                continue
            # Wikimedia flags a lopsided device split as a sign of false traffic.
            if desktop_views.get(page, 0) * 100 >= views * 99:
                continue
            title = _label(title)
            if title:
                url = f"https://en.wikipedia.org/wiki/{quote(page, safe='')}"
                signals.append(TopicSignal("wikipedia", _digest(page), title, url, day,
                                           expires_at=day + _TREND_LIFETIME))
                if len(signals) == 10:
                    break
        return signals

    @staticmethod
    def _top(http_get: HttpGet, access: str, day: datetime) -> list[dict]:
        items = _objects(_read_json(http_get, f"{_WIKIMEDIA_TOP}/{access}/{day:%Y/%m/%d}"), "items", 1)
        return _objects(items[0], "articles", 1000) if items else []


class XTrendsTopics:
    """Opt in with BRINDLE_MEDIA_X_BEARER_TOKEN. WOEID 1 is worldwide.

    The Media setting x_trends_monthly_cap_cents defaults to 1000 ($10 USD)
    per UTC calendar month. Each request reserves one cent.
    """

    def __init__(self, store: MediaStore, woeid: int = 1) -> None:
        self.store = store
        self.woeid = woeid

    def fetch(self, *, http_get: TopicHttpGet, now: datetime) -> list[TopicSignal]:
        token = os.getenv("BRINDLE_MEDIA_X_BEARER_TOKEN", "").strip()
        if not token or not self.store.switched_on() or not self._reserve_call(now):
            return []
        url = f"{_X_TRENDS}/{self.woeid}?max_trends=10&trend.fields=trend_name"
        payload = _read_json(lambda url: http_get(url, x_bearer_token=token), url)
        signals = []
        for item in _objects(payload, "data", 10):
            label = _label(item.get("trend_name"))
            if label:
                signals.append(TopicSignal("x_trends", _digest(_label_key(label)), label,
                                           expires_at=now + _LABEL_LIFETIME))
        return signals

    def _reserve_call(self, now: datetime) -> bool:
        # One call costs one cent. Persist the reservation before the request since
        # a transport failure may occur after X receives and charges for it.
        month_key = f"x_trends_calls_{utc(now):%Y-%m}"
        with self.store.transaction():
            raw_cap = self.store.read_setting("x_trends_monthly_cap_cents")
            try:
                cap = 1000 if raw_cap is None else int(raw_cap)
                calls = int(self.store.read_setting(month_key) or "0")
            except ValueError:
                log.warning("Media skipped X trends because its monthly budget settings are invalid.")
                return False
            if calls < 0 or calls >= cap:
                log.warning("Media skipped X trends because its monthly spending cap was reached.")
                return False
            self.store.write_setting(month_key, str(calls + 1))
        return True


def _read_json(http_get: HttpGet, url: str) -> object:
    try:
        return json.loads(read_body(http_get, url))
    except (ValueError, RecursionError):
        raise SourceError("Invalid topic feed response.") from None


def _objects(payload: object, key: str, limit: int) -> list[dict]:
    items = payload.get(key) if isinstance(payload, dict) else None
    if not isinstance(items, list):
        raise SourceError("Invalid topic feed list.")
    return [item for item in items[:limit] if isinstance(item, dict)]


def _label(value: object) -> str:
    if not isinstance(value, str):
        return ""
    text = rules.redact(value[:1000], rules.ALWAYS_EXCLUDED)
    text = re.sub(r"(?<!\w)@[\w.-]+", "", text)
    return " ".join(text.split())[:240].strip()


def _link(value: object) -> str | None:
    if not isinstance(value, str) or len(value) > 2048:
        return None
    try:
        url = urlsplit(public_web_url(value))
        query = urlencode(sorted(
            (key, val) for key, val in parse_qsl(url.query)
            if not key.casefold().startswith(("utm_", "x-amz-"))
            and not re.search(r"token|secret|pass|auth|sign|key|email|session|user|fbclid|gclid", key, re.I)
        ))
        return urlunsplit((url.scheme, url.netloc, url.path, query, ""))
    except ValueError:
        return None


def _url_key(url: str) -> str:
    parsed = urlsplit(url)
    return urlunsplit(("", parsed.netloc.removeprefix("www."), parsed.path.rstrip("/"), parsed.query, ""))


def _label_key(label: str) -> str:
    return " ".join(re.findall(r"[^\W_]+", unicodedata.normalize("NFKC", label).casefold()))


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()[:32]


def company_evidence(store: MediaStore, now: datetime) -> dict[str, tuple[TopicSignal, drafts.Evidence]]:
    """Read company items through the same quote rules and release events as drafting."""
    events = drafts._events(store)
    evidence = {}
    rows = store.conn.execute(
        drafts._SOURCE_ITEMS + " AND s.kind IN ('github', 'rss', 'website') AND i.fetched_at > ?",
        ((now - _COMPANY_LIFETIME).isoformat(),),
    )
    for row in rows:
        source = drafts._evidence(row, events, now)
        if source.item.visibility is not Visibility.PUBLIC or source.decision.outcome is not rules.Outcome.QUOTE:
            continue
        quote = source.quotable()
        if quote is None:
            continue
        title = _label(quote.title)
        date = quote.published_at or iso_time(row["fetched_at"])
        if title and date and now - _COMPANY_LIFETIME < date <= now:
            signal = TopicSignal(row["connector_kind"], source.id, title, _link(quote.link), date,
                                 source.id, date + _COMPANY_LIFETIME)
            evidence[source.id] = (signal, source)
    return evidence


def discover_topics(store: MediaStore, team_id: str, *, sources: list[TopicSource],
                    http_get: TopicHttpGet, clock: Clock) -> list[Topic]:
    """Combine public signals with cleared company sources and upsert team topics."""
    from brindle.media.topics.storage import refresh_topics

    if not store.switched_on():
        return []
    public_signals = []
    for source in sources:
        if not store.switched_on():
            return []
        try:
            public_signals.extend(source.fetch(http_get=http_get, now=utc(clock.now())))
        except SourceError:
            continue
    if not store.switched_on():
        return []
    return refresh_topics(store, team_id, public_signals, utc(clock.now()))
