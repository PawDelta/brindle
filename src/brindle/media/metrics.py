"""Read back and store snapshots of stats for published Media posts."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Protocol

from brindle.media import learner, settings
from brindle.media.clock import Clock
from brindle.media.queue import DeliveryState
from brindle.media.store import MediaStore
from brindle.media.topics.sources import LOCAL_TEAM_ID
from brindle.media.types import DraftKind, Platform


@dataclass(frozen=True)
class PostStats:
    """Stats for a platform's post ID, with a timezone-aware publication time."""

    post_id: str
    platform: Platform
    posted_at: datetime
    impressions: int | None = None
    likes: int | None = None
    reposts: int | None = None
    replies: int | None = None
    clicks: int | None = None
    profile_visits: int | None = None
    first_24h: bool = False  # True only when the provider explicitly covers this window.


class StatsReader(Protocol):
    """Reads platform post IDs using the credentials for one Media account."""

    def read_stats(self, post_ids: list[str]) -> list[PostStats]: ...


_PUBLISHED_POSTS = """
    SELECT d.id, d.account_id, d.remote_id, d.sent_at, a.platform
    FROM media_deliveries AS d JOIN media_accounts AS a ON a.id = d.account_id
    WHERE d.state = ? AND d.kind IN (?, ?) AND d.dry_run = 0
      AND d.remote_id IS NOT NULL AND d.sent_at IS NOT NULL
"""
_PUBLISHED_PARAMS = (DeliveryState.SENT.value, DraftKind.POST.value, DraftKind.THREAD.value)
_IN_WINDOW = " AND julianday(d.sent_at) >= julianday(?) AND julianday(d.sent_at) < julianday(?)"
_METRICS = ("impressions", "likes", "reposts", "replies", "clicks", "profile_visits")


def collect(store: MediaStore, account_id: str, *, start: datetime, end: datetime,
            clock: Clock, reader: StatsReader) -> None:
    """Store snapshots for one account's live posts published in [start, end)."""
    if not settings.is_enabled(store) or not store.exists():
        return
    posts = store.conn.execute(
        _PUBLISHED_POSTS + _IN_WINDOW + " AND d.account_id = ? AND a.paused = 0 AND a.dry_run = 0",
        (*_PUBLISHED_PARAMS, start.isoformat(), end.isoformat(), account_id),
    ).fetchall()
    if not posts:
        return

    by_remote_id = {post["remote_id"]: post for post in posts}
    observations = reader.read_stats(list(by_remote_id))
    now = clock.now().astimezone(timezone.utc)
    with store.transaction() as conn:
        if not settings.is_enabled(store):
            return
        for observation in observations:
            post = by_remote_id.get(observation.post_id)
            if post is None or post["platform"] != observation.platform.value:
                continue
            values = {name: getattr(observation, name) for name in _METRICS}
            if observation.platform is Platform.BLUESKY:
                values["impressions"] = None
            conn.executemany(
                """INSERT INTO media_metrics (account_id, delivery_id, name, value, collected_at, first_24h)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                [(account_id, post["id"], name, value, now.isoformat(), observation.first_24h)
                 for name, value in values.items()],
            )
        learner.ingest_results(conn, LOCAL_TEAM_ID, now=now, account_id=account_id)


def read(store: MediaStore, *, start: datetime, end: datetime, as_of: datetime) -> list[PostStats]:
    """Read published posts in [start, end) and their latest metrics as of a given time."""
    return list(read_by_delivery(store, start=start, end=end, as_of=as_of).values())


def read_by_delivery(store: MediaStore, *, start: datetime, end: datetime,
                     as_of: datetime) -> dict[str, PostStats]:
    """Read the same snapshots keyed by local delivery, even across accounts on one platform."""
    if not settings.is_enabled(store) or not store.exists():
        return {}
    rows = store.conn.execute(
        f"""WITH posts AS (
                {_PUBLISHED_POSTS} {_IN_WINDOW}
                AND julianday(d.sent_at) <= julianday(?)
            ), snapshots AS (
                SELECT m.delivery_id, m.name, m.value,
                       ROW_NUMBER() OVER (PARTITION BY m.delivery_id, m.name
                                          ORDER BY julianday(m.collected_at) DESC, m.id DESC) AS newest
                FROM media_metrics AS m
                JOIN posts AS p ON p.id = m.delivery_id AND p.account_id = m.account_id
                WHERE m.first_24h = 0 AND julianday(m.collected_at) <= julianday(?)
            )
            SELECT p.id, p.platform, p.remote_id, p.sent_at, s.name, s.value FROM posts AS p
            LEFT JOIN snapshots AS s ON s.delivery_id = p.id AND s.newest = 1
            ORDER BY julianday(p.sent_at), p.id""",
        (*_PUBLISHED_PARAMS, start.isoformat(), end.isoformat(), as_of.isoformat(), as_of.isoformat()),
    )
    posts = {}
    values: dict[str, dict[str, int | None]] = {}
    for row in rows:
        delivery_id = row["id"]
        posts[delivery_id] = row
        name, value = row["name"], row["value"]
        if name in _METRICS and value is not None and not (
            name == "impressions" and row["platform"] == Platform.BLUESKY.value
        ):
            values.setdefault(delivery_id, {})[name] = int(value)
    return {
        delivery_id: PostStats(row["remote_id"], Platform(row["platform"]), datetime.fromisoformat(row["sent_at"]),
                               **values.get(delivery_id, {}))
        for delivery_id, row in posts.items()
    }
