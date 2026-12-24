from dataclasses import replace
from datetime import timedelta
from random import Random

from brindle.media.learner import PostFormat, PostingChoices
from brindle.media.topics.ranking import CompanyContext, TopicOption, rank_topics
from brindle.media.topics.sources import LOCAL_TEAM_ID, Topic, TopicKind, TopicSignal
from brindle.media.types import Platform

from .media_fixtures import Clock, add_delivery, media_store
from .test_learner import collect_24h, collect_snapshot


def test_collected_results_promote_a_topic_with_better_posting_choices(media_store):
    clock = Clock()
    now = clock.now()
    company = CompanyContext(industry_terms=("sqlite",))
    signal = TopicSignal("company", "backup", "SQLite backups", "https://example.test/backups")
    first = Topic("a", signal.title, TopicKind.TRENDING, ("sqlite",), (signal,), now, now)
    other_signal = replace(signal, external_id="restore", title="SQLite restores", url="https://example.test/restores")
    second = replace(first, id="b", title=other_signal.title, signals=(other_signal,))
    posted_at = now - timedelta(days=1)
    text = "Try #sqlite with @team https://example.test/restores#backup"
    choices = PostingChoices(first.kind, Platform.X, posted_at.weekday(), 4, PostFormat.TEXT, len(text), 1, 1, None)
    link = replace(choices, format=PostFormat.LINK)
    options = [TopicOption(first, choices), TopicOption(second, link)]
    before = rank_topics(media_store, LOCAL_TEAM_ID, options, company=company, clock=clock)
    assert before[0].option.topic.id == first.id

    for days in [4, 3, 2]:
        collect_24h(media_store, f"baseline-{days}", now - timedelta(days=days), 100)
    account, remote = add_delivery(media_store, Platform.X, "link-post", posted_at.isoformat())
    media_store.conn.execute("UPDATE media_accounts SET timezone = 'America/New_York' WHERE id = ?", (account,))
    media_store.conn.execute("UPDATE media_drafts SET topic_kind = ? WHERE id = 'link-post'", (second.kind.value,))
    media_store.conn.execute("UPDATE media_deliveries SET text = ? WHERE id = 'link-post'", (text,))
    collect_snapshot(media_store, account, remote, posted_at, 300)

    after = rank_topics(media_store, LOCAL_TEAM_ID, options, company=company, clock=clock)
    assert after[0].option.topic.id == second.id
    assert dict(media_store.conn.execute("SELECT feature, bucket FROM media_learning_arms WHERE wins = 1")) == {
        "topic_kind": first.kind.value, "platform": "x", "weekday": "Mon", "hour": "04",
        "format": link.format.value, "length": "under 100", "hashtag_count": "1", "mention_count": "1", "tone": "",
    }

    expired = replace(first, id="expired", expires_at=now)
    infeasible = TopicOption(replace(first, id="infeasible"), replace(choices, platform=Platform.YOUTUBE))
    explored = rank_topics(media_store, LOCAL_TEAM_ID, [*options, TopicOption(expired, choices), infeasible],
                           company=company, clock=clock, rng=Random(7))
    assert {item.option.topic.id for item in explored} == {first.id, second.id}
