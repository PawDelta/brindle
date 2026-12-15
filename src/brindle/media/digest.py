"""Build and save a digest of published posts for a UTC calendar week."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from datetime import date, datetime, time, timedelta, timezone
from typing import Mapping

from brindle.media import metrics, settings
from brindle.media.clock import Clock
from brindle.media.store import MediaStore
from brindle.media.types import Platform


@dataclass(frozen=True)
class Totals:
    posts: int
    impressions: int | None
    profile_visits: int | None
    clicks: int | None


@dataclass(frozen=True)
class WeeklyDigest:
    week: str
    totals: Totals
    by_platform: dict[Platform, Totals]
    what_worked: str
    what_will_change: str


def _totals(posts: list[metrics.PostStats]) -> Totals:
    def total(values: list[int | None]) -> int | None:
        reported = [value for value in values if value is not None]
        return sum(reported) if reported else None

    return Totals(len(posts), total([post.impressions for post in posts]),
                  total([post.profile_visits for post in posts]), total([post.clicks for post in posts]))


def _takeaways(posts: list[metrics.PostStats]) -> tuple[str, str]:
    labels = {
        "clicks": "clicks", "profile_visits": "profile visits", "reposts": "reposts",
        "replies": "replies", "likes": "likes", "impressions": "impressions",
    }
    for metric, label in labels.items():
        scores = [(getattr(post, metric) or 0, post) for post in posts]
        score, best = max(scores, key=lambda entry: entry[0], default=(0, None))
        if best is not None and score > 0:
            post = f"{best.platform.value} post {best.post_id}"
            return (
                f"{post} led the week's reported {label} ({score:g}).",
                f"Draft a follow-up to {post} and track its {label}.",
            )
    if posts:
        return "No post showed a positive measured result.", "Gather more results before changing the draft mix."
    return "No posts were published this week.", "Keep the current draft mix until posts have measurable results."


def build(store: MediaStore, *, clock: Clock, week: date | None = None,
          readers: Mapping[str, metrics.StatsReader] | None = None) -> WeeklyDigest | None:
    """Save the digest for the given week's Monday, defaulting to last week.

    If supplied, readers refresh stats for their account IDs before the digest
    uses the latest recorded stats. Totals sum reported values and stay missing
    when none were reported.
    """
    if not settings.is_enabled(store):
        return None

    now = clock.now().astimezone(timezone.utc)
    if week is None:
        week = now.date() - timedelta(days=now.weekday() + 7)
    elif week.weekday() != 0:
        raise ValueError("week must be a Monday")
    start = datetime.combine(week, time.min, tzinfo=timezone.utc)
    end = start + timedelta(days=7)
    if readers:
        for account_id, reader in readers.items():
            metrics.collect(store, account_id, start=start, end=min(end, now), clock=clock, reader=reader)
        now = clock.now().astimezone(timezone.utc)
    posts = metrics.read(store, start=start, end=end, as_of=now)
    worked, change = _takeaways(posts)
    by_platform = {
        platform: _totals(platform_posts)
        for platform in Platform
        if (platform_posts := [post for post in posts if post.platform == platform])
    }
    report = WeeklyDigest(week.isoformat(), _totals(posts), by_platform, worked, change)
    store.conn.execute(
        """INSERT INTO media_digests (week, body_json, created_at) VALUES (?, ?, ?)
           ON CONFLICT(week) DO UPDATE SET body_json = excluded.body_json,
                                          created_at = excluded.created_at""",
        (report.week, json.dumps(asdict(report)), now.isoformat()),
    )
    return report


def deliver_weekly(store: MediaStore, now: datetime) -> None:
    """Weekly delivery hook for the local runner."""
