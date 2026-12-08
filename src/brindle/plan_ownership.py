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
    same Library document finds the plan by ``doc_id`` and ``rev`` while it is live, this
    account's and in a session not closed (``_imported``)."""

    doc_id: str
    rev: int            # the Library revision imported (the approved version's)
    author: str         # account id of the plan's author (created_by)
    built_at: int       # when this machine's Build claimed it: the server's build.at, whole seconds
    from_owner: str | None   # account id that owned it before the Build; None when unassigned


# -- the board's actions; those still raising NotImplementedError are stubs, replaced by the
# -- tasks named in the spec's stub table ---------------------------------------------------


def take(db, doc_id: str, *, client=None, store=None) -> dict:
    """The person's Take on the board: POST take, and the block applied to a local copy of the
    plan, if one links the document. Answers ``PlanOwnershipReplyDTO``'s fields."""
    block = _server(TAKE, doc_id, client=client, store=store)
    _apply(db, doc_id, block)
    return _reply(block)


def assign(db, doc_id: str, to: str, *, client=None, store=None) -> dict:
    """The person's Assign on the board: POST assign ``{to}``, and the block applied to a local
    copy of the plan, if one links the document. The server checks ``to`` (422 without it)."""
    block = _server(ASSIGN, doc_id, {"to": to}, client=client, store=store)
    _apply(db, doc_id, block)
    return _reply(block)


def release(db, doc_id: str, note: str | None = None, *, stop_workers: bool = False, client=None,
            store=None) -> dict:
    """The person's Release: of an unbuilt plan, a pass-through; of a build this machine
    holds, ``release_build``. Replaced by w7."""
    raise NotImplementedError("plan_ownership.release: w7")


def admin_release(db, doc_id: str, reason: str, *, client=None, store=None) -> dict:
    """An org admin's release, with the reason the owner is told: POST admin-release
    ``{reason}`` (the server refuses one without a reason), and the block applied to a local
    copy of the plan, if one links the document."""
    from brindle import visuals

    if isinstance(reason, str):
        visuals._refuse_secrets([("your reason", reason)])
    block = _server(ADMIN_RELEASE, doc_id, {"reason": reason}, client=client, store=store)
    _apply(db, doc_id, block)
    return _reply(block)


def build_from_board(db, doc_id: str, rev: int, *, reply=None, client=None, store=None) -> dict:
    """The person's Build on the board, of a plan that did not start on this machine: the local
    checks (no live plan written here links the document, else 409 ``conflict``; the approved
    revision readable; a checkout whose ``repo_key`` is the plan's, else 409 ``not_cloned``;
    nothing claimed when one fails), the server's build at ``rev``, a supervisor for the
    builder's new session (its launch deferred, its task naming the document), ``import_plan``
    into that session, and the supervisor's first message. Each step is skipped when already
    done (spec 5.3), so a Build that stopped is resumed by pressing Build again: the server
    answers the repeat without a second claim, the supervisor made for the document is found,
    and the brief is sent once. Only this account's import of the same revision, still
    approved and in a session not closed, is resumed; any other Build imports afresh.
    ``reply`` (``plans.ApprovalReply``) holds the session's work until the response is
    written. Answers ``PlanOwnershipReplyDTO``'s fields."""
    from brindle import plans

    if type(rev) is not int:
        raise ServiceError("invalid", "rev (the approved revision on the card) is required", 400)
    with _building(doc_id):
        me, org = _account(client, store)
        pid = _imported(db.conn, doc_id, me, rev)
        view = repo_root = None
        if pid is None:
            if _written_here(db, doc_id):
                raise ServiceError(CONFLICT, "This plan was written on this machine: build it from its own page.",
                                   409)
            view = _approved_view(doc_id, rev, client=client, store=store)
            _content(view)                  # an unreadable revision stops here, before the claim
            repo_root = _checkout(db, view.get("repo_key"), org, client=client, store=store)
        block = _server(BUILD, doc_id, {"rev": rev}, client=client, store=store)
        if pid is None:
            root = _builder(db, doc_id) or _start_builder(db, doc_id, repo_root)
            try:
                pid = import_plan(db, doc_id, view, block, root_id=root, org_id=org)
            except Exception:
                _stop_builder(db, root)     # a supervisor with no plan is never left running
                raise
        root = plans._row(db, pid)["root_id"]
        _brief(db, pid, doc_id, block, reply=reply)
    return _reply(block, pid, root)


def import_plan(db, doc_id: str, view: dict, ownership: dict, *, root_id: str, org_id: str | None = None) -> str:
    """The local plan, already approved, for Library document ``doc_id``, held by the session
    whose root is ``root_id`` (the supervisor ``build_from_board`` created, launch deferred), in
    one transaction: its visual and row with ``origin``, its revision (source ``import``), its
    version (building, at the Library's revision), its ``plan_shares`` row (owner: the builder,
    in ``org_id``) and the author's picks as its confirmed votes. Each decision's pick is the
    option whose ``view["decisions"][i]["votes"]`` include ``ownership["author"]["id"]`` (the
    author's vote), never ``confirmed``, which is the viewer's own vote. The builder's import of
    the same revision, still live (``_imported``), answers its plan. Returns the plan id."""
    import secrets

    from brindle import bus, plan_docs, plans, visuals
    from brindle.pro import shared_docs

    author = (ownership.get("author") or {}).get("id")
    build = ownership.get("build") or {}
    me = (build.get("by") or ownership.get("owner") or {}).get("id")
    if not isinstance(author, str) or not isinstance(me, str) or type(view.get("rev")) is not int:
        raise ServiceError("upstream", "The Library's answer didn't say who wrote and builds this plan.", 502)
    found = _imported(db.conn, doc_id, me, view["rev"])
    if found is not None:
        return found
    new = _content(view)
    named = view.get("title").strip() if isinstance(view.get("title"), str) else ""
    title = (named or visuals._title(new["markdown"]) or "Plan")[:visuals.MAX_TITLE]
    picks = _author_picks(view, new["decisions"], author)
    before = ((view.get("ownership") or {}).get("owner") or {}).get("id")
    origin = Origin(doc_id=doc_id, rev=view["rev"], author=author, built_at=build.get("at"),
                    from_owner=before if isinstance(before, str) else None)
    root = db.get_agent(root_id)
    ws = db.get_workspace(root.workspace_id) if root else None
    if ws is None:
        raise ServiceError("not_found", "the session to build this plan in is gone", 404)
    vid, now = "v_" + secrets.token_hex(6), time.time()
    decision = {"approved": True, "picks": picks, "comments": [], "note": None, "at": now, "rev": 1,
                "attachments": [], "answers": {}, "by": me, "via": VIA_BOARD}
    answer = {"option": "approve", "note": None, "at": now, "rev": 1}
    path = visuals.page_path(ws.repo_root, root_id, vid, 1)
    visuals._private_dir(visuals.store_root(ws.repo_root))
    with db.tx() as c:
        again = _imported(c, doc_id, me, view["rev"])
        if again is not None:
            return again            # another Build imported it meanwhile
        visuals._write_atomic(path, plans._page(title, new["markdown"]).encode("utf-8"))
        try:
            c.execute("INSERT INTO visuals (id, root_id, repo_root, by_agent, kind, title, rev, answer, read_rev,"
                      " created_at, updated_at) VALUES (?,?,?,?,'plan',?,1,?,1,?,?)",
                      (vid, root_id, ws.repo_root, root_id, title, json.dumps(answer), now, now))
            c.execute("INSERT INTO plans (id, root_id, rev, markdown, decisions, split, ask, state, decision,"
                      " created_at, updated_at, library_doc_id, origin) VALUES (?,?,1,?,?,?,?,'approved',?,?,?,?,?)",
                      (vid, root_id, new["markdown"], json.dumps(new["decisions"]), json.dumps(new["split"]),
                       new["ask"], json.dumps(decision), now, now, doc_id, json.dumps(origin)))
            plan_docs.insert_revision(c, vid, 1, plan_docs.TEAMMATE + author, IMPORT, new["lede"], new["sections"],
                                      new["markdown"], new["decisions"], new["split"], new["ask"],
                                      [s["id"] for s in new["sections"]], now, title=title)
            c.execute("INSERT INTO plan_versions (plan_id, version, rev, state, asked_by, asked_at, approved_at,"
                      " built_at, library_rev) VALUES (?,1,1,'building',?,?,?,?,?)",
                      (vid, plan_docs.TEAMMATE + author, now, now, now, view["rev"]))
            c.execute("INSERT INTO plan_shares (plan_id, doc_id, owner, remote_rev, local_rev, org_id)"
                      " VALUES (?,?,?,?,1,?)", (vid, doc_id, me, view["rev"], org_id))
            c.executemany("INSERT INTO plan_votes (plan_id, decision_id, voter, option_id, rev, at)"
                          " VALUES (?,?,?,?,1,?)", [(vid, d, plan_docs.PERSON, o, now) for d, o in picks.items()])
            plan_docs.record_event(c, vid, f"built:{build.get('at')}", "built", me, now, rev=1, version=1)
            shared_docs._remember(db, vid, view, connection=c)
            review = json.loads(c.execute("SELECT review FROM plan_shares WHERE plan_id=?", (vid,)).fetchone()[0])
            review.update({k: ownership.get(k) for k in ("owner", "assigned", "build")})
            c.execute("UPDATE plan_shares SET review=? WHERE plan_id=?", (json.dumps(review, sort_keys=True), vid))
        except BaseException:
            path.unlink(missing_ok=True)
            raise
    bus.publish(db, "visual.published", repo_root=ws.repo_root, root_id=root_id, agent_id=root_id, visual=vid,
                rev=1)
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
_build_locks: dict[str, threading.Lock] = {}
_build_locks_lock = threading.Lock()


@contextmanager
def _building(doc_id: str):
    """One Build of ``doc_id`` at a time in this daemon: a second press (another window) waits
    and then finds the first one's claim, supervisor and plan."""
    with _build_locks_lock:
        lock = _build_locks.setdefault(doc_id, threading.Lock())
    with lock:
        yield


def _reply(block: dict, plan_id: str | None = None, session: str | None = None) -> dict:
    return {"ownership": block, "plan_id": plan_id, "session": session}


def _signed_out() -> ServiceError:
    return ServiceError("signed_out", "You're signed out of brindle. Sign in to use the Library.", 401)


def _server(action: str, doc_id: str, body: dict[str, Any] | None = None, *, client=None, store=None) -> dict:
    """``action`` sent to the server: the ownership block it answers with, as brindle reads it,
    or its refusal passed on (``refusal``). A refused sign-in is the sign-in layer's 401."""
    from pydantic import ValidationError

    from brindle.pro import analysis_docs as ad
    from brindle.service.dto import PlanOwnershipDTO

    req = request(action, doc_id, body)
    status, resp = ad._call(req["method"], req["path"], req["body"], client=client, store=store)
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

    status, resp = ad._call("GET", ad._doc_path(doc_id, f"/design{tail}"), client=client, store=store)
    if status == 401:
        raise _signed_out()
    if status != 200:
        raise refusal(status, resp)
    return resp


def _approved_view(doc_id: str, rev: int, *, client=None, store=None) -> dict:
    """The design at revision ``rev``, the one on the card: the head, or that revision's text
    with the head's votes, author and repository key when the head has moved on."""
    view = _read_design(doc_id, client=client, store=store)
    if view.get("rev") == rev:
        return view
    old = _read_design(doc_id, f"/revisions/{rev}", client=client, store=store)
    votes = {d.get("id"): d.get("votes") for d in view.get("decisions") or [] if isinstance(d, dict)}
    decisions = [{**d, "votes": votes.get(d.get("id"))} for d in old.get("decisions") or [] if isinstance(d, dict)]
    return {**view, **{k: old[k] for k in ("lede", "sections", "split", "ask") if k in old},
            "decisions": decisions, "rev": rev}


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
    return db.conn.execute(
        "SELECT 1 FROM plans WHERE library_doc_id=? AND origin IS NULL AND state IN ('open','redirected','approved')",
        (doc_id,)).fetchone() is not None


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


def _apply(db, doc_id: str, block: dict) -> None:
    """The block, on the local copy of the plan that links ``doc_id``, if there is one."""
    row = db.conn.execute("SELECT id FROM plans WHERE library_doc_id=? ORDER BY created_at DESC LIMIT 1",
                          (doc_id,)).fetchone()
    if row is not None:
        apply_ownership(db, row["id"], block)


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


def _checkout(db, key: Any, org_id: str | None, *, client=None, store=None) -> str:
    """The checkout on this machine whose repository key is the plan's ``key``, else 409
    ``not_cloned``, before anything is claimed. When the org key can't be had, 503: brindle
    can't tell whether a checkout matches, so it doesn't say to clone."""
    from pathlib import Path

    from brindle.pro.orgkey import OrgKeys, OrgKeyUnavailable

    if isinstance(key, str) and key:
        keys = OrgKeys(store=store, client=client)      # one fetch of the org key, whatever the checkouts
        roots = sorted({r["repo_root"] for r in db.conn.execute("SELECT DISTINCT repo_root FROM workspaces")})
        for root in roots:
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


def _start_session(db, repo_root: str) -> str:
    """A new supervisor session in its own worktree of ``repo_root``, its CLI launched behind
    the answer, with no first message: the session's root agent id."""
    from brindle.service import sessions as svc

    got = svc.start(db, repo_root, choice="n", defer=True)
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
    last = block.get("last_release") or {}
    done = [w for w in last.get("done") or [] if isinstance(w, str)]
    branches = [b for b in last.get("branches") or [] if isinstance(b, dict) and b.get("worker")]
    author = (block.get("author") or {}).get("name") or "a teammate"
    todo = [w["id"] for w in p["split"] if w["id"] not in done]
    lines = [f"You are building plan {p['id']} (\"{_title_of(db, p)}\"), written by {author} and approved in the "
             f"Library (document {doc_id}); the person pressed Build on the board, so this machine builds it.",
             "It was written against an earlier commit: update your base branch first.",
             "Assign each worker of its split as a linked task, plan_worker=\"" + p["id"] + ":<worker id>\": "
             + (", ".join(todo) if todo else "none is left") + "."]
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
            queued = plans._queue_message(c, root, text)
            if reply is not None:
                reply.hold(db, plan_id, root)   # what it assigns waits for the reply to be written
    if queued is None:
        return
    bus.publish_agent(db, "message.queued", root, message_id=queued, sender_id=None)
    try:
        agents.flush(db, root)
    except Exception:  # noqa: BLE001 - it stays queued: the supervisor gets it at its first turn
        log.warning("brindle: couldn't brief %s on plan %s now; it stays queued", root, plan_id, exc_info=True)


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
