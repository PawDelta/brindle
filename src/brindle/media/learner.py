"""Learn which posting choices beat a live account's normal visibility."""

import json
import re
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from random import Random
from sqlite3 import Connection, Row
from statistics import mean, median
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from brindle.media import networks
from brindle.media.clock import Clock
from brindle.media.sources import utc
from brindle.media.store import MediaStore
from brindle.media.topics.sources import LOCAL_TEAM_ID, TopicKind
from brindle.media.types import Platform


class PostFormat(StrEnum):
    TEXT = "text"
    IMAGE = "image"
    VIDEO = "video"
    THREAD = "thread"
    LINK = "link"


@dataclass(frozen=True)
class PostingChoices:
    topic_kind: TopicKind
    platform: Platform
    weekday: int  # Monday is 0, in the account's posting timezone.
    hour: int
    format: PostFormat
    length: int
    hashtag_count: int
    mention_count: int
    tone: str | None


class RewardStatus(StrEnum):
    PENDING = "pending"
    OBSERVED = "observed"
    MISSING = "missing"


@dataclass(frozen=True)
class Reward:
    delivery_id: str
    status: RewardStatus
    measured_at: datetime | None = None
    impressions: int | None = None
    baseline_impressions: float | None = None
    visibility_ratio: float | None = None
    engagement_rate: float | None = None


_LIVE_POST = """q.state = 'sent' AND q.kind IN ('post', 'thread')
                AND q.dry_run = 0 AND q.remote_id IS NOT NULL AND q.sent_at IS NOT NULL"""
_CHOICE_ROWS = f"""
    SELECT q.id, q.kind, q.sent_at, a.platform, a.timezone,
           coalesce(q.text, d.text) AS text, d.media_json, d.topic_kind, s.id AS suggestion_id
    FROM media_deliveries q
    JOIN media_accounts a ON a.id = q.account_id
    JOIN media_drafts d ON d.id = q.draft_id AND d.revision = q.revision
    LEFT JOIN media_topic_suggestions s ON s.team_id = ? AND s.id = d.topic_suggestion_id
        AND s.decision = 'accepted' AND julianday(s.decided_at) <= julianday(q.sent_at)
    LEFT JOIN media_learning_choices c ON c.delivery_id = q.id
    WHERE {_LIVE_POST} AND c.delivery_id IS NULL
"""
_MEASUREMENT_DEADLINE = timedelta(hours=72)
_WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
_HASHTAG = re.compile(r"(?<![\w#])#\w+")
_MENTION = re.compile(r"(?<![\w@])@\w+")


def extract_choices(*, topic_kind: TopicKind, platform: Platform, posted_at: datetime, text: str,
                    is_thread: bool = False, media_kinds: tuple[str, ...] = (),
                    tone: str | None = None) -> PostingChoices:
    """Extract features from the sent content and its account-local publication time."""
    if is_thread:
        fmt = PostFormat.THREAD
    elif "video" in media_kinds:
        fmt = PostFormat.VIDEO
    elif "image" in media_kinds:
        fmt = PostFormat.IMAGE
    else:
        fmt = PostFormat.LINK if networks._URL.search(text) else PostFormat.TEXT
    plain = networks._URL.sub(" ", text)
    return PostingChoices(topic_kind, platform, posted_at.weekday(), posted_at.hour, fmt, len(text),
                          len(_HASHTAG.findall(plain)), len(_MENTION.findall(plain)), tone)


def _insert_choices(conn: Connection, team_id: str, delivery_id: str, choices: PostingChoices,
                    suggestion_id: str | None) -> None:
    conn.execute(
        """INSERT INTO media_learning_choices (delivery_id, team_id, suggestion_id, choices_json)
           VALUES (?, ?, ?, ?) ON CONFLICT(delivery_id) DO NOTHING""",
        (delivery_id, team_id, suggestion_id, json.dumps(asdict(choices))),
    )


def record_choices(store: MediaStore, team_id: str, delivery_id: str, choices: PostingChoices,
                   *, suggestion_id: str | None = None) -> None:
    """Record actual choices for the sent revision, at most once per delivery."""
    if not store.switched_on() or not store.exists():
        return
    with store.transaction() as conn:
        if not store.switched_on():
            return
        if conn.execute(
            f"""SELECT 1 FROM media_deliveries q JOIN media_accounts a ON a.id = q.account_id
                WHERE {_LIVE_POST} AND q.id = ? AND a.platform = ?""",
            (delivery_id, choices.platform.value),
        ).fetchone():
            _insert_choices(conn, team_id, delivery_id, choices, suggestion_id)


def snapshot_sent_choices(conn: Connection, delivery_id: str) -> None:
    """Snapshot the published revision in the transaction that records its receipt."""
    rows = conn.execute(_CHOICE_ROWS + " AND q.id = ?", (LOCAL_TEAM_ID, delivery_id)).fetchall()
    _snapshot_choices(conn, rows)


def _snapshot_choices(conn: Connection, rows: list[Row]) -> None:
    for row in rows:
        platform = Platform(row["platform"])
        sent_at = utc(datetime.fromisoformat(row["sent_at"]))
        local = sent_at
        if row["timezone"]:
            try:
                local = sent_at.astimezone(ZoneInfo(row["timezone"]))
            except (ValueError, ZoneInfoNotFoundError):
                pass
        voice = conn.execute(
            """SELECT data_json FROM media_voice WHERE julianday(created_at) <= julianday(?)
               ORDER BY version DESC LIMIT 1""",
            (sent_at.isoformat(),),
        ).fetchone()
        voice_data = json.loads(voice["data_json"]) if voice else {}
        tone = voice_data.get("platform_tone", {}).get(platform.value, voice_data.get("tone")) or None
        choices = extract_choices(
            topic_kind=TopicKind(row["topic_kind"]) if row["topic_kind"] else TopicKind.EVERGREEN,
            platform=platform, posted_at=local, text=row["text"],
            is_thread=row["kind"] == "thread", media_kinds=tuple(item[0] for item in json.loads(row["media_json"])),
            tone=tone,
        )
        _insert_choices(conn, LOCAL_TEAM_ID, row["id"], choices, row["suggestion_id"])


def learn_from_results(store: MediaStore, team_id: str, *, clock: Clock) -> list[Reward]:
    """Consume persisted metrics, returning changed rewards and applying each observed reward once."""
    if not store.switched_on() or not store.exists():
        return []
    with store.transaction() as conn:
        return ingest_results(conn, team_id, now=clock.now()) if store.switched_on() else []


def ingest_results(conn: Connection, team_id: str, *, now: datetime,
                   account_id: str | None = None) -> list[Reward]:
    """Apply collected snapshots within the caller's transaction."""
    now = utc(now)
    account_filter, params = (" AND q.account_id = ?", (account_id,)) if account_id is not None else ("", ())
    if team_id == LOCAL_TEAM_ID:
        _snapshot_choices(conn, conn.execute(
            _CHOICE_ROWS + account_filter + " AND julianday(q.sent_at) <= julianday(?)",
            (team_id, *params, now.isoformat()),
        ).fetchall())
    rows = conn.execute(
        f"""SELECT q.id, q.sent_at, q.account_id, a.platform, c.choices_json, r.status
            FROM media_learning_choices c JOIN media_deliveries q ON q.id = c.delivery_id
            JOIN media_accounts a ON a.id = q.account_id
            LEFT JOIN media_learning_rewards r ON r.delivery_id = c.delivery_id
            WHERE {_LIVE_POST} AND c.team_id = ? AND (r.status IS NULL OR r.status = 'pending')
              AND julianday(q.sent_at) <= julianday(?) {account_filter}""",
        (team_id, now.isoformat(), *params),
    ).fetchall()
    changed = []
    for row in rows:
        reward = _reward(conn, row, now)
        if reward.status == row["status"]:
            continue
        conn.execute(
            """INSERT INTO media_learning_rewards
                   (delivery_id, status, measured_at, impressions, baseline_impressions, visibility_ratio, engagement_rate)
               VALUES (?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(delivery_id) DO UPDATE SET status = excluded.status, measured_at = excluded.measured_at,
                   impressions = excluded.impressions, baseline_impressions = excluded.baseline_impressions,
                   visibility_ratio = excluded.visibility_ratio, engagement_rate = excluded.engagement_rate""",
            (reward.delivery_id, reward.status.value, reward.measured_at.isoformat() if reward.measured_at else None,
             reward.impressions, reward.baseline_impressions, reward.visibility_ratio, reward.engagement_rate),
        )
        if reward.visibility_ratio is not None:
            win = int(reward.visibility_ratio > 1)
            buckets = _buckets(PostingChoices(**json.loads(row["choices_json"])))
            conn.executemany(
                """INSERT INTO media_learning_arms (team_id, feature, bucket, wins, losses) VALUES (?, ?, ?, ?, ?)
                   ON CONFLICT(team_id, feature, bucket) DO UPDATE
                   SET wins = wins + excluded.wins, losses = losses + excluded.losses""",
                [(team_id, feature, bucket, win, 1 - win) for feature, bucket in buckets.items()],
            )
        changed.append(reward)
    return changed


def _reward(conn: Connection, row: Row, now: datetime) -> Reward:
    delivery_id = row["id"]
    sent_at = utc(datetime.fromisoformat(row["sent_at"]))
    age = now - sent_at
    fallback = RewardStatus.MISSING if age >= _MEASUREMENT_DEADLINE else RewardStatus.PENDING
    if age < timedelta(days=1) or row["platform"] in (Platform.BLUESKY.value, Platform.YOUTUBE.value):
        return Reward(delivery_id, fallback)
    snapshots = conn.execute(
        f"""WITH eligible AS (
                SELECT q.id, m.collected_at, m.first_24h, m.value,
                       ROW_NUMBER() OVER (
                           PARTITION BY q.id ORDER BY julianday(m.collected_at), m.id
                       ) AS first
                FROM media_deliveries q
                JOIN media_metrics m ON m.delivery_id = q.id AND m.account_id = q.account_id
                WHERE {_LIVE_POST} AND q.account_id = ? AND m.name = 'impressions' AND m.value >= 0
                  AND julianday(q.sent_at) >= julianday(?)
                  AND (q.id = ? OR julianday(q.sent_at) < julianday(?))
                  AND julianday(m.collected_at) <= julianday(?)
                  AND julianday(m.collected_at) >= julianday(q.sent_at, '+24 hours')
                  AND (julianday(m.collected_at) <= julianday(q.sent_at, '+26 hours')
                       OR (m.first_24h = 1 AND julianday(m.collected_at) <= julianday(q.sent_at, '+72 hours')))
            )
            SELECT id, collected_at, first_24h, value FROM eligible WHERE first = 1""",
        (row["account_id"], (sent_at - timedelta(days=30)).isoformat(), delivery_id, sent_at.isoformat(),
         now.isoformat()),
    ).fetchall()
    observation = next((item for item in snapshots if item["id"] == delivery_id), None)
    prior = [item["value"] for item in snapshots if item["id"] != delivery_id]
    baseline = median(prior) if len(prior) >= 3 else 0
    if observation is None or baseline <= 0:
        return Reward(delivery_id, fallback)
    impressions = int(observation["value"])
    engagement = None
    if impressions > 0:
        counts = conn.execute(
            """SELECT name, value FROM media_metrics WHERE account_id = ? AND delivery_id = ?
               AND collected_at = ? AND first_24h = ? AND name IN ('likes', 'replies', 'reposts')
               ORDER BY id DESC""",
            (row["account_id"], delivery_id, observation["collected_at"], observation["first_24h"]),
        )
        by_name = dict(counts)
        if len(by_name) == 3 and all(value is not None and value >= 0 for value in by_name.values()):
            engagement = sum(by_name.values()) / impressions
    return Reward(delivery_id, RewardStatus.OBSERVED, datetime.fromisoformat(observation["collected_at"]),
                  impressions, baseline, impressions / baseline, engagement)


def _buckets(choices: PostingChoices) -> dict[str, str]:
    # These display bands match the tracked features in Media Insights.
    return {
        "topic_kind": str(choices.topic_kind),
        "platform": Platform(choices.platform).value,
        "weekday": _WEEKDAYS[choices.weekday],
        "hour": f"{choices.hour:02d}",
        "format": str(choices.format),
        "length": ("under 100" if choices.length < 100 else "100–199" if choices.length < 200
                   else "200–279" if choices.length < 280 else "280+"),
        "hashtag_count": str(choices.hashtag_count) if choices.hashtag_count < 3 else "3+",
        "mention_count": str(choices.mention_count) if choices.mention_count < 3 else "3+",
        "tone": " ".join(choices.tone.casefold().split()) if choices.tone else "",
    }


def score_choices(store: MediaStore, team_id: str, choices: PostingChoices, *,
                  rng: Random | None = None) -> float:
    """Return a score in [0, 1]; without an RNG, use the posterior mean."""
    buckets = _buckets(choices)
    counts = {}
    if store.switched_on() and store.exists():
        values = ", ".join("(?, ?)" for _ in buckets)
        rows = store.conn.execute(
            f"""WITH requested(feature, bucket) AS (VALUES {values})
                SELECT a.feature, a.bucket, a.wins, a.losses FROM requested r
                JOIN media_learning_arms a ON a.feature = r.feature AND a.bucket = r.bucket
                WHERE a.team_id = ?""",
            (*(value for pair in buckets.items() for value in pair), team_id),
        )
        counts = {(row["feature"], row["bucket"]): (row["wins"], row["losses"]) for row in rows}
    scores = []
    for arm in buckets.items():
        wins, losses = counts.get(arm, (0, 0))
        alpha, beta = 2 + wins, 2 + losses
        scores.append(rng.betavariate(alpha, beta) if rng is not None else alpha / (alpha + beta))
    return mean(scores)
