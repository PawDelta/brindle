"""Sources: connectors that read what the team ships and says.

Built-ins here: GitHub (public and private repos, read-only), RSS/Atom
(including YouTube and podcast feeds) and a website/docs URL. MCP, webhook,
forwarding email and drop-in connectors come in rollout step 3 and implement
the same ``Connector`` interface.

A connector never reaches the network itself: it is given an ``HttpGet``, so
tests pass a fake and the hosted runner can pass its own. Tokens are never
stored in ``media_sources.config_json``; a connector gets one from the keystore
by reference. Untrusted content a connector reads never triggers a publish
directly: it only becomes ``SourceItem`` rows that drafting reads.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from dataclasses import replace
from datetime import datetime, timezone
from typing import Callable, ClassVar, Protocol
from uuid import uuid4

from brindle.media.clock import Clock
from brindle.media.rules import EventKind
from brindle.media.store import MediaStore
from brindle.media.types import SourceItem, Visibility

# A GET: url -> (HTTP status, body). The injected transport must reject
# redirects, enforce public peer addresses for web/feed URLs (including DNS
# resolution and connection), and cap response bytes before buffering.
HttpGet = Callable[[str], tuple[int, bytes]]
log = logging.getLogger(__name__)


class SourceError(Exception):
    """A connector couldn't read its source (bad status, unparsable body). The
    message is shown to the person; it never carries a token or a private URL."""


class Connector(Protocol):
    kind: ClassVar[str]        # "github", "rss", "website", ...
    source_id: str

    def fetch(self, since: datetime | None) -> list[SourceItem]:
        """The source's items published after ``since`` (all of them for None),
        oldest first."""


def read_body(http_get: HttpGet, url: str, *, limit: int = 2_000_000) -> bytes:
    try:
        status, body = http_get(url)
    except Exception:
        raise SourceError("The source could not be reached.") from None
    if status != 200:
        raise SourceError(f"The source returned HTTP {status}.")
    if len(body) > limit:
        raise SourceError("The source response is too large.")
    return body


def iso_time(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return utc(parsed)


def utc(value: datetime) -> datetime:
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def published_since(items: list[SourceItem], since: datetime | None) -> list[SourceItem]:
    cutoff = utc(since) if since is not None else None
    return sorted(
        (item for item in items if cutoff is None or (
            item.published_at is not None and utc(item.published_at) > cutoff
        )),
        key=lambda item: (item.published_at is not None, utc(item.published_at) if item.published_at else None),
    )


def collect(store: MediaStore, connectors: list[Connector], clock: Clock) -> list[SourceItem]:
    """Store new items from registered, unpaused sources and changed pages."""
    if not connectors or not store.switched_on():
        return []
    conn = store.conn
    fetched = []
    for connector in connectors:
        if not store.switched_on():
            return []
        source = conn.execute(
            "SELECT kind FROM media_sources WHERE id = ? AND paused = 0", (connector.source_id,),
        ).fetchone()
        if source is None or source["kind"] != connector.kind:
            continue
        # Feeds can deliver backdated entries. Let the unique key, rather
        # than a publication-time watermark, determine what has been read.
        try:
            items = connector.fetch(since=None)
        except SourceError:
            log.warning("Media could not read a source")
            continue
        if not store.switched_on():
            return []
        # a website connector whose address answered with a feed now says it is one
        if items or connector.kind != source["kind"]:
            fetched.append((connector, source["kind"], items, utc(clock.now()).isoformat()))
    if not fetched:
        return []

    collected = []
    conn.execute("BEGIN IMMEDIATE")
    try:
        for connector, stored, items, fetched_at in fetched:
            source = conn.execute(
                "SELECT visibility FROM media_sources WHERE id = ? AND kind = ? AND paused = 0",
                (connector.source_id, stored),
            ).fetchone()
            if source is not None:
                if connector.kind != stored:
                    conn.execute("UPDATE media_sources SET kind = ? WHERE id = ?", (connector.kind, connector.source_id))
                for item in items:
                    if item.source_id != connector.source_id:
                        raise SourceError("A connector returned an item for another source.")
                    if source["visibility"] != Visibility.PUBLIC.value:
                        item = replace(item, visibility=Visibility.PRIVATE)
                    if _save_item(conn, item, fetched_at, connector.kind):
                        collected.append(item)
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    return collected


def _save_item(conn: sqlite3.Connection, item: SourceItem, fetched_at: str, connector_kind: str) -> bool:
    published_at = utc(item.published_at).isoformat() if item.published_at else None
    changed = conn.execute(
        "INSERT INTO media_source_items "
        "(id, source_id, external_id, kind, title, text, link, author, visibility, published_at, fetched_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(source_id, external_id) DO UPDATE SET "
        "title = excluded.title, text = excluded.text, visibility = excluded.visibility, "
        "fetched_at = excluded.fetched_at "
        "WHERE excluded.kind = 'page' AND media_source_items.kind = 'page' AND "
        "(media_source_items.title != excluded.title OR media_source_items.text != excluded.text "
        "OR media_source_items.visibility != excluded.visibility)",
        (uuid4().hex, item.source_id, item.external_id, item.kind, item.title, item.text,
         item.link, item.author, item.visibility.value, published_at, fetched_at),
    ).rowcount
    if (connector_kind == "github" and item.kind == "release"
            and item.visibility is Visibility.PUBLIC and published_at is not None):
        kind = EventKind.RELEASE_PUBLISHED.value
        event_id = json.dumps((kind, item.source_id, item.external_id))
        conn.execute(
            "INSERT INTO media_events (id, kind, source_id, ref, happened_at) VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT(id) DO NOTHING",
            (event_id, kind, item.source_id, item.external_id, published_at),
        )
    return bool(changed)
