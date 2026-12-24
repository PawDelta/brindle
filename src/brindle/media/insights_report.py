"""Send anonymous Media insights through the usage telemetry transport."""

import json
import math
import re
from datetime import date, timedelta
from hashlib import sha256

from brindle import active_ping, config, debuglog, usage_events
from brindle.media import settings
from brindle.media.clock import Clock
from brindle.media.insights import WEEKDAYS, read_insights
from brindle.media.learner import PostFormat
from brindle.media.sources import utc
from brindle.media.store import MediaStore
from brindle.media.topics.sources import TopicKind
from brindle.media.topics.storage import REPORT_DAYS, refresh_topics
from brindle.media.types import Platform

_NETWORKS = frozenset(platform.value for platform in Platform)
_FORMATS = frozenset(fmt.value for fmt in PostFormat)
_TOPIC_KINDS = frozenset(kind.value for kind in TopicKind)
_BUCKETS = {
    "topic_kind": _TOPIC_KINDS,
    "weekday": frozenset(WEEKDAYS),
    "hour": frozenset(f"{hour:02d}" for hour in range(24)),
    "format": _FORMATS,
    "length": frozenset({"under 100", "100–199", "200–279", "280+"}),
    "hashtag_count": frozenset({"0", "1", "2", "3+"}),
    "platform": _NETWORKS,
}


def _body(store: MediaStore, team_id: str, clock: Clock, day: date, install: str) -> dict:
    data = read_insights(store, team_id, start=day, end=day + timedelta(days=1), clock=clock, daily_report=True)
    sources = {item.source: item.topics for item in data.sources}
    return {
        "v": 1,
        "install": install,
        "team": sha256(f"{install}\0{team_id}".encode()).hexdigest(),
        "day": day.isoformat(),
        "suggestions": {"shown": data.shown, "accepted": data.accepted,
                        "dismissed": data.dismissed, "posted": data.posted},
        "sources": {"company": sources.get("company", 0), "hn": sources.get("hacker_news", 0),
                    "gdelt": sources.get("gdelt", 0), "bluesky": sources.get("bluesky", 0)},
        "visibility": [
            {"network": point.platform, "posts": point.measured, "median_ratio": point.medianVisibilityRatio}
            for point in data.visibility
            if point.platform in _NETWORKS and math.isfinite(point.medianVisibilityRatio)
        ],
        "choices": [
            {"feature": "hashtags" if choice.feature == "hashtag_count" else choice.feature,
             "bucket": choice.bucket, "wins": choice.wins, "losses": choice.losses}
            for choice in data.choices if choice.bucket in _BUCKETS.get(choice.feature, ())
        ],
        "results": [
            {"network": post.platform, "format": post.format, "topic_kind": post.topicKind,
             "hour": post.hour, "from_suggestion": post.suggested, "ratio": post.visibilityRatio}
            for post in data.experiments
            if post.platform in _NETWORKS and post.format in _FORMATS and post.topicKind in _TOPIC_KINDS
            and post.hour is not None and 0 <= post.hour < 24
            and (post.visibilityRatio is None or math.isfinite(post.visibilityRatio))
        ],
    }


def _install(state: dict, app: bool) -> str | None:
    if (not usage_events.user_allows() or not active_ping._may_send(app)
            or not active_ping._notice_current(state) or active_ping._quiet_locked(state, app)):
        return None
    prepared = active_ping._prepare(dict(state), active_ping._today())
    install = prepared.get("install")
    if (isinstance(install, str) and re.fullmatch("[0-9a-f]{32}", install)
            and active_ping.pinged(prepared)):
        return install
    return None


def send(store: MediaStore, team_id: str, clock: Clock, *, app: bool = False) -> bool:
    """Send changed snapshots for recent UTC publication days. Call under the Media pass lock."""
    if not settings.is_enabled(store):
        return False
    path = active_ping._state_path()
    state = config._read_json(path)
    if not active_ping.pinged(state):
        return False
    active_ping._snapshot_repos(app)
    install = _install(state, app)
    if install is None:
        return False

    staff = debuglog.staff() is True

    def sharing_allowed() -> bool:
        return settings.is_enabled(store) and (staff or settings.shares_anonymous_results(store, team_id))

    if not sharing_allowed():
        return False

    base = active_ping._base()
    now = utc(clock.now())
    days = [now.date() - timedelta(days=offset) for offset in range(REPORT_DAYS)]
    key = f"insights_report:{team_id}"
    try:
        previous = json.loads(store.read_setting(key) or "{}")
    except ValueError:
        previous = {}
    if not isinstance(previous, dict):
        previous = {}
    saved = {day: previous[day] for day in map(date.isoformat, days) if day in previous}
    refresh_topics(store, team_id, [], now, observe_company=False)

    def allowed() -> bool:
        current = config._read_json(path)
        if (not sharing_allowed() or _install(current, app) != install
                or active_ping._base() != base):
            return False
        if base not in (active_ping._sent_to(current, install) or ()):
            active_ping._note_sent_to(current, install, base)
            config._replace_json(path, current)
        return True

    sent = False
    for day in days:
        body = _body(store, team_id, clock, day, install)
        digest = sha256(json.dumps((base, body), sort_keys=True, allow_nan=False).encode()).hexdigest()
        if saved.get(body["day"]) == digest:
            continue
        try:
            status = active_ping.post("/media-insights", body, base=base, app=app, allowed=allowed)
        except active_ping._Held:
            break
        if status is not None and 200 <= status < 300:
            saved[body["day"]] = digest
            store.write_setting(key, json.dumps(saved))
            sent = True
    return sent
