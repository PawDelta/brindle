"""Account-scoped Library reads and their short-lived caches."""
from __future__ import annotations

import logging
import threading
import time
from contextvars import ContextVar
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Callable
from weakref import WeakValueDictionary

from brindle.service.errors import ServiceError

if TYPE_CHECKING:
    from starlette.requests import Request

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class _ListingIdentity:
    """The session shared by all scope workers, and the owner allowed to receive their answers."""

    client: Any
    store: Any
    sub: str
    org: str
    signin: str | None

    @classmethod
    def capture(cls, repo: str | None) -> _ListingIdentity:
        from brindle import keystore
        from brindle.daemon.routes_actions import _docs_entitlement, upstream_error
        from brindle.pro import analysis_docs, auth, credentials

        store = credentials.request_store() or credentials.default_store()
        try:
            pinned = auth.warm_pin(store)
            # Cold keychain backends may briefly cache a read made before another process signed in.
            signin = auth.signin_generation() if pinned is None else None
            if pinned is not None:
                store, _ = pinned
            ent = _docs_entitlement(repo, store)
            client, store = analysis_docs._session(store=store)
        except (auth.AuthError, keystore.CredentialError, OSError) as e:
            raise upstream_error(e) from e
        return cls(client, store, ent.sub, ent.org_id, signin)

    @property
    def key(self) -> tuple[str, str, str]:
        return (self.client.base, self.sub, self.org)

    def owns(self, record: dict) -> bool:
        from brindle.pro import analysis_docs, auth, license

        try:
            if auth.base_url(record.get("base_url")) != self.client.base:
                return False
            ent = license.verify(record.get("entitlement") or "", issuer=self.client.base)
        except (auth.AuthError, license.LicenseError):
            return False
        return ((ent.sub, ent.org_id) == (self.sub, self.org)
                and analysis_docs.FEATURE in ent.features and not ent.in_grace)

    def check(self) -> None:
        from brindle import keystore
        from brindle.daemon.routes_actions import upstream_error
        from brindle.pro import auth

        try:
            # Bypass request_load's memo. A warm store checks its pinned generation here.
            if self.owns(self.store.load() or {}) and (self.signin is None or auth.signin_generation() == self.signin):
                return
        except (keystore.CredentialError, OSError) as e:
            raise upstream_error(e) from e
        raise ServiceError("account_changed", "The Library sign-in changed during this read.", 503)


_identity: ContextVar[_ListingIdentity | ServiceError | None] = ContextVar("library_listing_identity", default=None)


def _listing_identity() -> _ListingIdentity | None:
    identity = _identity.get()
    if isinstance(identity, ServiceError):
        # A local-only listing must not start reading a newly signed-in person's server Library.
        raise identity
    return identity


def expected_identity(repo: str | None, expected: tuple[str, str]) -> _ListingIdentity:
    identity = _listing_identity() or _ListingIdentity.capture(repo)
    if (identity.org, identity.sub) != expected:
        raise ServiceError("identity_changed", "Your active account changed; reload these settings.", 409)
    identity.check()
    return identity


def docs_api(method: str, path: str, body: dict | None = None, *, repo: str | None = None,
             query: dict[str, str] | None = None, scope: str | None = None,
             expected: tuple[str, str] | None = None) -> dict:
    """One call to the library: ``scope`` is ``user`` or ``team:<id>`` /
    ``org:<id>``. Entitlement is checked before sending anything. Library
    refusals are translated by :func:`upstream_error`."""
    from urllib.parse import urlencode

    from brindle import keystore
    from brindle.daemon.routes_actions import _docs_entitlement, doc_scope, upstream_error
    from brindle.pro import analysis_docs, auth

    identity = expected_identity(repo, expected) if expected is not None else _listing_identity()
    ent = identity or _docs_entitlement(repo)
    query = dict(query or {})
    if scope:
        query.update(zip(("scope_kind", "scope_id"), doc_scope(scope, ent.sub)))
    try:
        pin = dict(client=identity.client, store=identity.store, expect=identity.owns) if identity else {}
        return analysis_docs.api(method, path + (f"?{urlencode(query)}" if query else ""), body, **pin)
    except (RuntimeError, auth.AuthError, keystore.KeychainReadBlocked) as e:
        raise upstream_error(e) from e


# The person's scopes, read once for SCOPES_KEPT_SECONDS (F-library-rules-6): every Library listing
# (the designs, the folders, a scope picker) asks for them first, and each ask is one of the person's
# 120 Library reads a minute, shared by all their devices. Who reads which team changes rarely.
SCOPES_KEPT_SECONDS = 30.0
_scopes_kept: dict[tuple[str, str, str], tuple[float, list[dict]]] = {}
_scopes_asking: dict[tuple[str, str, str], threading.Lock] = {}
_scopes_lock = threading.Lock()


def forget_docs_scopes() -> None:
    """Read the person's scopes from the server again next time."""
    with _scopes_lock:
        # Expire the answers but retain membership for comparison on refresh.
        for key, (_, scopes) in _scopes_kept.items():
            _scopes_kept[key] = (float("-inf"), scopes)


def docs_scopes(repo: str | None = None) -> list[dict]:
    """Every scope the person reads, as the server lists them
    (``{kind, id, name, can_share}``; their teams too, docs or not). Kept
    for SCOPES_KEPT_SECONDS per account and org; reads asked together are
    one server call."""
    from brindle.daemon.routes_actions import DOC_SCOPES, docs_api, refused_for_now, scope_spec

    identity = _listing_identity() or _ListingIdentity.capture(repo)
    key = identity.key
    with _scopes_lock:
        asking = _scopes_asking.setdefault(key, threading.Lock())
    with asking:
        with _scopes_lock:
            kept = _scopes_kept.get(key)
        if kept is None or time.monotonic() - kept[0] >= SCOPES_KEPT_SECONDS:
            token = _identity.set(identity)
            try:
                scopes = docs_api("GET", "/analysis-docs/scopes", repo=repo).get("scopes")
            except ServiceError as e:
                if not refused_for_now(e):
                    denied_scope("", e)
                raise
            finally:
                _identity.reset(token)
            previous = kept
            kept = (time.monotonic(), [s for s in scopes or [] if isinstance(s, dict)
                                       and s.get("kind") in DOC_SCOPES.values() and isinstance(s.get("id"), str)])
            identity.check()
            if previous:
                lost = {scope_spec(s) for s in previous[1]} - {scope_spec(s) for s in kept[1]}
                if lost:
                    _invalidate(identity, lost, ServiceError("forbidden", "Library access changed.", 403))
            with _scopes_lock:
                _scopes_kept[key] = kept
        else:
            identity.check()
    return [dict(s) for s in kept[1]]


# The last answer of each Library listing, per account and org (F-library-rules-6): a listing the server
# can't answer for now (rate limited, down) answers with it, rather than with fewer docs, so a shared
# plan never looks unshared (a Draft from this Mac) for the minute a person's reads are refused.
LISTINGS_KEPT = 64
_listings: dict[tuple, Any] = {}
_listings_lock = threading.Lock()


@dataclass
class _ListingReads:
    """Shared by overlapping reads of one listing until a denial starts a new generation."""

    denied: ServiceError | None = None
    started: int = 0
    latest_success: int = 0


# Only active readers need to remember a generation, even for uncached queries.
_pending: WeakValueDictionary[tuple, _ListingReads] = WeakValueDictionary()


class _ListingRead:
    def __init__(self, key: tuple):
        self.key = key
        self.scope_denials: list[ServiceError] = []
        self.start()

    def start(self) -> None:
        self.reads = _pending.setdefault(self.key, _ListingReads())
        self.reads.started += 1
        self.sequence = self.reads.started


_current: ContextVar[_ListingRead | None] = ContextVar("library_read", default=None)


def _listing_scope(key: tuple) -> str:
    # After (base, sub, org), topics key by ("topics", scope), docs by (scope, filters, ...).
    return key[4] if key[3] == "topics" and isinstance(key[4], str) else key[3]


def _server_scope(spec: str) -> tuple[str, str]:
    from brindle.daemon.routes_actions import DOC_SCOPES

    kind, _, identifier = spec.partition(":")
    return DOC_SCOPES.get(kind, kind), "" if kind == "user" else identifier


def _invalidate(identity: _ListingIdentity, scopes: set[str], error: ServiceError) -> None:
    """Drop matching docs and topics, including every aggregate and query variant."""
    denied = {_server_scope(spec) for spec in scopes}
    with _listings_lock:
        current = _current.get()
        for key in set(_listings).union(_pending):
            if key[:3] != identity.key:
                continue
            scope = _listing_scope(key)
            if scope and "" not in scopes and _server_scope(scope) not in denied:
                continue
            _listings.pop(key, None)
            if pending := _pending.pop(key, None):
                pending.denied = error
                # The aggregate discovering the loss reads only the remaining scopes.
                if not scope and "" not in scopes and current and current.reads is pending:
                    current.start()


def denied_scope(scope: str, error: ServiceError) -> None:
    if identity := _listing_identity():
        if current := _current.get():
            current.scope_denials.append(error)
        _invalidate(identity, {scope}, error)


def forget_listings() -> None:
    with _listings_lock:
        _listings.clear()
        _pending.clear()


def expected_account(params: Any) -> tuple[str, str] | None:
    """The ``?expected_org=&expected_sub=`` a listing is asked for (both or neither), None without them."""
    org, sub = params.get("expected_org"), params.get("expected_sub")
    if org is None and sub is None:
        return None
    if not org or not sub:
        raise ServiceError("invalid", "expected_org and expected_sub go together", 400)
    return org, sub


def _kept_listing(request: Request, key: tuple, read: Callable[[], Any], *,
                  expected: tuple[str, str] | None = None) -> Any:
    """``read()``, kept under ``key``; when the server can't answer it for now, the last answer kept.
    ``expected`` is the (org, sub) it may answer for: any other account, or none that can be verified,
    is refused before ``read`` and before the last answer."""
    import copy

    from brindle.daemon.routes_actions import refused_for_now
    from brindle.daemon.routes_read import _RefusedForNow, _repo

    try:
        identity = _ListingIdentity.capture(_repo(request))
        if expected is not None and (identity.org, identity.sub) != expected:
            raise ServiceError("account_changed", "The Library is signed in as another account now", 409)
        key = (*identity.key, *key)
        with _listings_lock:
            active = _ListingRead(key)
        token = _identity.set(identity)
    except ServiceError as e:
        if expected is not None:
            raise
        # Not entitled or not signed in, or the lookup failed for now: no account to keep a last list
        # under or answer with, so the read below is the whole answer, its refusals translated as ever
        # (and this Mac's plans stand in for it, in analysis_docs).
        identity = None
        token = _identity.set(e)
    current_token = _current.set(active if identity else None)
    try:
        got = read()
    except (ServiceError, _RefusedForNow) as e:
        error = e.error if isinstance(e, _RefusedForNow) else e
        if not identity:
            raise error  # noqa: B904 - the refusal itself, as the server gave it
        if not refused_for_now(error):
            # The denial belongs to the captured account even if its sign-in has since changed.
            # A per-scope denial was already handled during fan-out. Don't evict unrelated scopes.
            if error not in active.scope_denials:
                _invalidate(identity, {_listing_scope(key)}, error)
            identity.check()
            raise error  # noqa: B904
        identity.check()
        with _listings_lock:
            kept = _listings.get(key)
        if kept is None:
            raise error  # noqa: B904
        log.info("library listing refused for now (%s): answered with the last one", error.code)
        return copy.deepcopy(kept)
    finally:
        _current.reset(current_token)
        _identity.reset(token)
    if identity:
        identity.check()
        with _listings_lock:
            reads, sequence = active.reads, active.sequence
            if reads.denied:
                error = reads.denied
                raise ServiceError(error.code, error.message, error.http_status, **error.extra)
            if _pending.get(key) is not reads:
                return got  # Explicitly forgotten while in flight. Leave the cache empty.
            if sequence < reads.latest_success:
                return got  # A newer request already supplied the fallback.
            _listings.pop(key, None)
            _listings[key] = copy.deepcopy(got)
            reads.latest_success = sequence
            while len(_listings) > LISTINGS_KEPT:
                _listings.pop(next(iter(_listings)))
    return got
