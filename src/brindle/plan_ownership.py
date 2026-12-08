"""Plan ownership (docs/design/plan-ownership-spec.md): who owns a shared plan and
who builds it, as the Library records them.

The server's plan record holds the owner and the build claim; every change of
either is one conditional write there. brindle passes the person's take,
assign, build and release through to the server (``review_policies.ask`` or
``analysis_docs._call``), imports a plan this machine builds, and publishes its
progress. Requests to the server are plain dicts, as every other Library call
here; the reply's ownership block is one DTO (``service.dto.PlanOwnershipDTO``).

This module fixes the contract: the routes on both hops, the request bodies,
the refusal codes, the local state ``taken`` and the ``plans.origin`` shape.
The functions that do the work are stubs until their tasks replace them; the
spec's stub table lists each one and the task that replaces it.
"""

from __future__ import annotations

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

TAKE, ASSIGN, BUILD, RELEASE, ADMIN_RELEASE, PROGRESS, SYNC = (
    "take", "assign", "build", "release", "admin-release", "progress", "sync")

# The server's routes, under the design's existing prefix.
SERVER_PATH = "/analysis-docs/{doc_id}/design/ownership/{action}"
SERVER_METHOD = {TAKE: "POST", ASSIGN: "POST", BUILD: "POST", RELEASE: "POST", ADMIN_RELEASE: "POST",
                 PROGRESS: "PUT", SYNC: "POST"}
# The daemon's routes for the app, addressed by Library document (the person may have no
# local plan). Progress and sync have none: only brindle sends them.
LOCAL_PATH = "/v1/library/designs/{doc_id}/ownership/{action}"
LOCAL_ACTIONS = (TAKE, ASSIGN, BUILD, RELEASE, ADMIN_RELEASE)

# -- refusals -----------------------------------------------------------------------------
# The server answers in its one error format, {"error": code, "error_description": text,
# **extra}; the daemon answers the app in its own, {"error": {"code", "message", **extra}}.

INVALID_TOKEN = "invalid_token"               # 401: the sign-in was refused
NOT_FOUND = "not_found"                       # 404: the plan cannot be read (or is not a design); assign:
                                              # the assignee cannot read it or is not in its people org
INVALID_REQUEST = "invalid_request"           # 422: the body failed the server's model; extra fields
OWNERSHIP_OFF = "ownership_off"               # 403: the server's setting has the actions off
FORBIDDEN = "forbidden"                       # 403: the caller may not do this to this plan
CONFLICT = "conflict"                         # 409: the plan kept changing under the write; read it again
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
# TAKEN (409, extra holder and since) is also the server's code for a take that lost.

# Refusals every server route may give (fixtures common.<code>.json); the server's
# 403 switch_off, 403 team_plan_required and 503 key_unavailable, which every design
# write gives, are passed on the same way and have no fixture.
COMMON_REFUSALS: tuple[str, ...] = (INVALID_TOKEN, NOT_FOUND, INVALID_REQUEST, CONFLICT, OWNERSHIP_OFF)
# The ones ``refusal`` passes on to the app: a 401 is answered by the sign-in layer, as
# 401 ``signed_out``, before it reaches this module, as on every Library call.
LOCAL_COMMON_REFUSALS: tuple[str, ...] = tuple(c for c in COMMON_REFUSALS if c != INVALID_TOKEN)
# Each route's own refusals (fixtures <route>.<code>.json).
REFUSALS: dict[str, tuple[str, ...]] = {
    TAKE: (FORBIDDEN, TAKEN, CLAIMED, SHIPPED, NOT_APPROVED, AWAITING_OWNER_SYNC),
    ASSIGN: (FORBIDDEN, NOT_FOUND, TASK_RUNNING, SHIPPED, NOT_APPROVED, AWAITING_OWNER_SYNC, INVALID_WORKER),
    BUILD: (FORBIDDEN, CLAIMED, SHIPPED, STALE, NOT_A_VERSION, NOT_APPROVED, AWAITING_OWNER_SYNC),
    RELEASE: (FORBIDDEN, TASK_RUNNING, SHIPPED, NOT_SHARED, NOT_APPROVED, AWAITING_OWNER_SYNC, INVALID_WORKER),
    ADMIN_RELEASE: (FORBIDDEN, SHIPPED, INVALID_REQUEST),
    PROGRESS: (FORBIDDEN, INVALID_WORKER),
    SYNC: (FORBIDDEN,),
}
# Refusals the daemon gives before it calls the server, by local route.
LOCAL_REFUSALS: dict[str, tuple[str, ...]] = {BUILD: (NOT_CLONED,)}
# What a refusal carries besides its code and text, by code.
REFUSAL_EXTRA = {TAKEN: ("holder", "since"), CLAIMED: ("holder", "since"), AWAITING_OWNER_SYNC: ("holder",),
                 STALE: ("rev",), NOT_A_VERSION: ("rev",), INVALID_REQUEST: ("fields",)}


def request(action: str, doc_id: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
    """The server request for ``action`` on Library document ``doc_id``: ``{method, path, body}``.
    Bodies (absent fields are left out, never sent as null; times are the server's whole
    seconds, echoed unchanged):
    take ``{}``; assign ``{to, note?, done?, branches?}`` (the last three when a started build
    is given up, as release); build ``{rev}``; release ``{note?, done?, branches?}``;
    admin-release ``{reason}``; progress ``{claim: build.at, workers: [{id, state}], session?:
    the supervisor's agent id}``; sync ``{repo_key?}`` (the plan's repository key, sent until
    the server holds one)."""
    return {"method": SERVER_METHOD[action], "path": SERVER_PATH.format(doc_id=doc_id, action=action),
            "body": {k: v for k, v in (body or {}).items() if v is not None}}


def refusal(status: int, resp: dict[str, Any]) -> ServiceError:
    """The server's refusal of an ownership write as the daemon's error to the app:
    the same status and code, its text as the message, and the extra fields its code
    carries (``REFUSAL_EXTRA``), so the loser of a race is shown who won."""
    code = resp.get("error") if isinstance(resp.get("error"), str) and resp.get("error") else "http"
    text = resp.get("error_description")
    extra = {k: resp[k] for k in REFUSAL_EXTRA.get(code, ()) if k in resp}
    return ServiceError(code, text if isinstance(text, str) and text.strip() else f"HTTP {status}", status, **extra)


# -- stored shapes --------------------------------------------------------------------------


class Origin(TypedDict):
    """``plans.origin`` (JSON, NULL for a plan written on this machine): where an imported
    plan came from. Shown as "written by <author>, built by you"; a second import of the
    same Library document finds the plan by ``doc_id``."""

    doc_id: str
    rev: int            # the Library revision imported (the approved version's)
    author: str         # account id of the plan's author (created_by)
    built_at: int       # when this machine's Build claimed it: the server's build.at, whole seconds
    from_owner: str | None   # account id that owned it before the Build; None when unassigned


# -- stubs: replaced by the tasks named in the spec's stub table ----------------------------


def take(db, doc_id: str, *, client=None, store=None) -> dict:
    """POST take; stores the returned ownership block. Replaced by w6."""
    raise NotImplementedError("plan_ownership.take: w6")


def assign(db, doc_id: str, to: str, *, client=None, store=None) -> dict:
    """POST assign ``{to}``; stores the returned ownership block. Replaced by w6."""
    raise NotImplementedError("plan_ownership.assign: w6")


def release(db, doc_id: str, note: str | None = None, *, stop_workers: bool = False, client=None,
            store=None) -> dict:
    """The person's Release: of an unbuilt plan, a pass-through; of a build this machine
    holds, ``release_build``. Replaced by w7."""
    raise NotImplementedError("plan_ownership.release: w7")


def admin_release(db, doc_id: str, reason: str, *, client=None, store=None) -> dict:
    """POST admin-release ``{reason}``. Replaced by w6."""
    raise NotImplementedError("plan_ownership.admin_release: w6")


def build_from_board(db, doc_id: str, rev: int, *, reply=None, client=None, store=None) -> dict:
    """Local checks, the server's build at ``rev``, ``import_plan``, a new session; each step
    skipped when already done, so calling it again resumes. Replaced by w6."""
    raise NotImplementedError("plan_ownership.build_from_board: w6")


def import_plan(db, doc_id: str, view: dict, ownership: dict, *, root_id: str) -> str:
    """The local plan, already approved, for Library document ``doc_id``, held by the session
    whose root is ``root_id`` (the supervisor ``build_from_board`` created, launch deferred), in
    one transaction: its row with ``origin``, its revision (source ``import``) and its
    ``plan_shares`` row. Each decision's pick is the option whose ``view["decisions"][i]["votes"]``
    include ``ownership["author"]["id"]`` (the author's vote), never ``confirmed``, which is the
    viewer's own vote. Returns the plan id. Replaced by w6."""
    raise NotImplementedError("plan_ownership.import_plan: w6")


def release_build(db, plan_id: str, note: str | None = None, *, client=None, store=None) -> dict:
    """Refused while a task runs; records merged workers and branch names; POST release;
    the local plan becomes ``taken``. Replaced by w7."""
    raise NotImplementedError("plan_ownership.release_build: w7")


def apply_ownership(db, plan_id: str, block: dict) -> None:
    """At sync: stores ``block`` in ``plan_shares.review``; moves a copy this account no
    longer owns to ``taken``; resumes a build this account holds but has not imported.
    Replaced by w7."""
    raise NotImplementedError("plan_ownership.apply_ownership: w7")


def sync_owner(db, plan_id: str, *, client=None, store=None) -> dict:
    """The owner's first sync of a shared plan on an upgraded app: the approval sign-off if
    the plan has no gate and was approved here, the build claim and progress if this machine
    builds it, then POST sync ``{repo_key?}`` (the key of the plan's primary repository while
    the server holds none). Replaced by w7."""
    raise NotImplementedError("plan_ownership.sync_owner: w7")


def publish_progress(db, plan_id: str, *, client=None, store=None) -> bool:
    """PUT progress with ``plans._board``'s states, the claim they belong to (``build.at``,
    unchanged) and the supervisor's agent id as ``session``. Replaced by w8."""
    raise NotImplementedError("plan_ownership.publish_progress: w8")
