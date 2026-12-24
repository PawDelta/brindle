"""Build and save a digest of published posts for a UTC calendar week."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from datetime import date, datetime, time, timedelta, timezone
from typing import Mapping

from brindle.media import metrics, networks, settings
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


def _previous_week(now: datetime) -> date:
    return now.date() - timedelta(days=now.weekday() + 7)


def build(store: MediaStore, *, clock: Clock, week: date | None = None,
          readers: Mapping[str, metrics.StatsReader] | None = None) -> WeeklyDigest | None:
    """Build the digest for the given week's Monday, defaulting to last week.

    If supplied, readers refresh stats for their account IDs before the digest
    uses the latest recorded stats. Totals sum reported values and stay missing
    when none were reported. Save the result until the week's digest is delivered.
    """
    if not settings.is_enabled(store):
        return None

    now = clock.now().astimezone(timezone.utc)
    if week is None:
        week = _previous_week(now)
    elif week.weekday() != 0:
        raise ValueError("week must be a Monday")
    start = datetime.combine(week, time.min, tzinfo=timezone.utc)
    end = start + timedelta(days=7)
    if readers:
        for account_id, reader in readers.items():
            metrics.collect(store, account_id, start=start, end=min(end, now), clock=clock, reader=reader)
        now = clock.now().astimezone(timezone.utc)
    report = _report(store, week, start, end, now)
    _save(store, report, now)
    return report


def _report(store: MediaStore, week: date, start: datetime, end: datetime, now: datetime) -> WeeklyDigest:
    posts = metrics.read(store, start=start, end=end, as_of=now)
    worked, change = _takeaways(posts)
    by_platform = {
        platform: _totals(platform_posts)
        for platform in Platform
        if (platform_posts := [post for post in posts if post.platform == platform])
    }
    return WeeklyDigest(week.isoformat(), _totals(posts), by_platform, worked, change)


def _save(store: MediaStore, report: WeeklyDigest, now: datetime, *, delivered: bool = False) -> None:
    stamp = now.isoformat()
    store.conn.execute(
        """INSERT INTO media_digests (week, body_json, created_at, delivered_at) VALUES (?, ?, ?, ?)
           ON CONFLICT(week) DO UPDATE SET body_json = excluded.body_json,
                                          created_at = excluded.created_at,
                                          delivered_at = excluded.delivered_at
           WHERE media_digests.delivered_at IS NULL""",
        (report.week, json.dumps(asdict(report)), stamp, stamp if delivered else None),
    )


def deliver_weekly(store: MediaStore, now: datetime) -> WeeklyDigest | None:
    """Deliver the previous UTC week's digest from the local runner's latest stored observations."""
    if not settings.is_enabled(store):
        return None
    now = now.astimezone(timezone.utc)
    week = _previous_week(now)
    start = datetime.combine(week, time.min, tzinfo=timezone.utc)
    with store.queue_lock:
        conn = store.conn
        conn.execute("BEGIN IMMEDIATE")
        with conn:
            delivered = conn.execute(
                "SELECT 1 FROM media_digests WHERE week = ? AND delivered_at IS NOT NULL",
                (week.isoformat(),),
            ).fetchone()
            if delivered:
                return None
            report = _report(store, week, start, start + timedelta(days=7), now)
            _save(store, report, now, delivered=True)
            return report


def inbox_items(store: MediaStore) -> list[WeeklyDigest]:
    if not settings.is_enabled(store) or not store.exists():
        return []
    reports = []
    for row in store.conn.execute(
        "SELECT body_json FROM media_digests WHERE delivered_at IS NOT NULL ORDER BY week DESC"
    ):
        body = json.loads(row["body_json"])
        reports.append(WeeklyDigest(
            body["week"], Totals(**body["totals"]),
            {Platform(platform): Totals(**values) for platform, values in body["by_platform"].items()},
            body["what_worked"], body["what_will_change"],
        ))
    return reports


def inbox_text(report: WeeklyDigest) -> str:
    def summary(totals: Totals) -> str:
        values = [f"{totals.posts:,} {'post' if totals.posts == 1 else 'posts'}"]
        for count, label in ((totals.impressions, "impressions"), (totals.profile_visits, "profile visits"),
                             (totals.clicks, "clicks")):
            if count is not None:
                values.append(f"{count:,} {label}")
        return " · ".join(values)

    platforms = {platform: rules_.name for platform, rules_ in networks.RULES.items()}
    return "\n".join([
        f"Total · {summary(report.totals)}",
        *(f"{platforms[platform]} · {summary(totals)}" for platform, totals in report.by_platform.items()),
        "", report.what_worked, report.what_will_change,
    ])
