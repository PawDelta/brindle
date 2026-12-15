"""A website or docs URL: the page and the pages it links to under the same
path, read as text. Redirects off the site and private-network addresses are
refused; page size is capped."""

from __future__ import annotations

from datetime import datetime
from typing import ClassVar

from brindle.media.sources import HttpGet
from brindle.media.types import SourceItem, Visibility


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
        """One item per page (kind "page", external id the canonical URL); a
        page whose text hasn't changed since the last read yields nothing."""
        raise NotImplementedError("WebsiteConnector.fetch: worker 1")
