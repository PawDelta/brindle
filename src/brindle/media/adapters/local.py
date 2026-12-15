"""Bind local publishing adapters to saved accounts and keystore credentials."""

from __future__ import annotations

import http.client
import logging
import re
from collections.abc import Iterable
from contextlib import closing
from json import dumps, loads
from typing import Any
from urllib.parse import urlsplit

from brindle import airgap, keystore
from brindle.media import settings
from brindle.media.adapters import Adapter, HttpResponse
from brindle.media.adapters.bluesky import BlueskyAdapter
from brindle.media.adapters.linkedin import LinkedInAdapter
from brindle.media.adapters.x import XAdapter
from brindle.media.sources.transport import _IO_SECONDS, _MAX_BYTES, _connect_public
from brindle.media.sources.website import public_web_url
from brindle.media.store import MediaStore
from brindle.media.types import Account, Platform

log = logging.getLogger(__name__)

_ADAPTERS = {Platform.X: XAdapter, Platform.BLUESKY: BlueskyAdapter, Platform.LINKEDIN: LinkedInAdapter}


def build_adapters(accounts: Iterable[Account], *, local_store: MediaStore | None = None) -> dict[str, Adapter]:
    """Use local credentials when running locally and keep previews as the default."""
    adapters: dict[str, Adapter] = {}
    for account in accounts:
        live = None
        if local_store is not None and not account.dry_run and not airgap.enabled():
            live = _live_adapter(local_store, account)
        adapters[account.id] = live if live is not None else _ADAPTERS[account.platform]()
    return adapters


def _live_adapter(store: MediaStore, account: Account) -> Adapter | None:
    # Like source credentials, the keystore record holds the bearer token as "value".
    # Bluesky records also hold did and optional pds; LinkedIn holds author and api_version.
    if not re.fullmatch(r"[A-Za-z0-9_-]+", account.id):
        return None
    try:
        record = keystore.default_store(
            f"brindle-media-{account.platform.value}", account.id, label="brindle Media",
        ).load() or {}
    except (keystore.CredentialError, OSError):
        log.warning("Media could not read an account credential")
        return None

    token = record.get("value")
    if not isinstance(token, str) or not re.fullmatch(r"[A-Za-z0-9._~+/-]+=*", token):
        return None
    if account.platform is Platform.BLUESKY:
        did = record.get("did")
        pds = record.get("pds", "https://bsky.social")
        if not isinstance(did, str) or not did.startswith("did:") or not isinstance(pds, str):
            return None
        try:
            parsed = urlsplit(public_web_url(pds))
        except ValueError:
            return None
        if parsed.scheme != "https" or parsed.path != "/" or "?" in pds or "#" in pds:
            return None
        origin = f"https://{parsed.netloc}"
        return BlueskyAdapter(_Transport(store, account, origin, token), account=account,
                              dry_run=False, did=did, pds=origin)
    if account.platform is Platform.LINKEDIN:
        author = record.get("author")
        version = record.get("api_version")
        if (not isinstance(author, str) or not author.startswith(("urn:li:person:", "urn:li:organization:"))
                or not isinstance(version, str) or not re.fullmatch(r"[0-9]{6}", version)):
            return None
        return LinkedInAdapter(_Transport(store, account, "https://api.linkedin.com", token),
                               account=account, dry_run=False, author=author, api_version=version)
    return XAdapter(_Transport(store, account, "https://api.x.com", token), account=account, dry_run=False)


class _Transport:
    def __init__(self, store: MediaStore, account: Account, origin: str, token: str) -> None:
        self._store = store
        self._account = account
        self._origin = origin
        self._token = token

    def request(self, method: str, url: str, *, account: Account | None,
                json: dict[str, Any] | None, headers: dict[str, str]) -> HttpResponse:
        if not settings.is_enabled(self._store):
            raise ValueError("Media is off")
        airgap.guard(url, "Media publishing")
        parsed = urlsplit(url)
        origin = f"{parsed.scheme}://{parsed.netloc}"
        headers = {"Accept": "application/json", **headers}
        if account is None:
            if (self._account.platform is not Platform.BLUESKY or method != "GET"
                    or origin != "https://public.api.bsky.app"):
                raise ValueError("Invalid public Media request")
        elif account != self._account or origin != self._origin:
            raise ValueError("Media request does not match its account")
        else:
            headers["Authorization"] = f"Bearer {self._token}"

        body = None
        if json is not None:
            body = dumps(json).encode()
            headers["Content-Type"] = "application/json"
        target = parsed.path + (f"?{parsed.query}" if parsed.query else "")
        with closing(http.client.HTTPSConnection(parsed.hostname, parsed.port, timeout=_IO_SECONDS)) as client:
            client._create_connection = _connect_public
            client.request(method, target, body, headers)
            with client.getresponse() as response:
                if not 200 <= response.status < 300:
                    return HttpResponse(response.status)
                data = response.read(_MAX_BYTES + 1)
                if len(data) > _MAX_BYTES:
                    raise ValueError("Media response is too large")
                payload = loads(data) if data else {}
                if not isinstance(payload, dict):
                    raise ValueError("Invalid Media response")
                return HttpResponse(response.status, payload, dict(response.getheaders()))
