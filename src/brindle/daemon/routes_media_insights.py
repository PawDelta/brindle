"""Today's topic suggestions and the Insights page."""

import logging
from contextlib import closing
from pathlib import Path
from threading import Lock

from starlette.background import BackgroundTask
from starlette.responses import JSONResponse
from starlette.routing import Route

from brindle import bus, spawn
from brindle.daemon.routes_media_support import media_endpoint, publish_drafts_changed
from brindle.db import DB
from brindle.media import entry, settings
from brindle.media.analytics import parse_day, read_analytics
from brindle.media.clock import Clock
from brindle.media.customer_insights import read_customer_insights
from brindle.media.sources import utc
from brindle.media.store import MediaStore
from brindle.media.topics.sources import LOCAL_TEAM_ID
from brindle.media.topics.storage import refresh_topics
from brindle.media.topics.suggestions import read_topics, record_decision
from brindle.service.dto import MediaDraftDTO, MediaTopicDecisionDTO, MediaTopicsDTO
from brindle.service.errors import ServiceError

log = logging.getLogger(__name__)
_queued_topics: set[tuple[Path, str]] = set()
_queued_topics_lock = Lock()


def get_insights_settings(store: MediaStore, clock: Clock, params: dict, body: dict) -> dict:
    return {"share_anonymous_results": settings.shares_anonymous_results(store, LOCAL_TEAM_ID)}


def put_insights_settings(store: MediaStore, clock: Clock, params: dict, body: dict) -> dict:
    enabled = body.get("share_anonymous_results")
    if not isinstance(enabled, bool):
        raise ServiceError("invalid", "share_anonymous_results must be true or false")
    if not store.switched_on():
        raise ServiceError("forbidden", "Media is off", 403)
    settings.set_share_anonymous_results(store, LOCAL_TEAM_ID, enabled)
    return {"share_anonymous_results": enabled}


def get_topics(store: MediaStore, clock: Clock, params: dict, body: dict) -> dict:
    if not store.switched_on() or not store.exists():
        return MediaTopicsDTO(suggestions=[]).to_json()
    # Purge revoked and expired topics first. read_topics then serves the active shortlist batch (an empty
    # one stays empty), or, before the first pass, the stored rows.
    refresh_topics(store, LOCAL_TEAM_ID, [], utc(clock.now()))
    return read_topics(store, LOCAL_TEAM_ID, clock=clock).to_json()


def _draft_queued_topic(path: Path, suggestion_id: str, clock: Clock) -> None:
    key = path, suggestion_id
    with _queued_topics_lock:
        if key in _queued_topics:
            return
        _queued_topics.add(key)
    error = None
    try:
        with closing(MediaStore(path)) as store, spawn.after_response():
            entry.draft_topic(store, suggestion_id, clock, wait=True)
    except ServiceError as exc:
        error = exc.message
    except Exception as exc:
        log.warning("Media queued topic failed (%s)", type(exc).__name__)
        error = "Media couldn’t prepare a draft yet. Try again."
    else:
        publish_drafts_changed()
    finally:
        try:
            db = DB()
            with closing(db.conn):
                bus.publish(db, "media.topic_draft_finished", suggestionId=suggestion_id, error=error)
        finally:
            with _queued_topics_lock:
                _queued_topics.remove(key)


def post_topic_draft(store: MediaStore, clock: Clock, params: dict, body: dict) -> dict | JSONResponse:
    """Draft an accepted suggestion, or acknowledge it while the current pass finishes."""
    suggestion_id = params["id"]
    try:
        draft = entry.draft_topic(store, suggestion_id, clock)
    except entry.TopicDraftBusy:
        accepted = store.conn.execute(
            "SELECT 1 FROM media_topic_suggestions WHERE team_id = ? AND id = ? AND decision = 'accepted'",
            (LOCAL_TEAM_ID, suggestion_id),
        ).fetchone()
        if accepted is None:
            raise ServiceError("not_found", "No active accepted topic suggestion", 404) from None
        return JSONResponse({"status": "queued"}, 202,
                            background=BackgroundTask(_draft_queued_topic, store.path, suggestion_id, clock))
    return MediaDraftDTO(id=draft.id, platform=draft.platform.value, text=draft.text, revision=draft.revision).to_json()


def put_topic_decision(store: MediaStore, clock: Clock, params: dict, body: dict) -> dict:
    decision = body.get("decision")
    if decision not in ("accepted", "dismissed"):
        raise ValueError("Invalid topic decision")
    if not store.switched_on():
        raise ServiceError("forbidden", "Media is off", 403)
    if not store.exists():
        raise ServiceError("not_found", "No such topic suggestion", 404)
    request = MediaTopicDecisionDTO(id=params["id"], decision=decision)
    return record_decision(store, LOCAL_TEAM_ID, request, clock=clock).to_json()


def get_insights(store: MediaStore, clock: Clock, params: dict, body: dict) -> dict:
    return read_customer_insights(store, LOCAL_TEAM_ID, clock=clock).to_json()


def get_analytics(store: MediaStore, clock: Clock, params: dict, body: dict) -> dict:
    start = parse_day(params.get("from"), "from")
    end = parse_day(params.get("to"), "to")
    platform = params.get("platform") or None
    return read_analytics(store, start, end, platform, now=utc(clock.now())).to_json()


ROUTES = [
    Route("/v1/media/insights", media_endpoint(get_insights), methods=["GET"]),
    Route("/v1/media/analytics", media_endpoint(get_analytics), methods=["GET"]),
    Route("/v1/media/settings", media_endpoint(get_insights_settings), methods=["GET"]),
    Route("/v1/media/settings", media_endpoint(put_insights_settings), methods=["PUT"]),
    Route("/v1/media/topics", media_endpoint(get_topics), methods=["GET"]),
    Route("/v1/media/topics/{id}/decision", media_endpoint(put_topic_decision), methods=["PUT"]),
    Route("/v1/media/topics/{id}/draft", media_endpoint(post_topic_draft, event="inbox.changed"), methods=["POST"]),
]
