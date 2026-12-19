"""Account-scoped Library reads and their short-lived caches."""
from __future__ import annotations

import logging
import threading
import time
from typing import TYPE_CHECKING, Any, Callable

from brindle.service.errors import ServiceError

if TYPE_CHECKING:
    from starlette.requests import Request

log = logging.getLogger(__name__)


def docs_api(method: str, path: str, body: dict | None = None, *, repo: str | None = None,
             query: dict[str, str] | None = None, scope: str | None = None) -> dict:
    """One call to the library: ``scope`` is ``user`` or ``team:<id>`` /
    ``org:<id>``. Entitlement is checked before sending anything. Library
    refusals are translated by :func:`upstream_error`."""
    from urllib.parse import urlencode

    from brindle import keystore
    from brindle.daemon.routes_actions import _docs_entitlement, doc_scope, upstream_error
    from brindle.pro import analysis_docs, auth

    ent = _docs_entitlement(repo)
    query = dict(query or {})
    if scope:
        query.update(zip(("scope_kind", "scope_id"), doc_scope(scope, ent.sub)))
    try:
        return analysis_docs.api(method, path + (f"?{urlencode(query)}" if query else ""), body)
    except (RuntimeError, auth.AuthError, keystore.KeychainReadBlocked) as e:
        raise upstream_error(e) from e


# The person's scopes, read once for SCOPES_KEPT_SECONDS (F-library-rules-6): every Library listing
# (the designs, the folders, a scope picker) asks for them first, and each ask is one of the person's
# 120 Library reads a minute, shared by all their devices. Who reads which team changes rarely.
SCOPES_KEPT_SECONDS = 30.0
_scopes_kept: dict[tuple[str, str], tuple[float, list[dict]]] = {}
_scopes_asking: dict[tuple[str, str], threading.Lock] = {}
_scopes_lock = threading.Lock()


def forget_docs_scopes() -> None:
    """Read the person's scopes from the server again next time."""
    with _scopes_lock:
        _scopes_kept.clear()


def docs_scopes(repo: str | None = None) -> list[dict]:
    """Every scope the person reads, as the server lists them
    (``{kind, id, name, can_share}``; their teams too, docs or not). Kept
    for SCOPES_KEPT_SECONDS per account and org; reads asked together are
    one server call."""
    from brindle.daemon.routes_actions import DOC_SCOPES, _docs_entitlement, docs_api

    ent = _docs_entitlement(repo)
    key = (ent.sub, ent.org_id)
    with _scopes_lock:
        asking = _scopes_asking.setdefault(key, threading.Lock())
    with asking:
        with _scopes_lock:
            kept = _scopes_kept.get(key)
        if kept is None or time.monotonic() - kept[0] >= SCOPES_KEPT_SECONDS:
            scopes = docs_api("GET", "/analysis-docs/scopes", repo=repo).get("scopes")
            kept = (time.monotonic(), [s for s in scopes or [] if isinstance(s, dict)
                                       and s.get("kind") in DOC_SCOPES.values() and isinstance(s.get("id"), str)])
            with _scopes_lock:
                _scopes_kept[key] = kept
    return [dict(s) for s in kept[1]]


# The last answer of each Library listing, per account and org (F-library-rules-6): a listing the server
# can't answer for now (rate limited, down) answers with it, rather than with fewer docs, so a shared
# plan never looks unshared (a Draft from this Mac) for the minute a person's reads are refused.
LISTINGS_KEPT = 64
_listings: dict[tuple, Any] = {}
_listings_lock = threading.Lock()


def forget_listings() -> None:
    with _listings_lock:
        _listings.clear()


def _kept_listing(request: Request, key: tuple, read: Callable[[], Any]) -> Any:
    """``read()``, kept under ``key``; when the server can't answer it for now, the last answer kept."""
    import copy

    from brindle.daemon.routes_actions import _docs_entitlement, refused_for_now
    from brindle.daemon.routes_read import _RefusedForNow, _repo

    try:
        ent = _docs_entitlement(_repo(request))
        key = (ent.sub, ent.org_id, *key)
    except ServiceError:
        # Not entitled or not signed in, or the lookup failed for now: no account to keep a last list
        # under or answer with, so the read below is the whole answer, its refusals translated as ever
        # (and this Mac's plans stand in for it, in analysis_docs). The lookup is made once, before the
        # read, so an account that changes while it runs never has its list kept under another's.
        key = None
    try:
        got = read()
    except (ServiceError, _RefusedForNow) as e:
        error = e.error if isinstance(e, _RefusedForNow) else e
        with _listings_lock:
            kept = _listings.get(key) if key else None
        if kept is None or not refused_for_now(error):
            raise error  # noqa: B904 - the refusal itself, as the server gave it
        log.info("library listing refused for now (%s): answered with the last one", error.code)
        return copy.deepcopy(kept)
    if key:
        with _listings_lock:
            _listings.pop(key, None)
            _listings[key] = copy.deepcopy(got)
            while len(_listings) > LISTINGS_KEPT:
                _listings.pop(next(iter(_listings)))
    return got
