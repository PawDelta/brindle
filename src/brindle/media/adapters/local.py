"""Bind local publishing adapters to saved accounts and keystore credentials."""

from __future__ import annotations

import http.client
import logging
import re
from collections.abc import Iterable, Iterator
from contextlib import closing
from itertools import chain
from json import dumps, loads
from typing import Any, BinaryIO
from urllib.parse import SplitResult, urlsplit
from uuid import uuid4

from brindle import airgap, keystore, private_file
from brindle.media import files, settings
from brindle.media.adapters import Adapter, HttpResponse, SignInRequired, sign_in_rejected
from brindle.media.adapters.bluesky import BlueskyAdapter
from brindle.media.adapters.facebook import FacebookAdapter
from brindle.media.adapters.instagram import InstagramAdapter
from brindle.media.adapters.linkedin import LinkedInAdapter
from brindle.media.adapters.tiktok import TikTokAdapter
from brindle.media.adapters.x import XAdapter
from brindle.media.adapters.youtube import VISIBILITIES as YOUTUBE_VISIBILITIES, YouTubeAdapter
from brindle.media.sources import SourceError
from brindle.media.sources.transport import _IO_SECONDS, _MAX_BYTES, _connect_public
from brindle.media.sources.website import public_web_url
from brindle.media.store import MediaStore
from brindle.media.types import Account, Platform

log = logging.getLogger(__name__)

_ADAPTERS = {
    Platform.X: XAdapter, Platform.BLUESKY: BlueskyAdapter, Platform.LINKEDIN: LinkedInAdapter,
    Platform.INSTAGRAM: InstagramAdapter, Platform.FACEBOOK: FacebookAdapter,
    Platform.YOUTUBE: YouTubeAdapter, Platform.TIKTOK: TikTokAdapter,
}
_MAX_UPLOAD_BYTES = 512_000_000
_CHUNK = 1_000_000


def build_adapters(accounts: Iterable[Account], *, local_store: MediaStore | None = None) -> dict[str, Adapter]:
    """Use local credentials when running locally and keep previews as the default.

    Offline, a live account gets no adapter, so its posts wait instead of going out as previews."""
    adapters: dict[str, Adapter] = {}
    for account in accounts:
        live = None
        if local_store is not None and not account.dry_run:
            if airgap.enabled():
                continue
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
    if account.platform in (Platform.INSTAGRAM, Platform.FACEBOOK):
        # Graph API accounts: an Instagram user id or a Facebook Page id, and the Graph version.
        version = record.get("api_version", "v26.0")
        key = "ig_user_id" if account.platform is Platform.INSTAGRAM else "page_id"
        owner = record.get(key)
        if (not isinstance(owner, str) or not re.fullmatch(r"[0-9]{1,30}", owner)
                or not isinstance(version, str) or not re.fullmatch(r"v[0-9]{1,2}\.[0-9]", version)):
            return None
        transport = _Transport(store, account, "https://graph.facebook.com", token)
        if account.platform is Platform.INSTAGRAM:
            return InstagramAdapter(transport, account=account, dry_run=False, ig_user_id=owner, api_version=version)
        return FacebookAdapter(transport, account=account, dry_run=False, page_id=owner, api_version=version)
    if account.platform is Platform.YOUTUBE:
        visibility = record.get("visibility", "private")
        if visibility not in YOUTUBE_VISIBILITIES:
            return None
        return YouTubeAdapter(_Transport(store, account, "https://www.googleapis.com", token),
                              account=account, dry_run=False, visibility=visibility)
    if account.platform is Platform.TIKTOK:
        return TikTokAdapter(_Transport(store, account, "https://open.tiktokapis.com", token),
                             account=account, dry_run=False)
    return XAdapter(_Transport(store, account, "https://api.x.com", token), account=account, dry_run=False)


def _pieces(stream, size: int) -> Iterator[bytes]:
    """The next ``size`` bytes of ``stream``, a chunk at a time."""
    while size > 0 and (piece := stream.read(min(_CHUNK, size))):
        size -= len(piece)
        yield piece


def _bad_request(response: http.client.HTTPResponse) -> HttpResponse:
    """Read a bounded error envelope for credential checks. Invalid bodies keep their HTTP status."""
    try:
        data = response.read(_MAX_BYTES + 1)
        payload = loads(data) if data and len(data) <= _MAX_BYTES else {}
    except (http.client.HTTPException, OSError, ValueError, RecursionError):
        payload = {}
    return HttpResponse(response.status, payload if isinstance(payload, dict) else {})


class _Transport:
    def __init__(self, store: MediaStore, account: Account, origin: str, token: str) -> None:
        self._store = store
        self._account = account
        self._origin = origin
        self._token = token

    def put_media(self, account: Account, upload_url: str, source_url: str, content_type: str) -> HttpResponse:
        """Stream a media file (kept here, or public) to an upload URL on this account's own origin."""
        target = self._upload_target(account, upload_url)
        if f"{target.scheme}://{target.netloc}" != self._origin:
            raise ValueError("Media upload does not match its account")
        if files.is_local(source_url):
            path = files.path_of(source_url)
            with path.open("rb") as kept:
                size = path.stat().st_size
                return self._send("PUT", target, _pieces(kept, size), size,
                                  {"Authorization": f"Bearer {self._token}", "Content-Type": content_type})
        airgap.guard(source_url, "Media publishing")
        source = urlsplit(public_web_url(source_url))
        if source.scheme != "https":
            raise ValueError("Media upload does not match its account")
        with closing(http.client.HTTPSConnection(source.hostname, source.port, timeout=_IO_SECONDS)) as reader:
            reader._create_connection = _connect_public
            reader.request("GET", source.path + (f"?{source.query}" if source.query else ""))
            with reader.getresponse() as got:
                length = got.getheader("Content-Length", "")
                if got.status != 200:
                    return HttpResponse(got.status)
                if not length.isdigit() or not 0 < int(length) <= _MAX_UPLOAD_BYTES:
                    raise ValueError("Media file has no usable size")
                size = int(length)
                return self._send("PUT", target, _pieces(got, size), size,
                                  {"Authorization": f"Bearer {self._token}", "Content-Type": content_type})

    def fetch_media(self, url: str, limit: int) -> BinaryIO:
        """Stage a public attachment without sending any account credentials."""
        if not settings.is_enabled(self._store):
            raise ValueError("Media is off")
        try:
            airgap.guard(url, "Media publishing")
        except airgap.AirGapError:
            raise ValueError("Media is off") from None
        source = urlsplit(public_web_url(url))
        if source.scheme != "https":
            raise ValueError("Media requires HTTPS")
        folder = files._folder()
        folder.mkdir(parents=True, exist_ok=True)
        staged = private_file.open_temp(folder)
        try:
            with closing(http.client.HTTPSConnection(source.hostname, source.port, timeout=_IO_SECONDS)) as reader:
                reader._create_connection = _connect_public
                reader.request("GET", source.path + (f"?{source.query}" if source.query else ""))
                with reader.getresponse() as response:
                    if response.status != 200:
                        raise ValueError("Media could not be read")
                    for piece in _pieces(response, limit + 1):
                        staged.write(piece)
                    if staged.tell() > limit:
                        raise ValueError("Media exceeds the upload limit")
        except (SourceError, http.client.HTTPException):
            staged.close()
            raise ValueError("Media could not be read") from None
        except BaseException:
            staged.close()
            raise
        return staged

    def send_media(self, account: Account, method: str, url: str, stream: BinaryIO, size: int,
                   content_type: str) -> HttpResponse:
        target = self._upload_target(account, url)
        headers = {"Content-Type": content_type}
        if (account.platform is Platform.BLUESKY and method == "POST"
                and f"{target.scheme}://{target.netloc}" == self._origin
                and target.path == "/xrpc/com.atproto.repo.uploadBlob"):
            headers["Authorization"] = f"Bearer {self._token}"
        elif (account.platform is Platform.LINKEDIN and method == "PUT"
              and target.netloc == "www.linkedin.com" and target.path.startswith("/dms-uploads/")):
            if content_type.startswith("image/"):
                headers["Authorization"] = f"Bearer {self._token}"
        else:
            raise ValueError("Media upload does not match its account")
        return self._send(method, target, _pieces(stream, size), size, headers)

    def put_range(self, account: Account, upload_url: str, source_url: str, first: int, last: int) -> HttpResponse:
        """Send bytes ``first`` to ``last`` of a file kept here to TikTok's upload address, which carries its
        own authority (no token goes with it) and is on TikTok's own domain."""
        target = self._upload_target(account, upload_url)
        if self._account.platform is not Platform.TIKTOK or not (target.hostname or "").endswith(".tiktokapis.com"):
            raise ValueError("Media upload does not match its account")
        path = files.path_of(source_url)
        total, size = path.stat().st_size, last - first + 1
        with path.open("rb") as kept:
            kept.seek(first)
            return self._send("PUT", target, _pieces(kept, size), size, {
                "Content-Type": files.content_type(source_url),
                "Content-Range": f"bytes {first}-{last}/{total}",
            })

    def post_file(self, account: Account, url: str, fields: dict[str, str], source_url: str) -> HttpResponse:
        """POST a file kept here as multipart ``source`` beside ``fields``, to this account's own origin."""
        target = self._upload_target(account, url)
        if f"{target.scheme}://{target.netloc}" != self._origin:
            raise ValueError("Media upload does not match its account")
        path = files.path_of(source_url)
        boundary = uuid4().hex
        head = "".join(f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'
                       for name, value in fields.items())
        head += (f'--{boundary}\r\nContent-Disposition: form-data; name="source"; filename="{path.name}"\r\n'
                 f"Content-Type: {files.content_type(source_url)}\r\n\r\n")
        before, after = head.encode(), f"\r\n--{boundary}--\r\n".encode()
        with path.open("rb") as kept:
            size = path.stat().st_size
            return self._send("POST", target, chain([before], _pieces(kept, size), [after]),
                              len(before) + size + len(after),
                              {"Authorization": f"Bearer {self._token}",
                               "Content-Type": f"multipart/form-data; boundary={boundary}"})

    def _upload_target(self, account: Account, url: str) -> SplitResult:
        if not settings.is_enabled(self._store):
            raise ValueError("Media is off")
        airgap.guard(url, "Media publishing")
        target = urlsplit(url)
        if account != self._account or target.scheme != "https":
            raise ValueError("Media upload does not match its account")
        return target

    def _send(self, method: str, target: SplitResult, pieces: Iterable[bytes], length: int,
              headers: dict[str, str]) -> HttpResponse:
        with closing(http.client.HTTPSConnection(target.hostname, target.port, timeout=_IO_SECONDS)) as writer:
            writer._create_connection = _connect_public
            writer.putrequest(method, target.path + (f"?{target.query}" if target.query else ""))
            for name, value in (*headers.items(), ("Content-Length", str(length))):
                writer.putheader(name, value)
            writer.endheaders()
            for piece in pieces:
                writer.send(piece)
            with writer.getresponse() as done:
                if done.status in (400, 401) and "Authorization" in headers:
                    response = _bad_request(done) if done.status == 400 else HttpResponse(done.status)
                    if sign_in_rejected(self._account.platform, response):
                        raise SignInRequired
                    return response
                data = done.read(_MAX_BYTES + 1)
                payload = loads(data) if data and 200 <= done.status < 300 else {}
                return HttpResponse(done.status, payload if isinstance(payload, dict) else {},
                                    dict(done.getheaders()))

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
            headers["Content-Type"] = "application/json; charset=UTF-8"
        target = parsed.path + (f"?{parsed.query}" if parsed.query else "")
        with closing(http.client.HTTPSConnection(parsed.hostname, parsed.port, timeout=_IO_SECONDS)) as client:
            client._create_connection = _connect_public
            client.request(method, target, body, headers)
            with client.getresponse() as response:
                if response.status == 400 and account is not None:
                    return _bad_request(response)
                if not 200 <= response.status < 300:
                    return HttpResponse(response.status)
                data = response.read(_MAX_BYTES + 1)
                if len(data) > _MAX_BYTES:
                    raise ValueError("Media response is too large")
                payload = loads(data) if data else {}
                if not isinstance(payload, dict):
                    raise ValueError("Invalid Media response")
                return HttpResponse(response.status, payload, dict(response.getheaders()))
