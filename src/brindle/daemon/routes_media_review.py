"""Review contract.

GET /review projects the current batch and held drafts as stories, replies and
held items. Story versions carry draftId and revision. Reply and held IDs are
draft IDs. POST /review/drafts/{id}/decision takes revision and action
(edit with text, approve, skip or hold) and returns draftId, revision, state
and deliveryId (null when there is no delivery). A stale revision is a 409.
POST /review/story/decision takes versions with their approval or skip decisions and an email id/revision. It queues
the approved social versions and the email together.

Reuse batch and drafts for evidence and revision checks. Approval schedules
eligible posts through queue.schedule before replying. A repeated approval of
the same revision uses the existing delivery, and a handoff creates none.
Held alternatives must pass source policy before approval. The off-state read
is empty without opening SQLite, and writes while off are refused.
"""

from datetime import datetime

from starlette.routing import Route

from brindle.daemon.routes_media_support import media_endpoint
from brindle.media import review
from brindle.media.batch import DraftConflict
from brindle.media.clock import Clock
from brindle.media.store import MediaStore
from brindle.service.errors import ServiceError


def get_review(store: MediaStore, clock: Clock, params: dict, body: dict) -> dict:
    return store.review_data(clock)


def _validate_decision(body: dict) -> None:
    revision = body.get("revision")
    action = body.get("action")
    if type(revision) is not int or revision < 1 or action not in ("edit", "approve", "skip", "hold", "plan", "unapprove"):
        raise ServiceError("invalid", "Give a revision and a review action", 400)
    if action == "edit" and not isinstance(body.get("text"), str):
        raise ServiceError("invalid", "Give the edited text", 400)
    if body.get("at") is not None:
        try:
            if action not in ("approve", "plan") or datetime.fromisoformat(body["at"]).tzinfo is None:
                raise ValueError
        except (TypeError, ValueError):
            raise ServiceError("invalid", "Give a time with its offset, on an approval or a plan", 400) from None
    if action == "plan" and (not isinstance(body.get("off", False), bool)
                             or not isinstance(body.get("accountId", ""), str)):
        raise ServiceError("invalid", "Give the plan as a time, on or off, and an account", 400)
    if action == "plan" and (("media" in body and not isinstance(body["media"], list))
                             or ("title" in body and not isinstance(body["title"], str))):
        raise ServiceError("invalid", "Give the pictures as a list and the title as text", 400)


def post_review_decision(store: MediaStore, clock: Clock, params: dict, body: dict) -> dict:
    _validate_decision(body)
    try:
        return store.review_decide(params["id"], body, clock)
    except DraftConflict as exc:
        raise ServiceError("conflict", str(exc), 409) from None


def post_story_decision(store: MediaStore, clock: Clock, params: dict, body: dict) -> dict:
    versions, email = body.get("versions"), body.get("email")
    if (not isinstance(versions, list) or not versions or not isinstance(email, dict)
            or not isinstance(email.get("id"), str) or type(email.get("revision")) is not int):
        raise ValueError("Give the social versions and email revision")
    for version in versions:
        if (not isinstance(version, dict) or not isinstance(version.get("id"), str)
                or version.get("action") not in ("approve", "skip")):
            raise ValueError("Approve or skip each social version")
        _validate_decision(version)
    try:
        return {"versions": review.decide_story(store, versions, email, clock)}
    except DraftConflict as exc:
        raise ServiceError("conflict", str(exc), 409) from None


ROUTES = [
    Route("/v1/media/review", media_endpoint(get_review), methods=["GET"]),
    Route("/v1/media/review/drafts/{id}/decision", media_endpoint(post_review_decision), methods=["POST"]),
    Route("/v1/media/review/story/decision", media_endpoint(post_story_decision), methods=["POST"]),
]
