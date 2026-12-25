"""A website or docs URL: the page and the pages it links to under the same
path, read as text. Redirects off the site and private-network addresses are
refused; page size is capped."""

from __future__ import annotations

from collections import deque
from datetime import datetime
from html.parser import HTMLParser
from ipaddress import ip_address
from typing import ClassVar
from urllib.parse import unquote, urljoin, urlsplit, urlunsplit

from brindle.media.sources import HttpGet, SourceError, read_body
from brindle.media.types import SourceItem, Visibility


def public_web_url(url: str) -> str:
    """Check the URL before giving it to the transport for public-peer validation."""
    if any(char.isspace() or ord(char) < 32 or char == "\\" for char in url):
        raise ValueError("Invalid web URL")
    parsed = urlsplit(url)
    host = (parsed.hostname or "").rstrip(".")
    if parsed.scheme not in {"https", "http"} or not host or parsed.username is not None:
        raise ValueError("Invalid web URL")
    if (host.endswith((".localhost", ".local", ".internal", ".lan", ".home.arpa"))
            or "%" in host):
        raise ValueError("Local web address")
    try:
        address = ip_address(host)
    except ValueError:
        # Reject local aliases and alternate numeric IP spellings.
        if "." not in host or host.rsplit(".", 1)[-1].isdigit():
            raise ValueError("Local web address") from None
    else:
        if not address.is_global or address.is_multicast:
            raise ValueError("Local web address")
    port = parsed.port
    if port not in (None, 443 if parsed.scheme == "https" else 80):
        host = f"[{host}]:{port}" if ":" in host else f"{host}:{port}"
    elif ":" in host:
        host = f"[{host}]"
    return urlunsplit((parsed.scheme, host, parsed.path or "/", parsed.query, ""))


class _Page(HTMLParser):
    _SKIP = {"script", "style", "template", "noscript", "pre", "code", "head"}

    def __init__(self, html: str) -> None:
        super().__init__()
        self.title = []
        self.text = []
        self.links = []
        self._hidden = []
        self._in_title = False
        self.feed(html)
        self.close()

    def handle_starttag(self, tag, attrs):
        tag = tag.rsplit(":", 1)[-1]
        if tag == "title":
            self._in_title = True
        elif tag in self._SKIP:
            self._hidden.append(tag)
        elif not self._hidden and tag == "a":
            href = dict(attrs).get("href")
            if href:
                self.links.append(href)

    def handle_endtag(self, tag):
        tag = tag.rsplit(":", 1)[-1]
        if tag == "title":
            self._in_title = False
        elif self._hidden and self._hidden[-1] == tag:
            self._hidden.pop()

    def handle_data(self, data):
        if self._in_title:
            self.title.append(data)
        elif not self._hidden:
            self.text.append(data)


def plain_html(html: str) -> str:
    return " ".join(" ".join(_Page(html).text).split())


def _scope_path(url: str) -> str:
    path = unquote(urlsplit(url).path)
    if any(char in path for char in ("\\", "%", "?", "#")) or {"..", "."}.intersection(path.split("/")):
        raise ValueError("Ambiguous web path")
    return path.rstrip("/")


def website_url(url: str) -> tuple[str, str]:
    """Return the website's canonical fetch URL and its validated crawl scope."""
    url = public_web_url(url)
    return url, _scope_path(url)


class WebsiteConnector:
    kind: ClassVar[str] = "website"

    def __init__(self, source_id: str, url: str, http_get: HttpGet,
                 visibility: Visibility = Visibility.PUBLIC, max_pages: int = 50) -> None:
        self.source_id = source_id
        self.url = url
        self.http_get = http_get
        self.visibility = visibility
        self.max_pages = max_pages

    def fetch(self, since: datetime | None) -> list[SourceItem]:
        """Read page snapshots. Collection compares them to the stored text.

        Pages have no reliable publication time, so `since` does not apply. An
        address that answers with a feed is read as one, and ``kind`` says so
        for collection to remember.
        """
        from brindle.media.sources.rss import RSSConnector, is_feed      # rss imports this module
        try:
            start, scope = website_url(self.url)
        except ValueError:
            raise SourceError("The website needs a valid public URL.") from None
        parsed_start = urlsplit(start)
        origin = parsed_start.scheme, parsed_start.netloc
        pending = deque([start])
        seen = {start}
        items = []
        while pending and len(items) < self.max_pages:
            url = pending.popleft()
            body = read_body(self.http_get, url, limit=2_000_000 if url == start else 1_000_000)
            if url == start:
                if is_feed(body):        # a feed's allowance is larger than a page's
                    self.kind = RSSConnector.kind
                    return RSSConnector(self.source_id, start, self.http_get, self.visibility).parse(start, body, since)
                if len(body) > 1_000_000:
                    raise SourceError("The source response is too large.")
            page = _Page(body.decode("utf-8", errors="replace"))
            items.append(SourceItem(
                source_id=self.source_id, external_id=url, title=" ".join(" ".join(page.title).split()),
                text=" ".join(" ".join(page.text).split()), link=url, published_at=None,
                kind="page", visibility=self.visibility,
            ))
            for href in page.links:
                if len(seen) >= self.max_pages:
                    break
                try:
                    link, path = website_url(urljoin(url, href))
                except ValueError:
                    continue
                parsed = urlsplit(link)
                if (link not in seen and (parsed.scheme, parsed.netloc) == origin
                        and (path == scope or path.startswith(scope + "/"))):
                    seen.add(link)
                    pending.append(link)
        return items
