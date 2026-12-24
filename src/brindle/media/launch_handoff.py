"""Hand a launch brief from a brindle session to its configured Media team.

POST {base}/api/v1/launches over HTTPS with Authorization: Bearer <team key>.
JSON fields: name, day (ISO date YYYY-MM-DD), notes, page_url (URL or null),
and idempotency_key. The default key is a SHA-256 hash of the brief. A 2xx
or 409 acknowledges the launch and returns JSON with launch_url, the HTTPS
link for the newly created or existing launch.
"""

from __future__ import annotations

import json
from datetime import date
from hashlib import sha256
from urllib.parse import unquote, urlsplit

from brindle import airgap
from brindle.media import release_link, settings
from brindle.service.errors import ServiceError

_LAUNCH_PATH = "/api/v1/launches"
_REPLY_LIMIT = 8192


def launch(
    name: str, day: str, notes: str, page_url: str | None = None, idempotency_key: str | None = None,
) -> str | None:
    """Return the Media link, or None when there is no team key."""
    connection = release_link.team_connection()
    if connection is None:
        return None
    settings.require_staff()
    if airgap.enabled():
        raise ServiceError("unavailable", "Media is unavailable in air-gap mode.", 503)
    if not name.strip():
        raise ServiceError("invalid", "Enter a launch name.")
    try:
        iso_day = date.fromisoformat(day).isoformat()
    except ValueError:
        iso_day = None
    if day != iso_day:
        raise ServiceError("invalid", "Enter the launch day as YYYY-MM-DD.")

    payload = {"name": name, "day": day, "notes": notes, "page_url": page_url}
    payload["idempotency_key"] = idempotency_key or sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()
    base, key = connection
    try:
        with release_link.post_team_json(base, key, _LAUNCH_PATH, payload) as response:
            accepted = 200 <= response.status < 300 or response.status == 409
            raw = response.read(_REPLY_LIMIT + 1) if accepted else b""
    except Exception:
        raise ServiceError("unavailable", "Could not reach the Media server.", 503) from None
    if not accepted:
        raise ServiceError("media_server", "Media refused the launch handoff.", 502)

    try:
        reply = json.loads(raw) if len(raw) <= _REPLY_LIMIT else None
        link = reply.get("launch_url") if isinstance(reply, dict) else None
        if isinstance(link, str) and all(33 <= ord(char) <= 126 for char in link):
            url = urlsplit(link)
            if url.scheme == "https" and url.hostname and url.username is None and key not in unquote(link):
                return link
    except (ValueError, RecursionError):
        pass
    raise ServiceError("media_server", "Media did not return a launch link.", 502)
