"""The Insights page's reading: how sure a finding is, and an accepted topic joined to how its post did."""

import json
from datetime import timedelta

import pytest

from brindle.daemon import routes_media_support
from brindle.media.customer_insights import confidence, read_customer_insights
from brindle.media.topics.sources import LOCAL_TEAM_ID
from brindle.media.types import Platform

from .media_fixtures import Clock, add_delivery, media_store  # noqa: F401
from .test_api import api  # noqa: F401
from .test_insights_api import add_suggestion, add_topic


@pytest.mark.parametrize("wins, losses, sure", [
    (12, 0, "very sure"),           # the interval's low end is above 60%
    pytest.param(10, 2, "fairly sure", marks=pytest.mark.variant("low end between 50% and 60%")),
    pytest.param(5, 3, "early sign", marks=pytest.mark.variant("above 55% but the interval reaches under 50%")),
    pytest.param(4, 0, "too early to say", marks=pytest.mark.variant("four posts, however well they did")),
    pytest.param(5, 5, "too early to say", marks=pytest.mark.variant("enough posts, no lean either way")),
])
def test_customer_insights_confidence_words(wins, losses, sure):
    assert confidence(wins, losses) == sure


def measured(store, ref, at, ratio, *, suggestion=None, fmt="text", team=LOCAL_TEAM_ID, platform=Platform.X):
    """A post that went out at ``at`` and reached ``ratio`` times its usual."""
    add_delivery(store, platform, ref, at.isoformat(), account_id=platform.value)
    choices = {"topic_kind": "evergreen", "platform": platform.value, "weekday": at.weekday(), "hour": at.hour,
               "format": fmt, "length": 90, "hashtag_count": 0, "mention_count": 0, "tone": None}
    store.conn.execute("INSERT INTO media_learning_choices (delivery_id, team_id, suggestion_id, choices_json) "
                       "VALUES (?, ?, ?, ?)", (ref, team, suggestion, json.dumps(choices)))
    store.conn.execute("INSERT INTO media_learning_rewards (delivery_id, status, visibility_ratio) VALUES (?, ?, ?)",
                       (ref, "observed", ratio))


def test_customer_insights_reads_only_the_teams_own_posts(media_store):  # noqa: F811
    yesterday = Clock().now() - timedelta(days=1)
    measured(media_store, "ours", yesterday, 2.0)
    measured(media_store, "theirs", yesterday, 3.0, team="other")
    # sent here, and no team has claimed it: it is this machine's own
    add_delivery(media_store, Platform.BLUESKY, "unclaimed", yesterday.isoformat(), account_id="sky")

    def seen(team):
        page = read_customer_insights(media_store, team, clock=Clock())
        return [(network.platform, network.posts) for network in page.networks]

    assert seen(LOCAL_TEAM_ID) == [("x", 1), ("bluesky", 1)]
    assert seen("other") == [("x", 1)]


def test_customer_insights_hour_claim_rests_on_that_hour_alone(media_store):  # noqa: F811
    tuesday = Clock().now() - timedelta(days=7)
    for week, hour, ratio in [(0, 9, 3.0), (1, 9, 3.0), (0, 17, 1.2), (1, 17, 1.2), (2, 17, 1.2)]:
        measured(media_store, f"{week}-{hour}", tuesday.replace(hour=hour) - timedelta(weeks=week), ratio)

    best = read_customer_insights(media_store, LOCAL_TEAM_ID, clock=Clock()).bestTime

    assert (best.hour, best.ratio, best.posts, best.sure) == (9, 3.0, 2, "too early to say")
    assert best.days[best.weekday] == 1.2          # the day's bar is still the whole day


class Saturday(Clock):
    def now(self):
        return super().now() + timedelta(days=4)


@pytest.mark.variant(
    "The network trend must include an older full-week point even when that network has no post in the 30-day count."
)
def test_customer_insights_network_line_covers_the_same_full_weeks_as_the_summary(media_store):  # noqa: F811
    today = Saturday().now()
    # in the first of the four weeks, and already more than 30 days back
    measured(media_store, "early", today - timedelta(days=32), 3.0)
    measured(media_store, "recent", today - timedelta(days=1), 1.0)
    # a network with nothing inside the 30 days, but a post in those weeks, is still there
    measured(media_store, "gone-quiet", today - timedelta(days=32), 3.0, platform=Platform.LINKEDIN)

    page = read_customer_insights(media_store, LOCAL_TEAM_ID, clock=Saturday())

    assert [week.ratio for week in page.weeks] == [3.0, None, None, None]
    networks = {network.platform: network for network in page.networks}
    assert networks["x"].line == networks["linkedin"].line == [3.0, None, None, None]
    assert (networks["linkedin"].posts, networks["linkedin"].best) == (0, None)    # nothing recent to claim


def test_customer_insights_joins_an_accepted_topic_to_how_its_post_did(api, media_store, monkeypatch):  # noqa: F811
    monkeypatch.setattr(routes_media_support, "SystemClock", Clock)
    now = Clock().now()
    add_topic(media_store, LOCAL_TEAM_ID, "roast", (now + timedelta(days=30)).isoformat())
    add_suggestion(media_store, LOCAL_TEAM_ID, "idea", topic_id="roast", decision="accepted")
    media_store.conn.execute("UPDATE media_topics SET title = 'How we roast' WHERE id = 'roast'")
    measured(media_store, "from-idea", now - timedelta(days=7), 2.0, suggestion="idea", fmt="image")
    measured(media_store, "photo", now - timedelta(days=8), 1.8, fmt="image")
    for n in range(2):
        measured(media_store, f"plain-{n}", now - timedelta(days=9 + n), 0.8)
    measured(media_store, "today", now - timedelta(hours=1), 9.0)      # today is not in the page yet

    page = api("GET", "/v1/media/insights").json()

    [idea] = page["ideas"]
    assert (idea["post"]["title"], idea["post"]["id"], idea["score"]) == ("How we roast", "from-idea", 2.0)
    assert (page["ideasDidWell"], page["ideasJudged"]) == (1, 1)
    [network] = page["networks"]
    assert (network["best"]["id"], network["posts"]) == ("from-idea", 4)
    assert (network["finding"]["feature"], network["finding"]["bucket"]) == ("format", "image")
