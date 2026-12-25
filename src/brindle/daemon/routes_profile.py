"""The person's profile photo (brindle.profile_photo).

``GET /v1/profile/photo`` answers ``{"photo": <data URL or null>}``;
``PUT`` takes ``{"image": "data:image/png;base64,..."}`` (PNG, JPEG or WebP,
the app's 256px crop) and answers the same; ``DELETE`` removes it.
Anything that is not one of those images is refused (400 or 415).
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from starlette.routing import Route

from brindle import chat_cache, profile_photo
from brindle.daemon.routes_actions import _endpoint
from brindle.daemon.routes_chat import _expected_account
from brindle.db import DB
from brindle.pro import chat_link
from brindle.service.errors import ServiceError


def _photo_account(db: DB, params: dict) -> tuple[tuple[str, str, chat_link.ChatLink] | None, bool]:
    try:
        return _expected_account(db, params), True
    except ServiceError as e:
        if e.code == "invalid":
            raise
        if e.code != "chat_connecting":
            return None, False
    # An explicitly addressed edit can wait for entitlement confirmation if
    # this is still the link and cache the editor was shown. Send nothing yet.
    org, sub = params.get("expected_org"), params.get("expected_sub")
    link = chat_link.active()
    if not org or not sub or link is None or link.off or (org, sub) != (link.org, link.expected_sub):
        return None, False
    me = chat_cache.person(db, org, "me") or {}
    return ((org, sub, link), False) if me.get("sub") == sub and "photo" in me else (None, False)


def get_photo(db: DB, params: dict, body: dict) -> Any:
    with chat_link.cache_lock:
        photo = profile_photo.load()
        account, _ = _photo_account(db, params)
        if account is None:
            return {"photo": photo}
        org, sub, _ = account
        pending = chat_cache.person(db, org, "photo_pending") or {}
        return {"photo": photo, **({"team_pending": True} if pending.get("sub") == sub else {})}


def put_photo(db: DB, params: dict, body: dict) -> Any:
    return _change_photo(db, params, lambda: profile_photo.save(body.get("image")))


def delete_photo(db: DB, params: dict, body: dict) -> Any:
    return _change_photo(db, params, profile_photo.remove)


def _change_photo(db: DB, params: dict, change: Callable[[], str | None]) -> dict:
    # The local file and the pending edit are ordered together. Reconnect never
    # reads the file to decide what the person consented to share.
    with chat_link.cache_lock:
        account, verified = (None, False) if params.get("local_only") == "1" else _photo_account(db, params)
        photo = change()
        if account is not None:
            org, sub, _ = account
            chat_cache.set_person(db, org, "photo_pending", {"sub": sub, "image": photo})
    pending = account is not None and (not verified or account[2].flush_photo(db))
    return {"photo": photo, **({"team_pending": True} if pending else {})}


ROUTES = [
    Route("/v1/profile/photo", _endpoint(get_photo), methods=["GET"]),
    Route("/v1/profile/photo", _endpoint(put_photo, body_limit=profile_photo.request_limit), methods=["PUT"]),
    Route("/v1/profile/photo", _endpoint(delete_photo), methods=["DELETE"]),
]
