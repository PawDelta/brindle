"""Insights as analytics: the live posts of a date range and of the equal period before it, with what was measured
of each, and the takeaways read from this period's posts.

Dates are days in this machine's time, as customer_insights reads them. A post's reach is its impressions; a
network that reports none (Bluesky) has no reach, so it is left out of the takeaways and shown as unknown.
Takeaways compare groups of posts (network, format, weekday, time of day) on their average reach. A group needs
three measured posts; two groups whose averages differ by under 20% are no clear difference."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta

from brindle.media import metrics
from brindle.media.customer_insights import _title
from brindle.media.learner import extract_choices
from brindle.media.results import post_url
from brindle.media.sources import utc
from brindle.media.store import MediaStore
from brindle.media.topics.sources import LOCAL_TEAM_ID
from brindle.media.topics.storage import refresh_topics
from brindle.media.topics.sources import TopicKind
from brindle.media.types import Platform
from brindle.service.dto import MediaAnalyticsDTO, MediaAnalyticsPostDTO, MediaAnalyticsTakeawayDTO
from brindle.service.errors import ServiceError

MIN_GROUP = 3            # measured posts a group needs before it is compared
GAP = 0.2                # the averages must differ by at least this share to be a difference
MAX_DAYS = 366
WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
DAYPARTS = (("Night", 0, 4), ("Morning", 5, 11), ("Afternoon", 12, 16), ("Evening", 17, 20), ("Night", 21, 23))


@dataclass(frozen=True)
class Row:
    id: str
    platform: str
    title: str
    sent: datetime
    format: str
    url: str | None
    stats: metrics.PostStats | None
    period: str


def parse_day(value: object, name: str) -> date:
    try:
        return date.fromisoformat(str(value))
    except ValueError:
        raise ServiceError("invalid", f"{name} must be a date, YYYY-MM-DD") from None


def period_bounds(start: date, end: date) -> tuple[date, date, date]:
    """The range as days, inclusive, and the start of the equal period before it."""
    if end < start:
        raise ServiceError("invalid", "to is before from")
    if start.year < 1971 or end.year > 9998:     # past what local times and the period before can hold
        raise ServiceError("invalid", "the dates are out of range")
    length = (end - start).days + 1
    if length > MAX_DAYS:
        raise ServiceError("invalid", "the range is longer than a year")
    return start, end, start - timedelta(days=length)


def day_part(hour: int) -> str:
    for name, low, high in DAYPARTS:
        if low <= hour <= high:
            return name
    return "Night"


def _format(item: sqlite3.Row, sent: datetime) -> str:
    """The format saved when the post went out; for one with no snapshot, worked out the same way."""
    saved = json.loads(item["choices_json"] or "{}").get("format")
    if saved:
        return saved
    return extract_choices(
        topic_kind=TopicKind.EVERGREEN, platform=Platform(item["platform"]), posted_at=sent, text=item["text"] or "",
        is_thread=item["kind"] == "thread",
        media_kinds=tuple(media[0] for media in json.loads(item["media_json"] or "[]")),
    ).format.value


def _rows(store: MediaStore, start: date, end: date, prior: date, platform: str | None,
          now: datetime) -> list[Row]:
    lo = datetime.combine(prior, time.min).astimezone()
    hi = datetime.combine(end + timedelta(days=1), time.min).astimezone()
    split = datetime.combine(start, time.min).astimezone()
    found = store.conn.execute(
        """SELECT q.id, q.kind, q.sent_at, q.permalink, coalesce(q.text, d.text) AS text, a.platform,
                  d.title, d.media_json, t.title AS topic, c.choices_json
           FROM media_deliveries q
           JOIN media_accounts a ON a.id = q.account_id
           JOIN media_drafts d ON d.id = q.draft_id
           LEFT JOIN media_learning_choices c ON c.delivery_id = q.id AND c.team_id = ?
           LEFT JOIN media_topic_suggestions s ON s.team_id = c.team_id AND s.id = c.suggestion_id
           LEFT JOIN media_topics t ON t.team_id = s.team_id AND t.id = s.topic_id
           WHERE q.state = 'sent' AND q.dry_run = 0 AND q.kind IN ('post', 'thread') AND q.sent_at IS NOT NULL
             AND julianday(q.sent_at) >= julianday(?) AND julianday(q.sent_at) < julianday(?)
             AND (? IS NULL OR a.platform = ?)
           ORDER BY julianday(q.sent_at) DESC, q.id""",
        (LOCAL_TEAM_ID, lo.isoformat(), hi.isoformat(), platform, platform),
    ).fetchall()
    if not found:
        return []
    stats = metrics.read_by_delivery(store, start=lo, end=hi, as_of=now)
    rows = []
    for item in found:
        sent = utc(datetime.fromisoformat(item["sent_at"])).astimezone()
        rows.append(Row(
            id=item["id"], platform=item["platform"],
            title=_title(item["topic"], item["title"], item["text"]),
            sent=sent,
            format=_format(item, sent),
            url=post_url(item["permalink"]), stats=stats.get(item["id"]),
            period="this" if sent >= split else "before"))
    return rows


def _reach(row: Row) -> int | None:
    return row.stats.impressions if row.stats else None


def _takeaway(dimension: str, groups: dict[str, list[int]]) -> MediaAnalyticsTakeawayDTO | None:
    means = {key: sum(values) / len(values) for key, values in groups.items() if len(values) >= MIN_GROUP}
    if len(means) < 2:
        return None
    best = max(means, key=lambda key: (means[key], key))
    worst = min(means, key=lambda key: (means[key], key))
    top, low = means[best], means[worst]
    gap = (top - low) / top if top > 0 else 0.0
    if gap < GAP:
        return MediaAnalyticsTakeawayDTO(dimension=dimension, best=best, worst=worst, bestValue=top,
                                         worstValue=low, gap=gap, smallerSide=None, sure=None, clear=False)
    smaller = min(len(groups[best]), len(groups[worst]))
    sure = "very sure" if smaller >= 10 else "fairly sure" if smaller >= 6 else "early sign"
    return MediaAnalyticsTakeawayDTO(dimension=dimension, best=best, worst=worst, bestValue=top, worstValue=low,
                                     gap=gap, smallerSide=smaller, sure=sure, clear=True)


def takeaways(rows: list[Row]) -> list[MediaAnalyticsTakeawayDTO]:
    """Takeaways for this period's measured posts: each dimension whose groups can be compared."""
    measured = [row for row in rows if row.period == "this" and _reach(row) is not None]
    dimensions = {
        "network": lambda row: row.platform,
        "format": lambda row: row.format,
        "weekday": lambda row: WEEKDAYS[row.sent.weekday()],
        "time of day": lambda row: day_part(row.sent.hour),
    }
    out = []
    for name, key in dimensions.items():
        groups: dict[str, list[int]] = {}
        for row in measured:
            groups.setdefault(key(row), []).append(_reach(row))
        found = _takeaway(name, groups)
        if found is not None:
            out.append(found)
    return out


def read_analytics(store: MediaStore, start: date, end: date, platform: str | None, *,
                   now: datetime) -> MediaAnalyticsDTO:
    """The range and the equal period before it. A database error is reported, never an empty range."""
    start, end, prior = period_bounds(start, end)
    if platform is not None and platform not in {p.value for p in Platform}:
        raise ServiceError("invalid", "platform is not a network brindle posts to")
    if not store.switched_on() or not store.exists():
        rows: list[Row] = []
    else:
        try:
            with store.transaction():
                refresh_topics(store, LOCAL_TEAM_ID, [], now, observe_company=False)
                rows = _rows(store, start, end, prior, platform, now)
        except sqlite3.DatabaseError:
            raise ServiceError("unavailable", "Media couldn't read its analytics right now. Try again.", 503) from None
    posts = [MediaAnalyticsPostDTO(
        id=row.id, platform=row.platform, title=row.title, sentAt=row.sent.isoformat(), format=row.format,
        period=row.period, impressions=row.stats.impressions if row.stats else None,
        likes=row.stats.likes if row.stats else None, reposts=row.stats.reposts if row.stats else None,
        replies=row.stats.replies if row.stats else None, clicks=row.stats.clicks if row.stats else None,
        url=row.url) for row in rows]
    return MediaAnalyticsDTO(start=start.isoformat(), end=end.isoformat(), priorStart=prior.isoformat(),
                             priorEnd=(start - timedelta(days=1)).isoformat(), posts=posts,
                             takeaways=takeaways(rows))
