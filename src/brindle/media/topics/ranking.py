"""Rank feasible posting choices for company-relevant topics."""

import json
import math
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timedelta
from random import Random
from typing import Protocol

from brindle.media import learner, networks
from brindle.media.clock import Clock
from brindle.media.learner import PostFormat, PostingChoices
from brindle.media.sources import utc
from brindle.media.store import MediaStore
from brindle.media.topics.sources import GDELT_CREDIT, Topic, TopicKind, _digest, _label_key


@dataclass(frozen=True)
class CompanyContext:
    industry_terms: tuple[str, ...] = ()
    source_terms: tuple[str, ...] = ()
    voice_terms: tuple[str, ...] = ()
    past_post_terms: tuple[str, ...] = ()


@dataclass(frozen=True)
class TopicOption:
    topic: Topic
    choices: PostingChoices


@dataclass(frozen=True)
class TopicSuggestion:
    id: str
    option: TopicOption
    relevance: float
    score: float
    reason: str
    suggested_at: datetime


class RelevanceRater(Protocol):
    def score(self, topic: Topic, company: CompanyContext) -> float | None:
        """Optionally score via the local runner's drafting model access path."""
        ...


def rank_topics(store: MediaStore, team_id: str, options: list[TopicOption], *,
                company: CompanyContext, clock: Clock, rater: RelevanceRater | None = None,
                rng: Random | None = None, limit: int = 5) -> list[TopicSuggestion]:
    """Return a safe shortlist, using the learner only after relevance screening."""
    if limit <= 0:
        return []
    now = utc(clock.now())
    industry = _terms(company.industry_terms)
    sources = _terms(company.source_terms)
    voice = _terms(company.voice_terms)
    past = [_terms((text,)) for text in company.past_post_terms]
    ranked = []
    for option in options:
        topic, choices = option.topic, option.choices
        if not _feasible(choices) or (topic.expires_at is not None and utc(topic.expires_at) <= now):
            continue
        active = tuple(signal for signal in topic.signals if signal.expires_at is None or utc(signal.expires_at) > now)
        if not active:
            continue
        if active != topic.signals:
            title = next((signal.title for signal in active if signal.source_item_id), active[0].title)
            tags = tuple(sorted(_terms(tuple(signal.title for signal in active))))
            kind = TopicKind.TRENDING if any(signal.source_item_id is None for signal in active) else TopicKind.EVERGREEN
            topic = replace(topic, title=title, tags=tags, kind=kind, signals=active)
            choices = replace(choices, topic_kind=kind)
            option = TopicOption(topic, choices)
        terms = _terms((topic.title, *topic.tags))
        if not terms:
            continue
        source_fit = len(terms & sources) / len(terms)
        industry_fit = len(terms & industry) / len(terms)
        voice_fit = len(terms & voice) / len(terms)
        recent_overlap = max((len(terms & previous) / len(terms) for previous in past), default=0)
        fit = .5 * industry_fit + .4 * source_fit + .1 * voice_fit
        if topic.kind is TopicKind.EVERGREEN:
            fit = max(fit, .4)
        if fit == 0 and recent_overlap == 0:
            continue
        # Only company-cleared metadata is eligible for an optional local rater.
        if rater is not None and all(signal.source_item_id for signal in active):
            try:
                rated = rater.score(topic, company)
            except Exception:
                rated = None
            if rated is not None and math.isfinite(rated):
                fit = .9 * fit + .1 * max(0., min(rated, 1.))
        newest = max(utc(signal.published_at or topic.last_seen_at) for signal in active)
        window_days = 30 if topic.kind is TopicKind.EVERGREEN else 2
        freshness = 1 - min(max(now - newest, timedelta()) / timedelta(days=window_days), 1.)
        corroboration = 0 if topic.kind is TopicKind.EVERGREEN else min(len({s.source for s in active}) - 1, 2)
        relevance = max(0., min(1., fit + .1 * freshness + .025 * corroboration - .25 * recent_overlap))
        if relevance == 0:
            continue
        reason = "Cleared company source" if topic.kind is TopicKind.EVERGREEN else "Matches company interests"
        if any(signal.source == "gdelt" for signal in active):
            reason += f". Trend data from {GDELT_CREDIT}"
        ranked.append(TopicSuggestion(_digest(json.dumps((team_id, topic.id, choices.platform, now.isoformat()))),
                                      option, relevance, relevance, reason, now))

    ranked.sort(key=lambda item: (-item.relevance, item.option.topic.id))
    ordered = []
    while ranked and len(ordered) < limit:
        best = ranked[0].relevance
        group = [item for item in ranked if best - item.relevance <= .05]
        del ranked[:len(group)]
        if len(group) > 1:
            group = [_apply_learning(store, team_id, item) for item in group]
            group.sort(key=lambda item: (-item.score, item.option.topic.id))
            if rng is not None:
                explored = max(group, key=lambda item: _apply_learning(store, team_id, item, rng).score)
                group.remove(explored)
                group.insert(0, explored)
                rng = None
        ordered.extend(group)
    return ordered[:limit]


def _terms(values: tuple[str, ...]) -> set[str]:
    ignored = {"a", "an", "and", "for", "from", "in", "of", "on", "the", "to", "with", "your"}
    return {token for value in values for token in _label_key(value).split()} - ignored


def _feasible(choices: PostingChoices) -> bool:
    spec = networks.rules_for(choices.platform)
    if not (0 < choices.length <= spec.max_chars and 0 <= choices.weekday <= 6 and 0 <= choices.hour <= 23
            and choices.hashtag_count >= 0 and choices.mention_count >= 0):
        return False
    if choices.format in (PostFormat.IMAGE, PostFormat.VIDEO):
        return any(kind.value == choices.format.value for kind in spec.kinds)
    if choices.format is PostFormat.THREAD and choices.platform.value not in {"x", "bluesky"}:
        return False
    return (spec.need is not networks.MediaNeed.REQUIRED
            and (spec.need is not networks.MediaNeed.LINK_OR_IMAGE or choices.format is PostFormat.LINK))


def _apply_learning(store: MediaStore, team_id: str, item: TopicSuggestion, rng: Random | None = None) -> TopicSuggestion:
    preference = learner.score_choices(store, team_id, item.option.choices, rng=rng)
    return replace(item, score=item.relevance + .08 * (max(0., min(preference, 1.)) - .5))


def save_shortlist(store: MediaStore, team_id: str, batch_id: str,
                   suggestions: list[TopicSuggestion]) -> None:
    """Store a ranked batch in display order, idempotently for the same batch ID."""
    if not store.switched_on() or not store.exists():
        return
    with store.transaction() as conn:
        if not store.switched_on():
            return
        if conn.execute("SELECT 1 FROM media_topic_suggestions WHERE team_id = ? AND batch_id = ?",
                        (team_id, batch_id)).fetchone():
            return
        conn.executemany(
            """INSERT INTO media_topic_suggestions
                   (team_id, id, topic_id, batch_id, position, choices_json, relevance, score, reason, suggested_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            [(team_id, item.id, item.option.topic.id, batch_id, position, json.dumps(asdict(item.option.choices)),
              item.relevance, item.score, item.reason, utc(item.suggested_at).isoformat())
             for position, item in enumerate(suggestions)],
        )
        store.write_setting(_shortlist_key(team_id), batch_id if suggestions else "")


def active_shortlist_batch(store: MediaStore, team_id: str) -> str | None:
    """Return the current batch ID, an empty string for an empty batch, or None before discovery."""
    return store.read_setting(_shortlist_key(team_id))


def _shortlist_key(team_id: str) -> str:
    return f"topic_shortlist_batch:{team_id}"
