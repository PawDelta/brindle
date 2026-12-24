"""Read ranked suggestions and save a person's decision on a shown topic."""

import json
from datetime import datetime

from brindle.media.clock import Clock
from brindle.media.sources import utc
from brindle.media.store import MediaStore
from brindle.media.topics.ranking import active_shortlist_batch
from brindle.media.topics.storage import refresh_topics
from brindle.service.dto import MediaPostingChoicesDTO, MediaTopicDecisionDTO, MediaTopicsDTO, MediaTopicSuggestionDTO
from brindle.service.errors import ServiceError


def _choices(raw: str) -> MediaPostingChoicesDTO:
    data = json.loads(raw)
    return MediaPostingChoicesDTO(
        platform=data["platform"], format=data["format"], weekday=data["weekday"], hour=data["hour"],
        length=data["length"], hashtagCount=data.get("hashtag_count", data.get("hashtagCount")),
        mentionCount=data.get("mention_count", data.get("mentionCount")), tone=data.get("tone"),
    )


def _revalidate(store: MediaStore, team_id: str, now: datetime) -> None:
    if active_shortlist_batch(store, team_id) is not None:
        refresh_topics(store, team_id, [], now, observe_company=False)


def read_topics(store: MediaStore, team_id: str, *, clock: Clock) -> MediaTopicsDTO:
    """Return the current shortlist in display order (accepted ones stay, to be drafted) and record its first serve."""
    if not store.switched_on() or not store.exists():
        return MediaTopicsDTO(suggestions=[])
    now = utc(clock.now())
    _revalidate(store, team_id, now)
    with store.transaction() as conn:
        if not store.switched_on():
            return MediaTopicsDTO(suggestions=[])
        batch = active_shortlist_batch(store, team_id)
        if batch is None:
            latest = conn.execute(
                "SELECT batch_id FROM media_topic_suggestions WHERE team_id = ? "
                "ORDER BY suggested_at DESC, rowid DESC LIMIT 1", (team_id,),
            ).fetchone()
            batch = latest["batch_id"] if latest else ""
        rows = conn.execute(
            """SELECT s.id, s.topic_id, s.reason, s.choices_json, s.score, s.decision, t.title, t.kind
               FROM media_topic_suggestions s JOIN media_topics t ON t.team_id = s.team_id AND t.id = s.topic_id
               WHERE s.team_id = ? AND ((s.batch_id = ? AND s.decision IS NULL) OR s.decision = 'accepted')
                 AND (t.expires_at IS NULL OR julianday(t.expires_at) > julianday(?))
               ORDER BY s.batch_id != ?, s.suggested_at DESC, s.position""", (team_id, batch, now.isoformat(), batch),
        )
        suggestions = []
        for row in rows:
            try:
                suggestion = MediaTopicSuggestionDTO(
                    id=row["id"], topicId=row["topic_id"], title=row["title"], kind=row["kind"],
                    reason=row["reason"], choices=_choices(row["choices_json"]), score=row["score"],
                    decision=row["decision"],
                )
            except (KeyError, TypeError, ValueError):
                continue
            suggestions.append(suggestion)
        conn.executemany(
            "UPDATE media_topic_suggestions SET shown_at = ? WHERE team_id = ? AND id = ? AND shown_at IS NULL",
            [(now.isoformat(), team_id, suggestion.id) for suggestion in suggestions],
        )
    return MediaTopicsDTO(suggestions=suggestions)


def record_decision(store: MediaStore, team_id: str, decision: MediaTopicDecisionDTO, *,
                    clock: Clock) -> MediaTopicDecisionDTO:
    """Record an idempotent decision on a shown suggestion without scheduling a post."""
    if not store.switched_on():
        raise ServiceError("forbidden", "Media is off", 403)
    if not store.exists():
        raise ServiceError("not_found", "No such topic suggestion", 404)
    now = utc(clock.now())
    _revalidate(store, team_id, now)
    with store.transaction() as conn:
        if not store.switched_on():
            raise ServiceError("forbidden", "Media is off", 403)
        row = conn.execute(
            """SELECT s.decision FROM media_topic_suggestions s
               JOIN media_topics t ON t.team_id = s.team_id AND t.id = s.topic_id
               WHERE s.team_id = ? AND s.id = ? AND s.shown_at IS NOT NULL
                 AND (t.expires_at IS NULL OR julianday(t.expires_at) > julianday(?))""",
            (team_id, decision.id, now.isoformat()),
        ).fetchone()
        if row is None:
            raise ServiceError("not_found", "No such topic suggestion", 404)
        if row["decision"] is None:
            conn.execute("UPDATE media_topic_suggestions SET decision = ?, decided_at = ? WHERE team_id = ? AND id = ?",
                         (decision.decision, now.isoformat(), team_id, decision.id))
        elif row["decision"] != decision.decision:
            raise ServiceError("conflict", "That suggestion was already decided", 409)
    return decision
