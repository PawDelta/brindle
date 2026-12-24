"""Replies, listening, outreach and automation contract.

GET /outreach returns OutreachData, with the same target ID on entries across
tabs. POST /outreach/targets/{id}/decision takes action (edit and approve
with text, approve as written, skip or sent with optional final text) and
returns refreshed OutreachData. Drafts carry a
revision. Use it on decisions about an existing draft. One target decision
applies in every tab. Share the draft's state with Review and respect handoff
and rate limits.

GET /automation returns AutomationData plus pending offers. PUT
/automation/rules/{id} takes enabled and POST /automation/offers/{id}/decision
takes decision (accepted or declined). Both return refreshed automation data. Enabling
a rule or accepting an offer does not bypass outreach sending policy.
Off-state reads avoid opening SQLite and writes are refused.
"""

from functools import wraps

from starlette.routing import Route

from brindle.daemon.routes_media_support import media_endpoint
from brindle.media.batch import DraftConflict
from brindle.media.clock import Clock
from brindle.media.outreach import OutreachNotFound
from brindle.media.store import MediaStore
from brindle.service.errors import ServiceError


def _decision(handler):
    @wraps(handler)
    def checked(store: MediaStore, clock: Clock, params: dict, body: dict) -> dict:
        try:
            return handler(store, clock, params, body)
        except DraftConflict as exc:
            raise ServiceError("conflict", str(exc), 409) from None
        except OutreachNotFound as exc:
            raise ServiceError("not_found", str(exc), 404) from None

    return checked


def get_outreach(store: MediaStore, clock: Clock, params: dict, body: dict) -> dict:
    return store.outreach_data(clock)


@_decision
def post_outreach_decision(store: MediaStore, clock: Clock, params: dict, body: dict) -> dict:
    return store.outreach_decide(params["id"], body, clock)


def get_automation(store: MediaStore, clock: Clock, params: dict, body: dict) -> dict:
    return store.automation_data(clock)


@_decision
def put_automation_rule(store: MediaStore, clock: Clock, params: dict, body: dict) -> dict:
    return store.automation_set_rule(params["id"], body, clock)


@_decision
def post_automation_offer_decision(store: MediaStore, clock: Clock, params: dict, body: dict) -> dict:
    return store.automation_decide_offer(params["id"], body, clock)


ROUTES = [
    Route("/v1/media/outreach", media_endpoint(get_outreach), methods=["GET"]),
    Route("/v1/media/outreach/targets/{id}/decision",
          media_endpoint(post_outreach_decision, event="inbox.changed"), methods=["POST"]),
    Route("/v1/media/automation", media_endpoint(get_automation), methods=["GET"]),
    Route("/v1/media/automation/rules/{id}", media_endpoint(put_automation_rule), methods=["PUT"]),
    Route("/v1/media/automation/offers/{id}/decision",
          media_endpoint(post_automation_offer_decision, event="inbox.changed"), methods=["POST"]),
]
