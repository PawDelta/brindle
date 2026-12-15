"""Read back and store snapshots of stats for published Media posts."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Mapping, Protocol

from brindle.media import settings
from brindle.media.clock import Clock
from brindle.media.queue import DeliveryState
from brindle.media.store import MediaStore
from brindle.media.types import Account, DraftKind, Platform


class StatsAdapter(Protocol):
    def stats(self, account: Account, remote_id: str) -> Mapping[str, float | None]: ...


@dataclass(frozen=True)
class PostStats:
    platform: Platform
    remote_id: str
    values: dict[str, float | None]


_PUBLISHED_POSTS = """
    SELECT d.id, d.account_id, d.remote_id, d.sent_at, a.platform, a.handle, a.paused, a.dry_run
    FROM media_deliveries AS d JOIN media_accounts AS a ON a.id = d.account_id
    WHERE d.state = ? AND d.kind IN (?, ?) AND d.dry_run = 0
      AND d.remote_id IS NOT NULL AND d.sent_at IS NOT NULL
"""
_PUBLISHED_PARAMS = (DeliveryState.SENT.value, DraftKind.POST.value, DraftKind.THREAD.value)


def collect(store: MediaStore, delivery_id: str, *, clock: Clock, adapter: StatsAdapter) -> PostStats | None:
    """Store one snapshot for a live post through the account's adapter."""
    if not settings.is_enabled(store) or not store.exists():
        return None
    post = store.conn.execute(_PUBLISHED_POSTS + " AND d.id = ?", (*_PUBLISHED_PARAMS, delivery_id)).fetchone()
    if post is None or post["paused"] or post["dry_run"]:
        return None

    account = Account(post["account_id"], Platform(post["platform"]), post["handle"], dry_run=False)
    values = dict(adapter.stats(account, post["remote_id"]))
    if account.platform is Platform.BLUESKY:
        values["impressions"] = None
    collected_at = clock.now().astimezone(timezone.utc).isoformat()
    if values:
        placeholders = ", ".join("(?, ?, ?, ?, ?)" for _ in values)
        store.conn.execute(
            "INSERT INTO media_metrics (account_id, delivery_id, name, value, collected_at) VALUES " + placeholders,
            tuple(
                field for name, value in values.items()
                for field in (account.id, delivery_id, name, value, collected_at)
            ),
        )
    return PostStats(account.platform, post["remote_id"], values)


def read(store: MediaStore, *, start: datetime, end: datetime, as_of: datetime) -> list[PostStats]:
    """Read published posts in [start, end) and their latest metrics as of a given time."""
    if not settings.is_enabled(store) or not store.exists():
        return []
    rows = store.conn.execute(
        f"""WITH posts AS (
                {_PUBLISHED_POSTS}
                AND julianday(d.sent_at) >= julianday(?) AND julianday(d.sent_at) < julianday(?)
                AND julianday(d.sent_at) <= julianday(?)
            ), snapshots AS (
                SELECT m.delivery_id, m.name, m.value,
                       ROW_NUMBER() OVER (PARTITION BY m.delivery_id, m.name
                                          ORDER BY julianday(m.collected_at) DESC, m.id DESC) AS newest
                FROM media_metrics AS m
                JOIN posts AS p ON p.id = m.delivery_id AND p.account_id = m.account_id
                WHERE julianday(m.collected_at) <= julianday(?)
            )
            SELECT p.id, p.platform, p.remote_id, s.name, s.value FROM posts AS p
            LEFT JOIN snapshots AS s ON s.delivery_id = p.id AND s.newest = 1
            ORDER BY julianday(p.sent_at), p.id""",
        (*_PUBLISHED_PARAMS, start.isoformat(), end.isoformat(), as_of.isoformat(), as_of.isoformat()),
    )
    posts: dict[str, PostStats] = {}
    for row in rows:
        post = posts.get(row["id"])
        if post is None:
            post = PostStats(Platform(row["platform"]), row["remote_id"], {})
            posts[row["id"]] = post
        if row["name"] is not None:
            post.values[row["name"]] = row["value"]
    return list(posts.values())
