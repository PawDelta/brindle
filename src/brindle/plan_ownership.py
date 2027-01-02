"""Plan ownership (docs/design/plan-ownership/spec.md): who owns a shared plan and
who builds it, as the Library records them.

The server's plan record holds the owner and the build claim; every change of
either is one conditional write there. brindle passes the person's take,
assign, build and release through to the server (``review_policies.ask`` or
``analysis_docs._call``), imports a plan this machine builds, and publishes its
progress. Requests to the server are plain dicts, as every other Library call
here; the reply's ownership block is one DTO (``service.dto.PlanOwnershipDTO``).

This module fixes the contract: the routes on both hops, the request bodies,
the refusal codes, the local state ``taken`` and the ``plans.origin`` shape;
and does the work: the board's actions, the import of a plan this machine
builds, a copy this machine no longer owns (``apply_ownership``), a build given
up (``release_build``) and the owner's first sync (``sync_owner``). The spec's
stub table names the task that wrote each one.
"""

from __future__ import annotations

from collections.abc import Collection, Iterator
from contextlib import contextmanager
from typing import Any, TypedDict

from brindle.service.errors import ServiceError

# The local plan state of a copy this machine's person no longer owns (the author's
# copy once someone else owns the plan, or it was released; a builder's copy once they
# release or hand over its build): closed, not approvable, holds nothing, share kept.
TAKEN = "taken"

# plan_revisions.source of the revision an import brings in.
IMPORT = "import"
# decision.via on an imported plan: approved on the board, not in this machine's reader.
VIA_BOARD = "board"

# -- routes -------------------------------------------------------------------------------

TAKE, ASSIGN, BUILD, RELEASE, ADMIN_RELEASE, PROGRESS, SYNC, MOVE = (
    "take", "assign", "build", "release", "admin-release", "progress", "sync", "move")
# Parts of a plan (plan_parts), sent only to a server whose block has ``parts``.
PARTS_TAKE, PARTS_PUT_BACK, PARTS_PROGRESS = "parts/take", "parts/put-back", "parts/progress"

# The server's routes, under the design's existing prefix.
SERVER_PATH = "/analysis-docs/{doc_id}/design/ownership/{action}"
SERVER_METHOD = {TAKE: "POST", ASSIGN: "POST", BUILD: "POST", RELEASE: "POST", ADMIN_RELEASE: "POST",
                 PROGRESS: "PUT", SYNC: "POST", MOVE: "POST", PARTS_TAKE: "POST", PARTS_PUT_BACK: "POST",
                 PARTS_PROGRESS: "PUT"}
# The daemon's routes for the app, addressed by Library document (the person may have no
# local plan). Progress and sync have none: only brindle sends them.
LOCAL_PATH = "/v1/library/designs/{doc_id}/ownership/{action}"
LOCAL_ACTIONS = (TAKE, ASSIGN, BUILD, RELEASE, ADMIN_RELEASE, MOVE)
# What a move names: marked shipped by hand, or that undone (a built plan goes back to Building).
COLUMN_APPROVED, COLUMN_SHIPPED = "approved", "shipped"
SESSION_HAS_PLAN = "session_has_plan"         # local only, 409: link into a session that holds another plan
# Added to a link's refusal made after the Library accepted its build claim, which stays.
CLAIM_KEPT = ("The Library already records you as building it: link it again once that is sorted out, or press "
              "Release on its card in the Library.")

# -- refusals -----------------------------------------------------------------------------
# The server answers in its one error format, {"error": code, "error_description": text,
# **extra}; the daemon answers the app in its own, {"error": {"code", "message", **extra}}.

INVALID_TOKEN = "invalid_token"               # 401: the sign-in was refused
NOT_FOUND = "not_found"                       # 404: the plan cannot be read (or is not a design); assign:
                                              # the assignee cannot read it or is not in its people org
INVALID_REQUEST = "invalid_request"           # 422: the body failed the server's model; extra fields
OWNERSHIP_OFF = "ownership_off"               # 403: the server's setting has the actions off
FORBIDDEN = "forbidden"                       # 403: the caller may not do this to this plan
CONFLICT = "conflict"                         # 409: the plan kept changing under the write; read it again.
                                              # assign, release, admin-release: also when the request's
                                              # expected_owner is not the plan's owner; extra ownership
                                              # (the block as it is now)
CLAIMED = "claimed"                           # 409: someone else holds the build; extra holder, since
STALE = "stale"                               # 409: build of a revision that is not the current one; extra rev
NOT_A_VERSION = "not_a_version"               # 409: build while the design has a live draft; extra rev
NOT_APPROVED = "not_approved"                 # 409
AWAITING_OWNER_SYNC = "awaiting_owner_sync"   # 409: approved before the release, owner's app not synced
                                              # yet; extra holder (whose app to update)
TASK_RUNNING = "task_running"                 # 409: a task of the build is running
SHIPPED = "shipped"                           # 409: a shipped plan is finished
NOT_SHARED = "not_shared"                     # 409: release of a plan nobody else can see
INVALID_WORKER = "invalid_worker"             # 422: a worker id not in the split of the built revision
NOT_CLONED = "not_cloned"                     # local only, 409: Build with no checkout of the plan's repository
UNPUSHED = "unpushed"                         # local only, 409: release or assign of a build held here whose
                                              # merged work hasn't reached the remote; extra workers (their
                                              # ids). Sent again with push true (push the session branch
                                              # first) or false (record them unfinished)
PROGRESS_UNSENT = "progress_unsent"           # local only, 503: release or assign of a build held here whose
                                              # workers were stopped (or reported running) and whose progress
                                              # report didn't reach the Library: nothing released; sent again,
                                              # it reports and releases
RELEASE_RUNNING = "release_running"           # local only, 409: release or assign of a build while another
                                              # release or assign of it is still under way (plan_releases)
BUILT_ELSEWHERE = "built_elsewhere"           # local only, 409: release or assign of a build from a copy of
                                              # the plan that builds an older version than the claim's
NOT_SYNCED = "not_synced"                     # local only, 409: ship of a version the Library doesn't have yet
PART_TAKEN = "part_taken"                     # 409: someone else holds a named part; extra part, holder, since
PART_MERGED = "part_merged"                   # 409: a named part is merged; extra part
PART_UNPUSHED = "part_unpushed"               # 409: a merged part's code isn't on the remote; extra parts
PARTS_OFF = "parts_off"                       # local only, 409: the Library offers no parts of this plan
# TAKEN (409, extra holder and since) is also the server's code for a take that lost.

# Refusals every server route may give (fixtures common.<code>.json); the server's
# 403 switch_off, 403 team_plan_required and 503 key_unavailable, which every design
# write gives, are passed on the same way and have no fixture.
COMMON_REFUSALS: tuple[str, ...] = (INVALID_TOKEN, NOT_FOUND, INVALID_REQUEST, CONFLICT, OWNERSHIP_OFF)
# The ones ``refusal`` passes on to the app: a 401 is answered by the sign-in layer, as
# 401 ``signed_out``, before it reaches this module, as on every Library call.
LOCAL_COMMON_REFUSALS: tuple[str, ...] = tuple(c for c in COMMON_REFUSALS if c != INVALID_TOKEN)
# Each route's own refusals (fixtures <route>.<code>.json). Assign's ``conflict`` is the one an
# ``expected_owner`` that differs gives, with the block; release and admin-release give it too,
# and the server holds its fixture for assign alone.
REFUSALS: dict[str, tuple[str, ...]] = {
    TAKE: (FORBIDDEN, TAKEN, CLAIMED, SHIPPED, NOT_APPROVED, AWAITING_OWNER_SYNC),
    ASSIGN: (FORBIDDEN, NOT_FOUND, TASK_RUNNING, SHIPPED, NOT_APPROVED, AWAITING_OWNER_SYNC, INVALID_WORKER,
             CONFLICT),
    BUILD: (FORBIDDEN, CLAIMED, STALE, NOT_A_VERSION, NOT_APPROVED, AWAITING_OWNER_SYNC),
    RELEASE: (FORBIDDEN, TASK_RUNNING, SHIPPED, NOT_SHARED, NOT_APPROVED, AWAITING_OWNER_SYNC, INVALID_WORKER),
    ADMIN_RELEASE: (FORBIDDEN, NOT_APPROVED, INVALID_REQUEST),
    PROGRESS: (FORBIDDEN, INVALID_WORKER),
    SYNC: (FORBIDDEN,),
    MOVE: (FORBIDDEN, NOT_APPROVED, CONFLICT, INVALID_REQUEST),
    PARTS_TAKE: (FORBIDDEN, NOT_APPROVED, STALE, NOT_A_VERSION, SHIPPED, AWAITING_OWNER_SYNC, INVALID_WORKER,
                 PART_MERGED, PART_TAKEN, CLAIMED),
    PARTS_PUT_BACK: (FORBIDDEN, SHIPPED, PART_MERGED, TASK_RUNNING, PART_UNPUSHED),
    PARTS_PROGRESS: (FORBIDDEN, INVALID_WORKER, PART_UNPUSHED),
}
# Refusals the daemon gives before it calls the server, by local route.
LOCAL_REFUSALS: dict[str, tuple[str, ...]] = {BUILD: (NOT_CLONED,),
                                              ASSIGN: (UNPUSHED, PROGRESS_UNSENT, RELEASE_RUNNING, BUILT_ELSEWHERE),
                                              RELEASE: (UNPUSHED, PROGRESS_UNSENT, RELEASE_RUNNING, BUILT_ELSEWHERE)}
# What a refusal carries besides its code and text, by code.
REFUSAL_EXTRA = {TAKEN: ("holder", "since"), CLAIMED: ("holder", "since"), AWAITING_OWNER_SYNC: ("holder",),
                 STALE: ("rev",), NOT_A_VERSION: ("rev",), INVALID_REQUEST: ("fields",), CONFLICT: ("ownership",),
                 PART_TAKEN: ("part", "holder", "since"), PART_MERGED: ("part",), PART_UNPUSHED: ("parts",)}
# ``expected_owner`` of an assign, release or admin release: the owner the app showed when the
# person pressed the button, a person id or this marker for none. The server answers 409
# ``conflict`` with the current block when the plan's owner is someone else; it is never retried.
UNOWNED = "~unowned"


def request(action: str, doc_id: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
    """The server request for ``action`` on Library document ``doc_id``: ``{method, path, body}``.
    Bodies (absent fields are left out, never sent as null; times are the server's whole
    seconds, echoed unchanged):
    take ``{}``; assign ``{to, note?, done?, branches?, expected_owner?}`` (note, done and
    branches when a started build is given up, as release); build ``{rev}``; release ``{note?,
    done?, branches?, expected_owner?}``; admin-release ``{reason, expected_owner?}``
    (``expected_owner``: the owner the app showed, ``UNOWNED`` for none); progress ``{claim: build.at, workers: [{id, state}], session?:
    the supervisor's agent id}``; sync ``{repo_key?}`` (the plan's repository key, sent until
    the server holds one); parts/take ``{rev, parts?}`` (none named: every free part);
    parts/put-back ``{parts}``; parts/progress as progress, of the caller's own parts, a worker
    also with ``code?: {branch, sha}`` and ``since?``, the part's own in the block."""
    return {"method": SERVER_METHOD[action], "path": SERVER_PATH.format(doc_id=doc_id, action=action),
            "body": {k: v for k, v in (body or {}).items() if v is not None}}


class Refused(ServiceError):
    """A definite refusal the server answered with (``refusal``: a 4xx, not 408 or 429): the request
    reached it and it changed nothing. Not a failure before an answer (the network, the sign-in) nor
    a server or gateway error (5xx, 408, 429), which may come after the write landed: then the same
    request is sent again (spec 5.3)."""


# Statuses that answer nothing about the write: it may have landed, so it is sent again.
UNSETTLED = (408, 429)


def refusal(status: int, resp: dict[str, Any]) -> ServiceError:
    """The server's refusal of an ownership write as the daemon's error to the app:
    the same status and code, its text as the message, and the extra fields its code
    carries (``REFUSAL_EXTRA``), so the loser of a race is shown who won. ``Refused`` only
    when it is definite (a 4xx other than ``UNSETTLED``)."""
    code = resp.get("error") if isinstance(resp.get("error"), str) and resp.get("error") else "http"
    text = resp.get("error_description")
    extra = {k: resp[k] for k in REFUSAL_EXTRA.get(code, ()) if k in resp}
    kind = Refused if 400 <= status < 500 and status not in UNSETTLED else ServiceError
    return kind(code, text if isinstance(text, str) and text.strip() else f"HTTP {status}", status, **extra)


# -- stored shapes --------------------------------------------------------------------------


class Origin(TypedDict):
    """``plans.origin`` (JSON, NULL for a plan written on this machine): where an imported
    plan came from. Shown as "written by <author>, built by you"; a second import of the
    same Library document finds the plan by ``doc_id`` and ``rev`` while it is live, this
    account's and in a session not closed (``_imported``)."""

    doc_id: str
    rev: int            # the Library revision imported (the approved version's)
    author: str         # account id of the plan's author (created_by)
    built_at: int       # when this machine's Build claimed it: the server's build.at, whole seconds
    from_owner: str | None   # account id that owned it before the Build; None when unassigned
    done: list[str]     # workers the previous builder merged (its release's ``done``): merged here too
                        # (``with_handover``), and carried on by this builder's release; absent: none.
                        # Ids of the imported split: a revision here follows their work (``follow_work``)


# -- the board's actions --------------------------------------------------------------------


def take(db, doc_id: str, *, client=None, store=None) -> dict:
    """The person's Take on the board: POST take, and the block applied to a local copy of the
    plan, if one links the document. Answers ``PlanOwnershipReplyDTO``'s fields."""
    block = _server(TAKE, doc_id, client=client, store=store)
    _apply(db, doc_id, block, client=client, store=store)
    return _reply(block)


def assign(db, doc_id: str, to: str, *, stop_workers: bool = False, push: bool | None = None,
           expected_owner: str | None = None, members: Collection[str] | None = None,
           take_over: str | None = None, client=None, store=None) -> dict:
    """The person's Assign on the board: POST assign ``{to, expected_owner?}``, and the block
    applied to a local copy of the plan, if one links the document. The server checks ``to``
    (422 without it) and ``expected_owner``, the owner the app showed (409 ``conflict`` with
    the block as it is now when someone else owns it: passed on, never sent again). Of a build
    this machine holds, assigned to someone else, the work done is gathered and sent with
    ``to`` as ``release_build`` gathers it (``stop_workers``, ``push`` as there). A plan
    still ``awaiting_owner_sync`` that this account owns is synced first (``sync_owner``). A
    ``to`` that names nobody is refused here (422 ``invalid_request``), before anything is
    synced, stopped or pushed. ``members``: the account ids the caller already holds as the
    members of the plan's org (``share_account``), or None when it holds none: of a build given
    up, a ``to`` not among them is refused (404 ``not_found``) before anything is stopped.
    ``take_over``: as ``release_build``'s."""
    if not isinstance(to, str) or not to.strip():
        raise ServiceError(INVALID_REQUEST, "Say who to assign this plan to.", 422, fields=["to"])
    body = {"to": to, "expected_owner": expected_owner}
    pid = _synced_first(db, doc_id, client=client, store=store)
    if pid is not None and _holds_build(db, pid) and to != _share_owner(db, pid):
        return _give_up(db, pid, ASSIGN, body, stop_workers=stop_workers, push=push, members=members,
                        take_over=take_over, client=client, store=store)
    block = _server(ASSIGN, doc_id, body, client=client, store=store)
    _apply(db, doc_id, block, client=client, store=store)
    return _reply(block)


def release(db, doc_id: str, note: str | None = None, *, stop_workers: bool = False, push: bool | None = None,
            expected_owner: str | None = None, take_over: str | None = None, client=None, store=None) -> dict:
    """The person's Release: of a build this machine holds, ``release_build``; of any other
    plan, POST release ``{note?, expected_owner?}`` (as assign's) and the block applied to a
    local copy, if one links the document. A plan still ``awaiting_owner_sync`` that this
    account owns is synced first (``sync_owner``), so a build this machine runs without a claim
    is claimed, and then given up as a build, before the plan changes hands. A note holding a
    secret is refused first."""
    _refuse_secret_note(note)
    pid = _synced_first(db, doc_id, client=client, store=store)
    if pid is not None and _holds_build(db, pid):
        return release_build(db, pid, note, stop_workers=stop_workers, push=push, expected_owner=expected_owner,
                             take_over=take_over, client=client, store=store)
    block = _server(RELEASE, doc_id, {"note": note, "expected_owner": expected_owner}, client=client, store=store)
    _apply(db, doc_id, block, client=client, store=store)
    return _reply(block)


def _signed_in_first(client=None, store=None) -> str:
    """Refused as the Library's own calls refuse it (``_call``: no sign-in held or no Library on the
    plan, the sign-in busy) before a build given up stops anything: a signed-out Release or Assign
    leaves its workers running, where its request would be refused only once they were stopped."""
    from brindle import keystore
    from brindle.daemon.routes_actions import upstream_error
    from brindle.pro import analysis_docs as ad
    from brindle.pro import auth

    try:
        _, store = ad._session(client, store)
        return ad.require_entitlement(store).sub
    except (RuntimeError, auth.AuthError, keystore.KeychainReadBlocked) as e:
        raise upstream_error(e) from e


def admin_release(db, doc_id: str, reason: str, *, expected_owner: str | None = None, client=None,
                  store=None) -> dict:
    """An org admin's release, with the reason the owner is told: POST admin-release
    ``{reason, expected_owner?}`` (the server refuses one without a reason; ``expected_owner``
    as assign's), and the block applied to a local copy of the plan, if one links the document.
    The author recovering a plan whose owner left every org it is in sends the same request."""
    from brindle import visuals

    if isinstance(reason, str):
        visuals._refuse_secrets([("your reason", reason)])
    block = _server(ADMIN_RELEASE, doc_id, {"reason": reason, "expected_owner": expected_owner}, client=client,
                    store=store)
    _apply(db, doc_id, block, client=client, store=store)
    return _reply(block)


def take_parts(db, doc_id: str, rev: int, parts: Any = None, *, reply=None, client=None, store=None) -> dict:
    """The person's Take of the named ``parts``, or of every part nobody has (none named), at the
    approved revision ``rev``: the Library records them as theirs, all or none, and this machine builds
    those parts only, set up as ``build_from_board`` sets a Build up. Refused, nothing changes here."""
    from brindle import plan_parts

    named = None if parts is None else plan_parts.checked(parts)
    return build_from_board(db, doc_id, rev, reply=reply, client=client, store=store, by_parts=True, parts=named)


def put_back_parts(db, doc_id: str, parts: Any, *, stop_workers: bool = False, client=None, store=None) -> dict:
    """The person's Put back (``plan_parts.put_back``)."""
    from brindle import plan_parts

    return plan_parts.put_back(db, doc_id, parts, stop_workers=stop_workers, client=client, store=store)


def offer_parts(db, doc_id: str, parts: Any, send: Any, *, client=None, store=None) -> dict:
    """The person's Offer of parts they hold to a teammate (``plan_parts.offer``)."""
    from brindle import plan_parts

    return plan_parts.offer(db, doc_id, parts, send, client=client, store=store)


def build_from_board(db, doc_id: str, rev: int, *, reply=None, client=None, store=None, new_session: bool = True,
                     by_parts: bool = False, parts: list[str] | None = None) -> dict | None:
    """The person's Build on the board. Of a live plan written here that links the document, its
    own Build (``_build_written_here``). Of a plan that did not start on this machine: the local
    checks (the approved
    revision readable; a checkout whose ``repo_key`` is the plan's, else 409 ``not_cloned``;
    nothing claimed when one fails), the server's build at ``rev``, a supervisor for the
    builder's new session (its launch deferred, its task naming the document), ``import_plan``
    into that session, and the supervisor's first message. Each step is skipped when already
    done (spec 5.3), so a Build that stopped is resumed by pressing Build again: the server
    answers the repeat without a second claim, the supervisor made for the document is found,
    and the brief is sent once. Only this account's import of the same revision, still
    approved and in a session not closed, is resumed; any other Build imports afresh.
    ``reply`` (``plans.ApprovalReply``) holds the session's work until the response is
    written. Answers ``PlanOwnershipReplyDTO``'s fields. ``new_session=False`` (a background
    resume, ``resume_import``) never starts a supervisor: with no import and no supervisor made
    for the document it does nothing and answers None, and the card shows the build claimed,
    not started, until the person presses Build. ``by_parts`` (``take_parts``): the server's take
    of ``parts``, or of every free part, in place of its build; a background resume takes nothing
    and goes on with the parts this account already holds. A Library without parts gets today's
    Build when none is named, and is never sent a parts route."""
    from brindle import plan_parts, plans

    if type(rev) is not int:
        raise ServiceError("invalid", "rev (the approved revision on the card) is required", 400)
    with _building(db, doc_id):
        me, org = _account(client, store)
        block = None
        if by_parts:
            if me is None:
                raise _signed_out()
            now = _read_design(doc_id, client=client, store=store).get("ownership")
            if not plan_parts.offered(now):
                if parts is not None:
                    raise ServiceError(PARTS_OFF, "This plan can't be split into parts.", 409)
                by_parts = False
            elif not new_session:
                if not plan_parts.held_ids(now, me):
                    return None     # put back or passed on meanwhile
                block = now
        pid = _imported(db.conn, doc_id, me, rev)
        view = repo_root = None
        if pid is None and not new_session and _builder(db, doc_id) is None:
            return None             # only the person's Build starts a session (a paid agent)
        if pid is None and by_parts and new_session and _written_here(db, doc_id):
            return _take_written_here(db, doc_id, rev, parts, reply=reply, client=client, store=store)
        if pid is None:
            if _written_here(db, doc_id):
                # Its own Build builds it (use case 19), never a second, imported copy: the board's
                # Build is the only one the author's Library reader shows.
                return _build_written_here(db, doc_id, rev, reply=reply, client=client,
                                           store=store) if new_session else None
            view = _approved_view(doc_id, rev, client=client, store=store)
            _refuse_as_built_there(db, doc_id, view)
            _content(view)                  # an unreadable revision stops here, before the claim
            detail = _detail(doc_id, client=client, store=store)
            view = {**view, "title": detail.get("title")}     # the doc's title, which the design's view lacks
            repo_root = _checkout(db, detail.get("repo_key"), org, client=client, store=store)
        if by_parts and block is None:
            block = _server(PARTS_TAKE, doc_id, {"rev": rev, "parts": parts}, client=client, store=store)
            if (copy := _local(db, doc_id)) is not None and _share_owner(db, copy) == me:
                apply_ownership(db, copy, block)    # a copy whose parts were all put back comes back
                pid = _imported(db.conn, doc_id, me, rev)
        elif block is None:
            block = _server(BUILD, doc_id, {"rev": rev}, client=client, store=store)
        if pid is None:
            root = _builder(db, doc_id)
            if root is None:
                if not new_session:
                    return None     # its supervisor was closed meanwhile: the person's Build starts one
                root = _start_builder(db, doc_id, repo_root)
            try:
                pid = import_plan(db, doc_id, view, block, root_id=root, org_id=org,
                                  **({"me": me} if by_parts else {}))
            except Exception:
                _stop_builder(db, root)     # a supervisor with no plan is never left running
                raise
        root = plans._row(db, pid)["root_id"]
        _brief(db, pid, doc_id, block, reply=reply)
        if by_parts:
            plan_parts.settle_now(db, pid, client=client, store=store)     # a session already briefed hears of more
    return _reply(block, pid, root)


_LIVE_AUTHORED = (
    " WHERE p.library_doc_id=? AND p.origin IS NULL AND p.state IN ('open','redirected','approved')"
    " AND EXISTS (SELECT 1 FROM agents a WHERE a.id=p.root_id AND a.dismissed_at IS NULL AND a.status!='done')"
)


def _build_written_here(db, doc_id: str, rev: int, *, reply=None, client=None, store=None) -> dict:
    """The board's Build of the live plan written here that links ``doc_id``: its own Build
    (``plans.build``, which claims it on the Library) of its version frozen at
    Library revision ``rev``, in its own session; refused 409 ``conflict``, nothing claimed, when
    none of its versions is at ``rev``, and as ``plans.build`` refuses otherwise. Answered with the
    block as stored here once it is built, its author the share's account; the board reads the
    Library again after it. A plan marked shipped is claimed on the Library first, which moves it back."""
    from brindle import approval_sources, plan_parts, plans, visuals

    row = _version_written_here(db, doc_id, rev)
    if row["state"] == plans.V_BUILDING and plan_parts.unclaimed(db, row["id"]):
        return _take_written_here(db, doc_id, rev, None, reply=reply,   # every part was put back: built whole again
                                  client=client, store=store)
    if row["state"] == plans.V_SHIPPED:     # what its own Build refuses, first: the mark stays then
        p, latest = plans._row(db, row["id"]), db.latest_plan_version(row["id"])
        visuals._unlocked(p["root_id"])
        _refuse_open_draft(db, p, latest)
        _refuse_as_built(latest)
        block = _server(BUILD, doc_id, {"rev": rev}, client=client, store=store)
        apply_ownership(db, row["id"], block)
        _drop_own_mark(db, row["id"])
    plans.build(db, row["id"], row["version"], approval=approval_sources.PERSON_IN_APP, reply=reply)
    return _reply_written_here(db, row)


def _take_written_here(db, doc_id: str, rev: int, parts: list[str] | None, *, reply=None, client=None,
                       store=None) -> dict:
    """``take_parts`` of the live plan written here that links ``doc_id``: the parts taken on the Library
    in place of the whole-plan claim. Taking a part also approves this account's local version
    when it is the Library's ready revision."""
    from brindle import approval_sources, plan_parts, plans
    from brindle.pro import shared_docs

    row = _version_written_here(db, doc_id, rev, allow_draft=True)
    if parts is None and row["state"] == plans.V_SHIPPED:
        return _build_written_here(db, doc_id, rev, reply=reply, client=client, store=store)
    if row["version"] is None or row["state"] == plans.V_ASKING:
        p = plans._row(db, row["id"])
        if row["version"] is not None:
            v = plans._latest_of(db.conn, p, row["version"])
            if plans._draft_open(p, v):
                raise ServiceError("draft_open", "A new draft is open. Read the current version first.", 409)
        view = _read_design(doc_id, client=client, store=store)
        if view.get("rev") != rev or view.get("ready") is not True:
            raise ServiceError(NOT_APPROVED, "The current Library revision isn't ready to build.", 409)
        shared_docs._remember(db, p["id"], view)
        plans.decide(db, p["id"], p["rev"], True, approval=approval_sources.PERSON_IN_APP,
                     confirmed=True, library_ready_rev=rev,
                     on_screen_version=row["version"] if row["version"] is not None else plans.NOT_SAID)
        row = _version_written_here(db, doc_id, rev)
    plans.build(db, row["id"], row["version"], approval=approval_sources.PERSON_IN_APP, reply=reply,
                take=(parts,), client=client, store=store)
    plan_parts.settle_now(db, row["id"], client=client, store=store)
    return _reply_written_here(db, row)


def _version_written_here(db, doc_id: str, rev: int, *, allow_draft: bool = False):
    row = db.conn.execute(
        "SELECT p.id, p.root_id, v.version, v.state FROM plans p"
        " LEFT JOIN plan_versions v ON v.plan_id=p.id AND v.library_rev=?"
        + _LIVE_AUTHORED + " ORDER BY p.created_at DESC, p.rowid DESC, v.version DESC LIMIT 1", (rev, doc_id)).fetchone()
    if row is None or (row["version"] is None and not allow_draft):
        raise ServiceError(CONFLICT, "This plan was written on this machine and the Library's revision isn't one "
                           "of its versions: build it from its own page.", 409)
    return row


def _reply_written_here(db, row) -> dict:
    share = db.conn.execute("SELECT owner, review FROM plan_shares WHERE plan_id=?", (row["id"],)).fetchone()
    review = _loads(share["review"]) if share else {}
    block = {"owner": None, **{k: review[k] for k in OWNERSHIP_KEYS if k in review},
             "author": {"id": share["owner"] if share else ""}, "can": {}}
    return _reply(block, row["id"], row["root_id"])


def import_plan(db, doc_id: str, view: dict, ownership: dict, *, root_id: str, org_id: str | None = None,
                link: bool = False, repo_root: str | None = None, me: str | None = None, reply=None) -> str:
    """The local plan, already approved, for Library document ``doc_id``, held by the session
    whose root is ``root_id`` (the supervisor ``build_from_board`` created, launch deferred), in
    one transaction: its visual and row with ``origin``, its revision (source ``import``), its
    version (building, at the Library's revision), its ``plan_shares`` row (owner: the builder,
    in ``org_id``) and the author's picks as its verdict and the author's votes. Each decision's pick is the
    option whose ``view["decisions"][i]["votes"]`` include ``ownership["author"]["id"]`` (the
    author's vote), never ``confirmed``, which is the viewer's own vote. The builder's import of
    the same revision, still live (``_imported``), answers its plan. ``link``: the import of a
    session linking the plan (``link_session``), refused when that session holds another, which is
    told of the plan in the same transaction. ``repo_root``: the plan's repository, when it is one
    the session has attached (None: the session's own). ``me``: the account that took parts of it,
    who need not be the build's ``by``. ``reply``: as ``link_session``'s. Returns the plan id."""
    import secrets

    from brindle import bus, plan_docs, plan_parts, plans, visuals

    author = (ownership.get("author") or {}).get("id")
    build = ownership.get("build") or {}
    me = me or (build.get("by") or ownership.get("owner") or {}).get("id")
    if not isinstance(author, str) or not isinstance(me, str) or type(view.get("rev")) is not int:
        raise ServiceError("upstream", "The Library's answer didn't say who wrote and builds this plan.", 502)
    found = _imported(db.conn, doc_id, me, view["rev"])
    if found is not None:
        return found
    new = _content(view)
    named = view.get("title").strip() if isinstance(view.get("title"), str) else ""
    title = (named or plans._title(new["markdown"]) or "Plan")[:visuals.MAX_TITLE]
    picks = _author_picks(view, new["decisions"], author)
    before = ((view.get("ownership") or {}).get("owner") or {}).get("id")
    last = ownership.get("last_release") if isinstance(ownership.get("last_release"), dict) else {}
    origin = Origin(doc_id=doc_id, rev=view["rev"], author=author, built_at=build.get("at"),
                    from_owner=before if isinstance(before, str) else None,
                    done=[w for w in last.get("done") or [] if isinstance(w, str)])
    root = db.get_agent(root_id)
    ws = db.get_workspace(root.workspace_id) if root else None
    if ws is None:
        raise ServiceError("not_found", "the session to build this plan in is gone", 404)
    vid, now = "v_" + secrets.token_hex(6), time.time()
    decision = _built_verdict(picks, me, now, 1)
    repo_root = repo_root or ws.repo_root
    path = visuals.page_path(repo_root, root_id, vid, 1)
    visuals._private_dir(visuals.store_root(repo_root))
    with db.tx() as c:
        again = _imported(c, doc_id, me, view["rev"])
        if again is not None:
            return again            # another Build imported it meanwhile
        if link:    # again, under the write lock: it may have closed, or taken a plan, during the Library calls
            _open_session(db, root_id)
            _refuse_other_repo(db, None, root_id, repo_root)
            _refuse_other_plan(db, root_id, None)
        visuals._write_atomic(path, plans._page(title, new["markdown"]).encode("utf-8"))
        try:
            _insert_import(c, vid, doc_id, new, title, root_id, repo_root, me, plan_docs.TEAMMATE + author, now,
                           decision=decision, origin=origin)
            version = plans._next_version(c, vid, view["rev"], view.get("versions"))
            c.execute("INSERT INTO plan_versions (plan_id, version, rev, state, asked_by, asked_at, approved_at,"
                      " built_at, library_rev) VALUES (?,?,1,'building',?,?,?,?,?)",
                      (vid, version, plan_docs.TEAMMATE + author, now, now, now, view["rev"]))
            _link_share(db, c, vid, doc_id, me, view, org_id)
            # The author's votes, as a teammate's: a PERSON vote is this person's own, which a sync sends
            # under their account (_send_votes). The picks the build follows are the verdict's. The
            # author building their own plan elsewhere keeps them as their own: the Library already
            # holds them as this account's votes (the view's ``confirmed``), so a sync sends none again.
            voter = plan_docs.PERSON if author == me else plan_docs.TEAMMATE + author
            c.executemany("INSERT INTO plan_votes (plan_id, decision_id, voter, option_id, rev, at)"
                          " VALUES (?,?,?,?,1,?)", [(vid, d, voter, o, now) for d, o in picks.items()])
            plan_docs.record_event(c, vid, f"built:{build.get('at')}", "built", me, now, rev=1, version=version)
            held = json.loads(c.execute("SELECT review FROM plan_shares WHERE plan_id=?", (vid,)).fetchone()[0])
            review = {**held, **{k: ownership.get(k) for k in ("owner", "assigned", "build")},
                      **{k: ownership[k] for k in ("moved", "last_move") if k in ownership}}
            if plan_parts.offered(ownership):
                review["parts"] = ownership["parts"]
            c.execute("UPDATE plan_shares SET review=? WHERE plan_id=?", (json.dumps(review, sort_keys=True), vid))
            follow_mark(db, c, vid, held, review, now)
            if not link:
                plans.settle_plan_offer(c, root_id)
            queued = _queue_linked(db, c, vid, root_id, ownership) if link else None
            if link:    # as _attach does
                plans._link_queued_milestones(db, c, root_id)
                if reply is not None:
                    reply.hold(db, vid, root_id)
        except BaseException:
            path.unlink(missing_ok=True)
            raise
    bus.publish(db, "visual.published", repo_root=repo_root, root_id=root_id, agent_id=root_id, visual=vid,
                rev=1)
    bus.publish_agent(db, "visual.plan_changed", root_id, visual=vid, rev=1)
    if queued is not None:
        _told(db, plans._row(db, vid), queued)
    return vid


def _link_share(db, c, plan_id: str, doc_id: str, owner: str, view: dict, org_id: str | None, *,
                remote_rev: int | None = None) -> None:
    """Link plan ``plan_id`` to Library document ``doc_id``, shared by account ``owner`` in ``org_id``,
    on ``c``, with the review state ``view`` answered. ``remote_rev``: the design revision this
    machine holds, when ``view["rev"]`` isn't one."""
    from brindle.pro import shared_docs

    c.execute("INSERT INTO plan_shares (plan_id, doc_id, owner, remote_rev, local_rev, org_id)"
              " VALUES (?,?,?,?,1,?)", (plan_id, doc_id, owner, view["rev"] if remote_rev is None else remote_rev, org_id))
    shared_docs._remember(db, plan_id, view, connection=c)


def _built_verdict(picks: dict[str, str], me: str, at: float, rev: int) -> dict:
    """The verdict of a Library revision built here: approved, following ``picks``."""
    return {"approved": True, "picks": picks, "comments": [], "note": None, "at": at, "rev": rev,
            "attachments": [], "answers": {}, "by": me, "via": VIA_BOARD}


def _insert_import(c, vid: str, doc_id: str, content: dict, title: str, root_id: str, repo_root: str, owner: str,
                   author: str, now: float, *, decision: dict | None = None, origin: Origin | None = None) -> None:
    from brindle import plan_docs

    answer = json.dumps({"option": "approve", "note": None, "at": now, "rev": 1}) if decision else None
    c.execute("INSERT INTO visuals (id, root_id, repo_root, by_agent, kind, title, rev, answer, read_rev,"
              " created_at, updated_at) VALUES (?,?,?,?,'plan',?,1,?,?,?,?)",
              (vid, root_id, repo_root, root_id, title, answer, int(decision is not None), now, now))
    c.execute("INSERT INTO plans (id, root_id, rev, markdown, decisions, split, ask, state, decision,"
              " created_at, updated_at, library_doc_id, origin, owner) VALUES (?,?,1,?,?,?,?,?,?,?,?,?,?,?)",
              (vid, root_id, content["markdown"], json.dumps(content["decisions"]), json.dumps(content["split"]),
               content["ask"], "approved" if decision else "open", json.dumps(decision) if decision else None,
               now, now, doc_id, json.dumps(origin) if origin else None, owner))
    plan_docs.insert_revision(c, vid, 1, author, IMPORT, content["lede"], content["sections"], content["markdown"],
                              content["decisions"], content["split"], content["ask"],
                              [s["id"] for s in content["sections"]], now, title=title)


def recover_draft(db, doc_id: str, view: dict, *, root_id: str, owner: str,
                  source_id: str | None = None, server_id: str | None = None, local: bool = False,
                  org_id: str | None = None, file_view: bool = False) -> str:
    """Restore Library text for a supervisor, without a Build or approval. A document the Library
    on brindle's servers holds is linked as a shared plan, so its reviewers still gate it: the next
    sync reads them. ``file_view``: ``view`` is the document's file, whose ``rev`` is no design
    revision, so that sync takes the design's head."""
    import secrets

    from brindle import bus, plan_docs, plans, visuals
    from brindle.redact import mask

    new = _content({"decisions": [], "split": [], **view})
    named = view.get("title")
    title = mask((named.strip() if isinstance(named, str) else "") or plans._title(new["markdown"]) or "Plan")
    title = title[:visuals.MAX_TITLE]
    vid, now = "v_" + secrets.token_hex(6), time.time()
    path = None
    try:
        with db.tx() as c:
            # Another find or a Library sync may have linked the original while we read its text.
            found = c.execute(
                "SELECT p.id FROM plans p LEFT JOIN plan_shares s ON s.plan_id=p.id "
                "WHERE p.id=? OR p.library_doc_id IN (?,?) OR s.doc_id IN (?,?) "
                "ORDER BY p.root_id=? DESC, p.created_at DESC",
                (source_id, doc_id, server_id, doc_id, server_id, root_id)).fetchone()
            if found:
                return found["id"]
            if current := plans.open_plan(db, root_id):
                raise ServiceError("open_plan", f"Session {root_id} already has an open plan {current['id']}.", 409)
            root = db.get_agent(root_id)
            ws = db.get_workspace(root.workspace_id) if root else None
            if ws is None:
                raise ServiceError("not_found", "the session to recover this plan in is gone", 404)
            path = visuals.page_path(ws.repo_root, root_id, vid, 1)
            visuals._private_dir(visuals.store_root(ws.repo_root))
            visuals._write_atomic(path, plans._page(title, new["markdown"]).encode("utf-8"))
            _insert_import(c, vid, doc_id, new, title, root_id, ws.repo_root, owner, plan_docs.PERSON, now)
            if held := server_id if local else doc_id:
                _link_share(db, c, vid, held, owner, view, org_id, remote_rev=0 if file_view else None)
            if not local:
                c.execute("INSERT INTO plan_library_saves (plan_id, owner, local_rev, remote_rev) VALUES (?,?,1,?)",
                          (vid, owner, view["rev"]))
    except BaseException:
        if path is not None:
            path.unlink(missing_ok=True)
        raise
    bus.publish(db, "visual.published", repo_root=ws.repo_root, root_id=root_id, agent_id=root_id, visual=vid, rev=1)
    bus.publish_agent(db, "visual.plan_changed", root_id, visual=vid, rev=1)
    return vid


# -- w6's helpers: the server hop, the import's local steps ---------------------------------

import json  # noqa: E402 - kept with the code that uses them, apart from the contract above
import logging  # noqa: E402
import threading  # noqa: E402
import time  # noqa: E402
from contextlib import contextmanager  # noqa: E402

log = logging.getLogger(__name__)

# A builder's supervisor's task until it is briefed: how a Build that stopped finds the
# supervisor it made for the document (one that holds no plan yet), and how the brief is sent
# once (it replaces this task, in the transaction that queues it).
BUILDER_TASK = "Build the Library plan {doc_id} from the board."
_build_locks: dict[tuple[str, str], threading.Lock] = {}
_build_locks_lock = threading.Lock()


@contextmanager
def _building(db, doc_id: str):
    """One Build of ``doc_id`` at a time on this database: a second press (another window) waits
    and then finds the first one's claim, supervisor and plan. Keyed by the database too, so
    two installations in one process (tests/e2e/test_plan_take_race.py) don't wait on each other,
    as two daemons never do."""
    with _build_locks_lock:
        lock = _build_locks.setdefault((str(getattr(db, "path", "")), doc_id), threading.Lock())
    with lock:
        yield


def _reply(block: dict, plan_id: str | None = None, session: str | None = None) -> dict:
    return {"ownership": block, "plan_id": plan_id, "session": session}


def _signed_out() -> ServiceError:
    return ServiceError("signed_out", "You're signed out of brindle. Sign in to use the Library.", 401)


def _call(method: str, path: str, body: dict | None = None, *, client=None, store=None,
          keys: dict | None = None) -> tuple[int, dict]:
    """``analysis_docs._call``, whose failures before an answer (no sign-in held or no Library on
    the plan: ``NotEntitled``; the sign-in busy; the network) are refused as the rest of the
    Library's actions refuse them (``routes_actions.upstream_error``), never a 500."""
    from brindle import keystore
    from brindle.daemon.routes_actions import upstream_error
    from brindle.pro import analysis_docs as ad
    from brindle.pro import auth

    try:
        return ad._call(method, path, body, client=client, store=store, keys=keys)
    except (RuntimeError, auth.AuthError, keystore.KeychainReadBlocked) as e:
        raise upstream_error(e) from e


def _server(action: str, doc_id: str, body: dict[str, Any] | None = None, *, client=None, store=None) -> dict:
    """``action`` sent to the server: the ownership block it answers with, as brindle reads it,
    or its refusal passed on (``refusal``). A refused sign-in is the sign-in layer's 401."""
    from pydantic import ValidationError

    from brindle.pro import analysis_docs as ad
    from brindle.service.dto import PlanOwnershipDTO

    req = request(action, doc_id, body)
    sent = dict(req["body"]) if req["body"] is not None else None
    # The repository key is an HMAC, which masking takes for a secret: sent beside the masked body
    # (as a share's first save sends it), or the Library refuses the owner's sync.
    keys = {"repo_key": sent.pop("repo_key")} if sent and sent.get("repo_key") else None
    status, resp = _call(req["method"], req["path"], sent, client=client, store=store, keys=keys)
    if status == 401:
        raise _signed_out()
    if status != 200:
        raise refusal(status, resp)
    try:
        return PlanOwnershipDTO.model_validate(resp.get("ownership")).to_json()
    except ValidationError as e:
        raise ServiceError("upstream", "The Library's answer couldn't be read.", 502) from e


def _read_design(doc_id: str, tail: str = "", *, client=None, store=None) -> dict:
    from brindle.pro import analysis_docs as ad

    status, resp = _call("GET", ad._doc_path(doc_id, f"/design{tail}"), client=client, store=store)
    if status == 401:
        raise _signed_out()
    if status != 200:
        raise refusal(status, resp)
    return resp


def _detail(doc_id: str, *, client=None, store=None) -> dict:
    """The document's detail (GET /analysis-docs/{id}): what the design's view never carries, the
    doc's ``title`` and the plan's ``repo_key`` (F2)."""
    from brindle.pro import analysis_docs as ad

    status, resp = _call("GET", ad._doc_path(doc_id), client=client, store=store)
    if status == 401:
        raise _signed_out()
    if status != 200:
        raise refusal(status, resp)
    return resp


def _approved_view(doc_id: str, rev: int, *, client=None, store=None) -> dict:
    """The design at revision ``rev``, the one on the card: the head, or that revision's text
    with the head's votes, author and repository key when the head has moved on. ``as_built`` is that
    revision's own."""
    view = _read_design(doc_id, client=client, store=store)
    if view.get("rev") == rev:
        return view
    old = _read_design(doc_id, f"/revisions/{rev}", client=client, store=store)
    votes = {d.get("id"): d.get("votes") for d in view.get("decisions") or [] if isinstance(d, dict)}
    decisions = [{**d, "votes": votes.get(d.get("id"))} for d in old.get("decisions") or [] if isinstance(d, dict)]
    return {**view, **{k: old[k] for k in ("lede", "sections", "split", "ask") if k in old},
            "decisions": decisions, "rev": rev,
            "as_built": any(isinstance(v, dict) and v.get("rev") == rev and v.get("as_built") is True
                            for v in view.get("versions") or [])}


def _imported(conn, doc_id: str, owner: str | None, rev: int) -> str | None:
    """The plan account ``owner`` imported here from revision ``rev`` of Library document
    ``doc_id`` that a Build may resume: still live (approved, or being revised after its Build,
    use case 25; never ``taken``, closed or cancelled) and held by a session not closed. No
    account, no match: another account's import is never handed back."""
    if not owner:
        return None
    row = conn.execute(
        "SELECT p.id FROM plans p JOIN plan_shares s ON s.plan_id=p.id JOIN agents a ON a.id=p.root_id"
        " WHERE json_extract(p.origin, '$.doc_id')=? AND json_extract(p.origin, '$.rev')=? AND s.owner=?"
        " AND p.state IN ('approved','open','redirected','writing') AND a.dismissed_at IS NULL"
        " ORDER BY p.created_at DESC LIMIT 1", (doc_id, rev, owner)).fetchone()
    return row["id"] if row else None


def _written_here(db, doc_id: str) -> bool:
    """Whether a live plan written on this machine (no ``origin``) links ``doc_id``: its own
    Build builds it (use case 19, w7), never a second, imported copy."""
    return db.conn.execute("SELECT 1 FROM plans p" + _LIVE_AUTHORED, (doc_id,)).fetchone() is not None


def _content(view: dict) -> dict:
    """The plan's text in ``view`` as brindle reads a Library revision (``shared_docs._readable``),
    or 422 ``unreadable``."""
    from brindle import plan_docs
    from brindle.pro import shared_docs

    content = view
    if not view.get("sections"):        # a view that gives the text as markdown
        lede, sections = plan_docs.from_markdown(view.get("markdown") or "")
        content = {**view, "lede": lede, "sections": sections}
    try:
        return shared_docs._readable(content)
    except RuntimeError as e:
        raise ServiceError("unreadable", str(e), 422) from e


def _held_versions(c, plan_id: str) -> dict[int, int | None]:
    """``{version: Library revision}`` of the versions this copy holds: the revision frozen for it, else
    the one its text was shared as (a version asked for before the share), else None."""
    return {r["version"]: r["library_rev"] for r in c.execute(
        "SELECT v.version, COALESCE(v.library_rev, m.remote_rev) AS library_rev FROM plan_versions v"
        " LEFT JOIN plan_shares s ON s.plan_id=v.plan_id"
        " LEFT JOIN plan_share_revs m ON m.plan_id=v.plan_id AND m.doc_id=s.doc_id AND m.local_rev=v.rev"
        " WHERE v.plan_id=?", (plan_id,))}


def library_numbered(c, plan_id: str, versions: Any = None) -> bool:
    """Whether the Library's approval numbers and history are plan ``plan_id``'s, over this copy's own:
    the one answer for numbering a version, listing them and opening one (``_history``)."""
    return _history(c, plan_id, versions)[0]


def _history(c, plan_id: str, versions: Any = None) -> tuple[bool, dict[int, int], set[int]]:
    """``(library_numbered, {version: revision} the Library lists, the versions only this copy has)``.

    The Library numbers the plan once it names a version of it, or when the plan's text came from there
    (imported or recovered) or it is or was with another holder. A version only this copy has is one
    whose text and number the Library doesn't name, numbered below the Library's latest: a number both
    have is the Library's, and one above would pass for the plan's latest version. ``versions``: the
    Library's list as just read, else as the last sync kept it."""
    from brindle.pro import shared_docs

    p = c.execute("SELECT s.review, p.origin IS NOT NULL OR p.state=? OR EXISTS"
                  " (SELECT 1 FROM plan_history_events e WHERE e.plan_id=p.id AND e.kind=?) OR EXISTS"
                  " (SELECT 1 FROM plan_revisions r WHERE r.plan_id=p.id AND r.rev=1 AND r.source=?) AS theirs"
                  " FROM plans p LEFT JOIN plan_shares s ON s.plan_id=p.id WHERE p.id=?",
                  (TAKEN, RETURNED, IMPORT, plan_id)).fetchone()
    if p is None:
        return False, {}, set()
    if versions is None:
        versions = _loads(p["review"]).get("versions")
    rows = shared_docs.numbered_versions(versions)
    listed = {v["version"]: v["rev"] for v in rows if v.get("state") != shared_docs.WITHDRAWN}
    if p["theirs"]:
        return True, listed, set()
    texts, numbers = {v["rev"] for v in rows}, {v["version"] for v in rows}      # withdrawn ones too
    return bool(rows), listed, {
        version for version, rev in _held_versions(c, plan_id).items()
        if rev not in texts and version not in numbers and (not listed or version < max(listed))}


def shown_versions(c, plan_id: str, local: list[dict], versions: Any = None) -> list[dict] | None:
    """The ``{version, rev}`` rows to list for plan ``plan_id`` over the Library's own list, or None
    when that list is whole. ``local``: this copy's rows, all there is to show unless
    ``library_numbered``. A copy with versions of its own gets both computers' in one list, each number
    once, as ``library_version`` opens it: the Library's (``rev`` is then the Library's), and this copy's
    where only it has that version."""
    numbered, listed, own = _history(c, plan_id, versions)
    if not numbered:
        return local
    if not own:
        return None
    return [{"version": version, "rev": rev} for version, rev in listed.items()] + [
        v for v in local if v["version"] in own]


def _sharer(repo: str):
    """``(client, store, entitlement)`` of one sign-in to read the Library with, as the plan's
    repository allows it (its air-gap setting applies before any credential is read)."""
    from brindle import airgap, config, keystore
    from brindle.daemon.routes_actions import upstream_error
    from brindle.pro import analysis_docs as ad
    from brindle.pro import auth

    config.load_repo_config(repo)
    try:
        client, store = (None, None) if airgap.enabled() else ad._session()
        return client, store, ad.require_entitlement(store)
    except (RuntimeError, auth.AuthError, keystore.KeychainReadBlocked) as e:
        raise upstream_error(e) from e


def library_version(db, p: dict, version: int, held: dict | None) -> dict | None:
    """Version ``version`` of plan ``p`` as the Library has it, unless this copy's own row ``held`` is that
    version: ``{rev, state, title}`` and its text (``_content``). None when ``held`` answers for it. One
    this copy doesn't hold, or numbered above all the last sync knew of (all of them, if it kept no list),
    is asked for: that number may have been approved on another computer since. Not one a private save
    from here gave the Library under that number, or a privately numbered version after a complete
    sync with a Library that does not support version numbers.

    A number the Library lists is only ever that version's own text: anything else is refused, never
    replaced by a local version of the same number. One withdrawn there isn't opened. It is asked for
    the account and org that shared the plan, while the document stands for this copy and that account
    wasn't refused, before and after."""
    from brindle.pro import shared_docs

    share = db.conn.execute("SELECT doc_id, review FROM plan_shares WHERE plan_id=? AND doc_id IS NOT NULL",
                            (p["id"],)).fetchone()
    if share is None:
        return None

    def numbers(view: dict) -> list[dict]:
        return shared_docs.numbered_versions(view.get("versions"))

    def listed(view: dict) -> dict[int, dict]:
        """The rows that name this version, by revision."""
        return {v["rev"]: v for v in numbers(view)
                if v["version"] == version and v.get("state") != shared_docs.WITHDRAWN}

    def withdrawn(view: dict) -> bool:
        """Whether this number, which ``view`` doesn't list, was withdrawn from another text, or the
        text held here as it was, and not asked for again since."""
        row = shared_docs.library_version(numbers(view), held_rev)
        return (row is not None and row.get("state") == shared_docs.WITHDRAWN
                or any(v["version"] == version and (v["rev"] != held_rev or v.get("state") == shared_docs.WITHDRAWN)
                       for v in numbers(view)))

    missing = ServiceError("not_found", f"this plan has no version {version}", 404)
    kept = _loads(share["review"])
    known, held_rev = set(listed(kept)), _held_versions(db.conn, p["id"]).get(version)
    if held is not None:
        from brindle import plans

        # A freeze after the last sync may already have a different number in the Library.
        # Only a private ask can rely on an older Library's complete, unnumbered response.
        if (held["library_rev"] is None and not any(k in kept for k in shared_docs.VERSION_KEYS)
                and type(kept.get("rev")) is int
                and plans._review_rows(kept) is not None and not library_numbered(db.conn, p["id"])):
            return None
        # The Library counts on from its highest number, withdrawn ones too, so it never gives out one it
        # passed by. With no list kept, it is asked: text frozen there may have another number.
        passed = version <= max((v["version"] for v in numbers(kept)), default=0)
        if not known and withdrawn(kept):
            raise missing
        # Saved there from here, under this very number, which the Library never gives another text.
        saved = db.conn.execute("SELECT 1 FROM plan_share_revs WHERE plan_id=? AND doc_id=? AND local_rev=?"
                                " AND version=?", (p["id"], share["doc_id"], held["rev"], version)).fetchone()
        # A share to an older Library keeps no number there: its text went from here, and no list has been
        # read since that could give this number to another one.
        unnumbered = (not any(k in kept for k in shared_docs.VERSION_KEYS) and not library_numbered(db.conn, p["id"])
                      and db.conn.execute(
                          "SELECT 1 FROM plan_share_revs m JOIN plan_library_saves s ON s.plan_id=m.plan_id"
                          " WHERE m.plan_id=? AND m.doc_id=? AND m.local_rev=? AND s.local_version IS NOT NULL"
                          " AND s.accepted_version IS NULL AND s.remote_rev IS NOT NULL",
                          (p["id"], share["doc_id"], held["rev"])).fetchone())
        if known == {held_rev} or not known and (passed or saved or unnumbered):
            return None
    unreadable = ServiceError("unreadable", f"the Library's version {version} can't be read here", 422)
    client, store, ent = _sharer(p["visual"]["repo_root"])

    def require_bound() -> None:
        row = shared_docs.plan_share_for_doc(db.conn, share["doc_id"], ent.sub, allow_retained=True)
        if row is None or row["plan_id"] != p["id"] or shared_docs._not_its_sharer(row, ent) is not None:
            raise missing

    require_bound()
    view = _read_design(share["doc_id"], client=client, store=store)
    rows = listed(view)
    if held is not None and (set(rows) == {held_rev} or not rows and not known and not withdrawn(view)):
        return None
    if not rows:
        raise missing
    if len(rows) > 1:
        raise unreadable
    [(rev, row)] = rows.items()
    text = _read_design(share["doc_id"], f"/revisions/{rev}", client=client, store=store)
    markdown = text.get("markdown")
    if text.get("rev", rev) != rev or not (text.get("sections") or isinstance(markdown, str) and markdown.strip()):
        raise unreadable
    content = _content(text)
    require_bound()
    current = version == view.get("latest_version") and row.get("state") in ("asking", "approved")
    title = text.get("title")
    return {**content, "rev": rev, "state": row["state"] if current else "archived",
            "title": shared_docs.mask(title) if isinstance(title, str) else None}


def _apply(db, doc_id: str, block: dict, *, asked: dict[str, int] | None = None, client=None, store=None) -> None:
    """The block, on the local copy of the plan that links ``doc_id``, if there is one (``asked``: of a
    move, the version of each copy here that a new Shipped mark is for, none for a copy it doesn't name,
    one linked since it was asked; None for an ownership read, whose mark is for the latest); and an
    import of a build this account holds resumed if its supervisor was made (``resume_import``,
    which never starts one)."""
    row = db.conn.execute("SELECT id FROM plans WHERE library_doc_id=? ORDER BY created_at DESC LIMIT 1",
                          (doc_id,)).fetchone()
    if row is not None:
        from brindle import plan_parts

        apply_ownership(db, row["id"], block, version=None if asked is None else asked.get(row["id"], 0))
        plan_parts.settle_now(db, row["id"], client=client, store=store)
    resume_import(db, doc_id, block, client=client, store=store)


def _author_picks(view: dict, decisions: list[dict], author: str) -> dict[str, str]:
    """``{decision: option}`` the author voted for on the revision ``view`` holds (F1)."""
    options = {d["id"]: {o["id"] for o in d["options"]} for d in decisions}
    picks = {}
    for d in view.get("decisions") or []:
        votes = d.get("votes") if isinstance(d, dict) else None
        if d.get("id") not in options or not isinstance(votes, dict):
            continue
        pick = next((o for o, subs in votes.items()
                     if o in options[d["id"]] and isinstance(subs, list) and author in subs), None)
        if pick is not None:
            picks[d["id"]] = pick
    return picks


def _account(client=None, store=None) -> tuple[str | None, str | None]:
    """``(account id, org id)`` of the account signed in now; Nones when it can't be read."""
    from brindle.pro import analysis_docs as ad

    try:
        _, store = ad._session(client, store)
        ent = ad.require_entitlement(store)
        return ent.sub, ent.org_id
    except Exception:  # noqa: BLE001 - no account: nothing to resume, no repository key, the org unknown
        return None, None


def repo_key_of(repo_root: str, org_id: str | None, *, client=None, store=None, keys=None) -> str | None:
    """The server's key for the repository checked out at ``repo_root``: the org key's HMAC of
    its identity (``orgkey.repo_identity``), as analysis-doc uploads send it. None without an
    identity or an org; ``orgkey.OrgKeyUnavailable`` when the org key can't be had. ``keys``:
    an ``OrgKeys`` to share across calls."""
    from brindle.pro.orgkey import OrgKeys, repo_identity

    if not org_id:
        return None
    try:
        identity = repo_identity(repo_root)
    except Exception:  # noqa: BLE001 - not a repository brindle can name: it can't be matched
        return None
    if not identity:
        return None
    return (keys or OrgKeys(store=store, client=client)).get(org_id).repo_key(identity)


def share_repo_key(p: dict, *, client=None, store=None) -> str | None:
    """The key of plan ``p``'s primary repository (its visual's), sent when it is shared (F2);
    None when it can't be had now (the share goes without it)."""
    repo_root = (p.get("visual") or {}).get("repo_root")
    if not repo_root:
        return None
    try:
        return repo_key_of(repo_root, _account(client, store)[1], client=client, store=store)
    except Exception:  # noqa: BLE001 - no org key right now
        return None


def _checkout(db, key: Any, org_id: str | None, *, roots: list[str] | None = None, client=None, store=None) -> str:
    """The checkout on this machine whose repository key is the plan's ``key``, else 409
    ``not_cloned``, before anything is claimed. ``roots``: only these, the repositories of the
    session being linked (None: any checkout, where a Build starts its session). When the org key
    can't be had, 503: brindle can't tell whether a checkout matches, so it doesn't say to clone."""
    from pathlib import Path

    from brindle.pro.orgkey import OrgKeys, OrgKeyUnavailable

    if isinstance(key, str) and key:
        keys = OrgKeys(store=store, client=client)      # one fetch of the org key, whatever the checkouts
        known = roots if roots is not None else sorted(
            r["repo_root"] for r in db.conn.execute("SELECT DISTINCT repo_root FROM workspaces"))
        for root in known:
            try:
                if Path(root).is_dir() and repo_key_of(root, org_id, client=client, store=store, keys=keys) == key:
                    return root
            except OrgKeyUnavailable as e:
                raise ServiceError("unavailable", "brindle couldn't read your org's key to find this plan's "
                                   "repository. Try again in a moment.", 503) from e
    raise ServiceError(NOT_CLONED, "Clone this plan's repository first.", 409)


def _builder(db, doc_id: str) -> str | None:
    """The supervisor an earlier Build of ``doc_id`` made and never gave a plan, if any."""
    row = db.conn.execute(
        "SELECT a.id FROM agents a WHERE a.parent_id IS NULL AND a.task=? AND a.dismissed_at IS NULL"
        " AND NOT EXISTS (SELECT 1 FROM plans p WHERE p.root_id=a.id) ORDER BY a.created_at DESC LIMIT 1",
        (BUILDER_TASK.format(doc_id=doc_id),)).fetchone()
    return row["id"] if row else None


def _start_session(db, repo_root: str, *, start: str | None = None) -> str:
    """A new supervisor session in its own worktree of ``repo_root``, its CLI launched behind
    the answer, with no first message: the session's root agent id. ``start``: the commit its
    branch starts at, else the default branch as just fetched."""
    from concurrent.futures import Future

    from brindle.service import sessions as svc

    at: Future[str] | None = None
    if start is not None:
        at = Future()
        at.set_result(start)
    got = svc.start(db, repo_root, choice="n", defer=True, fetched=at)
    if not isinstance(got, svc.Started):
        raise ServiceError("conflict", "a session to build this plan in couldn't be started", 409)
    return got.agent.id


def _start_builder(db, doc_id: str, repo_root: str) -> str:
    root = _start_session(db, repo_root)
    db.update_agent(root, task=BUILDER_TASK.format(doc_id=doc_id))
    return root


def _stop_builder(db, root_id: str) -> None:
    from brindle import agents

    try:
        agents.close(db, root_id)
    except Exception:  # noqa: BLE001 - its row stays, holding no plan: the next Build finds and uses it
        log.warning("brindle: couldn't stop supervisor %s after its plan's import failed", root_id, exc_info=True)


def _brief_text(db, p: dict, doc_id: str, block: dict) -> str:
    from brindle import plan_parts, plans

    last = block.get("last_release") or {}
    done = [w for w in last.get("done") or [] if isinstance(w, str)]
    branches = [b for b in last.get("branches") or [] if isinstance(b, dict) and b.get("worker")]
    author = (block.get("author") or {}).get("name") or "a teammate"
    todo = [w["id"] for w in p["split"] if w["id"] not in done]
    mine = plan_parts.held(block, _share_owner(db, p["id"]))
    if mine is not None:        # only this builder's parts, whoever has the rest
        states = plan_parts.items(block)
        todo = [i for i in todo if i in mine and states[i].get("state") != "merged"]
        branches = [b for b in branches if b["worker"] in todo]
    lines = [f"You are building plan {p['id']} (\"{_title_of(db, p)}\"), written by {author} and approved in the "
             f"Library (document {doc_id}); the person pressed Build on the board, so this machine builds it.",
             plans.build_instructions(p["id"]),
             "It was written against an earlier commit: update your base branch before implementation.",
             "Assign each worker of its split as a linked task, plan_worker=\"" + p["id"] + ":<worker id>\": "
             + (", ".join(todo) if todo else "none is left") + "."]
    if mine is not None:
        lines.append("The person took only those parts: teammates build the others on their own machines, so never "
                     "assign or start another part. A part that comes after a teammate's starts once theirs is merged; "
                     "brindle merges their code into your session branch first, so keep that branch committed.")
    if done:
        lines.append("Already merged by the previous builder, so don't assign them again: " + ", ".join(done) + ".")
    for b in branches:
        lines.append(f"Worker {b['worker']} was left unfinished on branch {b.get('name')}: "
                     + ("carry on from it." if b.get("pushed") else "it was never pushed, so start that worker fresh."))
    return "\n".join(lines)


def _title_of(db, p: dict) -> str:
    row = db.conn.execute("SELECT title FROM visuals WHERE id=?", (p["id"],)).fetchone()
    return row["title"] if row else "Plan"


def _brief(db, plan_id: str, doc_id: str, block: dict, *, reply=None) -> None:
    """The builder's supervisor's first message, once: queued in the transaction that replaces
    its task (``BUILDER_TASK``) with it, so a Build pressed again never sends it twice."""
    from brindle import agents, bus, plans

    p = plans._row(db, plan_id)
    root = p["root_id"]
    text = _brief_text(db, p, doc_id, block)
    queued = None
    with db.tx() as c:
        if c.execute("UPDATE agents SET task=? WHERE id=? AND task=?",
                     (text, root, BUILDER_TASK.format(doc_id=doc_id))).rowcount == 1:
            queued = plans._queue_message(c, root, text, plan_id=plan_id)
            if reply is not None:
                reply.hold(db, plan_id, root)   # what it assigns waits for the reply to be written
    if queued is None:
        return
    bus.publish_agent(db, "message.queued", root, message_id=queued, sender_id=None)
    try:
        agents.flush(db, root)
    except Exception:  # noqa: BLE001 - it stays queued: the supervisor gets it at its first turn
        log.warning("brindle: couldn't brief %s on plan %s now; it stays queued", root, plan_id, exc_info=True)


# -- w7: a copy this machine no longer owns, giving up a build, the owner's first sync -------

# The ownership block's fields a share keeps in plan_shares.review, beside the review state.
OWNERSHIP_KEYS = ("owner", "assigned", "build", "last_release", "awaiting_owner_sync", "moved", "last_move", "parts")
# plans.state of a copy a change of owner takes away: in review, approved, or building.
LIVE = ("open", "redirected", "approved")
# plan_history_events of a copy taken (event_key taken:<since>:<the state it left>, which is
# the state it comes back to), and of a copy handed back (returned:<since>).
TAKEN_KEY, PASSED, RELEASED, RETURNED = "taken:", "passed", "released", "returned"
RUNNING = ("working", "in review")      # plans._task_state of a worker a Release must stop first


def _loads(text: Any) -> dict:
    try:
        got = json.loads(text or "{}")
    except ValueError:
        return {}
    return got if isinstance(got, dict) else {}


def _owner_id(block: dict) -> str | None:
    owner = block.get("owner")
    sub = owner.get("id") if isinstance(owner, dict) else None
    return sub if isinstance(sub, str) and sub else None


def _share_owner(db, plan_id: str) -> str | None:
    row = db.conn.execute("SELECT owner FROM plan_shares WHERE plan_id=?", (plan_id,)).fetchone()
    return row["owner"] if row else None


def _local(db, doc_id: str) -> str | None:
    """The local copy of the plan that links ``doc_id``, if any: the one that builds the claimed
    version, else the newest."""
    from brindle import plan_progress

    states = tuple(plan_progress.BUILDING)
    row = db.conn.execute(
        "SELECT p.id FROM plans p WHERE p.library_doc_id=? ORDER BY EXISTS (SELECT 1 FROM plan_shares s"
        " JOIN plan_versions v ON v.plan_id=s.plan_id WHERE s.plan_id=p.id"
        f" AND v.state IN ({','.join('?' * len(states))})"
        " AND v.library_rev=json_extract(s.review, '$.build.rev')) DESC, p.created_at DESC LIMIT 1",
        (doc_id, *states)).fetchone()
    return row["id"] if row else None


def share_account(db, doc_id: str) -> tuple[str, str] | None:
    """``(account, org)`` of the share of the local copy linking ``doc_id``: the account that shared
    it and the org it was shared from, whose members an assign's ``members`` names; None with no
    local copy or no org recorded."""
    pid = _local(db, doc_id)
    row = db.conn.execute("SELECT owner, org_id FROM plan_shares WHERE plan_id=?", (pid,)).fetchone() if pid else None
    return (row["owner"], row["org_id"]) if row is not None and row["org_id"] else None


def _retained_build(db, plan_id: str, state: str) -> bool:
    """Closing a draft on session removal does not give up its paused build."""
    from brindle import plan_progress

    return state == "closed" and any(v["state"] in plan_progress.BUILDING for v in db.plan_versions(plan_id))


def _holds_build(db, plan_id: str) -> bool:
    """Whether this machine holds plan ``plan_id``'s build: its share's account is the stored
    claim's builder, and the copy is still live and builds a version. A build split between people is
    its plan's owner's to give up, whoever holds its parts."""
    from brindle import plan_parts, plan_progress

    row = db.conn.execute("SELECT s.owner, s.review, p.state FROM plan_shares s JOIN plans p ON p.id=s.plan_id"
                          " WHERE s.plan_id=?", (plan_id,)).fetchone()
    if row is None or (row["state"] not in LIVE and not _retained_build(db, plan_id, row["state"])):
        return False
    review = _loads(row["review"])
    split = plan_parts.held(review, row["owner"]) is not None
    holder = _owner_id(review) if split else plan_progress.builder_of(review)
    return (holder == row["owner"] and plan_progress.claim_of(review) is not None
            and plan_progress.building(db, plan_id) is not None)


def _synced_first(db, doc_id: str, *, client=None, store=None) -> str | None:
    """The local shared copy, synced by its owner first (``sync_owner``) while the
    stored block says it awaits that sync and this account owns it."""
    pid = _local(db, doc_id)
    if pid is None:
        return None
    row = db.conn.execute("SELECT owner, review FROM plan_shares WHERE plan_id=?", (pid,)).fetchone()
    if row is None:
        return None
    review = _loads(row["review"])
    if review.get("awaiting_owner_sync") is True and _owner_id(review) == row["owner"]:
        sync_owner(db, pid, client=client, store=store)
    return pid


def _refuse_secret_note(note: Any) -> None:
    from brindle import visuals

    if isinstance(note, str):
        visuals._refuse_secrets([("your note", note)])


def inherited_done(db, plan_id: str, split: list[dict]) -> set[str]:
    """The workers of ``split`` (a split of imported plan ``plan_id``) doing the work the builder
    before this one merged (``Origin.done``, ``follow_work``); none for a plan written here."""
    row = db.conn.execute("SELECT origin FROM plans WHERE id=?", (plan_id,)).fetchone()
    done = _loads(row["origin"]).get("done") if row else None
    return follow_work(db, plan_id, done, split) if isinstance(done, list) else set()


def _work_key(w: dict) -> tuple:
    """What a split worker's work is, whatever its id: its title, files and test."""
    files = w.get("files") if isinstance(w.get("files"), list) else []
    title, test = w.get("title"), w.get("test")
    return (title.strip() if isinstance(title, str) else "", tuple(sorted(f for f in files if isinstance(f, str))),
            test.strip() if isinstance(test, str) else "")


def _imported_split(db, plan_id: str) -> dict[str, dict]:
    """The workers, by id, of the split imported plan ``plan_id`` was imported with."""
    row = db.conn.execute("SELECT split FROM plan_revisions WHERE plan_id=? AND source=? ORDER BY rev LIMIT 1",
                          (plan_id, IMPORT)).fetchone()
    return {w["id"]: w for w in (json.loads(row["split"]) if row else []) if isinstance(w, dict)}


def keep_inherited(db, plan_id: str, split: list[dict]) -> tuple[list[dict], list[str]]:
    """``split``, a revision's split of plan ``plan_id``, with the work a previous builder merged
    (``Origin.done``) kept as that builder merged it, and the ids kept. That work is history: a
    revision that drops a merged worker, or changes its title, files or test, would show it
    unfinished (``follow_work`` knows work by those), so the worker is carried in unchanged, in
    place of a worker of the revision with its id, or else first; work of the revision under
    another id stays beside it. None for a plan written here."""
    row = db.conn.execute("SELECT origin FROM plans WHERE id=?", (plan_id,)).fetchone()
    done = _loads(row["origin"]).get("done") if row else None
    if not isinstance(done, list) or not done:
        return split, []
    imported = _imported_split(db, plan_id)
    keys = {_work_key(w) for w in split}
    kept = {i: imported[i] for i in dict.fromkeys(done)
            if isinstance(i, str) and i in imported and _work_key(imported[i]) not in keys}
    if not kept:
        return split, []

    def unchanged(w: dict, before: set[str]) -> dict:
        files, after = w.get("files"), w.get("after")
        return {"id": w["id"], "title": w.get("title") or w["id"],
                "after": [a for a in after if a in before] if isinstance(after, list) else [],
                "files": [f for f in files if isinstance(f, str)] if isinstance(files, list) else [],
                "test": w.get("test") if isinstance(w.get("test"), str) else None}

    ids = {w["id"] for w in split}
    out: list[dict] = []
    for w in kept.values():
        if w["id"] not in ids:
            out.append(unchanged(w, {x["id"] for x in out}))
    for w in split:
        out.append(unchanged(kept[w["id"]], {x["id"] for x in out}) if w["id"] in kept else w)
    return out, list(kept)


def follow_work(db, plan_id: str, ids: Any, split: list[dict]) -> set[str]:
    """The ids, in ``split``, of the work that workers ``ids`` of imported plan ``plan_id`` name in
    the split it was imported with (the Library revision a previous builder's ``done`` is about):
    a revision here may give that work another id, or reuse its id for other work. The work is
    the worker's title, files and test (``_work_key``); an id the imported split doesn't have is
    matched by itself."""
    imported = _imported_split(db, plan_id)
    out: set[str] = set()
    for i in ids or []:
        if not isinstance(i, str):
            continue
        if i not in imported:
            out |= {i} & {w["id"] for w in split}
            continue
        key = _work_key(imported[i])
        same = [w["id"] for w in split if w["id"] not in out and _work_key(w) == key]
        if same:
            out.add(i if i in same else same[0])
    return out


def card_tasks(db, doc_id: str) -> list[dict] | None:
    progress = card_progress(db, doc_id)
    return progress["tasks"] if progress is not None else None


def card_progress(db, doc_id: str) -> dict | None:
    """The tasks the Library card of doc ``doc_id`` shows from this machine (``plans.doc_tasks``),
    or None, so the card follows the Library's ownership block, for a copy that has changed hands
    (``TAKEN``): a build released from here goes back to Approved for the person who released it,
    as for everyone else. The copy keeps its own record of what merged (its board, its reader)."""
    from brindle import identity_lock, plans
    from brindle.pro import shared_docs

    share = shared_docs.plan_share_for_doc(db.conn, doc_id, shared_docs.account())
    if share is None:
        return None
    p = plans._row(db, share["plan_id"])
    if identity_lock.locked_by(p["root_id"]):
        return None
    return plans.library_progress(db, p)


def with_handover(db, p: dict, board: list[dict]) -> list[dict]:
    """``plans._board``'s cards as a build handed from one builder to the next has them, for the
    card, the reader and the progress the Library reads Building and Shipped from
    (``plan_progress.body``): each worker the previous builder merged (``inherited_done``) is
    merged while no task of this build is linked to it; a worker whose task a release stopped to
    hand the build on (``plan_task_work.handed_on``) is queued, unfinished, not cancelled: the
    Library ships a build once every worker is merged or cancelled, and this one's work goes on
    with the next builder."""
    done = inherited_done(db, p["id"], board)
    handed = {r["worker_id"]: r["handed_on"] for r in db.conn.execute(
        "SELECT worker_id, handed_on FROM plan_task_work WHERE plan_id=? AND handed_on IS NOT NULL", (p["id"],))}
    out = []
    for w in board:
        if w["id"] in done and not w.get("task_id"):
            w = dict(w, state="merged")
        elif w.get("state") == "cancelled" and w.get("task_id") and handed.get(w["id"]) == w["task_id"]:
            w = dict(w, state="queued")
        out.append(w)
    return out


def _work(db, p: dict) -> list[dict]:
    """Each worker of the built split, including direct completion records."""
    from brindle import plan_progress, plans

    built = plan_progress._built_plan(db, p)
    completed = plans.direct_completion_records(db, built)
    out = []
    for w in built["split"]:
        if w["id"] in completed:
            out.append({"id": w["id"], "task": None, "state": "merged", "completion": completed[w["id"]]})
            continue
        link = db.conn.execute("SELECT task_id FROM plan_tasks WHERE plan_id=? AND worker_id=?",
                               (p["id"], w["id"])).fetchone()
        task = db.get_task(link["task_id"]) if link else None
        out.append({"id": w["id"], "task": task, "state": plans._task_state(db, task) if task else "queued"})
    return out


# The work-in-progress commit a release makes of a stopped worker's uncommitted edits: its subject
# starts with WIP_SUBJECT and its message ends with the WIP_TRAILER line, so it is told apart from
# any commit the worker made itself.
WIP_SUBJECT = "brindle: work in progress, saved when its build was released"
WIP_TRAILER = "Brindle-Work-In-Progress: release"
SAVED, TRASHED = "saved", "trashed"     # what became of a stopped worker's uncommitted edits


def _worker_ws(db, task):
    """The worktree ``task``'s worker works in, its own (not its supervisor's checkout), or None."""
    agent = db.get_agent(task.agent_id) if task.state == "started" and task.agent_id else None
    ws = db.get_workspace(agent.workspace_id) if agent else None
    return ws if ws is not None and ws.id != task.caller_ws_id and ws.kind != "main" else None


def _save_wip(ws) -> bool:
    """Commit everything uncommitted in ``ws``'s worktree (untracked files too, ignored ones and
    brindle's own bookkeeping not: the deletion of a claimed ``.brindle/goals.md``, while an edit to
    it is the worker's) as one work-in-progress commit on its branch. False when it can't be made
    (a commit hook refused it)."""
    from brindle import git

    try:
        claimed = any(git._bookkeeping(line) for line in git.run(
            ["status", "--porcelain", "--", git.CLAIMED_SEED], ws.path).stdout.splitlines())
        git.run(["add", "-A", "--", ".", *([f":(exclude){git.CLAIMED_SEED}"] if claimed else [])], ws.path)
        git.run([*git.identity_args(ws.path), "commit", "-q", "-m", WIP_SUBJECT, "-m", WIP_TRAILER], ws.path)
        return True
    except git.GitError:
        log.warning("brindle: couldn't commit %s's work in progress; it goes to the trash", ws.branch, exc_info=True)
        return False


def _leave(db, ws, left: list[str], why: BaseException) -> None:
    """Worker workspace ``ws``'s worktree couldn't be removed (``why``: something is in it, a
    shell the person has open there, say), which never refuses a release: its service containers
    are stopped now, since only a removal finds them by the workspace (``services.down``), then the
    stopped worker's record goes as a removal's would (``workspaces._forget``), so it reads as
    stopped, and the folder stays, never forced, for the person, ``brindle clean`` or, once its
    branch merges, the hourly sweep. Its path goes in ``left``, which the release's reply names.
    A record that can't go either (a goal that can't be archived) refuses the release as before,
    409 ``kept``: the worker is stopped, and a later release finds it so."""
    from brindle import services, workspaces

    log.info("brindle: releasing without removing %s's worktree %s: %s", ws.branch, ws.path, why)
    try:
        services.down(ws)
    except Exception:  # noqa: BLE001 - docker gone or refusing: the folder is left either way
        log.warning("brindle: couldn't stop %s's service containers", ws.branch, exc_info=True)
    try:
        workspaces._forget(db, ws, workspaces.Removed(False, f"worktree {ws.path} left: {why}", None))
    except Exception as e:  # noqa: BLE001 - kept, as an unforced removal refused it
        raise ServiceError("kept", str(why), 409) from e
    left.append(ws.path)


def _stop(db, task, left: list[str]) -> tuple[str, str | None] | None:
    """Stop one running worker for a release, its branch kept: read again first, so a worker that
    ended meanwhile is left alone. Its uncommitted edits are never a reason to refuse, nor lost: its
    agents are stopped first (nothing writes there any more), then the worktree is read and what is
    uncommitted is committed on its branch (``_save_wip``: ``SAVED``). If that commit can't be made,
    or something is still uncommitted after it (a submodule's content, a file a hook wrote), the
    rest is moved to the trash with the worktree as a forced removal does (``TRASHED``). Then the
    workspace goes (``plans._remove_started``), its branch staying. A worktree that can't be
    removed is left (``_leave``, its path added to ``left``): stopping the worker, keeping its work
    and its branch is the release, removing the folder only cleanup. Returns None when its edits
    needed neither, else the outcome with the id of the trash entry they went to (``TRASHED``
    only, and None where the trash couldn't take the folder)."""
    from brindle import agents, git, plans, workspaces

    task = db.get_task(task.id)
    if task is None or plans._task_state(db, task) not in RUNNING:
        return None
    ws = _worker_ws(db, task)
    if ws is None:
        plans._remove_started(db, task)         # its own refusals for a worker with no worktree of its own
        return None
    for a in db.list_agents(ws.id):
        if agents.is_alive(a):
            agents._stop(db, a)
    outcome = None
    if _git_says(git.dirty_files, ws.path):     # read once its worker is stopped
        outcome = SAVED if _save_wip(ws) else TRASHED
        if outcome == SAVED and _git_says(git.dirty_files, ws.path):
            outcome = TRASHED                   # what the commit left: unforced removal would refuse it
    if outcome != TRASHED:
        try:
            plans._remove_started(db, task)
        except ServiceError as e:
            if e.code != "kept":
                raise
            _leave(db, ws, left, e)
        return (outcome, None) if outcome else None
    try:
        removed = workspaces.remove(db, ws, force=True)
    except workspaces.WorkspaceError as e:
        _leave(db, ws, left, e)
        return None     # what couldn't be committed is still in the worktree left, not trashed
    return outcome, removed.trash_entry


def _where(ws) -> str:
    from pathlib import Path

    return ws.path if Path(ws.path).is_dir() else ws.repo_root


def _git_says(ask, *args) -> bool:
    """A git read's answer; False when git can't give one, which is the safe side here: work
    not known to be on the remote is recorded unfinished, never done."""
    from brindle import git

    try:
        return bool(ask(*args))
    except git.GitError:
        return False


def _on_remote(where: str, branches: tuple[str | None, ...], sha: str) -> bool:
    """Whether commit ``sha`` has reached the remote: on the pushed session branch, or on its
    base there (its PR landed), as the remote-tracking refs say (F4)."""
    from brindle import git

    return any(_git_says(git.remote_branch_exists, where, b)
               and _git_says(git.is_ancestor, where, sha, f"refs/remotes/origin/{b}")
               for b in dict.fromkeys(branches) if b)


def _branch_of(db, task, kept: str | None = None) -> str | None:
    """The branch ``task``'s worker works on: the one it was given, else its workspace's (made
    at its launch), else the one kept for it (``plan_task_work``) once its workspace is gone."""
    if task.branch:
        return task.branch
    agent = db.get_agent(task.agent_id) if task.agent_id else None
    ws = db.get_workspace(agent.workspace_id) if agent else None
    return ws.branch if ws and ws.id != task.caller_ws_id else kept


def _kept(db, plan_id: str) -> dict[str, dict]:
    """What plan ``plan_id``'s workers left that outlives their workspaces, by worker:
    ``{branch, landed}`` (``plan_task_work``)."""
    return {r["worker_id"]: {"branch": r["branch"], "landed": r["landed"]} for r in db.conn.execute(
        "SELECT worker_id, branch, landed FROM plan_task_work WHERE plan_id=?", (plan_id,))}


def _keep(db, plan_id: str, worker_id: str, *, branch: str | None = None, landed: str | None = None,
          handed_on: str | None = None) -> None:
    """Keep a plan worker's branch, or the commit its merge landed at, past its workspace; and
    ``handed_on``, the id of its task a release is stopping to hand the build on."""
    if branch is None and landed is None and handed_on is None:
        return
    with db.tx() as c:
        c.execute("INSERT INTO plan_task_work (plan_id, worker_id, branch, landed, handed_on) VALUES (?,?,?,?,?)"
                  " ON CONFLICT(plan_id, worker_id) DO UPDATE SET branch=COALESCE(excluded.branch, branch),"
                  " landed=COALESCE(excluded.landed, landed), handed_on=COALESCE(excluded.handed_on, handed_on)",
                  (plan_id, worker_id, branch, landed, handed_on))


def keep_work(db, ws, landed: str | None = None) -> None:
    """What workspace ``ws`` leaves for each plan worker whose task its worker ran, kept past
    the workspace (F4): its branch, whenever the workspace goes (``workspaces.remove``: a Stop,
    a cleanup after merging), and ``landed``, the commit its merge landed at on the session
    branch (``workspaces.merge_back``; a squash merge's own commit, not the branch's tip), so
    a build given up still names the branch and counts the worker done once ``landed`` is on
    the remote. Never raises: the merge or removal stands."""
    try:
        # Any agent of the workspace: a worker handed over to another provider leaves its task on the new agent.
        ids = [a.id for a in db.list_agents(ws.id)]
        if not ids or ws.kind == "main":
            return
        for r in db.conn.execute("SELECT pt.plan_id, pt.worker_id FROM plan_tasks pt JOIN tasks t ON t.id=pt.task_id"
                                 f" WHERE t.agent_id IN ({','.join('?' * len(ids))})", ids).fetchall():
            _keep(db, r["plan_id"], r["worker_id"], branch=ws.branch, landed=landed)
    except Exception:  # noqa: BLE001 - a build given up then counts this worker unfinished, never done
        log.warning("brindle: couldn't keep what %s leaves for its plan", ws.branch, exc_info=True)


def _pushed(where: str, branch: str) -> bool:
    """Whether ``branch`` is on the remote with its local tip, if it has one here."""
    from brindle import git

    if not _git_says(git.remote_branch_exists, where, branch):
        return False
    return not _git_says(git.branch_exists, where, branch) or _git_says(
        git.is_ancestor, where, f"refs/heads/{branch}", f"refs/remotes/origin/{branch}")


def _merges(db, p: dict, where: str | None, remote_branches: tuple[str | None, ...],
            work: list[dict]) -> tuple[set[str], list[tuple[dict, str | None]]]:
    """Return ``(done, unpushed)`` for merged work based on whether its commit reached
    the remote. Direct completions without a recorded commit are handed on unfinished.
    Worker merges use the saved merge commit or the merged tip for older records."""
    kept = _kept(db, p["id"])
    done, unpushed = set(), []
    for w in work:
        if w["state"] != "merged":
            continue
        task = w["task"]
        if task is None:
            sha = w["completion"]["landed"]
            if not sha:
                continue
        else:
            sha = (kept.get(w["id"]) or {}).get("landed")
            if not sha:
                agent = db.get_agent(task.agent_id) if task.agent_id else None
                sha = db.merged_sha(agent.workspace_id) if agent else None
        if sha and where and _on_remote(where, remote_branches, sha):
            done.add(w["id"])
        else:
            unpushed.append((w, sha))
    return done, unpushed


def _branches(db, p: dict, where: str | None, work: list[dict], unfinished: set[str]) -> list[dict]:
    """``{worker, name, pushed}`` of each worker left unfinished with a branch: started and not
    merged (its branch still here or on the remote), or merged but not on the remote
    (``unfinished``). Each name found is kept (``plan_task_work``) for a Release repeated after
    its workspace is gone."""
    from brindle import git

    kept, out = _kept(db, p["id"]), []
    for w in work:
        task = w["task"]
        if task is None or task.state == "pending" or (w["state"] == "merged" and w["id"] not in unfinished):
            continue
        name = _branch_of(db, task, (kept.get(w["id"]) or {}).get("branch"))
        if not name:
            continue
        _keep(db, p["id"], w["id"], branch=name)
        if w["state"] == "merged" or (where and (_git_says(git.branch_exists, where, name) or _git_says(
                git.remote_branch_exists, where, name))):
            out.append({"worker": w["id"], "name": name, "pushed": bool(where and _pushed(where, name))})
    return out


def _library_may_show_running(db, plan_id: str) -> bool:
    """Whether the Library may hold a progress report of this claim with a worker working or in
    review: the last one it took (``plan_progress.sent``), or the last one tried whose answer never
    came (``owed`` failed: it may have landed). One it never heard of can't make it refuse."""
    from brindle import plan_progress

    share = plan_progress._share(db, plan_id)
    claim = plan_progress.claim_of(share[1]) if share else None
    row = plan_progress._row(db, plan_id, claim) if claim is not None else None
    if row is None or row["stopped"]:
        return False
    reports = [row["sent"], row["tried"] if row["owed"] == plan_progress.FAILED else None]
    return any(isinstance(w, dict) and w.get("state") in RUNNING
               for text in reports if text for w in _loads(text).get("workers") or ())


def _report_first(db, plan_id: str, stopped: bool, *, client=None, store=None) -> None:
    """Before a build is given up: the progress report the sync sends (``plan_progress.publish_progress``,
    its body and route), with the states the workers are in now, when workers were just stopped or the
    Library may still hold one running (``_library_may_show_running``), since it refuses the release
    (409 ``task_running``) while its last report shows one. A report that doesn't land refuses the
    release here (503 ``progress_unsent``), nothing sent; releasing again reports and releases. When the
    Library refused this claim's progress for good (403: not the current build) or refused this body
    (422, ``plan_progress.REFUSED``: sending it again gets the same answer, so a 503 would refuse
    every release after it), the release goes on and the server answers it for itself: a repeat of a
    release that landed is answered as one, and a release it refuses (409 ``task_running`` while the
    last report it took shows a worker running) is a definite refusal, the stopped workers handed back.
    So that the last report it took doesn't keep a worker running for good, a refused body is followed
    by the smallest one it must take, the ids of that last report with their states now
    (``plan_progress.publish_stopped``); one of those that doesn't land refuses the release as above."""
    from brindle import plan_progress

    if not stopped and not _library_may_show_running(db, plan_id):
        return
    if plan_progress.publish_progress(db, plan_id, giving_up=True, client=client, store=store):
        return
    share = plan_progress._share(db, plan_id)
    claim = plan_progress.claim_of(share[1]) if share else None
    row = plan_progress._row(db, plan_id, claim) if claim is not None else None
    if row is not None and not row["stopped"] and row["owed"] == plan_progress.REFUSED:
        if plan_progress.publish_stopped(db, plan_id, client=client, store=store):
            return
        row = plan_progress._row(db, plan_id, claim)
    if row is not None and (row["stopped"] or row["owed"] == plan_progress.REFUSED):
        return
    raise ServiceError(PROGRESS_UNSENT, "The workers are stopped, but brindle couldn't tell the Library, so the "
                       "plan wasn't released. Try again in a moment.", 503)


def _still_running() -> ServiceError:
    return ServiceError(TASK_RUNNING, "A worker of this build is still running: stop it first, or let it finish.",
                        409)


def _refuse_known(review: dict, action: str, body: dict, members: Collection[str] | None) -> None:
    """The server's refusals this machine can already tell before a build is given up, so nothing is
    stopped for a request it would refuse: an ``expected_owner`` that is not the owner of the block
    stored here (409 ``conflict``; sent without the block, which the card reads again), and an
    assignee who is not among ``members`` (404 ``not_found``). What isn't known (no block stored, no
    directory held) refuses nothing: the server decides."""
    expected = body.get("expected_owner")
    if expected is not None and "owner" in review and expected != (_owner_id(review) or UNOWNED):
        raise ServiceError(CONFLICT, "This plan changed hands since you read it.", 409)
    if action == ASSIGN and members is not None and body.get("to") not in members:
        raise ServiceError(NOT_FOUND, "They aren't a member of this plan's org, so it can't be assigned to them.",
                           404)


OURS, MOVED, UNKNOWN = "ours", "moved", "unknown"   # _earlier_press: whose the plan is now


def _earlier_press(db, p: dict, share, *, client=None, store=None) -> tuple[str, dict | None]:
    """Before a refusal on this machine (``_refuse_known``) is told as the build still being here: whether
    an earlier press's release or assign, whose stopped workers are still handed on, reached the Library
    after all, its reply lost. ``(MOVED, block)`` when the plan is no longer this account's: the block
    stored here (``share``'s review) says so, or else the design's block read from the server; ``(OURS,
    None)`` when it still is, or no worker is handed on (nothing to tell, so nothing is read);
    ``(UNKNOWN, None)`` when the server can't be read or its answer carries no block."""
    if not _stopped_to_hand_on(db, p):
        return OURS, None
    stored = _loads(share["review"])
    if "owner" in stored and _owner_id(stored) != share["owner"]:
        return MOVED, stored
    try:
        block = _read_design(share["doc_id"], client=client, store=store).get("ownership")
    except Exception:  # noqa: BLE001 - offline, signed out: whether it landed can't be told
        log.info("brindle: couldn't read whether plan %s changed hands", p["id"], exc_info=True)
        return UNKNOWN, None
    if not isinstance(block, dict) or "owner" not in block:
        return UNKNOWN, None
    return (OURS, None) if _owner_id(block) == share["owner"] else (MOVED, block)


def _landed(block: dict, account: str, action: str, body: dict) -> bool:
    """Whether ``block`` shows the action already in place, as the server tells a repeat: this account's own
    release of a plan nobody owns, or a plan the assignee owns."""
    if action == ASSIGN:
        return _owner_id(block) == body.get("to")
    last = block.get("last_release")
    by = last.get("by") if isinstance(last, dict) else None
    return not _owner_id(block) and not block.get("build") and isinstance(by, dict) and by.get("id") == account


def _refuse_moved(stored: dict, block: dict, account: str, action: str) -> None:
    """The server's refusals that ``block``, just read, tells and the block ``stored`` here could not: the
    build is no longer this account's, or was claimed again at the same version (built on another computer);
    it shipped; or a newer version waits for approval (``can.release``, which running workers don't change).
    Of a build split between people: the plan is no longer this account's, or a teammate's part runs."""
    from brindle import plan_parts, plan_progress

    before, now = stored.get("build") or {}, block.get("build") or {}
    mine = plan_parts.held(block, account)
    if mine is not None and any(i not in mine and item.get("state") in RUNNING
                                for i, item in plan_parts.items(block).items()):
        raise _still_running()
    if (_owner_id(block) if mine is not None else plan_progress.builder_of(block)) != account or (
            now.get("rev") == before.get("rev") and now.get("at") != before.get("at")):
        raise ServiceError(CONFLICT, "This plan changed hands since you read it.", 409)
    if _marked_shipped(block):
        raise ServiceError(SHIPPED, "This plan has shipped.", 409)
    if action == RELEASE and (block.get("can") or {}).get("release") is False:
        raise ServiceError(NOT_APPROVED, "A plan in review keeps its owner; an admin can release it.", 409)


def _handed_back(db, p: dict, action: str, edits: dict[str, list[str]], refused: Exception, *,
                 unsure: bool = False) -> None:
    """A release or assign definitely refused, by the Library or failed on this machine before it was
    sent (``_give_up``): the build stays here, so each worker
    stopped to hand it on (its stopped task still ``handed_on``: by this request, or by an earlier one
    that never reached the server and was sent again) is no longer handed on (the card, the reader and
    the next progress the sync sends read it stopped, not queued), and the session's supervisor is told
    once, in the transaction that clears them, which workers were stopped and on which branches.
    ``unsure``: refused here while whether an earlier press's request landed couldn't be told
    (``_earlier_press``), so the supervisor is told the build may still be theirs, not that it is."""
    from brindle import plans

    stopped = _stopped_to_hand_on(db, p)
    queued = None
    with db.tx() as c:
        cleared = [w for w in stopped if c.execute(
            "UPDATE plan_task_work SET handed_on=NULL WHERE plan_id=? AND worker_id=? AND handed_on=?",
            (p["id"], w["id"], w["task"].id)).rowcount]
        if cleared and db.get_agent(p["root_id"]) is not None:
            code = getattr(refused, "code", None) or type(refused).__name__
            what = "release" if action == RELEASE else "assignment"
            text = (f"Plan {p['id']}'s {what} didn't go through ({code}), and brindle couldn't check whether an "
                    f"earlier press's {what} reached the Library, so the build may still be yours (the next sync "
                    f"tells)." if unsure else
                    f"Plan {p['id']}'s {what} didn't go through ({code}), so the build is still yours.")
            text += (f" These workers were stopped for it and are not running: {_named(db, p, cleared)}. "
                     f"What they committed is on their branches.")
            trashed = [w["id"] for w in cleared if w["id"] in edits[TRASHED]]
            if trashed:
                text += f" Uncommitted edits of {', '.join(trashed)} couldn't be committed and went to the trash."
            text += " Restart them with assign, or release again once the refusal is dealt with."
            queued = plans._queue_message(c, p["root_id"], text, plan_id=p["id"])
    _told(db, p, queued)


def _stopped_to_hand_on(db, p: dict) -> list[dict]:
    """The workers of plan ``p`` (``_work``) whose task a release stopped to hand the build on: cancelled,
    the task still ``plan_task_work.handed_on``."""
    handed = {r["worker_id"]: r["handed_on"] for r in db.conn.execute(
        "SELECT worker_id, handed_on FROM plan_task_work WHERE plan_id=? AND handed_on IS NOT NULL", (p["id"],))}
    return [w for w in _work(db, p)
            if w["task"] is not None and w["state"] == "cancelled" and handed.get(w["id"]) == w["task"].id]


def _named(db, p: dict, workers: list[dict]) -> str:
    """``workers`` of plan ``p`` as the supervisor is told of them: each with its branch."""
    kept = _kept(db, p["id"])
    return ", ".join(f"{w['id']} ({_branch_of(db, w['task'], (kept.get(w['id']) or {}).get('branch')) or 'no branch'})"
                     for w in workers)


def _told(db, p: dict, queued: int | None) -> None:
    """The message ``queued`` for plan ``p``'s supervisor (none: nothing to tell) delivered, the card read again."""
    from brindle import agents, bus

    if queued is None:
        return
    root = p["root_id"]
    bus.publish_agent(db, "visual.plan_changed", root, visual=p["id"], rev=p["rev"])
    bus.publish_agent(db, "message.queued", root, message_id=queued, sender_id=None)
    try:
        agents.flush(db, root)
    except Exception:  # noqa: BLE001 - it stays queued: the supervisor gets it at its next turn
        log.warning("brindle: couldn't tell %s about plan %s; it stays queued", root, p["id"], exc_info=True)


# -- a release under way, and one left behind by a process that died ---------------------------
# Each release or assign of a build held here is recorded while it runs (``plan_releases``): the
# process running it, the request's token and the step it reached. The tokens of the ones running in
# this process are in _IN_FLIGHT. A record is taken for one that died only on evidence its process
# ended (``_live``), never from a record that is missing: ``recover_releases`` then finishes it.

STOPPING, SENDING = "stopping", "sending"   # plan_releases.step: nothing sent yet; the request may reach the server
INTERRUPTED = "interrupted"     # the code a release that died is handed back with (the supervisor is told it)
_IN_FLIGHT: set[str] = set()
_births: dict[int, str | None] = {}


def _own_birth() -> str | None:
    """This process's birth (``procs.birth_of``), read once; None when it can't be read."""
    import os

    from brindle import procs

    pid = os.getpid()
    if pid not in _births:
        try:
            _births[pid] = procs.birth_of(pid, steady=True)
        except Exception:  # noqa: BLE001 - recorded without one: its record is then read by its pid alone
            log.info("brindle: couldn't read this process's start time", exc_info=True)
            _births[pid] = None
    return _births[pid]


def _boot() -> str | None:
    """The machine's boot as ``spawn.boot_id`` reads it; None when it can't be read, or when what it
    gives is only its stand-in for one it couldn't read (ending ``-boot``), which names no boot."""
    from brindle import spawn

    try:
        boot = spawn.boot_id()
    except Exception:  # noqa: BLE001 - recorded without one: its record is then read by its process alone
        log.info("brindle: couldn't read this machine's boot id", exc_info=True)
        return None
    return None if boot.endswith("-boot") else boot


def _live(row) -> bool | None:
    """Whether the release ``row`` records (``plan_releases``) is still under way: True while its process
    runs (this one, with the token in _IN_FLIGHT; another, still the process its birth names, or any
    process with its pid when no birth was recorded); False only on evidence that it ended (written in an
    earlier boot of this machine, whatever process its pid names now; this process without the token, no
    process with its pid, another process with it since); None when that can't be told, which is never
    taken for an end. A record without a boot (written before it was kept) is read by its process alone.

    No age makes an unknown record ended: a release's steps have no bound to measure one against (each
    running worker is stopped in turn, its worktree committed and moved to the trash, then the branch
    pushed through the person's pre-push hooks), so the person, told what holds the plan, may take it
    over (``_begin``'s ``take_over``); no background pass does."""
    import os

    from brindle import procs

    recorded = row["boot"]
    if recorded is not None and (now := _boot()) is not None and now != recorded:
        return False    # the machine started again since: no process of that boot still runs
    if row["pid"] == os.getpid() and row["birth"] in (None, _own_birth()):
        return row["token"] in _IN_FLIGHT
    try:
        if row["birth"] is None:
            return procs.alive(row["pid"])
        now = procs.birth_of(row["pid"], steady=True)
        if now == row["birth"]:
            return True
        return None if now is None and procs.alive(row["pid"]) else False
    except Exception:  # noqa: BLE001 - the process list can't be read: unknown
        log.info("brindle: couldn't tell whether process %s still runs", row["pid"], exc_info=True)
        return None


def _release_running(unknown=None) -> ServiceError:
    """The refusal of a release or assign while another is recorded under way; ``unknown``: that record,
    when whether its process still runs can't be told. The person is then told what holds the plan and
    given its token (``take_over``), which a press sends to take it over."""
    if unknown is None:
        return ServiceError(RELEASE_RUNNING, "This build is already being released or assigned. Wait for that to "
                            "finish.", 409)
    what = "release" if unknown["action"] == RELEASE else "assignment"
    since = time.strftime("%Y-%m-%d %H:%M", time.localtime(unknown["at"]))
    return ServiceError(RELEASE_RUNNING, f"A {what} of this build is still recorded as under way: brindle process "
                        f"{unknown['pid']} began it (at {since}, last step: {unknown['step']}), and brindle can't tell "
                        f"whether that process still runs. If it has stopped, take it over and try again.", 409,
                        take_over=unknown["token"])


def _begin(db, plan_id: str, action: str, take_over: str | None = None) -> str:
    """Record ``action`` (release or assign) of plan ``plan_id``'s build as under way, at step
    ``stopping``; its token returned. Refused 409 ``release_running`` while another is under way
    (``_live`` not False: one whose end can't be told counts as running, and its refusal says so,
    with its token). ``take_over``: that token, sent by the person's own press, takes over a record
    whose end can't be told (never one still running, nor one recorded since). A record left by one
    that died, or taken over, is replaced in one conditional write, so two presses never both proceed."""
    import os
    from uuid import uuid4

    old = db.conn.execute("SELECT token, action, pid, birth, boot, step, at FROM plan_releases WHERE plan_id=?",
                          (plan_id,)).fetchone()
    if old is not None:
        live = _live(old)
        if live is True:
            raise _release_running()
        if live is None and (take_over is None or take_over != old["token"]):
            raise _release_running(old)
    token = uuid4().hex
    _IN_FLIGHT.add(token)       # before the record is written: a sweep never reads it without its token here
    values = (token, action, os.getpid(), _own_birth(), _boot(), STOPPING, time.time(), plan_id)
    try:
        with db.tx() as c:
            if old is None:
                written = c.execute("INSERT OR IGNORE INTO plan_releases (token, action, pid, birth, boot, step, at,"
                                    " plan_id) VALUES (?,?,?,?,?,?,?,?)", values).rowcount
            else:
                written = c.execute("UPDATE plan_releases SET token=?, action=?, pid=?, birth=?, boot=?, step=?, at=?"
                                    " WHERE plan_id=? AND token=?", (*values, old["token"])).rowcount
    except BaseException:
        _IN_FLIGHT.discard(token)
        raise
    if not written:     # another press recorded one meanwhile
        _IN_FLIGHT.discard(token)
        raise _release_running()
    return token


def _step(db, plan_id: str, token: str, step: str) -> None:
    with db.tx() as c:
        c.execute("UPDATE plan_releases SET step=?, at=? WHERE plan_id=? AND token=?",
                  (step, time.time(), plan_id, token))


def _end(db, plan_id: str, token: str) -> None:
    with db.tx() as c:
        c.execute("DELETE FROM plan_releases WHERE plan_id=? AND token=?", (plan_id, token))


def _claim(db, row) -> bool:
    """Take the record ``row`` of a release that died, if it is still the one read: False when another
    press or pass took it meanwhile."""
    with db.tx() as c:
        return c.execute("DELETE FROM plan_releases WHERE plan_id=? AND token=? AND step=?",
                         (row["plan_id"], row["token"], row["step"])).rowcount == 1


def _went_through(db, p: dict, action: str, how: str = "before brindle stopped") -> None:
    """A release or assign the server accepted whose reply never came (brindle stopped, or the answer
    was lost, ``how``): the workers it stopped stay handed on (they go on with the next builder), and
    the supervisor, whom its reply never reached, is told which they are."""
    from brindle import plans

    on = _stopped_to_hand_on(db, p)
    if not on:
        return
    text = (f"Plan {p['id']}'s {'release' if action == RELEASE else 'assignment'} went through on the Library "
            f"{how}, so the build is no longer yours. These workers were stopped for it and go on "
            f"with the next builder: {_named(db, p, on)}. What they committed is on their branches.")
    with db.tx() as c:
        queued = None
        if db.get_agent(p["root_id"]) is not None:
            queued = plans._queue_message(c, p["root_id"], text, plan_id=p["id"])
    _told(db, p, queued)


def _recover(db, row, *, network: bool, now: float, client=None, store=None) -> None:
    from brindle import plans
    from brindle.pro import auth

    if _live(row) is not False:
        return          # still under way, or its end can't be told
    p = plans._row(db, row["plan_id"])
    if row["step"] == SENDING:
        if not network:
            return      # the server must say whether it landed: the background pass asks it
        share = db.conn.execute("SELECT doc_id, owner FROM plan_shares WHERE plan_id=?", (p["id"],)).fetchone()
        if share is None or not share["doc_id"]:
            return
        # Asked once the process that sent it is known to have ended: nothing it sent comes after.
        block = _read_design(share["doc_id"], client=client, store=store).get("ownership")
        if not isinstance(block, dict) or "owner" not in block:
            return      # unknown: asked again at the next pass
        ours = _owner_id(block) == share["owner"]
        if ours and now - row["at"] < auth.TIMEOUT:
            return      # the request may still be in the server's hands
        if not _claim(db, row):
            return
        apply_ownership(db, p["id"], block)
        if not ours:
            _went_through(db, plans._row(db, p["id"]), row["action"])
            return
    elif not _claim(db, row):
        return
    _handed_back(db, plans._row(db, p["id"]), row["action"], {SAVED: [], TRASHED: []},
                 ServiceError(INTERRUPTED, "brindle stopped before the Library answered", 503))


def recover_releases(db, *, network: bool = True, now: float | None = None, client=None, store=None) -> None:
    """Finish each release or assign of a build that a process left behind when it died after stopping
    workers for it (``plan_releases``; one still under way, or whose end can't be told, is left alone):
    one that died before its request could reach the server (step ``stopping``) is handed back
    (``_handed_back``: no task reads queued, the supervisor is told); one that may have reached it
    (``sending``, and only with ``network``) is asked of the server, its block applied: still this
    account's, it is handed back the same way, once the request's time is up (``auth.TIMEOUT`` since
    it was sent); no longer this account's, the server took it, so the stopped workers stay handed on
    to the next builder and the supervisor is told (``_went_through``). Run at the daemon's start
    without ``network``, and by the background pass with it. Never raises."""
    at = time.time() if now is None else now
    for row in db.conn.execute("SELECT * FROM plan_releases").fetchall():
        try:
            _recover(db, row, network=network, now=at, client=client, store=store)
        except Exception:  # noqa: BLE001 - offline, a plan gone: the next pass looks again
            log.info("brindle: couldn't finish plan %s's interrupted release", row["plan_id"], exc_info=True)


def _give_up(db, plan_id: str, action: str, body: dict, *, stop_workers: bool, push: bool | None,
             members: Collection[str] | None = None, take_over: str | None = None, client=None,
             store=None) -> dict:
    """Give up the build this machine holds (F4), its callers having checked what they send:
    refused first where this machine can tell the server would refuse it (``_refuse_known``: a
    changed owner, an assignee who isn't a member); refused while a worker runs (409
    ``task_running``) unless ``stop_workers``; a merge not on
    the remote yet refused (409 ``unpushed``) while ``push`` is None, before anything is stopped
    or pushed; each running worker's branch kept, then the worker stopped (its branch stays, its
    uncommitted edits committed on it or, failing that, trashed: ``_stop``), and refused again if
    one still runs (the plan's ownership is read from the Library just before the first stop, and a build
    that moved, or an answer that never came, stops nothing); the session branch pushed when ``push``; ``done`` and ``branches`` gathered
    (``_merges``, ``_branches``; ``done`` also what the builder before this one merged,
    ``inherited_done``) and refused if a worker started meanwhile; the workers' new states
    reported to the Library (``_report_first``); ``action`` (release, or assign with ``to``) sent
    with them; the block applied, so the local copy becomes ``taken``. The reply names the workers
    whose work in progress was saved on their branch (``work_saved``) or trashed
    (``work_trashed``; ``work_trashed_entries``: each one's trash entry, for ``brindle trash
    restore``), and the worktrees left because something was in them (``worktrees_left``:
    a worktree that can't be removed never refuses it, ``_leave``). Each step can stop and be
    repeated (spec 5.3): what a step needs later is kept before it acts, and the server answers a
    repeated release as a repeat. A definite refusal once workers were stopped (the server's
    ``Refused``, a 402 not entitled, or ``_refuse_known`` of a repeat), or any failure on this
    machine after the stop and before the report (a stop that fails, a worker still running, a push
    refused), hands their tasks back (``_handed_back``) and is passed on; a report or request that
    never reached the server keeps them handed on, for the release sent again. While it runs it is
    recorded (``_begin``: refused 409 ``release_running`` while another is under way, unless
    ``take_over`` names the record of one whose end can't be told), with the step it reached, so
    one that brindle's own end cut short is finished by ``recover_releases``."""
    from brindle import plans

    plans._row(db, plan_id)
    account = _signed_in_first(client, store)
    if not account or account != _share_owner(db, plan_id):
        raise ServiceError(NOT_FOUND, "No such plan for this account.", 404)
    token = _begin(db, plan_id, action, take_over)
    try:
        got = _give_up_steps(db, plan_id, action, body, token, stop_workers=stop_workers, push=push,
                             members=members, client=client, store=store)
        _end(db, plan_id, token)
        return got
    except Exception:
        _end(db, plan_id, token)    # answered, or handed back, or kept for the release sent again
        raise
    finally:
        _IN_FLIGHT.discard(token)   # on brindle's own end its record stays, for recover_releases


def _give_up_steps(db, plan_id: str, action: str, body: dict, token: str, *, stop_workers: bool,
                   push: bool | None, members: Collection[str] | None, client=None, store=None) -> dict:
    """``_give_up``'s steps, under its record ``token``."""
    from brindle import git, plan_progress, plans, visuals

    p = plans._row(db, plan_id)
    row = db.conn.execute("SELECT doc_id, owner, review FROM plan_shares WHERE plan_id=?", (plan_id,)).fetchone()

    def known(review: dict, fresh: bool = False) -> dict | None:
        """The refusals ``review``, the plan's ownership as stored or as just read, already tells: None
        when there is none, or the reply when an earlier press did what this one asks."""
        try:
            if fresh:
                _refuse_moved(_loads(row["review"]), review, row["owner"], action)
            _refuse_known(review, action, body, members)
            if (plan_progress.claim_of(review) is not None
                    and plan_progress.claim_here(db, plan_id, review, giving_up=True) is None):
                # Given up from here, this copy's merged workers would be recorded as done on the newer version.
                raise ServiceError(BUILT_ELSEWHERE, "A newer version of this plan is being built from another copy "
                                   "of it, so release or assign it there.", 409)
            return None
        except ServiceError as e:
            return refused(e)

    def refused(e: ServiceError) -> dict:
        # An earlier press may have stopped workers, and its request may have landed with its reply lost.
        hands, block = _earlier_press(db, p, row, client=client, store=store)
        if hands == MOVED:
            apply_ownership(db, plan_id, block)
            _went_through(db, plans._row(db, plan_id), action, "but its answer never reached brindle")
            if _landed(block, row["owner"], action, body):
                # What this press asks is in place: answered as the server answers a repeat.
                return {**_reply(block), "work_saved": [], "work_trashed": [], "work_trashed_entries": [],
                        "worktrees_left": []}
            raise e
        _handed_back(db, p, action, {SAVED: [], TRASHED: []}, e, unsure=hands == UNKNOWN)
        raise e

    if (reply := known(_loads(row["review"]))) is not None:
        return reply
    work = _work(db, p)
    running = [w for w in work if w["state"] in RUNNING]
    if running and not stop_workers:
        raise _still_running()
    root = db.get_agent(p["root_id"])
    ws = db.get_workspace(root.workspace_id) if root else None
    repo_root = ws.repo_root if ws else visuals.get(db, plan_id)["repo_root"]
    where = _where(ws) if ws else repo_root
    retained = None if ws else db.conn.execute(
        "SELECT branch, base_branch FROM retained_plan_refs WHERE plan_id=?", (plan_id,)).fetchone()
    base = ws.base_branch if ws else retained["base_branch"] if retained else None
    if where and _git_says(git.has_remote, where):
        git.background_fetch(where, ["--prune", "origin"], git.QUICK_FETCH_SECONDS)
        base = base or git.default_branch(repo_root)
    remote_branches = (ws.branch if ws else retained["branch"] if retained else None, base)
    done, unpushed = _merges(db, p, where, remote_branches, work)
    if unpushed and push is None:
        raise ServiceError(UNPUSHED, "Some merged work hasn't been pushed, so the next builder can't see it: push "
                           "the session branch first, or release it as unfinished.", 409,
                           workers=[w["id"] for w, _ in unpushed])
    if unpushed and push and ws is None:
        raise ServiceError(UNPUSHED, "The session branch is unavailable. Push the merged work from Git, "
                           "or release it as unfinished.", 409, workers=[w["id"] for w, _ in unpushed])
    edits: dict[str, list[str]] = {SAVED: [], TRASHED: []}
    trashed_entries: list[dict] = []    # each trashed worker's trash entry, where one was made
    left: list[str] = []
    if running:
        # The stored block is as old as the last sync: read again, so workers are stopped only for a request
        # the Library would take, or took already (its reply lost), and never when that can't be told.
        try:
            block = _read_design(row["doc_id"], client=client, store=store).get("ownership")
        except Refused as e:
            return refused(e)
        if not isinstance(block, dict) or "owner" not in block:
            raise ServiceError("upstream", "The Library's answer couldn't be read.", 502)
        if not _landed(block, row["owner"], action, body):
            if (reply := known(block, fresh=True)) is not None:
                return reply
            apply_ownership(db, plan_id, block)     # the workers' last report goes out under the claim it names
            row = db.conn.execute("SELECT doc_id, owner, review FROM plan_shares WHERE plan_id=?", (plan_id,)).fetchone()
    try:
        for w in running:
            # Before its workspace goes: its branch, and that this task is handed on, not cancelled.
            _keep(db, plan_id, w["id"], branch=_branch_of(db, w["task"]), handed_on=w["task"].id)
            try:
                stopped = _stop(db, w["task"], left)
            except Exception:
                # Not stopped: the task isn't handed on, and a later cancel of it must read as one.
                with db.tx() as c:
                    c.execute("UPDATE plan_task_work SET handed_on=NULL WHERE plan_id=? AND worker_id=? AND "
                              "handed_on=?", (plan_id, w["id"], w["task"].id))
                raise
            if stopped:
                outcome, entry = stopped
                edits[outcome].append(w["id"])
                if entry:
                    trashed_entries.append({"worker": w["id"], "entry": entry})
        if running:
            work = _work(db, p)
            if any(w["state"] in RUNNING for w in work):
                raise _still_running()
        if unpushed and push:
            try:
                git.push(where, ws.branch)
            except git.GitError as e:
                raise ServiceError(UNPUSHED, f"The session branch couldn't be pushed: {e}", 409,
                                   workers=[w["id"] for w, _ in unpushed]) from e
            done |= {w["id"] for w, sha in unpushed if sha and _on_remote(where, remote_branches, sha)}
        review = _loads(row["review"])
        last = review["last_release"] if isinstance(review.get("last_release"), dict) else {}
        before = [w for w in last.get("done") or [] if isinstance(w, str)]
        built = plan_progress._built_split(db, p)
        by = last.get("by") if isinstance(last.get("by"), dict) else {}
        # A release from here names this machine's own workers; another builder's, the imported split's.
        done |= set(before) if by.get("id") == row["owner"] else follow_work(db, plan_id, before, built)
        done |= inherited_done(db, plan_id, built) - {w["id"] for w in work if w["task"] is not None}
        branches = _branches(db, p, where, work, {w["id"] for w, _ in unpushed} - done)
        if any(w["state"] in RUNNING for w in _work(db, p)):
            raise _still_running()      # a held task let go meanwhile: what was gathered is out of date
    except Exception as e:
        # Failed here, nothing sent: the build stays here, so the workers stopped for it are handed back.
        _handed_back(db, p, action, edits, e)
        raise
    order = [w["id"] for w in work]
    body = {**body, "done": [i for i in order if i in done],
            "branches": sorted(branches, key=lambda b: order.index(b["worker"]))}
    try:
        _report_first(db, plan_id, bool(running), client=client, store=store)
        _step(db, plan_id, token, SENDING)     # from here the request may reach the server
        block = _server(action, row["doc_id"], body, client=client, store=store)
    except ServiceError as e:
        # 402: not entitled, raised before anything was sent (``_call``), as definite as a ``Refused``.
        if isinstance(e, Refused) or e.http_status == 402:
            _handed_back(db, p, action, edits, e)
        raise
    apply_ownership(db, plan_id, block)
    return {**_reply(block), "work_saved": edits[SAVED], "work_trashed": edits[TRASHED],
            "work_trashed_entries": trashed_entries, "worktrees_left": left}


def release_build(db, plan_id: str, note: str | None = None, *, stop_workers: bool = False,
                  push: bool | None = None, expected_owner: str | None = None, take_over: str | None = None,
                  client=None, store=None) -> dict:
    """Release the build this machine holds of plan ``plan_id``: refused while a worker runs
    (409 ``task_running``) unless ``stop_workers``; records each worker done only once its merge
    has reached the remote and each unfinished branch with ``pushed`` (F4), offering to push the
    session branch first (``push``); POST release ``{note?, done, branches, expected_owner?}``;
    the local plan becomes ``taken`` (``apply_ownership``), its queued tasks held for the
    supervisor. Stopped after the server's release, the next sync, or this again, marks it
    (spec 5.3). The server refuses it 409 ``not_approved`` when the revision built is no longer
    the approved one: the holder gets it approved first, or an admin moves it. Refused 409
    ``release_running`` while another release or assign of it is recorded under way; when whether
    that one's process still runs can't be told, the refusal carries its record's token
    (``take_over``), and the person's press sent again with it takes that record over."""
    _refuse_secret_note(note)
    return _give_up(db, plan_id, RELEASE, {"note": note, "expected_owner": expected_owner},
                    stop_workers=stop_workers, push=push, take_over=take_over, client=client, store=store)


def _stamp(block: Any) -> float:
    """When the ownership ``block`` last changed, as the server dates it: the latest of
    the owner's ``since``, the assignment's, the last release's, the claim's and the last
    move's ``at``."""
    if not isinstance(block, dict):
        return 0
    times = [part.get(field) for key, field in (("owner", "since"), ("assigned", "at"), ("last_release", "at"),
                                                 ("build", "at"), ("last_move", "at"))
             if isinstance(part := block.get(key), dict)]
    return max((t for t in times if isinstance(t, (int, float)) and not isinstance(t, bool)), default=0)


def _at(block: Any, field: str) -> float:
    """When the block's ``last_release`` or ``last_move`` (``field``) was made; 0: none."""
    last = block.get(field) if isinstance(block, dict) else None
    at = last.get("at") if isinstance(last, dict) else None
    return at if isinstance(at, (int, float)) and not isinstance(at, bool) else 0


def older(block: Any, stored: dict) -> bool:
    """Whether ``block`` was read before the ownership ``stored`` holds (``plan_shares.review``):
    a sync's GET that a Release, Take, Assign or ship applied here overtook. Such a block is never
    applied: it would hand a released copy back, a taken one to its old owner, or undo a ship.
    Times are whole seconds, so a block read in the second a release or a move landed can date as
    late as it: the server keeps ``last_release`` and ``last_move`` until the next one, so a block
    that carries an earlier one than the one stored, or none, was read before it. Putting every part
    of a build back removes it and dates nothing, so with parts a block without the build isn't told
    older by the claim's time: one that moves this account's parts is read again before it is applied
    (``plan_parts.confirmed``)."""
    from brindle import plan_parts

    if plan_parts.offered(block) and plan_parts.offered(stored) and not block.get("build"):
        stored = {**stored, "build": None}
    if _stamp(block) < _stamp(stored):
        return True
    return isinstance(block, dict) and any(
        field in block and _at(block, field) < _at(stored, field) for field in ("last_release", "last_move"))


def _taken_text(plan_id: str, block: dict, held: list) -> str:
    owner = block.get("owner") if isinstance(block.get("owner"), dict) else None
    who = f"is now owned by {owner.get('name') or 'a teammate'}" if owner else "was released on the Library board"
    text = (f"Plan {plan_id} {who}: this copy can no longer be built, revised or withdrawn here, and it builds "
            "nothing. Its running workers, if any, run on.")
    if held:
        text += (" The tasks you assigned behind it are held: decide each with start_now or cancel_task: "
                 + ", ".join(t["id"] for t in held) + ".")
    return text


def _superseded(c, plan_id: str, share, held: dict, block: dict) -> bool:
    """Whether a ``taken`` copy whose account owns the plan again stays taken, its plan built or
    held by another copy: the block names a build claim this copy never made (a Build since,
    from the board here, which imported a copy of its own, or on another machine: a taken copy
    builds nothing, so it can't have made it), or a later copy of the document held by the same
    account is here. Only one copy may follow the Library back: two would both publish progress
    for one claim, and the old one's supervisor would be told the plan is theirs again."""
    from brindle import plan_progress

    claim = plan_progress.claim_of(block)
    if claim is not None:
        row = c.execute("SELECT origin FROM plans WHERE id=?", (plan_id,)).fetchone()
        if claim not in (plan_progress.claim_of(held), _loads(row["origin"] if row else None).get("built_at")):
            return True
    return c.execute(
        "SELECT 1 FROM plan_shares s JOIN plans p ON p.id=s.plan_id JOIN plans me ON me.id=?"
        " WHERE s.doc_id=? AND s.owner=? AND p.id<>me.id AND p.created_at>me.created_at",
        (plan_id, share["doc_id"], share["owner"])).fetchone() is not None


def apply_ownership(db, plan_id: str, block: dict, *, version: int | None = None) -> None:
    """The ownership block the Library answered with, on local plan ``plan_id``: its fields kept
    in ``plan_shares.review`` (``OWNERSHIP_KEYS``); a live copy whose share's account no longer
    owns the plan (someone else owns it, or it was released) becomes ``taken``: closed, not
    approvable, buildable, revisable or withdrawable, its queued tasks held for the supervisor
    (``plans._hold_for_supervisor``), its share kept. A ``taken`` copy comes back, in the state it
    left, once its account owns the plan again, unless another copy builds or holds it
    (``_superseded``). One transaction; applying the same block again
    changes nothing. A copy with no share is left as it is. A retained copy
    updates its state and history without queuing an inbox message. A copy that builds parts its account
    holds stays live, or comes back, whoever owns the plan; parts that left or came are noted for
    ``plan_parts.settle``. ``version``: the one a new Shipped mark in the block is for (follow_mark)."""
    from brindle import agents, bus, plan_docs, plan_parts, plan_progress, plans

    if not isinstance(block, dict):
        return
    at = time.time()
    queued = root = None
    with db.tx() as c:
        share = c.execute("SELECT owner, doc_id, review FROM plan_shares WHERE plan_id=?", (plan_id,)).fetchone()
        if share is None:
            return
        review = _loads(share["review"])
        if older(block, review):
            return      # read before a change already applied here (a Release landing mid-sync)
        held = dict(review)
        review.update({k: block[k] for k in OWNERSHIP_KEYS if k in block})
        if "owner" in block and not plan_parts.offered(block):
            if (plan_parts._split(held) and plan_progress.claim_of(held) is not None
                    and plan_progress.claim_of(held) == plan_progress.claim_of(review)):
                review["parts"] = held["parts"]
            else:
                review.pop("parts", None)
        plan_parts.note(held, review, share["owner"])
        c.execute("UPDATE plan_shares SET review=? WHERE plan_id=?", (json.dumps(review, sort_keys=True), plan_id))
        follow_mark(db, c, plan_id, held, review, at, version=version)
        p = c.execute("SELECT p.state, p.root_id, p.rev, a.id AS supervisor"
                      " FROM plans p LEFT JOIN agents a ON a.id=p.root_id WHERE p.id=?", (plan_id,)).fetchone()
        if "owner" not in block or p is None:
            return
        owner, root = _owner_id(block), p["root_id"]
        last = block.get("last_release") if isinstance(block.get("last_release"), dict) else {}
        keeps = owner == share["owner"] or (bool(plan_parts.held_ids(review, share["owner"]))
                                            and plan_progress.claim_here(db, plan_id, block) is not None)
        if not keeps and (p["state"] in LIVE or _retained_build(db, plan_id, p["state"])):
            since = (block["owner"] or {}).get("since") if owner else last.get("at")
            by = owner or ((last.get("by") or {}).get("id") if isinstance(last.get("by"), dict) else None)
            actor = plan_docs.PERSON if by in (None, share["owner"]) else plan_docs.TEAMMATE + by
            held = plans._hold_for_supervisor(c, root, plan_id, at)
            c.execute("UPDATE plans SET state=?, updated_at=? WHERE id=?", (TAKEN, at, plan_id))
            plan_docs.record_event(c, plan_id, f"{TAKEN_KEY}{since if since is not None else int(at)}:{p['state']}",
                                   PASSED if owner else RELEASED, actor, at, rev=p["rev"])
            if p["supervisor"] is not None:
                queued = plans._queue_message(c, root, _taken_text(plan_id, block, held), plan_id=plan_id)
        elif keeps and p["state"] == TAKEN and not _superseded(c, plan_id, share, held, block):
            left = c.execute("SELECT event_key FROM plan_history_events WHERE plan_id=? AND event_key LIKE ?"
                             " ORDER BY at DESC, rowid DESC LIMIT 1", (plan_id, TAKEN_KEY + "%")).fetchone()
            state = left["event_key"].rsplit(":", 1)[1] if left else "open"
            if state not in LIVE and state != plans.CLOSED:
                state = "open"
            c.execute("UPDATE plans SET state=?, updated_at=? WHERE id=?", (state, at, plan_id))
            since = (block["owner"] or {}).get("since")
            plan_docs.record_event(c, plan_id, f"{RETURNED}:{since if since is not None else int(at)}", RETURNED,
                                   plan_docs.PERSON, at, rev=p["rev"])
            if p["supervisor"] is not None:
                queued = plans._queue_message(
                    c, root, f"Plan {plan_id} is yours again on the Library board: you can build, revise or withdraw it "
                    "here." if owner == share["owner"] else
                    f"Parts of plan {plan_id} are yours to build here again.", plan_id=plan_id)
    if queued is None:
        return
    bus.publish_agent(db, "visual.plan_changed", root, visual=plan_id, rev=p["rev"])
    bus.publish_agent(db, "message.queued", root, message_id=queued, sender_id=None)
    try:
        agents.flush(db, root)
    except Exception:  # noqa: BLE001 - it stays queued: the supervisor gets it at its next turn
        log.warning("brindle: couldn't tell %s that plan %s changed hands; it stays queued", root, plan_id,
                    exc_info=True)


def apply_view(db, plan_id: str, view: dict, *, client=None, store=None) -> None:
    """A sync's first part in ownership, before it sends anything: the design's block applied
    (``apply_ownership``), so a send that fails never keeps a copy from becoming ``taken``.
    Never raises; ``at_sync`` after the send applies it again and goes on."""
    block = view.get("ownership") if isinstance(view, dict) else None
    if not isinstance(block, dict):
        return
    from brindle import plan_parts

    try:
        apply_ownership(db, plan_id, plan_parts.confirmed(db, plan_id, block, client=client, store=store))
    except Exception:  # noqa: BLE001 - at_sync, after the send, tries again
        log.info("brindle: couldn't apply plan %s's ownership from the Library", plan_id, exc_info=True)


# (Library, doc) pairs known to hold their repository key: the Library never replaces or drops a
# stored key, so a key once seen needs no asking again while this process runs.
_keyed: set[tuple[str, str]] = set()


def _key_missing(db, plan_id: str, doc_id: str, *, client=None, store=None) -> bool:
    """Whether the Library holds no repository key for ``doc_id`` while this machine has one to
    send: a plan shared before keys, or whose owner's first sync had none. Asked of the doc's
    detail, which carries the key (the design's view never does). A read that fails says nothing:
    False now, and asked again at the next sync."""
    from brindle import plans
    from brindle.pro import analysis_docs as ad

    client, store = ad._session(client, store)
    known = (str(getattr(client, "base", "") or ""), doc_id)
    if known in _keyed:
        return False
    try:
        held = _detail(doc_id, client=client, store=store).get("repo_key")
    except Exception:  # noqa: BLE001 - offline, refused: unknown, asked again next time
        log.info("brindle: couldn't read whether the Library holds plan %s's repository key", plan_id,
                 exc_info=True)
        return False
    if isinstance(held, str) and held:
        _keyed.add(known)
        return False
    return share_repo_key(plans.get(db, plan_id), client=client, store=store) is not None


def at_sync(db, plan_id: str, view: dict, *, client=None, store=None) -> None:
    """A sync's part in ownership: the design's block applied (``apply_ownership``, which skips
    one read before a change applied here) and, for the plan's owner, ``sync_owner`` while the
    plan awaits it, the Library holds no repository key for it, or this machine owes it the
    claim of a build or the sign-off of an approval (``_owed``); and an import of a build this
    account holds resumed if its supervisor was made (``resume_import``, which never starts
    one). Never fails the sync: what fails runs again at the next one."""
    block = view.get("ownership") if isinstance(view, dict) else None
    if not isinstance(block, dict):
        return
    from brindle import plan_parts

    try:
        apply_ownership(db, plan_id, plan_parts.confirmed(db, plan_id, block, client=client, store=store))
        plan_parts.settle_now(db, plan_id, client=client, store=store)
        plan_parts.tidy_now(db, plan_id, client=client, store=store)
        # What the share holds now decides, not the block: one read before a change applied here was skipped.
        row = db.conn.execute("SELECT s.doc_id, s.owner, s.review, p.state FROM plan_shares s JOIN plans p"
                              " ON p.id=s.plan_id WHERE s.plan_id=?", (plan_id,)).fetchone()
        stored = _loads(row["review"]) if row else {}
        if row is None or not row["doc_id"] or row["state"] == TAKEN:
            return
        if _owner_id(stored) == row["owner"] and (
                stored.get("awaiting_owner_sync") is True or _owed(db, plan_id)
                or _key_missing(db, plan_id, row["doc_id"], client=client, store=store)):
            sync_owner(db, plan_id, client=client, store=store)
        resume_import(db, row["doc_id"], stored, client=client, store=store)
    except Exception:  # noqa: BLE001 - offline, refused: the next sync sends it
        log.info("brindle: couldn't sync plan %s's ownership with the Library", plan_id, exc_info=True)


def _approved_version(db, plan_id: str) -> tuple[dict | None, int | None]:
    """The latest approved or building version of the plan, and its Library revision."""
    from brindle import plan_progress, plans

    approved = [v for v in db.plan_versions(plan_id) if v["state"] in (plans.V_APPROVED, *plan_progress.BUILDING)]
    v = approved[-1] if approved else None
    return v, (v["library_rev"] if v and type(v["library_rev"]) is int else None)


def _sign_off_owed(db, plan_id: str, review: dict, me: str, rev: int | None) -> bool:
    """Whether the approval of Library revision ``rev`` owes the Library this account's
    sign-off: that revision was approved here, not the one a Build from the board imported
    (``origin.rev``, approved on the Library already), and none is stored. Gated or not: the
    Library counts a plan approved only with its acting owner's own sign-off on the judged
    revision, its reviewers' sign-offs and rules besides (server spec 3.3)."""
    if rev is None or any(isinstance(s, dict) and s.get("sub") == me and s.get("rev") == rev
                          for s in review.get("sign_offs") or []):
        return False
    row = db.conn.execute("SELECT origin FROM plans WHERE id=?", (plan_id,)).fetchone()
    return row is not None and _loads(row["origin"]).get("rev") != rev


def _building_unclaimed(db, p: dict, v: dict | None, review: dict) -> bool:
    """Whether version ``v`` builds here with no claim of it stored: none at all, or this account's
    own on an earlier version. Never when the claim is on a later one: another copy builds that.
    Never for a version updated to as-built: the claim stays on the one that was built. Never for one
    marked shipped: a claim is a Build, which would move it back. Never for a build split between
    people: its parts are taken, not built whole."""
    from brindle import plan_parts, plan_progress, plans

    if plan_parts.held(review, _share_owner(db, p["id"])) is not None:
        return False
    if v is not None and (v["as_built_commit"] is not None or v["state"] == plans.V_SHIPPED):
        return False
    if v is None or v["state"] not in plan_progress.BUILDING or p["state"] not in plan_progress.BUILT_STATES:
        return False
    if plan_progress.claim_of(review) is None:
        return True
    claimed = review["build"].get("rev")
    return (type(claimed) is int and type(v["library_rev"]) is int and claimed < v["library_rev"]
            and plan_progress.builder_of(review) == _share_owner(db, p["id"]))


def _owed(db, plan_id: str) -> bool:
    """Whether this machine owes the Library a step of a plan it owns: the claim of a version it
    builds with no claim stored (a Build here that couldn't reach the Library), or its sign-off
    of an approved version (``_sign_off_owed``)."""
    from brindle import plans

    row = db.conn.execute("SELECT owner, review FROM plan_shares WHERE plan_id=?", (plan_id,)).fetchone()
    v, rev = _approved_version(db, plan_id)
    if row is None or rev is None:
        return False
    review = _loads(row["review"])
    return _building_unclaimed(db, plans._row(db, plan_id), v, review) or _sign_off_owed(db, plan_id, review, row["owner"], rev)


def prepare_build_claim(db, p: dict, v: dict, *, take: tuple[list[str] | None] | None = None,
                        client=None, store=None):
    """Send any owed sign-off, then return the Library claim to run after the caller rechecks the build.

    The claim rechecks the share and returns the ownership block for the caller to apply after the local write.
    A named parts take, or a take of all free parts, requires a Library answer. A whole-plan build can
    still start offline and send its claim during sync."""
    from brindle import plan_parts, plan_progress, plans

    if take is None and v["state"] in (plans.V_BUILDING, plans.V_SHIPPED):
        return None
    plan_id, rev = p["id"], v["library_rev"]
    read_share = "SELECT doc_id, owner, review FROM plan_shares WHERE plan_id=?"
    row = db.conn.execute(read_share, (plan_id,)).fetchone()
    if row is None or not row["doc_id"] or type(rev) is not int:
        if take is not None:
            raise ServiceError(CONFLICT, "This version isn't linked to the Library.", 409)
        return None
    def already_claimed(share):
        review = _loads(share["review"])
        build = review.get("build") or {}
        return plan_parts.held(review, share["owner"]) or (
            plan_progress.builder_of(review) == share["owner"] and isinstance(build, dict) and build.get("rev") == rev)

    if take is None and already_claimed(row):
        return None
    review = _loads(row["review"])
    unsigned = False
    if v["state"] != plans.V_BUILDING and _sign_off_owed(db, plan_id, review, row["owner"], rev):
        try:
            _sign_approval(db, p, row["doc_id"], rev, client=client, store=store)
        except Exception:  # noqa: BLE001 - the build route answers for itself; the next sync signs it
            unsigned = True
            log.info("brindle: couldn't sign plan %s's approval before its Build", plan_id, exc_info=True)
    def claim(current):
        share = db.conn.execute(read_share, (plan_id,)).fetchone()
        if (share is None or (share["doc_id"], share["owner"]) != (row["doc_id"], row["owner"])
                or current["library_rev"] != rev):
            raise ServiceError(CONFLICT, "This version's Library link changed. Read the plan again.", 409)
        if take is not None:
            return _server(PARTS_TAKE, share["doc_id"], {"rev": rev, "parts": take[0]}, client=client, store=store)
        if current["state"] in (plans.V_BUILDING, plans.V_SHIPPED) or already_claimed(share):
            return None
        passes = (AWAITING_OWNER_SYNC, *((NOT_APPROVED,) if unsigned else ()))
        try:
            return _server(BUILD, share["doc_id"], {"rev": rev}, client=client, store=store)
        except Exception as e:
            if isinstance(e, ServiceError) and e.code in REFUSALS[BUILD] and e.code not in passes:
                raise
            log.info("brindle: plan %s builds without the Library's claim for now (%s); the next sync claims it",
                     plan_id, getattr(e, "code", type(e).__name__))
            return None

    return claim


def _sign_approval(db, p: dict, doc_id: str, rev: int, *, client=None, store=None) -> None:
    """This account's sign-off of Library revision ``rev`` of a plan approved here, the
    author's votes sent first (F1: the picks cast at approval, ``cast_picks``), each answer
    kept (``_remember``)."""
    from brindle.pro import analysis_docs as ad
    from brindle.pro import review_policies, shared_docs

    head = shared_docs._Head(db, p, doc_id, _read_design(doc_id, client=client, store=store), client, store)
    shared_docs._send_votes(db, p["id"], head)
    answer = review_policies.ask(db, p, "POST", ad._doc_path(doc_id, "/design/sign-offs"), {"rev": rev},
                                 document=False, client=client, store=store)
    shared_docs._remember(db, p["id"], answer)


def resume_import(db, doc_id: str, block: Any, *, client=None, store=None) -> None:
    """Recovery, in the background, of a Build from the board that stopped after the server's
    claim and after its supervisor was made (spec 5.3): a block whose claim (state ``claimed``)
    is this account's, of a document not written here, with the supervisor that Build made and
    no import of that revision here yet, or a live import whose supervisor has had no brief,
    has the rest done (``build_from_board``, which skips each step done: the import, the
    brief). It never starts a supervisor (``new_session=False``): a Build stopped before it
    made one waits for the person to press Build again, the card showing the build claimed,
    not started. An import of that revision this account made and the person closed (its
    session or the plan) is left closed: its supervisor is dismissed or holds that plan, so
    ``build_from_board`` never finds it (``_builder``), and only a Build pressed since, whose
    supervisor holds nothing yet, is finished. Never raises: the next sync or a Build pressed
    again tries again. Of a build split between people, a take of parts that stopped the same way,
    whatever state the others brought the build to."""
    from brindle import plan_parts

    build = block.get("build") if isinstance(block, dict) else None
    by = build.get("by") if isinstance(build, dict) else None
    if not isinstance(by, dict) or type(build.get("rev")) is not int:
        return
    shared_out = plan_parts.held(block, None) is not None
    if build.get("state") != "claimed" and not shared_out:
        return
    me = _account(client, store)[0]
    holds = bool(plan_parts.held_ids(block, me)) if shared_out else by.get("id") == me
    if me is None or not holds or _written_here(db, doc_id):
        return
    pid = _imported(db.conn, doc_id, me, build["rev"])
    if pid is not None and db.conn.execute(
            "SELECT 1 FROM plans p JOIN agents a ON a.id=p.root_id WHERE p.id=? AND a.task=?",
            (pid, BUILDER_TASK.format(doc_id=doc_id))).fetchone() is None:
        return          # imported and briefed: nothing left to resume
    try:
        build_from_board(db, doc_id, build["rev"], client=client, store=store, new_session=False,
                         **({"by_parts": True} if shared_out else {}))
    except Exception:  # noqa: BLE001 - not cloned here, offline: the card's Build resumes it
        log.info("brindle: couldn't resume the import of Library plan %s", doc_id, exc_info=True)


def resume_imports(db, *, client=None, store=None) -> None:
    """The background pass's part of that recovery for a Build that stopped after making its
    supervisor and before its import: each supervisor a Build made that holds no plan
    (``BUILDER_TASK``) has its document read and its import resumed into it (``resume_import``).
    No supervisor is started here: a Build that stopped before making one waits for the
    person's Build."""
    head, _, tail = BUILDER_TASK.partition("{doc_id}")
    for row in db.conn.execute("SELECT DISTINCT a.task FROM agents a WHERE a.parent_id IS NULL AND a.task LIKE ?"
                               " AND a.dismissed_at IS NULL AND NOT EXISTS (SELECT 1 FROM plans p"
                               " WHERE p.root_id=a.id)", (head + "%" + tail,)).fetchall():
        doc_id = row["task"][len(head):len(row["task"]) - len(tail)]
        try:
            resume_import(db, doc_id, _read_design(doc_id, client=client, store=store).get("ownership"),
                          client=client, store=store)
        except Exception:  # noqa: BLE001 - offline: the next pass reads it again
            log.info("brindle: couldn't read Library plan %s to resume its import", doc_id, exc_info=True)


def refresh_taken(db, *, client=None, store=None) -> None:
    """The background pass's look at each ``taken`` copy: its design read and its block applied
    (``at_sync``), so a copy handed back to its account comes back. Only the ownership is
    read: a taken copy takes no revisions or review from the Library. A copy whose session the
    person closed is no longer read."""
    for row in db.conn.execute("SELECT s.plan_id, s.doc_id FROM plan_shares s JOIN plans p ON p.id=s.plan_id"
                               " JOIN agents a ON a.id=p.root_id WHERE p.state=? AND s.doc_id IS NOT NULL"
                               " AND a.dismissed_at IS NULL", (TAKEN,)).fetchall():
        try:
            at_sync(db, row["plan_id"], _read_design(row["doc_id"], client=client, store=store), client=client,
                    store=store)
        except Exception:  # noqa: BLE001 - offline: the next pass reads it again
            log.info("brindle: couldn't read plan %s's owner from the Library", row["plan_id"], exc_info=True)


def cast_picks(c, p: dict, picks: dict, rev: int, at: float) -> None:
    """At approval of a shared plan, in its transaction: each decision's pick (the supervisor's
    own, ``mine``, where the person picked none, as the approval record reads it) cast as the
    person's vote, so the sync sends it (``shared_docs._send_votes``) and a builder on another
    machine imports the author's picks (F1)."""
    from brindle import plan_docs

    if c.execute("SELECT 1 FROM plan_shares WHERE plan_id=? AND doc_id IS NOT NULL", (p["id"],)).fetchone() is None:
        return
    votes = [(p["id"], d["id"], plan_docs.PERSON, picks.get(d["id"]) or d.get("mine"), rev, at) for d in p["decisions"]]
    c.executemany("INSERT INTO plan_votes (plan_id, decision_id, voter, option_id, rev, at) VALUES (?,?,?,?,?,?)"
                  " ON CONFLICT(plan_id, decision_id, voter) DO UPDATE SET option_id=excluded.option_id,"
                  " rev=excluded.rev, at=excluded.at", [v for v in votes if isinstance(v[3], str) and v[3]])


def sync_owner(db, plan_id: str, *, client=None, store=None) -> dict:
    """The owner's first sync of a shared plan on an upgraded app: the approval sign-off if the
    plan was approved here (gated or not) and the Library has no sign-off of its account on that
    version; the build claim if this machine builds it and the Library holds none, and its
    progress; then POST sync ``{repo_key?}`` (the key of the plan's primary repository: the
    server stores it only while it holds none). Each block is applied. Returns the last."""
    from brindle import plan_progress, plans

    p = plans.get(db, plan_id)
    row = db.conn.execute("SELECT doc_id, owner, review FROM plan_shares WHERE plan_id=?", (plan_id,)).fetchone()
    if row is None or not row["doc_id"]:
        raise ServiceError(NOT_SHARED, "This plan isn't shared.", 409)
    doc_id, me, review = row["doc_id"], row["owner"], _loads(row["review"])
    v, rev = _approved_version(db, plan_id)
    if _sign_off_owed(db, plan_id, review, me, rev):
        _sign_approval(db, plans._row(db, plan_id), doc_id, rev, client=client, store=store)
    building = rev is not None and v["state"] in plan_progress.BUILDING and p["state"] in plan_progress.BUILT_STATES
    if _building_unclaimed(db, p, v, review):
        apply_ownership(db, plan_id, _server(BUILD, doc_id, {"rev": rev}, client=client, store=store))
    if building:
        publish_progress(db, plan_id, client=client, store=store)
    block = _server(SYNC, doc_id, {"repo_key": share_repo_key(p, client=client, store=store)}, client=client,
                    store=store)
    apply_ownership(db, plan_id, block)
    return block


def publish_progress(db, plan_id: str, *, client=None, store=None) -> bool:
    """PUT progress with ``plans._board``'s states, the claim they belong to (``build.at``,
    unchanged) and the supervisor's agent id as ``session`` (``plan_progress.publish_progress``)."""
    from brindle import plan_progress

    return plan_progress.publish_progress(db, plan_id, client=client, store=store)


# -- shipped by hand, and "this session is building it" (brindle plans link / ship / unship) ----
# A shared plan's Library record is the truth (server first, then here); a never-shared plan's
# latest version state is. Every action is safe to repeat.


def ref_id(ref: str) -> str:
    """A ``<plan>`` as typed: a Library document link's last part, else as given."""
    ref = ref.strip()
    if "/" in ref:
        ref = ref.split("?")[0].split("#")[0].rstrip("/").rsplit("/", 1)[-1]
    return ref


def _resolve(db, ref: str) -> tuple[str | None, str | None]:
    """``(local plan id, Library doc id)`` of ``ref``: a plan here (its doc None when never
    shared), else a document id with its newest local copy, if any. ``library_doc_id`` alone
    doesn't make a plan shared: the background save gives one to a private copy too. An ended
    session's plan of another account is not found, as by every other route that takes a plan id."""
    from brindle import plans

    ref = ref_id(ref)
    shared = ("SELECT p.id, CASE WHEN p.origin IS NULL THEN s.doc_id ELSE COALESCE(s.doc_id, p.library_doc_id)"
              " END AS doc FROM plans p LEFT JOIN plan_shares s ON s.plan_id=p.id WHERE p.id=?")
    row = db.conn.execute(shared, (ref,)).fetchone()
    if row is not None:
        plans.require_kept_owner(db, row["id"])
        return row["id"], row["doc"]
    if ref.startswith("v_") or not ref:
        raise ServiceError(NOT_FOUND, "No plan with that id is on this machine. A plan written on another one "
                           "can be linked once it is shared, by its Library document.", 404)
    pid = _local(db, ref)
    if pid is None or db.conn.execute(shared, (pid,)).fetchone()["doc"]:
        return pid, ref
    plans.require_kept_owner(db, pid)
    return pid, None


def is_shipped(db, plan_id: str) -> bool:
    """Whether the plan is marked shipped: its latest version's state, which holds the mark made
    here and, through ``follow_mark``, the Library's."""
    from brindle import plans

    latest = db.latest_plan_version(plan_id)
    return latest is not None and latest["state"] == plans.V_SHIPPED


def _marked_shipped(review: dict) -> bool:
    """Whether the Library's ownership fields mark the plan shipped."""
    moved, build = review.get("moved"), review.get("build")
    return (isinstance(moved, dict) and moved.get("stage") == COLUMN_SHIPPED
            # an older record's mark
            or isinstance(build, dict) and build.get("state") == COLUMN_SHIPPED)


def _moved_back(review: dict) -> bool:
    """Whether the last move by hand the Library records took the plan out of shipped."""
    last = review.get("last_move")
    return isinstance(last, dict) and last.get("stage") == COLUMN_APPROVED


def _unshipped(db, plan_id: str, v: dict) -> str:
    """The state a shipped version ``v`` goes back to: approved when it wasn't the one built (the
    plan's work may be an earlier version's), else building, or paused while a draft is open."""
    from brindle import plans

    if v["built_at"] is None and (v["as_built_commit"] is not None      # as built, never built: work started is no build
                                  or any(e["built_at"] is not None for e in db.plan_versions(plan_id))
                                  or not _started(db, plan_id)):
        return plans.V_APPROVED
    return plans.V_PAUSED if plans._draft_open(plans._row(db, plan_id), v) else plans.V_BUILDING


def follow_mark(db, c, plan_id: str, held: dict, review: dict, at: float, *, version: int | None = None) -> None:
    """The Library's shipped mark, on the latest version, in the transaction that stores its
    ownership fields (``review``, over ``held``). The Library keeps its mark until a Build or a move
    back, so one already held isn't put on a version approved since. A mark made here before the plan
    was shared stays until the Library moves the plan. ``version``: the one it was asked for, when that
    was here: one approved while the Library answered isn't marked."""
    from brindle import plans

    v = db.latest_plan_version(plan_id)
    if v is None:
        return
    if _marked_shipped(review):
        then, now = ((r.get("moved") or {}).get("at") for r in (held, review))   # not `by`: a person's name changes
        new = not _marked_shipped(held) or then != now
        if (new and version in (None, v["version"])
                and v["state"] in (plans.V_APPROVED, plans.V_BUILDING, plans.V_PAUSED)):
            _mark_version(c, plan_id, v["version"], plans.V_SHIPPED, at)
    elif v["state"] == plans.V_SHIPPED and (_marked_shipped(held) or _moved_back(review)):
        _mark_version(c, plan_id, v["version"], _unshipped(db, plan_id, v), at)


def _drop_own_mark(db, plan_id: str) -> None:
    """Take off a Shipped mark made here before the plan was shared, which the Library never had and so
    can't undo (``follow_mark`` keeps it), once a person's move back or Build was taken there. Kept when the
    ownership stored here says shipped: a newer Ship was applied while that answer was on its way."""
    from brindle import plan_docs, plans

    with plan_docs.revision_guard(db, plan_id), db.tx() as c:
        share = c.execute("SELECT review FROM plan_shares WHERE plan_id=?", (plan_id,)).fetchone()
        if share is not None and _marked_shipped(_loads(share["review"])):
            return
        v = db.latest_plan_version(plan_id)
        if v is not None and v["state"] == plans.V_SHIPPED:
            _mark_version(c, plan_id, v["version"], _unshipped(db, plan_id, v), time.time())


def _never_shared(db, plan_id: str) -> bool:
    return db.conn.execute("SELECT 1 FROM plan_shares WHERE plan_id=?", (plan_id,)).fetchone() is None


def _require_open_here(db, plan_id: str) -> None:
    """What any change to a never-shared plan's mark needs, here or on its saved copy: plans are on, and
    its session isn't another account's."""
    from brindle import plans, visuals

    visuals.require_enabled()
    visuals._unlocked(plans._row(db, plan_id)["root_id"])


_NOT_SYNCED = ("The Library doesn't have this version of the plan yet, so it wasn't marked shipped. Try again once"
               " it has synced.")
_STILL_MARKED = ("This plan changed while it was being marked, so it isn't marked shipped here, but the Library still"
                 " shows it as shipped. Use Undo shipped there.")
_UNDONE_THERE = ("This plan changed while its mark was being undone. The Library no longer shows it as shipped;"
                 " check it here and try again.")


@contextmanager
def _mark_lock(db, key: str) -> Iterator[None]:
    """One Mark or Undo shipped at a time for a never-shared plan and its saved copy (``key``: the copy's
    document, else the plan), across threads and processes, from before the Library is asked until the plan
    here is written: so the answers to two presses are never written out of order."""
    import hashlib
    from pathlib import Path

    from brindle import filelock

    path = Path(db.path).resolve()
    lock = path.with_name(f".{path.name}.plan-marks") / hashlib.sha256(key.encode()).hexdigest()[:32]
    try:
        with filelock.locked(lock, blocking=False):
            yield
    except BlockingIOError as e:
        raise ServiceError("plan_busy", "This plan is already being marked. Try again in a moment.", 409) from e


def saved_rev(db, plan_id: str) -> int | None:
    """The Library's revision of never-shared plan ``plan_id``'s latest version, as saved from here; None
    when its saved copy isn't known to hold that version (older, or not saved from here), or stands for
    another copy of the plan here (``_local``), which the Library's mark would go on."""
    from brindle.pro import shared_docs

    doc_id = db.conn.execute("SELECT library_doc_id FROM plans WHERE id=?", (plan_id,)).fetchone()["library_doc_id"]
    if doc_id is None or _local(db, doc_id) != plan_id:
        return None
    latest = db.latest_plan_version(plan_id)
    saved = shared_docs._saved(db, plan_id)
    if latest is None or not shared_docs._holds_target(saved, (latest["rev"], latest["version"])):
        return None
    return saved["remote_rev"]


def _mark_state(db, plan_id: str) -> tuple:
    """What a mark on never-shared plan ``plan_id`` was checked against: all the same when it is written."""
    from brindle import plans

    p, v = plans._row(db, plan_id), db.latest_plan_version(plan_id)
    return (p["state"], p["rev"], p["root_id"],
            v and (v["version"], v["state"]))


def _move_private(db, plan_id: str, doc_id: str, to: str, expected: str | None = None, rev: int | None = None,
                  *, client=None, store=None) -> dict:
    """``move`` for never-shared plan ``plan_id``, whose ``_mark_lock`` the caller holds: the plan checked
    before the Library is asked is the one written after, and only if it is still as it was. The Library
    can't see that it is being updated here or has a newer version, so a mark is checked here."""
    from brindle import bus, plan_docs, plans

    with db.snapshot():     # what is checked, the revision sent and what is compared after are of one moment
        _require_open_here(db, plan_id)
        if to == COLUMN_SHIPPED:
            _require_approved(db, plans._row(db, plan_id))
            # The revision saved from here, never one the Library got some other way.
            saved = saved_rev(db, plan_id)
            if saved is None or rev not in (None, saved):
                raise ServiceError(NOT_SYNCED, _NOT_SYNCED, 409)
            rev = saved
        was = _mark_state(db, plan_id)
    block = _server(MOVE, doc_id, {"to": to, "expected": expected, "rev": rev}, client=client, store=store)
    try:
        with plan_docs.revision_guard(db, plan_id), db.tx() as c:
            _require_open_here(db, plan_id)
            shared = not _never_shared(db, plan_id)
            if not shared:
                if _mark_state(db, plan_id) != was:
                    raise ServiceError(CONFLICT, "This plan changed meanwhile.", 409)
                v = db.latest_plan_version(plan_id)
                if to == COLUMN_SHIPPED:
                    follow_mark(db, c, plan_id, {}, block, time.time())
                elif v is not None and v["state"] == plans.V_SHIPPED:
                    _mark_version(c, plan_id, v["version"], _unshipped(db, plan_id, v), time.time())
    except ServiceError as e:
        # Never put back from here: the mark there may by now be a newer one, set elsewhere.
        raise ServiceError(NOT_SYNCED, _STILL_MARKED if to == COLUMN_SHIPPED else _UNDONE_THERE, 409) from e
    if shared:      # shared while the Library answered: its ownership block is followed as any shared plan's
        _apply(db, doc_id, block, asked={plan_id: was[3][0]} if was[3] else {}, client=client, store=store)
        if to == COLUMN_APPROVED:
            _drop_own_mark(db, plan_id)
    p = plans._row(db, plan_id)
    bus.publish_agent(db, "visual.plan_changed", p["root_id"], visual=plan_id, rev=p["rev"])
    return _reply(block)


def _copy_marked_shipped(db, plan_id: str, *, client=None, store=None) -> str | None:
    """The saved copy of never-shared plan ``plan_id``, when the Library has it marked shipped. A Library
    that can't answer just now, or not until the person signs in, is an error, as its mark would bring the
    plan back as shipped; one that refuses this person (no copy there, no Library on their plan) has no mark
    they could undo."""
    from brindle import plans
    from brindle.daemon.routes_actions import refused_for_now

    doc_id = plans._row(db, plan_id)["library_doc_id"]
    if not doc_id:
        return None
    try:
        block = _read_design(doc_id, client=client, store=store).get("ownership")
    except ServiceError as e:
        if refused_for_now(e) or e.code == "signed_out" or e.extra.get("sign_in"):
            raise
        return None
    return doc_id if isinstance(block, dict) and _marked_shipped(block) else None


def move(db, doc_id: str, to: str, expected: str | None = None, *, rev: int | None = None,
         checked: dict[str, int] | None = None, client=None, store=None) -> dict:
    """Mark the shared plan of ``doc_id`` shipped, or move it back (``to``), on the Library first
    and then on the local copy. ``expected``: the column the person saw; ``rev``: the Library's
    revision of the version they were asked about. The mark goes on the version that is the plan's latest
    here when this is asked (``checked``: the version of a plan its caller checked), never on one approved
    while the Library answers. Answers ``PlanOwnershipReplyDTO``'s fields."""
    from brindle import bus, plans

    pid = _local(db, doc_id)
    if pid is not None and _never_shared(db, pid):
        with _mark_lock(db, doc_id):
            return _move_private(db, pid, doc_id, to, expected, rev, client=client, store=store)
    # Every copy here of the document: the block goes on the newest, which may not be the one asked about.
    asked = {r["id"]: r["version"] for r in db.conn.execute(
        "SELECT p.id, MAX(v.version) AS version FROM plans p JOIN plan_versions v ON v.plan_id=p.id"
        " WHERE p.library_doc_id=? GROUP BY p.id", (doc_id,))}
    asked.update(checked or {})
    block = _server(MOVE, doc_id, {"to": to, "expected": expected, "rev": rev}, client=client, store=store)
    _apply(db, doc_id, block, asked=asked, client=client, store=store)
    pid = pid or _local(db, doc_id)     # the copy that was here when asked, else one just imported
    if pid is not None:
        if to == COLUMN_APPROVED:
            _drop_own_mark(db, pid)
        p = plans._row(db, pid)
        bus.publish_agent(db, "visual.plan_changed", p["root_id"], visual=pid, rev=p["rev"])
    return _reply(block)


def _refuse_newer_version(db, plan_id: str | None, version: int | None) -> dict | None:
    """The plan's latest version, refused when the person was shown another one (``version``)."""
    latest = db.latest_plan_version(plan_id) if plan_id else None
    if version is not None and (latest is None or latest["version"] != version):
        raise ServiceError(CONFLICT, "This plan has a newer version now, so it wasn't marked shipped.", 409)
    return latest


def _library_rev(db, plan_id: str, v: dict) -> int | None:
    """The Library's revision holding version ``v`` of shared plan ``plan_id``: the one it was approved at, or,
    approved before it was shared or synced, the one its text was synced as. None when it has neither."""
    from brindle.pro import shared_docs

    if v["library_rev"] is not None:
        return v["library_rev"]
    share = db.conn.execute("SELECT * FROM plan_shares WHERE plan_id=?", (plan_id,)).fetchone()
    return shared_docs.library_rev(db, share, v["rev"]) if share is not None else None


def ship(db, ref: str, to: str, *, version: int | None = None, client=None, store=None) -> dict:
    """``PlanShipReplyDTO``'s fields: ``ref``'s plan marked shipped or moved back. A shared plan
    goes through the Library (``move``); a never-shared one is this machine's person's alone, but
    moving it back also takes off the mark the Library has on its saved copy.
    ``version``: the one the person was asked about; refused when the plan has a newer one."""
    from brindle import plans

    if to not in (COLUMN_APPROVED, COLUMN_SHIPPED):
        raise ServiceError(INVALID_REQUEST, "A plan is moved to \"shipped\" or back to \"approved\".", 422)
    pid, doc_id = _resolve(db, ref)
    if doc_id:
        latest = _refuse_newer_version(db, pid, version)
        # The Library refuses it when it has a version newer than this one, synced here or not.
        named = version is not None or (to == COLUMN_SHIPPED and latest is not None
                                        and plans._row(db, pid)["state"] != TAKEN)     # that copy isn't the plan now
        rev = _library_rev(db, pid, latest) if named else None
        if named and rev is None:       # without it the Library would ship whichever version it has
            raise ServiceError(CONFLICT, _NOT_SYNCED, 409)
        checked = {pid: latest["version"]} if latest else None
        block = move(db, doc_id, to, rev=rev, checked=checked, client=client, store=store)["ownership"]
        phase = "shipped" if _marked_shipped(block) else "building" if block.get("build") else "approved"
        return {"plan_id": pid, "phase": phase, "ownership": block}
    _require_open_here(db, pid)
    with _mark_lock(db, plans._row(db, pid)["library_doc_id"] or pid):
        if to == COLUMN_APPROVED:
            _refuse_newer_version(db, pid, version)
            if copy := _copy_marked_shipped(db, pid, client=client, store=store):
                # And the mark here with it, under an open draft too.
                _move_private(db, pid, copy, to, client=client, store=store)
                if not is_shipped(db, pid):
                    return {"plan_id": pid, "phase": plans.phase(db, pid), "ownership": None}
        _ship_here(db, pid, to, version)
    return {"plan_id": pid, "phase": plans.phase(db, pid), "ownership": None}


def _mark_version(c, plan_id: str, version: int, state: str, at: float) -> None:
    """The one writer of a version's shipped mark, on or off: ``state``, with shipped_at set to
    ``at`` when that is shipped, else cleared. ``paused_at`` holds only while it is paused, or
    was when shipped."""
    from brindle import plans

    c.execute("UPDATE plan_versions SET state=?, shipped_at=?, paused_at=CASE ? WHEN ? THEN COALESCE(paused_at, ?)"
              " WHEN ? THEN paused_at END WHERE plan_id=? AND version=?",
              (state, at if state == plans.V_SHIPPED else None, state, plans.V_PAUSED, at, plans.V_SHIPPED,
               plan_id, version))


def _ship_here(db, plan_id: str, to: str, version: int | None = None) -> None:
    """Ship or unship never-shared plan ``plan_id``, in one transaction: its latest version's
    mark alone, so an approved plan not yet built keeps its queued work waiting. Already so:
    nothing is written."""
    from brindle import bus, plan_docs, plans

    _require_open_here(db, plan_id)
    with plan_docs.revision_guard(db, plan_id), db.tx() as c:
        p = plans._row(db, plan_id)
        if c.execute("SELECT 1 FROM plan_shares WHERE plan_id=? AND doc_id IS NOT NULL", (plan_id,)).fetchone():
            raise ServiceError(CONFLICT, "This plan was shared while it was being moved. Try again.", 409)
        _refuse_newer_version(db, plan_id, version)
        v = db.latest_plan_version(plan_id)
        # Taking the mark off builds nothing, so a draft opened since stays open: the version goes back paused.
        undo = to == COLUMN_APPROVED and v is not None and v["state"] == plans.V_SHIPPED
        v = _require_approved(db, p, draft=undo)
        if (v["state"] == plans.V_SHIPPED) == (to == COLUMN_SHIPPED):
            return
        state = plans.V_SHIPPED if to == COLUMN_SHIPPED else _unshipped(db, plan_id, v)
        _mark_version(c, plan_id, v["version"], state, time.time())
    bus.publish_agent(db, "visual.plan_changed", p["root_id"], visual=plan_id, rev=p["rev"])


SHIP_READY = "plan_ship_ready"      # the Inbox kind of "Ready to ship?"


def _cards_done(db, p: dict) -> bool:
    """Whether every card of plan ``p``'s split could be merged: each has a merged task, a direct
    completion or a previous builder's merge. Cheaper than the board, which has the last word."""
    from brindle import plans

    done = {r["worker_id"] for r in db.conn.execute(
        "SELECT l.worker_id FROM (SELECT plan_id, worker_id, task_id FROM plan_tasks UNION ALL"
        " SELECT plan_id, worker_id, task_id FROM plan_milestone_tasks) l JOIN tasks t ON t.id=l.task_id"
        " WHERE l.plan_id=? AND t.state='merged'", (p["id"],))}
    done |= set(plans.direct_completion_records(db, p)) | inherited_done(db, p["id"], p["split"])
    return bool(p["split"]) and all(w["id"] in done for w in p["split"])


def ship_inbox_items(db, repo_root: str | None, me: str | None) -> list:
    """The Inbox's "Ready to ship?" (InboxItemDTO, kind ``plan_ship_ready``), worked out on each
    read: one per plan being built (its latest version, not one approved since) whose session first
    reached its goal since it began building the plan (one finished before says nothing about this
    plan, however often its checks run again), or whose split is all merged. A shared plan's only on the machine that holds its build, signed in as its owner
    ``me``; one several people build is ready when the Library says every part is, as this session's
    goal and merges cover only its own. Not yet dismisses the item for the version and the work
    left it shows (service.inbox._dismiss_key)."""
    from brindle import plan_parts, plan_progress, plans, visuals
    from brindle.db import GOAL_REACHED_MARK
    from brindle.service.dto import InboxActionDTO, InboxItemDTO

    if not visuals.enabled():
        return []
    out = []
    for r in db.conn.execute(
            "SELECT p.id, p.root_id, v.title, s.doc_id, s.owner FROM plans p JOIN visuals v ON v.id=p.id"
            " JOIN agents a ON a.id=p.root_id LEFT JOIN plan_shares s ON s.plan_id=p.id"
            " WHERE p.state IN ('open','approved') AND a.dismissed_at IS NULL ORDER BY p.created_at").fetchall():
        p = plans._row(db, r["id"])
        latest = db.latest_plan_version(p["id"])
        if (latest is None or latest["state"] != plans.V_BUILDING or plans._draft_open(p, latest)
                or (r["doc_id"] and (me is None or r["owner"] != me or not _holds_build(db, p["id"])))):
            continue
        root = db.get_agent(r["root_id"])
        ws = db.get_workspace(root.workspace_id)
        if ws is None or (repo_root and ws.repo_root != repo_root):
            continue
        goal = db.get_autopilot(root.id)
        since = latest["built_at"] or latest["approved_at"] or 0
        first = db.mark(root.id, GOAL_REACHED_MARK)
        reached = goal is not None and goal.state == "done" and first is not None and float(first) >= since
        built = plan_progress._built_plan(db, p)
        split = plan_parts.is_split(db, p["id"])
        if not (plan_parts.ready_to_ship(db, p["id"]) if split else reached or _cards_done(db, built)):
            continue
        cards = plans._board(db, built)
        left = [w for w in cards if w["state"] != "merged"]
        not_done = [w.get("title") or w["id"] for w in left]
        if not (split or reached or (cards and not not_done)):
            continue
        merged, total = len(cards) - len(not_done), len(cards)
        out.append(InboxItemDTO(
            kind=SHIP_READY, reason="ready to ship?", plan_id=p["id"], doc_id=r["doc_id"], title=r["title"],
            merged=merged, total=total, not_done=not_done, plan_version=latest["version"],
            request_id=json.dumps(sorted(w["id"] for w in left)),       # titles can repeat: Not yet goes by the ids
            detail=f"{merged} of {total} merged" + (f"; not done: {', '.join(not_done)}" if not_done else ""),
            agent_id=root.id, workspace_id=root.workspace_id, root_id=root.id,
            action=InboxActionDTO(method="POST", path=f"/v1/plans/{p['id']}/ship")))
    return out


def _require_approved(db, p: dict, *, draft: bool = False) -> dict:
    """Never-shared plan ``p``'s latest version, when its current revision is approved (a draft
    open on it, unless ``draft`` allows one, or a plan cancelled, is not)."""
    from brindle import plans

    v = db.latest_plan_version(p["id"])
    if (p["state"] not in ("open", "approved", plans.CLOSED) or v is None or (plans._draft_open(p, v) and not draft)
            or v["state"] not in (plans.V_APPROVED, plans.V_BUILDING, plans.V_SHIPPED)):
        raise ServiceError(NOT_APPROVED, "This plan's current revision isn't approved.", 409)
    return v


# Every task on a plan's cards, explicit assignments and milestone work (plans.card_task_link).
_CARD_TASKS = ("SELECT worker_id, task_id FROM plan_tasks WHERE plan_id=:plan"
               " UNION SELECT worker_id, task_id FROM plan_milestone_tasks WHERE plan_id=:plan")


def _started(db, plan_id: str) -> bool:
    """Whether any work of the plan has started here: a worker's task, or a card the supervisor
    completed itself."""
    from brindle import plans, tasks

    if plans.direct_completion_records(db, plans._row(db, plan_id)):
        return True
    for r in db.conn.execute(_CARD_TASKS, {"plan": plan_id}).fetchall():
        task = db.get_task(r["task_id"])
        if task is not None and task.state not in ("pending", tasks.UNANSWERED, "cancelled"):
            return True
    return False


def _running(db, plan_id: str) -> list[str]:
    """The split workers of the plan with a worker running (or starting) on them."""
    from brindle import plans, tasks

    out = []
    for r in db.conn.execute(_CARD_TASKS, {"plan": plan_id}).fetchall():
        task = db.get_task(r["task_id"])
        if task is None:
            continue
        state = plans._task_state(db, task)
        if state in RUNNING or (state == "queued" and task.state not in ("pending", tasks.UNANSWERED)):
            out.append(r["worker_id"])
    return list(dict.fromkeys(out))


def _refuse_other_plan(db, root_id: str, plan_id: str | None) -> None:
    """Refuse when session ``root_id`` holds a plan other than ``plan_id``: one not yet shipped,
    or one marked shipped before its Build, which the session's queued work still waits behind."""
    from brindle import plans, sessions

    other = next((i for i in sessions.live_plans(db, root_id)
                  if i != plan_id and (plans._row(db, i)["state"] in plans.HOLDING or not is_shipped(db, i))), None)
    if other is not None:
        raise ServiceError(SESSION_HAS_PLAN, f"Session {root_id} already holds plan {other}.", 409)


def _open_session(db, root_id: str):
    """The supervisor of session ``root_id``, which a plan is linked to: refused once it is closed."""
    root = db.get_agent(root_id)
    if root is None or root.dismissed_at is not None or db.get_workspace(root.workspace_id) is None:
        raise ServiceError(NOT_FOUND, f"There is no open session {root_id} to link a plan to.", 404)
    return root


def _refuse_busy_holder(db, plan_id: str, root_id: str) -> None:
    """Refuse to move plan ``plan_id`` into ``root_id`` while a worker runs on it elsewhere."""
    from brindle import plans

    holder = plans._row(db, plan_id)["root_id"]
    running = _running(db, plan_id) if holder != root_id else []
    if running:
        raise ServiceError(TASK_RUNNING, f"Session {holder} has a worker running on this plan "
                           f"({', '.join(running)}): stop it first.", 409)


def _session_repos(db, root_id: str) -> list[str]:
    from brindle import repos

    return [root for _, root in repos.session_roots(db, root_id)]


def _refuse_other_repo(db, plan_id: str | None, root_id: str, repo_root: str | None = None) -> None:
    """Refuse to link plan ``plan_id``, here already or else imported for ``repo_root``, to a session
    not working in its repository."""
    if plan_id is not None:
        repo_root = db.conn.execute("SELECT repo_root FROM visuals WHERE id=?", (plan_id,)).fetchone()["repo_root"]
    if repo_root not in _session_repos(db, root_id):
        raise ServiceError(NOT_CLONED, f"This plan is for {repo_root}: link it to a session there.", 409)


def _refuse_open_draft(db, p: dict, v: dict | None) -> None:
    """Refuse to link a plan under revision here: the link would build over the draft."""
    from brindle import plans

    if p["state"] in plans.HOLDING and plans._draft_open(p, v):
        raise ServiceError(NOT_APPROVED, "A new draft of this plan is open here: finish or discard it first.", 409)


def _queue_linked(db, c, plan_id: str, root_id: str, block: dict | None, feedback: list[str] | None = None) -> int:
    """The message telling the supervisor a link gives plan ``plan_id`` to (``--session`` may name
    another one), queued in the transaction that moves or imports it. A comparison with the code, or
    an update to as-built, the session before it was asked for is asked of this one, unless that
    request was still undelivered and came with the plan (``sessions._move_plan``). ``feedback``: what a
    Build would tell it of the person's picks and comments, when the link starts the build."""
    from brindle import plan_as_built, plans, redact

    plans.settle_plan_offer(c, root_id)
    text = (f"Plan {plan_id} is now linked to this session: you are building it. {plans.build_instructions(plan_id)} "
            f"Link each task to its card with plan_worker={plan_id}:<card>.")
    done = _done(db, plan_id, block)
    if done:
        text += " Already merged: " + ", ".join(done) + "."
    text = "\n".join([text, *(feedback or [])])
    owed = plan_as_built.owed_message(c, plans._row(db, plan_id), db.latest_plan_version(plan_id)["version"])
    if owed is not None and c.execute("SELECT 1 FROM inbox WHERE agent_id=? AND delivered_at IS NULL"
                                      " AND instr(body, ?) > 0", (root_id, redact.mask(owed))).fetchone() is None:
        text += "\n\n" + owed
    return plans._queue_message(c, root_id, text, plan_id=plan_id)


def _moved_meanwhile(holder: str) -> ServiceError:
    return ServiceError(CLAIMED, f"Session {holder} linked this plan just now.", 409,
                        holder={"id": holder, "name": f"session {holder}"}, since=None)


def _copy(db, doc_id: str, me: str, root_id: str) -> str | None:
    """Account ``me``'s local copy of the plan of ``doc_id`` that a link brings into ``root_id``:
    one it holds already, else a live one, one taken from this person, or an approved one whose
    session ended. None: the plan is imported."""
    from brindle import plans

    for row in db.conn.execute(
            "SELECT p.id, p.state FROM plans p JOIN plan_shares s ON s.plan_id=p.id WHERE s.doc_id=? AND s.owner=?"
            " AND p.state IN ('open','redirected','approved',?,?)"
            " ORDER BY (p.root_id=?) DESC, p.state=?, p.created_at DESC, p.rowid DESC",
            (doc_id, me, TAKEN, plans.CLOSED, root_id, plans.CLOSED)).fetchall():
        if row["state"] != plans.CLOSED or any(
                v["state"] not in (plans.V_ASKING, plans.V_ARCHIVED) for v in db.plan_versions(row["id"])):
            return row["id"]
    return None


def _done(db, plan_id: str, block: dict | None) -> list[str]:
    """The split workers already merged: those the Library's last release names, and those
    merged here."""
    from brindle import plans

    last = (block or {}).get("last_release") or {}
    named = [w for w in last.get("done") or [] if isinstance(w, str)]
    here = [w["id"] for w in plans._board(db, plans._row(db, plan_id)) if w["state"] == "merged"]
    return list(dict.fromkeys([*named, *here]))


def link_session(db, ref: str, session: str, *, reply=None, client=None, store=None) -> dict:
    """"This session is building it": the plan ``ref`` names (a local plan id, a Library document
    id or link) attached to the session of agent ``session``, approved and building there. A
    shared plan is claimed on the Library as the board's Build claims it, then brought from
    wherever this machine holds it, or imported; a never-shared one moves here. A repeat
    changes nothing, or finishes the local step an earlier link didn't. ``reply``: the work it
    releases waits for that to be written, as Build's does (``plans.ApprovalReply``). Answers
    ``PlanLinkReplyDTO``'s fields."""
    from brindle import autopilot, visuals

    visuals.require_enabled()
    agent = db.get_agent(session)
    root = _open_session(db, autopilot.root_of(db, agent.id) if agent else session)
    visuals._unlocked(root.id)
    pid, doc_id = _resolve(db, ref)
    if doc_id:
        return _link_shared(db, doc_id, root.id, reply=reply, client=client, store=store)
    return _link_here(db, pid, root.id, reply=reply)


def _link_here(db, plan_id: str, root_id: str, *, reply=None) -> dict:
    """``link_session`` of a never-shared plan: the move is one transaction, made only while the
    session holding it is still the one seen here."""
    from brindle import plans, visuals

    p = plans._row(db, plan_id)
    _refuse_as_built(_require_approved(db, p))
    visuals._unlocked(p["root_id"])
    _refuse_other_plan(db, root_id, plan_id)
    _refuse_other_repo(db, plan_id, root_id)
    _refuse_busy_holder(db, plan_id, root_id)
    _attach(db, plan_id, root_id, seen=p["root_id"], reply=reply)
    return {"plan_id": plan_id, "rev": plans._row(db, plan_id)["rev"], "done": _done(db, plan_id, None),
            "session": root_id}


def _shared_row(c, plan_id: str) -> dict:
    """The owner and ownership fields a shared plan is linked with, refused once it was cancelled here
    or is no longer shared: either drops its share."""
    row = c.execute("SELECT owner, review FROM plan_shares WHERE plan_id=? AND doc_id IS NOT NULL",
                    (plan_id,)).fetchone()
    if row is None:
        raise ServiceError(CONFLICT, "This plan was cancelled or stopped being shared while it was being linked.", 409)
    return row


def _refuse_as_built(v: dict | None) -> None:
    """Refuse to link a plan whose version ``v`` is as built, as its Build is refused."""
    from brindle import plans

    if v is not None and v["as_built_commit"] is not None:
        raise plans.nothing_to_build(v["version"])


def _refuse_as_built_there(db, doc_id: str, view: dict) -> None:
    """Refuse, before anything is claimed or imported, the Library's revision ``view`` when it is as
    built: by its mark, or by a version here, as the Library may hold it with none (as_built_write)."""
    from brindle import plans

    if view.get("as_built") is True or db.conn.execute(
            "SELECT 1 FROM plan_versions v JOIN plan_shares s ON s.plan_id=v.plan_id"
            " WHERE s.doc_id=? AND v.library_rev=? AND v.as_built_commit IS NOT NULL", (doc_id, view["rev"])).fetchone():
        raise plans.nothing_to_build()


def _same_text(p: dict, new: dict) -> bool:
    """Whether copy ``p`` reads as the Library's revision ``new`` (``_content``) does."""
    return (p["markdown"], p["split"], p["decisions"]) == (new["markdown"], new["split"], new["decisions"])


def _refuse_unsent(p: dict, v: dict | None, new: dict) -> None:
    """Refuse a link that would put the Library's revision ``new`` over ``v``, a version of copy ``p``
    that hasn't reached the Library: the session would build the older plan."""
    if p["state"] != TAKEN and v is not None and v["library_rev"] is None and not _same_text(p, new):
        raise ServiceError(CONFLICT, f"Version {v['version']} of this plan hasn't reached the Library yet, which "
                           "still has an earlier one. Link it again once it has.", 409)


def _revised_since(v: dict | None, rev: int) -> bool:
    """Whether the Library's revision ``rev`` is newer than ``v``, a version here that is as built."""
    return (v is not None and v["as_built_commit"] is not None and type(v["library_rev"]) is int
            and rev > v["library_rev"])


def _link_shared(db, doc_id: str, root_id: str, *, reply=None, client=None, store=None) -> dict:
    """``link_session`` of a shared plan: every check, then the Library's build claim (nothing
    local before it is accepted), then the local copy moved or imported."""
    from brindle import plans, visuals

    me, org = _account(client, store)
    if me is None:
        raise _signed_out()

    def holder() -> str | None:
        copy = _copy(db, doc_id, me, root_id)
        return plans._row(db, copy)["root_id"] if copy else None

    seen = holder()
    with _building(db, doc_id):
        pid = _copy(db, doc_id, me, root_id)
        now = holder()
        if now not in (seen, root_id):
            raise _moved_meanwhile(now)         # two links at once: the first wins
        _refuse_other_plan(db, root_id, pid)
        if pid is not None:
            p = plans._row(db, pid)
            visuals._unlocked(p["root_id"])
            _refuse_other_repo(db, pid, root_id)
            _refuse_busy_holder(db, pid, root_id)
            _refuse_open_draft(db, p, db.latest_plan_version(pid))
            latest = db.latest_plan_version(pid)
            if p["state"] != TAKEN and latest is not None and latest["library_rev"] is None:
                _refuse_as_built(latest)        # not on the Library yet; else its answer below decides
        view = _read_design(doc_id, client=client, store=store)
        if type(view.get("rev")) is not int:
            raise ServiceError("upstream", "The Library's answer couldn't be read.", 502)
        new = _content(view)                    # an unreadable revision stops here, before the claim
        _refuse_as_built_there(db, doc_id, view)
        if pid is not None:
            _refuse_unsent(p, latest, new)
        detail = _detail(doc_id, client=client, store=store)
        view = {**view, "title": detail.get("title")}
        repo_root = None
        if pid is None:
            repo_root = _checkout(db, detail.get("repo_key"), org, roots=_session_repos(db, root_id), client=client,
                                  store=store)
        else:      # approved here and not signed on the Library yet: signed first, as its own Build does
            row = _shared_row(db.conn, pid)     # again: sharing may have stopped during the Library calls
            if (_approved_version(db, pid)[1] == view["rev"]
                    and _sign_off_owed(db, pid, _loads(row["review"]), row["owner"], view["rev"])):
                try:
                    _sign_approval(db, p, doc_id, view["rev"], client=client, store=store)
                except Exception:  # noqa: BLE001 - the build route answers for itself
                    log.info("brindle: couldn't sign plan %s's approval before linking it", pid, exc_info=True)
        block = _server(BUILD, doc_id, {"rev": view["rev"]}, client=client, store=store)
        imported = pid is None
        try:
            if imported:
                pid = import_plan(db, doc_id, view, block, root_id=root_id, org_id=org, link=True,
                                  repo_root=repo_root, reply=reply)
            else:
                _attach(db, pid, root_id, view=view, block=block, reply=reply)
        except ServiceError as e:
            if e.code == CLAIMED:       # another link of this account won: the claim is that session's
                raise
            raise ServiceError(e.code, f"{e.message} {CLAIM_KEPT}", e.http_status, **e.extra) from e
        if imported and not (reply and reply.held):
            plans._dispatch_approved_tasks(db, root_id)
    return {"plan_id": pid, "rev": view["rev"], "done": _done(db, pid, block), "session": root_id}


def _attach(db, plan_id: str, root_id: str, *, view: dict | None = None, block: dict | None = None,
            seen: str | None = None, reply=None) -> None:
    """Local plan ``plan_id``, approved and building, in session ``root_id``, in one transaction:
    handover's plan move from the session holding it (whose queued work behind it is held for its
    supervisor, and whose unmerged cards can be assigned again), the version building (the
    Library's revision ``view`` adopted when this copy has another), the Library's ``block`` kept,
    and a ``taken`` copy brought back. A session it moves to, or whose build it starts, is told in the
    same transaction.
    ``seen``: refuse when the holder is no longer that session; refused too while a draft is open,
    when the plan was cancelled, or began or stopped being shared, since it was read, or when
    ``block`` is older than what this copy holds (the plan was shipped, say, while the link waited
    for it). A failure leaves the plan, its pages included, where it was.
    ``reply``: as ``link_session``'s. Writes nothing that already holds."""
    from brindle import agents, bus, plan_docs, plans, sessions

    at = time.time()
    new = _content(view) if view is not None else None
    queued = linked = None
    with sessions.pages_put_back() as pages, plan_docs.revision_guard(db, plan_id), db.tx() as c:
        _open_session(db, root_id)      # again: it may have closed, or dropped the repository, during the Library calls
        _refuse_other_repo(db, plan_id, root_id)
        p = plans._row(db, plan_id)
        old = p["root_id"]
        if seen is not None and old != seen and old != root_id:
            raise _moved_meanwhile(old)
        v = db.latest_plan_version(plan_id)
        _refuse_open_draft(db, p, v)    # again: one may have been opened during the Library calls
        if block is None:               # never shared when it was read
            _require_approved(db, p)
            if c.execute("SELECT 1 FROM plan_shares WHERE plan_id=? AND doc_id IS NOT NULL", (plan_id,)).fetchone():
                raise ServiceError(CONFLICT, "This plan was shared while it was being linked. Link it again.", 409)
        elif older(block, _loads(_shared_row(c, plan_id)["review"])):
            raise ServiceError(CONFLICT, "This plan changed on the Library while it was being linked.", 409)
        repo_root = c.execute("SELECT repo_root FROM visuals WHERE id=?", (plan_id,)).fetchone()["repo_root"]
        held: list = []
        if old != root_id:
            _refuse_other_plan(db, root_id, plan_id)
            _refuse_busy_holder(db, plan_id, root_id)
            held = plans._hold_for_supervisor(c, old, plan_id, at)
            for links in ("plan_tasks", "plan_milestone_tasks"):
                c.execute(f"DELETE FROM {links} WHERE plan_id=? AND task_id IN"
                          " (SELECT id FROM tasks WHERE state<>'merged')", (plan_id,))
        rev = p["rev"]
        stale = view is not None and (v is None or v["library_rev"] != view["rev"] or plans._draft_open(p, v))
        revised = view is not None and _revised_since(v, view["rev"])
        if stale and not revised:
            _refuse_unsent(p, v, new)   # again: it may have been approved during the Library calls
            if (v is not None and v["as_built_commit"] is None and type(v["library_rev"]) is int
                    and v["library_rev"] > view["rev"]):
                raise ServiceError(CONFLICT, "A newer version of this plan was approved while it was being linked.", 409)
        if stale and not revised and v is not None and not plans._draft_open(p, v) and _same_text(p, new):
            c.execute("UPDATE plan_versions SET library_rev=? WHERE plan_id=? AND version=?",
                      (view["rev"], plan_id, v["version"]))
            stale = False
        if not revised and (p["state"] != TAKEN or not stale):
            _refuse_as_built(v)         # again: it may have been updated during the Library calls
        title = feedback = None
        if not stale and v["built_at"] is None:     # this link starts its build, as a Build does
            feedback = plans.build_feedback(db, c, p, v)
        if stale:
            rev, title = _adopt(db, c, p, view, new, block, at)
        else:
            if v["state"] != plans.V_BUILDING:
                _mark_version(c, plan_id, v["version"], plans.V_BUILDING, at)
            if old != root_id or v["built_at"] is None:     # when the session building it now began
                c.execute("UPDATE plan_versions SET built_at=? WHERE plan_id=? AND version=?",
                          (at, plan_id, v["version"]))
        latest = c.execute("SELECT MAX(version) FROM plan_versions WHERE plan_id=?", (plan_id,)).fetchone()[0]
        c.execute("UPDATE plan_versions SET state=?, archived_at=? WHERE plan_id=? AND version<? AND state<>?",
                  (plans.V_ARCHIVED, at, plan_id, latest, plans.V_ARCHIVED))
        if p["state"] != "approved":
            if p["state"] == TAKEN:
                plan_docs.record_event(c, plan_id, f"{RETURNED}:{int(at)}", RETURNED, plan_docs.PERSON, at, rev=rev)
            c.execute("UPDATE plans SET state='approved', updated_at=? WHERE id=?", (at, plan_id))
        if block is not None:
            _keep_block(db, c, p, block, at)
        if old != root_id:
            sessions._move_plan(c, plan_id, old, root_id)
            holder = db.get_agent(old)
            if holder is not None and holder.dismissed_at is None:
                text = f"Plan {plan_id} was linked to session {root_id}, which is building it now."
                if held:
                    text += (" The tasks you assigned behind it are held: decide each with start_now or "
                             "cancel_task: " + ", ".join(t["id"] for t in held) + ".")
                queued = plans._queue_message(c, old, text, plan_id=plan_id)
            try:
                sessions._move_pages(old, root_id, [(plan_id, repo_root)], pages, target_repo=repo_root)
            except OSError as e:
                raise ServiceError("plan_pages", f"Couldn't move the saved pages of plan {plan_id}, so it stays "
                                   f"in session {old}. Link it again.", 409) from e
        if old != root_id or feedback is not None or title is not None:    # or its text was replaced
            linked = _queue_linked(db, c, plan_id, root_id, block, feedback)
            if reply is not None:
                reply.hold(db, plan_id, root_id)
        # Milestone work the session queued before the plan was building there, as a Build links it.
        plans._link_queued_milestones(db, c, root_id)
        if title is not None:   # last: its page is written where the session's pages now are
            _show_adopted(c, plan_id, root_id, repo_root, title, new["markdown"], at)
    bus.publish_agent(db, "visual.plan_changed", root_id, visual=plan_id, rev=rev)
    if old != root_id:
        bus.publish(db, "visual.removed", repo_root=repo_root, root_id=old, visual=plan_id)
    if queued is not None:
        bus.publish_agent(db, "message.queued", old, message_id=queued, sender_id=None)
        try:
            agents.flush(db, old)
        except Exception:  # noqa: BLE001 - it stays queued: the supervisor gets it at its next turn
            log.warning("brindle: couldn't tell %s that plan %s moved; it stays queued", old, plan_id, exc_info=True)
    if linked is not None:
        _told(db, plans._row(db, plan_id), linked)
    if not (reply and reply.held):
        plans._dispatch_approved_tasks(db, root_id)


def _adopt(db, c, p: dict, view: dict, new: dict, block: dict, at: float) -> tuple[int, str]:
    """The Library's revision ``view`` as the copy's newest, building version (it was written
    while another machine held the plan), in the caller's transaction. Returns the local rev and
    its title; the caller writes its page (``_show_adopted``)."""
    from brindle import plan_docs, plans
    from brindle.pro import shared_docs

    rev = db.next_plan_rev(c, p["id"])
    author = plan_docs.TEAMMATE + ((block.get("author") or {}).get("id") or "")
    title = view.get("title") or plans._title(new["markdown"]) or _title_of(db, p)
    plan_docs.insert_revision(c, p["id"], rev, author, IMPORT, new["lede"], new["sections"], new["markdown"],
                              new["decisions"], new["split"], new["ask"], [s["id"] for s in new["sections"]], at,
                              title=title)
    version = plans._next_version(c, p["id"], view["rev"], view.get("versions"))
    c.execute("INSERT INTO plan_versions (plan_id, version, rev, state, asked_by, asked_at, approved_at, built_at,"
              " library_rev) VALUES (?,?,?,?,?,?,?,?,?)",
              (p["id"], version, rev, plans.V_BUILDING, author, at, at, at, view["rev"]))
    # The verdict and votes of the text it replaces are not this one's: the author's picks are, as in import_plan.
    writer = author.removeprefix(plan_docs.TEAMMATE)
    me = c.execute("SELECT owner FROM plan_shares WHERE plan_id=?", (p["id"],)).fetchone()["owner"]
    picks = _author_picks(view, new["decisions"], writer)
    c.execute("UPDATE plans SET rev=?, markdown=?, decisions=?, split=?, ask=?, decision=? WHERE id=?",
              (rev, new["markdown"], json.dumps(new["decisions"]), json.dumps(new["split"]), new["ask"],
               json.dumps(_built_verdict(picks, me, at, rev)), p["id"]))
    voter = plan_docs.PERSON if writer == me else author
    c.executemany("INSERT OR REPLACE INTO plan_votes (plan_id, decision_id, voter, option_id, rev, at)"
                  " VALUES (?,?,?,?,?,?)", [(p["id"], d, voter, option, rev, at) for d, option in picks.items()])
    c.execute("UPDATE plan_shares SET remote_rev=?, local_rev=? WHERE plan_id=?", (view["rev"], rev, p["id"]))
    shared_docs._remember(db, p["id"], view, connection=c)
    return rev, title


def _show_adopted(c, plan_id: str, root_id: str, repo_root: str, title: str, markdown: str, at: float) -> None:
    """The adopted text as the plan's next page, in the session holding it, in the caller's
    transaction."""
    from brindle import plans, visuals

    shown = 1 + c.execute("SELECT rev FROM visuals WHERE id=?", (plan_id,)).fetchone()[0]
    title = title[:visuals.MAX_TITLE]
    path = visuals.page_path(repo_root, root_id, plan_id, shown)
    visuals._private_dir(visuals.store_root(repo_root))
    visuals._write_atomic(path, plans._page(title, markdown).encode("utf-8"))
    c.execute("UPDATE visuals SET rev=?, title=?, updated_at=? WHERE id=?", (shown, title, at, plan_id))


def _keep_block(db, c, p: dict, block: dict, at: float) -> None:
    """A build claim's ``block`` on copy ``p``, in the caller's transaction: its ownership fields,
    the claim in its history, and, on an imported copy, the work the builder before merged."""
    from brindle import plan_docs

    share = c.execute("SELECT owner, review FROM plan_shares WHERE plan_id=?", (p["id"],)).fetchone()
    held = _loads(share["review"])
    review = {**held, **{k: block[k] for k in OWNERSHIP_KEYS if k in block}}
    c.execute("UPDATE plan_shares SET review=?, approve_wanted=NULL WHERE plan_id=?",
              (json.dumps(review, sort_keys=True), p["id"]))
    follow_mark(db, c, p["id"], held, review, at)
    build = block.get("build") or {}
    plan_docs.record_event(c, p["id"], f"built:{build.get('at')}", "built", share["owner"], at, rev=p["rev"])
    row = c.execute("SELECT origin FROM plans WHERE id=?", (p["id"],)).fetchone()
    done = (block.get("last_release") or {}).get("done")
    if row["origin"] and done:
        origin = _loads(row["origin"])
        origin["done"] = list(dict.fromkeys([*(origin.get("done") or []), *done]))
        c.execute("UPDATE plans SET origin=? WHERE id=?", (json.dumps(origin), p["id"]))
