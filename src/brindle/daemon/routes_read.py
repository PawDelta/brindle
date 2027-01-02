"""The daemon's read-only routes. The wrapper opens and closes each request's
``DB`` on its worker thread. Routes answer with ``service.dto`` shapes; engine errors become
``ServiceError`` JSON. Secrets leave only as key names and their last 4 characters."""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import dataclasses
import heapq
import itertools
import json
import logging
import math
import os
import posixpath
import queue
import threading
import time
from collections.abc import Awaitable, Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache, wraps
from typing import Any

import anyio
import anyio.lowlevel
import anyio.to_thread
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from brindle import (
    agents,
    config,
    cost,
    doctor,
    git,
    history,
    kb,
    key_check,
    keys_cmds,
    keystore,
    knowledge,
    model_names,
    profiles,
    provider_health,
    quota,
    session_sync,
    sessions,
    spawn,
    sweep_timing,
    tmux,
    view,
    workspaces,
)
from brindle.daemon import session_review
from brindle.daemon.library_listings import _kept_listing as _kept_listing, forget_listings as forget_listings
from brindle.daemon.routes_actions import (
    _doc_has_shares, doc_switches, docs_api, docs_everywhere, docs_org_api, docs_scopes, library_on_this_mac, own_scope,
    read_edit_target,
)
from brindle.db import DB, READERS
from brindle.pro import license
from brindle.service import inbox
from brindle.service import sessions as svc_sessions
from brindle.service.dto import (
    AccountDTO,
    AgentDTO,
    CloudOptionsDTO,
    DecisionDTO,
    DefinitionAuditDTO,
    DefinitionDTO,
    DefinitionReadDTO,
    GoalDTO,
    PreflightItemDTO,
    ProfileDTO,
    ProviderConnectionDTO,
    RepoDTO,
    RoutingAgentDTO,
    RoutingDTO,
    RoutingKindDTO,
    RoutingProfileDTO,
    RoutingSettingDTO,
    RoutingTierDTO,
    RoutingTierModelDTO,
    RuleDTO,
    SessionDTO,
    WorkspaceDTO,
)
from brindle.service.errors import ServiceError, from_exception

log = logging.getLogger(__name__)

COST_DAYS = 30


class HeavyReadLane:
    """App-owned admission and worker limits for slow, synchronous reads.

    Admission never waits. The separate worker limiter keeps these reads
    out of Starlette's default pool, leaving its capacity for cheap routes.
    Both limits have the same size so admitted requests have a worker slot.
    """

    def __init__(self, capacity: int = 4):
        self.admission = anyio.CapacityLimiter(capacity)
        self.workers = anyio.CapacityLimiter(capacity)

    async def run(self, handler: Callable[[Request], JSONResponse], request: Request) -> JSONResponse:
        try:
            self.admission.acquire_nowait()
        except anyio.WouldBlock:
            err = ServiceError("busy", "Heavy read capacity is full", 503)
            return JSONResponse(err.to_json(), status_code=err.http_status)

        try:
            # Keep the slot until the synchronous handler has returned,
            # including its error conversion and closing its thread's DB.
            # Heavy reads are the work that waits for room (brindle.spawn).
            with spawn.waits_for_room():
                return await anyio.to_thread.run_sync(handler, request, limiter=self.workers)
        finally:
            self.admission.release()


def _json(fn: Callable[[DB, Request], Any], *, reads: bool = False) -> Callable[[Request], JSONResponse]:
    """A sync handler (Starlette runs it on a thread) whose return value is the
    JSON body and whose exceptions become the service's error JSON. Owns the
    request's DB, including on error responses. ``reads``: the request reads
    through a DB.reader() (what little it writes goes through
    ``db.writer``) instead of opening a connection of its own."""
    @wraps(fn)
    @sweep_timing.timed(f"read {fn.__name__}")
    def handler(request: Request) -> JSONResponse:
        from brindle.pro import credentials

        try:
            db = DB.reader() if reads else DB()
            try:
                with credentials.reading():
                    return JSONResponse(fn(db, request))
            finally:
                if reads:
                    db.done()
                else:
                    db.conn.close()
        except Exception as e:  # noqa: BLE001 - every engine error maps to a ServiceError
            err = from_exception(e)
            if err.code == "internal":
                log.exception("brindle: daemon route %s failed", request.url.path)
            return JSONResponse(err.to_json(), status_code=err.http_status)
    return handler


def _read_json(fn: Callable[[DB, Request], Any]) -> Callable[[Request], JSONResponse]:
    """``_json`` for the app's frequent reads (snapshot, inbox, sessions)."""
    return _json(fn, reads=True)


def _heavy_json(fn: Callable[[DB, Request], Any]) -> Callable[[Request], Awaitable[JSONResponse]]:
    """Mark a read for bounded admission before creating its DB or worker."""
    sync_handler = _json(fn)

    @wraps(fn)
    async def handler(request: Request) -> JSONResponse:
        lane: HeavyReadLane = request.app.state.heavy_read_lane
        return await lane.run(sync_handler, request)

    return handler


def _repo(request: Request) -> str | None:
    return request.query_params.get("repo") or None


def _need_repo(request: Request) -> str:
    repo = _repo(request)
    if repo is None:
        raise ServiceError("invalid", "repo is required", 400)
    return repo


def _last4(value: str) -> str:
    return value[-4:] if len(value) > 8 else ""


# The system's temporary folders: a repo there (a benchmark's, a test's) is
# listed only while a session runs in it.
TEMP_ROOTS = ("/tmp/", "/private/tmp/", "/var/folders/", "/private/var/folders/")
# How long a repo's "still a git repo on disk" answer is kept.
REPO_SEEN_TTL = 60.0
_repo_seen: dict[str, float] = {}


def _still_a_repo(root: str, now: float) -> bool:
    """Whether ``root`` is still a git checkout on disk (a stat, no git). A
    yes is kept a while; a no is asked again (a repo cloned back shows at once)."""
    seen = _repo_seen.get(root)
    if seen is not None and now - seen <= REPO_SEEN_TTL:
        return True
    there = os.path.exists(os.path.join(root, ".git"))
    if there:
        _repo_seen[root] = now
    return there


def listed_repos(db: DB, *, share_panes: bool = False) -> dict[str, float]:
    """Return listed roots and when each was last used. Scratch and temporary
    projects need a live chat. Practice repos under brindle's home are listed
    like ordinary repos. Fetch panes only if a chat could qualify. The route
    shares its view with /sessions, while the background refresh needs a fresh view.
    """
    from brindle import paths, scratch

    now = time.monotonic()
    # Compared with forward slashes: on Windows a root may be stored either way.
    home = paths.slashed(str(config.brindle_home())).rstrip("/") + "/"
    scratch_root = paths.slashed(str(scratch.scratch_dir())).rstrip("/") + "/"
    temp_roots = tuple(paths.slashed(t) for t in TEMP_ROOTS)
    look: tuple[tmux.PaneSnapshot, dict[str, str]] | None = None

    def running(chats: list[str]) -> bool:
        nonlocal look
        if not chats:
            return False
        if look is None:
            if share_panes:
                look = _shared_panes(db)
            else:
                panes = tmux.list_panes()
                look = panes, agents.pane_owners(db, panes)
        panes, owners = look
        return any(a is not None and agents.is_alive(a, panes) and agents.owns_pane(db, a, owners)
                   for a in map(db.get_agent, chats))

    listed = {}
    for root, (used, chats) in db.repo_activity().items():
        slashed = paths.slashed(root)
        if slashed.startswith(scratch_root):
            keep = running(chats)
        elif not _still_a_repo(root, now):
            keep = False
        else:
            keep = slashed.startswith(home) or not slashed.startswith(temp_roots) or running(chats)
        if keep:
            listed[root] = used
    return listed


@_json
def repos(db: DB, request: Request) -> Any:
    """List projects by when brindle first worked there, with demos last."""
    from brindle import paths
    from brindle.demo import is_demo_repo

    opened = {root: float(created_at) for root, created_at in db.conn.execute(
        "SELECT repo_root, MIN(created_at) FROM workspaces GROUP BY repo_root")}
    listed = listed_repos(db, share_panes=True)
    ordered = sorted(listed, key=lambda r: (is_demo_repo(r), opened.get(r, float("inf")), r))
    return [RepoDTO(repo_root=r, name=paths.slashed(r).rstrip("/").rsplit("/", 1)[-1],
                    demo=is_demo_repo(r), last_used=listed[r]).to_json()
            for r in ordered]


# The app reads every repo's sessions at once (GET /sessions per repo, after
# every bus event): one tmux snapshot and its pane owners answer the whole
# burst, not one each. Kept while no new event is written and for at most
# PANE_VIEW_MAX_AGE (a pane dying writes no event).
PANE_VIEW_MAX_AGE = 2.0


@dataclasses.dataclass
class _PaneView:
    lock: threading.Lock = dataclasses.field(default_factory=threading.Lock)
    event: int = -1
    at: float = -math.inf
    panes: Any = None
    owners: dict[str, str] | None = None


_pane_view = _PaneView()


def _shared_panes(db: DB) -> tuple[Any, dict[str, str]]:
    """The tmux snapshot and pane owners for this read: the one a read just
    before took, while still current, else a fresh one. Concurrent reads wait
    for the one taking it rather than each asking tmux."""
    newest = db.conn.execute("SELECT MAX(id) FROM events").fetchone()[0] or 0
    view = _pane_view
    with view.lock:
        now = time.monotonic()
        if view.owners is None or view.event != newest or now - view.at >= PANE_VIEW_MAX_AGE:
            if PANE_VIEW_MAX_AGE <= 0 or (view.owners is not None and view.event != newest):
                panes = tmux.list_panes()
            else:
                panes = tmux.shared_panes()
            view.owners = agents.pane_owners(db, panes)
            read_at = getattr(panes, "read_at", None)
            view.panes, view.event, view.at = panes, newest, now if read_at is None else read_at
        return view.panes, view.owners


@_read_json
def list_sessions(db: DB, request: Request) -> Any:
    from brindle.provider_switch import quota_wait

    repo = _need_repo(request)
    panes, owners = _shared_panes(db)
    live = [SessionDTO.from_agent(s.root, s.goal, quota_wait(db, s.root.id)).to_json() for s in sessions.live(db, repo, panes, owners)]
    paused = [SessionDTO.from_agent(s.root, sessions.goal_line(db, s.root)).to_json()
              for s in sessions.paused(db, repo, panes, owners) if s.root.dismissed_at is None]
    listed = {row["id"]: row for row in live + paused}
    live_ids = {row["id"] for row in live}
    recovery = getattr(request.app.state, "recovery", None)
    for root_id in recovery.resuming() if recovery else ():
        root = db.get_agent(root_id)
        ws = db.get_workspace(root.workspace_id) if root else None
        if (not root or not ws or ws.repo_root != repo or root.dismissed_at is not None or root.status == "done"
                or db.mark(root.id, sessions.TRANSFERRED_TO)):
            continue
        # A launch's starting root may not have a live pane yet, so neither list includes it.
        row = listed.setdefault(root_id, SessionDTO.from_agent(root, sessions.goal_line(db, root)).to_json())
        row["status"] = "resuming"
        live_ids.add(root_id)
    # Recovering roots keep the normal live-session order even without a pane.
    current = sorted((row for root_id, row in listed.items() if root_id in live_ids),
                     key=lambda row: row["created_at"], reverse=True)
    return current + [row for row in paused if row["id"] not in live_ids]


class SnapshotView:
    """Share a rendering between the app's adjacent snapshot and inbox reads.

    Events invalidate it immediately; the short age bound also catches changes
    outside the event stream (pane liveness, transcript usage, and git files).
    One app owns one entry, and concurrent readers join the same rendering.
    A reader that waited behind a rendering takes one begun after it arrived
    as its own (it shows all the reader could ask for): while sessions come
    back, events never stop, and readers piled up behind a slow rendering
    each rendered again in turn, the pane gate's read last of all.
    """

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.key: tuple[str | None, int, bool] | None = None
        self.at = 0.0
        # Renderings begun so far, and which of them ``rows`` holds. A count,
        # not a time: Windows' clock ticks every 15.6 ms, and a rendering begun
        # in the tick a reader arrived in read as begun before it.
        self.begun = 0
        self.held = 0
        self.rows: list[dict] | None = None

    def read(self, db: DB, repo: str | None, read_screens: bool = True) -> list[dict]:
        arrived, seen = time.monotonic(), self.begun
        with self.lock:
            waited = time.monotonic() - arrived
            if (self.rows is not None and self.key is not None and self.key[0] == repo
                    and self.key[2] == read_screens and self.held > seen):
                _log_read(waited, None, read_screens)
                return self.rows
            newest = db.conn.execute("SELECT MAX(id) FROM events").fetchone()[0] or 0
            key = (repo, newest, read_screens)
            if self.rows is None or self.key != key or time.monotonic() - self.at >= 0.25:
                began = time.monotonic()
                self.begun += 1
                self.rows = _snapshot_rows(db, repo, read_screens)
                self.key, self.at, self.held = key, time.monotonic(), self.begun
                _log_read(waited, self.at - began, read_screens)
            else:
                _log_read(waited, None, read_screens)
            return self.rows


SLOW_SNAPSHOT_READ = 1.0    # seconds: a read sharing a rendering this slow is logged whenever it happens


def _log_read(waited: float, rendered: float | None, read_screens: bool) -> None:
    """The daemon's log (warnings only, its stderr) has each snapshot rendering:
    how long its reader queued behind another's, and how long its own took.
    A read that took one begun after it arrived (``rendered`` None) is logged
    while sessions come back (``read_screens`` False then), or when it waited
    long. Restarts are measured from it."""
    if rendered is None and read_screens and waited < SLOW_SNAPSHOT_READ:
        return
    if rendered is None:
        log.warning("brindle: snapshot read waited %.2fs, shared a rendering", waited)
    else:
        log.warning("brindle: snapshot read waited %.2fs, rendered in %.2fs", waited, rendered)


def _snapshot_rows(db: DB, repo: str | None, read_screens: bool = True) -> list[dict]:
    # Git counts only as far as they are known: the app's first read after the
    # daemon starts must not wait on a git status per workspace (with recovery
    # competing, that took half a minute). The rest is counted afterwards and
    # published (view.warm_later); the events feed's git sweep keeps them current.
    # Agents' screens likewise: a tmux capture per running agent, one slow
    # capture held the rendering and every read queued behind it (the
    # rendering holds SnapshotView's lock). The statuses are as recorded;
    # one the screen corrects is published (view.read_screens_later).
    cpu_clock = getattr(time, "thread_time", time.monotonic)
    began = time.monotonic()
    known_began = time.monotonic()
    known_cpu = cpu_clock()
    known = view.KnownGit(db)
    known_wall_ms = (time.monotonic() - known_began) * 1000
    known_cpu_ms = (cpu_clock() - known_cpu) * 1000
    render_began = time.monotonic()
    render_cpu = cpu_clock()
    rows = view.snapshot(db, repo, read_screens=False, known_git=known)
    render_wall_ms = (time.monotonic() - render_began) * 1000
    render_cpu_ms = (cpu_clock() - render_cpu) * 1000
    view.warm_later(known.pending)
    if read_screens:
        view.read_screens_later(rows)
    if (time.monotonic() - began) >= SLOW_SNAPSHOT_READ:
        log.warning("brindle: snapshot render phases known_git_wall_ms=%.1f known_git_cpu_ms=%.1f "
                    "view_wall_ms=%.1f view_cpu_ms=%.1f workspaces=%d pending_git=%d",
                    known_wall_ms, known_cpu_ms, render_wall_ms, render_cpu_ms, len(rows), len(known.pending))
    return rows


def recovering(state) -> bool:
    """Whether the daemon's start is still bringing sessions back (lifecycle.Recovery)."""
    recovery = getattr(state, "recovery", None)
    return recovery is not None and recovery.progress() is not None


def _shared_snapshot(db: DB, request: Request) -> list[dict]:
    # While sessions come back, no agent's screen is read to correct its status: a capture per
    # running pane, each slow on a machine busy launching them, made every read a second or two,
    # and the app shows a session that's back only from a read begun after it was. Its hooks say.
    read_screens = not recovering(request.app.state)
    shared = getattr(request.app.state, "snapshot_view", None)
    rows = (shared.read(db, _repo(request), read_screens) if shared is not None
            else _snapshot_rows(db, _repo(request), read_screens))
    svc_sessions.note_ready(db)     # a session just started may be usable now: its "ready detail"
    return rows


@_read_json
def snapshot(db: DB, request: Request) -> Any:
    rows = _shared_snapshot(db, request)
    return [WorkspaceDTO.model_validate(ws).to_json() for ws in rows]


@_read_json
def session_view(db: DB, request: Request) -> Any:
    """A session's chat in its workspace's row (view.session_entry): what the
    app needs to show its pane the moment the session is back after a restart.
    It never waits on the shared snapshot's rendering (SnapshotView.lock),
    which is seconds per read while the other sessions come back.
    ``?tokens=1`` adds ``session_tokens``, asked for when the usage hover
    opens (it reads transcripts, so no other read does)."""
    root = db.get_agent(request.path_params["root"])
    if root is None or root.parent_id:
        raise ServiceError("not_found", "no such session", 404)
    panes, owners = _shared_panes(db)
    row = view.session_entry(db, root, panes, owners)
    if row is None:
        raise ServiceError("not_found", "the session has no checkout", 404)
    if request.query_params.get("tokens"):
        row["session_tokens"] = history.session_tokens(db, root)
    return WorkspaceDTO.model_validate(row).to_json()


@_json
def goal(db: DB, request: Request) -> Any:
    root_id = request.query_params.get("root")
    root = view.autopilot_root(db, _need_repo(request),
                              panes=None if root_id else tmux.list_panes(), root_id=root_id)
    ap = root and db.get_autopilot(root.id)
    if not ap:
        return None
    from brindle.autopilot import goal_activity, milestone_phases

    phase = session_review.goal_phase(db, ap.root_id)
    return GoalDTO.from_autopilot(ap, db.milestones(ap.root_id),
                                  milestone_phases(db, ap.root_id), phase,
                                  goal_activity(db, ap.root_id),
                                  session_review.session_pr_state(
                                      db, ap.root_id, phase[1] if phase[0] == "pr_open" else None),
                                  drifting=session_sync.drifting(db, ap.root_id)).to_json()


@_read_json
def inbox_(db: DB, request: Request) -> Any:
    params = request.query_params
    return [i.to_json() for i in inbox.items(
        db, _repo(request), snapshot_rows=_shared_snapshot(db, request),
        expected_org=params.get("expected_org"), expected_sub=params.get("expected_sub"))]


@_json
def agent(db: DB, request: Request) -> Any:
    try:
        a = agents.get(db, request.path_params["id"])
    except agents.AgentError as e:
        raise ServiceError("not_found", str(e), 404) from e
    return AgentDTO.model_validate(view.agent_entry(db, a, detail=True, panes=tmux.shared_panes())).to_json()


@_json
def agent_transcript(db: DB, request: Request) -> Any:
    from brindle import identity_lock
    from brindle.web.chat import transcript

    a = db.get_agent(request.path_params["id"])
    if a is None:
        raise ServiceError("not_found", "no such agent", 404)
    if identity_lock.locked_by(a.id):
        raise ServiceError("forbidden", "session belongs to another identity", 403)
    try:
        return transcript(a, request.query_params.get("after") or 0, db=db)
    except ValueError as e:
        raise ServiceError("invalid", "bad cursor", 400) from e


def native_events_path(db: DB, agent_id: str) -> str | None:
    """A native agent's event transcript (brindle.native.events), None while
    it has none yet; raises not_found or forbidden as the transcript route does."""
    from brindle import identity_lock

    a = db.get_agent(agent_id)
    if a is None:
        raise ServiceError("not_found", "no such agent", 404)
    if identity_lock.locked_by(a.id):
        raise ServiceError("forbidden", "session belongs to another identity", 403)
    return a.transcript_path if a.provider == "native" else None


@_json
def agent_events(db: DB, request: Request) -> Any:
    """``GET /v1/agents/{id}/events?since=<seq>&limit=<n>``: a native agent's
    events after ``since``, and once caught up the reply it is streaming.
    ``WS /v1/events?agent=<id>&agent_since=<seq>`` follows the same live."""
    from brindle.native import events as native_events

    path = native_events_path(db, request.path_params["id"])
    try:
        since = max(0, int(request.query_params.get("since") or 0))
        limit = min(native_events.PAGE, max(1, int(request.query_params.get("limit") or native_events.PAGE)))
    except ValueError as e:
        raise ServiceError("invalid", "since and limit are numbers", 400) from e
    if not path:
        return {"v": native_events.VERSION, "events": [], "next": since, "more": False, "deltas": []}
    return native_events.read(path, since, limit)


@_json
def diff(db: DB, request: Request) -> Any:
    ws = db.get_workspace(request.path_params["id"])
    if ws is None:
        raise ServiceError("not_found", "no such workspace", 404)
    base = workspaces.require_base(ws)
    return {"workspace_id": ws.id, "base": base, "diff": git.diff(ws.path, base),
            "stat": git.diff(ws.path, base, stat=True)}


@_json
def workspace_file(db: DB, request: Request) -> Any:
    """``?path=``: a file the review sheet can edit inline, read with the
    same checks as ``PUT .../file``. ``base`` is the blob sha that PUT takes."""
    ws = db.get_workspace(request.path_params["id"])
    if ws is None:
        raise ServiceError("not_found", "no such workspace", 404)
    rel = request.query_params.get("path")
    if not rel:
        raise ServiceError("invalid", "path is required", 400)
    name, folder, _, data, _ = read_edit_target(ws, rel)
    folder.close()
    return {"path": name, "content": data.decode(), "base": git.hash_blob(ws.path, data, name)}


@_heavy_json
def session_readiness(db: DB, request: Request) -> Any:
    """Whether brindle judges the session ready for a PR; ``reasons``: what
    is missing, in plain words (none when it is ready); ``pr``: the PR the
    person opened, with how many session commits aren't pushed to it yet
    (session_review.open_pr), or None."""
    root, ws = session_review.session(db, request.path_params["root"])
    try:
        why = session_review.reasons(db, root, ws)
    except git.GitError:
        why = ["Git couldn't verify whether the session is ready for a PR"]
    return {"root_id": root.id, "ready": not why, "reasons": why, "pr": session_review.open_pr(db, root, ws)}


@_heavy_json
def session_diff(db: DB, request: Request) -> Any:
    """The session branch against its PR base, each file and hunk with its
    authors (worker ids, "supervisor", "you") and the authors for filtering.
    Readable at any time: readiness only gates opening the PR."""
    root, ws = session_review.session(db, request.path_params["root"])
    return session_review.diff(db, root, ws)


@_heavy_json
def session_tree(db: DB, request: Request) -> Any:
    """The session checkout's tracked files (paths only) and its branch."""
    root, ws = session_review.session(db, request.path_params["root"])
    return {"root_id": root.id, "branch": ws.branch,
            "files": [p for p in git.run(["ls-files", "-z"], ws.path).stdout.split("\0") if p]}


@_json
def session_pr_draft(db: DB, request: Request) -> Any:
    """Draft text from the goal; readiness is enforced when opening the PR."""
    root, ws = session_review.session(db, request.path_params["root"])
    return session_review.draft(db, root, ws)


@_json
def session_file(db: DB, request: Request) -> Any:
    """``?path=``: any file in the session's checkout, read with the same
    checks as ``PUT .../file``. ``base`` is the blob sha PUT and DELETE take."""
    root, ws = session_review.session(db, request.path_params["root"])
    rel = request.query_params.get("path")
    if not rel:
        raise ServiceError("invalid", "path is required", 400)
    name, folder, _, data, _ = read_edit_target(ws, rel)
    folder.close()
    return {"path": name, "content": data.decode(), "base": git.hash_blob(ws.path, data, name)}


@_json
def decisions(db: DB, request: Request) -> Any:
    return [DecisionDTO.from_row(d).to_json()
            for d in knowledge.decisions(db, knowledge.repo_key(_need_repo(request)))]


@_json
def kb_sources(db: DB, request: Request) -> Any:
    keep = ("id", "kind", "scope", "mode", "visibility", "credential_name", "retention_days",
            "added_at", "docs", "quarantined", "library_state", "library_pending", "library_removing")
    from brindle.pro import analysis_imports

    return [{k: s[k] for k in keep if k in s}
            for s in kb.sources(db, knowledge.repo_key(_need_repo(request)),
                                analysis_imports.current_identity())]


@_json
def kb_search(db: DB, request: Request) -> Any:
    """The best chunks for ``q`` among the repo's indexed, non-quarantined
    documents (kb.search): heading path, text, source link and date. No
    query, no hits."""
    return kb.search(db, knowledge.repo_key(_need_repo(request)), request.query_params.get("q", ""))


@_json
def kb_doc(db: DB, request: Request) -> Any:
    """One indexed document's whole visible text, by the id the map's local
    node carries (kb.document); 404 when it is not this repo's."""
    try:
        doc_id = int(request.path_params["id"])
    except ValueError:
        doc_id = -1
    found = kb.document(db, knowledge.repo_key(_need_repo(request)), doc_id)
    if found is None:
        raise ServiceError("not_found", "no such document", 404)
    return found


@_json
def list_profiles(db: DB, request: Request) -> Any:
    repo = _repo(request)
    out = []
    for p in profiles.list_profiles(repo):
        errors, warnings = profiles.lint_profile(p.name, repo)
        out.append(ProfileDTO.from_profile(p, lint_errors=errors, lint_warnings=warnings).to_json())
    return out


@_json
def list_rules(db: DB, request: Request) -> Any:
    """Every rule pack an agent can be given, with its one-line description and where it comes from."""
    repo = _need_repo(request)
    out = []
    for name in profiles.list_rule_packs(repo):
        try:
            pack = profiles.load_rule_pack(name, repo)
        except (KeyError, profiles.ProfileError):
            continue    # listed but unreadable: `brindle profile lint` reports it
        out.append(RuleDTO(name=name, description=pack.description, source=pack.source).to_json())
    return out


@_json
def get_profile(db: DB, request: Request) -> Any:
    """One profile as ``brindle profile show`` resolves it (its fields, where
    it is read from, the extends chain, its rule packs and the full prompt;
    never env, whose values can be secrets) with ``brindle profile lint``'s
    findings for it: ``{**ProfileDTO, source, extends, rules, prompt, lint}``."""
    repo, name = _repo(request), request.path_params["name"]
    errors, warnings = profiles.lint_profile(name, repo)   # the lint `brindle profile lint` runs
    try:
        p = profiles.load_profile(name, repo)
    except (KeyError, profiles.ProfileError) as e:
        # Written but unresolvable (a cycle, a missing parent): as written, the lint saying why.
        p = next((x for x in profiles.list_profiles(repo) if x.name == name), None)
        if p is None:
            source = profiles.profile_source(name, repo)
            if source is None:
                raise ServiceError("not_found", f"no profile {name}", 404) from e
            # Present but unparsable: its identity and why, without resolved fields.
            return {"name": name, "source": source, "extends": [], "rules": [], "prompt": "",
                    "lint": {"errors": errors, "warnings": warnings}}
    try:
        packs = profiles.load_rule_packs(p, repo)
    except (KeyError, profiles.ProfileError):
        packs = []
    chain, parent = [], p.extends
    while parent and parent not in chain:
        chain.append(parent)
        try:
            parent = profiles.load_profile(parent, repo).extends
        except (KeyError, profiles.ProfileError):
            break
    prompt = f"{p.prompt.strip()}\n\n{profiles.rules_prompt(packs)}".strip() if packs else p.prompt.strip()
    # The file's own body, without what it extends or its rule packs: what PUT /profiles/{name} replaces.
    found = profiles._read(name, repo)
    instructions = profiles._frontmatter(found[0])[1].strip() if found else ""
    return {**ProfileDTO.from_profile(p, errors, warnings).to_json(),
            "source": profiles.profile_source(name, repo), "extends": chain,
            "rules": [{"name": k.name, "description": k.description, "source": k.source} for k in packs],
            "prompt": prompt, "instructions": instructions, "lint": {"errors": errors, "warnings": warnings}}


@_json
def get_definition(db: DB, request: Request) -> Any:
    """A personal agent's definition, the version a save must name, the
    wording suggestions ignored before and the file's own rule packs. Any
    other agent's comes read-only, with why it can't be changed."""
    repo, name = _need_repo(request), request.path_params["name"]
    if why := agents.protection(repo, name):
        definition, version = agents.view_definition(repo, name)
        return DefinitionReadDTO(definition=DefinitionDTO(**vars(definition)), version=version,
                                 protected=why).to_json()
    definition, version = agents.read_definition(repo, name)
    return DefinitionReadDTO(definition=DefinitionDTO(**vars(definition)), version=version,
                             ignored=sorted(agents.ignored_suggestions(repo, name)),
                             rules=agents.definition_rules(repo, name)).to_json()


@_json
def get_definition_audit(db: DB, request: Request) -> Any:
    """One definition review from the governance log (Enterprise)."""
    repo, seq = _need_repo(request), request.path_params["seq"]
    try:
        record = agents.definition_audit_record(repo, seq)
    except PermissionError as e:
        raise ServiceError("forbidden", str(e), 403) from e
    except KeyError as e:
        raise ServiceError("not_found", e.args[0], 404) from e
    return DefinitionAuditDTO(seq=record["seq"], event=record["event"]).to_json()


@_json
def get_config(db: DB, request: Request) -> Any:
    from brindle import providers

    repo = _repo(request)
    settings = {"user": config.user_settings()}
    if repo:
        # Saved model choices are checked for readiness while the config loads (worker_models.apply):
        # no sign-in probe or keychain read for that here, as for GET /routing?learned=0.
        with providers.no_sign_in_probes():
            settings["repo"] = dataclasses.asdict(config.load_repo_config(repo))
        # Settings this project's own files set (over the person's): key -> "local" or "repo".
        settings["overrides"] = {k: s for k in settings["repo"] if (s := config.setting_source(repo, k)) in ("local", "repo")}
        # The local file's own rules: the effective list unions every scope's, so the app edits this one.
        settings["local"] = config.local_values(repo, ("rules",))
    # `keys=0`: the page doesn't show the stored keys, and reading them is the slow part
    # (one keychain read per name), so it skips them.
    if request.query_params.get("keys") in ("0", "false"):
        return {**settings, "keys": []}
    return {**settings, "keys": _key_rows(repo)}


def _key_rows(repo: str | None) -> list[dict]:
    try:
        denied = key_check.personal_keys_denied(repo)
    except Exception:  # noqa: BLE001 - policy unreadable: fail closed, as storing does
        denied = True

    def row(name: str) -> dict:
        rec = keystore.get_record(name)    # the one read of this key (on macOS a `security` call)
        raw = rec.get("value")
        value = raw if isinstance(raw, str) and raw else None
        return {
            "name": name, "set": value is not None, "last4": _last4(value or ""),
            "provider": keystore.provider_of(name),
            "status": (rec.get("status") or "unchecked") if value else None,
            "checked_at": rec.get("checked_at") if value else None,
            "key_page": key_check.key_page(name),
            "bills": keys_cmds.bills_instead_of_subscription(name),
            "personal_keys_denied": denied,
            # Set in the daemon's environment but not stored; the value is never returned.
            "importable": value is None and bool(os.environ.get(name, "").strip()),
        }

    names = keystore.known_names(repo)
    with ThreadPoolExecutor(max_workers=8) as pool:    # the reads wait on subprocesses, not the CPU
        return list(pool.map(spawn.carry(row), names))


@_json
def get_user_settings(db: DB, request: Request) -> Any:
    from brindle import provider_updates
    from brindle.provider_switch import quota_switch

    return {"visuals": config.visuals_setting(), "claude_permission_mode": config.claude_permission_mode(),
            "quota_switch": quota_switch(),
            "opencode_permission_mode": config.opencode_permission_mode(),
            "visuals_enabled": "on" if config.visuals_enabled_setting() else "off",
            "login_shell_env": "on" if config.login_shell_env_setting() else "off",
            "definition_review": config.definition_review_setting(),
            "paused_session_retention": config.paused_session_retention(),
            **provider_updates.setting_fields()}


@_json
def get_permissions(db: DB, request: Request) -> Any:
    """The permission policy: preset, unmatched setting, rules, saved actions, prompt counts."""
    from brindle.service import permissions as svc_permissions

    return svc_permissions.policy_dto(repo_root=_repo(request)).to_json()


@_json
def get_permission_asks(db: DB, request: Request) -> Any:
    """The requests waiting on the person, grouped by kind and general form (``repo`` narrows)."""
    from brindle.service import permissions as svc_permissions

    return [g.to_json() for g in svc_permissions.asks(db, _repo(request))]


@_json
def get_permission_report(db: DB, request: Request) -> Any:
    """The ask rate and top causes of permission asks (``days``, default 7; ``repo`` narrows)."""
    from brindle import permission_asks

    try:
        days = max(1, int(request.query_params.get("days", permission_asks.DEFAULT_DAYS)))
    except ValueError:
        days = permission_asks.DEFAULT_DAYS
    return permission_asks.report(db, days, _repo(request))


@_json
def get_permission_plan(db: DB, request: Request) -> Any:
    """What allowing everything waiting would grant (``forever=1`` for lasting grants)."""
    from brindle.service import permissions as svc_permissions

    forever = request.query_params.get("forever") in ("1", "true", "yes")
    return svc_permissions.plan(db, _repo(request), forever).to_json()


@_json
def get_debug(db: DB, request: Request) -> Any:
    """``{enabled, staff}`` for debug logs (only a brindle staff account may turn them on).
    ``?fresh=1`` asks the backend now instead of the cached answer (the app does,
    right before a staff-only update), and says not staff when it can't be asked.
    The desktop can report its version here for upload metadata at startup."""
    from brindle import debuglog

    debuglog.note_app_version(request.query_params.get("app_version"))
    return debuglog.checked(fresh=request.query_params.get("fresh") == "1")


@_json
@profiles.reading()
@agents.reading_launch_environment()
@license.reading()
def get_routing(db: DB, request: Request) -> Any:
    """Each tier's profiles (and the model and agent each runs), the reviewer
    and the excluded providers, with the scope each comes from, every profile
    with what routing knows of it, and the org policy all of it answers to.
    A registered worktree path in ``repo`` previews its launch defaults.
    ``scope=user``: the person's own view, as every repo starts from it (their
    ~/.brindle/config.json and their library, never this repo's files); the
    repo still gives the org policy and what learning knows.
    ``include_repo_orders=1`` also lists saved repo and local orders in the
    order metadata, without changing the user view's effective routing. ``learned=0``
    answers at once, for the app to read the rest after the page is up: no
    dispatch preview, plan status or learned picks (each kind's ``learned`` is null)
    and no sign-in probe (each
    ``signed_in`` as an earlier probe found it, else as can't-be-told,
    true). Antigravity model skips on this fast read use the cached catalog.
    It is polled, so it reads no stored model key and runs no model version
    discovery: the forecast comes from cached quota readings."""
    from brindle import providers

    if request.query_params.get("learned") != "0":
        return _routing(db, request, learn=True)
    with providers.no_sign_in_probes(), keystore.no_prompts():
        return _routing(db, request, learn=False)


def _routing(db: DB, request: Request, learn: bool) -> Any:
    from concurrent.futures import ThreadPoolExecutor

    from brindle import autopilot, model_access, model_catalog, providers
    from brindle.service.routing import (
        RoutingPolicy, RoutingPreview, agent_model_orders, legacy_medium_override, migration_notice,
        plan_status, provider_name, saved_routing_orders, subscription_forecast,
    )

    repo = _need_repo(request)
    workspace = db.workspace_by_path(repo)
    if workspace:
        repo = workspace.repo_root
    user = request.query_params.get("scope") == "user"
    lib = None if user else repo        # where profiles are looked up: the repo's own first, or only the person's
    cfg = config.load_repo_config(repo, user_only=user)
    policy = RoutingPolicy.load(repo, user_library=user, **({"workspace": workspace} if workspace else {}))
    every = profiles.list_profiles(lib)
    refusals = {p.name: policy.refusal(p) for p in every}
    skips: dict[str, str | None] = {}
    scope_of = {str(path): scope for scope, path in config.scope_paths(repo).items()}

    def as_model(name: str) -> RoutingTierModelDTO:
        provider, model = policy.runs(name)
        return RoutingTierModelDTO(profile=name, provider=provider, provider_name=provider_name(provider),
                                   model=model, allowed=refusals.get(name) is None, skip_reason=skips.get(name))

    installed = doctor.signin_providers()
    # A provider with no CLI of its own (native) is always there.
    here = {p.name: p.provider not in doctor.CLI_INSTALL or p.provider in installed for p in every}
    # Each sign-in once per environment its profiles give it, all at once: a
    # probe runs the provider's CLI, and a signed-out answer isn't cached.
    # Without probes each answer is already at hand.
    probes = list({(p.provider, tuple(sorted(p.env.items()))) for p in every if here[p.name]})

    def probe(k: tuple) -> bool:
        return providers.signed_out(k[0], dict(k[1])) is None

    if not providers.probing():
        signed = {k: probe(k) for k in probes}
    else:
        with ThreadPoolExecutor(max_workers=max(1, len(probes))) as pool:
            signed = dict(zip(probes, pool.map(spawn.carry(probe), probes)))
    rows, agent_rows = [], {}
    builtin = profiles.builtin_names()
    for p in every:
        errors, warnings = profiles.lint_profile(p.name, lib)
        try:
            kind = profiles.kind_of(p.name, lib)
        except (KeyError, profiles.ProfileError):
            kind = "pinned"  # Unresolved inheritance still has a row for its lint errors.
        role = profiles.base_role(p.name, lib)
        if not p.model and model_catalog.default_model(p.provider):
            _, model = policy.shows(p.name)
        else:
            model = autopilot.effective_profile_model(p, lib) or None
        if cfg.skip_unrunnable and here[p.name]:
            skips[p.name] = model_access.profile_unrunnable(p, repo)
        rows.append(RoutingProfileDTO(
            lint_errors=errors, lint_warnings=warnings,
            kind=kind, description=p.description, rules=p.rules,
            name=p.name, provider=p.provider, provider_name=provider_name(p.provider),
            model=model, **model_names.describe(p, model), builtin=p.name in builtin,
            role=role, installed=here[p.name],
            signed_in=here[p.name] and signed[(p.provider, tuple(sorted(p.env.items())))],
            excluded=p.provider in cfg.exclude_providers, cost_tier=autopilot.cost_tier(p.name, cfg, lib),
            allowed=refusals[p.name] is None, refusal=refusals[p.name], skip_reason=skips.get(p.name)))

    tiers = {t: RoutingTierDTO(values=cfg.routing[t], source=scope_of.get(cfg.routing_sources[t], "default"),
                               models=[as_model(n) for n in cfg.routing[t]])
             for t in config.WEIGHTS}

    def source(key: str) -> str:
        if user:
            return "user" if key in config.user_settings() else "default"
        return config.setting_source(repo, key)

    # Every candidate's check reads the same stored keys: each from the store once.
    with keystore.reading():
        sizes, learned_picks = (RoutingPreview(db, cfg, policy, workspace).picks(saving=cfg.make_it_last)
                                if learn else ({}, {}))
        kinds = _routing_kinds(db, cfg, repo, learn=learn, learned_picks=learned_picks)
    for row in rows:
        if row.kind == "agent":
            agent_rows[row.name] = RoutingAgentDTO(description=row.description, rules=row.rules, role=row.role,
                                                  builtin=row.builtin, models=agent_model_orders(
                                                      cfg, row.name, kinds.get(row.name)))
    # The older app has one slot per role. Medium is the representative size.
    for name in ("reviewer", "supervisor"):
        if name in agent_rows and legacy_medium_override(cfg, name, pinned=bool(cfg.review_profile)) is not None:
            kinds[name] = kinds[name].model_copy(update=agent_rows[name].models["medium"].to_json())
    saving: set[str] = set()
    forecast = subscription_forecast(repo, user_library=user, model_fields=policy._model_fields, saving=saving)
    return RoutingDTO(
        migration=migration_notice(cfg),
        tiers=tiers,
        reviewer=RoutingSettingDTO(values=[cfg.reviewer], source=source("reviewer")),
        exclude_providers=RoutingSettingDTO(values=cfg.exclude_providers, source=source("exclude_providers")),
        profiles=rows, policy=policy.to_dto(every), kinds=kinds, agents=agent_rows,
        orders=saved_routing_orders(repo, user_only=user and request.query_params.get("include_repo_orders") != "1"),
        sizes=sizes, plan_status=plan_status(db, repo) if learn else None,
        forecast=forecast,
        saving=sorted(saving) if cfg.make_it_last else [],
    ).to_json()


def _routing_kinds(db: DB, cfg: config.RepoConfig, repo: str, learn: bool = True, *,
                   routing_context: dict | None = None,
                   learned_picks: dict[str, str | None] | None = None) -> dict[str, RoutingKindDTO]:
    """Per kind of work: the owner's pick, its ordered fallbacks, whether it
    is locked, and the different profile hosted learning runs for it now
    (``learn=False``: none asked for, each null). A locked kind is never
    overridden, so it never reports one."""
    from brindle import agents, autopilot

    def learned(kind: str, run) -> str | None:
        if not learn or cfg.routing_locked.get(kind):
            return None
        if learned_picks is not None:
            return learned_picks.get(kind)
        try:
            return run()
        except Exception:  # noqa: BLE001 - a read never fails on the learner
            log.exception("brindle: couldn't ask the learner about %s", kind)
            return None

    def tuned(kind: str) -> dict[str, str | None]:
        return {k: cfg.routing_overrides.get(kind, {}).get(k) for k in config.KIND_OVERRIDE_FIELDS}

    kinds = {}
    def weight_pick(t: str) -> str | None:
        # The dispatch's own resolution, so an excluded or unavailable candidate is never reported.
        name, learned_pick, _ = autopilot._route_by_weight(
            db, cfg, repo, t, None, None, **({"policy": routing_context} if routing_context else {}))
        return name if learned_pick else None

    for t in config.WEIGHTS:
        names = cfg.routing[t]
        kinds[t] = RoutingKindDTO(model=names[0] if names else None, fallbacks=names[1:],
                                  locked=bool(cfg.routing_locked.get(t)),
                                  learned=learned(t, lambda t=t: weight_pick(t)), **tuned(t))

    def reviewer_pick() -> str | None:
        if cfg.review_profile:      # the owner's explicit choice, not a learned one
            return None
        baseline = agents.default_review_profile(cfg, None, repo_root=repo)
        pick = agents.default_review_profile(cfg, None, db, repo)
        return pick if pick != baseline else None

    kinds["reviewer"] = RoutingKindDTO(model=cfg.review_profile or cfg.reviewer,
                                       fallbacks=cfg.reviewer_fallbacks,
                                       locked=bool(cfg.routing_locked.get("reviewer")),
                                       learned=learned("reviewer", reviewer_pick), **tuned("reviewer"))
    kinds["supervisor"] = RoutingKindDTO(model=cfg.supervisor_profile, fallbacks=cfg.supervisor_fallbacks,
                                         locked=bool(cfg.routing_locked.get("supervisor")), **tuned("supervisor"))
    return kinds


@_json
def get_storage(db: DB, request: Request) -> Any:
    """brindle's disk use: every worktree classified merged / abandoned / active
    with its size and why it must stay (``disk.storage_report``), as last
    measured, at once: measuring walks every worktree, so it runs on a thread
    of its own (``storage_reports``), plus ``measured_at`` and ``refreshing``.
    ``fresh=1`` measures again now (unless a measurement is under way)."""
    from brindle.daemon.storage_reports import REPORTS

    return REPORTS.get(_repo(request), fresh=request.query_params.get("fresh") in ("1", "true"))


@_heavy_json
def get_agents_doctor(db: DB, request: Request) -> Any:
    return doctor.agent_findings(db, _need_repo(request), user_only=request.query_params.get("scope") == "user").to_json()


@_json
@profiles.reading()
@agents.reading_launch_environment()
@license.reading()
def get_doctor(db: DB, request: Request) -> Any:
    return [dataclasses.asdict(c) for c in doctor.checks(_repo(request), db=db)]


@_json
def provider_preflight(db: DB, request: Request) -> Any:
    """What would stop a session on this provider in ``repo`` before its first
    turn: the items POST /v1/sessions answers 409 with, for the identity its
    chat would run as (see brindle.preflight). Native, which runs no chat,
    and a request without ``repo`` get the provider's checks as brindle sees it."""
    from brindle import preflight, provider_homes
    from brindle.daemon.routes_actions import session_blockers

    provider, repo = request.path_params["provider"], _repo(request)
    provider_homes.confirm_login(provider)
    if repo is None or provider == "native":
        items = preflight.check(provider, repo)
    else:
        if provider not in preflight.PROVIDERS:
            raise ServiceError("invalid", f"provider must be one of {', '.join(preflight.PROVIDERS)}")
        blocked = session_blockers(db, repo, provider, read_only=True)
        items = blocked.items if blocked else []
    return [PreflightItemDTO(**i.to_json()).to_json() for i in items]


@_json
def providers_installed(db: DB, request: Request) -> Any:
    """Each provider CLI as a terminal would find it (PATH, then the makers'
    standard places): ``state`` "installed", "missing" or "off" (turned off
    in brindle), the path brindle runs and its version, whether it is signed
    in according to its CLI (null if unknown), every install found, and
    brindle's config home for it (null for Antigravity, which shares ~/.gemini)."""
    from brindle import providers_install

    return providers_install.statuses()


# GET /providers/usable answers from the last full answer for the repo: telling
# whether each CLI is signed in runs the CLI (a second or more for them all),
# which the New session page must not wait on. Each ask has the answer worked
# out again on a thread of its own (the first answer is told without running
# any CLI); one that changes is published as a "providers.usable" event, and
# the page asks again.


@dataclasses.dataclass
class _UsableCache:
    lock: threading.Lock = dataclasses.field(default_factory=threading.Lock)
    answers: dict[str, dict] = dataclasses.field(default_factory=dict)   # repo → its last answer
    refreshing: set[str] = dataclasses.field(default_factory=set)
    again: set[str] = dataclasses.field(default_factory=set)       # asked for while one ran


_usable_cache = _UsableCache()


def _usable_answer(db: DB, repo: str) -> dict:
    from brindle import paths
    from brindle.service import sessions as svc

    known = db.conn.execute(f"SELECT 1 FROM workspaces WHERE {paths.sql_same('repo_root')} LIMIT 1",
                            (paths.sql_arg(repo),)).fetchone()
    root = repo if known else git.main_repo_root(repo)   # a repo brindle knows needs no git to name it
    usable = svc.usable_providers(root)
    return {"usable": usable, "default": usable[0] if usable else None}


def _refresh_usable(repo: str) -> None:
    """Work ``repo``'s answer out again in the background. While one already
    runs (it may have begun before a sign-in this ask is about), one more
    follows it: never more than one running and one waiting."""
    with _usable_cache.lock:
        if repo in _usable_cache.refreshing:
            _usable_cache.again.add(repo)
            return
        _usable_cache.refreshing.add(repo)
    _start_usable_refresh(repo)


class _UsableWorker:
    """Runs the usable-CLI refreshes in turn on one long-lived thread instead
    of a thread per refresh. Started at the first refresh, and again if it
    ever ended. Each refresh runs in a fresh context, so no request's
    deadline cuts the CLIs' checks short."""

    def __init__(self) -> None:
        self.jobs: queue.SimpleQueue[str] = queue.SimpleQueue()
        self.lock = threading.Lock()
        self.thread: threading.Thread | None = None

    def submit(self, repo: str) -> None:
        self.jobs.put(repo)
        with self.lock:
            if self.thread is None or not self.thread.is_alive():
                self.thread = threading.Thread(target=self._run, name="brindle-usable-refresh", daemon=True)
                self.thread.start()

    def _run(self) -> None:
        while True:
            contextvars.Context().run(_run_usable_refresh, self.jobs.get())


_usable_worker = _UsableWorker()


def _start_usable_refresh(repo: str) -> None:
    _usable_worker.submit(repo)


def _run_usable_refresh(repo: str) -> None:
    from brindle import bus

    try:
        db = DB.reader()
        try:
            answer = _usable_answer(db, repo)
            with _usable_cache.lock:
                before = _usable_cache.answers.get(repo)
                _usable_cache.answers[repo] = answer
            if before != answer:
                bus.publish(db.writer, "providers.usable", repo_root=repo, **answer)
        finally:
            db.done()
    except Exception:  # noqa: BLE001 - the last answer stands; the next read tries again
        log.debug("brindle: refreshing the usable CLIs for %s failed", repo, exc_info=True)
    finally:
        with _usable_cache.lock:
            follow = repo in _usable_cache.again
            _usable_cache.again.discard(repo)
            if not follow:
                _usable_cache.refreshing.discard(repo)
        if follow:      # still marked running: the waiting one goes now
            _start_usable_refresh(repo)


@_json
def providers_usable(db: DB, request: Request) -> Any:
    """What a new supervisor session in ``repo`` can run on, by the rule POST
    /sessions starts by (service.sessions.supervisor_provider): ``usable``,
    each CLI that is installed, signed in, turned on and allowed by the org's
    policy, in preference order, and ``default``, the one a start with no
    provider runs on (null when none is usable: such a start is refused).
    Answered at once from the last answer, re-checked behind the reply: no CLI runs here."""
    from brindle import providers

    repo = _need_repo(request)
    with _usable_cache.lock:
        got = _usable_cache.answers.get(repo)
    if got is None:
        # The first ask: each sign-in as last told (a CLI not yet asked counts as signed in,
        # which a start's preflight still checks), while the full answer is worked out.
        with providers.no_sign_in_probes():
            answer = _usable_answer(db, repo)
        with _usable_cache.lock:
            _usable_cache.answers.setdefault(repo, answer)
        _refresh_usable(repo)
        return answer
    # Every ask has it worked out again behind the reply (one at a time per repo): a sign-in,
    # an install or a CLI turned on since tells nothing brindle watches, and the page asks only
    # when it opens or hears the answer changed. A CLI signed in stays told (providers.SIGNED_IN_TTL),
    # so the check behind a page that opens again and again is mostly free.
    _refresh_usable(repo)
    return got


@_json
def provider_connection(db: DB, request: Request) -> Any:
    """How the provider connects (brindle.connections): sign-in, API key or a
    cloud, and for a cloud its settings and login (valid, expiry, the command
    that renews it). ``managed`` says why the org decides it instead."""
    from brindle import connections

    try:
        got = connections.view(request.path_params["provider"], _repo(request), db)
    except connections.Invalid as e:
        raise ServiceError("invalid", str(e)) from None
    return ProviderConnectionDTO(**got).to_json()


@_json
def providers_native_leads(db: DB, request: Request) -> Any:
    """The models a new session's lead can run on in brindle's own loop, for
    New session's "In brindle" group: ``leads``, each ``model`` (what POST
    /sessions takes with provider "native"), ``label``, ``pays`` and the
    ``profile`` it comes from (null for a key's model); and ``default``, the
    ``model`` a session leads on when the person has picked none (null with
    no leads). Never a subscription (native.leads)."""
    from brindle.native import leads

    rows = leads.lead_models(_need_repo(request))
    first = leads.default_lead(rows)
    return {"leads": [lead.to_json() for lead in rows], "default": first.model if first else None}


@_json
def cloud_options(db: DB, request: Request) -> Any:
    """The cloud choices this machine is set up for, from the cloud CLIs' own
    files: AWS profiles (SSO or not), gcloud's application-default login and
    default project, the Azure CLI's tenant, and the usual regions. No secrets."""
    from brindle import connections

    return CloudOptionsDTO(**connections.options()).to_json()


@lru_cache(maxsize=1)
def _account_details(ent: license.Entitlement, generation: int | None,
                     period: int) -> tuple[AccountDTO, license.Entitlement, bool]:
    """Identity and orgs share a read, including offline misses. Entitlement,
    credential generation and a bounded period keep it scoped to this login.
    Repo-specific learning state is resolved separately on every request.
    Also returns the entitlement the answer is for (the team's, when this read
    found one brindle switched to: brindle.pro.team_seat), and whether the
    read is stale: made for a sign-in or org other than ``ent``'s or the one
    stored by the end, so nothing it read may be answered."""
    from brindle.pro import auth, team_seat
    from brindle.pro.account import ProAccount

    account = ProAccount()
    stale = (AccountDTO(signed_in=True, plan=ent.plan), ent, True)
    seen = team_seat.snapshot(account.store)      # what everything below is read for
    if not team_seat.holds(seen, ent):
        return stale
    with ThreadPoolExecutor(max_workers=1) as pool:
        # The two reads can overlap. Keep the request's deadline on the worker.
        org_read = pool.submit(contextvars.copy_context().run, account.orgs, None)
        try:
            who = auth.me(account._client(None), account.store)
        except Exception:  # noqa: BLE001 - identity is optional while offline
            log.debug("brindle: daemon couldn't read the account's identity", exc_info=True)
            who = {}
        try:
            # For the app's org picker; the plan still shows when the org list can't be had.
            orgs = org_read.result()
        except Exception:  # noqa: BLE001 - offline, or the backend refused
            log.debug("brindle: daemon couldn't list the account's orgs", exc_info=True)
            orgs = []
    if not team_seat.still(account.store, seen):
        return stale
    offer: tuple[str, ...] = ()
    if orgs:
        # A team that appeared since the last look: switch to it when that's safe, else offer it.
        seat = account.settle_team_seat(account._client(None), "refresh", read=(seen, orgs))
        if seat.stale:
            return stale
        offer = seat.offer
        if seat.switched is not None:
            from brindle.pro import chat_link

            chat_link.recheck_account()     # the sign-in changed here: Team chat follows it now
            # The switch's own entitlement is the answer: the list read before it, now current there.
            ent = seat.switched
            orgs = [{**o, "current": o["id"] == ent.org_id} for o in orgs]
    return AccountDTO(signed_in=True, name=who.get("name"), email=who.get("email"), plan=ent.plan, orgs=orgs,
                      team_offer=list(offer)), ent, False


license._clear_hooks.append(_account_details.cache_clear)


@_json
def account(db: DB, request: Request) -> Any:
    from brindle.pro import chat_link

    chat_link.recheck_account(if_changed=True)
    try:
        ent = license.current(refresh=False)
    except license.LicenseError:
        return AccountDTO(signed_in=False).to_json()
    details, answered, stale = _account_details(ent, license._disk_cache_generation(),
                                                 int(time.monotonic() // license.CACHE_SECONDS))
    if stale:
        # Another sign-in (or an org switch) landed while reading: read again for the one stored
        # now, its entitlement included (clear_cache also empties _account_details).
        license.clear_cache()
        try:
            ent = license.current(refresh=False)
        except license.LicenseError:      # signed out meanwhile
            return AccountDTO(signed_in=False).to_json()
        details, answered, stale = _account_details(ent, license._disk_cache_generation(),
                                                     int(time.monotonic() // license.CACHE_SECONDS))
        if stale:      # changing again: answer the plan alone, never another sign-in's orgs
            _account_details.cache_clear()
    ent = answered
    # Signed in, the DTO carries more: the org, status, features, seats, role,
    # expiry and grace; whether hosted learning is entitled, whether it is
    # effectively on for `repo` (its setting resolved as the engine does), and
    # the learner's kept note when it said anything. Never the tokens.
    from brindle import learning, plugins

    available = plugins.LEARNING_FEATURE in ent.features and not ent.in_grace
    repo = _repo(request)
    cfg = config.load_repo_config(repo) if repo else config.RepoConfig()
    on = available and plugins.learning_name(cfg) == plugins.CLOUD
    note = learning.kept_note(cfg, repo) if on and repo else None
    codex_scope = quota.codex_usage_scope()
    return {**details.to_json(),
            "subject": ent.sub, "org_id": ent.org_id, "status": ent.status, "features": sorted(ent.features),
            "claude_usage_scope": quota.claude_usage_scope(),
            "codex_usage_scope": codex_scope.identity if codex_scope else None,
            "seats": ent.seats, "role": ent.role, "expires_at": ent.exp,
            "in_grace": ent.in_grace, "grace_until": ent.grace_until,
            "learning_available": available, "learning": on, "learning_note": note}


@_json
def github_connection(db: DB, request: Request) -> Any:
    """brindle's own GitHub sign-in (brindle.github_connect): whether there is one, of what
    kind, and whether gh's can be copied. Reads brindle's store and gh's config: no keychain."""
    from brindle import git, github_connect
    from brindle.service.dto import GitHubConnectionDTO

    git.forget_gh_lookup()      # the app reads this again after `gh auth login`
    return GitHubConnectionDTO(**github_connect.status()).to_json()


@_json
def get_cost(db: DB, request: Request) -> Any:
    cost.require_entitled()
    days = int(request.query_params.get("days") or COST_DAYS)
    s = cost.summary(db, _repo(request), now=time.time(), days=days)

    def bucket(b: cost.Bucket) -> dict:
        return {"dollars": b.dollars, "tokens": b.tokens, "unknown": b.unknown, "free": b.free}

    return {"days": s.days, "total": bucket(s.total),
            "by_model": {m: bucket(b) for m, b in s.by_model.items()}}


def _with_kept(request: Request, query: dict[str, str], ask: Callable[[], list[dict]], *, plan_repos: bool = False) -> list[dict]:
    return _read_with_kept(request, query, lambda: [("user", {"docs": ask()})], plan_repos=plan_repos)(set())


def _read_with_kept(request: Request, query: dict[str, str], ask: Callable[[], list[tuple[str, dict]]], *,
                    plan_repos: bool = False) -> Callable[[set[str]], list[dict]]:
    """The docs kept on this Mac (local_library) with the server's ``ask()``
    answers, each doc once (a kept doc's shared server copy is the kept
    one, archived if either is), newest first. With the library on this
    Mac, a server out of reach leaves just the kept docs. ``ask`` answers
    ``(scope, answer)`` pairs, merged only once the scopes left meanwhile are
    known, so a removed team's copy cannot displace a retained one."""
    from brindle.pro import local_library

    repo = _repo(request)
    kept = local_library.records()
    seen: dict[str, dict] = {d["doc_id"]: d for d in local_library.listed(query, own_scope(repo))} if kept else {}
    if plan_repos:
        for r in kept:
            if ((r.get("source") or {}).get("kind") == "goal" and isinstance(r.get("repo_root"), str)
                    and r["doc_id"] in seen):
                seen[r["doc_id"]]["plan_repo"] = r["repo_root"]
                if r.get("shared"):
                    seen[r["doc_id"]]["shared_with"] = r["shared"]
    held = {r["server_id"]: r["doc_id"] for r in kept if r.get("server_id")}
    try:
        got = ask()
    except ServiceError as e:
        # A sign-in replaced mid-request is refused whole, never answered with another account's kept docs.
        if e.code == "account_changed" or not library_on_this_mac(repo):
            raise
        got = []

    def merge(left: set[str]) -> list[dict]:
        for scope, answer in got:
            if scope in left:
                continue
            for d in answer.get("docs") or []:
                if not (isinstance(d, dict) and isinstance(d.get("doc_id"), str)):
                    continue
                if d["doc_id"] not in held:
                    seen.setdefault(d["doc_id"], d)
                elif d.get("archived_at") is not None and held[d["doc_id"]] in seen:
                    seen[held[d["doc_id"]]]["archived_at"] = d["archived_at"]
        return sorted(seen.values(), key=lambda d: -float(d.get("created_at") or 0))

    return merge


class _RefusedForNow(Exception):
    """A server listing refused for now (routes_actions.refused_for_now), carried past _with_kept, which
    would answer with this Mac's docs alone: the listing answers with its last list instead
    (:func:`_kept_listing`), or the refusal."""

    def __init__(self, error: ServiceError):
        super().__init__(error.message)
        self.error = error


def _for_now(request: Request, ask: Callable[[], list]) -> Callable[[], list]:
    """``ask``, a refusal for now carried past _with_kept; but with the library on this Mac, the docs kept
    here are the listing, so the refusal is left to _with_kept, which answers with them."""
    from brindle.daemon.routes_actions import refused_for_now

    def asked() -> list:
        try:
            return ask()
        except ServiceError as e:
            if refused_for_now(e) and not library_on_this_mac(_repo(request)):
                raise _RefusedForNow(e) from e
            raise
    return asked


# Asks the server for the docs the person archived too, each marked ``archived_at``: a doc kept on this Mac
# whose server copy is archived is known to be.
EVERY_DOC = {"archived": "1"}


def _own_docs(request: Request, query: dict[str, str], *, plan_repos: bool = False) -> list[dict]:
    """The person's own docs: those kept on this Mac and those on the servers."""
    return _with_kept(request, query, _for_now(request, lambda: docs_api("GET", "/analysis-docs", repo=_repo(request),
                                                                         scope="user", query=query).get("docs") or []),
                      plan_repos=plan_repos)


def _all_docs(request: Request, query: dict[str, str], *, plan_repos: bool = False) -> Callable[[set[str]], list[dict]]:
    """The docs of every scope of docs_scopes and those kept on this Mac, each doc once, newest first."""
    return _read_with_kept(request, query,
                           _for_now(request, lambda: docs_everywhere("/analysis-docs", _repo(request), query)),
                           plan_repos=plan_repos)


def _listed_plan_shared(doc: dict) -> bool:
    return bool((doc.get("scope") or {}).get("kind", "user") != "user"
                or doc.get("shared_with") or _doc_has_shares(doc))


def _local_plan_drafts(db: DB, session: str | None, listed: set | None, shared_copies: set,
                       *, archived: bool = False) -> list[dict]:
    """This Mac's drafts, including written plans retained after their
    session ended. A plan shared from here is the Library's doc
    ``listed`` there; one the Library didn't list (the org signed in now has
    no Library, or isn't the one it was shared from) stays listed from here,
    ``draft.shared``, with the org it was shared under (``draft.org``) to
    switch back to, rather than vanishing from its author's Library.
    ``draft.phase`` is plans.phase_of; a plan building or shipped here that was
    never shared stays listed with its session still there, as its Building or
    Shipped row. Its saved Library copy is listed instead while it builds, and
    once shipped if that copy is shared (_with_plan_repos gives it the phase).
    For Archived, these are fallback rows for local plans. A scoped archive
    passes the document IDs that a fallback row must belong to."""
    from brindle import identity_lock, plans, visuals

    if not archived and not visuals.enabled():
        return []
    latest = "(SELECT state FROM plan_versions pv WHERE pv.plan_id=p.id ORDER BY version DESC LIMIT 1)"
    shipped = f"{latest}='{plans.V_SHIPPED}'"
    eligible = (
        "EXISTS (SELECT 1 FROM plan_archives pa WHERE pa.plan_id=p.id)" if archived else
        "(p.state IN ('writing', 'open', 'redirected') OR (p.state='closed' AND p.rev>0)"
        " OR (p.state='approved' AND (NOT EXISTS (SELECT 1 FROM agents a WHERE a.id=p.root_id)"
        f" OR (s.plan_id IS NULL AND {latest} IN ('{plans.V_BUILDING}', '{plans.V_SHIPPED}')))))"
    )
    rows = db.conn.execute(
        "SELECT p.id, p.root_id, p.created_at, p.updated_at, v.title, v.repo_root, s.doc_id AS shared, s.org_id,"
        f" p.state, p.rev, {shipped} AS shipped,"
        " p.library_doc_id, (SELECT MAX(version) FROM plan_versions pv WHERE pv.plan_id=p.id) AS latest_version,"
        " p.rev>0 AND NOT EXISTS (SELECT 1 FROM agents a WHERE a.id=p.root_id) AS retained,"
        " s.plan_id IS NOT NULL OR EXISTS (SELECT 1 FROM plan_unshares u WHERE u.doc_id=p.library_doc_id) AS sharing"
        " FROM plans p JOIN visuals v ON v.id=p.id"
        " LEFT JOIN plan_shares s ON s.plan_id=p.id"
        f" WHERE {eligible}"
        + (" AND p.root_id=?" if session else ""), (session,) if session else (),
    ).fetchall()
    if archived and listed is not None:
        rows = [r for r in rows if r["shared"] in listed or r["library_doc_id"] in listed]
    elif not archived and listed:
        rows = [r for r in rows if (not r["shared"] or r["shared"] not in listed)
                and not (r["state"] == "approved" and r["library_doc_id"] in listed
                         and (not r["shipped"] or r["library_doc_id"] in shared_copies))]
    hidden = plans.hidden_kept_plans(db, [r["id"] for r in rows])
    return [{"doc_id": r["id"], "kind": "design", "title": r["title"],
             "created_at": r["created_at"], "updated_at": r["updated_at"],
             **({"latest_version": r["latest_version"]} if r["latest_version"] else {}),
             # Its private Library copy (shared_docs.save_private), which this row stands for in the list.
             **({"private_copy": r["library_doc_id"]} if not archived and r["library_doc_id"] and not r["shared"] else {}),
             **({"kept_plan_id": r["id"]} if r["retained"] and not r["sharing"]
                 and r["library_doc_id"] not in shared_copies else {}),
             "draft": {"repo": r["repo_root"], "session": r["root_id"],
                       "phase": plans.phase_of(dict(r), db.plan_versions(r["id"])),
                       **({"shared": True} if r["shared"] else {}), **({"org": r["org_id"]} if r["shared"] and r["org_id"] else {})}}
            for r in rows if r["id"] not in hidden and not identity_lock.locked_by(r["root_id"])]


def _in_sharing_org(org_id: str | None) -> bool:
    """Whether the account is signed in to the org the plan was shared from (shared_docs._not_its_sharer):
    in another, its Library is another one. A share older than its org column is matched by account alone."""
    from brindle.pro import shared_docs

    if org_id is None:
        return True
    ent = shared_docs.signed_in()
    return ent is not None and ent.org_id == org_id


def _with_plan_repos(db: DB, docs: list[dict], repo: str | None, *, versions: Any = None) -> list[dict]:
    """Place saved plans in the Library with their repo, approval history, a never-shared one's phase once approved
    (``plan_phase``; ``plan_version``: its latest version here, which Mark shipped names) and any delete
    action, omitting empty closed drafts. ``copy_rev``: the saved copy's Library revision holding that version,
    absent when it isn't known to hold it. ``versions``: the versions the Library just listed for one document."""
    from brindle import identity_lock, plan_ownership, plans
    from brindle.pro import shared_docs

    if not docs:
        return docs
    sources = {d["doc_id"]: (s["ref"], s["session"]) for d in docs
               if isinstance(s := d.get("source"), dict) and s.get("kind") == "goal"
               and isinstance(s.get("ref"), str) and isinstance(s.get("session"), str)}
    rows = db.conn.execute(
        "SELECT p.id, p.root_id, p.state, p.rev, p.origin, v.repo_root, s.doc_id AS shared_id, s.owner, s.access_refused, s.org_id,"
        " p.library_doc_id, p.rev>0 AND a.id IS NULL AS retained,"
        " (SELECT json_group_array(json_object('version', version, 'rev', rev))"
        " FROM plan_versions WHERE plan_id=p.id) AS local_versions,"
        " (SELECT state FROM plan_versions pv WHERE pv.plan_id=p.id ORDER BY version DESC LIMIT 1) AS phase,"
        " json_extract(s.review, '$.latest_version') AS library_latest,"
        " (SELECT MAX(version) FROM plan_versions pv WHERE pv.plan_id=p.id) AS version,"
        " json_extract(s.review, '$.versions') AS library_versions,"
        " s.plan_id IS NOT NULL OR EXISTS (SELECT 1 FROM plan_unshares u WHERE u.doc_id=p.library_doc_id) AS sharing"
        " FROM plans p"
        " JOIN visuals v ON v.id=p.id LEFT JOIN plan_shares s ON s.plan_id=p.id"
        " LEFT JOIN agents a ON a.id=p.root_id"
        " WHERE s.doc_id IN (SELECT value FROM json_each(:docs))"
        " OR (p.state='approved' AND (p.library_doc_id IN (SELECT value FROM json_each(:docs))"
        " OR p.id IN (SELECT value FROM json_each(:refs))))"
        " OR (p.state='closed' AND p.rev=0 AND p.id IN (SELECT value FROM json_each(:refs)))"
        f" ORDER BY {shared_docs.PLAN_SHARE_ORDER}",
        {"docs": json.dumps([d["doc_id"] for d in docs]), "refs": json.dumps(list({ref for ref, _ in sources.values()}))},
    ).fetchall()
    hidden = plans.hidden_kept_plans(db, [r["id"] for r in rows])
    # Select the same origin as the reader before refusing a hidden or inaccessible copy.
    links = [r for r in rows if r["shared_id"]]
    rows = [r for r in rows if r["id"] not in hidden]
    approved = {(r["id"], r["root_id"]): r for r in rows if r["state"] == "approved"}
    filed = {r["library_doc_id"]: r for r in approved.values() if r["library_doc_id"]}
    account = shared_docs.account() if any(r["retained"] for r in approved.values()) else None
    empty_closed = {(r["id"], r["root_id"]) for r in rows if r["state"] == "closed" and r["rev"] == 0}
    owner = None
    if links:
        try:
            owner = own_scope(repo)["id"]
        except ServiceError:
            pass
    shared = {}
    for r in links:
        if owner and r["owner"] == owner:
            shared.setdefault(r["shared_id"], r)
    placed = []
    for d in docs:
        doc_id = d["doc_id"]
        if sources.get(doc_id) in empty_closed:
            continue
        row = filed.get(doc_id) or approved.get(sources.get(doc_id))
        if row and row["shared_id"] == doc_id:
            row = None
        origin = shared.get(doc_id)
        if origin and origin["id"] not in hidden and not origin["access_refused"]:
            row = origin
        if row and not identity_lock.locked_by(row["root_id"]):
            d = dict(d, plan_repo=row["repo_root"])
            # A shared author's reader and its archive links use this plan's approval numbers.
            # The Library may only know the document revision, or count withdrawn asks too.
            if row is origin:
                # A list response can omit the grants _designs_marked looks for. Open
                # the plan reader even before the separate design detail read arrives.
                d["kind"] = "design"
                # An older Library names no versions: then the author's own are all there is.
                # A history of only withdrawn versions names no latest, and still says which numbers are gone.
                rows_there = versions if versions is not None else json.loads(row["library_versions"] or "[]")
                named = (d.get("latest_version") or row["library_latest"] or row["origin"] is not None
                         or row["state"] == plan_ownership.TAKEN or shared_docs.numbered_versions(rows_there))
                own = json.loads(row["local_versions"])
                if own and named:
                    own = plan_ownership.shown_versions(db.conn, row["id"], own, versions)
                if own and _in_sharing_org(row["org_id"]):
                    d["local_versions"] = sorted(own, key=lambda v: v["version"], reverse=True)
            if row["shared_id"] is None and row["phase"] in (plans.V_APPROVED, plans.V_BUILDING, plans.V_SHIPPED):
                # `shown_plan_id`: of two copies here, the one whose phase and version the row shows.
                d.update(shown_plan_id=row["id"], plan_phase=row["phase"], plan_version=row["version"])
                if (rev := plan_ownership.saved_rev(db, row["id"])) is not None:
                    d["copy_rev"] = rev
            if (row["state"] == "approved" and row["retained"] and not row["sharing"] and not _listed_plan_shared(d)
                    and (d.get("scope") or {}).get("id", account) == account):
                d["kept_plan_id"] = row["id"]
        placed.append(d)
    return placed


DESIGN_GRANTS = ("can_edit", "can_comment")


def _designs_marked(docs: list) -> list:
    """The Library lists a shared design with this reader's grants on it
    (``can_edit``, ``can_comment``: it gives no other doc those) and with its
    reader model's kind (feature, bugfix, ...), never "design". The app opens
    what is listed as ``kind: "design"`` in the design reader (the author's
    plan, or a reviewer's Approve and comments); anything else in the plain
    doc reader, with no review actions. So a design is listed as one."""
    return [dict(d, kind="design") if isinstance(d, dict) and any(g in d for g in DESIGN_GRANTS) else d
            for d in docs]


def _plans_behind(db: DB, listed: list[dict]) -> list:
    """The local plan behind each of ``listed`` (Library docs or local drafts), in order: its row
    (``id``; ``archived``: in this device's archive), or None without one of this account's to show."""
    from brindle import identity_lock, plans
    from brindle.pro import shared_docs

    if not listed:
        return []
    sources = {d["doc_id"]: (s["ref"], s["session"]) for d in listed
               if isinstance(s := d.get("source"), dict) and s.get("kind") == "goal"
               and isinstance(s.get("ref"), str) and isinstance(s.get("session"), str)}
    plan_ids = {d["doc_id"] for d in listed if d.get("draft")}
    plan_ids.update(ref for ref, _ in sources.values())
    rows = db.conn.execute(
        "SELECT p.id, p.root_id, p.owner, p.library_doc_id, s.doc_id AS shared_id, s.owner AS shared_owner,"
        " pa.plan_id IS NOT NULL AS archived FROM plans p"
        " LEFT JOIN agents a ON a.id=p.root_id LEFT JOIN plan_shares s ON s.plan_id=p.id"
        " LEFT JOIN plan_archives pa ON pa.plan_id=p.id"
        " WHERE p.id IN (SELECT value FROM json_each(:plans))"
        " OR p.library_doc_id IN (SELECT value FROM json_each(:docs))"
        " OR s.doc_id IN (SELECT value FROM json_each(:docs))"
        f" ORDER BY {shared_docs.PLAN_SHARE_ORDER}",
        {"docs": json.dumps([d["doc_id"] for d in listed]), "plans": json.dumps(sorted(plan_ids))},
    ).fetchall()
    if not rows:
        return [None] * len(listed)
    account = shared_docs.account()
    hidden = plans.hidden_kept_plans(db, [r["id"] for r in rows], account=account)
    by_plan, by_doc = {}, {}
    for row in rows:
        owner = row["owner"] or row["shared_owner"]
        if (row["id"] in hidden or (owner and owner != account)
                or identity_lock.locked_by(row["root_id"])):
            continue
        by_plan[row["id"], row["root_id"]] = row
        if row["shared_id"] and row["shared_owner"] == account:
            by_doc.setdefault(row["shared_id"], row)
        if row["library_doc_id"] and (row["library_doc_id"] != row["shared_id"] or row["shared_owner"] == account):
            by_doc.setdefault(row["library_doc_id"], row)

    behind = []
    for doc in listed:
        doc_id = doc["doc_id"]
        if isinstance(draft := doc.get("draft"), dict) and isinstance(draft.get("session"), str):
            behind.append(by_plan.get((doc_id, draft["session"])))
        else:
            behind.append(by_doc.get(doc_id) or by_plan.get(sources.get(doc_id)))
    return behind


def _archive_listing(db: DB, docs: list[dict], archived: bool) -> list[dict]:
    """The Archived view's docs, or the others. A doc is archived if the server says this person
    archived it (``archived_at``) or its local plan is in this device's archive."""
    listed = [d for d in docs if isinstance(d, dict) and isinstance(d.get("doc_id"), str)]
    behind = iter(_plans_behind(db, listed))
    out = []
    for doc in docs:
        if not isinstance(doc, dict) or not isinstance(doc.get("doc_id"), str):
            if not archived:
                out.append(doc)
            continue
        row = next(behind)
        if (doc.get("archived_at") is not None or bool(row and row["archived"])) == archived:
            out.append(dict(doc, **({"local_plan_id": row["id"]} if row else {}),
                            **({"archived": True} if archived else {})))
    return out


def _archived_plan_listing(db: DB, docs: list[dict], session: str | None, *, scoped: bool = False) -> list[dict]:
    """List every archived plan, including earlier imports of a document that represents another plan."""
    listed = [d for d in docs if isinstance(d, dict) and isinstance(d.get("doc_id"), str)]
    shared = {d["doc_id"] for d in listed if _listed_plan_shared(d)}
    scope_docs = {d["doc_id"] for d in listed} if scoped else None
    drafts = _local_plan_drafts(db, session, scope_docs, shared, archived=True)
    rows = _archive_listing(db, [*docs, *drafts], True)
    represented = {d.get("local_plan_id") for d in rows if not d.get("draft")}
    return sorted((d for d in rows if not d.get("draft") or d["local_plan_id"] not in represented),
                  key=lambda d: -float(d.get("updated_at") or d.get("created_at") or 0))


@_json
def analysis_docs(db: DB, request: Request) -> Any:
    """The library's docs (``{"docs": [...]}``, each as the server lists it,
    a design marked ``kind: "design"``), filtered by ``scope`` (user,
    team:<id> or org:<id>; none: every scope the person reads, see
    docs_scopes), ``topic``, ``kind`` and ``session``.
    The Library list can also request local plan drafts with ``drafts=true``.
    ``archived=1`` shows what the person archived, on the server or on this device.
    ``expected_org`` and ``expected_sub`` (both or neither) name the account
    the caller is showing: signed in as another, the listing is refused."""
    from brindle.daemon.library_listings import expected_account
    from brindle.daemon.routes_actions import refused_for_now
    from brindle.pro import local_library

    q = request.query_params
    expected = expected_account(q)
    archived = q.get("archived") == "1"
    # Both views read every doc (archived=1) and split here, so a kept listing serves either, and a
    # plan whose shared copy is archived isn't taken for one the Library doesn't have (a local draft).
    query = {**{k: q[k] for k in ("topic", "kind", "session") if q.get(k)}, **EVERY_DOC}
    scope = q.get("scope")
    listing = (scope or "", tuple(sorted(query.items())))
    local_drafts_allowed = not query.get("topic") and query.get("kind", "design") == "design"
    if scope and scope != "user":
        got = _kept_listing(request, listing, lambda: docs_api("GET", "/analysis-docs", repo=_repo(request),
                                                                   scope=scope, query=query), expected=expected)
        if not isinstance(got.get("docs"), list):
            return got
        listed = [d for d in got["docs"] if isinstance(d, dict) and isinstance(d.get("doc_id"), str)]
        docs = _designs_marked(local_library.with_archives(listed))
        if local_drafts_allowed and (archived or q.get("drafts") == "true"):
            docs = _with_plan_repos(db, docs, _repo(request))
        if archived and local_drafts_allowed:
            return dict(got, docs=_archived_plan_listing(db, docs, query.get("session"), scoped=True))
        return dict(got, docs=_archive_listing(db, docs, archived))
    include_drafts = (archived or q.get("drafts") == "true") and local_drafts_allowed
    error = None
    try:
        docs = _kept_listing(request, (*listing, include_drafts), lambda: (_own_docs if scope == "user" else _all_docs)(
            request, query, plan_repos=include_drafts), expected=expected)
    except ServiceError as e:
        # This Mac's plans stand in only where there is no Library to list them (not entitled, another
        # org's): a listing refused for now with none kept is an error, never shared plans as Drafts.
        # Nor do they for a caller that named its account: the refusal may be that another is signed in.
        if not include_drafts or expected or (not archived and refused_for_now(e)):
            raise
        error = e
        docs = []
    if archived and include_drafts:
        docs = _with_plan_repos(db, _designs_marked(docs), _repo(request))
        return {"docs": _archived_plan_listing(db, docs, query.get("session"))}
    drafts = []
    if include_drafts:
        listed = {d.get("doc_id") for d in docs if isinstance(d, dict)}
        shared_copies = {d.get("doc_id") for d in docs if isinstance(d, dict) and _listed_plan_shared(d)}
        drafts = _local_plan_drafts(db, query.get("session"), listed, shared_copies)
        # A draft stands for its private Library copy, so archiving that copy archives the row.
        copies_archived = {d.get("doc_id") for d in docs if isinstance(d, dict) and d.get("archived_at") is not None}
        drafts = [d for d in drafts if d.get("private_copy") not in copies_archived]
    if error and not drafts:
        raise error
    docs = _designs_marked(docs)
    if include_drafts:
        docs = _with_plan_repos(db, docs, _repo(request))
    if drafts:
        # An open plan of this Mac's is one row, opened in its session: its private Library copy isn't a second.
        # Nothing reads that copy for the row, which may be shared or marked there: it makes no new shipped mark
        # (`copy_unchecked`); the plan's reader, which does read it, can.
        # Someone whose plan has no Library has no copy to ask about, unless signing in may bring it back.
        no_library = error is not None and error.code == "not_entitled" and not error.extra.get("sign_in")
        for d in drafts:
            if not no_library and "private_copy" in d:
                d["copy_unchecked"] = True
        private = {d.pop("private_copy") for d in drafts if "private_copy" in d}
        docs = [d for d in docs if d.get("doc_id") not in private]
        # A shipped plan's own row says Shipped, so it stands for its saved copy too, unless that one is shared.
        shipped = {d["doc_id"] for d in drafts if d["draft"]["phase"] == "shipped"}
        docs = [d for d in docs if not (isinstance(source := d.get("source"), dict) and source.get("kind") == "goal"
                                        and isinstance(ref := source.get("ref"), str) and ref in shipped
                                        and d.get("doc_id") not in shared_copies)]
        # A saved copy may still be visible after its local share link has been removed.
        saved = {source.get("ref") for d in docs if isinstance(source := d.get("source"), dict)
                 and source.get("kind") == "goal" and isinstance(source.get("ref"), str)}
        docs = sorted([*docs, *(d for d in drafts if d["doc_id"] not in saved)],
                      key=lambda d: -float(d.get("updated_at") or d.get("created_at") or 0))
    return {"docs": _archive_listing(db, docs, archived)}


def _topic_counts(docs: list[dict]) -> dict:
    counts: dict[str, int] = {}
    for d in docs:
        if d.get("archived_at") is not None:
            continue
        for t in d.get("topics") or []:
            counts[t] = counts.get(t, 0) + 1
    return {"topics": [{"topic": t, "count": n} for t, n in sorted(counts.items(), key=lambda x: (-x[1], x[0]))]}


@_json
def analysis_doc_session_summary(db: DB, request: Request) -> Any:
    """Session-local counts; never consults the library's aggregate usage."""
    from brindle.pro import analysis_brief, analysis_docs as docs

    session = request.query_params.get("session")
    if not session:
        raise ServiceError("invalid", "session is required", 400)
    drafts = docs.drafts(db, session)
    writing = {doc_id for (_, doc_id), item in drafts.items() if item["state"] == "open"}
    cited = {doc_id for kind, doc_id, _ in knowledge.receipt(db, session)
             if kind == analysis_brief.SESSION_DOC_ITEM}
    updated = {doc_id for kind, doc_id, _ in knowledge.receipt(db, session) if kind == docs.UPDATED_ITEM}
    return {"writing": len(writing), "updated": len(updated), "using": len(cited),
            "total": len(writing | updated | cited)}


@_json
def analysis_doc_map(db: DB, request: Request) -> Any:
    """Build a whole-scope graph from the library list, or proxy a path map.

    Use the existing scoped list contract for pathless maps: it also includes
    unlinked docs and supplies provenance for either view. Nothing is cached.
    """
    q = request.query_params
    try:
        paths = json.loads(q.get("paths", "[]"))
    except (ValueError, TypeError) as e:
        raise ServiceError("bad_request", "paths must be a JSON array", 400) from e
    if (not isinstance(paths, list)
            or any(not isinstance(p, str) or not p.strip() for p in paths)
            or q.get("depth", "1") != "1"
            or q.get("scope_kind") not in ("user", "group", "org") or not q.get("scope_id")):
        raise ServiceError("bad_request", "choose a scope and optional code paths at depth 1", 400)
    scope = {"kind": q["scope_kind"], "id": q["scope_id"]}
    query = {"scope_kind": scope["kind"], "scope_id": scope["id"]}
    if scope["kind"] == "user":         # the person's own: those kept on this Mac too
        listed = {"docs": _with_kept(request, {}, lambda: docs_api("GET", "/analysis-docs", repo=_repo(request),
                                                                   query={**query, **EVERY_DOC}).get("docs") or [])}
    else:
        listed = docs_api("GET", "/analysis-docs", repo=_repo(request), query=query)
    docs = {d["doc_id"]: {**d, "scope": d.get("scope") or scope}
            for d in listed.get("docs") or [] if isinstance(d, dict) and isinstance(d.get("doc_id"), str)
            and d.get("archived_at") is None}
    # Local documents belong to the repo on this device, never a shared scope.
    local = kb.map_documents(db, _need_repo(request), paths) if scope["kind"] == "user" else []

    def doc_paths(doc: dict) -> list[str]:
        declared = doc.get("paths") or []
        mentioned = (doc.get("mentions") or {}).get("files") or []
        return list(dict.fromkeys(posixpath.normpath(p.strip()) for p in [*declared, *mentioned]
                                  if isinstance(p, str) and p.strip()))

    if paths:
        got = docs_api("GET", "/analysis-docs/map", repo=_repo(request),
                       query={**query, "paths": ",".join(paths), "depth": "1"})
        nodes = []
        for node in got.get("nodes") or []:
            if node.get("type") == "doc":
                doc_id = node.get("doc_id", node["id"])
                doc = docs.get(doc_id, {})
                nodes.append({**node, **doc, "id": node["id"], "doc_id": doc_id,
                              "kind": "doc", "title": node.get("label") or doc.get("title"),
                              "paths": doc_paths(doc)})
            elif node.get("type") == "path":
                path = posixpath.normpath(node["label"].strip())
                nodes.append({**node, "kind": "path", "title": path, "path": path})
        # Topics are not displayed by MapGraph; omit their edges as well.
        ids = {n["id"] for n in nodes}
        edges = [{"source": e["from"], "target": e["to"], "kind": e["kind"]}
                 for e in got.get("edges") or [] if e.get("from") in ids and e.get("to") in ids]
        return {"nodes": [*nodes, *local], "edges": edges}
    nodes, edges = list(local), []
    seen_paths = set()
    for doc_id, doc in docs.items():
        files = doc_paths(doc)
        nodes.append({**doc, "id": doc_id, "kind": "doc", "paths": files})
        for path in files:
            path_id = f"path:{path}"
            if path not in seen_paths:
                nodes.append({"id": path_id, "kind": "path", "path": path})
                seen_paths.add(path)
            edges.append({"source": doc_id, "target": path_id, "kind": "mentions"})
        for relation in ("related", "supersedes"):
            for target in doc.get(relation) or []:
                if target in docs:
                    edges.append({"source": doc_id, "target": target, "kind": relation})
    return {"nodes": nodes, "edges": edges}


@_json
def analysis_doc_topics(db: DB, request: Request) -> Any:
    """``{"topics": [{topic, count}, ...]}`` in one scope, or over every doc
    of :func:`_all_docs` without one."""
    scope = request.query_params.get("scope")
    if scope:
        return _kept_listing(request, (scope, "topics"), lambda: _topic_counts(_own_docs(request, EVERY_DOC)) if scope == "user"
                             else docs_api("GET", "/analysis-docs/topics", repo=_repo(request), scope=scope))
    def read() -> Callable[[set[str]], dict]:
        docs = _all_docs(request, EVERY_DOC)
        return lambda left: _topic_counts(docs(left))

    return _kept_listing(request, ("", "topics"), read)


@_json
def analysis_doc_scopes(db: DB, request: Request) -> Any:
    return {"scopes": docs_scopes(_repo(request))}


@_json
def library_folders(db: DB, request: Request) -> Any:
    """``{"scopes": [{scope: {kind, id, name}, folders: [...]}]}``: the folders
    the person can see in each scope they read (see pro/library_folders), each
    with the ``repo`` it was made for (None when this machine doesn't know)."""
    from brindle.pro import library_folders as folders

    repo = _repo(request)
    return {"scopes": folders.with_repos(db, folders.list_all(
        docs_scopes(repo), api=lambda m, p, b=None: docs_api(m, p, b, repo=repo), refusals=(ServiceError,)))}


@_json
def analysis_doc_switches(db: DB, request: Request) -> Any:
    """The person's own switches, and which their org has locked (see routes_actions.doc_switches)."""
    return doc_switches(_repo(request))


@_json
def doc_format(db: DB, request: Request) -> Any:
    """Settings › Doc format (brindle.doc_templates): what ``level`` (org, the
    default, team:<id>, or a level of the org's structure) sets and its
    version, the format in force there, where it is kept, the reference this
    machine's next new doc gets, and how many docs each template wrote."""
    from brindle import doc_templates

    level = request.query_params.get("level") or doc_templates.ORG
    return doc_templates.view(db, level)


@_json
def analysis_doc_policy(db: DB, request: Request) -> Any:
    """The org's doc policy, including ``export_destinations`` (a subset of download, google_docs, sharepoint)."""
    return docs_org_api("GET", "policy", repo=_repo(request))


@_json
def org_settings(db: DB, request: Request) -> Any:
    from brindle.daemon.org_settings import read, read_disk

    if request.query_params.get("disk") == "1":
        return read_disk(_repo(request))
    return read(_repo(request))


@_json
def analysis_doc_export_config(db: DB, request: Request) -> Any:
    """``{google_client_id, microsoft_client_id}`` for the app's in-app sign-in (either may be null)."""
    return docs_api("GET", "/analysis-docs/export-config", repo=_repo(request))


@_json
def analysis_doc_destination(db: DB, request: Request) -> Any:
    """The team's export destination: ``{kind, target_name, connected_at}``, kind null when none."""
    return docs_org_api("GET", "destination", repo=_repo(request))


@_json
def analysis_doc_results(db: DB, request: Request) -> Any:
    """How tasks with a doc brief went against similar ones without, from
    this machine's records (analysis_brief.results); nothing is sent."""
    from brindle.pro import analysis_brief

    days = int(request.query_params.get("days") or analysis_brief.RESULTS_DAYS)
    return analysis_brief.results(db, _repo(request), days)


@_json
def analysis_doc(db: DB, request: Request) -> Any:
    """One doc: its files, what the server read from it and how often briefs used it,
    and ``tasks`` when it is a plan on this machine (plans.doc_tasks: its split, in board state),
    not one that changed hands (plan_ownership.card_tasks). The reader uses the last known folder
    for kept docs."""
    from urllib.parse import quote

    from brindle import plan_ownership
    from brindle.pro import local_library

    doc_id = request.path_params["id"]
    repo = _repo(request)
    kept = local_library.get(doc_id)
    task_doc_id = doc_id
    if kept is None:
        got = docs_api("GET", f"/analysis-docs/{quote(doc_id, safe='')}", repo=repo)
        # Request panels read a single document without first loading the Library list.
        if isinstance(got, dict):
            design = got.get("design") or {}
            linked = _with_plan_repos(db, [{"doc_id": doc_id, "latest_version": design.get("latest_version")}], repo,
                                      versions=design.get("versions"))
            if linked and "local_versions" in linked[0]:
                got = dict(got, local_versions=linked[0]["local_versions"])
    else:
        scope = own_scope(repo)
        got = local_library.view(kept, scope)
        if server_id := kept.get("server_id"):
            task_doc_id = server_id
            if account := local_library.account_key():
                remote_path = f"/analysis-docs/{quote(server_id, safe='')}"
                request.app.state.kept_folders.queue(
                    account, doc_id, server_id, repo, got.get("design", {}).get("folder"),
                    lambda: docs_api("GET", remote_path, repo=repo),
                )
    progress = plan_ownership.card_progress(db, task_doc_id)
    return dict(got, **progress) if isinstance(got, dict) and progress is not None else got


# One threshold for "close to the limit", every provider alike: provider_health's.
USAGE_NEAR_PERCENT = provider_health.CLOSING_PERCENT
USAGE_NEAR_RESET_SECONDS = 3600


@_json
def get_usage(db: DB, request: Request) -> Any:
    """Each provider's quota windows, and ``near``: the providers that are
    limited, at USAGE_NEAR_PERCENT of their fullest window or about to reset it within the
    hour, worst first. Providers brindle knows nothing current about come back
    with ``known: false``."""
    if request.query_params.get("scope_only") == "1":
        codex_scope = quota.codex_usage_scope()
        return {"providers": [], "near": [], "claude_usage_scope": quota.claude_usage_scope(),
                "codex_usage_scope": codex_scope.identity if codex_scope else None}

    # The Codex account RPC can wait on the provider. Only an explicit
    # Codex-only request may invoke it.
    codex_account = request.query_params.get("codex_account_scope")
    fresh = codex_account is None and request.query_params.get("fresh") == "1"
    if fresh:
        expected = request.query_params.get("claude_scope")
        if expected is None:
            quota.refresh_claude_usage()
        else:
            quota.refresh_claude_usage(expected_identity=expected)
    claude_scope = quota.claude_usage_scope() if codex_account is None else None
    codex_scope = quota.codex_usage_scope() if fresh or codex_account is not None else None
    now = time.time()
    providers, near = [], []
    names = ("codex",) if codex_account is not None else quota.PROVIDERS
    for name in names:
        if codex_account is not None:
            q = quota.codex_account_usage(codex_scope, now) if codex_scope and codex_scope.identity == codex_account else None
        elif name == "claude" and claude_scope:
            q = quota.get(name, identity_key=claude_scope)
        elif name == "codex" and fresh:
            q = quota.scoped_codex_usage(codex_scope, now) if codex_scope else None
        else:
            q = quota.get(name)
        if name == "codex" and codex_scope:
            active_scope = quota.codex_usage_scope()
            if active_scope != codex_scope:
                codex_scope, q = active_scope, None
        if q is None:
            providers.append({"provider": name, "known": False, "limited": False, "windows": [],
                              "limited_until": None, "updated_at": None})
            continue
        limited = bool(q.limited_until and q.limited_until > now)
        providers.append({
            "provider": name, "known": True, "limited": limited, "limited_until": q.limited_until,
            "updated_at": q.updated_at,
            "windows": [{"used": w.used, "resets_at": w.resets_at, "minutes": w.minutes,
                         "name": w.name or quota.window_name(w.minutes), "short": w.name or quota.window_short(w.minutes)}
                        for w in q.windows]})
        top = quota.fullest(q)
        # Any plan window about to reset counts, not just the fullest one.
        soon = min((w for w in q.windows if w.name is None and w.resets_at
                    and w.resets_at - now <= USAGE_NEAR_RESET_SECONDS),
                   key=lambda w: w.resets_at, default=None)
        if limited:
            near.append({"provider": name, "reason": "limited", "used": top.used if top else None,
                         "resets_at": q.limited_until})
        elif top and top.used >= USAGE_NEAR_PERCENT:
            near.append({"provider": name, "reason": "high", "used": top.used, "resets_at": top.resets_at})
        elif soon:
            near.append({"provider": name, "reason": "resets_soon", "used": soon.used,
                         "resets_at": soon.resets_at})
    near.sort(key=lambda n: (n["reason"] != "limited", -(n["used"] or 0)))
    return {"providers": providers, "near": near, "claude_usage_scope": claude_scope,
            "codex_usage_scope": codex_scope.identity if codex_scope else None}


class LocalReadLane:
    """The threads the app's local renders run on (the sidebar, session and
    inbox reads it fires together), at most ``capacity`` at once; the rest
    wait their turn. They are Python and SQLite work on one GIL (SQLite hands
    it back on every row): a live sample during an app read burst had 15
    handler threads each mostly waiting for it, every reply late together.
    Reads that wait on the network stay on Starlette's own pool, so a slow
    server never holds these up.

    A slot that comes free goes to the waiting read of the highest kind: a
    ONE (one row the person is looking at: the session on screen, a goal, an
    agent, the repo list), then a RENDER, then a LIST (the session list of
    each repo, which the app asks for all at once, a few dozen in a burst of
    windows); in arrival order within a kind. So the session on screen waits
    for one read to finish, never for a queue of others. Whole renders (the
    snapshot and the inbox that shares its rendering: every session of every
    repo, seconds each on a busy machine) may hold at most ``capacity -
    QUICK_SLOTS`` slots, so the other reads always find one free instead of
    waiting behind a burst of renders; renders and lists together hold at
    most ``capacity - 1``, so a ONE never waits for either. No read waits for a slot past its
    request's deadline, or once its client has gone: it is answered busy at
    once instead.

    A LIST asked for again while the same one (path and query) still waits
    for a slot shares its answer: that read begins after both were asked,
    so its rows are as new for each. Every app window asks for every repo's
    list on each event, so a burst of windows reads each list once, not once
    per window. A list already being read is never shared: one asked after
    it began reads again."""

    QUICK_SLOTS = 2
    ONE, RENDER, LIST = range(3)

    def __init__(self, capacity: int = READERS):     # one read-only connection per slot (DB.reader)
        self.workers = _Slots(capacity)
        self.renders = anyio.CapacityLimiter(max(1, capacity - self.QUICK_SLOTS))
        self.bulk = anyio.CapacityLimiter(max(1, capacity - 1))     # renders and lists together
        # The slot taken is the bound: the thread itself needs no second
        # token, and must not take one of Starlette's.
        self.threads = anyio.CapacityLimiter(math.inf)
        self._waiting_lists: dict[tuple[str, str], _SharedRead] = {}
        self._turned = [0, 0, 0]    # reads of each kind answered busy so far

    def _gates(self, kind: int) -> tuple[anyio.CapacityLimiter, ...]:
        """What a read of ``kind`` takes before its slot."""
        return {self.ONE: (), self.RENDER: (self.renders, self.bulk), self.LIST: (self.bulk,)}[kind]

    def _turn_away(self, kind: int) -> JSONResponse:
        self._turned[kind] += 1
        return _busy(LANES[kind])

    def turned_away(self) -> tuple[int, ...]:
        """How many reads of each kind were answered busy: a mark for ``freed_since``."""
        return tuple(self._turned)

    def freed_since(self, seen: tuple[int, ...]) -> tuple[int, ...] | None:
        """A new mark once a kind of read answered busy since ``seen`` would
        be taken at once again (room for it, nothing waiting ahead of it),
        whatever the other kinds still hold: the time to tell the app to read
        again (the events feed sends a resnapshot), so what it couldn't read
        comes back with no timer of its own. A kind still full keeps its old
        mark, to be told once it frees in turn."""
        freed = tuple(
            turned if turned != was and self._admits(kind) else was
            for kind, (turned, was) in enumerate(zip(self._turned, seen)))
        return None if freed == tuple(seen) else freed

    def _admits(self, kind: int) -> bool:
        return all(not stats.tasks_waiting and stats.borrowed_tokens < stats.total_tokens
                   for stats in (*(g.statistics() for g in self._gates(kind)), self.workers.statistics()))

    async def run(self, handler: Callable[[Request], JSONResponse], request: Request, *,
                  kind: int) -> Response:
        dl = spawn.current()
        key: tuple[str, str] = ("", "")
        shared: _SharedRead | None = None
        if kind == self.LIST:
            key = (request.url.path, request.url.query)
            joined = self._waiting_lists.get(key)
            if joined is not None:
                with _until_due(dl):
                    await joined.done.wait()
                if not joined.done.is_set() or (dl is not None and dl.stopped):
                    return self._turn_away(kind)
                if joined.response is not None:
                    return joined.response.copy()
                return await self.run(handler, request, kind=kind)     # given up before it began
            shared = self._waiting_lists[key] = _SharedRead()
        held: list[anyio.CapacityLimiter] = []
        worker = False
        try:
            with _until_due(dl):
                for limiter in self._gates(kind):
                    await limiter.acquire()
                    held.append(limiter)
                await self.workers.take(kind)
                worker = True
            if shared is not None and self._waiting_lists.get(key) is shared:
                del self._waiting_lists[key]    # begun: a list asked from now on reads again
            if not worker or (dl is not None and dl.stopped):
                return self._turn_away(kind)
            response = await anyio.to_thread.run_sync(handler, request, limiter=self.threads)
            if shared is not None:
                shared.response = _Answer(response)
            return response
        finally:
            if shared is not None:
                if self._waiting_lists.get(key) is shared:
                    del self._waiting_lists[key]
                shared.done.set()
            if worker:
                self.workers.give()
            for limiter in reversed(held):
                limiter.release()


@contextlib.contextmanager
def _until_due(dl: spawn.Deadline | None) -> Iterator[None]:
    """Stop waiting inside once the request's deadline passes or it is
    stopped (its client went away): the stop comes from another task or
    thread, so it cancels the wait rather than leaving it to be noticed."""
    with anyio.move_on_after(math.inf if dl is None else max(0.0, dl.left())) as scope:
        if dl is None:
            yield
            return
        loop, here = asyncio.get_running_loop(), threading.get_ident()

        def wake() -> None:
            if threading.get_ident() == here:
                scope.cancel()      # stopped from this loop (the client went away)
            else:
                loop.call_soon_threadsafe(scope.cancel)

        forget = dl.on_stop(wake)
        try:
            yield
        finally:
            forget()


# The kinds of read by name, as a busy answer and the events feed's reads_free name them.
LANES = ("one", "render", "list")


def _busy(lane: str) -> JSONResponse:
    """Busy, naming the ``lane`` (a kind of read) whose freeing the app waits for."""
    err = ServiceError("busy", "The daemon is busy reading; try again", 503, lane=lane)
    return JSONResponse(err.to_json(), status_code=err.http_status)


@dataclasses.dataclass
class _Answer:
    """A read's response, sent again to the reads that shared it."""
    first: Response

    def copy(self) -> Response:
        return Response(self.first.body, status_code=self.first.status_code,
                        headers=dict(self.first.headers))


class _SharedRead:
    def __init__(self) -> None:
        self.done = anyio.Event()
        self.response: _Answer | None = None


class _Slots:
    """``total_tokens`` slots, given to waiters lowest ``rank`` first, then in
    arrival order. Used from the event loop only (no lock)."""

    def __init__(self, total: int) -> None:
        self.total_tokens = total
        self.borrowed_tokens = 0
        self._waiting: list[list] = []      # heap of [rank, seq, event, granted]
        self._seq = itertools.count()

    def statistics(self) -> anyio.CapacityLimiterStatistics:
        """As an anyio.CapacityLimiter's (borrowers not tracked)."""
        return anyio.CapacityLimiterStatistics(self.borrowed_tokens, self.total_tokens, (),
                                               sum(1 for w in self._waiting if w[2] is not None))

    async def take(self, rank: int) -> None:
        if self.borrowed_tokens < self.total_tokens and not self.statistics().tasks_waiting:
            await anyio.lowlevel.checkpoint_if_cancelled()
            self.borrowed_tokens += 1
            return
        entry = [rank, next(self._seq), anyio.Event(), False]
        heapq.heappush(self._waiting, entry)
        try:
            await entry[2].wait()
        except BaseException:
            if entry[3]:
                self.give()         # handed the slot as it was cancelled: pass it on
            else:
                entry[2] = None     # skipped when its turn comes
            raise

    def give(self) -> None:
        while self._waiting:
            entry = heapq.heappop(self._waiting)
            if entry[2] is not None:
                entry[3] = True
                entry[2].set()      # the slot passes to it as it is
                return
        self.borrowed_tokens -= 1


def _local_read(handler: Callable[[Request], JSONResponse], *,
                kind: int = LocalReadLane.ONE) -> Callable[[Request], Awaitable[Response]]:
    """A local read on the lane, of ``kind`` (LocalReadLane.ONE, RENDER or LIST)."""
    @wraps(handler)
    async def endpoint(request: Request) -> Response:
        lane: LocalReadLane = request.app.state.local_read_lane
        return await lane.run(handler, request, kind=kind)
    return endpoint


ROUTES = [
    Route("/v1/repos", _local_read(repos)),
    Route("/v1/sessions", _local_read(list_sessions, kind=LocalReadLane.LIST)),
    Route("/v1/snapshot", _local_read(snapshot, kind=LocalReadLane.RENDER)),
    Route("/v1/goal", _local_read(goal)),
    Route("/v1/inbox", _local_read(inbox_, kind=LocalReadLane.RENDER)),    # shares the snapshot's rendering
    Route("/v1/agents/doctor", get_agents_doctor),
    Route("/v1/agents/{id}", _local_read(agent)),
    Route("/v1/agents/{id}/transcript", agent_transcript),
    Route("/v1/agents/{id}/events", agent_events),
    Route("/v1/workspaces/{id:path}/diff", diff),
    # PUT on the same path is the edit (routes_actions); agent callers are refused by the guard.
    Route("/v1/workspaces/{id:path}/file", workspace_file),
    Route("/v1/sessions/{root:path}/pr/readiness", session_readiness),
    Route("/v1/sessions/{root:path}/pr/draft", session_pr_draft),
    Route("/v1/sessions/{root:path}/diff", session_diff),
    # PUT and DELETE on the same path edit (routes_actions).
    Route("/v1/sessions/{root:path}/file", session_file),
    Route("/v1/sessions/{root:path}/tree", session_tree),
    Route("/v1/sessions/{root:path}/view", _local_read(session_view)),
    Route("/v1/decisions", _local_read(decisions)),
    Route("/v1/kb/sources", kb_sources),
    Route("/v1/kb/search", kb_search),
    Route("/v1/kb/docs/{id}", kb_doc),
    Route("/v1/analysis-docs", analysis_docs),
    Route("/v1/analysis-docs/session-summary", analysis_doc_session_summary),
    # Before /analysis-docs/{id}.
    Route("/v1/analysis-docs/topics", analysis_doc_topics),
    Route("/v1/analysis-docs/map", analysis_doc_map),
    Route("/v1/analysis-docs/scopes", analysis_doc_scopes),
    Route("/v1/analysis-docs/results", analysis_doc_results),
    Route("/v1/analysis-docs/policy", analysis_doc_policy),
    Route("/v1/analysis-docs/switches", analysis_doc_switches),
    Route("/v1/org-settings", org_settings),
    Route("/v1/analysis-docs/export-config", analysis_doc_export_config),
    Route("/v1/analysis-docs/destination", analysis_doc_destination),
    Route("/v1/analysis-docs/{id}", analysis_doc),
    Route("/v1/library/folders", library_folders),
    Route("/v1/profiles", list_profiles),
    Route("/v1/profiles/{name}", get_profile),
    Route("/v1/profiles/{name}/definition", get_definition),
    Route("/v1/definitions/audit/{seq:int}", get_definition_audit),
    Route("/v1/rules", list_rules),
    Route("/v1/config", get_config),
    Route("/v1/doc-format", doc_format),
    Route("/v1/user-settings", get_user_settings),
    Route("/v1/permissions", get_permissions),
    Route("/v1/permissions/asks", get_permission_asks),
    Route("/v1/permissions/asks/plan", get_permission_plan),
    Route("/v1/permissions/report", get_permission_report),
    Route("/v1/routing", get_routing),
    Route("/v1/debug", get_debug),
    Route("/v1/doctor", get_doctor),
    Route("/v1/storage", get_storage),
    # Before the action routes' DELETE /v1/providers/{provider}.
    Route("/v1/providers/installed", providers_installed),
    Route("/v1/providers/usable", providers_usable),
    Route("/v1/providers/native-leads", providers_native_leads),
    Route("/v1/providers/{provider}/preflight", provider_preflight),
    Route("/v1/providers/{provider}/connection", provider_connection),
    Route("/v1/cloud/options", cloud_options),
    Route("/v1/account", account),
    Route("/v1/github/connection", github_connection),
    Route("/v1/cost", get_cost),
    Route("/v1/usage", get_usage),
]
