"""Calendar, drafts and composer contract.

GET /calendar returns CalendarData, merging saved compositions with engine
drafts and queue deliveries. POST /calendar/drafts creates a composition and
PUT /calendar/drafts/{id} revises a saved one (revision required on update).
Both take text, date (ISO local day), optional link and opening, status
(draft or scheduled), and slots with accountId and optional RFC 3339 dueAt.
A POST with unposted true is refused (409) if a post, draft or email already
uses one of its sourceItemIds.
They return the saved CalPost with revision and its account slots. DELETE
on the same draft URL takes the last-read revision and cancels unsent slots.

Saving a draft creates no delivery. Scheduling binds each account to its own
engine draft/revision and uses the canonical queue. Treat requested times as
earliest times, subject to its pacing and caps. Sent revisions cannot be
edited or scheduled again. Off-state reads avoid opening SQLite and writes
are refused.
"""

from starlette.routing import Route

from brindle.daemon.routes_media_support import media_endpoint
from brindle.media.clock import Clock
from brindle.media.store import MediaStore


def get_calendar(store: MediaStore, clock: Clock, params: dict, body: dict) -> dict:
    return store.calendar_data(clock)


def save_calendar_draft(store: MediaStore, clock: Clock, params: dict, body: dict) -> dict:
    return store.calendar_save_draft(params.get("id"), body, clock)


def delete_calendar_draft(store: MediaStore, clock: Clock, params: dict, body: dict) -> dict:
    return store.calendar_delete_draft(params["id"], body.get("revision"), clock)


ROUTES = [
    Route("/v1/media/calendar", media_endpoint(get_calendar), methods=["GET"]),
    Route("/v1/media/calendar/drafts", media_endpoint(save_calendar_draft), methods=["POST"]),
    Route("/v1/media/calendar/drafts/{id}", media_endpoint(save_calendar_draft), methods=["PUT"]),
    Route("/v1/media/calendar/drafts/{id}", media_endpoint(delete_calendar_draft), methods=["DELETE"]),
]
