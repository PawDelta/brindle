"""The brindle Pro backend client: browser login (loopback redirect + PKCE,
RFC 8252/7636, :mod:`brindle.pro.loopback`) with device-flow login (RFC 8628)
as the fallback, refresh-token rotation, entitlements, account info and
billing links.

Backend contract (``/api/v1``): OAuth calls are form-encoded POSTs that
all carry ``client_id=brindle-cli``; ``/cli/token``, ``/device/token`` and
``/token/refresh`` return a 15-minute access token (opaque here, sent as
Bearer) and a refresh token that is rotated on every use. ``GET /entitlement`` (Bearer) returns
the signed entitlement that :mod:`brindle.pro.license` verifies. Presenting a
refresh token twice is treated by the backend as theft and revokes the
whole session, so rotation is serialized across processes with a file lock
and the rotated tokens are saved before anything else is attempted. The one
exception is the server's grace of about 30 seconds after a rotation, for a
client that never got the reply: see :func:`_spend`.

Transport rules (``UrllibTransport``):

* https only; ``http://`` is allowed solely to localhost/127.0.0.1/::1 and
  only when ``BRINDLE_PRO_DEV=1``. No credentials in URLs.
* TLS verification is always on (system trust store, hostname checks); there
  is no switch to turn it off.
* Every request has a timeout; responses larger than ``MAX_RESPONSE`` are
  refused, except on Library calls, whose transport is built with
  ``max_bytes=None`` (a plan can be far larger); token and entitlement
  calls keep the cap even on a Library client. Only 307/308 redirects to
  the same scheme, host and port are followed.
* Connections are kept alive (HTTP/1.1) in a small process-wide pool per
  scheme, host and port, so a Library call doesn't pay a TLS handshake each
  time. A connection is dropped after any error, a partial read or
  ``Connection: close``. A GET/HEAD/OPTIONS that fails because a reused
  connection had gone stale is sent once more on a fresh one; the transport
  sends nothing else twice.
* In air-gap mode (:mod:`brindle.airgap`) nothing is sent at all:
  ``Client.call`` raises :class:`AirGapped` before the transport sees the
  request.

Base URL: ``BRINDLE_PRO_BASE_URL`` or ``DEFAULT_BASE_URL``. Tokens are never
logged, and server error text is sanitized before it is shown.
"""

from __future__ import annotations

import errno
import hashlib
import http.client
import io
import json
import logging
import os
import re
import selectors
import signal
import socket
import ssl
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import urllib.response
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from itertools import zip_longest
from pathlib import Path
from typing import Callable, Protocol

from brindle import airgap, filelock, keystore, library_timing, pidctl, private_file, spawn
from brindle.pro import license, loopback

log = logging.getLogger(__name__)

DEFAULT_BASE_URL = "https://getbrindle.io/api/v1"
CLIENT_ID = "brindle-cli"
DEVICE_GRANT = "urn:ietf:params:oauth:grant-type:device_code"
CODE_GRANT = "authorization_code"
BROWSER_TIMEOUT = loopback.TIMEOUT     # wait this long for the browser to redirect back
SLOW_DOWN_STEP = 5
TIMEOUT = 15.0
MAX_RESPONSE = 256 * 1024
LOCAL_HOSTS = license.LOCAL_HOSTS
USER_AGENT = "brindle-pro"
ACCESS_SLACK = 60          # treat an access token this close to expiry as expired
MAX_ACCESS_TTL = 3600      # never trust a server-claimed access lifetime beyond this
LOCK_TIMEOUT = 60.0
RESTARTED = "restarted"    # a browser sign-in ended because a new one replaced it
NOT_SAVED = "not_saved"    # the credential store refused a write
SPEND_SENDS = 3            # times one rotation may be sent while its outcome is unknown (_spend)
SPEND_WITHIN = 20.0        # ... and only this soon after the first: the server's grace is 30 s
SAVE_TRIES = 3             # times a sign-in just issued is offered to a store that refuses it
# The longest a rotation takes: its first send may connect for TIMEOUT, and its last send and its
# last save each start within SPEND_WITHIN.
ROTATION_LIMIT = TIMEOUT + SPEND_WITHIN + TIMEOUT + SPEND_WITHIN + keystore.STORE_WRITE_LIMIT


class AuthError(Exception):
    """A failed backend call. ``code`` is an OAuth-style error code;
    ``revoked`` means the session is gone and the user must log in again."""

    def __init__(self, message: str, code: str = "error", revoked: bool = False) -> None:
        super().__init__(message)
        self.code = code
        self.revoked = revoked


class TransportError(AuthError):
    """The backend couldn't be reached (network, TLS, timeout, bad response).
    ``network``: :data:`NETWORK_SLOW` (a timeout, a handshake included) or
    :data:`NETWORK_OFFLINE` (no route, refused, reset, DNS), else None.
    ``unsent``: no connection was made (in time), so the backend can't have acted
    on the request; otherwise it may have, and only the reply was lost."""

    def __init__(self, message: str, code: str = "transport", network: str | None = None,
                 unsent: bool = False) -> None:
        super().__init__(message, code=code)
        self.network, self.unsent = network, unsent


class _ResponseDecodeError(TransportError):
    def __init__(self, message: str, status: int) -> None:
        super().__init__(message)
        self.status = status


class AirGapped(TransportError):
    """The request was refused before it left the machine: air-gap mode is
    on (``brindle.airgap``). Handled like being offline, with code ``airgap``."""

    def __init__(self, message: str) -> None:
        super().__init__(message, code="airgap")


def _sanitize(text, limit: int = 200) -> str:
    return re.sub(r"[^\x20-\x7e]", "?", str(text))[:limit]


# -- URLs -----------------------------------------------------------------------------------


def check_url(url: str) -> urllib.parse.SplitResult:
    """Parse ``url`` and enforce the transport rules; raise :class:`AuthError`."""
    try:
        u = urllib.parse.urlsplit(url)
        host = (u.hostname or "").lower()
        u.port   # raises on a bad port
    except ValueError as e:
        raise AuthError("invalid brindle Pro URL", code="bad_url") from e
    if not host or u.username or u.password:
        raise AuthError("invalid brindle Pro URL", code="bad_url")
    if u.scheme == "https":
        return u
    if u.scheme == "http" and host in LOCAL_HOSTS and os.environ.get("BRINDLE_PRO_DEV") == "1":
        return u
    raise AuthError("brindle Pro URLs must use https", code="bad_url")


def base_url(override: str | None = None) -> str:
    url = (override or os.environ.get("BRINDLE_PRO_BASE_URL") or DEFAULT_BASE_URL).rstrip("/")
    check_url(url)
    return url


# -- transport --------------------------------------------------------------------------------


class JSONBody(dict):
    """A request body to send as JSON rather than urlencoded."""


class RawBody(dict):
    """A request body to send as given bytes with its own content type (a
    multipart upload). A dict so transports and fakes see one shape."""

    def __init__(self, data: bytes, content_type: str) -> None:
        super().__init__(content_type=content_type, size=len(data))
        self.data, self.content_type = data, content_type


TEXT_KEY = "text"   # a text/* response body comes back under this key
BINARY_KEY = "content"  # a non-JSON response body comes back as raw bytes
CONTENT_TYPE_KEY = "content_type"


class Transport(Protocol):
    def request(self, method: str, url: str, form: dict | None,
                headers: dict) -> tuple[int, dict]:
        """Send ``form`` and return JSON, decoded text, or raw bytes plus content type."""


def _origin(u: urllib.parse.SplitResult) -> tuple[str, str, int | None]:
    return (u.scheme, (u.hostname or "").lower(), u.port)


class _SameOriginRedirects(urllib.request.HTTPRedirectHandler):
    """Follow only 307/308 (which keep the method and body) to the same
    scheme, host and port; refuse every other redirect."""
    max_redirections = 3

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        new = check_url(urllib.parse.urljoin(req.full_url, newurl))
        if _origin(new) != _origin(urllib.parse.urlsplit(req.full_url)):
            raise TransportError("refusing a redirect to another host")
        if code not in (307, 308):
            raise TransportError(f"refusing an HTTP {code} redirect")
        return urllib.request.Request(new.geturl(), data=req.data, method=req.get_method(),
                                      headers=dict(req.header_items()))


POOL_SIZE = 4        # idle keep-alive connections kept per scheme, host and port
POOL_IDLE = 30.0     # seconds an idle connection is trusted (load balancers drop them at ~60)
_IDEMPOTENT = frozenset({"GET", "HEAD", "OPTIONS"})
# How a reused connection that the server already closed fails before any
# response arrives (RemoteDisconnected is a ConnectionResetError).
_STALE = (ConnectionResetError, BrokenPipeError, ConnectionAbortedError,
          ssl.SSLZeroReturnError, ssl.SSLEOFError)


def _still_open(conn: http.client.HTTPConnection) -> bool:
    """An idle connection is usable only while its socket has nothing to read:
    a readable idle socket means the server closed it (or sent junk)."""
    sock = conn.sock
    if sock is None:
        return False
    try:
        with selectors.DefaultSelector() as sel:
            sel.register(sock, selectors.EVENT_READ)
            return not sel.select(0)
    except (OSError, ValueError):
        return False


class _ConnectionPool:
    """Idle keep-alive connections by (scheme, host:port, TLS context). A
    connection serves one request at a time: ``take`` removes it from the
    pool and ``give`` returns it once its response was read in full, so
    concurrent callers (the daemon's thread pools) never share one."""

    def __init__(self, size: int = POOL_SIZE) -> None:
        self.size = size
        self._lock = threading.Lock()
        # (connection, pooled at: monotonic, pooled at: wall clock)
        self._idle: dict[tuple, list[tuple[http.client.HTTPConnection, float, float]]] = {}
        self._pid = os.getpid()

    def _owned(self) -> None:
        if self._pid != os.getpid():   # a forked child: the parent's sockets aren't ours
            self._idle, self._pid = {}, os.getpid()

    def take(self, key: tuple) -> http.client.HTTPConnection | None:
        dead = []
        try:
            with self._lock:
                self._owned()
                idle = self._idle.get(key) or []
                while idle:
                    conn, since, since_wall = idle.pop()
                    # The monotonic clock stops while a Mac is suspended; the
                    # wall clock doesn't, but it can be set back.
                    if (time.monotonic() - since < POOL_IDLE
                            and 0 <= time.time() - since_wall < POOL_IDLE and _still_open(conn)):
                        return conn
                    dead.append(conn)
                return None
        finally:
            for conn in dead:
                conn.close()

    def give(self, key: tuple, conn: http.client.HTTPConnection) -> None:
        with self._lock:
            self._owned()
            idle = self._idle.setdefault(key, [])
            if len(idle) < self.size:
                idle.append((conn, time.monotonic(), time.time()))
                return
        conn.close()


_POOL = _ConnectionPool()


class _NotSent(urllib.error.URLError):
    """No connection was made (the TLS handshake included), or not in time (_first_sent): no
    part of the request was sent."""


# For a request that may be sent again only within SPEND_WITHIN of the first time, however long
# its connection takes: when (time.monotonic) that was, put in here as it is about to be written.
_first_sent: ContextVar[list[float] | None] = ContextVar("pro_first_sent", default=None)


class _KeepAlive:
    """``do_open`` for urllib's HTTP(S) handlers: send on a pooled connection
    (urllib's own sends ``Connection: close`` and opens a new one each time),
    read the whole body (up to ``max_bytes``, when it is set), put the connection back if it is still clean,
    and hand urllib an in-memory response. Redirects, error statuses and the
    rest of the opener chain work on that response as before."""

    max_bytes = MAX_RESPONSE
    pool = _POOL

    def do_open(self, http_class, req, **kw):
        host = req.host
        if not host:
            raise urllib.error.URLError("no host given")
        key = (req.type, host.lower(), kw.get("context"))
        headers = dict(req.unredirected_hdrs)
        headers.update({k: v for k, v in req.headers.items() if k not in headers})
        headers = {name.title(): val for name, val in headers.items()}
        method = req.get_method()
        conn = self.pool.take(key)
        reused = conn is not None
        while True:
            if conn is None:
                conn = http_class(host, timeout=req.timeout, **kw)
                try:
                    conn.connect()
                except BaseException as e:
                    conn.close()
                    if isinstance(e, OSError):
                        raise _NotSent(e) from None
                    raise
            elif isinstance(req.timeout, (int, float)):
                conn.timeout = req.timeout
                conn.sock.settimeout(req.timeout)
            first = _first_sent.get()
            if first is not None:
                at = time.monotonic()
                if not first:
                    first.append(at)
                elif at - first[0] > SPEND_WITHIN:
                    conn.close()
                    raise _NotSent(TimeoutError("connected too late to send the request"))
            try:
                try:
                    conn.request(method, req.selector, req.data, headers,
                                 encode_chunked=req.has_header("Transfer-encoding"))
                    r = conn.getresponse()
                except _STALE:
                    # Only a reused connection can be stale, and only a request
                    # that is safe to repeat gets sent a second time.
                    if not (reused and method in _IDEMPOTENT):
                        raise
                    conn.close()
                    conn, reused = None, False
                    continue
                body = r.read() if self.max_bytes is None else r.read(self.max_bytes + 1)
                if r.length and len(body) <= (self.max_bytes or 0):   # a bounded read ends quietly when cut short
                    raise http.client.IncompleteRead(body, r.length)
            except (OSError, http.client.HTTPException) as e:
                conn.close()
                raise urllib.error.URLError(e) from None
            except BaseException:
                conn.close()
                raise
            break
        clean = r.isclosed() and not r.will_close \
            and (self.max_bytes is None or len(body) <= self.max_bytes) and conn.sock is not None
        if not clean:
            conn.close()   # Connection: close, a partial read or an over-size body
        resp = _Held(io.BytesIO(body), r.msg, req.get_full_url(), r.status,
                     (self.pool, key, conn) if clean else None)
        resp.msg = r.reason
        return resp


class _Held(urllib.response.addinfourl):
    """A buffered response that keeps its connection checked out until the
    response is closed: then the connection goes back to the pool, unless
    :meth:`discard` said the response wasn't accepted (it is closed instead).
    A response nobody closes never returns its connection."""

    def __init__(self, fp, headers, url, code, held) -> None:
        super().__init__(fp, headers, url, code)
        self._held = held

    def discard(self) -> None:
        held, self._held = self._held, None
        if held:
            held[2].close()

    def close(self) -> None:
        held, self._held = self._held, None
        try:
            super().close()
        finally:
            if held:
                pool, key, conn = held
                pool.give(key, conn)


def _discard(resp) -> None:
    """Drop the connection behind ``resp`` (or the response an HTTPError wraps)."""
    for r in (resp, getattr(resp, "fp", None)):
        if isinstance(r, _Held):
            r.discard()


class _KeepAliveHTTPSHandler(_KeepAlive, urllib.request.HTTPSHandler):
    pass


class _KeepAliveHTTPHandler(_KeepAlive, urllib.request.HTTPHandler):
    pass


NETWORK_SLOW, NETWORK_OFFLINE = "slow", "offline"
NETWORK_MESSAGES = {
    NETWORK_SLOW: "Couldn't reach brindle Pro: the connection is too slow right now. Try again.",
    NETWORK_OFFLINE: f"Couldn't reach brindle Pro: {pidctl.THIS_MACHINE} looks offline. Try again.",
}
_NETWORK_ERRNOS = frozenset({errno.ENETUNREACH, errno.EHOSTUNREACH, errno.ENETDOWN,
                             errno.EHOSTDOWN})


def _network(reason) -> str | None:
    """A timeout (slow) or a failure to connect at all (offline), as opposed
    to, say, a certificate that doesn't verify: these get a plain message
    rather than socket or TLS internals."""
    if isinstance(reason, ssl.SSLCertVerificationError):
        return None
    if isinstance(reason, TimeoutError):
        return NETWORK_SLOW
    if isinstance(reason, (ConnectionError, socket.gaierror, ssl.SSLEOFError,
                           ssl.SSLZeroReturnError)) \
            or (isinstance(reason, OSError) and reason.errno in _NETWORK_ERRNOS):
        return NETWORK_OFFLINE
    return None


_TLS_LOCK = threading.Lock()
_TLS: list[ssl.SSLContext] = []


def _tls_context() -> ssl.SSLContext:
    """One verifying TLS context for every transport, so their connections
    share a pool."""
    with _TLS_LOCK:
        if not _TLS:
            ctx = ssl.create_default_context()
            ctx.check_hostname = True
            ctx.verify_mode = ssl.CERT_REQUIRED
            ctx.minimum_version = ssl.TLSVersion.TLSv1_2
            _TLS.append(ctx)
        return _TLS[0]


class UrllibTransport:
    def __init__(self, timeout: float = TIMEOUT, max_bytes: int | None = MAX_RESPONSE) -> None:
        """``max_bytes=None`` reads the whole response, however large (Library reads)."""
        self.timeout, self.max_bytes = timeout, max_bytes
        # build_opener would add default handlers (incl. file:// and ftp://);
        # assemble exactly what's needed instead.
        self.opener = urllib.request.OpenerDirector()
        https, plain = _KeepAliveHTTPSHandler(context=_tls_context()), _KeepAliveHTTPHandler()
        https.max_bytes = plain.max_bytes = max_bytes
        for h in (https, plain,
                  _SameOriginRedirects(), urllib.request.HTTPErrorProcessor(),
                  urllib.request.HTTPDefaultErrorHandler(), urllib.request.UnknownHandler()):
            self.opener.add_handler(h)

    @staticmethod
    def _decode_response(status: int, body: bytes, content_type: str) -> tuple[int, dict]:
        ctype = (content_type or "").split(";", 1)[0].strip().lower()
        if ctype.startswith("text/"):
            return status, {TEXT_KEY: body.decode("utf-8", "replace"), BINARY_KEY: body,
                            CONTENT_TYPE_KEY: ctype}
        if ctype and ctype not in ("application/json", "application/problem+json") and not ctype.endswith("+json"):
            return status, {BINARY_KEY: body, CONTENT_TYPE_KEY: ctype}
        try:
            obj = json.loads(body.decode("utf-8")) if body else {}
        except (UnicodeDecodeError, ValueError):
            raise _ResponseDecodeError(f"backend returned a non-JSON response (HTTP {status})", status) from None
        if not isinstance(obj, dict):
            raise _ResponseDecodeError("backend returned an unexpected response", status)
        return status, obj

    def request(self, method: str, url: str, form: dict | None,
                headers: dict) -> tuple[int, dict]:
        check_url(url)
        # X-Brindle-Plans: this brindle has Mark shipped, so the Library mustn't ship its plans by itself
        hdrs = {"Accept": "application/json", "User-Agent": USER_AGENT, "X-Brindle-Plans": "ship-by-hand",
                **headers}
        data = None
        if isinstance(form, RawBody):
            data = form.data
            hdrs["Content-Type"] = form.content_type
        elif isinstance(form, JSONBody):
            data = json.dumps(form, separators=(",", ":")).encode()
            hdrs["Content-Type"] = "application/json"
        elif form is not None:
            data = urllib.parse.urlencode(form).encode()
            hdrs["Content-Type"] = "application/x-www-form-urlencoded"
        req = urllib.request.Request(url, data=data, method=method, headers=hdrs)
        try:
            resp = self.opener.open(req, timeout=self.timeout)
        except urllib.error.HTTPError as e:
            resp = e
        except AuthError:
            raise
        except (urllib.error.URLError, OSError, ValueError) as e:
            reason = getattr(e, "reason", e)
            unsent = isinstance(e, _NotSent)
            if network := _network(reason):
                raise TransportError(NETWORK_MESSAGES[network], network=network, unsent=unsent) from None
            raise TransportError(f"cannot reach brindle Pro backend: {_sanitize(reason)}", unsent=unsent) from None
        # The connection stays checked out until the response is accepted: one
        # that can't be decoded is dropped, never handed to the next caller.
        with resp:
            try:
                status = resp.status if hasattr(resp, "status") else resp.code
                try:
                    body = resp.read() if self.max_bytes is None else resp.read(self.max_bytes + 1)
                except OSError as e:
                    raise TransportError("error reading the backend response") from e
                if self.max_bytes is not None and len(body) > self.max_bytes:
                    raise TransportError("backend response too large")
                return self._decode_response(status, body, resp.headers.get("Content-Type") or "")
            except BaseException:
                _discard(resp)
                raise


# -- client -------------------------------------------------------------------------------------


class Client:
    def __init__(self, base: str | None = None, transport: Transport | None = None) -> None:
        self.base = base_url(base)
        self.transport = transport or UrllibTransport()

    def call(self, method: str, path: str, form: dict | None = None,
             token: str | None = None, headers: dict | None = None) -> tuple[int, dict]:
        url = self.base + path
        check_url(url)
        try:
            airgap.guard(url, f"brindle Pro {method} {path.split('?', 1)[0]}")
        except airgap.AirGapError as e:
            raise AirGapped(str(e)) from None
        hdrs = dict(headers or {})
        if token:
            hdrs["Authorization"] = f"Bearer {token}"
        label = library_timing.pro_label(path)
        if label is None:
            return self.transport.request(method, url, form, hdrs)
        began = library_timing.start()
        status = 0
        try:
            status, reply = self.transport.request(method, url, form, hdrs)
            return status, reply
        finally:
            library_timing.finish("pro", label, began, status)

    def post(self, path: str, form: dict, token: str | None = None) -> tuple[int, dict]:
        return self.call("POST", path, form, token)

    def get(self, path: str, token: str | None = None) -> tuple[int, dict]:
        return self.call("GET", path, None, token)


def _error(status: int, body: dict) -> AuthError:
    code = body.get("error") if isinstance(body.get("error"), str) else f"http_{status}"
    code = re.sub(r"[^a-z0-9_]", "", code.lower())[:64] or f"http_{status}"
    desc = body.get("error_description")
    msg = f"{code}: {_sanitize(desc)}" if isinstance(desc, str) and desc else code
    return AuthError(msg, code=code, revoked=code in ("invalid_grant", "reauth_required"))


# -- device flow ----------------------------------------------------------------------------------


@dataclass(frozen=True)
class DeviceAuthorization:
    device_code: str
    user_code: str
    verification_uri: str
    verification_uri_complete: str | None
    expires_in: int
    interval: int


def start_device_flow(client: Client) -> DeviceAuthorization:
    status, body = client.post("/device/authorize", {"client_id": CLIENT_ID})
    if status != 200:
        raise _error(status, body)
    try:
        auth = DeviceAuthorization(
            device_code=str(body["device_code"]), user_code=_sanitize(body["user_code"], 32),
            verification_uri=str(body["verification_uri"]),
            verification_uri_complete=body.get("verification_uri_complete"),
            expires_in=int(body["expires_in"]), interval=max(1, int(body.get("interval", 5))))
    except (KeyError, TypeError, ValueError) as e:
        raise AuthError("malformed device authorization response", code="bad_response") from e
    # The user will open these in a browser: never show anything but https.
    for uri in (auth.verification_uri, auth.verification_uri_complete):
        if uri is not None and urllib.parse.urlsplit(str(uri)).scheme != "https":
            if os.environ.get("BRINDLE_PRO_DEV") != "1":
                raise AuthError("backend sent a non-https verification URL", code="bad_response")
    return auth


def _token_set(body: dict, now: float, old_refresh: str | None = None) -> dict:
    access, refresh_tok = body.get("access_token"), body.get("refresh_token")
    if not isinstance(access, str) or not access or not isinstance(refresh_tok, str) \
            or not refresh_tok:
        raise AuthError("backend response is missing tokens", code="bad_response")
    if str(body.get("token_type", "Bearer")).lower() != "bearer":
        raise AuthError("backend returned an unexpected token type", code="bad_response")
    if old_refresh is not None and refresh_tok == old_refresh:
        raise AuthError("backend did not rotate the refresh token", code="bad_response")
    try:
        ttl = int(body.get("expires_in", 900))
    except (TypeError, ValueError):
        ttl = 0
    ttl = max(0, min(ttl, MAX_ACCESS_TTL))
    return {"access_token": access, "refresh_token": refresh_tok, "access_expires_at": now + ttl}


def poll_device_token(client: Client, auth: DeviceAuthorization, *,
                      sleep: Callable[[float], None] | None = None,
                      clock: Callable[[], float] | None = None) -> dict:
    """Poll until the user approves, honouring ``interval``, ``slow_down``
    (the server's new ``interval``, else +5 s; RFC 8628 3.5) and
    ``expired_token``. Returns the token set. Within :func:`login`, stops
    (code ``restarted``) once its watch says a newer sign-in replaced it."""
    sleep, clock = sleep or time.sleep, clock or time.time
    # Consume login's watch before polling can raise. Later standalone flows must not inherit it.
    watch = _polling_for.get()
    _polling_for.set(None)
    interval = auth.interval
    deadline = clock() + auth.expires_in
    while True:
        sleep(interval)
        _check(watch)
        if clock() > deadline:
            raise AuthError("the login code expired; run login again", code="expired_token")
        try:
            status, body = client.post("/device/token", {
                "grant_type": DEVICE_GRANT, "device_code": auth.device_code,
                "client_id": CLIENT_ID})
        except TransportError:
            interval += SLOW_DOWN_STEP   # back off on network trouble too
            continue
        if status == 200:
            return _token_set(body, clock())
        err = _error(status, body)
        if err.code == "authorization_pending":
            continue
        if err.code == "slow_down":
            new = body.get("interval")
            ok = isinstance(new, int) and not isinstance(new, bool) and 0 < new <= 300
            interval = max(interval + SLOW_DOWN_STEP, new) if ok else interval + SLOW_DOWN_STEP
            continue
        if err.code == "expired_token":
            raise AuthError("the login code expired; run login again", code="expired_token")
        if err.code == "access_denied":
            raise AuthError("login was denied", code="access_denied")
        raise err


ORG_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


def _signed_in_providers() -> list[str]:
    """The agent providers this machine is signed in to, as `brindle doctor`
    sees them: names only, never keys or tokens. A failed probe sends nothing."""
    from brindle import doctor

    try:
        return [n for n in doctor.signed_in_providers() if re.fullmatch(r"[a-z]{1,32}", n)]
    except Exception:  # noqa: BLE001 - reporting providers must never break a refresh
        return []


def _capped(client: Client) -> Client:
    """``client``, or one for the same backend whose responses are capped at
    ``MAX_RESPONSE`` when ``client`` reads without a cap (a Library client):
    token and entitlement answers keep the cap whoever starts them."""
    transport = client.transport
    if getattr(transport, "max_bytes", MAX_RESPONSE) is not None:
        return client
    return Client(client.base, UrllibTransport(timeout=getattr(transport, "timeout", TIMEOUT)))


# After a failed entitlement fetch or token rotation, brindle waits before asking again: every process
# of this home (the daemon, its background passes, each CLI) reads one record per backend.
ENTITLEMENT_BACKOFF_FIRST = 15.0     # seconds after the first failure; doubled after each further one
ENTITLEMENT_BACKOFF_MOST = float(license.CACHE_SECONDS)   # never longer than an entitlement is cached
ENTITLEMENT_BACKOFF_FILE = "entitlement-backoff.json"


def _backoff_path(create: bool) -> Path | None:
    from brindle.pro._files import private_dir

    d = private_dir(create)
    return None if d is None else d / ENTITLEMENT_BACKOFF_FILE


def _backoff_read() -> dict:
    """The back-off records by backend; empty when there are none or they can't be read
    (no wait is known then, so the server is asked as it would be without one)."""
    from brindle.pro._files import read_private

    try:
        path = _backoff_path(create=False)
        raw = read_private(path, 64 * 1024) if path is not None else None
        data = json.loads(raw) if raw else {}
    except Exception:  # noqa: BLE001 - an unreadable record holds nothing back
        log.debug("couldn't read the entitlement back-off", exc_info=True)
        return {}
    return data if isinstance(data, dict) else {}


def _backoff_write(data: dict) -> None:
    """Replace the records atomically (under the refresh lock, which every fetch holds)."""
    from brindle.config import brindle_home
    from brindle.pro._files import write_private

    try:
        if not data:
            path = _backoff_path(create=False)
            if path is not None:
                path.unlink(missing_ok=True)
        elif brindle_home().is_dir():     # no home yet: recording a wait mustn't create it
            write_private(_backoff_path(create=True), json.dumps(data).encode())
    except Exception:  # noqa: BLE001 - a wait that can't be recorded only means asking sooner
        log.debug("couldn't record the entitlement back-off", exc_info=True)


# A backend's record has a part per request that failed: "entitlement" (GET /entitlement)
# and "rotation" (POST /token/refresh), each with its own doubling delay, so an answer to
# one ends only the wait its own failures started.
ENTITLEMENT, ROTATION = "entitlement", "rotation"


def _backoff_parts(data: dict, base: str) -> dict:
    """``base``'s parts in ``data``; a record written before rotations had a part of
    their own (the wait's fields at its top level) is the entitlement part."""
    held = data.get(base)
    if not isinstance(held, dict):
        return {}
    if "next_attempt_at" in held:
        return {ENTITLEMENT: held}
    return {k: v for k, v in held.items() if k in (ENTITLEMENT, ROTATION) and isinstance(v, dict)}


def _backoff_wait(base: str, now: float, parts: tuple[str, ...]) -> AuthError | None:
    """The error to raise instead of asking ``base`` now, while the wait after the last
    failure of any of ``parts`` lasts; None once they have passed. A wait that would end
    more than ENTITLEMENT_BACKOFF_MOST from ``now`` (the clock was set back) holds nothing."""
    held, latest = _backoff_parts(_backoff_read(), base), None
    for name in parts:
        part = held.get(name) or {}
        try:
            until = float(part.get("next_attempt_at"))
        except (TypeError, ValueError):
            continue
        if now < until <= now + ENTITLEMENT_BACKOFF_MOST and (latest is None or until > latest[0]):
            latest = (until, part)
    if latest is None:
        return None
    part = latest[1]
    msg = "the brindle Pro server failed a moment ago; brindle asks it again shortly"
    if part.get("transport"):
        network = part.get("network") if part.get("network") in (NETWORK_SLOW, NETWORK_OFFLINE) else None
        return TransportError(msg, code="backoff", network=network)
    return AuthError(msg, code="backoff")


def _backoff_failed(base: str, now: float, err: BaseException, part: str) -> None:
    """Start, or double up to ENTITLEMENT_BACKOFF_MOST, the wait of ``base``'s ``part``."""
    data = _backoff_read()
    held = _backoff_parts(data, base)
    try:
        last = float((held.get(part) or {}).get("delay") or 0)
    except (TypeError, ValueError):
        last = 0.0
    delay = min(ENTITLEMENT_BACKOFF_MOST, max(ENTITLEMENT_BACKOFF_FIRST, last * 2))
    held[part] = {"next_attempt_at": now + delay, "delay": delay,
                  "transport": isinstance(err, TransportError), "network": getattr(err, "network", None)}
    data[base] = held
    _backoff_write(data)


def _backoff_answered(base: str, part: str) -> None:
    """``base`` answered the request of ``part``: whatever it said, that part's wait is over."""
    data = _backoff_read()
    held = _backoff_parts(data, base)
    if held.pop(part, None) is None:
        return
    if held:
        data[base] = held
    else:
        data.pop(base, None)
    _backoff_write(data)


def _entitlement_wait(base: str, now: float) -> AuthError | None:
    return _backoff_wait(base, now, (ENTITLEMENT,))


def _entitlement_failed(base: str, now: float, err: BaseException) -> None:
    _backoff_failed(base, now, err, ENTITLEMENT)


def _entitlement_answered(base: str) -> None:
    _backoff_answered(base, ENTITLEMENT)


def _fetch_entitlement(client: Client, access: str, now: float | None, org_id: str | None = None, *,
                       explicit: bool = False):
    """(token, verified entitlement), or 401 when the access token was refused.
    ``org_id`` selects a team org (default: the personal org).

    A failure (not an answer that the session is gone, or a refused access token)
    starts a wait for this backend: until it passes, a call that isn't ``explicit``
    (a person's own sign-in, org switch or sync) sends nothing and raises a ``backoff``
    error, so callers keep the entitlement they hold. An answer ends the wait."""
    client = _capped(client)
    t = time.time() if now is None else now
    params = {}
    if org_id is not None:
        if not ORG_ID_RE.match(org_id):
            raise AuthError("invalid org id", code="bad_request")
        params["org_id"] = org_id
    if not explicit:
        held = _entitlement_wait(client.base, t)
        if held is not None:
            raise held
    try:
        got = _ask_entitlement(client, access, t, org_id, params)
    except AirGapped:
        raise
    except AuthError as e:
        if e.revoked:
            _entitlement_answered(client.base)
        else:
            _entitlement_failed(client.base, t, e)
        raise
    except Exception as e:
        _entitlement_failed(client.base, t, e)
        raise
    _entitlement_answered(client.base)
    return got


_ENTITLEMENT_QUERY_BYTES = 2000


def _model_report_query(params: dict, models: dict[str, list[str]]) -> str | None:
    def encode(report: dict[str, list[str]]) -> str:
        return urllib.parse.urlencode({**params, "available_models": json.dumps(report, separators=(",", ":"))},
                                      safe=",")

    query = encode(models)
    # urlencode returns ASCII, so its length is the byte count on the wire.
    if len(query) <= _ENTITLEMENT_QUERY_BYTES:
        return query
    if "ollama" in models and "local-server" in models and set(models["ollama"]).issubset(models["local-server"]):
        models = {kind: ids for kind, ids in models.items() if kind != "ollama"}
        query = encode(models)
        if len(query) <= _ENTITLEMENT_QUERY_BYTES:
            return query

    local = ("brindle-local", "local-server", "ollama")
    kinds = [kind for kind in (*local, *sorted(models.keys() - set(local))) if kind in models]
    kept: dict[str, list[str]] = {}
    fitted_query = None
    # Give each catalog one turn per round, with local catalogs first.
    for round_ids in zip_longest(*(models[kind] for kind in kinds)):
        for kind, model_id in zip(kinds, round_ids):
            if model_id is None:
                continue
            candidate = {**kept, kind: [*kept.get(kind, ()), model_id]}
            encoded = encode(candidate)
            if len(encoded) <= _ENTITLEMENT_QUERY_BYTES:
                kept, fitted_query = candidate, encoded
    return fitted_query


def _ask_entitlement(client: Client, access: str, now: float, org_id: str | None, params: dict):
    from brindle import providers

    # A process that starts no provider CLI (a sidebar) reports nothing, as after a failed probe.
    asks = providers.probing()
    names = _signed_in_providers() if asks else []
    if names:
        params["providers"] = ",".join(names)
        if len(urllib.parse.urlencode(params, safe=",")) > _ENTITLEMENT_QUERY_BYTES:
            del params["providers"]
    plain_query = urllib.parse.urlencode(params, safe=",")
    path = "/entitlement" + ("?" + plain_query if plain_query else "")
    report_query = None
    if asks and org_id is not None and not airgap.enabled():
        from brindle.model_availability import reportable_models

        try:
            models = reportable_models(names)
            if models is not None:
                report_query = _model_report_query(params, models)
        except Exception:  # noqa: BLE001 - reporting models must never break a refresh
            pass
    if report_query is None:
        status, body = client.get(path, token=access)
    else:
        try:
            status, body = client.get("/entitlement?" + report_query, token=access)
        except _ResponseDecodeError as e:
            if e.status not in (403, 413, 414):
                raise
            status, body = e.status, {}
        if status in (413, 414) or (status == 403 and not isinstance(body.get("error"), str)):
            status, body = client.get(path, token=access)
    if status == 401:
        return 401
    if status != 200:
        raise _error(status, body)
    tok = body.get("entitlement")
    if not isinstance(tok, str):
        raise AuthError("backend returned no entitlement", code="bad_response")
    ent = license.verify(tok, issuer=client.base, now=now, grace=0)
    if org_id is not None and ent.org_id != org_id:
        raise AuthError("backend returned an entitlement for another org", code="bad_response")
    return tok, ent


# -- browser flow -----------------------------------------------------------------------------------


def exchange_code(client: Client, code: str, verifier: str, redirect_uri: str, *,
                  clock: Callable[[], float] | None = None) -> dict:
    """Trade the authorization code from the browser redirect for tokens
    (``POST /cli/token``, proving possession of the PKCE verifier)."""
    status, body = client.post("/cli/token", {
        "grant_type": CODE_GRANT, "code": code, "code_verifier": verifier,
        "redirect_uri": redirect_uri, "client_id": CLIENT_ID})
    if status != 200:
        err = _error(status, body)
        if err.code == "invalid_grant":
            raise AuthError("the browser sign-in was refused; run login again", code="invalid_grant")
        raise err
    return _token_set(body, (clock or time.time)())


class SignInWatch(Protocol):
    """Who started a sign-in and may replace it (the daemon's one sign-in in
    flight). :func:`login` asks ``cancelled`` before each step that would
    show instructions or ask the backend for tokens, and ``commit`` once it
    has them, so a replaced sign-in stops there and stores nothing."""

    def listening(self, server: loopback.CallbackServer) -> None:
        """The browser flow's callback server: ``finish`` it to stop its wait."""

    def device(self) -> None:
        """The device flow starts (the browser's instructions no longer apply)."""

    def cancelled(self) -> bool:
        """A newer sign-in replaced this one."""

    def commit(self) -> bool:
        """The person did their part and the tokens are here: from now on nothing may
        replace this sign-in. False: a newer one already did."""


# The watch of the login whose device code is being polled (poll_device_token's callers
# outside login poll without one).
_polling_for: ContextVar[SignInWatch | None] = ContextVar("pro_device_poll_watch", default=None)


def _check(watch: SignInWatch | None) -> None:
    if watch is not None and watch.cancelled():
        raise AuthError("a new sign-in was started in its place", code=RESTARTED)


def browser_login(client: Client, *, show: Callable[[str], None] = print,
                  open_url: Callable[[str], bool] | None = None,
                  timeout: float = BROWSER_TIMEOUT,
                  clock: Callable[[], float] | None = None,
                  watch: SignInWatch | None = None) -> dict | None:
    """Sign in through the browser: a loopback redirect with PKCE. Returns the
    token set, or None (after saying why) when the browser flow couldn't run
    (no listener, no browser, no redirect within ``timeout``) and the caller
    should fall back to the device flow. A denied sign-in raises, and so does
    one ``watch`` says was replaced (code ``restarted``): before the browser
    opens, and after the callback, before the code is exchanged."""
    open_url = open_url or loopback.open_browser
    verifier, challenge = loopback.pkce_pair()
    state = loopback.new_state()
    try:
        server = loopback.CallbackServer(state)
    except OSError as e:
        show(f"Couldn't listen for the browser sign-in ({_sanitize(e)}); using a device code instead.")
        return None
    with server:
        if watch is not None:
            watch.listening(server)
        _check(watch)
        url = loopback.authorize_url(client.base, server.redirect_uri, state, challenge, CLIENT_ID)
        show("Opening your browser to sign in to brindle Pro...")
        try:
            opened = bool(open_url(url))
        except Exception:  # noqa: BLE001 - whatever the browser launcher did, fall back
            opened = False
        if not opened:
            show("Couldn't open a browser; using a device code instead.")
            return None
        show(f"If your browser didn't open, visit: {url}")
        result = server.wait(timeout)
    _check(watch)
    if result is None:
        show("The browser didn't sign in within the time limit; using a device code instead.")
        return None
    if result.error is not None:
        if result.error == "access_denied":
            raise AuthError("login was denied", code="access_denied")
        raise _error(400, {"error": result.error, "error_description": result.description})
    return exchange_code(client, result.code, verifier, server.redirect_uri, clock=clock)


def login(client: Client, store, *, show: Callable[[str], None] = print,
          sleep: Callable[[float], None] | None = None,
          clock: Callable[[], float] | None = None, browser: bool = False,
          open_url: Callable[[str], bool] | None = None,
          browser_timeout: float = BROWSER_TIMEOUT,
          watch: SignInWatch | None = None) -> license.Entitlement:
    """Log in and store credentials and the entitlement. With ``browser``
    the loopback+PKCE flow is tried first (see :func:`browser_login`) and
    the device flow is the fallback; otherwise the device flow is used.
    A sign-in ``watch`` says was replaced stops at its next step (code
    ``restarted``), and never saves: once it has tokens it commits, which a
    replacement rules out and which rules out a replacement; tokens a replaced
    one already got are revoked. So are those the store refuses. Once they are
    stored the person is signed in: an entitlement the store then refuses is
    held for this process, and the next refresh fetches and stores it."""
    clock = clock or time.time
    creds = None
    if browser:
        creds = browser_login(client, show=show, open_url=open_url, timeout=browser_timeout,
                              clock=clock, watch=watch)
    if creds is None:
        _check(watch)
        if watch is not None:
            watch.device()
        auth = start_device_flow(client)
        _check(watch)
        show(f"To log in to brindle Pro, open {auth.verification_uri}\n"
             f"and enter the code: {auth.user_code}")
        _polling_for.set(watch)      # each login sets its own before it polls
        creds = poll_device_token(client, auth, sleep=sleep, clock=clock)
    creds["base_url"] = client.base
    # This sign-in's own id: refreshes and org switches keep it, a new sign-in gets another
    # (brindle.pro.team_seat switches only the sign-in it decided for).
    creds["signin"] = os.urandom(8).hex()
    signed_in = False
    try:
        # Before the lock, which another brindle may hold for a while.
        if watch is not None and not watch.commit():
            raise AuthError("a new sign-in was started in its place", code=RESTARTED)
        with refresh_lock():
            _invalidate_signin()
            _save(store, creds)     # keep the refresh token before anything else can fail
            _forget_replaced(creds["refresh_token"])
            try:
                got = _fetch_entitlement(client, creds["access_token"], clock(), explicit=True)
                if got == 401:
                    raise AuthError("backend refused its own access token", code="invalid_token")
            except Exception:
                store.delete()
                raise
            signed_in = True        # whatever fails from here on undoes nothing
            _save_entitled(store, {**creds, "entitlement": got[0]}, got[1], clock(), changed=True, login=True)
    except Exception:
        if not signed_in:
            _revoke_quietly(client, creds.get("refresh_token"))
        raise
    return got[1]


# -- refresh ---------------------------------------------------------------------------------------


def _user_home() -> Path:
    """The account's own home directory, from the password database: not
    ``$HOME``, which a sandboxed or test process may have pointed elsewhere."""
    if not hasattr(os, "getuid"):     # Windows: the profile directory, which is the account's home there
        return Path.home()
    try:
        import pwd
    except ImportError:
        return Path.home()
    return Path(pwd.getpwuid(os.getuid()).pw_dir)


def lock_path() -> Path:
    """The refresh lock sits beside the sign-in it guards. The keychain and the
    Secret Service hold one sign-in per OS user, whatever ``$BRINDLE_HOME`` or
    ``$HOME`` a process runs with, so their lock is the user's own
    (``~/.brindle/pro/refresh.lock`` of the account): a lock under each home
    let two brindles (the app's engine and a CLI or worker with another home)
    spend the same refresh token, which the backend revokes as reuse. The file
    store lives under ``$BRINDLE_HOME/pro``, and so does its lock."""
    from brindle.config import brindle_home

    try:
        per_user = keystore.backend_name() != "file"
    except keystore.CredentialError:
        per_user = False
    return (_user_home() / ".brindle" if per_user else brindle_home()) / "pro" / "refresh.lock"


@contextmanager
def refresh_lock(timeout: float = LOCK_TIMEOUT):
    """An exclusive, cross-process lock (``flock``) around every read-rotate-
    save of the refresh token.
    Credential reads bypass caches after acquisition to observe token rotation.
    Every brindle of the OS user waits on this lock, so its holder's keychain
    reads start at once at normal priority, even from background work: queued
    behind a busy machine they held it past LOCK_TIMEOUT, and every request
    that needed a fresh token failed with lock_timeout before it was sent.
    A daemon request waiting to acquire the lock also stops at its deadline."""
    path = lock_path()
    private_file.make_dir(path.parent)
    fd = private_file.open_no_link(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        deadline = time.monotonic() + timeout
        request = spawn.current()
        while True:
            if request is not None and (request.stopped or request.left() <= 0):
                raise AuthError("the request ended while waiting for the sign-in refresh", code="lock_timeout")
            try:
                filelock.acquire(fd, blocking=False)
                break
            except BlockingIOError:
                left = deadline - time.monotonic()
                if left <= 0:
                    raise AuthError("timed out waiting for another brindle process to refresh",
                                    code="lock_timeout") from None
                if request is not None:
                    request.wait(min(0.02, left, request.left()))
                    continue
                time.sleep(0.02)
        try:
            with keystore.uncached_reading(), spawn.starts_at_once():
                yield
        finally:
            filelock.release(fd)
    finally:
        os.close(fd)


# Held from the moment a refresh token is spent until the pair it bought is saved, or kept
# in _unsaved: a process that ends between the two leaves only the spent token behind.
_rotating = threading.RLock()
# (backend, spent refresh token) -> the pair it bought, which the store refused. In memory
# only: nowhere else is as private as the store.
_unsaved: dict[tuple[str, str], dict] = {}
# (backend, refresh token) -> the descriptor holding this process's claim on it (_claim).
_claims: dict[tuple[str, str], int] = {}
# (backend, refresh token) -> when (time.monotonic) it was first sent without an answer.
_unanswered: dict[tuple[str, str], float] = {}
# Told when a rotation starts (True) and is over (False), for whoever may end this process
# meanwhile (the daemon: lifecycle.say_saving). OSError when they can't be told it starts.
on_rotation: Callable[[bool], None] = lambda under_way: None


@contextmanager
def _announced(*, spends: bool):
    """Around a rotation that ``spends`` a token, or only saves a pair already bought: the
    first doesn't start unless whoever may end this process knows, the second always does."""
    try:
        on_rotation(True)
    except OSError as e:
        if spends:
            raise AuthError("the brindle Pro sign-in wasn't refreshed, as brindle's home can't be written: "
                            f"{_sanitize(e.strerror)}", code=NOT_SAVED) from e
    try:
        yield
    finally:
        on_rotation(False)


# The process is ending with pairs in _unsaved, which finish_rotation saves: nothing else rotates.
_leaving = threading.Event()


def finish_rotation(limit: float) -> bool:
    """The process is about to end: wait, at most ``limit`` seconds, for a rotation under way
    on another thread to be saved, and let none start after it. A pair the store refused is
    offered to it once more, as it ends with the process: one write, begun within ``limit``.
    False: something isn't saved."""
    from brindle.pro import credentials

    by = time.monotonic() + limit
    if not _rotating.acquire(timeout=limit):
        return False
    if not _unsaved:
        return True
    # A thread that waits to rotate has the refresh lock, needed here: it must give up, not wait.
    _leaving.set()
    _rotating.release()
    try:
        # Said while it waits for the lock, and again under it: that one is over before the lock is
        # free, so what a daemon that took over says next is never cleared here.
        with (_announced(spends=False), refresh_lock(max(0.0, by - time.monotonic())),
              _announced(spends=False)):
            store = credentials.default_store()
            with spawn.deadline(by - time.monotonic()):
                cur = store.load() or {}
            _forget_replaced(cur.get("refresh_token") or "")
            for key, pair in list(_unsaved.items()):
                if time.monotonic() >= by:
                    return False
                _keep(key[0], store, cur, pair, tries=1)
                _unclaim(key)
    except Exception as e:  # noqa: BLE001 - the process ends all the same
        log.warning("couldn't save the renewed brindle Pro sign-in before leaving (%s)", _sanitize(e))
        return False
    return True


def _claim_path(key: tuple[str, str]) -> Path:
    """Named by a digest, which says nothing of the token; the file stays empty."""
    return lock_path().parent / f"spent-{hashlib.sha256(chr(10).join(key).encode()).hexdigest()[:32]}.lock"


# What flock says of a folder where it can't lock one (EBADF: NFS wants it open for writing).
_NO_FOLDER_LOCKS = {errno.EBADF, errno.EINVAL, errno.ENOTSUP, errno.EOPNOTSUPP, errno.ENOSYS}


def _claim(key: tuple[str, str], recovers: bool = False) -> bool:
    """Take the refresh token in ``key`` for this process, before it is spent. The claim
    outlives the refresh lock when the pair it buys can't be saved: every other brindle
    still reads the spent token then, and sending it would end the session, this process's
    pair included. It is a file lock, so it ends with the process that held the pair.
    AuthError ``not_saved`` when another process has it, or none can be made: nothing is
    spent without one.

    A process that may make no file there claims an existing one, or else locks the folder
    itself, and the answer is False. That state lasts, and says nothing of a store kept
    elsewhere (the keychain): refusing would end every refresh for good. So every process
    looks at the folder's lock first, also one that may write there. Windows has no such lock.
    One that ``recovers`` a lost reply makes do with it whatever kept the file from being made."""
    path, folder = _claim_path(key), None
    try:
        if not private_file.WINDOWS:
            try:
                folder = _lock_now(path.parent.resolve(), os.O_RDONLY)
            except OSError as e:
                # Only a file system that locks no folder, for anyone, rules a holder out. A
                # folder this process can't open may well be another's claim.
                if e.errno not in _NO_FOLDER_LOCKS:
                    raise
        try:
            _claims[key] = _lock_now(path, os.O_RDWR | os.O_CREAT)
            return True
        except OSError as e:
            if isinstance(e, BlockingIOError) or not (
                    recovers or e.errno in (errno.EACCES, errno.EPERM, errno.EROFS)):
                raise
            try:
                _claims[key] = _lock_now(path, os.O_RDONLY)
            except FileNotFoundError:
                if folder is None:
                    raise e from None
                _claims[key], folder = folder, None
            return False
    except BlockingIOError:
        raise AuthError("another brindle process has renewed the brindle Pro sign-in but couldn't save it yet",
                        code=NOT_SAVED) from None
    except OSError as e:
        raise AuthError(f"the brindle Pro sign-in wasn't refreshed, as it couldn't be saved: {_sanitize(e.strerror)}",
                        code=NOT_SAVED) from e
    finally:
        if folder is not None:
            os.close(folder)


def _forget_replaced(token: str) -> None:
    """Let go of pairs kept for sign-ins the store no longer holds (it holds ``token``, "" for
    none): nobody reads the tokens they replace. Call with the refresh lock held."""
    for key in [k for k in _unsaved if k[1] != token]:
        del _unsaved[key]
        _unclaim(key)


def _lock_now(path: Path, flags: int) -> int:
    """A descriptor that holds ``path``'s lock; BlockingIOError when another one does."""
    fd = private_file.open_no_link(path, flags, 0o600)  # mode-ok: always empty, named by a digest, no secret
    try:
        filelock.acquire(fd, blocking=False)
    except BaseException:
        os.close(fd)
        raise
    return fd


def _unclaim(key: tuple[str, str]) -> None:
    """The refresh token in ``key`` is settled. Call with the refresh lock held."""
    fd = _claims.pop(key, None)
    if fd is None:
        return
    os.close(fd)        # first: Windows removes no file that is open
    try:
        _claim_path(key).unlink()
    except OSError:     # an empty file nobody holds: no claim
        pass


@contextmanager
def _uninterrupted():
    """Ctrl-C and a request to end (SIGTERM, SIGHUP) wait until this block is done; for
    `security` too, which inherits it. The mask is this thread's: a process with others
    can still be ended through them. Windows has no such mask."""
    if sys.platform == "win32":
        yield
        return
    before = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGINT, signal.SIGTERM, signal.SIGHUP})
    try:
        yield
    finally:
        signal.pthread_sigmask(signal.SIG_SETMASK, before)


def _save(store, record: dict, tries: int = SAVE_TRIES) -> bool:
    """Store a sign-in the server just changed, with the refresh lock held. A store that
    refuses is asked again at once, ``tries`` times in all, then AuthError ``not_saved``.
    The deadline of the request this runs for doesn't apply: what the server did can't be
    undone, so a keychain write that never starts would lose it.

    A record too long for the store, which couldn't keep the entitlement in a file either
    (credentials.KeychainStore), is saved without it: it can be fetched again, where the
    tokens can't; the answer is False then."""
    whole, began = True, time.monotonic()
    for left in reversed(range(tries)):
        try:
            with spawn.after_response():
                try:
                    store.save(record)
                except keystore.TooLong as e:
                    if "entitlement" not in record:
                        raise
                    log.warning("the entitlement isn't stored with the brindle Pro sign-in (%s)", _sanitize(e))
                    whole, record = False, {k: v for k, v in record.items() if k != "entitlement"}
                    store.save(record)
            return whole
        except (keystore.CredentialError, OSError, spawn.Busy) as e:
            if not left or time.monotonic() - began > SPEND_WITHIN:
                raise AuthError(f"couldn't save the brindle Pro sign-in: {_sanitize(e)}", code=NOT_SAVED) from e


def _save_entitled(store, record: dict, ent: license.Entitlement, now: float, *,
                   changed: bool = False, login: bool = False) -> None:
    """:func:`_save` a ``record`` with the entitlement ``ent`` just fetched for it, and drop what
    was cached of the one before; the marker too, when who is signed in, or their org, ``changed``.
    An entitlement the store has no room for is held for this process, where a read of the store
    wouldn't find it. All under the refresh lock: a logout or switch comes after it, and clears it.
    A ``login`` has its tokens stored already: a step that fails is logged, and undoes nothing."""
    whole = False

    def save() -> None:
        nonlocal whole
        whole = _save(store, record)

    for step in (save, *((_note_signin,) if changed else ()), license.clear_cache):
        try:
            step()
        except Exception as e:  # noqa: BLE001 - see above
            if not login:
                raise
            log.warning("signed in, but not all of it is stored or told yet (%s)", _sanitize(e))
    if not whole:
        license.hold(ent, now, record["refresh_token"])


def _check_room(store, writable: bool) -> None:
    """AuthError ``not_saved`` when a new pair plainly couldn't be saved now (a full disk).
    The keychain and the Secret Service have no harmless write to try: they are on the
    user's own disk, as the refresh lock is, so its folder answers for them, if files can
    be made there (``writable``)."""
    folder = getattr(store, "dir", None) or (lock_path().parent if writable else None)
    if folder is None:
        return
    try:
        keystore.check_room(folder)
    except keystore.CredentialError as e:
        raise AuthError(f"the brindle Pro sign-in wasn't refreshed, as it couldn't be saved: {_sanitize(e)}",
                        code=NOT_SAVED) from e


def _lately_unanswered(key: tuple[str, str]) -> bool:
    first = _unanswered.get(key)
    return first is not None and time.monotonic() - first <= SPEND_WITHIN


def _spend(client: Client, old: str, recovers: bool) -> tuple[int, dict]:
    """Send the rotation of ``old`` and return the answer. When a reply is lost (the
    connection dropped, a gateway gave up), the server may have rotated already. It takes
    the spent token again only within its grace, so the same token is sent again at once,
    SPEND_SENDS times in all and only within SPEND_WITHIN of the first, counted from when that
    one was connected and about to be written: the server's grace can't have begun before.

    A token still unanswered after that is sent by a later refresh as any other: if the
    server never got it, it still works, and nothing else would. If the server did rotate,
    no brindle has the pair (one that got it saved it, or holds the claim), so the refusal
    ends a session that was lost already. Not by the refresh that ``recovers`` it, though,
    when this process was held up until the time had passed: that one skipped the checks
    before a first send."""
    key = (client.base, old)
    if not _lately_unanswered(key):
        _unanswered.pop(key, None)
        if recovers:
            raise TransportError("the brindle Pro server didn't answer in time; brindle asks it again shortly",
                                 unsent=True)
    first = [_unanswered[key]] if key in _unanswered else []
    for left in reversed(range(SPEND_SENDS)):
        asked, before = time.monotonic(), _first_sent.set(first)
        try:
            status, body = client.post("/token/refresh", {
                "grant_type": "refresh_token", "refresh_token": old, "client_id": CLIENT_ID})
        except AirGapped:
            raise
        except TransportError as e:
            if not e.unsent and not first:
                first.append(asked)     # by a transport that doesn't say when
            if first:
                _unanswered[key] = first[0]
            again = left > 0 and _lately_unanswered(key)
            if not again:
                raise
            continue
        finally:
            _first_sent.reset(before)
        if status not in (502, 504):
            _unanswered.pop(key, None)
            return status, body
        if not first:
            first.append(asked)
        _unanswered[key] = first[0]
        if not left or not _lately_unanswered(key):
            break
    return status, body


def _rotate(client: Client, store, cur: dict, now: float, *, adopt: bool = False,
            explicit: bool = False) -> dict:
    """Spend the refresh token once and save the new pair immediately. Call
    with the refresh lock held.

    Nothing is spent while the store plainly can't be written (:func:`_check_room`). When
    the save fails all the same, the new pair is kept in this process's memory and
    ``not_saved`` raised: the next rotation of the token it replaces saves that pair
    instead of sending the spent token. Meanwhile no other process sends it either
    (:func:`_claim`). A pair kept so is lost if the process ends first.

    A refusal (``invalid_grant``) signs out only if the store still holds the
    token that was refused. If another brindle saved a newer pair meanwhile
    (one that rotated without this lock), that pair is the sign-in now: with
    ``adopt`` it is returned for the caller to use; otherwise nothing is
    deleted and ``record_changed`` is raised.

    A failure (the backend unreachable, an error answer other than that the session is
    gone, or a reply with no usable token pair) starts a wait for this backend's
    rotations as :func:`_fetch_entitlement` does for its fetches: until it passes, a
    rotation that isn't ``explicit`` sends nothing and raises a ``backoff`` error. A
    new token pair, or an answer that the session is gone, ends that wait (and only
    that one). It holds nothing back for a token whose reply was lost moments ago: the
    server's grace for it would be over first."""
    with _rotating:
        if _leaving.is_set():
            raise AuthError("the brindle Pro sign-in wasn't refreshed, as brindle is stopping", code=NOT_SAVED)
        return _rotate_now(_capped(client), store, cur, now, adopt, explicit)


def _rotate_now(client: Client, store, cur: dict, now: float, adopt: bool, explicit: bool) -> dict:
    old = cur.get("refresh_token")
    if not old:
        raise AuthError("not logged in", code="invalid_grant", revoked=True)
    key = (client.base, old)
    _forget_replaced(old)
    if key in _unsaved:
        with _announced(spends=False):
            new = _keep(client.base, store, cur, _unsaved[key])
            _unclaim(key)
        if new["access_expires_at"] > now + ACCESS_SLACK:
            return new
        return _rotate_now(client, store, new, now, adopt, explicit)      # kept past its access token's life
    # Sent moments ago without an answer (not: no connection was made): it may be spent already,
    # and the server gives the pair again only now. What would keep a token from being spent
    # must not hold that back: waiting loses a pair the server made for sure, and sending loses
    # one only if this process ends before the store takes it.
    recovers = _lately_unanswered(key)
    if not explicit and not recovers:
        held = _backoff_wait(client.base, now, (ROTATION,))
        if held is not None:
            raise held
    with _announced(spends=not recovers):
        own_file = _claim(key, recovers)
        try:
            if not recovers:
                _check_room(store, own_file)
            # From the first send: once the server has rotated, only this process can have the
            # pair. On this thread, a Ctrl-C waits as long as the answer and its save take, a second
            # or so, at worst ROTATION_LIMIT (a server and a store that both hang); a process with
            # other threads can still be ended through them.
            with _uninterrupted():
                return _buy(client, store, cur, now, adopt, recovers)
        finally:
            if key not in _unsaved:
                _unclaim(key)


def _buy(client: Client, store, cur: dict, now: float, adopt: bool, recovers: bool) -> dict:
    """Send ``cur``'s refresh token, claimed for this process, and keep the pair it buys."""
    old = cur["refresh_token"]
    try:
        status, body = _spend(client, old, recovers)
    except AirGapped:
        raise
    except TransportError as e:
        _backoff_failed(client.base, now, e, ROTATION)
        raise
    if status != 200:
        err = _error(status, body)
        if err.revoked:
            _backoff_answered(client.base, ROTATION)
        else:       # as for a fetch: only an answer that the session is gone ends the wait
            _backoff_failed(client.base, now, err, ROTATION)
        if err.revoked:
            try:
                now_stored = store.load() or {}
            except Exception:  # noqa: BLE001 - unreadable: don't destroy what can't be checked
                raise err from None
            newer = now_stored.get("refresh_token")
            if newer and newer != old:
                log.info("refresh token refused after another process rotated it; using the stored sign-in")
                license.clear_cache()
                if adopt:
                    return now_stored
                raise AuthError("the stored sign-in changed", code="record_changed") from None
            _invalidate_signin()
            store.delete()
            license.clear_cache()
        raise err
    try:
        pair = _token_set(body, now, old_refresh=old)
    except AuthError as e:      # an answer with no usable token pair: the server is failing
        _backoff_failed(client.base, now, e, ROTATION)
        raise
    return _keep(client.base, store, cur, pair)


def _keep(base: str, store, cur: dict, pair: dict, tries: int = SAVE_TRIES) -> dict:
    """Save the ``pair`` that ``cur``'s refresh token bought; in _unsaved until that worked."""
    key = (base, cur["refresh_token"])
    new = {**cur, **pair, "base_url": base}
    with _uninterrupted():
        _unsaved[key] = pair
        _save(store, new, tries)
        del _unsaved[key]
    # Ends only the rotations' wait: an entitlement fetch that keeps failing keeps doubling its own.
    _backoff_answered(base, ROTATION)
    return new


def _usable_entitlement(cur: dict, issuer: str, now: float) -> license.Entitlement | None:
    try:
        ent = license.verify(cur.get("entitlement") or "", issuer=issuer, now=now, grace=0)
    except license.LicenseError:
        return None
    return None if license.needs_refresh(ent, now) else ent


def refresh(client: Client, store, seen: dict | None = None, *, now: float | None = None,
            force: bool = False, explicit: bool = False) -> license.Entitlement:
    """Get a fresh entitlement, rotating the refresh token when the access
    token is expired (or ``force``). ``seen`` is the credentials the caller
    read before deciding to refresh: if another process rotated them since,
    its result is used instead of spending a refresh token again. ``explicit``:
    a person asked for it, so no wait after a failure holds it back (see
    :func:`_fetch_entitlement`)."""
    from brindle.pro import credentials

    with refresh_lock():
        credentials.check_request_signin(store)
        cur = store.load() or {}
        if not cur.get("refresh_token"):
            raise AuthError("not logged in to brindle Pro", code="invalid_grant", revoked=True)
        elsewhere = seen is not None and cur.get("refresh_token") != seen.get("refresh_token")
        if elsewhere:
            t = time.time() if now is None else now
            ent = _usable_entitlement(cur, client.base, t)
            if ent is not None:
                license.clear_cache()
                return ent
        return _refresh_locked(client, store, cur, now, force=force and not elsewhere, adopt=True,
                               explicit=explicit)


def _refresh_locked(client: Client, store, cur: dict, now: float | None, *,
                    force: bool = False, adopt: bool = False,
                    explicit: bool = False) -> license.Entitlement:
    """Fetch and save an entitlement for the credentials selected under the refresh lock,
    and clear what was cached of the one before."""
    t = time.time() if now is None else now
    fresh_access = bool(cur.get("access_token")) and \
        float(cur.get("access_expires_at") or 0) > t + ACCESS_SLACK
    rotated = force or not fresh_access
    if rotated:
        if not explicit and not _lately_unanswered((client.base, cur["refresh_token"])):
            # The fetch this token is for would be held back: don't spend a rotation on it.
            held = _entitlement_wait(client.base, t)
            if held is not None:
                raise held
        cur = _rotate(client, store, cur, t, adopt=adopt, explicit=explicit)
    org = cur.get("org_id")
    got = _fetch_entitlement(client, cur["access_token"], now, org, explicit=explicit)
    if got == 401 and not rotated:
        cur = _rotate(client, store, cur, time.time() if now is None else now, adopt=adopt,
                      explicit=explicit)
        got = _fetch_entitlement(client, cur["access_token"], now, org, explicit=explicit)
    if got == 401:
        raise AuthError("backend refused a fresh access token", code="invalid_token")
    if license.paid(cur.get("entitlement")) and not license.paid(got[0]):
        cur["subscription_ended"] = True     # told once, by license.take_ended_notice
    cur["entitlement"] = got[0]
    _save_entitled(store, cur, got[1], t)
    return got[1]


def refresh_captured(store, record: dict, transport: Transport | None = None, *,
                     now: float | None = None) -> dict:
    """Refresh a credential ``record`` read earlier, all under the refresh lock like
    :func:`refresh`: if the store no longer holds exactly ``record`` nothing is
    sent (``AuthError`` code ``record_changed``); otherwise ``record``'s own
    refresh token is spent at ``record``'s own ``base_url`` and the rotated pair
    is saved at once, and only then is the entitlement fetched and the record
    updated. If that fetch fails, the saved pair is kept and the error raised."""
    client = Client(record.get("base_url"), transport)
    with refresh_lock():
        if (store.load() or {}) != record:
            raise AuthError("the stored sign-in changed", code="record_changed")
        new = _rotate(client, store, record, time.time() if now is None else now)
        got = _fetch_entitlement(client, new["access_token"], now, new.get("org_id"))
        if got == 401:
            raise AuthError("backend refused a fresh access token", code="invalid_token")
        new = {**new, "entitlement": got[0]}
        _save_entitled(store, new, got[1], time.time() if now is None else now)
    return new


def refresh_after_provider_update() -> None:
    """Send the new catalogs without waiting for the next entitlement sweep."""
    from brindle.pro import credentials

    if airgap.enabled():
        return
    try:
        store = credentials.default_store()
        with refresh_lock():
            record = store.load() or {}
            if not record.get("org_id") or not record.get("refresh_token"):
                return
            client = Client(record.get("base_url"))
            # Keep the fetch bound to this issuer if an older client writes outside the lock.
            _refresh_locked(client, store, record, None)
    except Exception:  # noqa: BLE001 - an optional report must not fail an install
        log.debug("couldn't refresh the entitlement after the provider update")


def switch_org(client: Client, store, org_id: str | None, *,
               now: float | None = None, expect: Callable[[dict], bool] | None = None,
               explicit: bool = False) -> license.Entitlement:
    """Make ``org_id`` (None: the personal org) the org whose entitlement is
    stored and used. Nothing changes unless the backend issues a valid
    entitlement for it. ``expect``: checked against the stored credentials
    under the refresh lock first; False changes nothing (``record_changed``).
    ``explicit``: a person chose the org, so no wait after a failed fetch holds it back."""
    if org_id is not None and not ORG_ID_RE.match(org_id):
        raise AuthError("invalid org id", code="bad_request")
    with refresh_lock():
        t = time.time() if now is None else now
        cur = store.load() or {}
        if not cur.get("refresh_token"):
            raise AuthError("not logged in to brindle Pro (run `brindle account login`)",
                            code="not_logged_in")
        if expect is not None and not expect(cur):
            raise AuthError("the stored sign-in changed", code="record_changed")
        if float(cur.get("access_expires_at") or 0) <= t + ACCESS_SLACK:
            cur = _rotate(client, store, cur, t, explicit=explicit)
        got = _fetch_entitlement(client, cur["access_token"], now, org_id, explicit=explicit)
        if got == 401:
            cur = _rotate(client, store, cur, time.time() if now is None else now, explicit=explicit)
            got = _fetch_entitlement(client, cur["access_token"], now, org_id, explicit=explicit)
        if got == 401:
            raise AuthError("backend refused a fresh access token", code="invalid_token")
        if got[1].org_id != (org_id or got[1].org_id):
            raise AuthError("backend returned an entitlement for another org", code="bad_response")
        cur["entitlement"] = got[0]
        if org_id is None:
            cur.pop("org_id", None)
        else:
            cur["org_id"] = org_id
        _invalidate_signin()
        _save_entitled(store, cur, got[1], t, changed=True)
    return got[1]


class WarmSignIn(Protocol):
    """The process's warm sign-in (:mod:`brindle.pro.warm_token`, the daemon's)."""

    def serves(self, store) -> bool:
        """Whether this holder keeps ``store``'s sign-in."""

    @property
    def view(self):
        """The store as this process's requests read it (from memory)."""

    def pin(self, store=None) -> tuple:
        """(a view bound to the sign-in held now, that sign-in's record); a ``store``
        already pinned stays pinned, or fails closed if its sign-in was replaced."""

    def recover(self) -> BaseException | None:
        """Start a background reload of the entitlement; what the last refresh ran into."""

    def grant(self, client: Client, generation: int | None = None) -> tuple[str, int]:
        """(an unexpired access token for ``client``'s backend, its sign-in's generation);
        raises ``record_changed`` for another sign-in (``generation``) or backend."""

    def refused(self, client: Client, stale: str, generation: int) -> str | None:
        """After a 401 for ``stale``: a newer token of the same sign-in if one is ready, without waiting."""


# The daemon's warm sign-in, when one is installed: its requests use the access token
# it holds in memory and never wait on the refresh lock while that token is unexpired.
_warm: WarmSignIn | None = None


def warm_for(store) -> WarmSignIn | None:
    """The warm sign-in that keeps ``store``'s sign-in in this process, if any."""
    warm = _warm
    return warm if warm is not None and warm.serves(store) else None


_warm_for = warm_for


def warm_view(store):
    """``store`` as the warm sign-in that keeps it holds it in memory (its reads need
    no keychain), or ``store`` itself when none does."""
    warm = _warm_for(store)
    return store if warm is None else warm.view


def warm_pin(store) -> tuple | None:
    """(a view of ``store`` bound to the sign-in the warm sign-in holds now, that
    sign-in's record): a request builds its client from the record, checks the
    entitlement through the view and gets a token for that same sign-in, or fails
    closed. None when no warm sign-in keeps ``store``."""
    warm = _warm_for(store)
    return None if warm is None else warm.pin(store)


def warm_access(client: Client, store) -> str | None:
    """The warm sign-in's access token for ``store`` (for the sign-in a pinned view is
    bound to) at ``client``'s backend, or None when no warm sign-in keeps that store
    (the caller reads the store itself). Raises ``record_changed`` on a mismatch."""
    warm = _warm_for(store)
    return None if warm is None else warm.grant(client, getattr(store, "generation", None))[0]


def signin_marker() -> Path:
    """Changed by every login, logout and org switch of this OS user's sign-in
    (beside its refresh lock), never by a token rotation: a process holding the
    sign-in in memory reads it to notice that what it holds was replaced."""
    return lock_path().with_name("signin.changed")


def _write_marker() -> None:
    # Put in place whole (a fresh file renamed over it): a reader never sees
    # it half written, and a marker file that lost its write permission is
    # still replaced. Only a folder that can't be written to stops it. This user's
    # alone: whoever could change it would make every holder drop its sign-in.
    import secrets

    private_file.write_text(signin_marker(), secrets.token_hex(8))


def signin_generation(marker: Path | None = None) -> str:
    """Which sign-in is stored, as every reader that holds something for one
    compares it (the ping's staff answer, the warm token): the marker's
    content and the fallback generation kept in the refresh lock's file
    beside it (_bump_lock_generation), "" for either not there yet. Raises
    OSError when one can't be read."""
    marker = signin_marker() if marker is None else marker
    parts = []
    for path in (marker, marker.with_name("refresh.lock")):
        try:
            parts.append(path.read_text(encoding="utf-8", errors="replace"))
        except FileNotFoundError:
            parts.append("")
    return "\0".join(parts)


def signin_generation_or_none() -> str | None:
    """The sign-in generation, or None when its marker is unreadable."""
    try:
        return signin_generation()
    except OSError:
        return None


def _bump_lock_generation() -> None:
    # The fallback when the marker can't be replaced (its folder can't be
    # written to): the refresh lock's own file, which every caller here holds
    # open for writing (refresh_lock), gets a fresh generation, written in
    # place at a fixed length, from the start of this descriptor of its own (no
    # os.pwrite: Windows has none).
    import secrets

    fd = private_file.open_no_link(lock_path(), os.O_WRONLY)
    try:
        os.write(fd, secrets.token_hex(8).encode())
    finally:
        os.close(fd)


_signin_hooks: list[Callable[[], None]] = []


def _note_signin() -> None:
    """Mark the sign-in replaced (login, logout, org switch). Call with the refresh lock held."""
    try:
        _write_marker()
    except OSError:
        log.debug("couldn't mark the sign-in changed")
    for hook in _signin_hooks:
        hook()


def _invalidate_signin() -> None:
    """Before the stored sign-in changes (login, org switch, logout), with the
    refresh lock held: a fresh marker, so whatever was kept for the sign-in
    being replaced (the daily ping's staff answer, active_ping) stops counting
    before anything of the new one is stored, however the change ends. The
    marker is as wide as the sign-in (the OS user's for the keychain, every
    $BRINDLE_HOME's answer included). Best effort: a marker that can't be
    replaced never fails a login, logout or org switch. The generation in
    the refresh lock's file, as wide as the marker and read with it by
    every reader (signin_generation), is bumped instead; and what this home
    kept for the ping is dropped too (active_ping.drop_staff)."""
    try:
        _write_marker()
        return
    except OSError:
        log.debug("couldn't mark the sign-in as changing")
    try:
        _bump_lock_generation()
    except OSError:
        log.debug("couldn't bump the sign-in generation either")
    try:
        from brindle import active_ping

        active_ping.drop_staff()
    except Exception:  # noqa: BLE001 - the ping's own bookkeeping never fails a sign-in change
        pass


_unauthorized: ContextVar[Callable[[], None] | None] = ContextVar("auth_unauthorized", default=None)


@contextmanager
def observe_unauthorized(observe: Callable[[], None] | None):
    """Observe the first 401 before token recovery can replace the response."""
    token = _unauthorized.set(observe)
    try:
        yield
    finally:
        _unauthorized.reset(token)


def authed(client: Client, store, method: str, path: str, form: dict | None = None,
           *, now: float | None = None, headers: dict | None = None,
           expect: Callable[[dict], bool] | None = None,
           wanted: Callable[[], bool] | None = None) -> tuple[int, dict]:
    """Call a Bearer endpoint (with extra ``headers``), refreshing the access
    token first if it is about to expire and once more if the backend answers 401.
    With a warm sign-in for ``store`` (the daemon's), its in-memory token is used:
    no store read and no refresh lock while it is unexpired, and a 401 is sent
    again only with a newer token of the same sign-in already at hand (else a
    renewal is started). It fails closed (``record_changed``) rather than send for
    another sign-in or backend than the one ``store`` (a pinned view) and ``client``
    were made for. ``expect``: on the store's own record (every one it reads, also after a
    renewal), ``expect(record)`` must hold or nothing is sent (``record_changed``): the caller's
    way to send only for the sign-in it was made for when the store is read from disk here.
    ``wanted``: asked right before each send, after any wait for a token; nothing is sent
    (``not_wanted``) once it says no."""
    from brindle.pro import credentials

    def send(token: str | None) -> tuple[int, dict]:
        if wanted is not None and not wanted():
            raise AuthError("the request is no longer wanted", code="not_wanted")
        return client.call(method, path, form, token=token, headers=headers)

    def checked(record: dict) -> dict:
        if expect is not None and not expect(record):
            raise AuthError("the stored sign-in changed", code="record_changed")
        return record

    observe = _unauthorized.get()
    warm = _warm_for(store) if now is None else None
    if warm is not None:
        token, generation = warm.grant(client, getattr(store, "generation", None))
        status, body = send(token)
        if status == 401:
            if observe is not None:
                observe()
            newer = warm.refused(client, token, generation)
            if newer is not None:
                status, body = send(newer)
        return status, body
    t = time.time() if now is None else now
    cur = checked(credentials.request_load(store) or {})
    if not cur.get("refresh_token"):
        raise AuthError("not logged in to brindle Pro (run `brindle account login`)",
                        code="not_logged_in")
    if float(cur.get("access_expires_at") or 0) <= t + ACCESS_SLACK:
        refresh(client, store, cur, now=now)
        cur = checked(credentials.request_load(store) or {})
    status, body = send(cur.get("access_token"))
    if status == 401:
        if observe is not None:
            observe()
        refresh(client, store, cur, now=now, force=True)
        cur = checked(credentials.request_load(store) or {})
        status, body = send(cur.get("access_token"))
    return status, body


# -- logout, account, billing -------------------------------------------------------------------------


def _revoke_quietly(client: Client | None, token: str | None) -> None:
    if client is None or not token:
        return
    try:
        client.post("/token/revoke", {"token": token, "token_type_hint": "refresh_token",
                                      "client_id": CLIENT_ID})
    except AuthError as e:
        log.info("server-side revocation failed (%s)", e.code)


def logout(client: Client | None, store) -> None:
    """Best-effort server-side revocation (which ends the whole session),
    then always forget local credentials, once the sign-in marker says the
    sign-in changed (best effort: _invalidate_signin)."""
    with refresh_lock():
        _invalidate_signin()
        try:
            creds = store.load() or {}
        except Exception:  # noqa: BLE001 - still delete below
            creds = {}
        token = creds.get("refresh_token")
        if client is not None and token:       # the live one, if the store refused to take it
            key = (client.base, token)
            token = _unsaved.pop(key, creds)["refresh_token"]
            _unclaim(key)
        _revoke_quietly(client, token)
        store.delete()
        _forget_replaced("")
        _note_signin()
    license.clear_cache()


def me(client: Client, store) -> dict:
    status, body = authed(client, store, "GET", "/me")
    if status != 200:
        raise _error(status, body)
    _remember_staff(client, store, body)
    return {k: _sanitize(body[k]) for k in ("sub", "email", "name", "first_name", "last_name", "org_id", "plan", "status", "seats")
            if body.get(k) is not None}


def _remember_staff(client: Client, store, body: dict) -> None:
    """Keep ``/me``'s staff answer for the daily ping, which never asks
    (debuglog.cached_staff), when the stored sign-in is still the one that
    was asked about: same backend, and the entitlement's subject is /me's."""
    from brindle import debuglog

    try:
        creds = store.load() or {}
        if (not creds.get("refresh_token") or base_url(creds.get("base_url")) != client.base
                or body.get("sub") != debuglog.entitlement_sub(creds)):
            return
    except Exception:  # noqa: BLE001 - unreadable: nothing kept
        return
    debuglog.remember_staff(client.base, creds, body.get("staff") is True)


def member_orgs(client: Client, store) -> set[str]:
    """The ids of every org the signed-in person belongs to."""
    status, body = authed(client, store, "GET", "/orgs")
    if status != 200:
        raise _error(status, body)
    orgs = body.get("orgs") if isinstance(body.get("orgs"), list) else []
    return {str(o["org_id"]) for o in orgs if isinstance(o, dict) and o.get("org_id")}


def _billing_url(client: Client, store, path: str, body: dict | None = None) -> str:
    status, body = authed(client, store, "POST", path, JSONBody(body) if body else {})
    if status != 200:
        raise _error(status, body)
    url = body.get("url")
    if not isinstance(url, str) or urllib.parse.urlsplit(url).scheme != "https":
        raise AuthError("backend returned no valid billing URL", code="bad_response")
    return _sanitize(url, 2048)


def checkout_url(client: Client, store, *, plan: str = "pro", seats: int | None = None,
                 org_id: str | None = None, trial: bool | None = None) -> str:
    """A Stripe checkout URL for upgrading (``POST /billing/checkout``): Pro
    for your personal org by default, or Team or Enterprise with ``seats`` for
    a team org you administer (``trial``: Enterprise's free trial)."""
    body = {"plan": plan, "seats": seats, "org_id": org_id, "trial": trial} \
        if plan != "pro" or org_id else {}
    return _billing_url(client, store, "/billing/checkout", {k: v for k, v in body.items() if v is not None})


def portal_url(client: Client, store, org_id: str | None = None) -> str:
    """The billing portal URL (``POST /billing/portal``), for ``org_id`` if given."""
    path = "/billing/portal" + (f"?org_id={urllib.parse.quote(org_id, safe='')}" if org_id else "")
    return _billing_url(client, store, path)


def create_org(client: Client, store, name: str) -> dict:
    """Create a team org you own (``POST /orgs``); it has no plan until checkout."""
    status, body = authed(client, store, "POST", "/orgs", JSONBody({"name": name}))
    if status != 200:
        raise _error(status, body)
    return {k: _sanitize(body.get(k, ""), 64) for k in ("org_id", "name", "role")}


def create_invite(client: Client, store, org_id: str, email: str, role: str = "member") -> dict:
    """Invite ``email`` to ``org_id`` (``POST /orgs/{org_id}/invites``, admin+)."""
    status, body = authed(client, store, "POST", f"/orgs/{urllib.parse.quote(org_id, safe='')}/invites",
                          JSONBody({"email": email, "role": role}))
    if status != 200:
        error = _error(status, body)
        error.status = status  # for a caller that answers with the server's refusal status
        raise error
    invite: dict[str, str | bool] = {
        k: _sanitize(body.get(k, ""), 320) for k in ("invite_code", "org_id", "email", "role")
    }
    join_url = body.get("join_url")
    if isinstance(join_url, str):
        invite["join_url"] = _sanitize(join_url, 2048)
    email_sent = body.get("email_sent")
    if isinstance(email_sent, bool):
        invite["email_sent"] = email_sent
    return invite


def set_seats(client: Client, store, org_id: str, seats: int) -> tuple[int, dict]:
    """Set a team org's seat count (``POST /orgs/{org_id}/seats``, billing admin).
    Returns the raw answer; the caller maps the errors."""
    return authed(client, store, "POST", f"/orgs/{urllib.parse.quote(org_id, safe='')}/seats",
                  JSONBody({"seats": seats}))


def accept_invite(client: Client, store, code: str) -> dict:
    """Join the org an invite code is for (``POST /invites/accept``)."""
    status, body = authed(client, store, "POST", "/invites/accept", JSONBody({"invite_code": code}))
    if status != 200:
        raise _error(status, body)
    return {k: _sanitize(body.get(k, ""), 64) for k in ("org_id", "role")}


def _learning_sharing(client: Client, store, method: str, org_id: str, body: dict | None) -> dict:
    if not ORG_ID_RE.match(org_id):
        raise AuthError("invalid org id", code="bad_request")
    status, got = authed(client, store, method,
                         f"/orgs/{urllib.parse.quote(org_id, safe='')}/learning-sharing",
                         JSONBody(body) if body is not None else None)
    if status != 200:
        raise _error(status, got)
    if not isinstance(got.get("enabled"), bool):
        raise AuthError("backend returned no learning-sharing state", code="bad_response")
    updated = got.get("updated_at")
    return {"org_id": _sanitize(got.get("org_id", org_id), 64), "enabled": got["enabled"],
            "updated_at": updated if isinstance(updated, int) and not isinstance(updated, bool) else None}


def get_learning_sharing(client: Client, store, org_id: str) -> dict:
    """Whether ``org_id`` pools its learning data with the other orgs in its
    company (``GET /orgs/{org_id}/learning-sharing``); off unless an admin
    turned it on."""
    return _learning_sharing(client, store, "GET", org_id, None)


def set_learning_sharing(client: Client, store, org_id: str, enabled: bool) -> dict:
    """Turn learning sharing on or off (``PUT /orgs/{org_id}/learning-sharing``,
    owner/admin only: the backend answers 403 otherwise)."""
    return _learning_sharing(client, store, "PUT", org_id, {"enabled": enabled})


def _company(client: Client, store, method: str, org_id: str, body: dict | None) -> dict:
    if not ORG_ID_RE.match(org_id):
        raise AuthError("invalid org id", code="bad_request")
    status, got = authed(client, store, method,
                         f"/orgs/{urllib.parse.quote(org_id, safe='')}/company",
                         JSONBody(body) if body is not None else None)
    if status != 200:
        raise _error(status, got)
    company = got.get("company_id")
    if "company_id" not in got or not (company is None or (isinstance(company, str) and company)):
        raise AuthError("backend returned no company state", code="bad_response")
    return {"org_id": _sanitize(got.get("org_id", org_id), 64),
            "company_id": None if company is None else _sanitize(company, 64)}


def get_company(client: Client, store, org_id: str) -> dict:
    """The company ``org_id`` is linked into, if any (``GET /orgs/{org_id}/company``).
    Learning is pooled only between the orgs of one company."""
    return _company(client, store, "GET", org_id, None)


def link_company(client: Client, store, org_id: str, other_org_id: str) -> dict:
    """Link ``org_id`` and ``other_org_id`` into one company (``PUT
    /orgs/{org_id}/company``); the backend answers 403 unless the caller owns both."""
    if not ORG_ID_RE.match(other_org_id):
        raise AuthError("invalid org id", code="bad_request")
    return _company(client, store, "PUT", org_id, {"link_with": other_org_id})


def unlink_company(client: Client, store, org_id: str) -> dict:
    """Take ``org_id`` out of its company (``PUT /orgs/{org_id}/company``)."""
    return _company(client, store, "PUT", org_id, {"unlink": True})


POLICY_ROLE_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")
MEMBER_RE = re.compile(r"^[\x21-\x7e]{1,128}$")


def set_policy_role(client: Client, store, org_id: str, sub: str, policy_role: str | None) -> dict:
    """Give member ``sub`` of ``org_id`` a policy role, or none (``PUT
    /orgs/{org_id}/members/{sub}/policy-role``, admin+; the backend answers
    403 ``enterprise_required`` below Enterprise)."""
    if not ORG_ID_RE.match(org_id):
        raise AuthError("invalid org id", code="bad_request")
    if not MEMBER_RE.match(sub):
        raise AuthError("invalid member id", code="bad_request")
    if policy_role is not None and not POLICY_ROLE_RE.match(policy_role):
        raise AuthError("invalid policy role: a lowercase letter, then up to 31 lowercase "
                        "letters, digits, _ or -", code="bad_request")
    status, got = authed(client, store, "PUT",
                         f"/orgs/{urllib.parse.quote(org_id, safe='')}/members/"
                         f"{urllib.parse.quote(sub, safe='')}/policy-role",
                         JSONBody({"policy_role": policy_role}))
    if status != 200:
        raise _error(status, got)
    if got.get("policy_role", ...) != policy_role:
        raise AuthError("backend didn't confirm the policy role", code="bad_response")
    return {"org_id": _sanitize(got.get("org_id", org_id), 64),
            "sub": _sanitize(got.get("sub", sub), 128), "policy_role": policy_role}
