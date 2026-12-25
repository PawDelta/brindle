"""The desktop daemon's credentialed connection to the Media HTTP API."""

from __future__ import annotations

import http.client
import json
import re
from base64 import urlsafe_b64decode
from collections.abc import Iterator
from contextlib import ExitStack, closing, contextmanager, nullcontext, suppress
from io import BytesIO
from shutil import copyfileobj
from typing import BinaryIO
from urllib.parse import quote, urlsplit
from uuid import UUID, uuid4

from brindle import airgap, filelock, keystore, private_file
from brindle.media import entry, settings
from brindle.media.release_link import DEFAULT_BASE, media_keychain
from brindle.media.store import MediaStore
from brindle.service.errors import ServiceError

_IO_SECONDS = 10
_MODEL_IO_SECONDS = 60
_ERROR_LIMIT = 8192
_SERVER = urlsplit(DEFAULT_BASE)

LOCAL_STORE = "local"
STORE_PARAM = "_media_store"        # the store a request was meant for, as status() named it


def _vault():
    return media_keychain("server-session", "brindle Media server session")


def store_identity() -> str:
    """An opaque name for the store Media uses now: the session marker's revision (never its token), or this Mac's."""
    try:
        return settings.server_session_path().read_text(encoding="ascii")
    except FileNotFoundError:
        return LOCAL_STORE


def require_store(expected: str | None, selected: str) -> None:
    """Refuse a write meant for another store. A caller that names none (``expected`` is None) is not checked."""
    if expected is not None and expected != selected:
        raise ServiceError("media_store_changing", "The Media store changed while the request was in progress.", 409)


def status() -> dict[str, bool | str]:
    store = store_identity()
    return {
        "connected": store != LOCAL_STORE,
        "available": not airgap.enabled() and keystore.backend_name() in ("keychain", "secret-service"),
        "store": store,
    }


def _require_empty_local_queue(store: MediaStore) -> None:
    if not store.exists():
        return
    count = store.conn.execute(
        """SELECT (SELECT count(*) FROM media_drafts d
           WHERE d.state = 'approved' OR (d.state = 'scheduled' AND EXISTS (
               SELECT 1 FROM media_deliveries q WHERE q.draft_id = d.id AND q.revision = d.revision
               AND (q.state IN ('scheduled', 'deferred', 'hosted_pending', 'hosted', 'sending', 'pending')
                    OR q.state = 'reconcile_required' AND q.pending_json IS NOT NULL)
           ))) + (SELECT count(*) FROM media_email_drafts
                   WHERE state IN ('approved', 'scheduled')
                   AND delivery_state IN ('queued', 'sending', 'unconfirmed', 'scheduled'))
               + (SELECT count(*) FROM media_launch_posts p JOIN media_launches l ON l.id = p.launch_id
                  WHERE l.state = 'running' AND p.approved_at IS NOT NULL
                    AND NOT EXISTS (SELECT 1 FROM media_calendar_slots s
                                    WHERE s.post_id = p.post_id AND s.draft_id IS NOT NULL)
                    AND (EXISTS (SELECT 1 FROM media_calendar_slots s WHERE s.post_id = p.post_id)
                         OR EXISTS (SELECT 1 FROM media_email_drafts e
                                    WHERE e.post_id = p.post_id AND e.state = 'awaiting_approval'))
                    AND NOT EXISTS (SELECT 1 FROM media_email_drafts e WHERE e.post_id = p.post_id
                                    AND e.state = 'scheduled' AND e.delivery_state = 'queued'))"""
    ).fetchone()[0]
    if count:
        raise ServiceError("conflict", f"{count} posts are still scheduled on this Mac. Send or cancel them first.", 409)


@contextmanager
def _local_runner() -> Iterator[MediaStore]:
    with closing(MediaStore()) as store, ExitStack() as stack:
        try:
            stack.enter_context(entry._run_lock(store))
        except BlockingIOError:
            _require_empty_local_queue(store)
            raise ServiceError("conflict", "The local Media runner is busy. Connect after it finishes.", 409) from None
        yield store


def set_session(token: str, *, locked_store: MediaStore | None = None) -> None:
    """Validate and store a session. If supplied, locked_store already owns the runner lock."""
    if not token or not all(33 <= ord(char) <= 126 for char in token):
        raise ServiceError("invalid", "Enter a valid Media session token.")
    client = MediaServerClient(token)
    with BytesIO() as output:
        status, _ = client.request("GET", "/media/switch", "", None, "", output)
        if status >= 400:
            raise client.response_error(status, output)
        if status != 200:
            raise ServiceError("media_server", "The server returned an invalid Media response.", 502)
        try:
            data = json.load(output)
        except ValueError:
            data = None
        if not isinstance(data, dict) or not isinstance(data.get("enabled"), bool):
            raise ServiceError("media_server", "The server returned an invalid Media response.", 502)
    marker = settings.server_session_path()
    local = _local_runner() if locked_store is None else nullcontext(locked_store)
    with local as store, filelock.locked(marker.with_suffix(".lock")):
        enabled = store.switch_allows_media()
        enable_hosted = enabled and not marker.exists() and not data["enabled"]
        with store.transaction() if store.exists() else nullcontext():
            _require_empty_local_queue(store)
            store.set_switch(False)
            vault, previous = _vault(), None
            try:
                if marker.exists():
                    with keystore.uncached_reading():
                        previous = vault.load()
                revision = uuid4().hex
                vault.save({"token": token, "revision": revision})
                private_file.write_text(marker, revision)
            except Exception as exc:
                if previous is not None:        # the marker still names the session before: keep that one working
                    with suppress(keystore.CredentialError):
                        vault.save(previous)
                if enabled and not marker.exists():
                    store.set_switch(True)
                if isinstance(exc, keystore.CredentialError):
                    raise ServiceError("unavailable", "Could not save the Media session in the OS keychain.", 503) from None
                raise
        if enable_hosted:
            # The saved session can still be used to enable hosted Media if this request fails.
            with BytesIO(b'{"enabled": true}') as body, BytesIO() as output, suppress(ServiceError):
                client.request("PUT", "/media/switch", "", body, "application/json", output)


def exchange_session(code: str, verifier: str) -> None:
    """Redeem the browser's one-time code without returning the session to the app."""
    if not 0 < len(code) <= 128 or not re.fullmatch(r"[A-Za-z0-9._~-]{43,128}", verifier):
        raise ServiceError("invalid", "The Media sign-in response is invalid.")
    if not status()["available"]:
        raise ServiceError("unavailable", "Media sign-in is unavailable.", 503)
    with _local_runner() as store:
        _require_empty_local_queue(store)
        set_session(_redeem_code(code, verifier), locked_store=store)


def _redeem_code(code: str, verifier: str) -> str:
    with BytesIO(json.dumps({"code": code, "code_verifier": verifier}).encode()) as body, BytesIO() as output:
        http_status, _ = _request("POST", "/auth/signin/brindle/exchange", {"Content-Type": "application/json"}, body, output)
        if http_status != 200:
            raise ServiceError("media_sign_in", "The Media server refused the sign-in.", 403 if http_status == 401 else 502)
        try:
            reply = json.load(output)
        except ValueError:
            reply = None
    token = reply.get("session_token") if isinstance(reply, dict) else None
    if not isinstance(token, str) or not token:
        raise ServiceError("media_sign_in", "The Media server did not issue a session.", 502)
    return token


def disconnect() -> None:
    marker = settings.server_session_path()
    with filelock.locked(marker.with_suffix(".lock")):
        if marker.exists():
            try:
                vault = _vault()
                with keystore.uncached_reading():
                    if vault.load() is not None and not vault.delete():
                        raise keystore.CredentialError("Could not delete the Media session.")
            except keystore.CredentialError:
                raise ServiceError("unavailable", "Could not remove the Media session from the OS keychain.", 503) from None
            marker.unlink()


class MediaServerClient:
    def __init__(self, token: str, *, revision: str = ""):
        self._token = token
        self._revision = revision

    @property
    def revision(self) -> str:
        return self._revision

    def posting_identity(self) -> tuple[str, str]:
        # The claim only supplies the URL's team. The server verifies the signed token and membership.
        try:
            claims = self._token.split(".")[1]
            team = str(UUID(json.loads(urlsafe_b64decode(claims + "=" * (-len(claims) % 4)))["team"]))
        except (ValueError, IndexError, KeyError, TypeError, AttributeError, RecursionError):
            raise ServiceError("signed_out", "Sign in to the Encore server first.", 403) from None
        return team, self._revision

    @classmethod
    def connected(cls) -> MediaServerClient | None:
        marker = settings.server_session_path()
        if not marker.exists():
            return None
        with filelock.locked(marker.with_suffix(".lock")):
            try:
                revision = marker.read_text(encoding="ascii")
            except FileNotFoundError:
                return None
            try:
                vault = _vault()
                record = vault.load() or {}
                if record.get("revision") != revision:
                    # Another process may have updated a locally cached keychain entry.
                    with keystore.uncached_reading():
                        record = vault.load() or {}
            except keystore.CredentialError:
                record = {}
            token = record.get("token")
            if record.get("revision") == revision and isinstance(token, str) and token:
                return cls(token, revision=revision)
            raise ServiceError("unavailable", "The Media session is unavailable in the OS keychain.", 503)

    def request(
        self, method: str, path: str, query: str, body: BinaryIO | None, content_type: str, output: BinaryIO,
        *, model_backed: bool = False,
    ) -> tuple[int, str]:
        if any(segment in (".", "..") for segment in path.split("/")):
            raise ServiceError("invalid", "Invalid Media resource path.")

        return self._authenticated_request(method, "/api" + quote(path, safe="/"), query, body, content_type,
                                           output, model_backed=model_backed)

    def posting_request(self, method: str, path: str, body: dict | None) -> tuple[int, dict]:
        with ExitStack() as stack, BytesIO() as output:
            payload = stack.enter_context(BytesIO(json.dumps(body).encode())) if body is not None else None
            http_status, _ = self._authenticated_request(method, path, "", payload, "application/json", output)
            try:
                data = json.load(output)
            except (ValueError, RecursionError):
                data = None
            return http_status, data if isinstance(data, dict) else {}

    def _authenticated_request(
        self, method: str, target: str, query: str, body: BinaryIO | None, content_type: str, output: BinaryIO,
        *, model_backed: bool = False,
    ) -> tuple[int, str]:
        if query:
            target += "?" + query
        headers = {"Authorization": f"Bearer {self._token}"}
        if body is not None:
            headers["Content-Type"] = content_type
        return _request(method, target, headers, body, output,
                        io_seconds=_MODEL_IO_SECONDS if model_backed else _IO_SECONDS)

    def response_error(self, status: int, output: BinaryIO) -> ServiceError:
        default_code = {401: "signed_out", 404: "not_found", 409: "conflict"}.get(status, "media_server")
        default_message = "Sign in to Media again." if status == 401 else "The Media server refused the request."
        raw = output.read(_ERROR_LIMIT + 1)
        try:
            reply = json.loads(raw) if len(raw) <= _ERROR_LIMIT else None
        except (ValueError, RecursionError):
            reply = None
        code, message = default_code, default_message
        if isinstance(reply, dict):
            error = reply.get("error")
            if isinstance(error, dict):
                upstream_code = error.get("code")
                if (status != 401 and isinstance(upstream_code, str) and self._token not in upstream_code
                        and re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", upstream_code)):
                    code = upstream_code
                detail = error.get("message")
            else:
                detail = reply.get("detail")
            if isinstance(detail, str) and detail.strip():
                message = detail.replace(self._token, "[redacted]")[:_ERROR_LIMIT]
        # The shell reserves a 401 for an expired daemon credential.
        return ServiceError(code, message, 403 if status == 401 else status)


def _request(
    method: str, target: str, headers: dict[str, str], body: BinaryIO | None, output: BinaryIO,
    *, io_seconds: int = _IO_SECONDS,
) -> tuple[int, str]:
    if airgap.enabled():
        raise ServiceError("unavailable", "The Media server is unavailable in air-gap mode.", 503)
    try:
        connection = http.client.HTTPSConnection(_SERVER.hostname, _SERVER.port, timeout=io_seconds)
        with closing(connection):
            connection.request(method, _SERVER.path + target, body=body, headers=headers)
            with connection.getresponse() as response:
                if 300 <= response.status < 400:
                    raise ServiceError("media_server", "The Media server redirected the request.", 502)
                if response.status < 400:
                    copyfileobj(response, output)
                else:
                    output.write(response.read(_ERROR_LIMIT + 1))
                output.seek(0)
                return response.status, response.getheader("Content-Type", "application/json")
    except (http.client.HTTPException, OSError, ValueError):
        raise ServiceError("unavailable", "Could not reach the Media server.", 503) from None
