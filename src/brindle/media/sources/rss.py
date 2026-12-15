"""RSS 2.0 and Atom feeds, including YouTube channel feeds and podcasts."""

from __future__ import annotations

from datetime import datetime
from typing import ClassVar

from brindle.media.sources import HttpGet
from brindle.media.types import SourceItem, Visibility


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
        raise NotImplementedError("RSSConnector.fetch: worker 1")
