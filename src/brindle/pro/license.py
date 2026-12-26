"""Offline verification of brindle Pro entitlements, and the helpers other
modules use to gate features (``features()``, ``has()``, ``require()``).

The backend has two token kinds signed by the same Ed25519 key: short-lived
access tokens (``typ: at+jwt``, opaque to this client, only sent as Bearer)
and entitlements from ``GET /entitlement`` (``typ: brindle-entitlement+jwt``,
``token_use: entitlement``), which are what this module verifies. The
header names a ``kid``, which must be one of the keys pinned in
:mod:`brindle.pro.keys`. Claims::

    iss, aud="brindle-pro", sub, org_id, plan, status, features[], seats,
    iat, exp, kid, jti, token_use="entitlement"

``iss`` must equal the base URL the entitlement was fetched from.

Everything fails closed: any problem -- a malformed token, an unknown key, a
bad signature, the wrong ``alg``/``typ``/``aud``/``iss``/``token_use``, an
expired token outside its grace, unreadable credentials -- means no
entitlement and no features.

Offline grace: an expired entitlement is still honoured (flagged
``in_grace``) until ``exp + grace`` (default 1 hour), long enough to ride
out a brief outage; ``grace`` is clamped to ``MAX_GRACE`` (14 days) however it
is configured. The bound comes from a signed claim, so nothing a user can
edit on disk extends it.

Offline license (brindle Enterprise): ``brindle account license install <file>``
stores an entitlement issued for offline use (``$BRINDLE_HOME/pro/license.jwt``,
0600) after verifying it against the pinned keys; see :func:`install`. In
air-gap mode (:mod:`brindle.airgap`) :func:`current` uses it and never
refreshes anything; outside air-gap mode it is used when there is no login.
Its issuer isn't checked against a backend URL, only its signature, type,
audience and validity.

Only pinned keys are trusted, in every mode: nothing in the environment can
make the client trust a key it didn't ship with. To test against a local
backend, pin its key in ``keys.py`` in your own checkout and don't commit it.

Tokens are never logged or put in exception messages.
"""

from __future__ import annotations

import base64
import binascii
import copy
import hashlib
import json
import logging
import os
import sys
import threading
import time
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from functools import wraps
from inspect import signature

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from brindle.pro.keys import PINNED_KEYS

log = logging.getLogger(__name__)

AUDIENCE = "brindle-pro"
ALG = "EdDSA"
TYP = "brindle-entitlement+jwt"
TOKEN_USE = "entitlement"
DEFAULT_GRACE = 3600
MAX_GRACE = 14 * 86400        # hard cap on grace past the signed exp
LOGIN_AGAIN = "log in to brindle Pro again: run `brindle account login`"
NO_SUBSCRIPTION = "no active brindle Pro subscription"
PAID_STATUSES = frozenset({"active", "trialing", "past_due"})
LEEWAY = 60                   # clock skew tolerated on exp / iat
MAX_TOKEN_BYTES = 8192
REFRESH_WHEN_LEFT = 0.25      # refresh once less than this share of lifetime remains
MAX_AGE = 600                 # seconds: the sweep refetches an older entitlement (plan and policy changes)
_REQUIRED = ("iss", "aud", "sub", "org_id", "plan", "status", "features", "seats", "iat", "exp",
             "kid", "jti", "token_use")
LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})


class LicenseError(Exception):
    """No valid entitlement. The message never contains a token."""


class Expired(LicenseError):
    """An entitlement past its expiry and its offline grace."""


class LoginExpired(Expired):
    """A stored login's entitlement past its grace that this read didn't try to renew: the login is still
    there, and a renewal (or its refusal, which forgets the login) settles whether it still counts."""


class NotEntitled(LicenseError):
    """A valid entitlement that doesn't include the requested feature."""


@dataclass(frozen=True)
class Entitlement:
    sub: str
    org_id: str
    plan: str
    status: str
    features: frozenset[str]
    seats: int
    iat: int
    exp: int
    kid: str
    in_grace: bool = False
    grace_until: int | None = None
    role: str | None = None          # the caller's role in org_id (owner|admin|member)
    policy_version: int = 0          # the org policy version current when issued
    policy_role: str | None = None   # the caller's policy role in org_id, when one is set


# -- keys ----------------------------------------------------------------------------

_test_keys: dict[str, Ed25519PublicKey] = {}
_keys_lock = threading.Lock()


def jwk_thumbprint(x: str) -> str:
    """RFC 7638 thumbprint of an Ed25519 OKP key (the backend's kid)."""
    canonical = json.dumps({"crv": "Ed25519", "kty": "OKP", "x": x},
                           separators=(",", ":"), sort_keys=True)
    return base64.urlsafe_b64encode(hashlib.sha256(canonical.encode()).digest()).rstrip(b"=").decode()


def _trusted_key(kid: str) -> Ed25519PublicKey:
    raw = PINNED_KEYS.get(kid)
    if raw is not None:
        try:
            return Ed25519PublicKey.from_public_bytes(bytes.fromhex(raw))
        except ValueError as e:
            raise LicenseError("pinned key is malformed") from e
    if kid in _test_keys:
        return _test_keys[kid]
    raise LicenseError("entitlement signed by an unknown key")


@contextmanager
def _test_signing_key(kid: str, public_key: Ed25519PublicKey):
    """Test-only: trust ``public_key`` as ``kid`` for the duration. Refuses to
    run outside pytest and refuses to shadow a pinned kid. Not configurable
    from the environment, files or the network."""
    if "pytest" not in sys.modules:
        raise RuntimeError("test signing keys are only available under pytest")
    if kid in PINNED_KEYS:
        raise RuntimeError("a test key may not shadow a pinned kid")
    with _keys_lock:
        _test_keys[kid] = public_key
    try:
        yield
    finally:
        with _keys_lock:
            _test_keys.pop(kid, None)
        clear_cache()


# -- verification ----------------------------------------------------------------------


def _b64decode(part: str, what: str = "entitlement") -> bytes:
    if not part or any(c not in _B64URL for c in part) or len(part) % 4 == 1:
        raise LicenseError(f"malformed {what}")
    try:
        return base64.urlsafe_b64decode(part + "=" * (-len(part) % 4))
    except (binascii.Error, ValueError) as e:
        raise LicenseError(f"malformed {what}") from e


_B64URL = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_")


def _json_object(raw: bytes, what: str = "entitlement") -> dict:
    try:
        obj = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as e:
        raise LicenseError(f"malformed {what}") from e
    if not isinstance(obj, dict):
        raise LicenseError(f"malformed {what}")
    return obj


def _is_int(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def verify_signed(token: str, *, typ: str, token_use: str, what: str = "entitlement",
                  max_bytes: int = MAX_TOKEN_BYTES) -> dict:
    """The claims of ``token`` once its signature checks out against a pinned
    key and its header says ``typ``, its ``token_use`` claim says
    ``token_use``, its ``kid`` claim matches the header and its audience is
    brindle Pro. Nothing else is checked (no ``exp``, ``iat`` or issuer):
    callers do that for their own token kind. ``what`` names the token kind
    in errors. Raises :class:`LicenseError`."""
    if not isinstance(token, str) or len(token) > max_bytes:
        raise LicenseError(f"malformed {what}")
    parts = token.split(".")
    if len(parts) != 3:
        raise LicenseError(f"malformed {what}")
    header = _json_object(_b64decode(parts[0], what), what)
    if header.get("alg") != ALG:
        raise LicenseError(f"{what} uses an unsupported algorithm")
    if header.get("typ") != typ:
        raise LicenseError(f"token is not an {what}" if what[0] in "aeiou" else f"token is not a {what}")
    if "crit" in header:
        raise LicenseError(f"{what} has unsupported critical headers")
    kid = header.get("kid")
    if not isinstance(kid, str) or not kid:
        raise LicenseError(f"{what} names no key")
    key = _trusted_key(kid)
    sig = _b64decode(parts[2], what)
    try:
        key.verify(sig, f"{parts[0]}.{parts[1]}".encode("ascii"))
    except InvalidSignature as e:
        raise LicenseError(f"{what} signature is invalid") from e
    # Only now is the payload trusted enough to parse.
    claims = _json_object(_b64decode(parts[1], what), what)
    missing = [c for c in ("aud", "kid", "token_use") if c not in claims]
    if missing:
        raise LicenseError(f"{what} is missing claims: {', '.join(missing)}")
    if claims["kid"] != kid:
        raise LicenseError(f"{what} kid mismatch")
    if claims["token_use"] != token_use:
        raise LicenseError(f"token is not an {what}" if what[0] in "aeiou" else f"token is not a {what}")
    aud = claims.get("aud")
    if not (aud == AUDIENCE or (isinstance(aud, list) and AUDIENCE in aud)):
        raise LicenseError(f"{what} is for a different audience")
    return claims


# The issuer the backend signs entitlements with. It kept it when brindle moved to
# getbrindle.io (pawdelta-web backend/pro_api/config.py issuer(): BRINDLE_PUBLIC_BASE_URL,
# https://pawdelta.com in production, + /api/brindle/v1), so an entitlement fetched from
# the new address (auth.DEFAULT_BASE_URL) names the old one.
PRODUCTION_ISSUER = "https://pawdelta.com/api/brindle/v1"
_API_ISSUERS = {"https://getbrindle.io/api/v1": PRODUCTION_ISSUER}


def issuer_for(base: str) -> str:
    """The issuer an entitlement fetched from the API at ``base`` must carry:
    the base itself, except for the production backend's new address."""
    base = base.rstrip("/")
    return _API_ISSUERS.get(base, base)


def verify(token: str, *, issuer: str | None, now: float | None = None,
           grace: float = DEFAULT_GRACE) -> Entitlement:
    """Verify ``token`` offline and return its entitlement, or raise
    :class:`LicenseError`. ``issuer`` is the base URL it must come from
    (``None`` skips that check; see :func:`issuer_for`); ``grace=0``
    disables the offline grace."""
    now = time.time() if now is None else now
    claims = verify_signed(token, typ=TYP, token_use=TOKEN_USE)
    missing = [c for c in _REQUIRED if c not in claims]
    if missing:
        raise LicenseError(f"entitlement is missing claims: {', '.join(missing)}")
    kid = claims["kid"]
    if issuer is not None and claims["iss"] != issuer_for(issuer):
        raise LicenseError("entitlement is from a different issuer")
    feats = claims["features"]
    if not (all(isinstance(claims[c], str) and claims[c] for c in ("sub", "org_id", "plan", "status"))
            and isinstance(feats, list) and all(isinstance(f, str) for f in feats)
            and _is_int(claims["seats"]) and claims["seats"] >= 0
            and _is_int(claims["iat"]) and _is_int(claims["exp"])
            and claims["exp"] > claims["iat"]):
        raise LicenseError("entitlement claims are malformed")
    role, policy_version = claims.get("role"), claims.get("policy_version", 0)
    policy_role = claims.get("policy_role")
    if not ((role is None or (isinstance(role, str) and role)) and _is_int(policy_version)
            and policy_version >= 0
            and (policy_role is None or (isinstance(policy_role, str) and policy_role))):
        raise LicenseError("entitlement claims are malformed")
    iat, exp = claims["iat"], claims["exp"]
    if iat > now + LEEWAY:
        raise LicenseError("entitlement is not valid yet")
    in_grace, grace_until = False, None
    if now > exp + LEEWAY:
        grace = min(max(0.0, float(grace)), MAX_GRACE)
        grace_until = int(exp + grace)
        if now > grace_until:
            raise Expired("entitlement has expired")
        in_grace = True
    return Entitlement(
        sub=claims["sub"], org_id=claims["org_id"], plan=claims["plan"], status=claims["status"],
        features=frozenset(feats), seats=claims["seats"], iat=iat, exp=exp, kid=kid,
        in_grace=in_grace, grace_until=grace_until, role=role, policy_version=policy_version,
        policy_role=policy_role)


def paid(token: str | None) -> bool:
    """Whether ``token`` (expired or not) was signed for a paid, active plan."""
    try:
        c = verify_signed(token or "", typ=TYP, token_use=TOKEN_USE)
    except LicenseError:
        return False
    return c.get("plan") != "free" and c.get("status") in PAID_STATUSES


def needs_refresh(ent: Entitlement, now: float | None = None, max_age: float | None = None) -> bool:
    now = time.time() if now is None else now
    return (ent.in_grace or (ent.exp - now) < REFRESH_WHEN_LEFT * (ent.exp - ent.iat)
            or (max_age is not None and now - ent.iat > max_age))


# -- the offline license --------------------------------------------------------------------

LICENSE_FILE = "license.jwt"
MAX_LICENSE_FILE = 64 * 1024


def license_path(create: bool = True):
    from brindle.pro._files import private_dir

    d = private_dir(create)
    return None if d is None else d / LICENSE_FILE


def parse_license_file(data: bytes | str) -> str:
    """The entitlement token in a license file: the token itself, or a JSON
    object holding it under ``entitlement``, ``license`` or ``token``."""
    if isinstance(data, bytes):
        try:
            data = data.decode("utf-8")
        except UnicodeDecodeError as e:
            raise LicenseError("the license file is not text") from e
    text = data.strip()
    if text.startswith("{"):
        try:
            obj = json.loads(text)
        except ValueError as e:
            raise LicenseError("the license file is not valid JSON") from e
        tok = next((obj.get(k) for k in ("entitlement", "license", "token")
                    if isinstance(obj, dict) and isinstance(obj.get(k), str)), None)
        if not tok:
            raise LicenseError("the license file holds no entitlement")
        text = tok.strip()
    if not text or any(c.isspace() for c in text):
        raise LicenseError("malformed entitlement")
    return text


def install(data: bytes | str, *, now: float | None = None) -> Entitlement:
    """Verify the offline license in ``data`` (a license file's contents)
    against the pinned keys, store it, and return its entitlement. Raises
    :class:`LicenseError` and stores nothing if it isn't valid right now."""
    from brindle.pro._files import write_private

    token = parse_license_file(data)
    ent = verify(token, issuer=None, now=now, grace=0)
    write_private(license_path(), token.encode("ascii"))
    clear_cache()
    return ent


def uninstall() -> bool:
    """Remove the offline license; True if there was one."""
    try:
        os.unlink(license_path())
    except FileNotFoundError:
        return False
    clear_cache()
    return True


def installed(*, now: float | None = None, grace: float = DEFAULT_GRACE) -> Entitlement | None:
    """The installed offline license's entitlement, None when none is
    installed. Raises :class:`LicenseError` for one that is unreadable,
    malformed, forged or expired past its grace."""
    from brindle.pro._files import read_private
    from brindle.pro.credentials import CredentialError

    try:
        path = license_path(create=False)
        raw = read_private(path, MAX_LICENSE_FILE) if path is not None else None
    except CredentialError as e:
        raise LicenseError(str(e)) from e
    if raw is None:
        return None
    return verify(parse_license_file(raw), issuer=None, now=now, grace=grace)


# -- the current entitlement ---------------------------------------------------------------

_cache: tuple[float, Entitlement] | None = None
CACHE_SECONDS = 300


_clear_hooks: list = []   # callables run by clear_cache: caches that depend on the entitlement


DISK_CACHE_FILE = "entitlement-cache.json"
DISK_CACHE_SECONDS = 120   # how long another process may reuse a keystore read
DISK_CACHE_GEN = "entitlement-cache.gen"   # bumped by every clear_cache, under the lock


def _disk_cache_path(create: bool = True):
    from brindle.pro._files import private_dir

    d = private_dir(create)
    return None if d is None else d / DISK_CACHE_FILE


@contextmanager
def _disk_cache_lock():
    """The cross-process lock that orders cache writes against
    invalidations; yields the private directory."""
    from brindle import filelock, private_file
    from brindle.pro._files import private_dir

    d = private_dir()
    fd = private_file.open_no_link(d / f"{DISK_CACHE_FILE}.lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        filelock.acquire(fd)
        yield d
    finally:
        os.close(fd)   # releases the lock


def _disk_cache_generation(d=None) -> int | None:
    """How many times the cache has been invalidated, or None if unreadable
    (then no write is accepted)."""
    from brindle.pro._files import private_dir, read_private

    try:
        d = d or private_dir(create=False)
        raw = read_private(d / DISK_CACHE_GEN, 32) if d is not None else None
        return int(raw) if raw else 0
    except Exception:  # noqa: BLE001
        return None


_disk_cache_distrusted: int | None = None   # a generation this process's clear_cache couldn't move past
DISTRUST_ALL = -1   # ... when even the generation couldn't be read then: nothing on disk, until a clear succeeds


def _disk_cache_read(now: float, max_age: float | None, gen: int | None) -> Entitlement | str | None:
    """What an earlier process stored at generation ``gen``, still within its
    bounded time: the entitlement (re-verified, never trusted from the file),
    the message of the LicenseError it hit (a str), or None for no usable
    cache. Nothing is read at a generation this process failed to invalidate."""
    from brindle.pro._files import read_private

    if gen is None or _disk_cache_distrusted in (gen, DISTRUST_ALL):
        return None
    try:
        path = _disk_cache_path(create=False)
        raw = read_private(path, MAX_LICENSE_FILE) if path is not None else None
        data = json.loads(raw) if raw else None
        if not isinstance(data, dict) or not isinstance(data.get("until"), (int, float)) \
                or data["until"] <= now or data["until"] - DISK_CACHE_SECONDS > now \
                or data.get("gen") != gen:   # written before an invalidation it outlived
            return None
        if isinstance(data.get("error"), str):
            return data["error"]
        ent = verify(data["token"], issuer=data.get("issuer"), now=now)
        if max_age is not None and now - ent.iat > max_age:
            return None
        return ent if not needs_refresh(ent, now) else None
    except Exception:  # noqa: BLE001 - a cache is never worth failing over
        return None


def _disk_cache_write(now: float, gen: int | None, *, token: str | None = None,
                      issuer: str | None = None, error: str | None = None) -> None:
    """Atomically store the result for DISK_CACHE_SECONDS: 0600, via a unique
    temp file in the same directory. Dropped when the cache was invalidated
    since ``gen`` was read (before the credentials were): a logout or account
    switch meanwhile must not be undone by old credentials."""
    from brindle import private_file
    from brindle.config import brindle_home

    try:
        if not brindle_home().is_dir():
            return   # no home yet: a lookup that caches a result mustn't create it
        with _disk_cache_lock() as d:
            if gen is None or _disk_cache_generation(d) != gen:
                return   # invalidated while this process read the credentials
            body = {"until": now + DISK_CACHE_SECONDS, "gen": gen}
            body.update({"error": error} if error is not None else {"token": token, "issuer": issuer})
            fd, tmp = private_file.create_temp(d, f".{DISK_CACHE_FILE}.")
            try:
                with os.fdopen(fd, "w") as fh:
                    json.dump(body, fh)
                private_file.replace(tmp, d / DISK_CACHE_FILE)
            except BaseException:
                try:
                    os.unlink(tmp)
                except FileNotFoundError:
                    pass
                raise
    except Exception:  # noqa: BLE001
        log.debug("couldn't write the entitlement cache", exc_info=True)


_request_reads: ContextVar[dict | None] = ContextVar("license_request_reads", default=None)


@contextmanager
def reading(*, join: bool = False):
    """Reuse completed licensing evaluations for one routing request.

    Credential reads inside an evaluation remain fresh, especially under
    the refresh lock. The next request starts with an empty view. With
    ``join``, a view already open is kept.
    """
    if join and _request_reads.get() is not None:
        yield
        return
    token = _request_reads.set({})
    try:
        yield
    finally:
        _request_reads.reset(token)


def request_cached(fn):
    sig = signature(fn)

    @wraps(fn)
    def wrapped(*args, **kwargs):
        memo = _request_reads.get()
        if memo is None:
            return fn(*args, **kwargs)
        bound = sig.bind(*args, **kwargs)
        bound.apply_defaults()
        key = (fn, tuple(bound.arguments.items()))
        if key not in memo:
            try:
                memo[key] = fn(*args, **kwargs)
            except LicenseError as e:
                # A copy, with no traceback, is kept and raised anew each time: the error itself
                # holds the frames it passed through, and those every caller's locals (the routing
                # read's thread pool and its locks, a kernel handle each on Windows). Kept in the
                # memo, which those frames hold, they would last until the cyclic collector ran,
                # and every raise of the one error would add its frames to them.
                memo[key] = copy.copy(e)
                raise
        result = memo[key]
        if isinstance(result, LicenseError):
            raise copy.copy(result)
        return result

    return wrapped


def clear_cache() -> None:
    """Forget the cached entitlement, here and on disk, and bump the
    generation so a read already in flight can't store what it saw (and
    what was stored before can't be read). Where that can't be done (on
    Windows, replacing or removing a file anyone else has open is refused),
    this process reads nothing from the disk cache until the generation moves on."""
    global _cache, _disk_cache_distrusted
    from brindle.pro import credentials

    credentials.forget_request_records()
    _cache = None
    from brindle.config import brindle_home
    from brindle.pro._files import write_private

    try:
        if brindle_home().is_dir():   # no home, so nothing on disk to invalidate
            with _disk_cache_lock() as d:
                try:
                    write_private(d / DISK_CACHE_GEN, str((_disk_cache_generation(d) or 0) + 1).encode())
                finally:    # a generation that can't be bumped: the file still goes, for every process
                    (d / DISK_CACHE_FILE).unlink(missing_ok=True)
        _disk_cache_distrusted = None
    except Exception:  # noqa: BLE001 - no usable private directory: nothing is cached there
        log.debug("couldn't invalidate the entitlement cache", exc_info=True)
        gen = _disk_cache_generation()
        _disk_cache_distrusted = DISTRUST_ALL if gen is None else gen
    memo = _request_reads.get()
    if memo is not None:
        memo.clear()
    for hook in _clear_hooks:
        hook()


def hold(ent: Entitlement, now: float, refresh_token: str) -> None:
    """Answer with ``ent``, just fetched for the sign-in ``refresh_token`` belongs to, though the
    store refused it: in this process, until the cache runs out or is cleared, as any entitlement
    read. Only if that is the default store's sign-in, which the cache answers for: the caller may
    have used another store. Call with the refresh lock held."""
    global _cache
    from brindle.pro import credentials

    try:
        if (credentials.default_store().load() or {}).get("refresh_token") != refresh_token:
            return
    except Exception:  # noqa: BLE001 - unreadable: whose sign-in it holds can't be told
        return
    _cache = (min(now + CACHE_SECONDS, ent.grace_until or ent.exp), ent)


def cached_entitlement() -> Entitlement | None:
    """The entitlement already verified by this process, without loading credentials."""
    hit = _cache
    return hit[1] if hit and hit[0] > time.time() else None


@request_cached
def current(*, refresh: bool = True, now: float | None = None, store=None, client=None,
            max_age: float | None = None, _first_read: bool = True) -> Entitlement:
    """The entitlement from the stored credentials, fetching a new one (and
    rotating the refresh token if needed) when it is expired or near expiry
    (``refresh``), or was issued more than ``max_age`` seconds ago. Offline,
    a stored entitlement is used within its grace. Raises
    :class:`LicenseError` when there is none.

    What was read while the cache was invalidated (a logout, login or account
    switch meanwhile) is never cached or returned: the credentials are read
    once more, and a second such change fails closed."""
    global _cache
    now = time.time() if now is None else now
    default = store is None and client is None
    if default and _cache and _cache[0] > now and (max_age is None or now - _cache[1].iat <= max_age):
        return _cache[1]
    from brindle import airgap
    from brindle.pro import auth, credentials

    offline = airgap.enabled()
    if offline:
        refresh = False                 # air-gap mode: nothing is ever fetched
        ent = installed(now=now)
        if ent is not None:
            if default:
                _cache = (min(now + CACHE_SECONDS, ent.grace_until or ent.exp), ent)
            return ent
    gen = _disk_cache_generation() if default else None   # before the cache and credentials: see _disk_cache_write
    if default:
        hit = _disk_cache_read(now, max_age, gen)
        if hit is not None and _disk_cache_generation() != gen:
            return _read_again(refresh, now, max_age, _first_read)
        if isinstance(hit, str):
            raise LicenseError(hit)
        if hit is not None:
            _cache = (min(now + CACHE_SECONDS, hit.grace_until or hit.exp), hit)
            return hit
    try:
        store = store or credentials.default_store()
        # The global cache's generation check must be able to read again from disk.
        creds = store.load() if default or refresh else credentials.request_load(store)
    except credentials.CredentialError as e:
        raise LicenseError(str(e)) from e
    if not creds or not (creds.get("entitlement") or creds.get("refresh_token")):
        if offline:
            raise LicenseError("air-gap mode: no offline license installed "
                               "(run `brindle account license install <file>`)")
        ent = installed(now=now)
        if ent is not None:
            if default:
                if _disk_cache_generation() != gen:
                    return _read_again(refresh, now, max_age, _first_read)
                _cache = (min(now + CACHE_SECONDS, ent.grace_until or ent.exp), ent)
            return ent
        msg = "not logged in to brindle Pro (run `brindle account login`)"
        if default:
            _disk_cache_write(now, gen, error=msg)
        raise LicenseError(msg)
    try:
        issuer = client.base if client is not None else auth.base_url(creds.get("base_url"))
    except auth.AuthError as e:
        raise LicenseError("stored brindle Pro URL is not allowed") from e
    ent = None
    try:
        ent = verify(creds.get("entitlement") or "", issuer=issuer, now=now)
    except LicenseError as e:
        if not refresh:
            if isinstance(e, Expired):
                raise LoginExpired(str(e)) from e
            raise
    if default and ent is not None and not offline and not needs_refresh(ent, now, max_age):
        _disk_cache_write(now, gen, token=creds["entitlement"], issuer=issuer)
    if refresh and (ent is None or needs_refresh(ent, now, max_age)) and creds.get("refresh_token"):
        try:
            ent = auth.refresh(client or auth.Client(issuer), store, creds, now=now)
        except auth.AuthError as e:
            if e.revoked:
                raise LicenseError(_lapsed(creds)) from e
            log.info("entitlement refresh failed (%s); using the stored entitlement", e.code)
    if ent is None:
        try:
            ent = verify(creds.get("entitlement") or "", issuer=issuer, now=now)
        except Expired as e:
            if refresh and creds.get("refresh_token"):
                raise LicenseError(_lapsed(creds)) from e   # couldn't renew it
            raise
    if default:
        if _disk_cache_generation() != gen:   # also after this call's own renewal (it clears the cache)
            return _read_again(refresh, now, max_age, _first_read)
        _cache = (min(now + CACHE_SECONDS, ent.grace_until or ent.exp), ent)
    return ent


def _read_again(refresh: bool, now: float, max_age: float | None, first: bool) -> Entitlement:
    """:func:`current` once more, for a read the cache's invalidation made stale."""
    if not first:
        raise LicenseError("the brindle Pro login changed while it was being read; run the command again")
    return current(refresh=refresh, now=now, max_age=max_age, _first_read=False)


def _lapsed(creds: dict) -> str:
    """Why there's no entitlement after a failed renewal: a paid subscriber is
    asked to log in; anyone else is just told there's no subscription."""
    return LOGIN_AGAIN if paid(creds.get("entitlement")) else NO_SUBSCRIPTION


ENDED_NOTICE = ("Your brindle Pro subscription has ended. brindle keeps working on the free plan; "
                "`brindle account upgrade` resubscribes.")


def ended_notice(store=None) -> str | None:
    """The notice that a paid subscription ended, while a renewal that saw it
    end hasn't been announced yet (see :func:`ended_notice_told`)."""
    from brindle.pro import credentials

    try:
        creds = (store or credentials.default_store()).load() or {}
    except Exception:  # noqa: BLE001 - a notice is never worth failing over
        return None
    return ENDED_NOTICE if creds.get("subscription_ended") else None


def ended_notice_told(store=None) -> None:
    """Never announce this ending again."""
    from brindle.pro import auth, credentials

    store = store or credentials.default_store()
    with auth.refresh_lock():
        creds = store.load() or {}
        if creds.pop("subscription_ended", None) is not None:
            store.save(creds)


def features() -> frozenset[str]:
    """The entitled features, or an empty set when there is no valid
    entitlement for any reason (fail closed)."""
    try:
        return current().features
    except Exception:  # noqa: BLE001 - fail closed on anything
        return frozenset()


def has(feature: str) -> bool:
    return feature in features()


def require(feature: str, *, store=None, client=None) -> Entitlement:
    """The entitlement if it includes ``feature``; raises otherwise.
    ``store`` and ``client`` are as for :func:`current`."""
    try:
        ent = current(store=store, client=client)
    except LicenseError:
        raise
    except Exception as e:  # noqa: BLE001 - fail closed on anything
        raise LicenseError("could not check the brindle Pro entitlement") from e
    if feature not in ent.features:
        raise NotEntitled(f"your brindle Pro plan ({ent.plan}) does not include {feature!r}")
    return ent
