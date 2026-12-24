import json
from datetime import timedelta
from hashlib import sha256
from types import SimpleNamespace

import pytest

from brindle import active_ping, config, usage_events
from brindle.daemon.routes_media_insights import get_insights_settings, put_insights_settings
from brindle.media import entry, insights_report
from brindle.media.topics.sources import LOCAL_TEAM_ID
from brindle.media.topics.storage import refresh_topics
from brindle.media.types import Platform

from .media_fixtures import Clock, add_delivery, add_story, media_store
from .test_insights_api import CHOICES, add_signal, add_suggestion, add_topic


@pytest.fixture
def telemetry(brindle_home, monkeypatch):
    install = "a3" * 16
    day = Clock().now().date().isoformat()
    config._replace_json(active_ping._state_path(), {
        "install": install, "install_created": day, active_ping.PING_OK: install,
    })
    monkeypatch.setattr(active_ping, "_today", lambda: day)
    monkeypatch.setattr(active_ping, "_base", lambda: "https://telemetry.example.test")
    monkeypatch.setattr(active_ping, "_snapshot_repos", lambda *args, **kwargs: None)
    monkeypatch.setattr(active_ping, "_may_send", lambda app: True)
    monkeypatch.setattr(active_ping, "_notice_current", lambda state: True)
    monkeypatch.setattr(usage_events, "user_allows", lambda: True)
    sent = []

    def post(route, body, *, allowed, **kwargs):
        if not allowed():
            raise active_ping._Held
        sent.append((route, json.loads(json.dumps(body))))
        return 204

    monkeypatch.setattr(active_ping, "post", post)
    return install, sent


def test_staff_report_uses_only_contract_fields_for_each_day(media_store, telemetry, monkeypatch):
    monkeypatch.setattr(entry, "run_once", lambda *args, **kwargs: entry.RunResult(ran=True))
    monkeypatch.setattr(entry.email_runner, "run", lambda *args: [])
    monkeypatch.setattr(entry.digest, "deliver_weekly", lambda *args: None)
    install, sent = telemetry
    clock = Clock()
    team = LOCAL_TEAM_ID
    title = "Private topic title"
    post = "Private post text https://example.test @private-handle"
    stamp = clock.now().isoformat()
    yesterday = clock.now() - timedelta(days=1)
    add_story(media_store, "story", title)
    add_topic(media_store, team)
    media_store.conn.execute("UPDATE media_topics SET title = ? WHERE team_id = ?", (title, team))
    add_signal(media_store, source_item_id="story", external="story", title=title, fetched=yesterday.isoformat())
    add_suggestion(media_store, team, decision="accepted")
    media_store.conn.execute("UPDATE media_topic_suggestions SET shown_at = ?", (yesterday.isoformat(),))
    add_delivery(media_store, Platform.X, post, stamp)
    add_delivery(media_store, Platform.X, "invalid", stamp)
    media_store.conn.executemany("INSERT INTO media_learning_choices VALUES (?, ?, ?, ?)", [
        (post, team, "suggestion", json.dumps({**CHOICES, "topicKind": "evergreen"})),
        ("invalid", team, None, json.dumps({**CHOICES, "topicKind": title, "format": post})),
    ])
    media_store.conn.execute(
        "INSERT INTO media_learning_rewards VALUES (?, 'observed', ?, NULL, NULL, 1.5, NULL)", (post, stamp))
    media_store.conn.executemany("INSERT INTO media_learning_arms VALUES (?, ?, ?, ?, ?)", [
        (team, "hashtag_count", "0", 2, 1),
        (team, "format", post, 1, 0),
        (team, "tone", title, 1, 0),
    ])

    assert entry.tick(media_store, clock).ran
    expected = {
        "v": 1,
        "install": install,
        "team": sha256(f"{install}\0{team}".encode()).hexdigest(),
        "day": clock.now().date().isoformat(),
        "suggestions": {"shown": 0, "accepted": 1, "dismissed": 0, "posted": 1},
        "sources": {"company": 0, "hn": 0, "gdelt": 0, "bluesky": 0},
        "visibility": [{"network": "x", "posts": 1, "median_ratio": 1.5}],
        "choices": [
            {"feature": feature, "bucket": bucket, "wins": 1, "losses": 0}
            for feature, bucket in [("format", "text"), ("hashtags", "0"), ("hour", "09"),
                                    ("length", "100–199"), ("platform", "x"), ("topic_kind", "evergreen"),
                                    ("weekday", "Tue")]
        ],
        "results": [
            {"network": "x", "format": "text", "topic_kind": "evergreen", "hour": 9,
             "from_suggestion": True, "ratio": 1.5},
        ],
    }
    assert sent[0] == ("/media-insights", expected)
    rows = {body["day"]: body for _, body in sent}
    assert rows[yesterday.date().isoformat()]["suggestions"] == {"shown": 1, "accepted": 0, "dismissed": 0, "posted": 0}
    assert rows[yesterday.date().isoformat()]["sources"]["company"] == 1
    assert all(private not in json.dumps(sent) for private in (title, post, "@private-handle"))

    sent.clear()
    refresh_topics(media_store, team, [], clock.now())
    entry.tick(media_store, clock)
    expected["sources"]["company"] = 1
    assert sent == [("/media-insights", expected)]


@pytest.fixture
def customer_reporting(monkeypatch):
    """Exercise the reporting consent rules in isolation from Media access."""
    monkeypatch.setattr(insights_report, "debuglog", SimpleNamespace(staff=lambda: False))


@pytest.mark.variant("An installation with no consent record must send no customer Insights report.")
def test_customer_install_sends_no_report_by_default(media_store, telemetry, customer_reporting):
    insights_report.send(media_store, LOCAL_TEAM_ID, Clock())
    assert telemetry[1] == []


@pytest.mark.variant("One team's opt-in must not authorize reporting for another team on the same installation.")
def test_customer_opt_in_sends_only_for_the_team_that_consented(media_store, telemetry, customer_reporting):
    clock = Clock()
    put_insights_settings(media_store, clock, {}, {"share_anonymous_results": True})

    assert not insights_report.send(media_store, "other-team", clock)
    assert telemetry[1] == []
    assert insights_report.send(media_store, LOCAL_TEAM_ID, clock)
    assert telemetry[1]


def test_customer_opt_out_holds_report_waiting_for_dispatch(media_store, telemetry, customer_reporting, monkeypatch):
    clock = Clock()
    put_insights_settings(media_store, clock, {}, {"share_anonymous_results": True})
    assert insights_report.send(media_store, LOCAL_TEAM_ID, clock)
    _, sent = telemetry
    sent.clear()
    add_topic(media_store, LOCAL_TEAM_ID)
    add_suggestion(media_store, LOCAL_TEAM_ID, decision="accepted")
    post = active_ping.post

    def opt_out_before_dispatch(route, body, **kwargs):
        put_insights_settings(media_store, clock, {}, {"share_anonymous_results": False})
        return post(route, body, **kwargs)

    monkeypatch.setattr(active_ping, "post", opt_out_before_dispatch)
    assert not insights_report.send(media_store, LOCAL_TEAM_ID, clock)
    assert not get_insights_settings(media_store, clock, {}, {})["share_anonymous_results"]
    assert not insights_report.send(media_store, LOCAL_TEAM_ID, clock)
    assert sent == []


@pytest.mark.variant(
    "Late measurements must replace the report for the publication day without resending unchanged days or duplicating totals."
)
def test_late_result_replaces_its_publication_day_without_double_counting(media_store, telemetry):
    _, sent = telemetry
    clock = Clock()
    today = clock.now()
    post_day = today - timedelta(days=3)
    other_day = today - timedelta(days=1)
    team = LOCAL_TEAM_ID
    conn = media_store.conn
    choices = json.dumps({**CHOICES, "topicKind": "evergreen"})
    for post, published in [("late", post_day), ("other", other_day)]:
        add_delivery(media_store, Platform.X, post, published.isoformat())
        conn.execute("INSERT INTO media_learning_choices VALUES (?, ?, NULL, ?)", (post, team, choices))
    conn.execute("INSERT INTO media_learning_rewards VALUES ('other', 'observed', ?, NULL, NULL, .5, NULL)",
                 (today.isoformat(),))
    conn.execute("INSERT INTO media_learning_arms VALUES (?, 'format', 'text', 0, 1)", (team,))

    insights_report.send(media_store, team, clock)
    rows = {body["day"]: body for _, body in sent}
    post_key = post_day.date().isoformat()
    assert rows[post_key]["results"][0]["ratio"] is None
    sent.clear()

    conn.execute("INSERT INTO media_learning_rewards VALUES ('late', 'observed', ?, NULL, NULL, 1.5, NULL)",
                 (today.isoformat(),))
    conn.execute("UPDATE media_learning_arms SET wins = 1 WHERE team_id = ?", (team,))
    insights_report.send(media_store, team, clock)
    [(_, updated)] = sent
    assert updated["day"] == post_key
    assert updated["results"][0]["ratio"] == updated["visibility"][0]["median_ratio"] == 1.5
    rows[post_key] = updated

    formats = [choice for row in rows.values() for choice in row["choices"] if choice["feature"] == "format"]
    assert sum(row["wins"] for row in formats) == sum(row["losses"] for row in formats) == 1
    assert sum(point["posts"] for row in rows.values() for point in row["visibility"]) == 2

    sent.clear()
    insights_report.send(media_store, team, clock)
    assert not sent
