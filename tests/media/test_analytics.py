"""Insights as analytics: the range against the equal period before it, what was measured of each post, and takeaways."""

import sqlite3
from datetime import datetime, time, timedelta

import pytest

from brindle.daemon import routes_media_support
from brindle.media import metrics
from brindle.media.analytics import read_analytics
from brindle.media.topics.sources import LOCAL_TEAM_ID
from brindle.media.types import Platform
from brindle.service.errors import ServiceError

from .media_fixtures import Clock, add_delivery, add_story, media_store  # noqa: F401
from .test_api import api  # noqa: F401
from .test_insights_api import add_suggestion, add_topic


def day_at(days_back, hour=10):
    """A local time that many days before today, as a post's sent time."""
    today = Clock().now().astimezone().date()
    return datetime.combine(today - timedelta(days=days_back), time(hour)).astimezone()


def post(store, ref, when, *, platform=Platform.X, impressions=None, likes=None, fmt="text"):
    """A live post that went out at ``when``, with whichever metrics are given."""
    account_id, _ = add_delivery(store, platform, ref, when.isoformat())
    if fmt == "image":
        store.conn.execute("UPDATE media_drafts SET media_json = ? WHERE id = ?",
                           ('[["image", "https://example.com/p.png"]]', ref))
    elif fmt == "video":
        store.conn.execute("UPDATE media_drafts SET media_json = ? WHERE id = ?",
                           ('[["video", "https://example.com/v.mp4"]]', ref))
    elif fmt == "link":
        store.conn.execute("UPDATE media_drafts SET text = 'Read https://example.com/a' WHERE id = ?", (ref,))
    for name, value in (("impressions", impressions), ("likes", likes)):
        if value is not None:
            store.conn.execute(
                "INSERT INTO media_metrics (account_id, delivery_id, name, value, collected_at) VALUES (?, ?, ?, ?, ?)",
                (account_id, ref, name, value, Clock().now().isoformat()),
            )


def run(store, days=7, platform=None):
    today = Clock().now().astimezone().date()
    return read_analytics(store, today - timedelta(days=days - 1), today, platform, now=Clock().now())


@pytest.mark.variant("a measure nothing collected stays null, not zero")
def test_analytics_puts_each_post_in_its_period_and_leaves_unknown_measures_null(media_store):  # noqa: F811
    post(media_store, "now", day_at(1), impressions=120, likes=4)
    post(media_store, "before", day_at(9), platform=Platform.BLUESKY)     # no impressions on Bluesky, no likes
    post(media_store, "gone", day_at(40))                                  # outside both periods

    page = run(media_store, days=7)

    by_id = {row.id: row for row in page.posts}
    assert set(by_id) == {"now", "before"}
    assert (by_id["now"].period, by_id["now"].impressions, by_id["now"].likes) == ("this", 120, 4)
    assert (by_id["now"].reposts, by_id["now"].clicks) == (None, None)     # never collected: null, not 0
    assert (by_id["before"].period, by_id["before"].impressions, by_id["before"].likes) == ("before", None, None)


def test_analytics_keeps_the_format_a_post_was_published_in(media_store):  # noqa: F811
    post(media_store, "video", day_at(1), fmt="video")
    post(media_store, "link", day_at(2), fmt="link")
    post(media_store, "edited", day_at(3))     # text now, but it went out as a thread
    media_store.conn.execute(
        "INSERT INTO media_learning_choices (delivery_id, team_id, choices_json) VALUES (?, ?, ?)",
        ("edited", LOCAL_TEAM_ID, '{"format": "thread"}'))
    assert {row.id: row.format for row in run(media_store).posts} == {
        "video": "video", "link": "link", "edited": "thread"}


def test_analytics_takeaway_names_the_clearer_group_only_when_it_differs_enough(media_store):  # noqa: F811
    for n in range(3):
        post(media_store, f"img-{n}", day_at(n + 1), impressions=200, fmt="image")
        post(media_store, f"txt-{n}", day_at(n + 1, hour=14), impressions=100)
    page = run(media_store, days=7)
    [found] = [t for t in page.takeaways if t.dimension == "format"]
    assert (found.best, found.worst, found.clear, found.sure, found.smallerSide) == (
        "image", "text", True, "early sign", 3)
    assert found.gap == pytest.approx(0.5)


def test_analytics_unknown_range_or_bad_dates_are_refused(api):  # noqa: F811
    assert api("GET", "/v1/media/analytics?from=2026-13-01&to=2026-12-02").status_code == 400
    assert api("GET", "/v1/media/analytics?from=2026-12-05&to=2026-12-01").status_code == 400
    for edge in ("0001-01-01", "9999-12-31"):     # dates whose periods can't be worked out
        assert api("GET", f"/v1/media/analytics?from={edge}&to={edge}").status_code == 400


@pytest.mark.variant("a revoked source's title is not shown")
def test_analytics_falls_back_to_the_post_title_after_revocation(media_store):  # noqa: F811
    add_story(media_store, "story", "SQLite backups are faster")
    add_topic(media_store, LOCAL_TEAM_ID)
    add_suggestion(media_store, LOCAL_TEAM_ID)
    stamp = Clock().now().isoformat()
    conn = media_store.conn
    conn.execute(
        "INSERT INTO media_topic_signals VALUES (?, 'topic', 'github', 'story', 'SQLite', NULL, 'story', ?, ?, NULL)",
        (LOCAL_TEAM_ID, stamp, stamp),
    )
    post(media_store, "sent", day_at(1), impressions=120)
    conn.execute("INSERT INTO media_learning_choices VALUES ('sent', ?, 'suggestion', '{}')", (LOCAL_TEAM_ID,))
    conn.execute("UPDATE media_drafts SET title = 'Published label' WHERE id = 'sent'")
    assert run(media_store).posts[0].title != "Published label"

    conn.execute("UPDATE media_source_items SET visibility = 'private' WHERE id = 'story'")

    assert run(media_store).posts[0].title == "Published label"


def test_analytics_database_error_is_reported_not_an_empty_range(media_store, monkeypatch):  # noqa: F811
    def broken(*args, **kwargs):
        raise sqlite3.DatabaseError("disk I/O error")

    post(media_store, "now", day_at(1), impressions=120)
    monkeypatch.setattr(metrics, "read_by_delivery", broken)

    with pytest.raises(ServiceError) as error:
        run(media_store, days=7)
    assert error.value.http_status == 503
