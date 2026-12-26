"""Account-scoped Library reads and their short-lived caches."""
from __future__ import annotations

import logging
import threading
import time
from contextvars import ContextVar
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Callable
from weakref import WeakSet, WeakValueDictionary

from brindle.service.errors import ServiceError

if TYPE_CHECKING:
    from starlette.requests import Request

log = logging.getLogger(__name__)


def _account_changed() -> ServiceError:
    return ServiceError("account_changed", "The Library sign-in changed during this read.", 503)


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

        try:
            # In a request, its own pin: the warm sign-in it holds, checked against the sign-in generation
            # read before and after pinning, so a switch overlapping the pin is refused, never pinned.
            store = credentials.request_store(pin=True)
            if store is not None:
                signin = credentials.request_signin_generation()
            else:
                store = credentials.default_store()
                pinned = auth.warm_pin(store)
                # Cold keychain backends may briefly cache a read made before another process signed in.
                signin = auth.signin_generation() if pinned is None else None
                if pinned is not None:
                    store, _ = pinned
            try:
                ent = _docs_entitlement(repo, store)
            except ServiceError as e:
                # The pinned store's own word that the sign-in was replaced, translated on the way: still a
                # replacement, never a sign-out.
                if isinstance(e.__cause__, auth.AuthError) and e.__cause__.code == "record_changed":
                    raise e.__cause__ from None
                raise
            client, store = analysis_docs._session(store=store)
        except auth.AuthError as e:
            if e.code == "record_changed":
                raise _account_changed() from e
            raise upstream_error(e) from e
        except (keystore.CredentialError, OSError) as e:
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
        from brindle.daemon.routes_actions import _LIBRARY_ERRORS, upstream_error
        from brindle.pro import auth, warm_token

        try:
            # Bypass request_load's memo. A warm store checks its pinned generation here.
            record = self.store.load()
            if record is None:
                # Nothing stored: this sign-in itself ended (revoked, signed out), not one replacing it.
                raise ServiceError("signed_out", _LIBRARY_ERRORS["signed_out"][1], 402)
            if self.owns(record or {}) and (self.signin is None or auth.signin_generation() == self.signin):
                return
        except warm_token.SignInChanged:
            pass        # the warm store's own word that the sign-in was replaced: refused as below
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
# (time read, scopes, the sign-in generation they were read under)
_scopes_kept: dict[tuple[str, str, str], tuple[float, list[dict], str | None]] = {}
_scopes_asking: dict[tuple[str, str, str], threading.Lock] = {}
_scopes_lock = threading.Lock()


def forget_docs_scopes() -> None:
    """Read the person's scopes from the server again next time."""
    with _scopes_lock:
        # Expire the answers but retain membership for comparison on refresh.
        for key, (_, scopes, signin) in _scopes_kept.items():
            _scopes_kept[key] = (float("-inf"), scopes, signin)


def docs_scopes(repo: str | None = None) -> list[dict]:
    """Every scope the person reads, as the server lists them
    (``{kind, id, name, can_share}``; their teams too, docs or not). Kept
    for SCOPES_KEPT_SECONDS per account and org; reads asked together are
    one server call."""
    from brindle.daemon.routes_actions import DOC_SCOPES, docs_api, refused_for_now, scope_spec
    from brindle.pro import auth

    identity = _listing_identity() or _ListingIdentity.capture(repo)
    key = identity.key
    with _scopes_lock:
        asking = _scopes_asking.setdefault(key, threading.Lock())
    with asking:
        # A sign-in made since (by another process too, which runs none of the daemon's hooks) may have
        # another membership even for the same account and org: what was kept under the old one is stale.
        signin = auth.signin_generation_or_none()
        with _scopes_lock:
            kept = _scopes_kept.get(key)
        if kept is None or kept[2] != signin or time.monotonic() - kept[0] >= SCOPES_KEPT_SECONDS:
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
                                       and s.get("kind") in DOC_SCOPES.values() and isinstance(s.get("id"), str)],
                    signin)
            identity.check()
            if previous:
                lost = {scope_spec(s) for s in previous[1]} - {scope_spec(s) for s in kept[1]}
                if lost:
                    _left(identity.key[1:], lost)
            with _scopes_lock:
                # Kept only under the sign-in it was read for: one that changed during the read keeps nothing.
                if signin is not None and signin == auth.signin_generation_or_none():
                    _scopes_kept[key] = kept
        else:
            identity.check()
    return [dict(s) for s in kept[1]]


# The last answer of each Library listing, per account and org (F-library-rules-6): a listing the server
# can't answer for now (rate limited, down) answers with it, rather than with fewer docs, so a shared
# plan never looks unshared (a Draft from this Mac) for the minute a person's reads are refused.
LISTINGS_KEPT = 64
# A list is answered from what was kept for this long at most: access lost while the server can't say so
# (an outage) has no refusal to clear it.
LISTINGS_KEPT_SECONDS = 180
# key: (time kept, the answer, sign-in generation, the teams a combined answer covers)
_listings: dict[tuple, tuple[float, Any, str, frozenset[str]]] = {}
_listings_lock = threading.Lock()
# Scopes refused since they last answered, as (sub, org, scope kind, scope id). Some scopes always refuse
# (a team without the feature): such a refusal, met again, says nothing new and clears nothing.
READ_REFUSALS_KEPT = 256
_read_refusals: set[tuple[str, str, str, str]] = set()


def readable_design_ids(sub: str, signin: str) -> set[str]:
    """Designs in this sign-in's fresh Library listings, with the reader's grants."""
    now = time.monotonic()
    result = set()
    with _listings_lock:
        for key, (at, listing, generation, _) in _listings.items():
            if key[1] != sub or generation != signin or now - at >= LISTINGS_KEPT_SECONDS:
                continue
            docs = listing.get("docs") if isinstance(listing, dict) else listing
            if isinstance(docs, list):
                result.update(doc["doc_id"] for doc in docs if isinstance(doc, dict)
                              and isinstance(doc.get("doc_id"), str)
                              and ("can_edit" in doc or "can_comment" in doc))
    return result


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
        # The teams a combined read covers, and the scopes the person left while it was in flight.
        self.teams: set[str] = set()
        self.left: set[str] = set()
        self.start()
        _active.add(self)

    def start(self) -> None:
        self.reads = _pending.setdefault(self.key, _ListingReads())
        self.reads.started += 1
        self.sequence = self.reads.started


_active: WeakSet[_ListingRead] = WeakSet()
_current: ContextVar[_ListingRead | None] = ContextVar("library_read", default=None)


def covering(specs: list[str]) -> None:
    """The listing being read, if any, asks each of ``specs``: a team left out of the server's scopes later
    is one it covers, though that team has no list of its own."""
    if current := _current.get():
        with _listings_lock:
            current.teams.update(spec for spec in specs if _server_scope(spec)[0] == "group")


def _listing_scope(key: tuple) -> str:
    # After (base, sub, org), every listing keys by (scope, ...); "" combines them all.
    return key[3]


def _server_scope(spec: str) -> tuple[str, str]:
    from brindle.daemon.routes_actions import DOC_SCOPES

    kind, _, identifier = spec.partition(":")
    return DOC_SCOPES.get(kind, kind), "" if kind == "user" else identifier


def _invalidate(account: tuple[str, str], scopes: set[str], error: ServiceError, *, left: bool = False) -> None:
    """Drop matching docs and topics of ``account`` (sub, org), including every aggregate and query variant.
    ``left``: the person left these scopes, so a combined read in flight leaves their answers out instead
    of being refused."""
    denied = {_server_scope(spec) for spec in scopes}
    with _listings_lock:
        current = _current.get()
        for key in set(_listings).union(_pending):
            if key[1:3] != account:
                continue
            scope = _listing_scope(key)
            if scope and "" not in scopes and _server_scope(scope) not in denied:
                continue
            _listings.pop(key, None)
            if left and not scope:
                continue        # a combined read in flight drops the left scopes' answers itself
            if pending := _pending.pop(key, None):
                pending.denied = error
                # The aggregate discovering the loss reads only the remaining scopes.
                if not scope and "" not in scopes and current and current.reads is pending:
                    current.start()
        if left:
            # Every combined read in flight, not only those still pending: one forgotten meanwhile (a 401,
            # a refusal naming no scope) still answers its caller. The aggregate discovering the loss reads
            # only the remaining scopes.
            for read in _active:
                if read is not current and read.key[1:3] == account and not _listing_scope(read.key):
                    read.left |= scopes


def _left(account: tuple[str, str], scopes: set[str]) -> None:
    """The person no longer reads ``scopes`` (as :func:`routes_actions.scope_spec` names them)."""
    _invalidate(account, scopes, ServiceError("forbidden", "Library access changed.", 403), left=True)


def _refusal_scope(spec: str, sub: str) -> tuple[str, str]:
    """A listing's scope as the server's ``(scope_kind, scope_id)``, as read-status reports name it."""
    if not spec:
        return "scopes", ""         # the scope discovery itself
    kind, identifier = _server_scope(spec)
    return kind, (sub if kind == "user" else identifier)


def _first_refusal(identity: _ListingIdentity, specs: set[str]) -> bool:
    """Record a refusal of ``specs``: whether any of them answered since it was last refused."""
    keys = {(identity.sub, identity.org, *_refusal_scope(spec, identity.sub)) for spec in specs}
    with _listings_lock:
        new = keys - _read_refusals
        for key in new:
            if len(_read_refusals) >= READ_REFUSALS_KEPT:
                _read_refusals.pop()
            _read_refusals.add(key)
    return bool(new)


def denied_scope(scope: str, error: ServiceError) -> bool:
    """Handle a scope's refusal met during a listing: whether it is new (the scope answered since it was
    last refused, or never was). Only a new one clears what was kept; without a listing account, every
    refusal counts as new."""
    identity = _listing_identity()
    if identity is None:
        return True
    if current := _current.get():
        current.scope_denials.append(error)
    if not _first_refusal(identity, {scope}):
        return False
    _invalidate(identity.key[1:], {scope}, error)
    return True


def _forget_account(sub: str) -> None:
    """Drop every list kept for ``sub``, in any org, and keep any read in flight from keeping its answer."""
    with _listings_lock:
        for key in [k for k in set(_listings).union(_pending) if k[1] == sub]:
            _listings.pop(key, None)
            # Not denied: a read in flight still answers its caller, but finds itself forgotten and keeps nothing.
            _pending.pop(key, None)


def _scope_refused(sub: str, org: str, scope: tuple[str, str]) -> None:
    """A scope refused outside any listing (the map's read of a team, say): if new, drop what was kept
    for it, the aggregates and topics too, and deny the reads of it in flight."""
    error = ServiceError("forbidden", "Library access changed.", 403)
    with _listings_lock:
        if (sub, org, *scope) in _read_refusals:
            return
        if len(_read_refusals) >= READ_REFUSALS_KEPT:
            _read_refusals.pop()
        _read_refusals.add((sub, org, *scope))
        for key in set(_listings).union(_pending):
            if key[1:3] != (sub, org):
                continue
            spec = _listing_scope(key)
            if spec and scope != ("scopes", "") and _refusal_scope(spec, sub) != scope:
                continue
            _listings.pop(key, None)
            if pending := _pending.pop(key, None):
                pending.denied = error


def _teams_omitted(account: tuple[str, str], scopes: list) -> set[str]:
    """The teams that a list kept or being read for ``account``, its own or a combined one, covers and the
    server's ``scopes`` leave out."""
    listed = {("group", s.get("id")) for s in scopes if isinstance(s, dict) and s.get("kind") == "group"}
    with _listings_lock:
        specs = {_listing_scope(k) for k in set(_listings).union(_pending) if k[1:3] == account}
        for key, kept in _listings.items():
            if key[1:3] == account:
                specs |= kept[3]
        for read in _active:
            if read.key[1:3] == account:
                specs |= read.teams
    return {f"team:{i}" for kind, i in (_server_scope(spec) for spec in specs if spec)
            if kind == "group" and (kind, i) not in listed}


def _read_status(sub: str, signin: str | None, path: str | None, status: int, org: str | None = None,
                 response: dict | None = None) -> None:
    """analysis_docs reports each Library read's answer here: a 200, or a refusal of access (401/403/404).

    A scope's own refusal met by a listing is handled there (``denied_scope``, ``_kept_listing``), which
    knows what it covers and how the listing answers; one met outside a listing is handled here. A
    refusal that names no scope (a document opened) may concern anything listed, and a 401 refuses the
    sign-in itself: either drops every list kept for the account."""
    from urllib.parse import parse_qs, urlsplit

    from brindle.pro import auth

    if signin != auth.signin_generation_or_none():
        return      # a late answer for a sign-in replaced since: nothing it says is about the current one
    url = urlsplit(path or "")
    query = parse_qs(url.query)
    scope = (query.get("scope_kind", [""])[0], query.get("scope_id", [""])[0])
    if url.path == "/analysis-docs/scopes":
        scope = ("scopes", "")
    if status == 200:
        # Whoever asked for the scopes: a team they omit has been left, though no listing read them before.
        if (scope[0] == "scopes" and org is not None and isinstance(scopes := (response or {}).get("scopes"), list)
                and (omitted := _teams_omitted((sub, org), scopes))):
            _left((sub, org), omitted)
        if scope[0]:
            with _listings_lock:
                _read_refusals.difference_update({k for k in _read_refusals if (k[0], *k[2:]) == (sub, *scope)})
        return
    if status != 401 and scope[0]:
        if _current.get() is None:
            if org is None:
                _forget_account(sub)    # no org to scope it to: what it may concern, all of it
            else:
                _scope_refused(sub, org, scope)
        return
    _forget_account(sub)


def forget_listings() -> None:
    with _listings_lock:
        _listings.clear()
        _pending.clear()
        _read_refusals.clear()


def _forget_library_reads() -> None:
    """Another sign-in (a switch of organization, a sign-out): nothing read for the last one is answered."""
    forget_listings()
    forget_docs_scopes()


def _register_hooks() -> None:
    from brindle.pro import analysis_docs, auth

    if _forget_library_reads not in auth._signin_hooks:
        auth._signin_hooks.append(_forget_library_reads)
    if _read_status not in analysis_docs._read_status_hooks:
        analysis_docs._read_status_hooks.append(_read_status)


_register_hooks()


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
    A combined read returns a callable that assembles its answer from the scopes left out.
    ``expected`` is the (org, sub) it may answer for: any other account, or none that can be verified,
    is refused before ``read`` and before the last answer."""
    import copy

    from brindle.daemon.routes_actions import refused_for_now
    from brindle.daemon.routes_read import _RefusedForNow, _repo
    from brindle.pro import auth

    signin = auth.signin_generation_or_none()       # what a list read now is kept under
    try:
        identity = _ListingIdentity.capture(_repo(request))
        if expected is not None and (identity.org, identity.sub) != expected:
            raise ServiceError("account_changed", "The Library is signed in as another account now", 409)
        key = (*identity.key, *key)
        with _listings_lock:
            active = _ListingRead(key)
        token = _identity.set(identity)
    except ServiceError as e:
        if expected is not None or e.code == "account_changed":
            raise   # a sign-in replaced during this request: nothing is read for either account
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
            # A scope refused again, without answering since, says nothing new: what was kept since its
            # last refusal was read without it.
            scope = _listing_scope(key)
            if error not in active.scope_denials and _first_refusal(identity, {scope}):
                _invalidate(identity.key[1:], {scope}, error)
            identity.check()
            raise error  # noqa: B904
        identity.check()
        with _listings_lock:
            kept = _listings.get(key)
            live = auth.signin_generation_or_none()
            if signin != live:
                raise _account_changed() from error
            # Only what was kept under this request's sign-in, still the live one: one made since, even for
            # the same account and org by another process (which runs none of this daemon's hooks), may
            # have lost access to it, and its list is not this request's to answer with.
            if kept is not None and (time.monotonic() - kept[0] >= LISTINGS_KEPT_SECONDS
                                     or kept[2] is None or kept[2] != signin):
                _listings.pop(key)
                kept = None
        if kept is None:
            raise error  # noqa: B904
        log.info("library listing refused for now (%s): answered with the last one", error.code)
        return copy.deepcopy(kept[1])
    finally:
        _current.reset(current_token)
        _identity.reset(token)
    if identity:
        identity.check()
        with _listings_lock:
            if active.left and not callable(got):
                raise ServiceError("forbidden", "Library access changed.", 403)
            if scope := _listing_scope(key):
                # The scope answered: its next refusal is new again.
                _read_refusals.discard((identity.sub, identity.org, *_refusal_scope(scope, identity.sub)))
            reads, sequence = active.reads, active.sequence
            if reads.denied:
                error = reads.denied
                raise ServiceError(error.code, error.message, error.http_status, **error.extra)
            if signin != auth.signin_generation_or_none():
                raise _account_changed()    # replaced since the last check: not this sign-in's answer now
            if callable(got):
                got = got(active.left)
            if active.left:
                return got  # Read partly before the person left a scope: not kept.
            if _pending.get(key) is not reads:
                return got  # Explicitly forgotten while in flight. Leave the cache empty.
            if sequence < reads.latest_success:
                return got  # A newer request already supplied the fallback.
            if signin is None:
                return got  # No sign-in generation to keep it under.
            _listings.pop(key, None)
            _listings[key] = (time.monotonic(), copy.deepcopy(got), signin, frozenset(active.teams))
            reads.latest_success = sequence
            while len(_listings) > LISTINGS_KEPT:
                _listings.pop(next(iter(_listings)))
        return got
    return got(set()) if callable(got) else got
