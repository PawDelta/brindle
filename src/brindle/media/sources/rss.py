"""RSS 2.0 and Atom feeds, including YouTube channel feeds and podcasts."""

from __future__ import annotations

from datetime import datetime
from email.utils import parsedate_to_datetime
from typing import ClassVar
from urllib.parse import urljoin
from xml.etree import ElementTree as ET

from brindle.media.sources import HttpGet, SourceError, iso_time, published_since, read_body, utc
from brindle.media.sources.website import plain_html, public_web_url
from brindle.media.types import SourceItem, Visibility


_ATOM = "{http://www.w3.org/2005/Atom}"
_CONTENT = "{http://purl.org/rss/1.0/modules/content/}"
_DC = "{http://purl.org/dc/elements/1.1/}"
_ITUNES = "{http://www.itunes.com/dtds/podcast-1.0.dtd}"
_MEDIA = "{http://search.yahoo.com/mrss/}"
_XML_BASE = "{http://www.w3.org/XML/1998/namespace}base"


class _FeedTree(ET.TreeBuilder):
    def doctype(self, name, pubid, system):
        raise ValueError("Feed declarations are unsupported")


def _value(element: ET.Element, *tags: str) -> str:
    for tag in tags:
        node = element.find(tag)
        if node is not None:
            value = "".join(node.itertext()).strip()
            if value:
                return value
    return ""


def _content(element: ET.Element, *tags: str) -> str:
    for tag in tags:
        node = element.find(tag)
        if node is not None:
            markup = (node.text or "") + "".join(ET.tostring(child, encoding="unicode") for child in node)
            if text := plain_html(markup):
                return text
    return ""


def _date(value: str) -> datetime | None:
    try:
        return utc(parsedate_to_datetime(value))
    except (ValueError, OverflowError):
        return iso_time(value)


def _link(base: str, target: str) -> str | None:
    if target:
        try:
            return public_web_url(urljoin(base, target))
        except ValueError:
            pass
    return None


def _root(body: bytes) -> ET.Element:
    return ET.fromstring(body, parser=ET.XMLParser(target=_FeedTree()))


def is_feed(body: bytes) -> bool:
    """Whether a response is a feed this module reads, going by its XML root."""
    try:
        return _root(body).tag in ("rss", _ATOM + "feed")
    except (ET.ParseError, ValueError, LookupError):
        return False


class RSSConnector:
    kind: ClassVar[str] = "rss"

    def __init__(self, source_id: str, url: str, http_get: HttpGet,
                 visibility: Visibility = Visibility.PUBLIC) -> None:
        self.source_id = source_id
        self.url = url
        self.http_get = http_get
        self.visibility = visibility

    def fetch(self, since: datetime | None) -> list[SourceItem]:
        """Parse the feed (RSS ``item`` or Atom ``entry``): title, text (summary
        or content, tags stripped), link, published time, author. Use the
        entry's id (or guid, else link) as ``external_id``."""
        try:
            url = public_web_url(self.url)
        except ValueError:
            raise SourceError("The feed needs a valid public URL.") from None
        return self.parse(url, read_body(self.http_get, url), since)

    def parse(self, url: str, body: bytes, since: datetime | None) -> list[SourceItem]:
        """The entries of a feed already read from ``url``."""
        try:
            root = _root(body)
        except (ET.ParseError, ValueError, LookupError):
            raise SourceError("The source returned invalid feed XML.") from None

        try:
            feed_base = urljoin(url, root.get(_XML_BASE, ""))
            if root.tag == _ATOM + "feed":
                entries = [self._entry(node, feed_base, atom=True) for node in root.findall(_ATOM + "entry")]
            elif root.tag == "rss" and (channel := root.find("channel")) is not None:
                channel_base = urljoin(feed_base, channel.get(_XML_BASE, ""))
                entries = [self._entry(node, channel_base, atom=False) for node in channel.findall("item")]
            else:
                raise SourceError("Expected an RSS or Atom feed.")
        except ValueError:
            raise SourceError("The feed contains an invalid base URL.") from None
        return published_since([entry for entry in entries if entry is not None], since)

    def _entry(self, node: ET.Element, base: str, *, atom: bool) -> SourceItem | None:
        base = urljoin(base, node.get(_XML_BASE, ""))
        if atom:
            alternate = next((link for link in node.findall(_ATOM + "link")
                              if link.get("rel", "alternate") == "alternate" and link.get("href")), None)
            link = None
            if alternate is not None:
                link = _link(urljoin(base, alternate.get(_XML_BASE, "")), alternate.get("href", ""))
            external_id = _value(node, _ATOM + "id")
            title = _content(node, _ATOM + "title")
            content = _content(node, _ATOM + "content", _ATOM + "summary", _MEDIA + "group/" + _MEDIA + "description")
            published = _date(_value(node, _ATOM + "published", _ATOM + "updated"))
            author = _value(node, _ATOM + "author/" + _ATOM + "name")
        else:
            link = _link(base, _value(node, "link"))
            external_id = _value(node, "guid")
            title = _content(node, "title")
            content = _content(node, _CONTENT + "encoded", "description")
            published = _date(_value(node, "pubDate", _DC + "date"))
            author = _value(node, _DC + "creator", "author", _ITUNES + "author")
        external_id = external_id or link or ""
        if not external_id:
            return None
        return SourceItem(
            source_id=self.source_id, external_id=external_id, title=title,
            text=content, link=link, published_at=published, author=author or None,
            visibility=self.visibility,
        )
