"""The local catch-up report and its actions."""

from starlette.routing import Route

from brindle.daemon.routes_media_support import media_endpoint
from brindle.media import entry, missed
from brindle.media.clock import Clock
from brindle.media.store import MediaStore


def get_missed(store: MediaStore, clock: Clock, params: dict, body: dict) -> dict:
    return missed.report(store)


def post_dismiss(store: MediaStore, clock: Clock, params: dict, body: dict) -> dict:
    missed.dismiss(store, params["id"])
    return missed.report(store)


def post_draft(store: MediaStore, clock: Clock, params: dict, body: dict) -> dict:
    return entry.draft_missed(store, params["id"], clock)


def post_interest(store: MediaStore, clock: Clock, params: dict, body: dict) -> dict:
    missed.notify_interest(store, clock)
    return missed.report(store)


ROUTES = [
    Route("/v1/media/missed", media_endpoint(get_missed), methods=["GET"]),
    Route("/v1/media/missed/{id}/dismiss", media_endpoint(post_dismiss, event="media.missed_changed"), methods=["POST"]),
    Route("/v1/media/missed/{id}/draft", media_endpoint(post_draft, event="inbox.changed"), methods=["POST"]),
    Route("/v1/media/missed/interest", media_endpoint(post_interest, event="inbox.changed"), methods=["POST"]),
]
