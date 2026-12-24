import json
from datetime import date, timedelta

import pytest

from brindle.daemon import routes_media_support
from brindle.media import entry, voice
from brindle.media.drafts import write_drafts
from brindle.media.insights import beta_interval, read_insights
from brindle.media.topics.sources import LOCAL_TEAM_ID
from brindle.media.types import Platform

from .media_fixtures import Clock, Writer, add_account, add_delivery, add_story, assert_media_ok, media_store
from .test_api import api

CHOICES = {"platform": "x", "format": "text", "weekday": 1, "hour": 9, "length": 100, "hashtagCount": 0,
           "mentionCount": 0, "tone": None}


def add_topic(store, team, topic_id="topic", expires=None):
    now = Clock().now().isoformat()
    store.conn.execute(
        "INSERT INTO media_topics VALUES (?, ?, ?, 'SQLite', 'evergreen', '[]', ?, ?, ?)",
        (team, topic_id, topic_id, now, now, expires),
    )


def add_suggestion(store, team, suggestion_id="suggestion", *, topic_id="topic", batch="batch", position=1,
                   shown=True, decision=None):
    now = Clock().now().isoformat()
    store.conn.execute(
        """INSERT INTO media_topic_suggestions
           (team_id, id, topic_id, batch_id, position, choices_json, relevance, score, reason,
            suggested_at, shown_at, decision, decided_at)
           VALUES (?, ?, ?, ?, ?, ?, .9, .9, 'Industry', ?, ?, ?, ?)""",
        (team, suggestion_id, topic_id, batch, position, json.dumps(CHOICES), now, now if shown else None,
         decision, now if decision else None),
    )


def read_local_insights(store, clock=None):
    return read_insights(store, LOCAL_TEAM_ID, start=date(2026, 12, 15), end=date(2026, 12, 16),
                         clock=clock or Clock()).to_json()


@pytest.mark.variant("Accepted suggestions from a different team must not inflate local Insights counts.")
def test_insights_count_only_the_local_teams_suggestions(media_store):
    for team in [LOCAL_TEAM_ID, "other"]:
        add_topic(media_store, team)
        add_suggestion(media_store, team, decision="accepted")

    body = read_local_insights(media_store)
    assert body["shown"] == body["accepted"] == 1


@pytest.mark.variant("Repeated acceptance must be idempotent while conflicting or expired decisions are refused.")
def test_topics_are_served_in_order_and_each_decision_is_saved_once(api, media_store, monkeypatch):
    monkeypatch.setattr(routes_media_support, "SystemClock", Clock)
    add_topic(media_store, LOCAL_TEAM_ID)  # an unexpired seeded topic with no signal stays before the first pass
    add_topic(media_store, LOCAL_TEAM_ID, "lapsed", expires="2026-12-01T00:00:00+00:00")  # an expired one does not
    # Its only signal has expired, but nothing has retired the topic yet and no shortlist is active.
    add_topic(media_store, LOCAL_TEAM_ID, "expired")
    add_signal(media_store, topic_id="expired", external="old", title="Old news",
               expires=(Clock().now() - timedelta(days=1)).isoformat())
    add_suggestion(media_store, LOCAL_TEAM_ID, "second", position=2, shown=False)
    add_suggestion(media_store, LOCAL_TEAM_ID, "first", position=1, shown=False)
    add_suggestion(media_store, LOCAL_TEAM_ID, "stale", topic_id="expired", position=3, shown=False)

    served = api("GET", "/v1/media/topics").json()["suggestions"]
    assert [s["id"] for s in served] == ["first", "second"]
    assert [media_store.conn.execute("SELECT title FROM media_topics WHERE id = ?", (key,)).fetchone()[0]
            for key in ("expired", "lapsed")] == ["", ""]
    assert media_store.conn.execute("SELECT shown_at FROM media_topic_suggestions WHERE id = 'first'").fetchone()[0]

    accept = lambda: api("PUT", "/v1/media/topics/first/decision", json={"decision": "accepted"})
    assert accept().status_code == 200 and accept().status_code == 200
    assert api("PUT", "/v1/media/topics/first/decision", json={"decision": "dismissed"}).status_code == 409
    assert api("PUT", "/v1/media/topics/stale/decision", json={"decision": "accepted"}).status_code == 404
    # An accepted suggestion stays listed so it can be drafted.
    kept = api("GET", "/v1/media/topics").json()["suggestions"]
    assert [(s["id"], s["decision"]) for s in kept] == [("first", "accepted"), ("second", None)]


@pytest.mark.variant("An explicitly empty active shortlist must not resurrect suggestions from an older batch.")
def test_an_empty_active_shortlist_hides_an_older_populated_batch(api, media_store, monkeypatch):
    monkeypatch.setattr(routes_media_support, "SystemClock", Clock)
    add_topic(media_store, LOCAL_TEAM_ID)
    add_suggestion(media_store, LOCAL_TEAM_ID, batch="old", shown=False)
    add_signal(media_store)
    media_store.write_setting(f"topic_shortlist_batch:{LOCAL_TEAM_ID}", "")
    assert api("GET", "/v1/media/topics").json() == {"suggestions": []}


@pytest.mark.variant(
    "A suggestion must disappear from the active shortlist and reject acceptance when its company source turns private."
)
def test_a_suggestion_whose_company_source_was_revoked_is_not_served(api, media_store, monkeypatch):
    monkeypatch.setattr(routes_media_support, "SystemClock", Clock)
    add_story(media_store, "story", "SQLite backups are faster")
    stamp = Clock().now().isoformat()
    add_topic(media_store, LOCAL_TEAM_ID)
    media_store.conn.execute(
        "INSERT INTO media_topic_signals VALUES (?, 'topic', 'github', 'story', 'SQLite', NULL, 'story', ?, ?, NULL)",
        (LOCAL_TEAM_ID, stamp, stamp))
    add_suggestion(media_store, LOCAL_TEAM_ID, shown=False)
    media_store.write_setting(f"topic_shortlist_batch:{LOCAL_TEAM_ID}", "batch")
    assert [s["id"] for s in api("GET", "/v1/media/topics").json()["suggestions"]] == ["suggestion"]

    media_store.conn.execute("UPDATE media_source_items SET visibility = 'private' WHERE id = 'story'")
    assert api("GET", "/v1/media/topics").json() == {"suggestions": []}
    assert api("PUT", "/v1/media/topics/suggestion/decision", json={"decision": "accepted"}).status_code == 404


def test_an_accepted_suggestion_is_drafted_and_the_draft_is_in_the_review(api, media_store, monkeypatch):
    monkeypatch.setattr(routes_media_support, "SystemClock", Clock)
    monkeypatch.setattr(entry, "ModelDraftWriter", lambda store: Writer())
    account = add_account(media_store, Platform.X)
    item = add_story(media_store, "story", "SQLite backups are faster")
    # The runner's ordinary draft for the same source and network is a separate post.
    [ordinary] = write_drafts(media_store, items=[item], accounts=[account], voice=voice.load(media_store),
                              writer=Writer(), clock=Clock())
    assert api("GET", "/v1/media/topics").json() == {"suggestions": []}  # reading discovers the company topic
    add_suggestion(media_store, LOCAL_TEAM_ID, topic_id=media_store.conn.execute("SELECT id FROM media_topics").fetchone()[0])

    draft = lambda: api("POST", "/v1/media/topics/suggestion/draft")
    assert draft().status_code == 404  # only an accepted suggestion is drafted
    assert api("PUT", "/v1/media/topics/suggestion/decision", json={"decision": "accepted"}).status_code == 200
    made = draft()
    assert_media_ok(made)
    assert made.json()["platform"] == "x" and draft().json()["id"] == made.json()["id"]
    stories = api("GET", "/v1/media/review").json()["stories"]
    assert sorted([v["draftId"] for v in story["versions"]] for story in stories) == sorted([[ordinary.id], [made.json()["id"]]])


def test_an_accepted_suggestion_explains_an_omission(api, media_store, monkeypatch):
    monkeypatch.setattr(routes_media_support, "SystemClock", Clock)
    monkeypatch.setattr(entry, "ModelDraftWriter", lambda store: Writer("界" * 141 + "."))
    add_account(media_store, Platform.X)
    add_story(media_store, "story", "SQLite backups are faster.")
    assert_media_ok(api("GET", "/v1/media/topics"))
    topic_id = media_store.conn.execute("SELECT id FROM media_topics").fetchone()[0]
    add_suggestion(media_store, LOCAL_TEAM_ID, topic_id=topic_id)
    assert_media_ok(api("PUT", "/v1/media/topics/suggestion/decision", json={"decision": "accepted"}))

    response = api("POST", "/v1/media/topics/suggestion/draft")
    omission, = api("GET", "/v1/media/review").json()["omissions"]

    assert response.status_code == 409
    assert response.json()["error"] == {"code": "media_target_omitted", "message": omission["reason"]}


def test_insights_list_earlier_shortlists_but_not_the_one_on_today(media_store):
    add_topic(media_store, LOCAL_TEAM_ID)
    add_signal(media_store)
    # An expired seed with no signal, in an earlier batch, is scrubbed once a shortlist exists.
    add_topic(media_store, LOCAL_TEAM_ID, "lapsed", expires="2026-12-01T00:00:00+00:00")
    add_suggestion(media_store, LOCAL_TEAM_ID, "old", batch="old", decision="dismissed")
    add_suggestion(media_store, LOCAL_TEAM_ID, "lapsed", batch="old", topic_id="lapsed", position=2)
    add_suggestion(media_store, LOCAL_TEAM_ID, "new", batch="new", shown=False)
    media_store.write_setting(f"topic_shortlist_batch:{LOCAL_TEAM_ID}", "new")
    [past] = read_local_insights(media_store)["pastBatches"]
    assert past["id"] == "old"
    assert past["suggestions"] == [{"title": "SQLite", "platform": "x", "format": "text", "decision": "dismissed"},
                                   {"title": "", "platform": "x", "format": "text", "decision": None}]


class Moving:
    def __init__(self):
        self.at = Clock().now()

    def now(self):
        return self.at


def add_signal(store, *, source_item_id=None, expires=None, fetched=None, topic_id="topic", external="ext",
               title="SQLite"):
    stamp = fetched or Clock().now().isoformat()
    store.conn.execute(
        "INSERT INTO media_topic_signals VALUES (?, ?, 'github', ?, ?, 'https://example.test/' || ?, ?, ?, ?, ?)",
        (LOCAL_TEAM_ID, topic_id, external, title, external, source_item_id, stamp, stamp, expires))


@pytest.mark.variant(
    "Reading Insights must leave observation time alone and purge the discovery signal when its source turns private."
)
def test_insights_revalidate_discovery_before_naming_topics_and_do_not_observe(media_store):
    clock = Moving()
    add_story(media_store, "story", "SQLite backups are faster")
    stamp = clock.now().isoformat()
    add_topic(media_store, LOCAL_TEAM_ID)
    add_signal(media_store, source_item_id="story", fetched=stamp)

    # No shortlist has been made yet: discovery alone is enough to be revalidated.
    clock.at += timedelta(hours=1)
    body = read_local_insights(media_store, clock)
    assert [t["title"] for t in body["topics"]] == ["SQLite"]
    assert body["sources"] == [{"source": "github", "topics": 1}]
    assert media_store.conn.execute("SELECT fetched_at FROM media_topic_signals").fetchone()[0] == stamp

    media_store.conn.execute("UPDATE media_source_items SET visibility = 'private' WHERE id = 'story'")
    body = read_local_insights(media_store, clock)
    assert body["topics"] == [] and body["sources"] == []
    assert media_store.conn.execute("SELECT COUNT(*) FROM media_topic_signals").fetchone()[0] == 0


@pytest.mark.variant(
    "An expired signal retained for history must be purged if its still-public source revokes permission to quote."
)
def test_an_expired_discovery_is_dropped_when_its_public_source_withdraws_quote_permission(media_store):
    clock = Moving()
    add_story(media_store, "story", "SQLite backups are faster")
    add_topic(media_store, LOCAL_TEAM_ID)
    add_signal(media_store, source_item_id="story", expires=(clock.now() + timedelta(hours=1)).isoformat())

    clock.at += timedelta(hours=2)
    assert read_local_insights(media_store, clock)["sources"] == [{"source": "github", "topics": 1}]  # ordinary expiry is kept

    # Quoting now waits for a release that has not happened (the fixture's stand-in rules honour this mode).
    rule = {"text": "after 3.0", "mode": "after_event", "unlock": {"kind": "release_published", "ref": "3.0"}}
    media_store.conn.execute("UPDATE media_sources SET rule_json = ? WHERE id = 'story'", (json.dumps(rule),))
    assert read_local_insights(media_store, clock)["sources"] == []


@pytest.mark.variant(
    "Expiring a topic must clear its title and shortlist entry while preserving historical decisions and post attribution."
)
def test_a_topic_that_expires_keeps_its_suggestions_decisions_and_posts(api, media_store, monkeypatch):
    clock = Moving()
    monkeypatch.setattr(routes_media_support, "SystemClock", lambda: clock)
    stamp = clock.now().isoformat()
    expires = (clock.now() + timedelta(days=1)).isoformat()
    add_topic(media_store, LOCAL_TEAM_ID, expires=expires)
    add_signal(media_store, expires=expires)
    add_suggestion(media_store, LOCAL_TEAM_ID, decision="accepted")
    add_delivery(media_store, Platform.X, "post", stamp)
    media_store.conn.execute("INSERT INTO media_learning_choices VALUES ('post', ?, 'suggestion', ?)",
                             (LOCAL_TEAM_ID, json.dumps(CHOICES)))
    media_store.write_setting(f"topic_shortlist_batch:{LOCAL_TEAM_ID}", "batch")

    def read():
        topics = api("GET", "/v1/media/topics").json()["suggestions"]
        body = read_local_insights(media_store, clock)
        return topics, body

    _, before = read()
    assert (before["shown"], before["accepted"], before["posted"]) == (1, 1, 1)
    assert [t["title"] for t in before["topics"]] == ["SQLite"]

    clock.at += timedelta(days=2)
    topics, after = read()
    assert topics == [] and after["topics"] == []
    for key in ("sources", "shown", "accepted", "dismissed", "posted"):
        assert after[key] == before[key]
    assert media_store.conn.execute(
        "SELECT suggestion_id FROM media_learning_choices WHERE delivery_id = 'post'").fetchone()[0] == "suggestion"
    assert media_store.conn.execute("SELECT title FROM media_topics").fetchone()[0] == ""


def test_insights_report_measured_visibility_by_network_with_the_learners_uncertainty(media_store):
    add_topic(media_store, LOCAL_TEAM_ID)
    add_suggestion(media_store, LOCAL_TEAM_ID)
    stamp = Clock().now().isoformat()
    posts = [("a", "thread", "observed", 2.0), ("b", "thread", "observed", 1.0), ("c", "text", "pending", None),
             ("d", "text", "missing", None)]
    for key, fmt, status, ratio in posts:
        add_delivery(media_store, Platform.X, key, stamp)
        media_store.conn.execute(
            "INSERT INTO media_learning_choices VALUES (?, ?, ?, ?)",
            (key, LOCAL_TEAM_ID, "suggestion" if key == "a" else None, json.dumps({**CHOICES, "format": fmt})))
        media_store.conn.execute(
            "INSERT INTO media_learning_rewards VALUES (?, ?, ?, NULL, NULL, ?, NULL)", (key, status, stamp, ratio))
    media_store.conn.execute("INSERT INTO media_learning_arms VALUES (?, 'format', 'thread', 2, 0)", (LOCAL_TEAM_ID,))
    media_store.conn.execute("INSERT INTO media_learning_arms VALUES (?, 'tone', 'warm', 3, 0)", (LOCAL_TEAM_ID,))

    body = read_local_insights(media_store)
    assert body["pendingRewards"] == body["missingRewards"] == 1
    assert body["shown"] == body["posted"] == 1
    assert {"feature": "format", "bucket": "thread", "measured": 2, "wins": 1, "losses": 1, "medianVisibilityRatio": 1.5,
            "medianEngagementRate": None} in body["choices"]
    assert body["visibility"] == [{"day": "2026-12-15", "platform": "x", "measured": 2, "medianVisibilityRatio": 1.5}]
    (estimate,) = body["estimates"]
    assert estimate["low"] < estimate["mean"] < estimate["high"] and estimate["wins"] == 2
    assert [e["suggested"] for e in body["experiments"]].count(True) == 1


@pytest.mark.variant("Balanced observations must narrow the uncertainty band compared with the unobserved prior.")
def test_beta_interval_narrows_as_results_arrive():
    mean, low, high = beta_interval(0, 0)
    assert mean == 0.5 and abs(low - 0.1355) < 0.002 and abs(high - 0.8645) < 0.002
    assert beta_interval(40, 40)[2] - beta_interval(40, 40)[1] < high - low
