"""The person's profile photo (brindle.profile_photo).

``GET /v1/profile/photo`` answers ``{"photo": <data URL or null>}``;
``PUT`` takes ``{"image": "data:image/png;base64,..."}`` (PNG, JPEG or WebP,
the app's 256px crop) and answers the same; ``DELETE`` removes it.
Anything that is not one of those images is refused (400 or 415).
"""

from __future__ import annotations

from typing import Any

from starlette.routing import Route

from brindle import profile_photo
from brindle.daemon.routes_actions import _endpoint
from brindle.db import DB


def get_photo(db: DB, params: dict, body: dict) -> Any:
    return {"photo": profile_photo.load()}


def put_photo(db: DB, params: dict, body: dict) -> Any:
    return {"photo": profile_photo.save(body.get("image"))}


def delete_photo(db: DB, params: dict, body: dict) -> Any:
    profile_photo.remove()
    return {"photo": None}


ROUTES = [
    Route("/v1/profile/photo", _endpoint(get_photo), methods=["GET"]),
    Route("/v1/profile/photo", _endpoint(put_photo, body_limit=profile_photo.request_limit), methods=["PUT"]),
    Route("/v1/profile/photo", _endpoint(delete_photo), methods=["DELETE"]),
]
