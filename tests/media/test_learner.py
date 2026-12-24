from dataclasses import dataclass
from datetime import datetime, timedelta

import pytest

from brindle.media import metrics
from brindle.media.learner import PostFormat, PostingChoices, RewardStatus, learn_from_results, record_choices, score_choices
from brindle.media.topics.sources import LOCAL_TEAM_ID, TopicKind
from brindle.media.types import Platform

from .media_fixtures import Clock, add_delivery, media_store


@dataclass
class MetricsClock:
    at: datetime

    def now(self):
        return self.at


def collect_24h(store, key, posted_at, impressions, *, account_id=None):
    account_id, remote = add_delivery(store, Platform.X, key, posted_at.isoformat(), account_id=account_id)
    collect_snapshot(store, account_id, remote, posted_at, impressions)


def collect_snapshot(store, account_id, remote, posted_at, impressions, *, hours=24, first_24h=False):
    class Reader:
        def read_stats(self, post_ids):
            return [metrics.PostStats(remote, Platform.X, posted_at, impressions=impressions,
                                      likes=8, reposts=2, replies=0, first_24h=first_24h)] if remote in post_ids else []

    clock = MetricsClock(posted_at + timedelta(hours=hours))
    metrics.collect(store, account_id, start=posted_at, end=posted_at + timedelta(seconds=1),
                    reader=Reader(), clock=clock)


def test_learner_normalizes_once_and_keeps_late_stats_pending(media_store):
    now = Clock().now()
    posted_at = now - timedelta(days=1)
    for days, impressions in [(4, 80), (3, 100), (2, 120)]:
        collect_24h(media_store, f"baseline-{days}", now - timedelta(days=days), impressions)
    account, measured = add_delivery(media_store, Platform.X, "measured", posted_at.isoformat())
    _, delayed = add_delivery(media_store, Platform.X, "delayed", posted_at.isoformat())
    _, late = add_delivery(media_store, Platform.X, "late-24h", posted_at.isoformat())
    choices = PostingChoices(TopicKind.EVERGREEN, Platform.X, posted_at.weekday(), 9, PostFormat.TEXT, 100, 0, 0, None)
    for delivery in ["measured", "delayed"]:
        record_choices(media_store, LOCAL_TEAM_ID, delivery, choices)

    collect_snapshot(media_store, account, measured, posted_at, 200)
    reward = media_store.conn.execute(
        "SELECT visibility_ratio, engagement_rate FROM media_learning_rewards WHERE delivery_id = 'measured'",
    ).fetchone()
    assert tuple(reward) == (2, .05)
    score = score_choices(media_store, LOCAL_TEAM_ID, choices)
    collect_snapshot(media_store, account, measured, posted_at, 900, hours=25)
    assert learn_from_results(media_store, LOCAL_TEAM_ID, clock=Clock()) == []
    assert score_choices(media_store, LOCAL_TEAM_ID, choices) == score

    collect_snapshot(media_store, account, delayed, posted_at, 700, hours=30)
    collect_snapshot(media_store, account, late, posted_at, 0, hours=48, first_24h=True)
    rewards = {row["delivery_id"]: row for row in media_store.conn.execute(
        "SELECT * FROM media_learning_rewards WHERE delivery_id IN ('delayed', 'late-24h')",
    )}
    assert rewards["delayed"]["status"] == RewardStatus.PENDING
    assert rewards["late-24h"]["visibility_ratio"] == 0
    assert rewards["late-24h"]["engagement_rate"] is None
    at_deadline = MetricsClock(posted_at + timedelta(hours=72))
    changes = {reward.delivery_id: reward.status for reward in learn_from_results(
        media_store, LOCAL_TEAM_ID, clock=at_deadline,
    )}
    assert changes["delayed"] is RewardStatus.MISSING


@pytest.mark.variant("Backfilled snapshots exercise first-measurement ordering and baseline boundaries in SQL")
def test_backfill_uses_earliest_snapshot_and_same_accounts_trailing_window(media_store):
    sent_at = Clock().now() - timedelta(days=2)
    account, _ = add_delivery(media_store, Platform.X, "target", sent_at.isoformat())
    observations = [(account, "target", sent_at, 24, 200), (account, "target", sent_at, 26, 900)]
    for key, days, hours, count, paused in [
        ("window-start", 30, 24, 40, False),
        ("middle", 3, 24, 100, False),
        ("recent", 1, 26, 160, False),
        ("too-old", 31, 24, 900, False),
        ("other-account", 1, 24, 800, True),
        ("late-lifetime", 2, 27, 700, False),
    ]:
        posted_at = sent_at - timedelta(days=days)
        post_account, _ = add_delivery(media_store, Platform.X, key, posted_at.isoformat(), paused=paused)
        observations.append((post_account, key, posted_at, hours, count))
    media_store.conn.executemany(
        """INSERT INTO media_metrics (account_id, delivery_id, name, value, collected_at)
           VALUES (?, ?, 'impressions', ?, ?)""",
        [(account_id, key, count, (posted_at + timedelta(hours=hours)).isoformat())
         for account_id, key, posted_at, hours, count in observations],
    )
    rewards = {reward.delivery_id: reward for reward in learn_from_results(media_store, LOCAL_TEAM_ID, clock=Clock())}
    assert rewards["target"].measured_at == sent_at + timedelta(days=1)
    assert rewards["target"].visibility_ratio == 2
