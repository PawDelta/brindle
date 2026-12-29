"""The person's profile photo (brindle.profile_photo).

``GET /v1/profile/photo`` answers ``{"photo": <data URL or null>}``;
``PUT`` takes ``{"image": "data:image/png;base64,..."}`` (PNG, JPEG or WebP,
the app's 256px crop) and answers the same; ``DELETE`` removes it.
Anything that is not one of those images is refused (400 or 415).
"""

from __future__ import annotations

from contextlib import contextmanager
from typing import Any

from starlette.routing import Route

from brindle import chat_cache, profile_photo
from brindle.daemon.routes_actions import _endpoint
from brindle.daemon.routes_chat import _expected_account, _fetch_photo
from brindle.db import DB
from brindle.pro import chat_link
from brindle.service.errors import ServiceError


def _photo_account(db: DB, params: dict) -> tuple[tuple[str, str, chat_link.ChatLink] | None, bool]:
    org, sub = params.get("expected_org"), params.get("expected_sub")
    if org is None and sub is None:
        return None, False
    try:
        return _expected_account(db, params), True
    except ServiceError as e:
        if e.code != "chat_connecting":
            raise
    # An explicitly addressed edit can wait for entitlement confirmation if
    # this is still the link and cache the editor was shown. Send nothing yet.
    link = chat_link.active()
    if not org or not sub or link is None or link.off or (org, sub) != (link.org, link.expected_sub):
        return None, False
    me = chat_cache.person(db, org, "me") or {}
    return ((org, sub, link), False) if me.get("sub") == sub else (None, False)


def get_photo(db: DB, params: dict, body: dict) -> Any:
    with chat_link.cache_lock:
        account, _ = _photo_account(db, params)
        if account is None:
            if params.get("expected_org") is not None or params.get("expected_sub") is not None:
                raise ServiceError("chat_connecting", "Team chat is still connecting", 503)
            return {"photo": profile_photo.load()}
        org, sub, link = account
        pending = chat_cache.person(db, org, "photo_pending") or {}
        if pending.get("sub") == sub:
            return {"photo": pending.get("image"), "team_pending": True}
        me = chat_cache.person(db, org, "me") or {}
        unshared = chat_cache.person(db, org, "photo_unshared") or {}
        if (isinstance(unshared, dict) and unshared.get("sub") == sub
                and "photo_version" in unshared and unshared["photo_version"] == me.get("photo")):
            return {"photo": unshared.get("image"), "team_unshared": True}
        # The local photo belongs only to signed-out mode. Team photos are owned
        # by the account, including when an older server has no photo route.
        if "photo" not in me:
            return {"photo": None, "team_unshared": True}
        version = me["photo"]
        if type(version) not in (str, int):
            return {"photo": None}

    @contextmanager
    def cache_guard():
        with chat_link.cache_lock:
            me = chat_cache.person(db, org, "me") or {}
            if chat_link.active() is not link or me.get("sub") != sub or me.get("photo") != version:
                raise ServiceError("chat_connecting", "Team chat is still connecting", 503)
            yield

    return {"photo": _fetch_photo(link, sub, version, cache_guard)}


def put_photo(db: DB, params: dict, body: dict) -> Any:
    return _change_photo(db, params, body.get("image"))


def delete_photo(db: DB, params: dict, body: dict) -> Any:
    return _change_photo(db, params, None, deleting=True)


def _change_photo(db: DB, params: dict, image: object, *, deleting: bool = False) -> dict:
    # Only an addressed edit may be shared. Signed-out edits change the local
    # photo and leave any explicitly authorized account delivery alone.
    with chat_link.cache_lock:
        account, verified = _photo_account(db, params)
        if account is None:
            if params.get("expected_org") is not None or params.get("expected_sub") is not None:
                raise ServiceError("chat_connecting", "Team chat is still connecting", 503)
        if deleting:
            photo = profile_photo.remove()
        elif account is None:
            photo = profile_photo.save(image)
        else:
            kind, raw = profile_photo.decode(image)
            photo = profile_photo._data_url(kind, raw)
        if account is not None:
            chat_cache.replace_pending_photo(db, photo, account[:2])
    if account is None:
        status = None
    else:
        status = account[2].flush_photo(db) if verified else "team_pending"
    return {"photo": photo, **({status: True} if status else {})}


ROUTES = [
    Route("/v1/profile/photo", _endpoint(get_photo), methods=["GET"]),
    Route("/v1/profile/photo", _endpoint(put_photo, body_limit=profile_photo.request_limit), methods=["PUT"]),
    Route("/v1/profile/photo", _endpoint(delete_photo), methods=["DELETE"]),
]
