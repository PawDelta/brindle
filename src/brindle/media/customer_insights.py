"""What the person's posts teach them: the reading behind Media's Insights page.

"Usual" is the learner's: a post's views a day after it went out, over the median of that account's posts in the
month before. The page covers the last 30 days up to yesterday, in this machine's dates; the weeks are the last
four full ones. A network that reports no views (Bluesky, YouTube) is read by likes and replies instead. How sure
a finding is comes from the learner's 90% interval on the chance that such a post beats its usual."""

from __future__ import annotations

import json
import re
import sqlite3
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from statistics import median

from brindle.media import metrics
from brindle.media.clock import Clock
from brindle.media.insights import beta_interval, choice_buckets, _choices
from brindle.media.results import post_url
from brindle.media.sources import utc
from brindle.media.store import MediaStore
from brindle.media.topics.sources import LOCAL_TEAM_ID
from brindle.media.topics.storage import refresh_topics
from brindle.media.types import Platform
from brindle.service.dto import (
    MediaCustomerInsightsDTO, MediaFindingDTO, MediaInsightIdeaDTO, MediaInsightPostDTO, MediaInsightWeekDTO,
    MediaNetworkInsightDTO, MediaBestTimeDTO,
)

DAYS = 30
WEEKS = 4
MIN_POSTS = 5          # fewer than this is too early to say
BAR_POSTS = 2          # one post is noise, not a day's or a group's typical reach
BASELINE_POSTS = 3     # as the learner: an account's usual needs this many earlier posts
IDEAS_COUNTED = 9
IDEAS_SHOWN = 4
NOTES_SHOWN = 4
TITLE_LENGTH = 64
NO_REACH = (Platform.BLUESKY.value, Platform.YOUTUBE.value)
# What a network's headline finding and the "also worth knowing" notes are read from.
NETWORK_FEATURES = ("format", "topic_kind", "length", "hashtag_count")
_URL = re.compile(r"https?://\S+")


@dataclass(frozen=True)
class Post:
    """One live post that went out, with whatever has been measured of it."""
    id: str
    account: str
    platform: str
    sent: datetime            # in this machine's time
    title: str
    picture: str | None
    buckets: dict[str, str]
    format: str
    topic_kind: str | None
    ratio: float | None       # views over usual; None until measured, and always where views aren't reported
    likes: int | None
    replies: int | None
    suggestion: str | None
    url: str | None = None

    @property
    def reactions(self) -> int | None:
        if self.likes is None and self.replies is None:
            return None
        return (self.likes or 0) + (self.replies or 0)


def confidence(wins: int, losses: int) -> str:
    """How sure a finding is, in plain words, from the 90% interval on the chance of the thing it claims."""
    if wins + losses < MIN_POSTS:
        return "too early to say"
    mean, low, _high = beta_interval(wins, losses)
    if low > 0.6:
        return "very sure"
    if low > 0.5:
        return "fairly sure"
    return "early sign" if mean > 0.55 else "too early to say"


def _title(topic: str | None, draft: str | None, text: str) -> str:
    """The name a post goes by: the idea it came from, its own title, else how it starts."""
    for name in (topic, draft):
        if name and name.strip():
            return name.strip()
    first = re.split(r"(?<=[.!?])\s|\n", _URL.sub("", text).strip(), maxsplit=1)[0].rstrip(".")
    if len(first) <= TITLE_LENGTH:
        return first
    return first[:TITLE_LENGTH].rsplit(" ", 1)[0].rstrip(",;:") + "…"


def _picture(media_json: str) -> str | None:
    try:
        items = json.loads(media_json)
        return next((item[1] for item in items if item[0] == "image"), None)
    except (ValueError, IndexError, TypeError, KeyError):
        return None


def _posts(store: MediaStore, team_id: str, now: datetime) -> list[Post]:
    """Every live post of the team's that went out, newest first. A delivery's team is the one its learning
    choices were recorded under; one with none yet was sent from this machine, so it is the local team's alone."""
    rows = store.conn.execute(
        """SELECT q.id, q.account_id, q.kind, q.sent_at, q.permalink,coalesce(q.text, d.text) AS text, a.platform,
                  d.title, d.media_json, d.topic_kind, c.choices_json, c.suggestion_id, t.title AS topic,
                  r.status, r.visibility_ratio
           FROM media_deliveries q
           JOIN media_accounts a ON a.id = q.account_id
           JOIN media_drafts d ON d.id = q.draft_id
           LEFT JOIN media_learning_choices c ON c.delivery_id = q.id
           LEFT JOIN media_learning_rewards r ON r.delivery_id = c.delivery_id
           LEFT JOIN media_topic_suggestions s ON s.team_id = c.team_id AND s.id = c.suggestion_id
           LEFT JOIN media_topics t ON t.team_id = s.team_id AND t.id = s.topic_id
           WHERE q.state = 'sent' AND q.dry_run = 0 AND q.kind IN ('post', 'thread') AND q.sent_at IS NOT NULL
             AND julianday(q.sent_at) <= julianday(?)
             AND (c.team_id = ? OR (c.delivery_id IS NULL AND ?))
           ORDER BY julianday(q.sent_at) DESC, q.id""",
        (now.isoformat(), team_id, team_id == LOCAL_TEAM_ID),
    ).fetchall()
    if not rows:
        return []
    stats = metrics.read_by_delivery(store, start=min(utc(datetime.fromisoformat(row["sent_at"])) for row in rows),
                                     end=now + timedelta(seconds=1), as_of=now)
    posts = []
    for row in rows:
        choices = _choices(row["choices_json"]) if row["choices_json"] else {}
        measured = stats.get(row["id"])
        kinds = choice_buckets(choices)
        picture = _picture(row["media_json"])
        posts.append(Post(
            id=row["id"], account=row["account_id"], platform=row["platform"],
            sent=utc(datetime.fromisoformat(row["sent_at"])).astimezone(),
            title=_title(row["topic"], row["title"], row["text"]), picture=picture, buckets=kinds,
            format=kinds.get("format") or ("thread" if row["kind"] == "thread" else "image" if picture else "text"),
            topic_kind=kinds.get("topic_kind") or row["topic_kind"],
            ratio=row["visibility_ratio"] if row["status"] == "observed" and row["platform"] not in NO_REACH else None,
            likes=measured.likes if measured else None, replies=measured.replies if measured else None,
            suggestion=row["suggestion_id"], url=post_url(row["permalink"]),
        ))
    return posts


def _typical(posts: list[Post]) -> float | None:
    ratios = [post.ratio for post in posts if post.ratio is not None]
    return median(ratios) if ratios else None


def _wins(posts: list[Post]) -> tuple[int, int]:
    """Posts that beat their usual, and posts that didn't."""
    ratios = [post.ratio for post in posts if post.ratio is not None]
    wins = sum(ratio > 1 for ratio in ratios)
    return wins, len(ratios) - wins


def _groups(posts: list[Post], feature: str) -> dict[str, list[Post]]:
    groups: dict[str, list[Post]] = {}
    for post in posts:
        if post.ratio is not None and feature in post.buckets:
            groups.setdefault(post.buckets[feature], []).append(post)
    return groups


def _finding(feature: str, bucket: str, posts: list[Post], *, other: str | None = None,
             against: list[Post] | None = None) -> MediaFindingDTO:
    """A claim about one group of posts: that they do better than usual, or quieter."""
    ratio = _typical(posts)
    wins, losses = _wins(posts)
    if ratio is not None and ratio < 1:
        wins, losses = losses, wins          # how sure that they are quieter, not that they win
    return MediaFindingDTO(
        feature=feature, bucket=bucket, ratio=ratio, sure=confidence(wins, losses), posts=wins + losses,
        otherBucket=other, otherRatio=_typical(against) if against else None)


def _week_starts(today: date) -> list[date]:
    monday = today - timedelta(days=today.weekday())
    return [monday - timedelta(weeks=back) for back in range(WEEKS, 0, -1)]


def _by_week(posts: list[Post], starts: list[date]) -> list[list[Post]]:
    return [[post for post in posts if start <= post.sent.date() < start + timedelta(days=7)] for start in starts]


def _best_time(posts: list[Post]) -> MediaBestTimeDTO | None:
    weekdays = _groups(posts, "weekday")
    order = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
    typical = [_typical(weekdays[day]) if len(weekdays.get(day, ())) >= BAR_POSTS else None for day in order]
    ranked = sorted((i for i, value in enumerate(typical) if value is not None),
                    key=lambda i: (-typical[i], -len(weekdays[order[i]]), i))
    if not ranked:
        return None
    best = ranked[0]
    hours = _groups(weekdays[order[best]], "hour")
    hour = max(hours, key=lambda h: (len(hours[h]) >= BAR_POSTS, _typical(hours[h]), len(hours[h]), h))
    # the card names a day and an hour, so what it claims of them comes from those posts alone
    wins, losses = _wins(hours[hour])
    second = ranked[1] if len(ranked) > 1 and typical[ranked[1]] > 1 else None
    return MediaBestTimeDTO(weekday=best, hour=int(hour), ratio=_typical(hours[hour]), days=typical,
                            nextWeekday=second, sure=confidence(wins, losses), posts=wins + losses)


def _post(post: Post, usual_likes: float | None = None) -> MediaInsightPostDTO:
    return MediaInsightPostDTO(
        id=post.id, title=post.title, platform=post.platform, sentAt=post.sent.isoformat(), format=post.format,
        topicKind=post.topic_kind, picture=post.picture, ratio=post.ratio, likes=post.likes, replies=post.replies,
        usualLikes=usual_likes, url=post.url)


def _network(platform: str, posts: list[Post], weeks: list[list[Post]]) -> MediaNetworkInsightDTO:
    """``posts`` are the network's last 30 days; ``weeks`` its four full weeks, which reach a little further back."""
    if platform in NO_REACH:
        counted = [post for post in posts if post.reactions is not None]
        best = max(counted, key=lambda post: (post.reactions, post.sent), default=None)
        line = [median(likes) if (likes := [p.likes for p in week if p.likes is not None]) else None for week in weeks]
        return MediaNetworkInsightDTO(platform=platform, measure="likes", posts=len(posts), line=line,
                                      finding=None, best=_post(best) if best else None)
    measured = [post for post in posts if post.ratio is not None]
    candidates = [
        (feature, bucket, group)
        for feature in NETWORK_FEATURES
        for bucket, group in _groups(measured, feature).items()
        # a group that is every post says nothing about what to do differently
        if BAR_POSTS <= len(group) < len(measured) and _typical(group) > 1
    ]

    def strength(candidate):
        group = candidate[2]
        return len(group) >= MIN_POSTS, beta_interval(*_wins(group))[1], _typical(group)

    top = max(candidates, key=strength, default=None)
    best = max(measured, key=lambda post: (post.ratio, post.sent), default=None)
    return MediaNetworkInsightDTO(
        platform=platform, measure="reach", posts=len(measured), line=[_typical(week) for week in weeks],
        finding=_finding(*top) if top else None, best=_post(best) if best else None)


def _notes(posts: list[Post], best_weekday: int | None) -> list[MediaFindingDTO]:
    """What else the learner's choices show, across networks."""
    notes = []
    kinds = {k: v for k, v in _groups(posts, "topic_kind").items() if len(v) >= BAR_POSTS}
    if len(kinds) == 2:
        first, second = sorted(kinds, key=lambda k: -_typical(kinds[k]))
        notes.append(_finding("topic_kind", first, kinds[first], other=second, against=kinds[second]))
    order = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
    quiet = [(day, group) for day, group in _groups(posts, "weekday").items()
             if len(group) >= BAR_POSTS and _typical(group) < 1 and order.index(day) != best_weekday]
    if quiet:
        day, group = min(quiet, key=lambda item: _typical(item[1]))
        notes.append(_finding("weekday", day, group))
    tags = _groups(posts, "hashtag_count")
    some = [k for k in tags if k != "0" and len(tags[k]) >= BAR_POSTS]
    if some and len(tags.get("0", ())) >= BAR_POSTS:
        best = max(some, key=lambda k: _typical(tags[k]))
        notes.append(_finding("hashtag_count", best, tags[best], other="0", against=tags["0"]))
    short = _groups(posts, "length").get("under 100")
    if short:
        notes.append(_finding("length", "under 100", short))
    # the surest first; what needs more posts goes last
    words = ("very sure", "fairly sure", "early sign", "too early to say")
    return sorted(notes, key=lambda note: words.index(note.sure))[:NOTES_SHOWN]


def _usual_likes(post: Post, posts: list[Post]) -> float | None:
    """The account's typical likes in the month before this post, as the learner takes a usual."""
    earlier = [other.likes for other in posts
               if other.account == post.account and other.likes is not None
               and timedelta() < post.sent - other.sent <= timedelta(days=DAYS)]
    return median(earlier) if len(earlier) >= BASELINE_POSTS else None


def _ideas(posts: list[Post]) -> tuple[list[MediaInsightIdeaDTO], int, int]:
    """Accepted suggestions that became posts, newest first, and how many of the last few did well."""
    ideas, seen = [], set()
    for post in posts:
        if post.suggestion is None or post.suggestion in seen:
            continue
        seen.add(post.suggestion)
        usual = _usual_likes(post, posts) if post.platform in NO_REACH else None
        if post.platform in NO_REACH:
            score = post.likes / usual if usual and post.likes is not None else None
        else:
            score = post.ratio
        ideas.append(MediaInsightIdeaDTO(post=_post(post, usual), score=score))
    judged = [idea for idea in ideas if idea.score is not None][:IDEAS_COUNTED]
    return ideas[:IDEAS_SHOWN], sum(idea.score > 1 for idea in judged), len(judged)


def read_customer_insights(store: MediaStore, team_id: str, *, clock: Clock) -> MediaCustomerInsightsDTO:
    """The Insights page for one team. Off, or before there is a store, it is empty and opens no database."""
    now = utc(clock.now())
    today = now.astimezone().date()
    starts = _week_starts(today)
    empty = MediaCustomerInsightsDTO(
        through=(today - timedelta(days=1)).isoformat(),
        weeks=[MediaInsightWeekDTO(start=start.isoformat(), ratio=None, posts=0) for start in starts],
        weeksAbove=0, bestTime=None, networks=[], ideas=[], ideasDidWell=0, ideasJudged=0, notes=[])
    if not store.switched_on() or not store.exists():
        return empty
    # Drop revoked and retire expired discoveries before naming any.
    refresh_topics(store, team_id, [], now, observe_company=False)
    try:
        everything = _posts(store, team_id, now)
    except sqlite3.DatabaseError:
        return empty
    until = datetime.combine(today, time.min).astimezone()
    posts = [post for post in everything if until - timedelta(days=DAYS) <= post.sent < until]
    month_and_weeks = [post for post in everything if starts[0] <= post.sent.date() and post.sent < until]
    weeks = [MediaInsightWeekDTO(start=start.isoformat(), ratio=_typical(week),
                                 posts=sum(post.ratio is not None for post in week))
             for start, week in zip(starts, _by_week(month_and_weeks, starts))]
    above = 0
    for week in reversed(weeks):
        if week.ratio is None or week.ratio <= 1:
            break
        above += 1
    best_time = _best_time(posts)
    networks = [_network(platform, [post for post in posts if post.platform == platform],
                         _by_week([post for post in month_and_weeks if post.platform == platform], starts))
                for platform in sorted({post.platform for post in posts + month_and_weeks})]
    # networks with a finding about reach first, the strongest leading; those read by likes after
    networks.sort(key=lambda n: (n.measure != "reach", -(n.finding.ratio if n.finding else 0), n.platform))
    ideas, did_well, judged = _ideas(everything)
    return empty.model_copy(update={
        "weeks": weeks, "weeksAbove": above, "bestTime": best_time, "networks": networks, "ideas": ideas,
        "ideasDidWell": did_well, "ideasJudged": judged,
        "notes": _notes(posts, best_time.weekday if best_time else None)})
