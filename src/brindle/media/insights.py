"""Local insights for one Media team."""

from __future__ import annotations

import json
import math
import sqlite3
from datetime import date, datetime, time, timezone
from statistics import median
from typing import Literal

from brindle.media.clock import Clock
from brindle.media.sources import utc
from brindle.media.store import MediaStore
from brindle.media.topics.ranking import active_shortlist_batch
from brindle.media.topics.storage import refresh_topics
from brindle.service.dto import _DTO


class MediaTopicSourceStatsDTO(_DTO):
    source: str
    topics: int


class MediaDiscoveredTopicDTO(_DTO):
    id: str
    title: str
    kind: Literal["trending", "evergreen"]
    sources: list[str]
    lastSeenAt: str


class MediaPostingChoiceStatsDTO(_DTO):
    feature: str
    bucket: str
    measured: int
    wins: int
    losses: int
    medianVisibilityRatio: float
    medianEngagementRate: float | None


class MediaVisibilityPointDTO(_DTO):
    """One network's median visibility (impressions over its own baseline) for posts sent on a UTC day."""
    day: str
    platform: str
    measured: int
    medianVisibilityRatio: float


class MediaChoiceEstimateDTO(_DTO):
    """The learner's estimate for one choice: the chance it beats the baseline, with a 90% interval."""
    feature: str
    bucket: str
    wins: int
    losses: int
    mean: float
    low: float
    high: float


class MediaExperimentDTO(_DTO):
    """A recent post sent with learner-tracked choices, and what has been measured of it so far."""
    day: str
    platform: str
    format: str
    topicKind: str | None
    hour: int | None
    suggested: bool
    status: Literal["pending", "observed", "missing"]
    visibilityRatio: float | None


class MediaPastSuggestionDTO(_DTO):
    title: str   # empty once the topic has expired
    platform: str
    format: str
    decision: Literal["accepted", "dismissed"] | None


class MediaPastBatchDTO(_DTO):
    """An earlier shortlist, newest first, with what the person decided on each suggestion."""
    id: str
    suggestedAt: str
    suggestions: list[MediaPastSuggestionDTO]


class MediaInsightsDTO(_DTO):
    start: str
    end: str
    sources: list[MediaTopicSourceStatsDTO]
    topics: list[MediaDiscoveredTopicDTO]
    shown: int
    accepted: int
    dismissed: int
    posted: int
    pendingRewards: int
    missingRewards: int
    choices: list[MediaPostingChoiceStatsDTO]
    visibility: list[MediaVisibilityPointDTO]
    estimates: list[MediaChoiceEstimateDTO]
    experiments: list[MediaExperimentDTO]
    pastBatches: list[MediaPastBatchDTO] = []


PRIOR = 2  # The learner's common Beta(2, 2) prior.
INTERVAL = 0.9
WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
TRACKED_FEATURES = frozenset({"topic_kind", "platform", "weekday", "hour", "format", "length", "hashtag_count"})
RECENT_EXPERIMENTS = 8
DISCOVERED_TOPICS = 20
PAST_BATCHES = 5


def _utc(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        at = datetime.fromisoformat(value)
    except ValueError:
        return None
    return at.replace(tzinfo=timezone.utc) if at.tzinfo is None else at.astimezone(timezone.utc)


def _window(start: date, end: date) -> tuple[datetime, datetime]:
    return (datetime.combine(start, time.min, timezone.utc), datetime.combine(end, time.min, timezone.utc))


def _camel(key: str) -> str:
    head, *rest = key.split("_")
    return head + "".join(part.capitalize() for part in rest)


def _choices(raw: str) -> dict:
    """Stored choices with camelCase keys, whichever spelling the writer used."""
    try:
        data = json.loads(raw)
    except ValueError:
        return {}
    return {_camel(key): value for key, value in data.items()} if isinstance(data, dict) else {}


# --- Dashboard ---------------------------------------------------------------------------------

def choice_buckets(choices: dict) -> dict[str, str]:
    """The bucket of each tracked feature for one post's choices (camelCase keys)."""
    length, tags = choices.get("length"), choices.get("hashtagCount")
    weekday = choices.get("weekday")
    return {
        key: value for key, value in {
            "topic_kind": choices.get("topicKind") or None,
            "platform": choices.get("platform"),
            "weekday": WEEKDAYS[weekday] if isinstance(weekday, int) and 0 <= weekday < 7 else None,
            "hour": f"{choices['hour']:02d}" if isinstance(choices.get("hour"), int) else None,
            "format": choices.get("format"),
            "length": None if not isinstance(length, int) else (
                "under 100" if length < 100 else "100–199" if length < 200 else "200–279" if length < 280 else "280+"),
            "hashtag_count": None if not isinstance(tags, int) else ("3+" if tags >= 3 else str(tags)),
        }.items() if value is not None
    }


def beta_interval(wins: int, losses: int, level: float = INTERVAL, steps: int = 2000) -> tuple[float, float, float]:
    """Mean and central interval of the Beta posterior after a Beta(2, 2) prior, from its density on a grid."""
    a, b = PRIOR + wins, PRIOR + losses
    log_norm = math.lgamma(a + b) - math.lgamma(a) - math.lgamma(b)
    total, cdf = 0.0, []
    for i in range(steps):
        x = (i + 0.5) / steps
        total += math.exp(log_norm + (a - 1) * math.log(x) + (b - 1) * math.log(1 - x)) / steps
        cdf.append(total)
    tail = (1 - level) / 2

    def at(p: float) -> float:
        for i, c in enumerate(cdf):
            if c >= p * total:
                return (i + 1) / steps
        return 1.0

    return a / (a + b), at(tail), at(1 - tail)


def _estimates(store: MediaStore, team_id: str) -> list[MediaChoiceEstimateDTO]:
    out = []
    for row in store.conn.execute(
            "SELECT feature, bucket, wins, losses FROM media_learning_arms WHERE team_id = ?", (team_id,)):
        if row["feature"] not in TRACKED_FEATURES:
            continue  # The learner also keeps model-only arms (mentions, tone) that the dashboard leaves out.
        mean, low, high = beta_interval(row["wins"], row["losses"])
        out.append(MediaChoiceEstimateDTO(feature=row["feature"], bucket=row["bucket"], wins=row["wins"],
                                          losses=row["losses"], mean=mean, low=low, high=high))
    return sorted(out, key=lambda e: (e.feature, -e.mean, e.bucket))


def _past_batches(store: MediaStore, team_id: str) -> list[MediaPastBatchDTO]:
    """The most recent shortlists other than the one Today shows, newest first."""
    conn = store.conn
    current = active_shortlist_batch(store, team_id)
    if current is None:  # Before the first pass Today shows the latest stored batch.
        latest = conn.execute("SELECT batch_id FROM media_topic_suggestions WHERE team_id = ? "
                              "ORDER BY suggested_at DESC, rowid DESC LIMIT 1", (team_id,)).fetchone()
        current = latest["batch_id"] if latest else ""
    batches = conn.execute(
        "SELECT batch_id, MAX(suggested_at) AS at FROM media_topic_suggestions WHERE team_id = ? AND batch_id != ? "
        "GROUP BY batch_id ORDER BY at DESC, MAX(rowid) DESC LIMIT ?", (team_id, current, PAST_BATCHES)).fetchall()
    out = []
    for batch in batches:
        suggestions = []
        for row in conn.execute(
                """SELECT s.choices_json, s.decision, COALESCE(t.title, '') AS title
                   FROM media_topic_suggestions s LEFT JOIN media_topics t ON t.team_id = s.team_id AND t.id = s.topic_id
                   WHERE s.team_id = ? AND s.batch_id = ? ORDER BY s.position""", (team_id, batch["batch_id"])):
            choices = _choices(row["choices_json"])
            suggestions.append(MediaPastSuggestionDTO(
                title=row["title"], platform=str(choices.get("platform", "")), format=str(choices.get("format", "")),
                decision=row["decision"]))
        out.append(MediaPastBatchDTO(id=batch["batch_id"], suggestedAt=batch["at"], suggestions=suggestions))
    return out


def read_insights(store: MediaStore, team_id: str, *, start: date, end: date,
                  clock: Clock, daily_report: bool = False) -> MediaInsightsDTO:
    """Summarize discovery, acceptance and rewards for [start, end), UTC.

    A daily report groups company sources, counts each suggestion action on its own date
    and includes every post sent in the window. The caller revalidates topic sources once per pass.
    """
    first, last = _window(start, end)
    if not daily_report:
        # Drop revoked and retire expired discoveries before naming any.
        refresh_topics(store, team_id, [], utc(clock.now()), observe_company=False)
    conn = store.conn

    seen: dict[str, set[str]] = {}
    sources_of: dict[str, set[str]] = {}
    if daily_report:
        for row in conn.execute(
                """SELECT s.topic_id, s.source, s.source_item_id FROM media_topic_signal_days d
                   JOIN media_topic_signals s USING (team_id, source, external_id)
                   WHERE d.team_id = ? AND d.day >= ? AND d.day < ?""",
                (team_id, start.isoformat(), end.isoformat())):
            source = "company" if row["source_item_id"] is not None else row["source"]
            seen.setdefault(source, set()).add(row["topic_id"])
    else:
        for row in conn.execute("SELECT topic_id, source, fetched_at FROM media_topic_signals WHERE team_id = ?",
                                (team_id,)):
            at = _utc(row["fetched_at"])
            if at is not None and first <= at < last:
                seen.setdefault(row["source"], set()).add(row["topic_id"])
                sources_of.setdefault(row["topic_id"], set()).add(row["source"])
    sources = [MediaTopicSourceStatsDTO(source=name, topics=len(ids))
               for name, ids in sorted(seen.items(), key=lambda item: (-len(item[1]), item[0]))]
    topics = []
    if sources_of:
        for row in conn.execute("SELECT id, title, kind, last_seen_at FROM media_topics WHERE team_id = ? "
                                "ORDER BY last_seen_at DESC, id", (team_id,)):
            if row["title"] and row["id"] in sources_of and len(topics) < DISCOVERED_TOPICS:
                topics.append(MediaDiscoveredTopicDTO(id=row["id"], title=row["title"], kind=row["kind"],
                                                      sources=sorted(sources_of[row["id"]]), lastSeenAt=row["last_seen_at"]))

    sent_suggestions = set()
    if not daily_report:
        sent_suggestions = {row[0] for row in conn.execute(
            """SELECT c.suggestion_id FROM media_learning_choices c JOIN media_deliveries d ON d.id = c.delivery_id
               WHERE c.team_id = ? AND c.suggestion_id IS NOT NULL AND d.state = 'sent'""", (team_id,))}
    shown = accepted = dismissed = posted = 0
    for row in conn.execute("SELECT id, shown_at, decision, decided_at FROM media_topic_suggestions WHERE team_id = ?",
                            (team_id,)):
        shown_at = _utc(row["shown_at"])
        shown_here = shown_at is not None and first <= shown_at < last
        shown += shown_here
        decided_at = _utc(row["decided_at"]) if daily_report else shown_at
        if decided_at is not None and first <= decided_at < last:
            accepted += row["decision"] == "accepted"
            dismissed += row["decision"] == "dismissed"
        if shown_here:
            posted += row["id"] in sent_suggestions

    pending = missing = 0
    by_bucket: dict[tuple[str, str], list[sqlite3.Row]] = {}
    by_day: dict[tuple[str, str], list[float]] = {}
    sent_posts = []
    for row in conn.execute(
            """SELECT c.suggestion_id, c.choices_json, d.sent_at, r.status, r.visibility_ratio, r.engagement_rate
               FROM media_learning_choices c
               JOIN media_deliveries d ON d.id = c.delivery_id
               LEFT JOIN media_learning_rewards r ON r.delivery_id = c.delivery_id
               WHERE c.team_id = ? AND d.state = 'sent' ORDER BY d.id""", (team_id,)):
        sent = _utc(row["sent_at"])
        if sent is None or not first <= sent < last:
            continue
        status = row["status"] or "pending"
        pending += status == "pending"
        missing += status == "missing"
        choices = _choices(row["choices_json"])
        sent_posts.append((sent, row, choices, status))
        if status == "observed" and row["visibility_ratio"] is not None and math.isfinite(row["visibility_ratio"]):
            for feature, bucket in choice_buckets(choices).items():
                by_bucket.setdefault((feature, bucket), []).append(row)
            by_day.setdefault((sent.date().isoformat(), str(choices.get("platform"))), []).append(row["visibility_ratio"])
    if daily_report:
        posted = len({row["suggestion_id"] for _, row, _, _ in sent_posts if row["suggestion_id"] is not None})

    choices_out = []
    for (feature, bucket), rows in sorted(by_bucket.items()):
        engagement = [r["engagement_rate"] for r in rows if r["engagement_rate"] is not None]
        wins = sum(r["visibility_ratio"] > 1 for r in rows)
        choices_out.append(MediaPostingChoiceStatsDTO(
            feature=feature, bucket=bucket, measured=len(rows), wins=wins, losses=len(rows) - wins,
            medianVisibilityRatio=median(r["visibility_ratio"] for r in rows),
            medianEngagementRate=median(engagement) if engagement else None))
    visibility = [MediaVisibilityPointDTO(day=day, platform=platform, measured=len(ratios),
                                          medianVisibilityRatio=median(ratios))
                  for (day, platform), ratios in sorted(by_day.items())]
    recent = sorted(sent_posts, key=lambda post: post[0], reverse=True)
    if not daily_report:
        recent = recent[:RECENT_EXPERIMENTS]
    experiments = [
        MediaExperimentDTO(day=at.date().isoformat(), platform=str(choices.get("platform", "")),
                           format=str(choices.get("format", "")), topicKind=choices.get("topicKind"),
                           hour=choices.get("hour") if isinstance(choices.get("hour"), int) else None,
                           suggested=row["suggestion_id"] is not None, status=status,
                           visibilityRatio=row["visibility_ratio"] if status == "observed" else None)
        for at, row, choices, status in recent]

    return MediaInsightsDTO(
        start=start.isoformat(), end=end.isoformat(), sources=sources, topics=topics, shown=shown,
        accepted=accepted, dismissed=dismissed, posted=posted, pendingRewards=pending, missingRewards=missing,
        choices=choices_out, visibility=visibility, estimates=[] if daily_report else _estimates(store, team_id),
        experiments=experiments, pastBatches=[] if daily_report else _past_batches(store, team_id))
