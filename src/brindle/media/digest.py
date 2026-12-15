"""Build and save a digest of published posts for a UTC calendar week."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from datetime import date, datetime, time, timedelta, timezone

from brindle.media import metrics, settings
from brindle.media.clock import Clock
from brindle.media.store import MediaStore
from brindle.media.types import Platform


@dataclass(frozen=True)
class Totals:
    posts: int
    impressions: float | None
    profile_visits: float | None
    clicks: float | None


@dataclass(frozen=True)
class WeeklyDigest:
    week: str
    totals: Totals
    by_platform: dict[Platform, Totals]
    what_worked: str
    what_will_change: str


def _totals(posts: list[metrics.PostStats]) -> Totals:
    def total(name: str) -> float | None:
        values = [value for post in posts if (value := post.values.get(name)) is not None]
        return sum(values) if values else None

    return Totals(len(posts), total("impressions"), total("profile_visits"), total("clicks"))


def _takeaways(posts: list[metrics.PostStats]) -> tuple[str, str]:
    labels = {
        "clicks": "clicks", "profile_visits": "profile visits", "likes": "likes",
        "impressions": "impressions",
    }
    for metric, label in labels.items():
        scores = [(post.values.get(metric) or 0, post) for post in posts]
        score, best = max(scores, key=lambda entry: entry[0], default=(0, None))
        if best is not None and score > 0:
            post = f"{best.platform.value} post {best.remote_id}"
            return (
                f"{post} led the week's reported {label} ({score:g}).",
                f"Draft a follow-up to {post} and track its {label}.",
            )
    if posts:
        return "No post showed a positive measured result.", "Gather more results before changing the draft mix."
    return "No posts were published this week.", "Keep the current draft mix until posts have measurable results."


def build(store: MediaStore, *, clock: Clock, week: date | None = None) -> WeeklyDigest | None:
    """Save the digest for the given week's Monday, defaulting to last week.

    Stats are the latest available by the run time for posts published that
    week. Totals sum reported values and stay missing when none were reported.
    """
    if not settings.is_enabled(store):
        return None

    now = clock.now().astimezone(timezone.utc)
    if week is None:
        week = now.date() - timedelta(days=now.weekday() + 7)
    elif week.weekday() != 0:
        raise ValueError("week must be a Monday")
    start = datetime.combine(week, time.min, tzinfo=timezone.utc)
    posts = metrics.read(store, start=start, end=start + timedelta(days=7), as_of=now)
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
