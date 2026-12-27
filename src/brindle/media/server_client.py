"""The desktop daemon's credentialed connection to the Media HTTP API."""

from __future__ import annotations

import http.client
import json
import queue
import re
import time
from base64 import urlsafe_b64decode
from collections.abc import Callable, Iterator
from contextlib import ExitStack, closing, contextmanager, nullcontext, suppress
from contextvars import copy_context
from functools import partial
from io import BytesIO
from shutil import copyfileobj
from threading import BoundedSemaphore, Thread
from typing import BinaryIO, NoReturn, TypeVar
from urllib.parse import quote, urlsplit
from uuid import UUID, uuid4

from brindle import airgap, filelock, keystore, pidctl, private_file
from brindle.media import entry, settings
from brindle.media.release_link import DEFAULT_BASE, media_keychain
from brindle.media.store import MediaStore
from brindle.service.errors import ServiceError

_IO_SECONDS = 10
_MODEL_IO_SECONDS = 60
_SWITCH_SECONDS = 3     # how long current() waits in all for a team's switch before it answers without it
_STORE_READS = 3        # how often current() starts again because the store moved under it
_SIGN_IN_SECONDS = 15   # how long a sign-in, which keeps the session locked, waits in all for each answer
# The requests of each kind that may be out at once, those nobody waits for any more included.
_switch_reads = BoundedSemaphore(4)
_sign_in_requests = BoundedSemaphore(4)
_ERROR_LIMIT = 8192
T = TypeVar("T")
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


def current() -> dict[str, bool | str | None]:
    """``status()`` and, as ``enabled``, that same store's switch: None if it can't say, never another store's."""
    until = time.monotonic() + _SWITCH_SECONDS
    for _ in range(_STORE_READS):
        session = status()
        enabled = _switch_of(session["store"], until)
        if store_identity() == session["store"]:
            return {**session, "enabled": enabled}
    return {**status(), "enabled": None}


def _switch_of(store: str, until: float) -> bool | None:
    if store == LOCAL_STORE:
        return settings.is_enabled(MediaStore())

    def read() -> bool | None:
        client = MediaServerClient.connected()
        return client.switch() if client is not None and client.revision == store else None

    try:
        return _in_time(read, until, _switch_reads)
    except Exception:       # whatever is wrong with the switch, its store still has a name
        return None


def _in_time(call: Callable[[], T], until: float, slots: BoundedSemaphore) -> T:
    """What ``call`` returns or raises, or a ServiceError if that takes longer than ``until``.

    On a thread of its own: a socket's limit is per step, so a slow server could hold its caller for far longer, and so
    could the keychain. The thread keeps its slot until the call ends, so stalled ones can't pile up."""
    late = ServiceError("unavailable", "Could not reach the Media server.", 503)
    if until <= time.monotonic() or not slots.acquire(blocking=False):
        raise late
    answer: queue.SimpleQueue[Callable[[], T]] = queue.SimpleQueue()

    def run() -> None:
        try:
            result = call()
            answer.put(lambda: result)
        except Exception as exc:
            answer.put(partial(_raise, exc))
        finally:
            slots.release()

    try:
        Thread(target=copy_context().run, args=(run,), name="media-server", daemon=True).start()
    except RuntimeError:        # no room for another thread
        slots.release()
        raise late from None
    try:
        outcome = answer.get(True, max(0, until - time.monotonic()))
    except queue.Empty:
        raise late from None
    return outcome()


def _raise(exc: Exception) -> NoReturn:
    raise exc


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
        raise ServiceError("conflict", f"{count} posts are still scheduled on {pidctl.THIS_MACHINE}. Send or cancel them first.", 409)


@contextmanager
def _local_runner() -> Iterator[MediaStore]:
    with closing(MediaStore()) as store, ExitStack() as stack:
        try:
            stack.enter_context(entry._run_lock(store))
        except BlockingIOError:
            _require_empty_local_queue(store)
            raise ServiceError("conflict", "The local Media runner is busy. Connect after it finishes.", 409) from None
        yield store


def set_session(token: str, *, locked_store: MediaStore | None = None, enable: bool | None = None) -> str:
    """Validate and store a session, and return its store's name. If supplied, locked_store already owns the runner lock.

    ``enable``: whether to turn Media on for the session's team. False leaves the team's switch as it is. A caller that
    doesn't say (None) carries this Mac's own switch over when it first connects."""
    if not token or not all(33 <= ord(char) <= 126 for char in token):
        raise ServiceError("invalid", "Enter a valid Media session token.")
    client = MediaServerClient(token)
    try:
        hosted_on = _in_time(client.switch, time.monotonic() + _SIGN_IN_SECONDS, _sign_in_requests)
    except ServiceError as error:
        # The code is spent, so only a refused session stops here. The status says so (403 is a 401 too): the code and
        # the words may be the server's own, and stay out of the answer.
        if error.http_status == 403:
            raise ServiceError("signed_out", "Sign in to Media again.", 403) from None
        hosted_on = None
    marker = settings.server_session_path()
    local = _local_runner() if locked_store is None else nullcontext(locked_store)
    with local as store, filelock.locked(marker.with_suffix(".lock")):
        enabled = store.switch_allows_media()
        if enable is None:
            enable = enabled and not marker.exists()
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
        if enable and not hosted_on:
            # The saved session can still be used to enable hosted Media if this request fails.
            until = time.monotonic() + _SIGN_IN_SECONDS
            with suppress(ServiceError):
                _in_time(lambda: client.turn_on(until), until, _sign_in_requests)
        return revision


def exchange_session(code: str, verifier: str, enable: bool | None = None) -> str:
    """Redeem the browser's one-time code. Returns its store's name, never the session itself."""
    if not 0 < len(code) <= 128 or not re.fullmatch(r"[A-Za-z0-9._~-]{43,128}", verifier):
        raise ServiceError("invalid", "The Media sign-in response is invalid.")
    if not status()["available"]:
        raise ServiceError("unavailable", "Media sign-in is unavailable.", 503)
    with _local_runner() as store:
        _require_empty_local_queue(store)
        until = time.monotonic() + _SIGN_IN_SECONDS
        token = _in_time(lambda: _redeem_code(code, verifier, until), until, _sign_in_requests)
        return set_session(token, locked_store=store, enable=enable)


def _redeem_code(code: str, verifier: str, until: float) -> str:
    payload = json.dumps({"code": code, "code_verifier": verifier}).encode()
    with _TimelyBody(payload, until) as body, _ShortReply() as output:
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


class _ShortReply(BytesIO):
    """Ends a reply that outgrows what it is read for, so it can't fill the daemon's memory."""

    def write(self, data) -> int:
        if self.tell() + len(data) > _ERROR_LIMIT + 1:      # a refusal is read that far too
            raise ValueError("The reply is too long")
        return super().write(data)


class _TimelyBody(BytesIO):
    """A request nobody waits for any more isn't sent: it could undo what the person did since, or spend a code for nothing."""

    def __init__(self, data: bytes, until: float):
        super().__init__(data)
        self._until = until

    def read(self, size: int | None = -1) -> bytes:
        if time.monotonic() >= self._until:
            raise ValueError("Too late to send")
        return super().read(size)


class MediaServerClient:
    def __init__(self, token: str, *, revision: str = ""):
        self._token = token
        self._revision = revision

    @property
    def revision(self) -> str:
        return self._revision

    def switch(self) -> bool:
        """This team's own switch, as its server has it."""
        with _ShortReply() as output:
            # A refusal counts as soon as its status is in: its words aren't used, and could stall.
            http_status, _ = self.request("GET", "/media/switch", "", None, "", output, error_body=False)
            if http_status >= 400:
                raise self.response_error(http_status, output)
            try:
                data = json.load(output)
            except (ValueError, RecursionError):
                data = None
        enabled = data.get("enabled") if http_status == 200 and isinstance(data, dict) else None
        if not isinstance(enabled, bool):
            raise ServiceError("media_server", "The server returned an invalid Media response.", 502)
        return enabled

    def turn_on(self, until: float) -> None:
        with _TimelyBody(b'{"enabled": true}', until) as body, _ShortReply() as output:
            self.request("PUT", "/media/switch", "", body, "application/json", output)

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
        *, model_backed: bool = False, error_body: bool = True,
    ) -> tuple[int, str]:
        if any(segment in (".", "..") for segment in path.split("/")):
            raise ServiceError("invalid", "Invalid Media resource path.")

        return self._authenticated_request(method, "/api" + quote(path, safe="/"), query, body, content_type,
                                           output, model_backed=model_backed, error_body=error_body)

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
        *, model_backed: bool = False, error_body: bool = True,
    ) -> tuple[int, str]:
        if query:
            target += "?" + query
        headers = {"Authorization": f"Bearer {self._token}"}
        if body is not None:
            headers["Content-Type"] = content_type
        return _request(method, target, headers, body, output,
                        io_seconds=_MODEL_IO_SECONDS if model_backed else _IO_SECONDS, error_body=error_body)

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
    *, io_seconds: int = _IO_SECONDS, error_body: bool = True,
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
                elif error_body:
                    output.write(response.read(_ERROR_LIMIT + 1))
                output.seek(0)
                return response.status, response.getheader("Content-Type", "application/json")
    except (http.client.HTTPException, OSError, ValueError):
        raise ServiceError("unavailable", "Could not reach the Media server.", 503) from None
