"""The daemon's action routes: what the app can do, each a thin call into the
service layer or the engine function the CLI or MCP tool already uses.

Every route takes a JSON body (or none) and answers JSON. A service
``Conflict`` (a choice the person has to make first) answers 409 with the
choices, and a launch its provider's CLI would stop on answers 409 with
``preflight`` items (brindle.preflight); any other refusal is a
``ServiceError`` with its own status. A long action (a merge, a PR, a
rewind, milestone checks, a sign-in, an engine upgrade) answers 202
with a job id at once and runs on its own: ``job.done`` or ``job.failed``
(carrying that id) arrives on the bus when it ends, ``job.progress`` while
it runs. Milestone checks run in the engine's existing detached helper, so
they finish even if the daemon exits first."""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import functools
import hashlib
import inspect
import io
import json
import logging
import os
import re
import secrets
import stat
import subprocess
import threading
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from brindle import (active_ping, agents, autopilot, bus, gates, git, identity_lock, knowledge, pidctl, pipeline, preflight,
                     safe_dir, scratch, spawn, tmux, wake_event, workspaces)
from brindle import session_switch, session_sync, sweep_timing
from brindle import sessions as sessions_mod
from brindle.daemon import session_review as review
from brindle.daemon import terminal
from brindle.db import DB, NATIVE_STOP_EVENT, Agent, Workspace
from brindle.service import inbox
from brindle.service import sessions as svc
from brindle.service.dto import (DefinitionDTO, DefinitionMarkdownDTO, DefinitionPreviewDTO, DefinitionRemovedDTO,
                              DefinitionResultDTO, DefinitionSuggestionDTO, DefinitionSuggestionsDTO, SessionDTO)
from brindle.daemon.library_listings import docs_api as docs_api, docs_scopes as docs_scopes, forget_docs_scopes as forget_docs_scopes
from brindle.service.errors import ServiceError, from_exception, network_error

log = logging.getLogger(__name__)

Body = dict[str, Any]
Action = Callable[[DB, dict[str, str], Body], Any]
AsyncAction = Callable[[dict[str, str], Body], Awaitable[Any]]
Dispatch = Callable[[Action, dict[str, str], Body], Awaitable[Any]]


@dataclass(frozen=True)
class Job:
    id: str
    kind: str

    def to_json(self) -> dict[str, Any]:
        return {"job": self.id, "kind": self.kind}


def _spawn(target: Callable[[], None]) -> None:
    threading.Thread(target=target, daemon=True).start()


def start_job(kind: str, work: Callable[[DB, Job], Any], job: Job | None = None,
              then: Callable[[], None] | None = None, **fields) -> Job:
    """Run ``work`` on its own thread (with its own DB connection) and
    publish how it ended. ``then``: follow-up work once ``job.done`` is out, which
    nobody waits for. ``fields``: the event's ids (workspace_id, root_id ...)."""
    job = job or Job(secrets.token_hex(8), kind)

    def run() -> None:
        db = DB()
        try:
            result = work(db, job)
        except Exception as e:  # noqa: BLE001 - every failure is the job's result
            err = from_exception(e)
            if err.code == "internal":
                log.exception("daemon job %s (%s) failed", job.id, kind)
            bus.publish(db, "job.failed", job=job.id, job_kind=kind, error=err.to_json()["error"],
                        **fields)
        else:
            bus.publish(db, "job.done", job=job.id, job_kind=kind, result=result, **fields)
            if then is not None:
                try:
                    then()
                except Exception:  # noqa: BLE001 - the job itself is done
                    log.exception("after daemon job %s (%s)", job.id, kind)
        finally:
            db.conn.close()

    _spawn(sweep_timing.timed(f"job {kind}")(run))
    return job


def _run_helper(argv: list[str]) -> dict[str, int]:
    """Run a brindle helper in its own session (so it outlives the daemon)
    and wait for it."""
    return {"exit": spawn.detach(argv).wait()}


class _Progress(io.TextIOBase):
    """A text stream whose lines go out as ``job.progress`` events."""

    def __init__(self, db: DB, job: Job) -> None:
        self.db, self.job = db, job

    def write(self, s: str) -> int:
        for line in s.splitlines():
            if line.strip():
                bus.publish(self.db, "job.progress", job=self.job.id, text=line)
        return len(s)


# -- plumbing --------------------------------------------------------------------


def _call(fn: Action, params: dict[str, str], body: Body) -> Any:
    name = getattr(getattr(fn, "func", fn), "__name__", "unnamed")      # a partial has no name of its own
    return sweep_timing.run(f"action {name}", _call_with_db, fn, params, body)


def _call_with_db(fn: Action, params: dict[str, str], body: Body) -> Any:
    from brindle.pro import credentials

    db = DB()
    try:
        with credentials.reading():
            return fn(db, params, body)
    finally:
        db.conn.close()


def _endpoint(fn: Action | AsyncAction, body_limit: Callable[[], int] | None = None, *,
              dispatch: Dispatch | None = None):
    """``body_limit``: the most bytes this route reads; a bigger request is refused (413) as it streams in,
    before any of it is buffered whole or parsed."""
    async_action = inspect.iscoroutinefunction(fn)

    async def endpoint(request: Request) -> JSONResponse:
        if fn is attach_agent or body_limit is not None:
            if fn is attach_agent:
                from brindle.attachments import request_limit as limit
            else:
                limit = body_limit

            raw = bytearray()
            async for chunk in request.stream():
                if len(raw) + len(chunk) > limit():
                    return _error(ServiceError("too_large", "the request exceeds the size limit", 413))
                raw.extend(chunk)
        else:
            raw = await request.body()
        try:
            body = json.loads(raw) if raw.strip() else {}
        except ValueError:
            body = None
        if not isinstance(body, dict):
            return _error(ServiceError("invalid", "the body must be a JSON object"))
        try:
            # The query (?path= on a file route) is the params' too; the path's own win.
            params = {**request.query_params, **request.path_params}
            if async_action:
                got = await fn(params, body)
            elif dispatch is not None:
                got = await dispatch(fn, params, body)
            else:
                got = await asyncio.to_thread(_call, fn, params, body)
        except agents.PreflightBlocked as e:      # a launch on the way: as if asked first
            return JSONResponse(preflight.Blocked(e.items).to_json(), 409)
        except Exception as e:  # noqa: BLE001 - mapped to a status below
            err = from_exception(e)
            if err.code == "internal":
                log.exception("daemon action %s failed", request.url.path)
            return _error(err)
        if isinstance(got, (svc.Conflict, preflight.Blocked)):
            return JSONResponse(got.to_json(), 409)
        if isinstance(got, Job):
            return JSONResponse(got.to_json(), 202)
        if isinstance(got, JSONResponse):
            return got
        return JSONResponse(got)

    endpoint.__name__ = fn.__name__
    return endpoint


def _error(err: ServiceError) -> JSONResponse:
    return JSONResponse(err.to_json(), err.http_status)


def _get(body: Body, key: str, kind: type | tuple[type, ...] = str, default: Any = None,
         required: bool = False) -> Any:
    value = body.get(key, default)
    if value is None:
        if required:
            raise ServiceError("invalid", f"{key} is required")
        return None
    if not isinstance(value, kind) or (kind is int and isinstance(value, bool)):
        raise ServiceError("invalid", f"{key} has the wrong type")
    return value


def _agent(db: DB, agent_id: str) -> Agent:
    a = db.get_agent(agent_id)
    if a is None:
        raise ServiceError("not_found", f"no agent {agent_id}", 404)
    return a


def _workspace(db: DB, ws_id: str) -> Workspace:
    ws = db.get_workspace(ws_id)
    if ws is None:
        raise ServiceError("not_found", f"no workspace {ws_id}", 404)
    return ws


def _root(db: DB, root_id: str) -> tuple[Agent, Workspace]:
    root = _agent(db, root_id)
    return root, _workspace(db, root.workspace_id)


def _notes(notes: list[svc.Note]) -> list[dict[str, str]]:
    return [dataclasses.asdict(n) for n in notes]


# -- sessions --------------------------------------------------------------------


def _blocked(launches: list[tuple[Agent, Workspace]], keys_only: bool = False) -> preflight.Blocked | None:
    """What would stop any of these launches (agent, where) before its first
    turn, each item once, judged with the identity each runs as."""
    items: dict[str, preflight.Item] = {}
    for a, ws in launches:
        for item in agents.launch_blockers(a, ws, keys_only=keys_only):
            items.setdefault(item.id, item)
    return preflight.Blocked(list(items.values())) if items else None


def _chat(ws: Workspace, provider: str) -> Agent:
    return Agent("", ws.id, agents.SUPERVISOR, provider, None, "interactive", "starting", "", None, 0.0)


def session_blockers(db: DB, repo: str, provider: str | None, *, read_only: bool = False) -> preflight.Blocked | None:
    """What would stop a new supervisor chat in ``repo`` (on ``provider``, else
    the default one: svc.default_provider) before its first turn. With no
    provider given and none usable, what installing or signing in to each one
    the org allows and isn't turned off needs (a ServiceError when nothing
    would do). ``read_only`` (a GET): the checkout isn't registered, and the
    sign-in check sees only credentials (see agents.launch_blockers)."""
    from brindle import providers_install
    from brindle.pro import team_policy

    if read_only:
        top = git.toplevel(repo)
        ws = db.workspace_by_path(top) or Workspace("preflight", git.main_repo_root(repo), "main", "main",
                                                    "HEAD", None, top, None, "", 0.0)
    else:
        ws = workspaces.adopt_root(db, repo)
    provider = provider or svc.default_provider(ws.repo_root)
    if provider is not None:
        return _blocked([(_chat(ws, provider), ws)], keys_only=read_only)
    acc = team_policy.access(ws.repo_root)
    fixable = [p for p in team_policy.CLI_NAMES if acc.allows(p) and not providers_install.turned_off(p)]
    blocked = _blocked([(_chat(ws, p), ws) for p in fixable], keys_only=read_only)
    if blocked is not None:
        return blocked
    # Nothing to install or sign in to would do: what stops each CLI instead.
    items = []
    for p in team_policy.CLI_NAMES:
        name = svc.cli_name(p)
        if why := acc.refusal(p):
            items.append(preflight.Item("setup", f"{p}.policy", p, f"{name} isn't allowed by your organization's policy",
                                        why))
        elif off := preflight.turned_off(p):
            items.append(off)
    if not items:
        raise svc.no_usable_provider()
    return preflight.Blocked(items)


@dataclass
class SessionBlocked(preflight.Blocked):
    """A start held by its preflight, with the CLIs that would start instead."""
    usable: list[str] = dataclasses.field(default_factory=list)

    def to_json(self) -> dict[str, Any]:
        return {**super().to_json(), "usable": self.usable}


def start_session(db: DB, params: dict, body: Body) -> Any:
    """A 409 ``{"preflight": [...], "usable": [...]}`` instead of a chat
    opening on its CLI's sign-in or first-run screen (see brindle.preflight).
    The CLI is the one ``provider`` names, else the default one, by the one
    rule of svc.supervisor_provider: one the org's policy refuses or that is
    turned off is refused (403 / 409, with ``usable``), and with none usable
    nothing starts. Only opening a session that is running now launches
    nothing, so only that isn't checked. ``attachments``: files for the first
    message ({name, data_base64}), refused before anything is created."""
    from brindle import attachments
    from brindle.service.dto import ChatAttachmentDTO

    repo, choice, session_id = _get(body, "repo", required=True), _get(body, "choice"), _get(body, "session_id")
    name = sessions_mod.normalize_name(_get(body, "name"))
    branch, worktree = _get(body, "branch"), _get(body, "worktree")
    chat_private = _get(body, "chat_private", bool, False)
    given = _get(body, "attachments", list) or []
    if len(given) > attachments.MAX_START_FILES:
        raise ServiceError("too_large", f"a session can start with {attachments.MAX_START_FILES} files at most", 413)
    attached = [ChatAttachmentDTO.model_validate(a) for a in given]
    if sum(len(attachments.decode_clipboard(a.name, a.data_base64)) for a in attached) > attachments.MAX_START_BYTES:
        raise ServiceError("too_large", "the attached files are over the size limit together", 413)

    def mark_private(agent):
        # This runs before the pane exists, so no live-session scan can offer it first.
        from brindle.pro import session_log

        session_log.set_private(db, agent.id, True)

    fetched = None
    with svc.create_timing():
        with svc.create_step("checks_s"):
            repo_root = workspaces.adopt_root(db, repo).repo_root
            if choice == "n" and not branch and not worktree:
                # A new worktree starts from origin's tip as just fetched: fetched while
                # these checks run, not after them (svc.prefetch).
                fetched = svc.prefetch(repo_root)
            opening = (choice == "o" and not branch and not worktree
                       and any(s.root.id == session_id for s in sessions_mod.live(db, repo_root)))
            provider = _get(body, "provider")
            if not opening:
                if git.missing_user_identity(repo_root):
                    raise ServiceError("git_identity_missing", git.IDENTITY_MESSAGE, 409)
                provider = svc.supervisor_provider(repo_root, provider)
                # A lead on brindle's own loop has no CLI to install or sign in to: its
                # preflight is its resolved route's, with the pick's model and profile (svc.start).
                blocked = session_blockers(db, repo, provider) if provider != "native" else None
                if blocked:
                    usable = svc.usable_providers(repo_root) if provider else []
                    return SessionBlocked(blocked.items, [p for p in usable if p != provider])
        with active_ping.app_session_launch():
            got = svc.start(db, repo, provider=provider,
                            prompt=_get(body, "prompt"), watch=_get(body, "watch", bool, True),
                            autopilot=_get(body, "autopilot", bool), branch=branch,
                            worktree=worktree, choice=_get(body, "choice"),
                            session_id=_get(body, "session_id"), fetched=fetched, defer=True,
                            # New session's "In brindle" pick (native.leads): what the lead runs on.
                            model=_get(body, "model"), profile=_get(body, "profile"),
                            **({"attachments": [a.to_json() for a in attached]} if attached else {}),
                            **({"on_row": mark_private} if chat_private else {}))
    if isinstance(got, svc.Opened):
        return {"opened": SessionDTO.from_agent(got.root).to_json()}
    if isinstance(got, svc.Started):
        # The app's first_session step, recorded from this start: its repo's config decides.
        active_ping.note_session_started(got.workspace.repo_root)
        got.agent.name = name
        if name:
            db.update_agent(got.agent.id, name=name)
            # The launch thread may have titled the window already, from the fallback.
            sessions_mod.refresh_window_title(db, got.agent.id)
        return {**got.to_json(), "notes": _notes(got.notes)}
    return got


def _start_limit() -> int:
    from brindle import attachments

    return attachments.start_limit()


def start_demo(db: DB, params: dict, body: Body) -> Any:
    """``brindle demo`` from the app: the practice repo brindle.demo makes (two
    failing test files and a two-milestone goal, under ~/.brindle/demo/) and a
    supervisor session started there, as the CLI starts it, every agent on
    ``provider`` (else the CLI the person is signed in to: demo_provider).
    Nothing is created in the person's own repos. Refused in air-gap mode: the
    demo's agents are hosted ones. A launch its CLI would stop on answers 409
    ``preflight`` as POST /sessions does, with the practice repo it was asked
    for: that repo is kept (the items' actions name it) and the next start
    launches in it; DELETE /demo removes it."""
    from brindle import airgap
    from brindle import demo as demo_mod

    if airgap.enabled():
        raise ServiceError("airgap", f"The demo runs hosted agents, and air-gap mode is on on {pidctl.THIS_MACHINE}.", 403)
    # One start at a time: a second while one runs is refused, never a second repo and supervisor.
    if not _DEMO_LOCK.acquire(blocking=False):
        raise ServiceError("busy", "The demo is already starting.", 409)
    try:
        provider = _get(body, "provider") or demo_provider()
        root = demo_mod.held(db, provider) or demo_mod.create(provider=provider)
        blocked = session_blockers(db, str(root), provider)
        if blocked:
            return DemoBlocked(blocked.items, str(root))
        with active_ping.app_session_launch():
            got = svc.start(db, str(root), provider=provider)
    finally:
        _DEMO_LOCK.release()
    if not isinstance(got, svc.Started):     # a repo no session ran in has none to open or choose
        return got
    active_ping.note_session_started(got.workspace.repo_root)     # the app's first_session step, from this start
    return {**got.to_json(), "repo": got.workspace.repo_root, "notes": _notes(got.notes)}


def cancel_demo(db: DB, params: dict, body: Body) -> Any:
    """End running or held practice runs and remove their repos."""
    from brindle import demo as demo_mod

    with _DEMO_LOCK:
        roots = demo_mod.end(db)
    return {"removed": [str(r) for r in roots]}


def demo_provider() -> str | None:
    """The CLI the demo runs on: the person's last supervisor pick, else the
    first the demo has profiles for, that this Mac is signed in to and the org
    allows; else the first such a supervisor could start on (the one a start
    with none asked for would pick), so the workers and reviewer run on the
    supervisor's CLI even when no sign-in probe is cached (a fresh account,
    or one answered over providers.SIGNED_IN_TTL ago). None when none is (the
    supervisor profile's own: its preflight then asks for the sign-in)."""
    from brindle import demo as demo_mod
    from brindle import doctor
    from brindle.config import supervisor_pick
    from brindle.pro import team_policy

    acc = team_policy.access(None)
    signed = doctor.signed_in_providers()
    for p in (supervisor_pick(), *demo_mod.PROFILES):
        if p in demo_mod.PROFILES and p in signed and acc.allows(p):
            return p
    return next((p for p in svc.usable_providers(None) if p in demo_mod.PROFILES), None)


@dataclass
class DemoBlocked(preflight.Blocked):
    """A demo launch held by its preflight, with the practice repo kept for it."""
    repo: str = ""

    def to_json(self) -> dict[str, Any]:
        return {**super().to_json(), "repo": self.repo}


_DEMO_LOCK = threading.Lock()


def continue_session(db: DB, params: dict, body: Body) -> Any:
    root, ws = _root(db, params["root"])
    session_switch.check_ready_to_resume(db, root.id)
    blocked = _blocked([(a, db.get_workspace(a.workspace_id) or ws)
                        for a in agents.tree(db, params["root"]) if a.status != "done"])
    if blocked:
        return blocked
    got = svc.continue_(db, svc.continue_workspace(db, ws.path), params["root"])
    return got if isinstance(got, svc.Conflict) else {**got.to_json(), "notes": _notes(got.notes)}


def pause_session(db: DB, params: dict, body: Body) -> Any:
    root, _ = _root(db, params["root"])
    return {"paused": [a.id for a in agents.pause(db, root.id)]}


def close_session(db: DB, params: dict, body: Body) -> Any:
    root, _ = _root(db, params["root"])
    closed = svc.close_session(db, root.id)
    return {"closed": [a.id for a, _ in closed], "stopped": [a.id for a, was in closed if was]}


def rename_session(db: DB, params: dict, body: Body) -> Any:
    """``name``: the session's new name; empty clears it (listed by its goal again)."""
    root, _ = _root(db, params["root"])
    name = sessions_mod.rename(db, root.id, _get(body, "name"))
    return {"id": root.id, "name": name}


def _switch_root(db: DB, root_id: str) -> Agent:
    root, _ = _root(db, root_id)
    if root.parent_id is not None or root.mode != "interactive":
        raise ServiceError("invalid", "Only a session supervisor can switch providers")
    identity_lock.ensure(root)
    return root


def switch_provider_targets(db: DB, params: dict, body: Body) -> Any:
    """List manual switch targets and the number of workers in scope."""
    root = _switch_root(db, params["root"])
    targets = session_switch.targets(db, root.id, time.time())
    workers = [a.provider for a in agents.tree(db, root.id) if session_switch.worker_can_switch(a)]
    return {"targets": [dict(t, workers=len(workers) - workers.count(t["provider"])) for t in targets],
            "workers": len(workers)}


def _token_saving_session(db: DB, agent_id: str) -> tuple[Agent, Workspace]:
    root, ws = _root(db, autopilot.root_of(db, agent_id))
    if root.parent_id is not None or root.mode != "interactive" or root.dismissed_at is not None or root.status == "done":
        raise ServiceError("not_found", "Session not found", 404)
    return root, ws


def _token_saving_forecasts(ws: Workspace, root: Agent) -> tuple[list, set[str]]:
    """The session's forecasts, and the providers token saving moves work off now."""
    from brindle.policy import workspace_models
    from brindle.service.routing import subscription_forecast

    saving: set[str] = set()
    return subscription_forecast(ws.repo_root, model_fields=workspace_models(ws, parent_id=root.id),
                                 saving=saving), saving


def _token_saving_reply(db: DB, ws: Workspace, enabled: bool, read: tuple[list, set[str]]) -> Any:
    """``low``: a plan is at its limit and saving would apply, so the switch is offered."""
    from brindle import config
    from brindle.service.dto import SessionTokenSavingDTO

    forecasts, saving = read
    low = config.load_repo_config(ws.repo_root).make_it_last and bool(
        autopilot.saving_cycles(f for f in forecasts if f.provider in saving))
    return SessionTokenSavingDTO(enabled=enabled, low=low, manual=db.manual_token_saving()).to_json()


def _read_token_saving(db: DB, root: Agent, ws: Workspace, *, restored: bool = False) -> Any:
    from brindle import config, keystore

    enabled = db.session_token_saving(root.id)
    try:
        with keystore.no_prompts(), config.reading_repo_config():
            return _token_saving_reply(db, ws, enabled, _token_saving_forecasts(ws, root))
    except Exception as exc:  # an unavailable forecast must not hide manual saving
        log.warning("Token saving forecast unavailable (%s)", type(exc).__name__)
        # Keep a just-restored session switch visible without claiming a new low-quota reading.
        reply = {"enabled": enabled, "low": restored}
        with contextlib.suppress(OSError, ValueError):
            reply["manual"] = db.manual_token_saving()
        return reply


def session_token_saving(db: DB, params: dict, body: Body) -> Any:
    return _read_token_saving(db, *_token_saving_session(db, params["root"]))


def put_session_token_saving(db: DB, params: dict, body: Body) -> Any:
    """Change either global manual saving or this session's automatic saving."""
    root, ws = _token_saving_session(db, params["root"])
    if "manual" in body:
        if "enabled" in body:
            raise ServiceError("invalid", "Choose one saving setting at a time")
        # Guard checks the caller. The settings writer also refuses writes
        # from an agent process, so report that refusal instead of a false success.
        if os.environ.get("BRINDLE_AGENT_ID"):
            raise ServiceError("forbidden", "Agents cannot change personal settings", 403)
        db.set_manual_token_saving(_get(body, "manual", bool, required=True))
        return _read_token_saving(db, root, ws)
    if not _get(body, "enabled", bool, required=True):
        # Turning off records the windows forecast to run short, so those are needed first.
        read = _token_saving_forecasts(ws, root)
        enabled = autopilot.set_session_token_saving(db, root.id, False, read[0])
        return _token_saving_reply(db, ws, enabled, read)
    autopilot.set_session_token_saving(db, root.id, True)
    return _read_token_saving(db, root, ws, restored=True)


def switch_session_provider(db: DB, params: dict, body: Body) -> Any:
    """Move the session to body.provider and return root_id and workers_moved."""
    provider = _get(body, "provider", required=True).strip()
    if not provider:
        raise ServiceError("invalid", "provider is required")
    root = _switch_root(db, params["root"])
    per_token = body.get("per_token")
    if not isinstance(per_token, bool):
        raise ServiceError("invalid", "Review the provider billing before switching.")
    with active_ping.app_session_launch():
        return session_switch.switch(db, root.id, provider, time.time(), expected_per_token=per_token,
                                     billing_revision=body.get("billing_revision"),
                                     shown_excluded=body.get("excluded") is True)


def handover_session(db: DB, params: dict, body: Body) -> Any:
    root, ws = _root(db, params["root"])
    session_switch.check_may_move(db, root.id)
    dest = workspaces.checkout_for_target(db, ws.path, _get(body, "to", required=True))
    with active_ping.app_session_launch():
        h = sessions_mod.handover_to(db, root.id, dest, _get(body, "note"))
    svc.cull_detached(dest.repo_root)
    return {**SessionDTO.from_agent(h.agent).to_json(), **({"why": h.why} if h.why else {})}


def transfer_session(db: DB, params: dict, body: Body) -> Any:
    root, ws = _root(db, params["root"])
    identity_lock.ensure(root)
    target, branch = _get(body, "target_path", required=True), _get(body, "branch")
    if not scratch.is_scratch(ws.path):       # refused at once, not as a failed job
        raise ServiceError("invalid", "This isn't a scratch session; the work is already in a real repository.")

    job = Job(secrets.token_hex(8), "session.transfer")
    with _TRANSFER_LOCK:
        running = _TRANSFERRING.get(ws.id)
        if running:
            if running[1] != (target, branch):
                raise ServiceError("conflict", "this session is already being transferred elsewhere", 409)
            return running[0]                 # pressed again: the one already running
        _TRANSFERRING[ws.id] = (job, (target, branch))

    def work(db: DB, job: Job) -> Any:
        try:
            t = svc.transfer_to_repo(db, ws, target, branch)
        finally:
            with _TRANSFER_LOCK:
                _TRANSFERRING.pop(ws.id, None)
        return {"workspace_id": t.workspace.id, "branch": t.workspace.branch,
                "repo_root": t.workspace.repo_root, "commits": t.commits}

    try:
        return start_job("session.transfer", work, job=job, root_id=root.id, repo_root=ws.repo_root)
    except BaseException:
        with _TRANSFER_LOCK:
            _TRANSFERRING.pop(ws.id, None)
        raise


_TRANSFER_LOCK = threading.Lock()
_TRANSFERRING: dict[str, tuple[Job, tuple[str, str | None]]] = {}     # scratch workspace -> its transfer


def provider_switch(db: DB, params: dict, body: Body) -> Any:
    """The person's Switch / Not now on a provider-switch Inbox card (kind
    provider_switch or provider_switch_back): ``{"offer": id, "accept": bool}``.
    Accept runs brindle.provider_switch.switch for either kind and answers
    the session now driving; a second press answers the same session.
    ``always: true`` saves quota_switch="auto" before switching.

    One card stands for every session out of quota on one limit
    (``provider_switch.group_of``): the answer goes to all of them, the
    named offer first. Its own session is answered; another session whose
    switch fails shows its own failed card instead. ``{"offer": id,
    "workers": "continue" | "wait" | "stop"}`` answers the workers waiting
    on the same card instead (brindle.handover.answer, for each)."""
    from brindle import agents, config, handover, provider_switch as ps

    root, _ = _root(db, params["root"])
    offer = ps.get(db, _get(body, "offer", required=True))
    notice = offer is not None and offer.kind == "switch" and offer.state == "done" and offer.new_root_id == root.id
    if offer is None or (offer.root_id != root.id and not notice):
        raise ServiceError("not_found", "no such provider switch offer for this session", 404)
    now = time.time()
    if body.get("workers") is not None:
        choice = _get(body, "workers")
        if choice not in handover.CHOICES:
            raise ServiceError("invalid", f"workers must be one of: {', '.join(handover.CHOICES)}")
        return {"workers": [handover.answer(db, h.id, choice, now) for h in ps.workers_of(db, offer.id, now)]}
    group = ps.group_of(db, offer.id, now)
    if not _get(body, "accept", bool, required=True):
        for each in group:
            if notice:
                ps.dismiss_notice(db, each.id)
            else:
                ps.dismiss(db, each.id, now)
        return {"accepted": False}
    if (notice or offer.state == "open") and session_switch.pinned_provider(db, root.id):
        raise ServiceError("unavailable", "the session is pinned to its provider", 409)
    if _get(body, "always", bool, default=False):
        config.set_user("quota_switch", "auto")

    def carry_out(each: ps.Offer):
        if notice:   # a notice's Switch back now: its switch's back offer
            ps.maybe_offer_back(db, now, switch_id=each.id)
            row = db.conn.execute("SELECT id FROM provider_switches WHERE back_of=?", (each.id,)).fetchone()
            if row is None:
                raise ServiceError("unavailable", "the original provider is unavailable", 409)
            each = ps.get(db, row["id"])
        with active_ping.app_session_launch():
            return ps.switch(db, each.id, now)

    new = carry_out(group[0])
    for each in group[1:]:
        try:
            carry_out(each)
        except (agents.AgentError, ServiceError):
            continue    # that session's own card shows what went wrong
    return SessionDTO.from_agent(new).to_json()


def handover_choice(db: DB, params: dict, body: Body) -> Any:
    """The person's answer on a handover Inbox card (kind handover):
    ``{"choice": "wait" | "continue" | "stop"}``. A second answer finds the
    card taken and changes nothing (brindle.handover.answer). One card
    stands for every worker waiting on one provider limit
    (``provider_switch.workers_of``): the answer goes to each, this one first."""
    from brindle import handover, provider_switch

    now = time.time()
    choice = _get(body, "choice", required=True)
    # The card's members as shown, read before this answer closes its own.
    others = [h for h in provider_switch.workers_of(db, params["id"], now) if h.id != params["id"]]
    try:
        done = handover.answer(db, params["id"], choice, now)
    except KeyError:
        raise ServiceError("not_found", "no such handover", 404) from None
    except ValueError as e:
        raise ServiceError("invalid", str(e)) from None
    for h in others:
        handover.answer(db, h.id, choice, now)
    return {"done": done}


# -- inbox -----------------------------------------------------------------------


def inbox_read(db: DB, params: dict, body: Body) -> Any:
    """Mark team Inbox rows read by their ``item_key``s, for the signed-in
    person on every machine (the Library keeps read state per person)."""
    from brindle import inbox_team

    keys = _get(body, "item_keys", list, required=True)
    if not keys or len(keys) > inbox_team.MAX_KEYS or not all(isinstance(k, str) and k for k in keys):
        raise ServiceError("invalid", f"item_keys must be 1 to {inbox_team.MAX_KEYS} keys")
    expected_sub = _get(body, "expected_sub", required="expected_sub" in body)
    return {"read": inbox_team.mark_read(db, keys, expected_sub=expected_sub)}


def inbox_action(db: DB, params: dict, body: Body) -> Any:
    """``id`` identifies the item's agent, org notice or Media batch."""
    item, action = params["id"], params["action"]
    if action in ("media-approve", "media-edit", "media-skip"):
        return _media_inbox_action(item, action, body)
    if action == "provider-update":
        from brindle import provider_updates

        return provider_updates.approve(db, item)
    if action == "dismiss":
        if "item" in body:
            return inbox.dismiss_item(db, _get(body, "item", dict, required=True))
        return inbox.dismiss_doc_read(db, item)
    if action == "read":
        from brindle.pro import status

        read, complete = status.mark_inbox_read(item)
        if not complete:
            raise ServiceError("unavailable", "Couldn't mark this notice read", 503)
        return {"read": read}
    a = _agent(db, item)
    if action == "pr-not-now":
        # Dismissing is the person's own Inbox marker, not acting as the session's sign-in.
        ws = _workspace(db, a.workspace_id)
        marker = inbox.dismiss_marker(db, a.id, ws, _get(body, "request_id", str))
        if not marker:
            raise ServiceError("conflict", "no longer a PR waiting for attention", 409)
        db.conn.execute("INSERT OR IGNORE INTO inbox_dismissed (key) VALUES (?)", (marker,))
        bus.publish_agent(db, "session.pr_declined", a.id)
        return {"dismissed": a.id}
    if action in ("approve", "reject"):
        # The person decides as the worker's supervisor would.
        text = agents.approve_plan(db, a.parent_id, a.id, _get(body, "feedback", default=""),
                                   action == "approve")
        return {"message": text}
    if action in ("accept", "decline"):
        ap = db.get_autopilot(a.id)
        if ap is None or not autopilot.proposing(ap):
            raise ServiceError("conflict", f"{a.id} has no checks waiting on an answer", 409)
        checks = json.loads(ap.proposal).get("checks") or []
        # Keep the request answerable if writing the accepted checks fails.
        # A proposal published during the write belongs to a new decision.
        message = ("nothing was written" if action == "decline" else
                   autopilot.add_checks(_workspace(db, a.workspace_id).repo_root, checks,
                                        _get(body, "allow_commands", bool, False)))
        with db.tx() as c:
            cleared = c.execute("UPDATE autopilot SET proposal = NULL WHERE root_id = ? AND proposal = ?",
                                (a.id, ap.proposal)).rowcount

        # Other connected views need the same notification as update_autopilot.
        # A replacement's publisher already announces its new decision.
        if cleared:
            bus.publish_agent(db, "checks.changed", a.id)
        return {"message": message}
    if action == "answer":
        return inbox.answer_question(db, a.id, _get(body, "text", required=True), _get(body, "request_id"),
                                     typed=bool(_get(body, "typed", bool)))
    if action == "choose":
        # The question menu a's pane shows: one of the card's choices, or the person's own words.
        return inbox.choose_answer(db, a.id, _get(body, "token", required=True), _get(body, "choice"), _get(body, "text"))
    if action == "permission":
        # The person's answer to a's permission request (agent callers never get here).
        return inbox.answer_permission(db, a.id, _get(body, "request"), _get(body, "digest"),
                                       _get(body, "choice", required=True))
    if action == "review":
        return review_workspace(db, {"id": a.workspace_id}, body)
    if action == "merge":
        return merge_workspace(db, {"id": a.workspace_id}, body)
    raise ServiceError("invalid", f"unknown inbox action {action!r}")


def _media_inbox_action(batch_id: str, action: str, body: Body) -> dict:
    from contextlib import closing

    from brindle.media import batch
    from brindle.media.clock import SystemClock
    from brindle.media.store import MediaStore

    draft_id = _get(body, "draft_id", str, required=True)
    revision = _get(body, "revision", int, required=True)
    clock = SystemClock()
    try:
        with closing(MediaStore()) as store:
            if action == "media-edit":
                text = _get(body, "text", str, required=True)
                revision = batch.edit(store, draft_id, text, clock, revision=revision, batch_id=batch_id)
            elif action == "media-approve":
                batch.approve(store, draft_id, revision, clock, batch_id=batch_id,
                              privacy=_get(body, "privacy", str))
            else:
                batch.skip(store, draft_id, clock, revision=revision, batch_id=batch_id)
    except batch.DraftConflict as exc:
        raise ServiceError("conflict", str(exc), 409) from exc
    return {"revision": revision}


# -- agents ----------------------------------------------------------------------


def resend_native_request(db: DB, params: dict, body: Body) -> Any:
    """``POST /agents/{id}/resend {request}``: release that transcript event's wait."""
    from brindle import identity_lock
    from brindle.daemon.holds import RESENDS

    a = _agent(db, params["id"])
    identity_lock.ensure(a)
    if a.provider != "native":
        raise ServiceError("conflict", f"{a.id} isn't a native agent", 409)
    request_id = _get(body, "request", required=True)
    return {"delivered": RESENDS.deliver(a.id, request_id, request_id, "resend")}


def answer_native_permission(db: DB, params: dict, body: Body) -> Any:
    """``POST /agents/{id}/permission {request, answer, pattern?}``: the
    person's answer to native agent ``id``'s ``permission_request`` event
    (brindle.native.asks): allow_once, allow_pattern (``pattern``, an
    allowed_tools entry covering the call; the exact call when left out, kept
    for the agent's profile in this repo) or deny. Handed to the loop through
    the daemon's hold only. The first answer wins: one to a request already
    answered, or no longer held, is ignored (``ignored``), and changes nothing."""
    from brindle import identity_lock
    from brindle.daemon.holds import HOLDS
    from brindle.native import asks

    a = _agent(db, params["id"])
    identity_lock.ensure(a)
    request_id = _get(body, "request", required=True)
    answer = _get(body, "answer", required=True)
    if answer not in asks.ANSWERS:
        raise ServiceError("invalid", f"answer must be one of {', '.join(asks.ANSWERS)}")
    if a.provider != "native":
        raise ServiceError("conflict", f"{a.id} isn't a native agent: answer it in the Inbox", 409)
    hold = HOLDS.held(a.id, request_id)
    if hold is None or hold.answer is not None:
        outcome = "answered" if hold is not None else HOLDS.outcome(request_id)
        if outcome is None:
            raise ServiceError("not_found", f"{a.id} has no permission request {request_id}", 404)
        return {"ignored": True, "request": request_id, "outcome": outcome}
    if any(row["tool_use_id"] == request_id for row in db.permission_requests_of(a.id)):
        # The Inbox card's own hold (the fallback): answered there, by its digest.
        raise ServiceError("conflict", f"{a.id}'s request {request_id} is in the Inbox: answer it there", 409)
    rule, keep = None, None
    if answer == "allow_pattern":
        if not hold.keepable:
            raise ServiceError("conflict", f"{a.id}'s request {request_id} is asked by the shared permission "
                                           "policy, which a kept pattern can't change: allow it once", 409)
        rule = _native_rule(db, a, request_id, hold.digest, _get(body, "pattern"))
        keep = functools.partial(asks.add_allowed, _workspace(db, a.workspace_id).repo_root, a.profile, rule)
    # Claimed and settled in one step, and the grant kept only once the loop has
    # taken this answer and confirmed it (holds.Holds.ack, before it reads the grants
    # again): a stale, expired or already-answered hold, one that ends first, or an
    # answer lost on its way to the loop keeps nothing.
    if not HOLDS.deliver(a.id, request_id, hold.digest, answer, on_consume=keep):
        return {"ignored": True, "request": request_id, "outcome": HOLDS.outcome(request_id) or "answered"}
    bus.publish_agent(db, "permission.answered", a.id, request_id=request_id, choice=answer, via="app")
    return {"request": request_id, "answer": answer, "rule": rule, "delivered": True}


def _native_rule(db: DB, a: Agent, request_id: str, digest: str, pattern: str | None) -> str:
    """What allow_pattern keeps for the call held under ``digest``: with no
    ``pattern``, an exact grant of that call (permissions.exact_grant), which
    nothing reads wider (a compound command, a path with glob characters);
    else ``pattern``, an allowed_tools entry for the call's tool that covers
    it. The call it is checked against is the one held: the request's event
    counts only where its tool and arguments are what the hold's digest
    names, and an id that any other event reuses is refused."""
    import hmac

    from brindle.daemon.routes_read import native_events_path
    from brindle.native import events as native_events
    from brindle.native.permissions import Permissions, call_digest, exact_grant

    pattern = " ".join((pattern or "").split())
    if not pattern:
        return exact_grant(digest)
    path = native_events_path(db, a.id)
    found: list[dict] = []
    if path:
        follower = native_events.Follower(path, 0)
        while page := follower.events(native_events.PAGE):
            found += [e for e in page if e.get("type") == "permission_request" and e.get("id") == request_id]
    if not found:
        raise ServiceError("conflict", f"{a.id}'s request {request_id} isn't in its events", 409)
    calls = [(e.get("tool"), e.get("arguments")) for e in found]
    if any(not isinstance(tool, str) or not isinstance(args, dict)
           or not hmac.compare_digest(call_digest(tool, args), digest) for tool, args in calls):
        raise ServiceError("conflict", f"{a.id}'s request {request_id} isn't the call it holds, as its events "
                                       "show it: allow it once, or allow exactly this call", 409)
    tool, args = calls[0]
    rules = Permissions("default", [pattern]).rules
    if len(rules) != 1 or rules[0][0] != tool:
        raise ServiceError("invalid", f"pattern must be an allowed_tools entry for {tool}, such as {tool}(...)")
    if not Permissions("default", [pattern])._allowed_by_rule(tool, args):
        raise ServiceError("invalid", f"{pattern} doesn't cover the request it answers")
    return pattern


def message_agent(db: DB, params: dict, body: Body) -> Any:
    agent = _agent(db, params["id"])
    text = _get(body, "text", required=True)
    return {"status": svc.send(db, agent.id, text, typed=bool(_get(body, "typed", bool)))}


# -- chat-send owner: live CLI input; contract in brindle.chat ------------------
def chat_send(db: DB, params: dict, body: Body) -> Any:
    """Full text and byte attachments; idle sends, busy queues."""
    from brindle import chat

    return _chat_message(db, params, body, chat.send)


# -- chat-queue owner: explicit add/remove/send-now; list in AgentDTO snapshot --
def chat_enqueue(db: DB, params: dict, body: Body) -> Any:
    """Stub route: hold one user message without typing it into the CLI."""
    from brindle import chat

    return _chat_message(db, params, body, chat.enqueue)


def _chat_message(db: DB, params: dict, body: Body, take) -> Any:
    """``take`` the box's message, saying whether the person keyed all of it in."""
    from brindle.service.dto import ChatMessageDTO

    typed = bool(_get(body, "typed", bool))
    message = ChatMessageDTO.model_validate({k: v for k, v in body.items() if k != "typed"})
    return take(db, params["id"], message, typed=typed).to_json()


def chat_remove(db: DB, params: dict, body: Body) -> Any:
    from brindle import chat

    chat.remove(db, params["id"], params["message_id"])
    return {"removed": params["message_id"]}


def chat_send_now(db: DB, params: dict, body: Body) -> Any:
    from brindle import chat

    return chat.send_now(db, params["id"], params["message_id"]).to_json()


def attach_agent(db: DB, params: dict, body: Body) -> Any:
    from brindle import attachments, providers

    a = _agent(db, params["id"])
    identity_lock.ensure(a)
    if a.status not in ("starting", "idle", "processing", "waiting"):
        raise ServiceError("conflict", "attach files to a running agent", 409)
    provider = providers.PROVIDERS.get(a.provider, providers.Provider())
    return attachments.attach(_workspace(db, a.workspace_id).path, provider, body)


def close_agent(db: DB, params: dict, body: Body) -> Any:
    a, stopped = svc.close(db, _agent(db, params["id"]).id)
    return {"closed": a.id, "stopped": stopped}


def kill_agent(db: DB, params: dict, body: Body) -> Any:
    a = _agent(db, params["id"])
    identity_lock.ensure(a)
    agents.kill(db, a.id)
    return {"killed": a.id}


STOPPABLE = ("processing", "waiting")


def stop_agent_turn(db: DB, params: dict, body: Body) -> Any:
    """``POST /agents/{id}/stop``: the person's Stop for native agent ``id``'s
    running turn. Its runner (brindle.native.runner) receives Ctrl-C through
    tmux or a turn-specific Windows event. The call in flight is abandoned, the
    turn ends ``stopped`` and the agent waits for its next message. A false
    ``stopped`` means the request could not be delivered to the running turn.
    The runner ignores additional Stops while it handles the first."""
    windows = isinstance(tmux.DIALECT, tmux.Psmux)
    # Pair the status and event before inspecting the pane. The runner can
    # finish one turn and register the next between separate autocommit reads.
    with db.snapshot() if windows else contextlib.nullcontext():
        a = _agent(db, params["id"])
        event = db.mark(a.id, NATIVE_STOP_EVENT) if windows else None
    identity_lock.ensure(a)
    if a.provider != "native":
        raise ServiceError("conflict", f"{a.id} isn't a native agent: stop it in its own terminal", 409)
    # tmux reuses pane ids after a restart. The pane's own tag establishes
    # ownership on either platform, and tmux checks it again as it sends.
    if not windows:
        a = _agent(db, a.id)
        identity_lock.ensure(a)
    if a.status not in STOPPABLE or not a.tmux_window:
        return {"stopped": False, "status": a.status}
    panes = agents.own_panes(a)
    tagged = panes.tags.get(a.tmux_window, {}).get(tmux.AGENT_TAG) if isinstance(panes, tmux.PaneSnapshot) else None
    if tagged != a.id or not panes.get(a.tmux_window, False):
        return {"stopped": False, "status": a.status}
    try:
        if windows:
            # psmux separates an if-shell condition from its send. Keep the
            # event we captured before inspecting the pane so a resumed or
            # replaced turn cannot inherit this Stop request.
            sent = bool(event and db.mark(a.id, NATIVE_STOP_EVENT) == event and wake_event.set_event(event))
        else:
            sent = tmux.send_keys_to_agent(a.tmux_window, a.id, "C-c", server=agents.server_of(a))
    except (OSError, tmux.TmuxError) as e:
        raise ServiceError("conflict", f"{a.id}'s pane can't be reached: {e}", 409) from e
    return {"stopped": sent, "status": a.status}


def peek_agent(db: DB, params: dict, body: Body) -> Any:
    a = _agent(db, params["id"])
    identity_lock.ensure(a)
    if not a.tmux_window:
        raise ServiceError("conflict", f"{a.id} has no terminal", 409)
    server = {"server": a.tmux_server} if a.tmux_server else {}
    return {"screen": tmux.capture(a.tmux_window, lines=_get(body, "lines", int, 40), **server).rstrip()}


def rewind_agent(db: DB, params: dict, body: Body) -> Any:
    from brindle import rewind

    a = _agent(db, params["id"])
    identity_lock.ensure(a)
    to = _get(body, "to", int, required=True)
    profile, note = _get(body, "profile"), _get(body, "note")
    ws = _workspace(db, a.workspace_id)
    fresh = a
    if profile:
        from brindle.profiles import load_profile

        fresh = dataclasses.replace(a, profile=profile, provider=load_profile(profile, ws.repo_root).provider)
    blocked = _blocked([(fresh, ws)])
    if blocked:
        return blocked

    def work(db: DB, job: Job) -> Any:
        fresh = rewind.rewind(db, a.id, to, profile=profile, note=note)
        return {"agent": fresh.id, "workspace_id": fresh.workspace_id}

    return start_job("rewind", work, agent_id=a.id)


# -- workspaces ------------------------------------------------------------------

REVIEW_LOCK_WAIT = 1.0


def review_workspace(db: DB, params: dict, body: Body) -> Any:
    from brindle.config import load_repo_config

    ws = _workspace(db, params["id"])
    if ws.kind != "worktree":
        raise ServiceError("invalid", "only a worker's workspace (its own branch and worktree) can be reviewed")
    # With checks, a detached helper runs them first; review.submitted ends it.
    # Acquire before dispatch can publish a claim or start any work. Nested
    # engine acquisitions reuse this lock, including the path without checks.
    try:
        with active_ping.app_session_launch(), agents.review_dispatch_lock(ws.id, timeout=REVIEW_LOCK_WAIT):
            reviewer = agents.start_review(db, None, ws, _get(body, "profile"), _get(body, "focus"),
                                           load_repo_config(ws.repo_root, branch=ws.base_branch))
    except pipeline.LockTimeout:
        raise ServiceError("busy", "another review dispatch is in progress", 409) from None
    return {"reviewer": reviewer.id if reviewer else None, "checks_running": reviewer is None}


def merge_workspace(db: DB, params: dict, body: Body) -> Any:
    ws = _workspace(db, params["id"])
    identity_lock.ensure_workspace(db, ws)
    squash = _get(body, "squash", bool, False)

    def work(db: DB, job: Job) -> Any:
        with active_ping.app_session_launch():
            text = pipeline.merge(db, None, ws, squash=squash)
        return {"merged": text.startswith(("Merged", "Already merged")), "message": text}

    return start_job("merge", work, workspace_id=ws.id, repo_root=ws.repo_root)


def sync_workspace(db: DB, params: dict, body: Body) -> Any:
    ws = _workspace(db, params["id"])
    if git.dirty_files(ws.path):
        raise ServiceError("conflict", "uncommitted changes; commit or stash first", 409)
    strategy = "merge" if _get(body, "merge", bool, False) else "rebase"

    def work(db: DB, job: Job) -> Any:
        return {"ref": git.sync(ws.path, workspaces.require_base(ws), strategy)}

    return start_job("sync", work, workspace_id=ws.id, repo_root=ws.repo_root)


def pr_workspace(db: DB, params: dict, body: Body) -> Any:
    ws = _workspace(db, params["id"])
    title, draft = _get(body, "title"), _get(body, "draft", bool, False)

    def work(db: DB, job: Job) -> Any:
        url = workspaces.pull_request(ws, title, draft)
        # The CLI's offer to turn on GitHub's delete-on-merge: the app asks.
        return {"url": url, "keeps_merged_branches": workspaces.keeps_merged_branches(ws.repo_root)}

    return start_job("pr", work, workspace_id=ws.id, repo_root=ws.repo_root)


def remove_workspace(db: DB, params: dict, body: Body) -> Any:
    ws = _workspace(db, params["id"])
    force, delete_branch = _get(body, "force", bool, False), _get(body, "delete_branch", bool)
    note = svc.unpushed_note(ws, delete_branch)
    removed = svc.remove(db, ws, force=force, delete_branch=delete_branch)
    teardown = removed.teardown
    return {"removed": ws.id, "branch_note": removed.branch_note, "note": note,
            "teardown_failed": teardown.log if teardown and not teardown.ok else None}


def clean_storage(db: DB, params: dict, body: Body) -> Any:
    """Remove one worktree (``path``: merged or abandoned) or every abandoned
    one (``abandoned``: true), each with its branch, tip archived first
    (``disk.clean``). The app asks the person before it calls this."""
    from brindle import disk
    from brindle.daemon.storage_reports import REPORTS

    path, abandoned = _get(body, "path"), _get(body, "abandoned", bool, False)
    if not path and not abandoned:
        raise ServiceError("invalid", "path or abandoned is required")
    try:
        return disk.clean(db, path=path, abandoned=not path)
    finally:
        REPORTS.forget()     # the kept report still lists what went


# An agent mid-turn (or stopped at a prompt mid-turn) may be writing the same file.
BUSY = ("starting", "processing", "waiting")
MAX_EDIT_BYTES = 1 << 20       # a file the review sheet can edit inline


def _edit_dir(ws: Workspace, rel: str, made: list[str] | None = None) -> tuple[str, safe_dir.Dir, str]:
    """``rel`` normalized, its directory opened, and the file's own name in
    it: a relative path with no ``..`` and nothing in .git, its directories
    opened one at a time from the worktree without following a link
    (:mod:`brindle.safe_dir`), so nothing swapped in later can redirect a
    write. With ``made``, missing directories are created and their paths
    appended."""
    parts = PurePosixPath(rel).parts
    if (not parts or PurePosixPath(rel).is_absolute() or "\\" in rel
            or any(p == ".." or p.lower() == ".git" for p in parts)):
        raise ServiceError("invalid", f"{rel!r} isn't a path inside the worktree")
    folder = safe_dir.open_root(ws.path)
    try:
        for i, part in enumerate(parts[:-1]):
            try:
                child = folder.child(part)
            except FileNotFoundError:
                if made is None:
                    raise
                folder.mkdir(part, 0o755)
                made.append("/".join(parts[:i + 1]))
                child = folder.child(part)
            folder.close()
            folder = child
    except OSError as e:
        folder.close()
        if isinstance(e, FileNotFoundError):
            raise ServiceError("not_found", f"no file {rel} in {ws.id}", 404) from None
        raise ServiceError("invalid", f"{rel!r} isn't a file inside the worktree") from None
    return "/".join(parts), folder, parts[-1]


def _unmake(ws: Workspace, made: list[str]) -> None:
    """Remove the directories :func:`_edit_dir` made, deepest first, each
    through its parent opened as it opens them (so never outside)."""
    for path in reversed(made):
        with contextlib.suppress(OSError, ServiceError):
            _, folder, leaf = _edit_dir(ws, path)
            try:
                folder.rmdir(leaf)
            finally:
                folder.close()


def read_edit_target(ws: Workspace, rel: str) -> tuple[str, safe_dir.Dir, str, bytes, int]:
    """``rel`` checked as :func:`_edit_dir` does and read: its normalized
    name, its directory opened (the caller closes it), the file's own name
    there, its bytes and its permission bits. Only a regular text file of
    at most MAX_EDIT_BYTES is editable."""
    name, folder, leaf = _edit_dir(ws, rel)
    try:
        try:
            fd = folder.open(leaf, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0))
        except FileNotFoundError:
            raise ServiceError("not_found", f"no file {rel} in {ws.id}", 404) from None
        except OSError:     # a symlink (ELOOP)
            raise ServiceError("invalid", f"{rel!r} isn't a file inside the worktree") from None
        with os.fdopen(fd, "rb") as fh:
            st = os.fstat(fh.fileno())
            if not stat.S_ISREG(st.st_mode):
                raise ServiceError("invalid", f"{rel!r} isn't a file inside the worktree")
            data = fh.read(MAX_EDIT_BYTES + 1)
        if len(data) > MAX_EDIT_BYTES:
            raise ServiceError("too_large", f"{rel} is over {MAX_EDIT_BYTES // 1024} KB; edit it in an editor", 413)
        try:
            text = data.decode()
        except UnicodeDecodeError:
            text = "\0"
        if "\0" in text:
            raise ServiceError("binary", f"{rel} isn't UTF-8 text; edit it in an editor", 415)
    except BaseException:
        folder.close()
        raise
    return name, folder, leaf, data, stat.S_IMODE(st.st_mode)


def _replace(folder: safe_dir.Dir, leaf: str, data: bytes, mode: int) -> None:
    """Put ``data`` at ``leaf`` by writing a temp file beside it and renaming
    it over, so the file there stays whole until the rename."""
    tmp = f".{leaf}.brindle-edit-{secrets.token_hex(4)}"
    fd = folder.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "wb") as fh:
            if hasattr(os, "fchmod"):     # Windows keeps no permission bits to carry over
                os.fchmod(fh.fileno(), mode)
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        folder.replace(tmp, leaf)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            folder.unlink(tmp)
        raise


def _content(body: Body) -> bytes:
    data = _get(body, "content", required=True).encode()
    if len(data) > MAX_EDIT_BYTES:
        raise ServiceError("too_large", f"an edit is at most {MAX_EDIT_BYTES // 1024} KB", 413)
    if b"\0" in data:
        raise ServiceError("binary", "an edit is UTF-8 text; edit binary files in an editor", 415)
    return data


def commit_edit(ws: Workspace, rel: str, data: bytes | None, base: str | None,
                message: str) -> tuple[str, str | None]:
    """``data`` becomes ``rel`` in ``ws``'s checkout and is committed alone,
    as ``<message>: <path>``; None deletes it. ``base`` is the blob sha the
    app showed (abbreviated is fine): if the file has changed since, the edit
    is refused (409). None creates the file (and its directories), which
    must not exist yet. git makes the commit (its hooks and locks included);
    if it refuses, the file and its index entries go back exactly as they
    were. The caller holds the checkout's lock. Returns the normalized path
    and the commit (None when nothing needed committing)."""
    if git.current_branch(ws.path) != ws.branch:
        raise ServiceError("conflict", f"{ws.id} isn't on its branch {ws.branch}", 409)
    made: list[str] = []
    before: bytes | None = None
    try:
        if base is None:
            name, folder, leaf = _edit_dir(ws, rel, made)
            mode = 0o644
            try:
                folder.lstat(leaf)
            except FileNotFoundError:
                pass
            except OSError:
                folder.close()
                raise ServiceError("invalid", f"{rel!r} isn't a file inside the worktree") from None
            else:
                folder.close()
                raise ServiceError("stale", f"{rel} already exists; reload it", 409)
        else:
            name, folder, leaf, before, mode = read_edit_target(ws, rel)
    except BaseException:
        _unmake(ws, made)
        raise
    try:
        if base is not None and (len(base) < 7 or not git.hash_blob(ws.path, before, name).startswith(base)):
            raise ServiceError("stale", f"{rel} has changed since the diff was shown; reload it", 409)
        # The first write: from here the edit runs to its end (commit or rollback), client or not.
        spawn.begin_write()
        try:
            if data is None:
                folder.unlink(leaf)
            else:
                _replace(folder, leaf, data, mode)
        except safe_dir.LinkError:     # Windows: its folder no longer really is where it was
            raise ServiceError("invalid", f"{rel!r} isn't a file inside the worktree") from None
        commit = None
        # Literal: a name like ':(glob)*' is that file, not a pattern matching other work.
        lit = ["--literal-pathspecs"]
        # This path's index entries as they are (none when untracked or its deletion is staged).
        listed = git.out([*lit, "ls-files", "-s", "-z", "--", name], ws.path).split("\0")
        entries = [e for e in listed if e.partition("\t")[2] == name]
        tracked = bool(entries)
        try:
            # git reads the path itself: a directory swapped for a symlink meanwhile would commit what it points at.
            real = os.path.normcase(os.path.realpath(os.path.join(ws.path, name)))
            if real != os.path.normcase(os.path.join(os.path.realpath(ws.path), *name.split("/"))):
                raise ServiceError("invalid", f"{rel!r} isn't a file inside the worktree")
            # An untracked file deleted changes nothing on the branch.
            if tracked or data is not None:
                if not tracked:
                    git.run([*lit, "add", "--", name], ws.path)     # commit --only needs git to know a new file
                if git.ok([*lit, "diff", "--quiet", "HEAD", "--", name], ws.path):
                    # Back to HEAD's content: nothing to commit, but the index drops what was staged for it.
                    git.run([*lit, "add", "--", name], ws.path)
                else:
                    # --only commits just this path: what is staged elsewhere is left alone,
                    # and a refused commit leaves the index as it was.
                    git.run([*lit, *git.identity_args(ws.path), "commit", "-q", "--only", "-m", f"{message}: {name}", "--", name], ws.path)
                    commit = git.out(["rev-parse", "HEAD"], ws.path)
        except (git.GitError, ServiceError):
            # Refused (a hook, say): the index entry and the file exactly as they were.
            try:
                git.run(["update-index", "--force-remove", "--", name], ws.path)
                if entries:
                    git.run(["update-index", "-z", "--index-info"], ws.path, input="\0".join(entries) + "\0")
            finally:
                if before is None:
                    with contextlib.suppress(FileNotFoundError):
                        folder.unlink(leaf)
                else:
                    _replace(folder, leaf, before, mode)
            raise
    except BaseException:
        folder.close()
        _unmake(ws, made)
        raise
    folder.close()
    return name, commit


def edit_file(db: DB, params: dict, body: Body) -> Any:
    """The person's edit from the review sheet: ``content`` becomes ``path``
    in the worker's worktree, committed on its branch. ``base`` is the blob
    sha the app showed (the diff's ``index`` line, abbreviated is fine); if
    the file has changed since, the edit is refused (409), as it is while
    any agent in the workspace is busy. git makes the commit (its hooks and
    locks included); if it refuses, the file goes back as it was."""
    ws = _workspace(db, params["id"])
    if ws.kind != "worktree":
        raise ServiceError("invalid", "only a worker's workspace (its own branch and worktree) can be edited")
    identity_lock.ensure_workspace(db, ws)
    rel, data = _get(body, "path", required=True), _content(body)
    base = _get(body, "base", required=True).strip().lower()
    with git.checkout_lock(ws.path, timeout=10):
        if busy := [a.id for a in db.list_agents(ws.id) if a.status in BUSY]:
            raise ServiceError("busy", f"{', '.join(busy)} is working in {ws.id}; edit once it has stopped", 409)
        name, commit = commit_edit(ws, rel, data, base, "edit from review")
    blob = git.hash_blob(ws.path, data, name)
    bus.publish_ws(db, "workspace.edited", ws, path=name, commit=commit)
    return {"workspace_id": ws.id, "path": name, "commit": commit, "blob": blob,
            "stat": git.diff(ws.path, workspaces.require_base(ws), stat=True)}


# -- a session's review ------------------------------------------------------------


def _edit_session(db: DB, params: dict, body: Body, data: bytes | None) -> Any:
    """The person's edit of any file on the session branch, from the session
    review: committed there as ``review edits: <path>``, with the workspace
    edit's checks. Refused while the supervisor is mid-turn or a merge into
    the session branch is under way."""
    root, ws = review.session(db, params["root"])
    identity_lock.ensure(root)
    rel = params.get("path") or _get(body, "path", required=True)
    base = _get(body, "base", required=data is None)
    with contextlib.ExitStack() as held:
        try:
            held.enter_context(pipeline.base_lock(ws.repo_root, ws.branch, wait=False))
            held.enter_context(git.checkout_lock(ws.path, timeout=1))
        except (BlockingIOError, git.GitError):
            raise ServiceError("busy", f"a merge into {ws.branch} is under way; edit once it's done", 409) from None
        if (root := _agent(db, root.id)).status in BUSY:
            raise ServiceError("busy", f"the supervisor {root.id} is working; edit once it has stopped", 409)
        before = git.out(["rev-parse", "HEAD"], ws.path)
        name, commit = commit_edit(ws, rel, data, base.strip().lower() if base else None, review.EDIT_MESSAGE)
        # Record only the one commit this edit made, directly on top of what was there: a hook that
        # added commits of its own leaves them unrecorded, so they still need an audit.
        # and touching only the edited path (a formatter hook may change its content, never other files).
        if commit and git.out(["rev-parse", f"{commit}^"], ws.path) == before and git.run(
                ["diff-tree", "--no-commit-id", "-r", "--name-only", "-z", commit], ws.path).stdout == name + "\0":
            db.conn.execute("INSERT OR IGNORE INTO review_edits (workspace_id, sha) VALUES (?, ?)", (ws.id, commit))
            db.conn.commit()
    bus.publish_agent(db, "session.edited", root.id, path=name, commit=commit, deleted=data is None)
    return {"root_id": root.id, "path": name, "commit": commit,
            "blob": git.hash_blob(ws.path, data, name) if data is not None else None}


def put_session_file(db: DB, params: dict, body: Body) -> Any:
    """``content`` becomes the file; ``base`` is the blob sha GET .../file
    gave (leave it out to create a new file)."""
    return _edit_session(db, params, body, _content(body))


def delete_session_file(db: DB, params: dict, body: Body) -> Any:
    """``base`` (required) is the blob sha GET .../file gave."""
    return _edit_session(db, params, body, None)


_SESSION_PR = "root_id = ? AND branch = ?"


def _checked(db: DB, ws: Workspace, job: Job, passed: tuple[str, list[str]] | None = None,
             checked: list[str] | None = None, *, root_id: str):
    """The PR gate on the session checkout (gates.pr_checked), each check's start as the job's progress."""
    return gates.pr_checked(db, ws, lambda t: bus.publish(db, "job.progress", job=job.id, text=t),
                            passed=passed, checked=checked, root_id=root_id)


def _not_while_preparing(ws: Workspace, key: tuple[str, str]) -> None:
    """Refused (409) while brindle's own preparation runs the PR checks on
    this branch: they hold its checkout, so the person's Open PR or Push
    could only fail with a merge "under way"."""
    with _PR_LOCK:
        preparing = key in _PR_WORK
    if preparing:
        raise ServiceError("busy", f"brindle is still running the PR checks on {ws.branch}; "
                           "open the PR once they finish (the Inbox says when)", 409)


@contextlib.contextmanager
def _refusal_said(ws: Workspace):
    """A push the repository's pre-push hook or its remote turned down,
    said plainly: what they said, and that nothing was opened."""
    try:
        yield
    except git.PushRefused as e:
        raise ServiceError("push_refused", f"{ws.branch} wasn't pushed, so no PR was opened or updated. "
                           f"The repository refused the push:\n{e.reason}", 409) from None


def open_session_pr(db: DB, params: dict, body: Body) -> Any:
    """Push the session branch and open its PR (``title``, ``body``,
    ``draft``) the way ``brindle pr`` does: only ever on the person's
    request. Refused (409, with the reasons) unless the session is ready.
    The checks run first, unless brindle's preparation recorded them passing
    on this very HEAD (prepare_pr). The job's result carries the URL, which
    is also published as ``session.pr_opened`` and recorded in
    ``session_prs``. When gh can't open it, the URL is the compare page's
    and nothing is recorded."""
    root, ws = review.session(db, params["root"])
    identity_lock.ensure(root)
    review.require_ready(db, root, ws)
    title, text, draft = _get(body, "title"), _get(body, "body"), _get(body, "draft", bool, False)
    key = (root.id, ws.branch)
    _not_while_preparing(ws, key)

    def work(db: DB, job: Job) -> Any:
        identity_lock.ensure(root)      # again: the person signed in may have changed since
        # The commands brindle's preparation saw pass on its sha: any check configured since still runs.
        prep = db.conn.execute(f"SELECT sha, checks FROM session_pr_prep WHERE {_SESSION_PR} AND state = 'passed'",
                               key).fetchone()
        passed = (prep["sha"], json.loads(prep["checks"] or "[]")) if prep else None
        with _checked(db, ws, job, passed=passed, root_id=root.id) as head, _refusal_said(ws):
            url = workspaces.open_pull_request(ws, title, draft, body=text, sha=head)
        if url is None:     # the person opens it from the compare page: no PR to record yet
            url = workspaces.compare_url(ws)
        else:
            _record_pr(db, key, url, head)
            # The person opened it themselves: no "PR opened" card to tell them so.
            db.conn.execute("INSERT INTO session_pr_declined (root_id, branch, sha) VALUES (?, ?, ?)"
                            " ON CONFLICT(root_id, branch) DO UPDATE SET sha = excluded.sha", (*key, f"{head}|{url}"))
            # The Inbox's next read already knows it (its look at GitHub may be older than the PR).
            number = re.search(r"/pull/(\d+)", url)
            review.note_head_pr(head, ws.path, {"number": int(number.group(1)) if number else None,
                                                "title": title or "", "url": url, "headRefName": ws.branch})
        return {"url": url, "keeps_merged_branches": workspaces.keeps_merged_branches(ws.repo_root)}

    return start_job("session.pr", work, root_id=root.id, repo_root=ws.repo_root)


def push_session_pr(db: DB, params: dict, body: Body) -> Any:
    """Push the session's commits that aren't on its open PR yet: the
    person's Push in the review (brindle never pushes them itself), through
    the same checks as opening it. Refused (409) unless the session is
    ready and its branch has a PR."""
    root, ws = review.session(db, params["root"])
    identity_lock.ensure(root)
    review.require_ready(db, root, ws)
    if (pr := review.open_pr(db, root, ws)) is None:
        raise ServiceError("conflict", f"{ws.branch} has no PR to push to; open it first", 409)
    key = (root.id, ws.branch)
    elsewhere = db.conn.execute(f"SELECT head_ref FROM session_pr_heads WHERE {_SESSION_PR}", key).fetchone()
    if elsewhere and elsewhere["head_ref"]:
        # A PR opened with gh from another branch name: pushing the session branch would not update it.
        raise ServiceError("conflict", f"its PR is on {elsewhere['head_ref']}: push the session's commits there yourself", 409)

    def work(db: DB, job: Job) -> Any:
        identity_lock.ensure(root)
        with _checked(db, ws, job, root_id=root.id) as verified, _refusal_said(ws):
            git.push(ws.path, ws.branch, sha=verified)
        db.conn.execute(f"UPDATE session_prs SET pushed_sha = ? WHERE {_SESSION_PR}", (verified, *key))
        bus.publish_agent(db, "session.pr_pushed", root.id, url=pr["url"], commit=verified)
        return {"url": pr["url"], "commit": verified}

    return start_job("session.push", work, root_id=root.id, repo_root=ws.repo_root)


# The session branches (root id, branch) whose PR this daemon is preparing now, and
# the HEAD last tried on each and when: a preparation whose checks couldn't run (the
# checkout busy, or moved under them) is tried again after PREPARE_AGAIN_SECONDS
# instead of every sweep.
_PR_WORK: set[tuple[str, str]] = set()
_PR_TRIED: dict[tuple[str, str], tuple[str, float]] = {}
PREPARE_AGAIN_SECONDS = 60.0
_PR_LOCK = threading.Lock()


def _start_pr_work(key: tuple[str, str]) -> bool:
    with _PR_LOCK:
        if key in _PR_WORK:
            return False
        _PR_WORK.add(key)
        return True


def _end_pr_work(key: tuple[str, str]) -> None:
    with _PR_LOCK:
        _PR_WORK.discard(key)


def _record_pr(db: DB, key: tuple[str, str], url: str, pushed: str | None) -> None:
    db.conn.execute("INSERT INTO session_prs (root_id, branch, url, pushed_sha, opened_at)"
                    " VALUES (?, ?, ?, ?, ?) ON CONFLICT (root_id, branch) DO UPDATE SET"
                    " url = excluded.url, pushed_sha = excluded.pushed_sha,"
                    # a different PR on the branch starts afresh; the same one keeps its merge
                    " merged_at = CASE WHEN url = excluded.url THEN merged_at END,"
                    " opened_at = CASE WHEN url = excluded.url THEN opened_at ELSE excluded.opened_at END",
                    (*key, url, pushed, time.time()))
    db.conn.execute(f"DELETE FROM session_pr_heads WHERE {_SESSION_PR}", key)    # brindle's own PR is on the session branch
    autopilot.tell_pr_askers(db, key[0])    # first: the app reads its Inbox again on the event below
    bus.publish_agent(db, "session.pr_opened", key[0], url=url)


def _preparation_pending(db: DB, root_id: str) -> bool:
    """Whether preparation needs dispatch, without git on a settled session.

    Readiness may be cached while a lock clears, a job finishes or its
    backoff expires. Read these independent inputs on each sweep; the
    dispatch below still takes the work lock and rechecks the live checkout.
    """
    root = db.get_agent(root_id)
    ws = db.get_workspace(root.workspace_id) if root else None
    if ws is None:
        return True  # the normal dispatch reports a missing session
    try:
        own, _ = review._git_dirs(ws.path)
        if (own / "HEAD").read_text().strip() != f"ref: refs/heads/{ws.branch}":
            return True  # refresh a branch switch even if its commit is unchanged
    except (OSError, UnicodeDecodeError, ValueError):
        return True
    key = (root_id, ws.branch)
    with _PR_LOCK:
        if key in _PR_WORK:
            return False
    if identity_lock.locked_by(root_id):
        return False
    # A merged PR doesn't settle it: readiness says whether the branch has moved on to its next one.
    if db.conn.execute(f"SELECT 1 FROM session_prs WHERE {_SESSION_PR} AND url IS NOT NULL AND merged_at IS NULL",
                       key).fetchone():
        return False
    fp = review._fingerprint(ws, ws.base_branch) if ws.base_branch else None
    if fp is None:
        return True
    row = db.conn.execute(f"SELECT sha, state FROM session_pr_prep WHERE {_SESSION_PR}", key).fetchone()
    if row and row["sha"] == fp.head and row["state"] != "checking":
        return False
    tried, at = _PR_TRIED.get(key, (None, 0.0))
    return tried != fp.head or time.monotonic() - at >= PREPARE_AGAIN_SECONDS


def prepare_pr(db: DB, root_id: str) -> Job | None:
    """Prepare the ready session ``root_id``'s PR for the person's approval:
    draft its title, run the full pre-PR checks on its HEAD (gates.pr_checked,
    pushing nothing) and record how they went in ``session_pr_prep``, which
    the Inbox shows as "PR ready for your approval" or "PR checks failed" (a
    failure is also told to the supervisor). Once per HEAD. Nothing once its
    branch has a PR (new commits wait for the person's Push), while the
    session belongs to another identity, or while this daemon is already
    preparing it."""
    if not _preparation_pending(db, root_id):
        return None
    root, ws = review.session(db, root_id)
    key = (root.id, ws.branch)
    if identity_lock.locked_by(root.id) or review.open_pr(db, root, ws) or not _start_pr_work(key):
        return None
    try:
        job = _prepare_pr(db, root, ws, key)
    except BaseException:
        _end_pr_work(key)
        raise
    if job is None:
        _end_pr_work(key)
    return job


def _prepare_pr(db: DB, root: Agent, ws: Workspace, key: tuple[str, str]) -> Job | None:
    head = git.out(["rev-parse", "HEAD"], ws.path)
    row = db.conn.execute(f"SELECT sha, state FROM session_pr_prep WHERE {_SESSION_PR}", key).fetchone()
    # A row still checking with nobody at work on it was left by a daemon that stopped half way.
    if row and row["sha"] == head and row["state"] != "checking":
        return None
    tried, at = _PR_TRIED.get(key, (None, 0.0))
    if tried == head and time.monotonic() - at < PREPARE_AGAIN_SECONDS:
        return None
    db.conn.execute("INSERT INTO session_pr_prep (root_id, branch, sha, state, title, prepared_at)"
                    " VALUES (?, ?, ?, 'checking', ?, ?) ON CONFLICT (root_id, branch) DO UPDATE SET"
                    " sha = excluded.sha, state = excluded.state, title = excluded.title, checks = NULL,"
                    " check_cmd = NULL, output = NULL, prepared_at = excluded.prepared_at",
                    (*key, head, review.draft(db, root, ws)["title"], time.time()))

    def settle(db: DB, state: str, sha: str, cmd: str | None = None, output: str | None = None,
               checks: list[str] | None = None) -> None:
        # Only the row this preparation wrote: one the sweep dropped meanwhile (not ready) stays gone.
        db.conn.execute(f"UPDATE session_pr_prep SET state = ?, sha = ?, check_cmd = ?, output = ?, checks = ?"
                        f" WHERE {_SESSION_PR} AND sha = ?",
                        (state, sha, cmd, output, json.dumps(checks) if checks is not None else None, *key, head))

    def work(db: DB, job: Job) -> Any:
        checked: list[str] = []
        try:
            identity_lock.ensure(root)
            with _checked(db, ws, job, checked=checked, root_id=root.id) as sha:
                settle(db, "passed", sha, checks=checked)
        except gates.ChecksFailed as e:
            settle(db, "failed", head, e.cmd, str(e))
            gates.tell(db, root.id, f"[brindle PR] The pre-PR checks failed, so the session's PR waits: {e}\n"
                       "Fix the problem; brindle checks again once the session is ready.")
            bus.publish_agent(db, "session.pr_prepared", root.id, passed=False, check=e.cmd)
            return {"passed": False, "check": e.cmd}
        except BaseException:   # the checks couldn't run: tried again later, its row gone meanwhile
            db.conn.execute(f"DELETE FROM session_pr_prep WHERE {_SESSION_PR} AND sha = ? AND state = 'checking'",
                            (*key, head))
            _PR_TRIED[key] = (head, time.monotonic())
            raise
        finally:
            _end_pr_work(key)
        bus.publish_agent(db, "session.pr_prepared", root.id, passed=True, commit=sha)
        return {"passed": True, "commit": sha}

    return start_job("session.pr_prepare", work, root_id=root.id, repo_root=ws.repo_root)


def land_phase_prs(db: DB) -> list[Job]:
    """Land each completed goal phase autopilot queued (``phase_prs``):
    brindle opens the session PR, or pushes to the open one, at the commit the
    phase's milestone checks passed on. One landing per session at a time, the
    earliest phase first, so a later phase's commit never goes before an
    earlier one's."""
    started = []
    seen: set[str] = set()
    for row in db.conn.execute("SELECT root_id, phase, sha FROM phase_prs WHERE state = 'pending'"
                               " ORDER BY rowid").fetchall():
        if row["root_id"] in seen:
            continue
        seen.add(row["root_id"])
        try:
            if job := land_phase_pr(db, row["root_id"], row["phase"], row["sha"]):
                started.append(job)
        except Exception:  # noqa: BLE001 - one session's landing never stops the others'
            log.exception("brindle: couldn't land %s's phase %r", row["root_id"], row["phase"])
    return started


def _settle_phase_pr(db: DB, root_id: str, phase: str, state: str, why: str | None = None) -> None:
    db.conn.execute("UPDATE phase_prs SET state = ?, why = ? WHERE root_id = ? AND phase = ? AND state = 'pending'",
                    (state, why, root_id, phase))
    if why:
        gates.tell(db, root_id, f"[brindle PR] brindle couldn't land phase {phase!r}'s PR: {why}.\n"
                   "Open or push the session PR yourself once that's resolved.")


# Session branches waiting on a PR, a checkout lock, or a remote refresh.
# Looked at again after PREPARE_AGAIN_SECONDS, not every sweep.
_PHASE_WAITING: dict[tuple[str, str], tuple[str, float]] = {}


def land_phase_pr(db: DB, root_id: str, phase: str, sha: str) -> Job | None:
    """Land phase ``phase`` at ``sha`` (see land_phase_prs). Nothing yet while
    the session belongs to another identity, its PR work is under way, or the
    landing waits (``_PHASE_WAITING``): it is tried again on a later sweep.
    Everything the landing depends on is judged in the job, just before the
    push (``_land_phase_now``)."""
    root, ws = review.session(db, root_id)
    key = (root.id, ws.branch)
    if identity_lock.locked_by(root.id):
        return None
    waited, since = _PHASE_WAITING.get(key, (None, 0.0))
    if waited == sha and time.monotonic() - since < PREPARE_AGAIN_SECONDS:
        return None
    if not _start_pr_work(key):
        return None

    def work(db: DB, job: Job) -> Any:
        try:
            return _land_phase_now(db, root_id, key, phase, sha)
        finally:
            _end_pr_work(key)

    try:
        return start_job("session.phase_pr", work, root_id=root.id, repo_root=ws.repo_root)
    except BaseException:
        _end_pr_work(key)
        raise


def _land_phase_now(db: DB, root_id: str, key: tuple[str, str], phase: str, sha: str) -> dict[str, Any]:
    """The landing job: the session, its pending phase and the phase's guards
    (session_review.phase_reasons) read again now, then the push, all while
    holding the branch (the locks a merge into it or an edit of it takes):
    refused, and the supervisor told why, for what phase_reasons names."""
    root, ws = review.session(db, root_id)
    identity_lock.ensure(root)
    if ws.branch != key[1] or not db.conn.execute(
            "SELECT 1 FROM phase_prs WHERE root_id = ? AND phase = ? AND sha = ? AND state = 'pending'",
            (root.id, phase, sha)).fetchone():
        return {"landed": False}     # the session moved on (another branch, or a new goal) meanwhile
    with contextlib.ExitStack() as release, contextlib.ExitStack() as held:
        try:
            held.enter_context(pipeline.base_lock(ws.repo_root, ws.branch, wait=False))
            held.enter_context(git.checkout_lock(ws.path, timeout=gates.LOCK_WAIT_S))
        except (BlockingIOError, git.GitError):
            _PHASE_WAITING[key] = (sha, time.monotonic())
            return {"landed": False, "waiting": "the session's branch is busy"}
        if why := review.phase_reasons(db, root, ws, phase, sha):
            _settle_phase_pr(db, root.id, phase, "refused", "; ".join(why))
            return {"landed": False, "refused": why}
        try:
            base = ws.base_branch
            assert base is not None  # phase_reasons requires a base
            has_origin = git.has_remote(ws.path)
            if has_origin and not session_sync.fetch(ws.repo_root, base, raise_on_refusal=True):
                _PHASE_WAITING[key] = (sha, time.monotonic())
                return {"landed": False, "waiting": f"couldn't refresh origin/{base}"}
            target = git.pr_base_ref(ws.path, base) if has_origin else base
            if target == f"refs/remotes/origin/{base}" and git.changed_files_match_base(ws.path, target, sha):
                _PHASE_WAITING.pop(key, None)
                _settle_phase_pr(db, root.id, phase, "skipped")
                gates.tell(db, root.id, f"[brindle PR] Skipped the session PR for phase {phase!r}. "
                           f"Its changes are already on origin/{base}.")
                return {"landed": False, "skipped": True}
            if not git.has_pr_changes(ws.path, target, sha):
                reason = f"{sha[:12]} has no commits ahead of {base}"
                _settle_phase_pr(db, root.id, phase, "refused", reason)
                return {"landed": False, "refused": [reason]}
            release.callback(session_sync.start_checks, db, ws)
            url = _land_phase(db, root, ws, key, phase, sha)
        except BlockingIOError as e:
            return {"landed": False, "waiting": str(e)}
        except (agents.AgentError, workspaces.WorkspaceError, git.GitError, gates.ChecksFailed) as e:
            _settle_phase_pr(db, root.id, phase, "failed", str(e).strip() or type(e).__name__)
            return {"landed": False, "error": str(e)}
    if url is None:
        _PHASE_WAITING[key] = (sha, time.monotonic())
        return {"landed": False, "waiting": "the session's PR is merging or closed"}
    _PHASE_WAITING.pop(key, None)
    _settle_phase_pr(db, root.id, phase, "pushed")
    return {"landed": True, "url": url, "commit": sha}


def _check_phase_publication(db: DB, root: Agent, ws: Workspace, phase: str, sha: str) -> None:
    """A final landing must pass on the commit being published. Earlier phase pins carry their own checks."""
    ms = db.milestones(root.id)
    if ms and (ms[-1].phase_name == phase or
               (all(m.status == "passed" for m in ms) and git.head(ws.path) == sha)):
        autopilot.check_before_session_pr(db, root.id, ws, sha, pinned=True)


def _land_phase(db: DB, root: Agent, ws: Workspace, key: tuple[str, str], phase: str, sha: str) -> str | None:
    """Push ``sha`` (never the branch's tip, never moving the local branch) to
    the session's open PR's head branch, or open the session PR on it. None
    when the open PR can't take it now: a merge of it is under way, or the
    forge doesn't say it is open (merged or closed before brindle saw it):
    once that merge is recorded the phase opens the branch's next PR."""
    if (pr := review.open_pr(db, root, ws)) is not None:
        url = pr["url"]
        row = db.conn.execute(f"SELECT pushed_sha FROM session_prs WHERE {_SESSION_PR}", key).fetchone()
        if row["pushed_sha"] and git.ok(["merge-base", "--is-ancestor", sha, row["pushed_sha"]], ws.path):
            return url    # the PR already carries it
        elsewhere = db.conn.execute(f"SELECT head_ref FROM session_pr_heads WHERE {_SESSION_PR}", key).fetchone()
        head = elsewhere["head_ref"] if elsewhere and elsewhere["head_ref"] else ws.branch
        if head != ws.branch and not git.remote_branch_exists(ws.path, head):
            raise workspaces.WorkspaceError(f"its PR is on {head}, which isn't a branch on origin")
        # A claim on the PR's merge slot (session_pr_merges, as the automatic merge takes it): no merge
        # is submitted while the push is under way, and none under way is pushed over.
        # The commit it pushes is kept with the claim: should this process go before the record below is
        # written, the merge reconciles the PR's head with it first (session_review._reconcile_push).
        owner = secrets.token_hex(16)
        with gates.marker("session-pr-merge", owner):
            with db.tx() as c:
                claimed = c.execute("INSERT OR IGNORE INTO session_pr_merges (url, state, owner)"
                                    " VALUES (?, 'pushing', ?)", (url, owner)).rowcount
                if claimed:
                    c.execute("INSERT OR REPLACE INTO session_pr_pushes (url, sha) VALUES (?, ?)", (url, sha))
            # A failed merge's row keeps the automatic merge away too: the PR is still open.
            attempt = None if claimed else db.conn.execute(
                "SELECT state FROM session_pr_merges WHERE url = ?", (url,)).fetchone()
            if attempt is not None and attempt["state"] != "failed":
                return None
            try:
                payload = workspaces.pull_request_checks(url, ws.repo_root)
                if not payload or payload.get("state") != "OPEN":
                    return None
                _check_phase_publication(db, root, ws, phase, sha)
                git.push(ws.path, head, sha=sha, track=head == ws.branch)
                db.conn.execute(f"UPDATE session_prs SET pushed_sha = ? WHERE {_SESSION_PR} AND url = ?",
                                (sha, *key, url))
            finally:
                if claimed:
                    with db.tx() as c:
                        c.execute("DELETE FROM session_pr_pushes WHERE url = ?", (url,))
                        c.execute("DELETE FROM session_pr_merges WHERE url = ? AND state = 'pushing' AND owner = ?",
                                  (url, owner))
        bus.publish_agent(db, "session.pr_pushed", root.id, url=url, commit=sha)
        return url
    title = review.goal_pr_title(db.get_autopilot(root.id)) or f"Phase {phase}"
    done = [m for m in db.milestones(root.id) if m.phase_name == phase]
    body = "\n".join([f"Phase {phase!r} of the session's goal, at {sha[:12]}, the commit its checks passed on.",
                      "", *(f"- [x] {m.title}" for m in done)])
    _check_phase_publication(db, root, ws, phase, sha)
    url = workspaces.open_pull_request(ws, title, body=body, sha=sha)
    if url is None:
        raise workspaces.WorkspaceError(f"pushed {sha[:12]}, but gh couldn't open the PR: {workspaces.compare_url(ws)}")
    _record_pr(db, key, url, sha)
    number = re.search(r"/pull/(\d+)", url)
    review.note_head_pr(sha, ws.path, {"number": int(number.group(1)) if number else None,
                                       "title": title, "url": url, "headRefName": ws.branch})
    return url


# -- goal ------------------------------------------------------------------------


def _autopilot_root(db: DB, body: Body) -> tuple[Agent, Workspace]:
    root, ws = _root(db, _get(body, "root", required=True))
    if db.get_autopilot(root.id) is None:
        raise ServiceError("conflict", "no goal is set up for this session", 409)
    return root, ws


def set_goal(db: DB, params: dict, body: Body) -> Any:
    root, _ = _autopilot_root(db, body)
    items = autopilot.milestone_items(db, root.id, _get(body, "milestones", list, required=True))
    autopilot.set_goal(db, root.id, _get(body, "goal", required=True), items, _get(body, "detail"),
                       summary=_get(body, "summary"), drop=_get(body, "drop", list))
    return {"progress": autopilot.progress(db, root.id)}


def check_goal(db: DB, params: dict, body: Body) -> Any:
    root, ws = _autopilot_root(db, body)
    started: list[Job] = []

    def detach(argv: list[str]) -> None:
        started.append(start_job("goal.check", lambda db, job: _run_helper(argv), root_id=root.id))

    # A check already running is left alone: no second job, its result still arrives.
    text = autopilot.check_in_background(db, root.id, ws, _get(body, "position", int), detach=detach)
    return started[0] if started else {"running": True, "message": text}


def enable_goal(db: DB, params: dict, body: Body) -> Any:
    root, _ = _root(db, _get(body, "root", required=True))
    _get(body, "enabled", bool, required=True)
    autopilot.set_enabled(db, root.id, True)
    return {"enabled": True}


def goal_plan_offer(db: DB, params: dict, body: Body) -> Any:
    """The person's Yes / Not now to brindle's offer to plan the goal first (brindle.plans.answer_offer)."""
    from brindle import plans

    root, _ = _autopilot_root(db, body)
    accept = _get(body, "accept", bool, required=True)
    plans.answer_offer(db, root.id, _get(body, "offer", str, required=True), accept)
    return {"accepted": accept}


# -- decisions, coordinator, config, permissions -----------------------------------


def record_decision(db: DB, params: dict, body: Body) -> Any:
    repo = _get(body, "repo", required=True)
    made, existing = knowledge.record_decision(
        db, knowledge.repo_key(repo), _get(body, "topic", required=True),
        _get(body, "decision", required=True), _get(body, "rationale", default=""),
        _get(body, "paths", list), supersedes=_get(body, "supersedes"))
    if made is None:
        raise ServiceError("conflict", "an accepted decision on this topic already covers these "
                           f"paths ({existing['id'][:8]}); pass supersedes to replace it", 409)
    return {"decision": made, "told": knowledge.notify_decision(db, repo, made, None)}


def coordinator_undo(db: DB, params: dict, body: Body) -> Any:
    from brindle import coordinator

    key = knowledge.repo_key(_get(body, "repo", required=True))
    return {"message": coordinator.undo(db, key, _get(body, "event", required=True))}


def _fits(value: Any, default: Any) -> bool:
    if value is None or default is None:
        return True
    if isinstance(default, bool) or isinstance(value, bool):
        return isinstance(value, bool) and isinstance(default, bool)
    if isinstance(default, (int, float)):
        return isinstance(value, (int, float))
    return isinstance(value, type(default))


def patch_config(db: DB, params: dict, body: Body) -> Any:
    """``values`` into ~/.brindle/config.json (scope "user") or the repo's
    .brindle/config.local.json (scope "repo"). Only the repo config's own
    keys, each with a value of its default's type (or null). Scope "shared"
    is the repo's committed .brindle/config.json. ``unset`` (scope "repo" or
    "shared") lists keys to remove from that file, clearing a project's
    override."""
    from brindle import config

    scope = _get(body, "scope", default="user")
    if scope not in ("user", "repo", "shared"):
        raise ServiceError("invalid", "scope must be user, repo or shared")
    repo = _get(body, "repo", required=scope != "user")
    values = _get(body, "values", dict, default={})
    unset = _get(body, "unset", list, default=[])
    if unset and scope == "user":
        raise ServiceError("invalid", "unset needs scope repo or shared")
    if not values and not unset:
        raise ServiceError("invalid", "values is required")
    path = None
    defaults = config.RepoConfig()
    known = {f.name for f in dataclasses.fields(config.RepoConfig)}
    if unknown := sorted((set(values) | set(unset)) - known):
        raise ServiceError("invalid", f"unknown setting(s): {', '.join(unknown)}")
    for key, value in values.items():
        # Coordinator is a nullable boolean: its plan-dependent default is
        # None, which would otherwise let _fits accept values of any type.
        default = False if key == "coordinator" else getattr(defaults, key)
        if not _fits(value, default):
            raise ServiceError("invalid", f"{key} must be a {type(default).__name__}")
    refusal = autopilot.check_refusals([c for c in values.get("checks") or [] if isinstance(c, str)])
    if refusal:
        raise ServiceError("invalid", refusal)
    for key, value in values.items():
        if scope == "user":
            path = config.set_user(key, value)
        elif scope == "shared":
            path = config.set_repo(repo, key, value)
        else:
            path = config.set_local(repo, key, value)
    for key in unset:
        path = config.unset_repo(repo, key) if scope == "shared" else config.unset_local(repo, key)
    return {"updated": sorted({*values, *unset}), "path": str(path)}


# -- knowledge sources (brindle kb add / sync / remove) -----------------------------


def _kb_source(db: DB, params: dict, ref: str) -> tuple[str, str, str]:
    """(repo, repo key, source id) for a source named by id, prefix or folder."""
    from brindle import kb

    repo = params.get("repo")
    if not repo:
        raise ServiceError("invalid", "repo is required")
    key = knowledge.repo_key(repo)
    try:
        return repo, key, kb.find_source(db, key, ref)
    except KeyError:
        raise ServiceError("not_found", f"no such source: {ref}", 404) from None


_kb_syncing: dict[str, Job] = {}
_kb_sync_lock = threading.Lock()


def _kb_sync_job(kind: str, repo: str, source_id: str) -> Job:
    """The source's indexing job; one already running for it is returned
    instead of a second, so two indexers never overlap."""
    from brindle import codemap, kb

    with _kb_sync_lock:
        if source_id in _kb_syncing:
            return _kb_syncing[source_id]
        _kb_syncing[source_id] = job = Job(secrets.token_hex(8), kind)

    def work(db: DB, job: Job) -> Any:
        try:
            return kb.sync(db, source_id, codemap.graph_path(repo), repo)
        except ValueError as e:
            raise ServiceError("invalid", str(e)) from None
        finally:
            with _kb_sync_lock:
                _kb_syncing.pop(source_id, None)

    return start_job(kind, work, job=job, source=source_id, repo_root=repo)


def add_kb_source(db: DB, params: dict, body: Body) -> Any:
    """Add a folder as a source and index it in the background."""
    from pathlib import Path

    from brindle import kb

    repo = params.get("repo")
    if not repo:
        raise ServiceError("invalid", "repo is required")
    path = _get(body, "path", required=True)
    if not Path(path).expanduser().is_dir():
        raise ServiceError("invalid", f"not a folder: {path}")
    private = _get(body, "private", bool, default=False)
    source_id = kb.add_source(db, knowledge.repo_key(repo), kb.FOLDER, path,
                              visibility="personal" if private else "repo")
    return _kb_sync_job("kb.add", repo, source_id)


def sync_kb_source(db: DB, params: dict, body: Body) -> Any:
    repo, _, source_id = _kb_source(db, params, params["id"])
    return _kb_sync_job("kb.sync", repo, source_id)


def remove_kb_source(db: DB, params: dict, body: Body) -> Any:
    from brindle import kb

    _, _, source_id = _kb_source(db, params, params["id"])
    kb.remove_source(db, source_id)
    return {"removed": source_id}


def kb_library(db: DB, params: dict, body: Body) -> Any:
    """Add an imported folder to the personal library. With ``dry_run`` true,
    only list the files that would go and the ones skipped (and a ``token``
    for that list); nothing is sent. Otherwise upload exactly the listed
    files, or answer ``changed`` with a fresh list when the folder differs."""
    from brindle.pro import analysis_imports as imports

    repo, _, source_id = _kb_source(db, params, params["id"])
    try:
        if _get(body, "dry_run", bool, default=False):
            return imports.dry_run(db, source_id)
        return imports.add_to_library(db, source_id, repo, _get(body, "token", required=True))
    except imports.ImportUploadOff as e:
        raise ServiceError("not_allowed", str(e), 403) from e
    except imports.ManifestChanged as e:   # not uploaded: confirm the fresh list
        return {"changed": True, **e.plan}
    except imports.UploadFailed as e:
        raise ServiceError("upstream", str(e), 502) from e
    except imports.Busy as e:
        raise ServiceError("busy", "this folder is being uploaded or removed already", 409) from e
    except ValueError as e:
        raise ServiceError("invalid", str(e)) from e


def unlibrary_kb_source(db: DB, params: dict, body: Body) -> Any:
    """Remove an imported folder's docs from the library (the folder stays)."""
    from brindle.pro import analysis_imports as imports

    _, _, source_id = _kb_source(db, params, params["id"])
    try:
        return imports.remove_from_library(db, source_id)
    except imports.Busy as e:
        raise ServiceError("busy", "this folder is being uploaded or removed already", 409) from e
    except (RuntimeError, ValueError) as e:
        raise ServiceError("upstream", str(e), 502) from e


PERMISSION_MODES = ("default", "auto")


def patch_user_settings(db: DB, params: dict, body: Body) -> Any:
    """``visuals`` ("on" or "off", offers only), ``claude_permission_mode`` ("default" or "auto"),
    ``opencode_permission_mode`` ("ask", "auto" or "autonomous"), ``quota_switch``
    ("ask" or "auto"), ``definition_review`` ("on" or "off": whether a saved agent's
    instructions go to Claude Haiku for review), ``paused_session_retention``
    ("7", "30" or "forever") and/or ``login_shell_env``
    ("on" or "off": the login shell's proxy and certificate settings for launched CLIs;
    "off" applies to the next launch, "on" from the next daemon start) into
    ~/.brindle/config.json; its other keys are kept."""
    from brindle import config, provider_updates
    from brindle.provider_switch import quota_switch

    allowed = {"visuals": ("on", "off"), "visuals_enabled": ("on", "off"), "login_shell_env": ("on", "off"),
               "quota_switch": ("ask", "auto"), "definition_review": ("on", "off"),
               "paused_session_retention": config.PAUSED_SESSION_RETENTION,
               "claude_permission_mode": PERMISSION_MODES,
               "opencode_permission_mode": config.OPENCODE_PERMISSION_MODES,
               provider_updates.SETTING: provider_updates.MODES}
    changes = {key: _get(body, key) for key in allowed if body.get(key) is not None}
    if not changes:
        raise ServiceError("invalid", f"one of {', '.join(allowed)} is required")
    for key, mode in changes.items():
        if mode not in allowed[key]:
            raise ServiceError("invalid", f"{key} must be one of: {', '.join(allowed[key])}")
    if (provider_updates.SETTING in changes
            and provider_updates.setting_fields(refresh=True)["provider_cli_updates_locked"]):
        raise ServiceError("forbidden", "Your organization manages provider CLI updates.", 403)
    for key, mode in changes.items():
        config.set_user(key, mode)
    if provider_updates.SETTING in changes:
        bus.publish(db, "inbox.changed")
    if "visuals" in changes or "visuals_enabled" in changes:
        # The setting applies to every repo; scoped feeds need their own row.
        bus.publish(db, "visual.offers_setting")
        for row in db.conn.execute("SELECT DISTINCT repo_root FROM workspaces"):
            bus.publish(db, "visual.offers_setting", repo_root=row["repo_root"])
    return {"visuals": config.visuals_setting(), "claude_permission_mode": config.claude_permission_mode(),
            "quota_switch": quota_switch(),
            "opencode_permission_mode": config.opencode_permission_mode(),
            "visuals_enabled": "on" if config.visuals_enabled_setting() else "off",
            "login_shell_env": "on" if config.login_shell_env_setting() else "off",
            "definition_review": config.definition_review_setting(),
            "paused_session_retention": config.paused_session_retention(),
            **provider_updates.setting_fields()}


def put_agents_doctor(db: DB, params: dict, body: Body) -> Any:
    from pydantic import ValidationError

    from brindle import doctor
    from brindle.service.dto import AgentDoctorFindingDTO

    repo = params.get("repo")
    if not repo:
        raise ServiceError("invalid", "repo is required", 400)
    try:
        finding = AgentDoctorFindingDTO.model_validate(body, strict=True)
    except ValidationError:
        raise ServiceError("invalid", "Send the finding to acknowledge", 400) from None
    return doctor.agent_findings(db, repo, user_only=params.get("scope") == "user", keep=finding).to_json()


def dismiss_routing_migration(db: DB, params: dict, body: Body) -> Any:
    """Keep the "What's changed" notice closed for this person, in every repo;
    ``dismissed: false`` brings it back (Undo)."""
    from brindle import config
    from brindle.service.routing import MIGRATION_DISMISSED

    dismissed = _get(body, "dismissed", bool) is not False
    config.set_user(MIGRATION_DISMISSED, dismissed)
    return {"dismissed": dismissed}


@agents.reading_launch_environment()
def put_routing_rule(db: DB, params: dict, body: Body) -> Any:
    """Set one scoped rule, or drop that scope's override with a null rule.
    ``base``: the rule in effect for this scope when the caller made the change
    ({} for none); if it has changed since, nothing is written (409).
    ``undo``: the rule is one saved before, so its models needn't be able to run now.
    ``restore``: for Undo, the ``was`` the save answered: once no rule is left in
    this scope, its setting is off or unset again, as it was before that save."""
    from brindle import config, keystore, profiles
    from brindle.pro import license
    from brindle.service.dto import RoutingRuleUpdateDTO
    from brindle.service.routing import RoutingPolicy, RoutingPreview

    repo = _get(body, "repo", required=True)
    if not repo.strip():
        raise ServiceError("invalid", "repo is required")
    scope = _get(body, "scope", default="local")
    size = params["size"]
    if "rule" not in body:
        raise ServiceError("invalid", "rule is required")
    rule = _get(body, "rule", dict)
    base = _get(body, "base", dict)
    undo = _get(body, "undo", bool, False)
    restore = _get(body, "restore")
    if restore not in (None, "off", "unset"):
        raise ServiceError("invalid", "restore must be off or unset")
    workspace = db.workspace_by_path(repo)
    if workspace:
        repo = workspace.repo_root
    updates = {"user": config.update_user, "local": functools.partial(config.update_local, repo),
               "repo": functools.partial(config.update_repo, repo)}
    if scope not in updates:
        raise ServiceError("invalid", "scope must be user, local or repo")
    layers = {"user_only": scope == "user", "include_local": scope != "repo"}
    with profiles.reading(), license.reading(), keystore.reading():
        cfg = config.load_repo_config(repo, **layers)
        policy = RoutingPolicy.load(repo, user_library=scope == "user", workspace=workspace)
        if policy.access.error:
            raise ServiceError("forbidden", policy.access.error, 403)
        try:
            RoutingPreview(db, cfg, policy, workspace).validate(size, rule or {}, undo=undo)
        except ValueError as exc:
            raise ServiceError("invalid", str(exc)) from None

    previous = was = None

    def save(value):
        nonlocal previous, was
        if base is not None:
            # Read under the writer lock, as the rows the caller saw were computed.
            current = config.load_repo_config(repo, **layers).routing_rules
            if (current.get(size, {}) if current else {}) != base:
                raise ServiceError("conflict", "This rule has changed since, so nothing was saved. Open it again to see the newer one.", 409)
        was = "off" if value is False else "unset" if value is None else None
        rules = dict(value) if isinstance(value, dict) else {}
        previous = rules.get(size)
        if rule is None:
            if size not in rules:
                return config.KEEP_SETTING
            del rules[size]
            if restore and not rules:
                return False if restore == "off" else config.DROP_SETTING
            return rules
        return {**rules, size: rule}

    updates[scope]("routing_rules", save)
    return RoutingRuleUpdateDTO(previous=previous, was=was).to_json()


def put_debug(db: DB, params: dict, body: Body) -> Any:
    """``enabled``: turn debug logs on (403 unless the account is brindle staff) or off."""
    from brindle import debuglog

    on = _get(body, "enabled", bool, required=True)
    try:
        return debuglog.set_enabled(on)
    except PermissionError as e:
        raise ServiceError("forbidden", str(e), 403) from None


def post_debug_log(db: DB, params: dict, body: Body) -> Any:
    """One of the app's own events into the debug log (written only while it is on);
    ``app_version`` (optional) is the app's version for the uploads."""
    from brindle import debuglog

    debuglog.note_app_version(_get(body, "app_version"))
    recorded = debuglog.record(_get(body, "source", required=True), _get(body, "level", default="info"),
                               _get(body, "message", required=True), body.get("detail"))
    return {"recorded": recorded}


# Held from checking a pin's ``base`` until the change is written: a pin spans several settings.
_ROUTING_WRITE = threading.Lock()


def put_routing(db: DB, params: dict, body: Body) -> Any:
    """:func:`_put_routing`, one at a time. ``base`` (agent -> job size, or the role's
    name for its older pin -> the order it had, null for none): the pins the caller
    is changing; if one has changed since, nothing is written (409)."""
    with _ROUTING_WRITE:
        _check_pins(body)
        return _put_routing(db, params, body)


def _check_pins(body: Body) -> None:
    from brindle import config, profiles
    from brindle.service.routing import pins_in_scope

    base = _get(body, "base", dict)
    repo, scope = _get(body, "repo", required=True), _get(body, "scope", required=True)
    if not base or scope not in config.scope_paths(repo):
        return
    library = None if scope == "user" else repo
    for agent, seen in base.items():
        if not isinstance(seen, dict):
            raise ServiceError("invalid", f"{agent}: base must map sizes to the order seen")
        now = pins_in_scope(repo, scope, agent)
        change = (_get(body, "agents", dict) or {}).get(agent)
        models = change.get("models") if isinstance(change, dict) else None
        clearing = isinstance(models, dict) and not any(models.values())
        for size, order in seen.items():
            if order is None:
                names = None
            elif isinstance(order, dict) and isinstance(order.get("model"), str):
                # A role's older pin is one model; its backups are the role's, pinned or not.
                backups = [] if size == agent else order.get("fallbacks") or []
                names = list(dict.fromkeys(profiles.current_name(n, library) for n in (order["model"], *backups)))
            else:
                raise ServiceError("invalid", f"{agent} {size}: base must be the order seen, or null")
            if clearing and size == agent and size not in now and not any(v for k, v in seen.items() if k != agent):
                continue    # clearing an older pin that is gone already, with no saved order to lose either
            if (list(dict.fromkeys(now.get(size, []))) or None) != names:
                raise ServiceError("conflict", "This pin has changed since, so nothing was saved. Open it again to see the newer one.", 409)


def _put_routing(db: DB, params: dict, body: Body) -> Any:
    """``tiers`` (tier -> profiles to try, in order), ``reviewer`` and
    ``exclude_providers`` into ~/.brindle/config.json (scope "user"), the
    repo's .brindle/config.local.json ("local") or its shared
    .brindle/config.json ("repo"). Tiers not given keep their value there.
    Each kind also takes ``effort`` and ``instructions`` (null clears), applied
    to whatever runs that kind at launch.
    ``agents`` changes per-size model orders, with null removing a size override
    in the selected scope. A role's whole pin is cleared by the size named
    after it ("reviewer", or all four job sizes; "supervisor"), which also
    removes that scope's ``review_profile`` / ``supervisor_profile``.
    ``clear_orders`` removes saved orders in that scope, by size and setting,
    if they still match the order seen by the caller.
    ``undo``: the pins are ones saved before, so a model no longer there is accepted.
    A profile the org's policy doesn't allow, or any change while the policy
    applies but can't be read, is refused (403)."""
    from brindle import config, profiles, providers
    from brindle.service.routing import (
        RoutingPolicy, legacy_medium_override, merge_agent_model_changes, parse_agent_model_changes,
        saved_picker_order, saved_profile_orders, shadows_legacy_medium,
    )

    repo = _get(body, "repo", required=True)
    scope = _get(body, "scope", required=True)
    setters = {"user": config.set_user, "local": functools.partial(config.set_local, repo),
               "repo": functools.partial(config.set_repo, repo)}
    if scope not in setters:
        raise ServiceError("invalid", "scope must be user, local or repo")
    tiers, reviewer = _get(body, "tiers", dict), _get(body, "reviewer")
    excluded = _get(body, "exclude_providers", list)
    kinds = _get(body, "kinds", dict) or {}
    clear_orders = _get(body, "clear_orders", dict) or {}
    clear_tiers: dict[str, list[str]] = {}
    clear_picks: dict[str, list[str]] = {}
    clear_agents: dict[str, dict[str, list[str]]] = {}
    for size, entries in clear_orders.items():
        if size not in config.WEIGHTS or not isinstance(entries, list):
            raise ServiceError("invalid", "clear_orders must map job sizes to lists of saved settings")
        for entry in entries:
            order = entry.get("order") if isinstance(entry, dict) else None
            if not isinstance(order, list) or not all(isinstance(n, str) for n in order):
                raise ServiceError("invalid", f"{size}: clear_orders requires the observed order")
            setting = entry.get("setting")
            if setting == "routing":
                clear_tiers[size] = order
            elif setting == "picker" and scope == "user":
                clear_picks[size] = order
            elif setting == "agent_models" and isinstance(entry.get("agent"), str) and entry["agent"]:
                clear_agents.setdefault(entry["agent"], {})[size] = order
            else:
                raise ServiceError("invalid", f"{size}: invalid saved order for {scope} scope")
    lock_changes: dict[str, bool] = {}
    keep_orders: dict[str, list[str]] = {}
    overrides: dict[str, dict[str, str | None]] = {}    # kind -> effort / instructions (None clears)
    extra: dict[str, Any] = {}      # supervisor and reviewer settings the kinds ask for
    # A user-scope change builds on the person's own lists and library, never this repo's.
    cfg = config.load_repo_config(repo, user_only=scope == "user")
    for kind, spec in kinds.items():
        if kind not in config.ROUTING_KINDS or not isinstance(spec, dict):
            raise ServiceError("invalid", f"kind must be one of {', '.join(config.ROUTING_KINDS)}, not {kind!r}")
        model, fallbacks, locked = spec.get("model"), spec.get("fallbacks"), spec.get("locked")
        if "keep_order" in spec:
            if (spec["keep_order"] is not True or scope != "user" or kind not in config.WEIGHTS
                    or any(value is not None for value in (model, fallbacks, locked))):
                raise ServiceError("invalid", f"{kind}: keep_order requires a job size in user scope and no model, fallbacks or lock changes")
            lock_changes[kind] = True
            if not saved_picker_order(config.user_settings().get(f"routing_{kind}")):
                keep_orders[kind] = cfg.routing[kind]
        for key in config.KIND_OVERRIDE_FIELDS:
            if key not in spec:
                continue
            value = spec[key]
            if value is not None and not (isinstance(value, str) and value.strip()):
                raise ServiceError("invalid", f"{kind}: {key} must be text, or null to clear it")
            if key == "effort" and value is not None and value not in config.EFFORTS:
                raise ServiceError("invalid", f"{kind}: effort must be one of {', '.join(config.EFFORTS)}")
            overrides.setdefault(kind, {})[key] = value
        if locked is not None:
            if not isinstance(locked, bool):
                raise ServiceError("invalid", f"{kind}: locked must be true or false")
            lock_changes[kind] = locked
        elif model is not None or fallbacks is not None:
            lock_changes[kind] = True   # the owner just chose it: learning must not undo that
        if model is not None and not (isinstance(model, str) and model):
            raise ServiceError("invalid", f"{kind}: model must be a name")
        if fallbacks is not None and (not isinstance(fallbacks, list) or not all(isinstance(n, str) for n in fallbacks)):
            raise ServiceError("invalid", f"{kind}: fallbacks must be a list of profile names")
        if kind in config.WEIGHTS and (model is not None or fallbacks is not None):
            old = cfg.routing[kind]
            names = [model if model is not None else old[0] if old else None,
                     *(fallbacks if fallbacks is not None else old[1:])]
            tiers = {**(tiers or {}), kind: [n for n in dict.fromkeys(names) if n]}
        elif kind == "reviewer":
            if fallbacks is not None:
                extra["reviewer_fallbacks"] = list(dict.fromkeys(fallbacks))
        elif kind == "supervisor":
            if model is not None:
                extra["supervisor_profile"] = model
            if fallbacks is not None:
                extra["supervisor_fallbacks"] = list(dict.fromkeys(fallbacks))
    profile_root = None if scope == "user" else repo
    by_name = {p.name: p for p in profiles.list_profiles(profile_root)}
    known = set(by_name)
    agent_changes = parse_agent_model_changes(_get(body, "agents", dict) or {}, known, profile_root)
    if cfg.review_profile and any(order is not None for order in agent_changes.get("reviewer", {}).values()):
        raise ServiceError("conflict", "Remove the review_profile pin before setting reviewer model overrides", 409)
    # The top-level reviewer field sets the default. The role row edits the active pin.
    reviewer_model = kinds.get("reviewer", {}).get("model")
    if not cfg.review_profile:
        if reviewer_model is not None:
            reviewer = reviewer_model
        reviewer_model = reviewer
    legacy_edits = [(name, model, extra.get(f"{name}_fallbacks")) for name, model in (
        ("reviewer", reviewer_model), ("supervisor", extra.get("supervisor_profile")))]
    legacy_edits = [(name, model, fallbacks) for name, model, fallbacks in legacy_edits
                    if model is not None or fallbacks is not None]
    destination = cfg
    local = {}
    if scope == "repo" and legacy_edits:
        local = config._read_json(config.scope_paths(repo)["local"])
        destination = config.load_repo_config(repo, include_local=False)
    for name, model, fallbacks in legacy_edits:
        pinned = name == "reviewer" and bool(cfg.review_profile)
        old = legacy_medium_override(destination, name, pinned=pinned)
        if not pinned and shadows_legacy_medium(local, name, inherits_medium=old is not None):
            raise ServiceError("conflict", f"Edit {name} in local scope or clear the local Medium override first", 409)
        if old is not None:
            primary = model if model is not None else old[0] if old else None
            names = [primary, *(fallbacks if fallbacks is not None else old[1:])]
            agent_changes.setdefault(name, {}).setdefault("medium", [n for n in dict.fromkeys(names) if n])
            continue
        primary_key = "review_profile" if pinned else "reviewer" if name == "reviewer" else "supervisor_profile"
        for key, value in ((primary_key, model), (f"{name}_fallbacks", fallbacks)):
            if value is not None and key in local:
                raise ServiceError("conflict", f"Edit {key} in local scope or remove its local setting first", 409)
        if pinned and model is not None:
            extra["review_profile"] = model
    named = [reviewer] if reviewer is not None else []
    for value in extra.values():     # supervisor and reviewer choices and fallbacks are profiles too
        named.extend(value if isinstance(value, list) else [value])
    for tier, names in (tiers or {}).items():
        if config.normalize_weight(tier) not in config.WEIGHTS:
            raise ServiceError("invalid", f"tier must be one of {', '.join(config.WEIGHTS)}, not {tier!r}")
        if not isinstance(names, list) or not names or not all(isinstance(n, str) for n in names):
            raise ServiceError("invalid", f"{tier} must be a non-empty list of profile names")
        named.extend(names)
    for sizes in agent_changes.values():
        for names in sizes.values():
            named.extend(names or [])
    resolved = {name: profiles.current_name(name, profile_root) for name in named}
    if not _get(body, "undo", bool, False) and (
            unknown := sorted(name for name, current in resolved.items() if current not in known)):
        raise ServiceError("invalid", f"no such profile(s): {', '.join(unknown)}")
    if excluded is not None and (bad := sorted(set(map(str, excluded)) - set(providers.PROVIDERS))):
        raise ServiceError("invalid", f"no such provider(s): {', '.join(bad)}")
    policy = RoutingPolicy.load(repo, user_library=scope == "user")
    if policy.applies and policy.access.error:
        raise ServiceError("forbidden", f"routing can't be changed now: {policy.access.error}", 403)
    for name in dict.fromkeys(named):
        if resolved[name] in known and (why := policy.refusal(by_name[resolved[name]])):
            raise ServiceError("forbidden", why, 403)
    write, updated = setters[scope], []
    update = {"user": config.update_user, "local": functools.partial(config.update_local, repo),
              "repo": functools.partial(config.update_repo, repo)}[scope]
    if tiers or clear_tiers or keep_orders:
        replacements = {config.normalize_weight(tier): order for tier, order in (tiers or {}).items()}

        def update_tiers(value):
            routing = value if isinstance(value, dict) else {}
            current = saved_profile_orders(routing, profile_root) if clear_tiers or keep_orders else {}
            matching = {size for size, order in clear_tiers.items() if current.get(size) == order}
            snapshots = {size: order for size, order in keep_orders.items() if size not in current}
            changed_sizes = matching | replacements.keys() | snapshots.keys()
            if not changed_sizes:
                return config.KEEP_SETTING
            # Drop aliases for changed sizes, too, so they cannot override a canonical key.
            return {**{k: v for k, v in routing.items() if config.normalize_weight(k) not in changed_sizes},
                    **snapshots, **replacements}

        if scope == "user":
            for size in replacements:
                config.forget_user(f"routing_{size}")   # the picker's pick would win
        path = update("routing", update_tiers)
        updated.append("routing")
    if reviewer is not None:
        path = write("reviewer", reviewer)
        updated.append("reviewer")
    if excluded is not None:
        path = write("exclude_providers", excluded)
        updated.append("exclude_providers")
    if lock_changes:
        # Per kind, so editing one row leaves the others (and what lower scopes lock) as they are.
        mine = config.locked_kinds(config._read_json(config.scope_paths(repo)[scope]).get("routing_locked"))
        path = write("routing_locked", {**mine, **lock_changes})
        updated.append("routing_locked")
    if overrides:
        mine = config.kind_overrides(config._read_json(config.scope_paths(repo)[scope]).get("routing_overrides"))
        for kind, changes in overrides.items():
            merged = {**mine.get(kind, {}), **changes}
            mine[kind] = {k: v for k, v in merged.items() if v is not None}
        path = write("routing_overrides", {k: v for k, v in mine.items() if v})
        updated.append("routing_overrides")
    for key, value in extra.items():
        path = write(key, value)
        updated.append(key)
    for size, order in sorted(clear_picks.items()):
        key = f"routing_{size}"
        config.forget_user(key, matches=lambda value: saved_picker_order(value) == order)
        path = config.user_config_path()
        updated.append(key)
    if agent_changes or clear_agents:
        def update_agents(value):
            stored = value if isinstance(value, dict) else {}
            changes = {name: dict(sizes) for name, sizes in agent_changes.items()}
            for name, sizes in clear_agents.items():
                current = saved_profile_orders(stored.get(name), profile_root)
                for size, order in sizes.items():
                    if current.get(size) == order:
                        changes.setdefault(name, {}).setdefault(size, None)
            return merge_agent_model_changes(stored, changes) if changes else config.KEEP_SETTING

        path = update("agent_models", update_agents)
        updated.append("agent_models")
    # Clearing a whole role also removes the older setting that pins it, or it would stay pinned.
    # Clearing one job size leaves that separate, every-size pin alone.
    every_size = {name: all(agent_changes.get(name, {}).get(size, "kept") is None for size in config.WEIGHTS)
                  for name in ("reviewer", "supervisor")}
    # The supervisor's is also cleared by its own name, as the doctor names it.
    cleared = {**every_size,
               "supervisor": every_size["supervisor"] or "supervisor" in agent_changes.get("supervisor", {})}
    remove ={"user": config.forget_user, "local": functools.partial(config.unset_local, repo),
              "repo": functools.partial(config.unset_repo, repo)}[scope]
    for name, keys in (("reviewer", ("review_profile",)),
                       ("supervisor", ("supervisor_profile", "supervisor_fallbacks"))):
        if not cleared[name]:
            continue
        path = config.scope_paths(repo)[scope]
        mine = config._read_json(path)
        if not (pinned_by := [key for key in keys if key in mine]):
            continue
        for key in pinned_by:
            remove(key)
            updated.append(key)

        def unlock(value, name=name):
            locks = config.locked_kinds(value)
            if name not in locks:
                return config.KEEP_SETTING
            del locks[name]
            return locks

        # The row's lock was the pin's: left behind, it would become an Always rule.
        update("routing_locked", unlock)
    if not updated:
        raise ServiceError("invalid", "give tiers, reviewer, exclude_providers, kinds, agents or clear_orders")
    return {"updated": updated, "path": str(path)}


def _works_like(body: Body) -> str | None:
    role = _get(body, "works_like")
    if role is not None and role not in ("developer", "qa", "reviewer"):
        raise ServiceError("invalid", "works_like must be developer, qa or reviewer")
    return role


def _profile_rules(body: Body, repo: str) -> list[str] | None:
    from brindle import profiles

    rules = _get(body, "rules", list)
    for pack in rules or []:
        if not isinstance(pack, str):
            raise ServiceError("invalid", "rules must be a list of rule pack names")
        try:
            profiles.load_rule_pack(pack, repo)
        except (KeyError, profiles.ProfileError) as e:
            raise ServiceError("invalid", f"rule {pack}: {e}") from e
    return rules


def create_profile(db: DB, params: dict, body: Body) -> Any:
    """Create a personal profile, optionally pinning it to a provider and model."""
    from brindle import config, profiles

    repo = _get(body, "repo", required=True)
    name = _get(body, "name", required=True)
    provider = _get(body, "provider")
    model, effort = _get(body, "model") or None, _get(body, "effort") or None
    description, instructions = _get(body, "description") or "", _get(body, "instructions") or ""
    if not profiles.PROFILE_NAME.fullmatch(name):
        raise ServiceError("invalid", f"name {name!r}: use letters, digits, '-', '_' and '.'")
    target = config.user_profiles_dir() / f"{name}.md"
    if target.exists() or name in profiles.profile_names(repo):
        raise ServiceError("conflict", f"an agent named {name!r} already exists", 409)
    rules = _profile_rules(body, repo) or []
    extends = None
    base_url = None
    if provider is None and model is None:
        if effort is not None:
            raise ServiceError("invalid", "effort requires a provider or model")
        extends = _works_like(body) or "developer"
        provider = "claude"  # The parser's default when the file has only extends.
    else:
        provider = "claude" if provider is None else provider
        base_url = (_get(body, "base_url") or None) if provider == "native" else None
        if base_url is not None and not base_url.isprintable():
            raise ServiceError("invalid", "Invalid model endpoint")
        instructions = instructions or "Describe the role here."
    text = profiles.profile_text(name, description, instructions, extends=extends, provider=provider,
                                 model=model, effort=effort, rules=rules)
    if base_url is not None:
        text = profiles.edit_profile_text(text, {"base_url": base_url}, None)
    try:    # what will load is what was validated, whatever the values held
        written = profiles._parse(text, name)
    except profiles.ProfileError as e:
        raise ServiceError("invalid", str(e)) from e
    if (written.name, written.extends, written.provider, written.model, written.effort, written.rules,
            written.base_url) != (name, extends, provider, model, effort, rules, base_url):
        raise ServiceError("invalid", "a value can't be written to the agent file as given")
    if extends is None:
        _validate_profile_model(repo, written)
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        with open(target, "x", encoding="utf-8") as f:    # a second create of the name loses, not overwrites
            f.write(text)
    except FileExistsError as e:
        raise ServiceError("conflict", f"an agent named {name!r} already exists", 409) from e
    return {"name": name, "path": str(target)}


def _validate_profile_model(repo: str, profile) -> None:
    from urllib.parse import parse_qsl, urlsplit

    from brindle import config, profiles, providers
    from brindle.native import serve
    from brindle.pro import managed_models, team_policy
    from brindle.service.routing import RoutingPolicy

    name, provider, model, effort = profile.name, profile.provider, profile.model, profile.effort
    if provider not in providers.PROVIDERS:
        raise ServiceError("invalid", f"provider must be one of {', '.join(providers.PROVIDERS)}")
    if why := providers.unusable(provider):
        raise ServiceError("invalid", f"{provider} isn't connected: {why}")
    if effort is not None and effort not in config.EFFORTS:
        raise ServiceError("invalid", f"effort must be one of {', '.join(config.EFFORTS)}")
    if model is not None and not model.isprintable():
        raise ServiceError("invalid", "model must be one line of plain text")
    routing = RoutingPolicy.load(repo)
    access = routing.access
    if provider == "native":
        def has_query(base_url: str) -> bool:
            serve.endpoint_hostname(base_url)
            endpoint = urlsplit(base_url)
            if (endpoint.port == 0 or "@" in endpoint.netloc or "#" in base_url
                    or any(key != "api-version" for key, _ in
                           parse_qsl(endpoint.query, keep_blank_values=True))):
                raise ValueError
            return "?" in base_url

        try:
            persisted_query = bool(profile.base_url and has_query(profile.base_url))
            resolved = profiles.launch_profile((profile, False), repo)
            effective = managed_models.apply_profile(routing.managed, resolved)
            effective_query = bool(effective.base_url and has_query(effective.base_url))
            if (persisted_query or effective_query) and (effective.api or "openai").lower() != "azure":
                raise ValueError
            why = routing.refusal(resolved)
        except profiles.ProfileError as e:
            raise ServiceError("invalid", str(e)) from e
        except ValueError:
            raise ServiceError("invalid", "Invalid model endpoint") from None
        if why:
            raise ServiceError("forbidden", why, 403)
        if not effective.model or not effective.base_url:
            raise ServiceError("invalid", "A native profile requires a model and an HTTP(S) endpoint")
        return
    if access.org_id is not None or access.error:
        why = access.error or access.refusal(provider)
        if not why and not access.allows_run(provider, access.launch_model(provider, model)):
            got = access.route_model(provider, model) or "no declared model"
            why = team_policy.model_refusal(access.org_id, access.allowed_models, got,
                                            who=f"profile {name!r}")
        if why:
            raise ServiceError("forbidden", why, 403)


_PROFILE_EDIT = threading.Lock()


def put_profile(db: DB, params: dict, body: Body) -> Any:
    """Edit the role, description, instructions or rules of a personal profile."""
    from brindle import config, disk, profiles

    repo = _get(body, "repo", required=True)
    name = params["name"]
    if not profiles.PROFILE_NAME.fullmatch(name):
        raise ServiceError("invalid", f"invalid profile name {name!r}")
    fields = {}
    if role := _works_like(body):
        fields["extends"] = role
    if (description := _get(body, "description")) is not None:
        fields["description"] = json.dumps(" ".join(description.split()), ensure_ascii=False)
    if (rules := _profile_rules(body, repo)) is not None:
        fields["rules"] = json.dumps(rules, ensure_ascii=False)
    instructions = _get(body, "instructions")
    if not fields and instructions is None:
        raise ServiceError("invalid", "give works_like, description, instructions or rules")
    target = config.user_profiles_dir() / f"{name}.md"
    with _PROFILE_EDIT:
        found = profiles._read_exact(name, None)
        if found is None:
            raise ServiceError("not_found", f"no agent named {name!r}", 404)
        if found[1] != str(target) or name in profiles.builtin_names():
            raise ServiceError("forbidden", f"agent {name!r} isn't a personal profile", 403)
        try:
            text = profiles.edit_profile_text(found[0], fields, instructions)
        except profiles.ProfileError as e:
            raise ServiceError("invalid", str(e)) from e
        disk._replace(target, lambda out: out.write(text.encode("utf-8")), stat.S_IMODE(target.stat().st_mode))
    return {"name": name, "path": str(target)}


def _definition(body: Body) -> agents.Definition:
    given = _get(body, "definition", dict, required=True)
    return agents.Definition(_get(given, "name", required=True), _get(given, "description") or "",
                             _get(given, "role", required=True), _get(given, "instructions") or "",
                             _get(given, "model"))


def preview_definition(db: DB, params: dict, body: Body) -> Any:
    """The draft a Markdown file makes; an unusable file says what to correct."""
    preview = agents.preview_markdown(_get(body, "repo", required=True), _get(body, "text", required=True),
                                      update=_get(body, "update"))
    return DefinitionPreviewDTO(draft=DefinitionDTO(**vars(preview.draft))).to_json()


def export_definition(db: DB, params: dict, body: Body) -> Any:
    return DefinitionMarkdownDTO(markdown=agents.export_markdown(_definition(body))).to_json()


def definition_suggestions(db: DB, params: dict, body: Body) -> Any:
    """Optional wording advice on a draft, beside what its role already says."""
    from brindle import profiles

    repo, draft = _get(body, "repo", required=True), _definition(body)
    found = agents.suggestions(draft, inherited=profiles.load_profile(draft.role, repo).prompt)
    return DefinitionSuggestionsDTO(suggestions=[
        DefinitionSuggestionDTO(**vars(s), key=s.key) for s in found]).to_json()


def put_definition(db: DB, params: dict, body: Body) -> Any:
    """Review a personal agent's definition and, on approval, save it."""
    repo, draft = _get(body, "repo", required=True), _definition(body)
    if draft.name != params["name"]:
        raise ServiceError("invalid", "the definition's name must match the path")
    given = _get(body, "dispositions", list) or []
    if not all(isinstance(d, dict) for d in given):
        raise ServiceError("invalid", "dispositions must be a list of objects")
    dispositions = tuple(agents.Disposition(*(_get(d, key, required=True)
                                              for key in ("field", "category", "key", "choice"))) for d in given)
    result = agents.save_definition(repo, draft, expected_version=_get(body, "expected_version"),
                                    source=_get(body, "source", required=True),
                                    accept_warning=_get(body, "accept_warning", bool) is True,
                                    dispositions=dispositions, rules=_profile_rules(body, repo),
                                    restore=_get(body, "restore"))
    return DefinitionResultDTO(verdict=result.verdict, saved=result.saved, guidance=result.guidance,
                               record=result.record, version=result.version,
                               overridable=result.overridable, previous=result.previous,
                               asks_review_choice=result.finding == "review_choice").to_json()


def delete_definition(db: DB, params: dict, body: Body) -> Any:
    """Remove a personal agent; built-in, team and organization agents are refused."""
    return DefinitionRemovedDTO(previous=agents.remove_definition(
        _get(body, "repo", required=True), params["name"],
        expected_version=_get(body, "expected_version", required=True))).to_json()


def change_permissions(db: DB, params: dict, body: Body) -> Any:
    """``op``: allow or deny (``kind``, ``match``, ``match_type``), forget or
    accept (``id``), or reset."""
    from brindle import antigravity
    from brindle import permissions as perms

    op = _get(body, "op", required=True)
    if op in ("allow", "deny"):
        rule = perms.add_rule(_get(body, "kind", required=True), _get(body, "match", required=True),
                              op, _get(body, "match_type", default="exact"))
        reply: dict[str, Any] = {"rule": rule.id, "describe": f"{op} {rule.describe()}"}
    elif op in ("forget", "accept"):
        rule_id = _get(body, "id", required=True)
        got = perms.forget(rule_id) if op == "forget" else perms.accept(rule_id)
        if got is None:
            raise ServiceError("not_found", f"no rule or suggestion {rule_id} of yours", 404)
        reply = {"rule": rule_id, "describe": got if isinstance(got, str) else f"allow {got.describe()}"}
    elif op == "reset":
        perms.reset()
        reply = {"reset": True}
    else:
        raise ServiceError("invalid", "op must be allow, deny, forget, accept or reset")
    antigravity.resync_permissions()
    return reply


def _policy_changed() -> None:
    from brindle import antigravity

    antigravity.resync_permissions()


def _invalid(e: ValueError) -> ServiceError:
    return ServiceError("invalid", str(e))


def set_permission_preset(db: DB, params: dict, body: Body) -> Any:
    """PUT /permissions/preset {preset}: seed the store from that preset (its
    rules replace the preset's earlier ones; the person's own and learned rules
    stay), record the choice and turn the policy on (permissions.choose_preset;
    a "permission_policy": "off" the person set stays). Answers the whole policy."""
    from brindle import permissions as perms
    from brindle.service import permissions as svc

    try:
        store = perms.choose_preset(_get(body, "preset", required=True))
    except ValueError as e:
        raise _invalid(e) from e
    _policy_changed()
    return svc.policy_dto(store).to_json()


def patch_permissions(db: DB, params: dict, body: Body) -> Any:
    """PATCH /permissions {unmatched}: what a request no rule covers does (ask, allow or deny)."""
    from brindle import permissions as perms
    from brindle.service import permissions as svc

    try:
        perms.set_unmatched(_get(body, "unmatched", required=True))
    except ValueError as e:
        raise _invalid(e) from e
    _policy_changed()
    return svc.policy_dto().to_json()


def set_permission_groups(db: DB, params: dict, body: Body) -> Any:
    """PUT /permissions/groups {groups: {group: {baseline?, subcategories?}}}:
    change capability group baselines and subcategory answers (the rest stay).
    Answers the whole policy."""
    from brindle import permissions as perms
    from brindle.service import permissions as svc

    try:
        store = perms.set_groups(_get(body, "groups", dict, required=True))
    except ValueError as e:
        raise _invalid(e) from e
    _policy_changed()
    return svc.policy_dto(store).to_json()


def _rule_fields(body: Body) -> dict[str, Any]:
    """The rule fields a body may set (make_rule's), validated for type."""
    out: dict[str, Any] = {}
    for key in ("kind", "match", "match_type", "decision", "label"):
        value = _get(body, key)
        if value is not None:
            out[key] = value
    for key in ("limits",):
        value = _get(body, key, dict)
        if value is not None or key in body:
            out[key] = value
    if "expires" in body:
        out["expires"] = _get(body, "expires", (int, float))
    if "minutes" in body:    # a timed rule: expires this many minutes from now
        minutes = _get(body, "minutes", (int, float))
        out["expires"] = time.time() + minutes * 60 if minutes else None
    return out


def create_permission_rule(db: DB, params: dict, body: Body) -> Any:
    """POST /permissions/rules {kind, match, match_type?, decision, limits?, minutes?|expires?, label?}."""
    from brindle import permissions as perms
    from brindle.service import permissions as svc

    fields = _rule_fields(body)
    for key in ("kind", "match", "decision"):
        if key not in fields:
            raise ServiceError("invalid", f"{key} is required")
    try:
        rule = perms.add_rule(fields.pop("kind"), fields.pop("match"), fields.pop("decision"),
                              fields.pop("match_type", "exact"), **fields)
    except ValueError as e:
        raise _invalid(e) from e
    _policy_changed()
    return svc.rule_dto(rule).to_json()


def update_permission_rule(db: DB, params: dict, body: Body) -> Any:
    """PUT /permissions/rules/{id}: change any of a rule's fields (a preset's rule becomes the person's)."""
    from brindle import permissions as perms
    from brindle.service import permissions as svc

    try:
        rule = perms.update_rule(params["id"], **_rule_fields(body))
    except ValueError as e:
        raise _invalid(e) from e
    if rule is None:
        raise ServiceError("not_found", f"no rule {params['id']}", 404)
    _policy_changed()
    return svc.rule_dto(rule).to_json()


def delete_permission_rule(db: DB, params: dict, body: Body) -> Any:
    from brindle import permissions as perms

    gone = perms.forget(params["id"])
    if gone is None:
        raise ServiceError("not_found", f"no rule {params['id']}", 404)
    _policy_changed()
    return {"deleted": params["id"], "describe": gone}


def add_permission_exception(db: DB, params: dict, body: Body) -> Any:
    """POST /permissions/rules/{id}/exceptions {kind, match, match_type?}: except those requests from the rule."""
    from brindle import permissions as perms
    from brindle.service import permissions as svc

    try:
        rule = perms.add_exclusion(params["id"], _get(body, "kind", required=True), _get(body, "match", required=True),
                                   _get(body, "match_type", default="exact"))
    except ValueError as e:
        raise _invalid(e) from e
    if rule is None:
        raise ServiceError("not_found", f"no rule {params['id']}", 404)
    _policy_changed()
    return svc.rule_dto(rule).to_json()


def _saved_fields(body: Body) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key in ("kind", "pattern", "decision", "scope", "level", "life", "session", "repo", "note"):
        value = _get(body, key)
        if value is not None or key in body:
            out[key] = value
    if "minutes" in body:
        out["minutes"] = _get(body, "minutes", (int, float))
    if "request" in body:
        out["request"] = _get(body, "request", dict)
    return out


def create_saved_action(db: DB, params: dict, body: Body) -> Any:
    """POST /permissions/saved {kind, pattern, decision, scope?, level?, request?, life?, minutes?, session?, repo?, note?}."""
    from brindle import permissions as perms
    from brindle.service import permissions as svc

    fields = _saved_fields(body)
    for key in ("kind", "pattern", "decision"):
        if not fields.get(key):
            raise ServiceError("invalid", f"{key} is required")
    try:
        action = perms.save_action(fields.pop("kind"), fields.pop("pattern"), fields.pop("decision"),
                                   **{k: v for k, v in fields.items() if v is not None})
    except ValueError as e:
        raise _invalid(e) from e
    return svc.saved_dto(action).to_json()


def update_saved_action(db: DB, params: dict, body: Body) -> Any:
    """PUT /permissions/saved/{id}: change its scope, pattern, decision or how long it lasts (a timed one restarts)."""
    from brindle import permissions as perms
    from brindle.service import permissions as svc

    try:
        action = perms.update_saved_action(params["id"], **_saved_fields(body))
    except ValueError as e:
        raise _invalid(e) from e
    if action is None:
        raise ServiceError("not_found", f"no saved action {params['id']}", 404)
    return svc.saved_dto(action).to_json()


def delete_saved_action(db: DB, params: dict, body: Body) -> Any:
    from brindle import permissions as perms

    gone = perms.delete_saved_action(params["id"])
    if gone is None:
        raise ServiceError("not_found", f"no saved action {params['id']}", 404)
    return {"deleted": params["id"]}


def decide_asks(db: DB, params: dict, body: Body) -> Any:
    """POST /permissions/asks/decide {key, scope, mode, minutes?}: one decision
    on an Inbox item (GET /permissions/asks). ``mode``: once | session | timed |
    forever | deny | always-deny; ``scope``: one of the item's scope values."""
    from brindle import permission_grants
    from brindle.service import permissions as svc

    minutes = _get(body, "minutes", (int, float))
    result = permission_grants.decide_group(db, _get(body, "key", required=True), _get(body, "scope", required=True),
                                            _get(body, "mode", required=True), minutes)
    return svc.decision_dto(result).to_json()


def allow_all_asks(db: DB, params: dict, body: Body) -> Any:
    """POST /permissions/asks/allow-all {repo?, forever?}: the stall notice's
    automated fix: allow everything waiting that its own policy permits, one
    grant per item at the general scope where every request's policy allows
    it, an exact grant where only that is permitted."""
    from brindle import permission_grants
    from brindle.service import permissions as svc

    result = permission_grants.allow_all(db, _get(body, "repo"), _get(body, "forever", bool, False))
    return svc.plan_dto(result).to_json()


def unblock_asks(db: DB, params: dict, body: Body) -> Any:
    """POST /permissions/asks/unblock {repo?, forever?}: except the blocked
    requests from the deny rules that block them (a rule for them where
    unmatched actions are denied), then allow them."""
    from brindle import permission_grants
    from brindle.service import permissions as svc

    result = permission_grants.unblock_denied(db, _get(body, "repo"), _get(body, "forever", bool, False))
    _policy_changed()
    return svc.plan_dto(result).to_json()


# -- account ---------------------------------------------------------------------


def _pro_account(out=None):
    from brindle.pro.account import ProAccount

    return ProAccount(out=out or io.StringIO())


def _said(account) -> list[str]:
    return [line for line in account.out.getvalue().splitlines() if line.strip()]


class _SignIn:
    """The brindle Pro sign-in in flight (an ``auth.SignInWatch``). There is
    one at a time: each flow has its own loopback listener and PKCE pair (or
    device code), and each one approved would mint a token set, so a second
    POST must not start another. It keeps what its current phase told the
    person to do (the authorize URL, or the device code's lines), so a request
    that joins it later can be told again. Telling (publishing those lines),
    replaying them and replacing the flow all hold _SIGN_IN_LOCK, so a flow
    replaced tells nothing more: no URL to approve, no code to type."""

    def __init__(self, job: Job, device: bool) -> None:
        self.job, self.by_device = job, device
        self.told: list[dict[str, str]] = []   # the current phase's job.progress payloads
        self.server = None          # its loopback.CallbackServer, once listening
        self.ended = False          # its job finished
        self.replaced = False       # a newer sign-in took its place
        self.committed = False      # it has its tokens: nothing replaces it any more

    def live(self) -> bool:
        return not (self.ended or self.replaced)

    def tell(self, db: DB, payload: dict[str, str], *, phase: bool = False) -> bool:
        """Publish ``payload`` as this job's progress and keep it for a joining
        request (``phase``: it starts a new phase, replacing what was kept).
        False, and nothing published, once the flow was replaced."""
        with _SIGN_IN_LOCK:
            if self.replaced:
                return False
            self.told = [payload] if phase else [*self.told, payload]
            bus.publish(db, "job.progress", job=self.job.id, **payload)
            return True

    def listening(self, server) -> None:
        with _SIGN_IN_LOCK:
            self.server = server

    def device(self) -> None:
        with _SIGN_IN_LOCK:
            self.told = []          # the browser's URL no longer applies

    def cancelled(self) -> bool:
        with _SIGN_IN_LOCK:
            return self.replaced

    def commit(self) -> bool:
        with _SIGN_IN_LOCK:
            if self.replaced:
                return False
            self.committed = True
            self.told = []          # nothing left for the person to do: a joiner opens no browser
            return True

    def end(self) -> None:
        """Replaced by a new sign-in: its listener stops waiting, and it stops at its
        next step (auth.login checks ``cancelled``), its job failing as restarted."""
        with _SIGN_IN_LOCK:
            self.replaced = True
            server = self.server
        if server is not None:
            self._stop(server)

    @staticmethod
    def _stop(server) -> None:
        from brindle.pro import auth, loopback

        server.finish(loopback.CallbackResult(error=auth.RESTARTED))


_SIGN_IN_LOCK = threading.RLock()  # reentrant: a bus subscriber may answer a publication made under it
_SIGN_IN: list[_SignIn] = []        # the one in flight, if any


def account_login(db: DB, params: dict, body: Body) -> Any:
    """Start a sign-in, or answer the one already waiting on the browser: a
    second click, a remounted sign-in screen or another screen's button gets
    its job (and what it said to do, again), not a second flow. ``restart``
    (Try again) ends the one waiting and starts a fresh one, unless the person
    already did their part: then the daemon is only finishing, and a second
    sign-in would throw away one that works."""
    device = _get(body, "device", bool, False)
    restart = _get(body, "restart", bool, False)
    with _SIGN_IN_LOCK:
        cur = _SIGN_IN[0] if _SIGN_IN and _SIGN_IN[0].live() else None
        if cur is not None and (cur.committed or (not restart and cur.by_device == device)):
            for payload in cur.told:   # the caller follows events from its request on: say it again
                bus.publish(db, "job.progress", job=cur.job.id, **payload)
            return cur.job
        flow = _SignIn(Job(secrets.token_hex(8), "account.login"), device)
        _SIGN_IN[:] = [flow]
        if cur is not None:
            cur.end()

    class Told(_Progress):
        def write(self, s: str) -> int:
            for line in s.splitlines():
                if line.strip():
                    flow.tell(self.db, {"text": line})
            return len(s)

    def work(db: DB, job: Job) -> Any:
        def open_url(url: str) -> bool:
            # The app opens it in the system browser; the daemon waits for the callback.
            # A flow replaced meanwhile says nothing: login then stops as restarted.
            return flow.tell(db, {"url": url}, phase=True)

        try:
            _pro_account(Told(db, job)).cmd_login(None, device=device, open_url=open_url, watch=flow)
        finally:
            with _SIGN_IN_LOCK:
                flow.ended = True
                if _SIGN_IN and _SIGN_IN[0] is flow:
                    _SIGN_IN.clear()
        return {"signed_in": True}

    def then() -> None:
        from brindle.daemon import lifecycle
        from brindle.pro import chat_link

        chat_link.recheck_account()
        lifecycle._poll_review_queue()
        lifecycle._poll_team_waits()

    return start_job("account.login", work, job=flow.job, then=then)


def account_changed(db: DB, params: dict, body: Body) -> Any:
    """The stored sign-in changed, and whoever changed it says so: a ``brindle login`` in a terminal
    (``ProAccount.run``), which is not this process. What the daemon holds for the sign-in it last read
    (its Team chat link) reads who is signed in now, not at its next periodic look."""
    from brindle.pro import chat_link

    chat_link.recheck_account()
    return {"ok": True}


def account_logout(db: DB, params: dict, body: Body) -> Any:
    account = _pro_account()
    account.cmd_logout(None)
    return {"messages": _said(account)}


def account_switch_org(db: DB, params: dict, body: Body) -> Any:
    account = _pro_account()
    try:
        account.cmd_org_use(None, _get(body, "org", required=True))
    finally:
        account_changed(db, params, body)
    return {"messages": _said(account)}


def account_org_link(db: DB, params: dict, body: Body) -> Any:
    """A ``brindle://org/<id>`` link (the website's "Switch to <Team> in brindle"):
    switch to that team when it's safe (brindle.pro.team_seat), else say what to
    offer. An org the account isn't in changes nothing."""
    from brindle.pro import auth
    from brindle.service.dto import OrgLinkDTO

    org = _get(body, "org", required=True)
    if not auth.ORG_ID_RE.match(org):
        raise ServiceError("invalid", "org isn't an org id")
    account = _pro_account()
    from brindle.pro import team_seat

    stale = ServiceError("conflict", "The sign-in changed while brindle read your orgs: "
                                     "open the link again.", 409)
    seen, orgs = account.read_orgs(None)
    if not team_seat.still(account.store, seen):
        raise stale       # the list is an earlier sign-in's (or org's): nothing from it is answered
    mine = next((o for o in orgs if o["id"] == org), None)
    if mine is None:
        return OrgLinkDTO(member=False).to_json()
    seat = account.settle_team_seat(account._client(None), "link", target=org, read=(seen, orgs))
    if seat.switched is not None:
        account_changed(db, params, body)
    if seat.stale:
        raise stale
    return OrgLinkDTO(member=True, current=mine["current"] or seat.switched is not None,
                      switched=seat.switched is not None, offer=list(seat.offer)).to_json()


def account_org_invite(db: DB, params: dict, body: Body) -> Any:
    """Invite a member to the organization shown in Settings."""
    from brindle import airgap, redact
    from brindle.daemon.org_settings import _require_identity
    from brindle.pro import auth, credentials, license

    org = _get(body, "org_id", required=True)
    actor = _get(body, "actor_sub", required=True)
    email = _get(body, "email", required=True).strip()
    if not email or not auth.ORG_ID_RE.fullmatch(org):
        raise ServiceError("invalid", "Choose an organization and enter an email address.")
    if airgap.enabled():
        raise ServiceError("airgap", "Invitations are unavailable in air-gap mode.", 403)
    try:
        store = credentials.request_store(pin=True) or credentials.default_store()
        ent = license.current(refresh=False, store=store)
        _require_identity(ent, org, actor)
        if ent.role not in ("owner", "admin"):
            raise ServiceError("forbidden", "Only an organization owner or admin can invite people.", 403)
        client = auth.Client((credentials.request_load(store) or {}).get("base_url"))
        invite = auth.create_invite(client, store, org, email)
    except license.LicenseError as e:
        raise ServiceError("signed_out", "Sign in to brindle to invite a teammate.", 401) from e
    except auth.AuthError as e:
        if e.code == "record_changed":
            raise ServiceError("identity_changed", "Your active account changed; reload these settings.", 409) from e
        if isinstance(e, auth.TransportError) or e.revoked or e.code == "not_logged_in":
            raise
        detail = str(e).removeprefix(f"{e.code}: ")
        # Only a refusal (4xx) passes through: any other status the server gave is not a success here.
        status = getattr(e, "status", None)
        http = 400 if status is None else status if 400 <= status < 500 else 502
        raise ServiceError(e.code, redact.mask(detail), http) from e
    if not invite["invite_code"]:
        raise ServiceError("bad_response", "The account server did not confirm the invitation.", 502)
    if invite.get("email_sent") is True:
        return {"email_sent": True}
    if url := invite.get("join_url"):
        return {"email_sent": False, "join_url": url}
    # No email and no link: the code, shown this once, is the only way in.
    return {"email_sent": False, "join_command": f"brindle account org join {invite['invite_code']}"}


# -- library: brindle Pro, proxied (the reads are in routes_read) ----
# Answers pass through as the server gave them, held in memory only; a file
# reaches disk only on an export to a folder the person picked.

DOC_SCOPES = {"user": "user", "team": "group", "group": "group", "enterprise": "org", "org": "org"}
EXPORT_FORMATS = ("md", "docx", "zip")
EXPORT_DESTINATIONS = ("download", "google_docs", "sharepoint")


def _docs_entitlement(repo: str | None, store=None):
    from brindle import config, keystore
    from brindle.pro import analysis_docs, auth

    if repo:
        config.load_repo_config(repo)        # its air-gap setting applies first
    try:
        return analysis_docs.require_entitlement(store)
    except (RuntimeError, auth.AuthError, keystore.KeychainReadBlocked) as e:
        raise upstream_error(e) from e


def _library_busy(e: BaseException | None) -> ServiceError | None:
    """A local sign-in delay can surface through entitlement or Library errors."""
    from brindle.keystore import KEYCHAIN_UNBLOCK, KeychainReadBlocked
    from brindle.pro.auth import AuthError

    while e is not None:
        if isinstance(e, AuthError) and e.code == "lock_timeout":
            return ServiceError("busy", "Another brindle process is refreshing your sign-in.", 503)
        if isinstance(e, KeychainReadBlocked):
            return ServiceError("busy", KEYCHAIN_UNBLOCK, 503)
        e = e.__cause__
    return None


_LIBRARY_ERRORS = {
    "signed_out": (402, "Sign in to brindle again to use the Library."),
    "airgap": (403, "Air-gap mode is on. The Library is unavailable."),
    "bad_request": (400, "The Library couldn't accept this request."),
    "forbidden": (403, "You don't have permission to do this in the Library."),
    "policy_denied": (403, "Your organization's policy doesn't allow this action."),
    "sign_in_required": (403, "Sign in to brindle to open this link."),
    "sso_required": (403, "Sign in through your organization to open this link."),
    "org_only": (403, "This link is available to members of the organization."),
    "team_only": (403, "This link is available to members of the team."),
    "share_links_off": (403, "Your organization's policy doesn't allow share links."),
    "key_unavailable": (503, "The organization's key for this plan is unavailable."),
    "stale": (409, "This plan has changed. Reload it and try again."),
    403: (403, "You don't have permission to do this in the Library."),
    404: (404, "The Library couldn't find what you requested."),
    409: (409, "The Library couldn't save the change. Reload and try again."),
    429: (429, "The Library is receiving too many requests. Try again in a moment."),
    500: (502, "The Library had a problem. Try again."),
    502: (502, "The Library couldn't complete this request. Try again."),
}
_LIBRARY_SIGN_IN_CODES = {"not_logged_in", "invalid_grant", "invalid_token", "reauth_required", "record_changed"}


def upstream_error(e: BaseException) -> ServiceError:
    """Map Library failures to a safe message and a code the app can act on."""
    from brindle.pro.analysis_docs import NotEntitled, Refused, SignedOut, SignInUnconfirmed, temporary_refusal_status
    from brindle.pro.auth import AuthError, TransportError

    if busy := _library_busy(e):
        return busy
    if network := network_error(e):
        return network
    if isinstance(e, NotEntitled):
        # `sign_in`: signing in may lift it, unlike a plan without the Library.
        lifts = {"sign_in": True} if isinstance(e, (SignedOut, SignInUnconfirmed)) else {}
        return ServiceError("not_entitled", str(e), 402, **lifts)
    if isinstance(e, (Refused, AuthError)):
        code = e.code if e.code and e.code.isidentifier() else None
        if isinstance(e, Refused):
            # The safe words below don't say what happened, so the status and request size go along.
            facts = {"refusal": e.facts}
            if e.status == 401:
                return ServiceError("signed_out", _LIBRARY_ERRORS["signed_out"][1], 402)
            temporary = temporary_refusal_status(e.status, e.code)
            if temporary == 503:
                return ServiceError("key_unavailable", _LIBRARY_ERRORS["key_unavailable"][1], temporary)
            if temporary == 502:
                return ServiceError("upstream", e.firewall_message or "A firewall refused the Library request.", temporary,
                                    **facts)
            if 400 <= e.status < 500:
                _, message = _LIBRARY_ERRORS.get(code, _LIBRARY_ERRORS.get(e.status, _LIBRARY_ERRORS["bad_request"]))
                if e.status == 403 and code not in _LIBRARY_ERRORS and e.reason:
                    # A refusal named here only as "no permission" (a switch off, say): the Library's own why.
                    from brindle import redact

                    message = f"The Library refused this: {redact.mask(e.reason.strip())}"
                return ServiceError(code or "upstream", message, e.status, **facts)
            if e.status < 400:
                _log_unexplained(e)
            status, message = _LIBRARY_ERRORS[500 if e.status >= 500 else 502]
            return ServiceError(code or "upstream", message, status, **facts)
        if e.revoked or code in _LIBRARY_SIGN_IN_CODES:
            code = "signed_out"
        if not isinstance(e, TransportError) or code == "airgap":
            if code not in _LIBRARY_ERRORS:
                _log_unexplained(e)
            status, message = _LIBRARY_ERRORS.get(code, _LIBRARY_ERRORS[502])
            return ServiceError(code or "upstream", message, status)
    _log_unexplained(e)
    return ServiceError("upstream", _LIBRARY_ERRORS[502][1], 502)


def _log_unexplained(e: BaseException) -> None:
    """Say in the daemon log why a Library request got the generic 502 answer:
    each exception's type down the cause chain, with the (masked) message of a
    transport or sign-in error, whose words auth writes itself. Any other
    message may quote the document it was reading (a validation error does), so
    only its type is logged."""
    from brindle import redact
    from brindle.pro.analysis_docs import Refused
    from brindle.pro.auth import AuthError

    chain, seen = [], set()
    while e is not None and id(e) not in seen and len(chain) < 4:
        seen.add(id(e))
        said = f": {redact.mask(str(e))[:300]}" if isinstance(e, AuthError) \
            else f": HTTP {e.status}" if isinstance(e, Refused) else ""
        chain.append(type(e).__name__ + said)
        e = e.__cause__ or (None if e.__suppress_context__ else e.__context__)
    log.warning("Library request failed: %s", " <- ".join(chain))


def docs_org_api(method: str, tail: str, body: dict | None = None, *, repo: str | None = None,
                 admin: bool = False, org_id: str | None = None, actor_sub: str | None = None) -> dict:
    """``/orgs/<org>/analysis-docs/<tail>`` for the verified entitlement's org;
    ``admin`` refuses (403, nothing sent) unless its role is owner or admin.
    ``org_id``: the org the caller read, refused (409, nothing sent) if the
    active one is another, so a form loaded for one org never writes to a second.
    With ``actor_sub``, pin the Library session to this admin through token renewal.
    Permissions beyond that are the Library's to check."""
    from urllib.parse import quote

    ent = _docs_entitlement(repo)
    if org_id is not None and org_id != ent.org_id:
        raise ServiceError("org_changed", "your active organization changed since this was loaded; reload it", 409)
    if actor_sub is not None and actor_sub != ent.sub:
        raise ServiceError("identity_changed", "Your active account changed; reload these settings.", 409)
    if admin and ent.role not in ("owner", "admin"):
        raise ServiceError("forbidden", "only an organization owner or admin can do this", 403)
    pin = {"expected": (ent.org_id, actor_sub)} if actor_sub is not None else {}
    return docs_api(method, f"/orgs/{quote(ent.org_id, safe='')}/analysis-docs/{tail}", body, repo=repo, **pin)


def put_org_settings(db: DB, params: dict, body: Body) -> Any:
    from brindle.daemon.org_settings import save

    return save(body)


def put_doc_destination(db: DB, params: dict, body: Body) -> Any:
    """Connect the team's export destination (``kind``, ``target``, ``credential``; admin only)."""
    payload = {"kind": _get(body, "kind", required=True),
               "target": _get(body, "target", (str, dict), required=True),    # a SharePoint site and folder, or {drive_id, folder_id?}
               "credential": _get(body, "credential", (str, dict), required=True)}    # a service account's JSON, or an app's ids and secret
    return docs_org_api("PUT", "destination", payload, repo=_get(body, "repo"), admin=True)


def delete_doc_destination(db: DB, params: dict, body: Body) -> Any:
    return docs_org_api("DELETE", "destination", repo=_get(body, "repo"), admin=True)


def library_on_this_mac(repo: str | None = None) -> bool:
    """Whether the person's plans are kept on this Mac (local_library.location;
    the server is asked only while their choice is unknown here)."""
    from brindle.pro import analysis_docs, local_library

    _docs_entitlement(repo)
    return local_library.location(fetch=analysis_docs.fetch_switches,
                                  learn=local_library.learn_group) == local_library.LOCAL


def own_scope(repo: str | None = None) -> dict:
    return {"kind": "user", "id": _docs_entitlement(repo).sub}


def doc_switches(repo: str | None = None) -> dict:
    """``{"switches": [{name, on, choice, locked, org}]}``: the person's own
    switches (analysis_docs.switch_states). 402 when not entitled, 502 when
    the server refuses or can't be read."""
    from brindle import keystore
    from brindle.pro import analysis_docs, auth

    _docs_entitlement(repo)
    try:
        return {"switches": analysis_docs.switch_states()}
    except (RuntimeError, auth.AuthError, keystore.KeychainReadBlocked) as e:
        raise upstream_error(e) from e


def put_doc_switch(db: DB, params: dict, body: Body) -> Any:
    """Set one of the person's own switches (``name``, ``on``); 403 when their org enforces it."""
    from brindle import keystore
    from brindle.pro import analysis_docs, analysis_policy, auth

    name, on, repo = _get(body, "name", required=True), _get(body, "on", bool, required=True), _get(body, "repo")
    if name not in analysis_policy.SWITCHES:
        raise ServiceError("invalid", f"name is one of {', '.join(analysis_policy.SWITCHES)}")
    _docs_entitlement(repo)
    try:
        got = analysis_docs.set_switch(on, name=name)
    except analysis_docs.Locked as e:
        raise ServiceError("forbidden", str(e), 403) from e
    except (RuntimeError, auth.AuthError, keystore.KeychainReadBlocked) as e:
        raise upstream_error(e) from e
    moved = {k: got[k] for k in ("moved", "left") if k in got} if name == "store" and isinstance(got, dict) else {}
    return {**doc_switches(repo), **moved}


def put_doc_format(db: DB, params: dict, body: Body) -> Any:
    """Replace what one level (``level``: org, team:<id> or a level of the
    org's structure) of Settings › Doc format sets with ``format``
    (brindle.doc_templates); ``version``: the one the GET gave, so an org's
    format changed meanwhile is refused. Returns the GET's view."""
    from brindle import doc_templates

    level = _get(body, "level", default=doc_templates.ORG)
    doc_templates.save(level, _get(body, "format", dict, required=True), version=_get(body, "version", int))
    return doc_templates.view(db, level)


def scope_spec(scope: dict) -> str:
    """A server scope as docs_api's ``scope``: user, team:<id> or org:<id>."""
    return "user" if scope["kind"] == "user" else f"{'team' if scope['kind'] == 'group' else 'org'}:{scope['id']}"


def docs_everywhere(path: str, repo: str | None, query: dict[str, str]) -> list[tuple[str, dict]]:
    """GET ``path`` (a list the server answers per scope) in each scope of
    :func:`docs_scopes`: ``(scope, answer)`` for each that came back. A scope that refuses
    (a team without the feature) is skipped if any scope succeeded and
    none failed transiently. A transient failure fails the whole list,
    but a simultaneous denial takes precedence to prevent cached access.
    A scope refused again without answering since (one that always refuses)
    is no new denial: it is skipped whenever another scope answered or
    failed transiently, so it neither masks nor outranks them."""
    from concurrent.futures import ThreadPoolExecutor
    from contextvars import copy_context

    from brindle.daemon.library_listings import covering

    def ask(spec: str) -> tuple[Any, ServiceError | None, bool]:
        from brindle.daemon.library_listings import denied_scope

        try:
            return docs_api("GET", path, repo=repo, query=query, scope=spec), None, False
        except ServiceError as e:
            known = not refused_for_now(e) and not denied_scope(spec, e)
            return None, e, known

    specs = list(dict.fromkeys(scope_spec(s) for s in docs_scopes(repo)))
    covering(specs)
    # One server round trip per scope: all at once, not one after another (answers kept in scope order).
    with ThreadPoolExecutor(max_workers=min(8, max(1, len(specs)))) as pool:
        pending = [pool.submit(copy_context().run, ask, spec) for spec in specs]
        answers = [future.result() for future in pending]
    got = [(spec, a) for spec, (a, e, _) in zip(specs, answers) if e is None]
    errors = [e for _, e, known in answers if e is not None and not known]
    if not got and not errors:
        errors = [e for _, e, _ in answers if e is not None]   # every scope refuses, as known: still refused
    if errors and (not got or any(refused_for_now(e) for e in errors)):
        raise next((e for e in errors if not refused_for_now(e)), errors[0])
    return got


def refused_for_now(e: ServiceError) -> bool:
    """A Library refusal that says nothing about what the person may read: too many
    requests, or the server or the sign-in not answering just now."""
    return e.http_status == 429 or e.http_status >= 500


def doc_scope(spec: str, sub: str) -> tuple[str, str]:
    """``user`` (the person's own), ``team:<id>`` or ``org:<id>`` as the server's (kind, id)."""
    kind, _, scope_id = spec.partition(":")
    kind = DOC_SCOPES.get(kind, "")
    scope_id = sub if kind == "user" else scope_id
    if not kind or not scope_id:
        raise ServiceError("invalid", "scope is user, team:<id> or org:<id>")
    return kind, scope_id


def _doc_path(params: dict, *rest: str) -> str:
    from urllib.parse import quote

    return "/".join(["/analysis-docs", *(quote(p, safe="") for p in (params["id"], *rest))])


def share_doc(db: DB, params: dict, body: Body) -> Any:
    """Share a doc with ``scope`` (team:<id> or org:<id>; never ``user``). A
    doc kept on this Mac is put on the server first: only that one doc."""
    from brindle import keystore
    from brindle.pro import auth, local_library

    kind, scope_id = doc_scope(_get(body, "scope", required=True), "")
    repo = params.get("repo")
    kept = local_library.get(params["id"])
    if kept is None:
        return docs_api("POST", _doc_path(params, "share"), {"scope": {"kind": kind, "id": scope_id}}, repo=repo)
    _docs_entitlement(repo)
    try:
        server_id = local_library.server_copy(params["id"])
    except (RuntimeError, auth.AuthError, keystore.KeychainReadBlocked) as e:
        raise upstream_error(e) from e
    got = docs_api("POST", _doc_path({"id": server_id}, "share"), {"scope": {"kind": kind, "id": scope_id}},
                   repo=repo)
    shared = [s for s in kept.get("shared") or [] if s != {"kind": kind, "id": scope_id}]
    local_library.update(params["id"], shared=[*shared, {"kind": kind, "id": scope_id}])
    return got


def unshare_doc(db: DB, params: dict, body: Body) -> Any:
    """Stop sharing a doc with ``scope`` (team:<id> or org:<id>). The server
    copy of a doc kept on this Mac goes once it is shared nowhere, while the
    library is on this Mac."""
    from brindle.pro import local_library

    kind, scope_id = doc_scope(_get(body, "scope", required=True), "")
    repo = params.get("repo")
    kept = local_library.get(params["id"])
    if kept is None or not kept.get("server_id"):
        return docs_api("DELETE", _doc_path(params, "share", kind, scope_id), repo=repo)
    server = {"id": kept["server_id"]}
    shared = [s for s in kept.get("shared") or [] if s != {"kind": kind, "id": scope_id}]
    copy_goes = not shared and library_on_this_mac(repo)
    if copy_goes:           # read first: when this fails, nothing has changed
        mine = docs_api("GET", "/analysis-docs", repo=repo, scope="user", query={"archived": "1"}).get("docs") or []
        archived_at = next((d.get("archived_at") for d in mine if d.get("doc_id") == server["id"]), None)
    got = docs_api("DELETE", _doc_path(server, "share", kind, scope_id), repo=repo)
    local_library.update(params["id"], shared=shared)
    if copy_goes:
        local_library.drop_server_copy(params["id"], archived_at,
                                       lambda: docs_api("DELETE", _doc_path(server), repo=repo))
    return got


def _folder_call(body: Body, run: Callable, *, repo: str | None = None) -> Any:
    """Run a pro/library_folders write on the scope named by the body's ``scope``
    (user, team:<id> or org:<id>), through docs_api; bad input is a 400."""
    repo = repo or _get(body, "repo")
    kind, scope_id = doc_scope(_get(body, "scope", required=True), _docs_entitlement(repo).sub)
    try:
        return run(kind, scope_id, lambda m, p, b=None: docs_api(m, p, b, repo=repo))
    except ValueError as e:
        raise ServiceError("invalid", str(e)) from e


def create_library_folder(db: DB, params: dict, body: Body) -> Any:
    """Make a folder in ``scope`` with ``name``, ``visibility`` (private or shared) and ``can_add``,
    for ``repo`` (the repo it belongs to, kept on this machine: see library_folders.remember_repo)."""
    from brindle.pro import library_folders as folders

    def make(kind: str, scope_id: str, api: Callable) -> Any:
        made = folders.create(kind, scope_id, _get(body, "name", required=True), _get(body, "visibility", default="private"),
                              _get(body, "can_add", default="owner"), api=api)
        repo = _get(body, "repo")
        if isinstance(made, dict) and isinstance(made.get("id"), str):
            folders.remember_repo(db, kind, scope_id, made["id"], repo)
            made = dict(made, repo=repo)
        return made

    return _folder_call(body, make)


def move_doc_to_folder(db: DB, params: dict, body: Body) -> Any:
    """Place the design in the ``folder`` (an id) of ``scope``."""
    from brindle.pro import library_folders as folders
    from brindle.pro import local_library

    doc_id = params["id"]
    kept = local_library.get(doc_id)
    server_id = doc_id if kept is None else kept.get("server_id")
    if not server_id:
        raise ServiceError("local_only", "A plan saved only on this device cannot be moved to a Library folder.", 409)
    folder = _get(body, "folder", required=True)

    def move(kind, scope_id, api):
        got = folders.move_doc(server_id, kind, scope_id, folder, api=api)
        if kept is not None:
            local_library.remember_server_folder(doc_id, server_id, {"scope": {"kind": kind, "id": scope_id}, "id": folder})
        return got

    return _folder_call(body, move, repo=params.get("repo"))


def _work_call(params: dict, body: Body, run: Callable) -> Any:
    """Run a pro/work_items function for the signed-in org: ``run(org_id, api, who)``, ``who`` naming the account
    (server and subject) whose cache it may use. A caller that says which org it loaded (``org_id``) is refused
    with 409, before anything is sent, when the active one is another. Bad input is a 400; the Library's or
    tracker's refusal keeps its own 4xx (see upstream_error), anything unreachable a 502."""
    from brindle.pro import auth, credentials

    repo = params.get("repo") or _get(body, "repo")
    ent = _docs_entitlement(repo)
    loaded = params.get("org_id") or _get(body, "org_id")
    if loaded and loaded != ent.org_id:
        raise ServiceError("org_changed", "your active organization changed since this was loaded; reload it", 409)
    who = f"{auth.base_url((credentials.default_store().load() or {}).get('base_url'))}|{ent.sub}"
    try:
        return run(ent.org_id, lambda m, p, b=None: docs_api(m, p, b, repo=repo), who)
    except ValueError as e:
        raise ServiceError("invalid", str(e)) from e


def design_work_items(db: DB, params: dict, body: Body) -> Any:
    """A design's linked items and their states. Fail-soft: the tracker or server unreachable answers the last
    read with ``unreachable`` true (see pro/work_items.items)."""
    from brindle.pro import work_items as wi

    return _work_call(params, body, lambda org, api, who: wi.items(org, params["id"], api=api, who=who))


def create_design_work_items(db: DB, params: dict, body: Body) -> Any:
    """Make items from the design (``kind`` design), one task or every task without one (task), or a passage
    (``section`` and ``quote``)."""
    from brindle.pro import work_items as wi

    return _work_call(params, body, lambda org, api, who: wi.create(
        org, params["id"], _get(body, "kind", required=True), api=api, who=who, task=_get(body, "task"),
        section=_get(body, "section"), quote_text=_get(body, "quote"), title=_get(body, "title")))


def link_design_work_item(db: DB, params: dict, body: Body) -> Any:
    """Link an existing ``item`` (key or pasted link) to the design, or to a ``target`` section or task."""
    from brindle.pro import work_items as wi

    return _work_call(params, body, lambda org, api, who: wi.link(
        org, params["id"], _get(body, "item", required=True), api=api, who=who, tracker=_get(body, "tracker"),
        target=_get(body, "target", dict)))


def unlink_design_work_item(db: DB, params: dict, body: Body) -> Any:
    from brindle.pro import work_items as wi

    return _work_call(params, body, lambda org, api, who: wi.unlink(org, params["id"], params["link_id"], api=api, who=who))


def library_work_items(db: DB, params: dict, body: Body) -> Any:
    """``{"items": {doc_id: {epic, done, total, read_at, stale?}}, "remaining": [doc_id]}`` for the designs in
    ``ids`` (comma separated, at most 50), for the Library list and board: from the cache, reading up to 10 never
    read or out-of-date designs now. ``remaining`` are due a read this call didn't make: ask again with them."""
    from brindle.pro import work_items as wi

    ids = [i for i in (params.get("ids") or "").split(",") if i]
    if len(ids) > 50:
        raise ServiceError("invalid", "ask for at most 50 plans at a time")
    return _work_call(params, body, lambda org, api, who: wi.summaries(org, ids, api=api, who=who, fetch=10))


def tracker_integrations(db: DB, params: dict, body: Body) -> Any:
    """Settings › Integrations: connections and settings (an org admin; the Library checks), and the page
    where an admin signs in to a tracker."""
    from brindle.pro import auth, credentials, work_items as wi

    got = _work_call(params, body, lambda org, api, who: dict(wi.integrations(org, api=api)))
    base = ((credentials.default_store().load() or {}).get("base_url"))
    org = _docs_entitlement(params.get("repo")).org_id
    roots = sorted({ws.repo_root for ws in db.find_workspaces(None)})
    return dict(got, connect_url=wi.connect_url(auth.base_url(base), org), repos=wi.local_repos(roots, org))


def put_tracker_settings(db: DB, params: dict, body: Body) -> Any:
    from brindle.pro import work_items as wi

    return _work_call(params, body, lambda org, api, who: wi.save_settings(
        org, {k: v for k, v in body.items() if k not in ("repo", "org_id")}, api=api))


def check_tracker(db: DB, params: dict, body: Body) -> Any:
    from brindle.pro import work_items as wi

    return _work_call(params, body, lambda org, api, who: wi.check_connection(org, params["tracker"], api=api))


def disconnect_tracker(db: DB, params: dict, body: Body) -> Any:
    from brindle.pro import work_items as wi

    return _work_call(params, body, lambda org, api, who: wi.disconnect(org, params["tracker"], api=api))


def _doc_has_shares(doc: dict) -> bool:
    """A scope other than the owner's means the Library document is shared."""
    owner = doc.get("scope")
    owner_key = (owner.get("kind"), owner.get("id")) if isinstance(owner, dict) else None
    return any(isinstance(scope, dict) and (scope.get("kind"), scope.get("id")) != owner_key
               for scope in doc.get("scopes") or [])


def set_doc_archived(db: DB, doc_id: str, archived: bool, *, repo: str | None = None) -> dict:
    """Archive or restore Library doc ``doc_id`` for this person. The server keeps the archive of a
    doc it has (a doc kept on this Mac: of its server copy). For one it doesn't have, or can't archive,
    this device does: the local plan's archive (plans.archive), or the kept doc's own record.
    Restoring clears them all."""
    from brindle import bus, plans
    from brindle.daemon import routes_read
    from brindle.pro import local_library
    from brindle.pro.analysis_docs import Refused

    kept = local_library.get(doc_id) or local_library.holding(doc_id)      # a team's view names the server copy
    server_id = doc_id if kept is None else kept.get("server_id")

    def local_plan(doc: dict):
        [row] = routes_read._plans_behind(db, [{"doc_id": doc_id, "source": doc.get("source")}])
        return row

    # Both server actions check access themselves, independently of rendering the plan.
    row = local_plan(kept or {}) if kept is not None or not archived else None
    read = False      # whether the server has let us read the doc: a local link alone says nothing about that
    if (not archived and row is None and kept is None
            and db.conn.execute("SELECT 1 FROM plan_archives LIMIT 1").fetchone()):
        # A saved copy can outlive its direct link. Resolve its source before changing either
        # archive. The Library listing still has that source if rendering the full plan fails.
        try:
            doc = docs_api("GET", _doc_path({"id": doc_id}), repo=repo)
        except ServiceError as e:
            if e.http_status == 429 or not refused_for_now(e):    # rate limited: listings would only add to it
                raise
            # A team can be unavailable or deny its listing. Only a readable listing
            # can supply the source, and the server still authorizes the restore.
            for scope in docs_scopes(repo):
                try:
                    listing = docs_api("GET", "/analysis-docs", repo=repo, scope=scope_spec(scope),
                                       query=routes_read.EVERY_DOC)
                except ServiceError as error:
                    if error.http_status == 429 or (error.http_status not in (403, 404) and not refused_for_now(error)):
                        raise
                    continue
                doc = next((d for d in listing.get("docs") or []
                            if isinstance(d, dict) and d.get("doc_id") == doc_id), None)
                if doc is not None:
                    break
            else:
                raise
        row = local_plan(doc)
        read = True
    on_server = False
    if server_id:
        try:
            docs_api("POST", _doc_path({"id": server_id}, "archive" if archived else "unarchive"), repo=repo)
            on_server = True
        except ServiceError as e:
            refused = e.__cause__
            if not (isinstance(refused, Refused) and refused.keeps_no_archive):
                raise
            if kept is None:
                # Confirm readability before treating a missing route as an older server.
                if not read:
                    row = local_plan(docs_api("GET", _doc_path({"id": doc_id}), repo=repo))
                if row is None:      # nothing here to restore or archive instead
                    raise
    here = archived and not on_server
    if row is not None and (here or not archived):
        (plans.archive if archived else plans.unarchive)(db, row["id"])
    if kept is not None:
        local_library.update(kept["doc_id"], archived_at=(kept.get("archived_at") or time.time())
                             if here and row is None else None)
    if on_server or kept is not None:
        routes_read.forget_listings()     # a kept listing has the old answer
        bus.publish(db, "library.plan_archive_changed", doc_id=doc_id)
    return {"doc_id": doc_id, "archived": archived}


def archive_doc(db: DB, params: dict, body: Body) -> Any:
    return set_doc_archived(db, params["id"], True, repo=params.get("repo"))


def unarchive_doc(db: DB, params: dict, body: Body) -> Any:
    return set_doc_archived(db, params["id"], False, repo=params.get("repo"))


def archive_plan(db: DB, params: dict, body: Body) -> Any:
    from brindle import plans

    return plans.archive(db, params["id"])


def unarchive_plan(db: DB, params: dict, body: Body) -> Any:
    from brindle import plans

    return plans.unarchive(db, params["id"])


def delete_kept_plan(db: DB, params: dict, body: Body) -> Any:
    from brindle import plans
    from brindle.pro import local_library

    def delete_library_copy(plan: dict, repo: str, account: str | None) -> None:
        def matches(doc: dict) -> bool:
            source = doc.get("source") or {}
            return (source.get("kind"), source.get("session"), source.get("ref")) == (
                "goal", plan["root_id"], plan["id"])

        linked = plan["library_doc_id"]
        local = {r["doc_id"]: r for r in local_library.records() if matches(r)
                 or (linked is not None and linked in (r["doc_id"], r.get("server_id")))}
        mirrored = {r["server_id"] for r in local.values() if r.get("server_id")}
        remote = {}
        # Earlier approvals and unanswered first saves may have filed a copy before the plan stored its ID.
        save_started = db.conn.execute(
            "SELECT 1 FROM plan_library_saves WHERE plan_id=? AND claimed_at IS NOT NULL", (plan["id"],),
        ).fetchone()
        if account is not None and (linked or mirrored or save_started or (plan["state"] == "approved" and not local)):
            try:
                found = docs_api("GET", "/analysis-docs", repo=repo, scope="user",
                                 query={"session": plan["root_id"], "archived": "1"})
                remote = {d["doc_id"]: d for d in found.get("docs") or [] if matches(d)}
            except ServiceError as e:
                if e.code != "not_entitled":
                    raise
        if any(r.get("shared") for r in local.values()) or any(_doc_has_shares(d) for d in remote.values()):
            raise ServiceError("shared_plan", "This plan is shared. Unshare it first.", 409)

        if linked:
            remote.setdefault(linked, {})
        server_only = [doc_id for doc_id in remote if doc_id not in local and doc_id not in mirrored]
        for doc_id in [*server_only, *local]:
            try:
                delete_doc(db, {"id": doc_id, "repo": repo}, {})
            except ServiceError as e:
                if e.code in ("shared_plan", "doc_shared"):
                    raise ServiceError("shared_plan", "This plan is shared. Unshare it first.", 409) from e
                if e.http_status != 404:
                    raise
                # Authorization to delete the kept plan was checked before looking for its copies.
                if doc_id in local:
                    local_library.remove(doc_id)

    return plans.delete_kept(db, params["id"], delete_library_copy)


def delete_doc(db: DB, params: dict, body: Body) -> Any:
    """Delete a Library doc and its server copy if kept on this Mac.

    Shared docs require ``confirm`` (409 ``shared_plan``). Once deleted,
    release open plans shared through the doc so their reviews can continue
    locally."""
    from brindle.pro import local_library
    from brindle.pro import shared_docs as sd

    repo = params.get("repo")
    kept = local_library.get(params["id"])
    server_id = params["id"] if kept is None else kept.get("server_id")
    ids = [params["id"]]
    if server_id and server_id != params["id"]:
        ids.append(server_id)
    stranded = sd.open_shares_of(db, ids)
    confirm = _get(body, "confirm", bool, default=False)
    if not confirm:
        if stranded:
            names = ", ".join(f"“{s['title']}”" for s in stranded)
            raise ServiceError("shared_plan", f"This plan is being reviewed ({names}). Deleting it from the Library "
                               "stops sharing that plan: it becomes a personal plan again.", 409, plans=stranded)
        shared = bool(kept and kept.get("shared"))
        if not shared and server_id:
            shared = _doc_has_shares(docs_api("GET", _doc_path({"id": server_id}), repo=repo))
        if shared:
            raise ServiceError("shared_plan", "Deleting this document from the Library stops sharing it.", 409)
    # Guard unconfirmed deletes against shares added after the read above.
    query = None if confirm else {"if_unshared": "true"}
    if kept is None:
        got = docs_api("DELETE", _doc_path(params), repo=repo, query=query)
    else:
        if server_id:
            docs_api("DELETE", _doc_path({"id": server_id}), repo=repo, query=query)
        local_library.remove(params["id"])
        got = {"deleted": params["id"]}
    if stranded:
        sd.release_deleted(db, ids)
    return got


def _library_doc_ids(body: Body) -> list[str]:
    ids = _get(body, "ids", list, required=True)
    if len(ids) > 500 or any(not isinstance(doc_id, str) or not doc_id.strip() or doc_id in (".", "..")
                             for doc_id in ids):
        raise ServiceError("invalid", "ids must contain at most 500 valid document IDs")
    return ids


def bulk_docs(db: DB, params: dict, body: Body) -> Any:
    """Apply a Library action independently to each requested doc, in input order."""
    ids = _library_doc_ids(body)
    action = _get(body, "action", required=True)
    run = {"delete": delete_doc, "move": move_doc_to_folder, "share": share_doc, "unshare": unshare_doc}.get(action)
    if run is None:
        raise ServiceError("invalid", "action is delete, move, share or unshare")
    _get(body, "confirm", bool)
    repo = params.get("repo") or _get(body, "repo")

    results = []
    for doc_id in ids:
        try:
            run(db, {**params, "id": doc_id, "repo": repo}, body)
        except Exception as e:  # noqa: BLE001 - a failed document must not stop the batch
            err = from_exception(e)
            if err.code == "internal":
                log.exception("bulk Library action %s failed", action)
            code = "confirm_shared" if action == "delete" and err.code == "shared_plan" else err.code
            results.append({"id": doc_id, "ok": False, "code": code, "error": err.message})
        else:
            results.append({"id": doc_id, "ok": True})
    return {"results": results}


def _export_destination(body: Body) -> str:
    destination = _get(body, "destination", default="download")
    if destination not in EXPORT_DESTINATIONS:
        raise ServiceError("invalid", "destination is download, google_docs or sharepoint")
    return destination


def _doc_export_bytes(params: dict, fmt: str, destination: str) -> bytes:
    from brindle.pro import auth

    got = docs_api("GET", _doc_path(params, "export"), repo=params.get("repo"),
                   query={"format": fmt, "destination": destination})
    text = got.get(auth.TEXT_KEY)
    data = text.encode() if isinstance(text, str) else next(
        (v for v in got.values() if isinstance(v, (bytes, bytearray))), b"")
    if not data:
        raise ServiceError("upstream", "the export came back empty", 502)
    return bytes(data)


def _doc_export_result(name: str, data: bytes, folder: str | None = None) -> dict:
    import base64

    if folder is None:
        return {"filename": name, "content_b64": base64.b64encode(data).decode()}
    folder = Path(folder).expanduser()
    if not folder.is_dir():
        raise ServiceError("invalid", f"not a folder: {folder}")
    (folder / name).write_bytes(data)
    return {"filename": name, "path": str(folder / name)}


def export_doc(db: DB, params: dict, body: Body) -> Any:
    """Export one doc through the Library's rendering and destination policy.
    With ``dir``, write the file there and return its path. Otherwise return
    its filename and base64 content."""
    fmt = _get(body, "format", default="md")
    if fmt not in EXPORT_FORMATS:
        raise ServiceError("invalid", "format is md, docx or zip")
    data = _doc_export_bytes(params, fmt, _export_destination(body))
    name = f"{re.sub(r'[^A-Za-z0-9_-]+', '-', params['id']).strip('-') or 'doc'}.{fmt}"
    return _doc_export_result(name, data, _get(body, "dir"))


def _library_export_name(label: str, fmt: str, used: set[str]) -> str:
    stem = re.sub(r"[^\w -]+", "-", label).strip(" -") or "doc"
    name = f"{stem}.{fmt}"
    number = 2
    while name.casefold() in used:
        name = f"{stem} ({number}).{fmt}"
        number += 1
    used.add(name.casefold())
    return name


def _local_doc_export(kept: dict, fmt: str) -> bytes:
    from zipfile import ZIP_DEFLATED, ZipFile

    files = [(f.get("name") or "doc.md", f["md"]) for f in kept.get("files") or []
             if isinstance(f.get("md"), str) and f["md"]]
    if not files:
        raise ServiceError("invalid", "the plan has no saved text")
    if fmt == "md":
        return "\n\n".join(text for _, text in files).encode()
    buf = io.BytesIO()
    used = set()
    with ZipFile(buf, "w", compression=ZIP_DEFLATED) as archive:
        for name, text in files:
            archive.writestr(_library_export_name(PurePosixPath(name.replace("\\", "/")).stem, "md", used), text)
    return buf.getvalue()


def export_docs(db: DB, params: dict, body: Body) -> Any:
    """Bundle each permitted Library export as a separately named archive entry."""
    from zipfile import ZIP_DEFLATED, ZipFile

    from brindle.pro import local_library

    ids = _library_doc_ids(body)
    fmt = _get(body, "format", required=True)
    if fmt not in ("md", "zip"):
        raise ServiceError("invalid", "format is md or zip")
    destination = _export_destination(body)
    repo = params.get("repo") or _get(body, "repo")

    @functools.cache
    def local_export_denial() -> str | None:
        try:
            policy = docs_org_api("GET", "policy", repo=repo)
        except ServiceError as e:
            return e.code
        if destination not in policy.get("export_destinations", ["download"]):
            return "destination_not_allowed"
        return None

    skipped = []
    used = set()
    buf = io.BytesIO()
    with ZipFile(buf, "w", compression=ZIP_DEFLATED) as archive:
        for doc_id in ids:
            try:
                kept = local_library.get(doc_id)
                server_id = doc_id if kept is None else kept.get("server_id")
                if server_id:
                    doc_params = {"id": server_id, "repo": repo}
                    doc = docs_api("GET", _doc_path(doc_params), repo=repo)
                    data = _doc_export_bytes(doc_params, fmt, destination)
                else:
                    if denied := local_export_denial():
                        skipped.append({"id": doc_id, "code": denied})
                        continue
                    doc = kept
                    data = _local_doc_export(kept, fmt)
            except Exception as e:  # noqa: BLE001 - a failed document must not stop the batch
                err = from_exception(e)
                if err.code == "internal":
                    log.exception("bulk Library export failed")
                skipped.append({"id": doc_id, "code": err.code})
                continue
            title = doc.get("title")
            label = title if isinstance(title, str) and title.strip() else doc_id
            archive.writestr(_library_export_name(label, fmt, used), data)
    return {**_doc_export_result("library.zip", buf.getvalue()), "skipped": skipped}


# -- terminals: the real command in a terminal the app shows -------------------------
# Each answers an ActionTerminalDTO: the pane and tmux server the app's own tmux
# client attaches to, and the id for POST /terminals/{id}/input. While the same
# action is still running, a second press gets its terminal (started False). The person signs in or types the secret there; the daemon never
# automates a sign-in. The app may instead send a key the person typed to
# PUT /v1/keys/{name} (write-only), or a code they pasted to a terminal's input.


def _signing_in_agent(db: DB, provider: str, agent_id: str) -> tuple:
    """The agent an Inbox credentials card's sign-in is for, as its next launch
    would run: ``(agent, workspace, profile, identity, home)``. ``home`` is the
    config home its CLI signs in with: its profile's, else the one stored on it
    (None: not decided yet). The sign-in and its check both take it from here."""
    from brindle import provider_homes

    agent = _agent(db, agent_id)
    if agent.provider != provider:
        raise ServiceError("conflict", f"{agent_id} doesn't run on {provider} any more", 409)
    ws = _workspace(db, agent.workspace_id)
    profile = agents._guarded_profile(agent, ws)
    if profile is None:      # unknown, not ready
        raise ServiceError("not_found", f"no profile {agent.profile!r}", 404)
    identity = agents.launch_identity(agent, ws, profile)
    return agent, ws, profile, identity, identity[0].get(provider_homes.VARIABLE.get(provider, ""), agent.config_home)


def provider_login(db: DB, params: dict, body: Body) -> Any:
    """The provider CLI's own sign-in (``claude auth login``, ``codex login``, ...).
    ``method``: how to sign in, where the CLI has a flag for it (see
    picker.LOGIN_METHODS); its own default otherwise. ``agent``: sign in for
    that agent (an Inbox credentials card's), in the config home it keeps."""
    from brindle import cloud_login, company_login, picker, providers
    from brindle.config import brindle_home
    from brindle.pro.team_policy import CLI_NAMES

    provider = params["provider"]
    if provider not in CLI_NAMES:
        raise ServiceError("invalid", f"provider must be one of {', '.join(CLI_NAMES)}")
    method = _get(body, "method")
    methods = picker.LOGIN_METHODS.get(provider, {})
    if method is not None and method not in methods:
        raise ServiceError("invalid", f"{provider} sign-in methods: {', '.join(methods) or 'none'}")
    repo, profile = _get(body, "repo"), _get(body, "profile")
    if bool(repo) != bool(profile):
        raise ServiceError("invalid", "repo and profile must be supplied together")
    # "Try again" in the app: end the sign-in still running and start a fresh one.
    restart = _get(body, "restart", bool, False)
    agent_id, home, launch = _get(body, "agent"), None, None
    if agent_id is not None:
        agent, ws, _, (identity, _, _), home = _signing_in_agent(db, provider, agent_id)
        launch = agent, ws
    elif repo:
        identity = agents.consent_identity(db, repo, profile, provider, _get(body, "session"))
        if provider == "opencode":
            launch = agents.consent_launch(db, repo, profile, provider, _get(body, "session"))
    else:
        identity = company_login.stored_env() if provider == "claude" else {}
    if ((provider == "claude" and not providers.claude_org_managed()) or
            (provider == "opencode" and identity.get("BRINDLE_CLOUD_ROUTE"))):
        route = cloud_login.provider_from_env({**os.environ, **identity})
        if route in ("bedrock", "vertex", "azure"):
            command = cloud_login.login_command(identity)
            if method or command is None:
                raise ServiceError("invalid", "Refresh this profile's configured cloud credentials directly")
            browser = picker._wsl_browser_env()
            full = {**os.environ, **identity}
            env = {**{k: full[k] for k in cloud_login.IDENTITY_ENV if k in full}, **identity,
                   "BRINDLE_HOME": str(brindle_home()),
                   **({"BROWSER": browser["BROWSER"]} if browser else {})}
            return terminal.open_action(f"login cloud-{cloud_login.action_key(identity)}",
                                        cloud_login.interactive_command(),
                                        env=env, restart=restart)
    from brindle import provider_homes

    browser = picker._wsl_browser_env()      # WSL with no Linux browser: open it in Windows'
    # OpenCode keeps its sign-in in its data folder: that and its config home as the launch's environment has them.
    data: dict[str, str] = {}
    if provider == "opencode" and launch is not None:
        effective = agents.sign_in_environment(*launch)
        home = effective.get("OPENCODE_CONFIG_DIR", home)
        data = {name: effective[name] for name in ("XDG_DATA_HOME", "HOME") if effective.get(name)}
    # The CLI signs in to brindle's config home for it, which brindle uses from then on; an
    # agent's sign-in goes to the home it keeps, in a terminal of its own when that is another.
    own = provider_homes.home(provider)
    kind = f"login {provider}"
    if home is not None and own is not None and home != str(own):
        kind += f" {hashlib.sha256(home.encode()).hexdigest()[:8]}"
    env = {**provider_homes.login_env(provider, home), "BRINDLE_HOME": str(brindle_home()),
           **data, **({"BROWSER": browser["BROWSER"]} if browser else {})}
    if moved := {name: value for name, value in data.items() if value != os.environ.get(name)}:
        kind += f" {hashlib.sha256(json.dumps(moved, sort_keys=True).encode()).hexdigest()[:8]}"
    # The person's own home with no variable naming it: one the tmux server still has would send the login elsewhere.
    unset = [name for name in (provider_homes.VARIABLE.get(provider),) if name and name not in env]
    if data and "XDG_DATA_HOME" not in data:
        unset.append("XDG_DATA_HOME")
    return terminal.open_action(kind, picker.login_terminal_command(provider, method),
                                env=env, restart=restart, unset=unset)


def profile_preflight(db: DB, params: dict, body: Body) -> Any:
    """Explicitly check the launch identity named by a preflight action.

    Unlike the read-only GET probe, this may run the configured cloud CLI.
    The POST uses the same profile and session resolution as sign-in.
    ``agent``: that agent's own next launch instead, in the config home its
    sign-in went to (see provider_login).
    """
    from brindle import provider_homes

    provider = params["provider"]
    if provider not in preflight.PROVIDERS:
        raise ServiceError("invalid", "unknown provider")
    repo, profile = _get(body, "repo", required=True), _get(body, "profile", required=True)
    session, agent_id = _get(body, "session"), _get(body, "agent")
    if agent_id is not None:
        agent, ws, found, identity, home = _signing_in_agent(db, provider, agent_id)
        provider_homes.confirm_login(provider)
        with provider_homes.using(provider, provider_homes.decide(provider) if home is None else home):
            return [i.to_json() for i in agents.launch_blockers(agent, ws, found, identity=identity)]
    identity = agents.consent_identity(db, repo, profile, provider, session)
    launch = {"repo": repo, "profile": profile, **({"session": session} if session else {})}
    return [i.to_json() for i in preflight.check(provider, repo, env=identity, launch=launch)]


def provider_trust(db: DB, params: dict, body: Body) -> Any:
    """The person chose in the app to trust ``repo`` in this provider's CLI
    (a preflight ``trust`` item): recorded where the CLI keeps its answer."""
    repo = _get(body, "repo", required=True)
    if not preflight.trust(params["provider"], repo):
        raise ServiceError("not_stored", f"couldn't record {params['provider']}'s trust for {repo}", 422)
    return {"provider": params["provider"], "repo": repo, "trusted": True}


def _resume_worker_consents(db: DB, item: str, key: str | None,
                            *, task_id: str | None = None, stale_launch: dict[str, str | None] | None = None) -> None:
    from brindle import tasks

    task_ids = tasks.release_worker_consents(db, item, key, task_id=task_id, stale_launch=stale_launch)
    if not task_ids:
        return
    bus.publish(db, "inbox.changed")

    def start_workers() -> None:
        own = DB(db.path)
        try:
            for task_id in task_ids:
                task = own.get_task(task_id)
                if task is not None and task.state == "pending":
                    tasks.start_with_room_now(own, task)
        finally:
            own.conn.close()

    _spawn(start_workers)


def provider_consent(db: DB, params: dict, body: Body) -> Any:
    """The person accepted a preflight ``consent`` item (``id``) in the app:
    brindle records it as the CLI does. Only this route, on the person's own
    confirmation, ever records one."""
    from brindle import provider_homes, tasks

    if _get(body, "accept", bool) is not True:
        raise ServiceError("invalid", "accept must be true: only the person's confirmation records a consent")
    item, repo, profile = _get(body, "id", required=True), _get(body, "repo"), _get(body, "profile")
    key, session = _get(body, "key"), _get(body, "session")
    provider, task_id = params["provider"], _get(body, "task_id")
    try:
        if task_id is not None:
            rows = tasks.worker_consents(db, task_id=task_id)
            consent = json.loads(rows[0]["item"]) if rows else None
            task = db.get_task(task_id) if consent else None
            ws = db.get_workspace(task.caller_ws_id) if task else None
            if (ws is None or consent["provider"] != provider or consent["id"] != item
                    or consent["action"]["body"].get("key") != key):
                raise ServiceError("conflict", "This worker consent has changed. Check the Inbox again.", 409)
            if item == preflight.CLAUDE_ONBOARDING:
                with provider_homes.using(provider, provider_homes.decide(provider)):
                    preflight.record_consent(provider, item, None, key)
            else:
                with tasks.worker_consent_environment(db, task, ws, consent) as env:
                    preflight.record_consent(provider, item, env, key)
        else:
            env = agents.consent_identity(db, repo, profile, provider, session) if repo and profile else None
            preflight.record_consent(provider, item, env, key)
    except preflight.StaleConsent as e:
        stale_launch = None if task_id is not None else {"repo": repo, "profile": profile, "session": session}
        _resume_worker_consents(db, item, key, task_id=task_id, stale_launch=stale_launch)
        raise ServiceError("conflict", str(e), 409) from None
    _resume_worker_consents(db, item, key if item == preflight.CLAUDE_API_KEY else None)
    return {"provider": params["provider"], "id": item, "recorded": True}


# Provider CLIs (brindle.providers_install): found as a terminal would, installed
# on request with the maker's own installer, never uninstalled.


def _known_provider(params: dict) -> str:
    from brindle import providers_install

    provider = params["provider"]
    if provider not in providers_install.PROVIDERS:
        raise ServiceError("invalid", f"provider must be one of {', '.join(providers_install.PROVIDERS)}")
    return provider


def install_provider(db: DB, params: dict, body: Body) -> Any:
    """Run the maker's official install command (202 job): each line it prints
    is a ``job.progress`` ``text``; ``job.done`` carries the provider as GET
    /v1/providers/installed shows it afterwards. A press while one runs gets
    that job back."""
    from brindle import providers_install

    provider = _known_provider(params)
    job = Job(secrets.token_hex(8), "provider.install")
    held = providers_install.claim(provider, job)
    if held is not job:
        return held

    def work(db: DB, job: Job) -> Any:
        try:
            return providers_install.install(
                provider, lambda line: bus.publish(db, "job.progress", job=job.id, provider=provider, text=line))
        except providers_install.InstallError as e:
            raise ServiceError("install_failed", str(e), 422) from None
        finally:
            providers_install.release(provider)

    return start_job("provider.install", work, job=job, provider=provider)


def use_provider_install(db: DB, params: dict, body: Body) -> Any:
    """Run ``path``, one of the installs GET /v1/providers/installed lists,
    when there are several; turns the provider back on."""
    from brindle import providers_install

    provider = _known_provider(params)
    try:
        return providers_install.use(provider, _get(body, "path", required=True))
    except providers_install.InstallError as e:
        raise ServiceError("not_found", str(e), 404) from None


def turn_off_provider(db: DB, params: dict, body: Body) -> Any:
    """Stop using the provider in brindle. Nothing is uninstalled."""
    from brindle import providers_install

    return providers_install.turn_off(_known_provider(params))


def provider_logout(db: DB, params: dict, body: Body) -> Any:
    """Sign brindle's own copy of the provider out (Claude Code, Codex only);
    the person's own CLI login is not touched. Answers the provider's row."""
    from brindle import providers_install

    provider = _known_provider(params)
    if provider not in providers_install.SIGN_OUT:
        raise ServiceError("invalid", f"sign out is offered for {', '.join(providers_install.SIGN_OUT)}")
    try:
        return providers_install.sign_out(provider)
    except providers_install.InstallError as e:
        raise ServiceError("logout_failed", str(e), 422) from None


def put_provider_connection(db: DB, params: dict, body: Body) -> Any:
    """How the provider connects (brindle.connections), into
    ~/.brindle/config.json: ``method`` auto | sign_in | api_key | cloud, and
    for cloud ``cloud`` (the route) and ``settings`` (its non-secret
    variables, e.g. AWS_PROFILE and AWS_REGION). A choice the org's policy
    decides instead is refused (403) with the reason. Answers GET's shape."""
    from brindle import connections
    from brindle.service.dto import ProviderConnectionDTO

    provider, repo = params["provider"], _get(body, "repo")
    try:
        connections.choose(provider, _get(body, "method", required=True), _get(body, "cloud"),
                           _get(body, "settings", dict), repo)
        return ProviderConnectionDTO(**connections.view(provider, repo, db)).to_json()
    except connections.Invalid as e:
        raise ServiceError("invalid", str(e)) from None
    except connections.Refused as e:
        raise ServiceError("forbidden", str(e), 403) from None


def _streamed(db: DB, job: Job):
    """A ``run`` for a cloud CLI's sign-in: no terminal input, its output
    (the URL or device code to confirm in the browser) as ``job.progress``."""
    def run(argv: list[str], env=None, pass_fds=()) -> subprocess.CompletedProcess:
        with spawn.start(argv, env=env, pass_fds=pass_fds, stdin=subprocess.DEVNULL,
                         stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                         start_new_session=True) as proc:
            for line in proc.stdout:
                bus.publish(db, "job.progress", job=job.id, text=line.rstrip("\n"))
        return subprocess.CompletedProcess(argv, proc.returncode)
    return run


def provider_cloud_sign_in(db: DB, params: dict, body: Body) -> Any:
    """The cloud sign-in for the provider's saved cloud route, a first one or
    a renewal, as a job (202): the CLI's output arrives as ``job.progress``,
    and the result says what happened: "signed in", "failed", "waiting" (one
    is already running for this login) or "manual"."""
    from brindle import connections, picker

    provider = params["provider"]
    try:
        connections.sign_in_target(provider)
    except connections.Invalid as e:
        raise ServiceError("invalid", str(e)) from None
    except connections.Refused as e:
        raise ServiceError("forbidden", str(e), 403) from None
    browser = picker._wsl_browser_env()      # WSL with no Linux browser: open it in Windows'

    def work(db: DB, job: Job) -> Any:
        return connections.sign_in(provider, run=_streamed(db, job),
                                   say=lambda text: bus.publish(db, "job.progress", job=job.id, text=text),
                                   extra_env={"BROWSER": browser["BROWSER"]} if browser else None)

    return start_job("provider.cloud_sign_in", work, provider=provider)


def provider_sign_out(db: DB, params: dict, body: Body) -> Any:
    """Sign brindle's own copy of Codex out (providers_install.sign_out; the
    person's own login is not touched), as a job (202), so that an API key
    its ChatGPT login kept out (the connection's ``blocked_by``
    "codex_login") is used. The result is the connection, as GET answers it."""
    from brindle import connections, providers_install
    from brindle.service.dto import ProviderConnectionDTO

    provider, repo = params["provider"], _get(body, "repo")
    if provider != "codex":
        raise ServiceError("invalid", "sign-out is for codex, whose ChatGPT login keeps a key from being used")

    def work(db: DB, job: Job) -> Any:
        try:
            providers_install.sign_out_only(provider)
        except providers_install.InstallError as e:
            raise ServiceError("logout_failed", str(e), 422) from None
        return ProviderConnectionDTO(**connections.view(provider, repo, db)).to_json()

    return start_job("provider.sign_out", work, provider=provider)


def terminal_input(db: DB, params: dict, body: Body) -> Any:
    """Type ``text``, one line the person typed or pasted in the app (a
    sign-in's code), into the action terminal ``id``, then Enter unless
    ``submit`` is false. User-typed input only: nothing brindle or an agent
    makes up goes in here, and agent callers are refused like everywhere.
    Over --tcp the agent check can't run; the token is the only gate."""
    text = _get(body, "text", required=True)
    if not text or len(text) > 4096 or any(ord(c) < 0x20 or ord(c) == 0x7f for c in text):
        raise ServiceError("invalid", "text must be one line of printable characters")
    if not terminal.send_input(params["id"], text, _get(body, "submit", bool, True)):
        raise ServiceError("not_found", f"no running terminal {params['id']}", 404)
    return {"terminal": params["id"], "sent": True}


def shell_terminal(db: DB, params: dict, body: Body) -> Any:
    """The person's own shell (``terminal.shell_command``) in ``cwd``, a new terminal each
    call. ``cwd`` must be an attached repo's root or one of brindle's
    worktrees of it. Not an agent: no hooks, no agent row."""
    cwd = os.path.realpath(_get(body, "cwd", required=True))
    allowed = {os.path.realpath(p) for w in db.find_workspaces() for p in (w.path, w.repo_root)}
    if cwd not in allowed:
        raise ServiceError("invalid", f"{cwd} isn't an attached repo or one of its worktrees")
    return terminal.open_action(terminal.SHELL_KIND, terminal.shell_command(), cwd=cwd, reuse=False)


def close_terminal(db: DB, params: dict, body: Body) -> Any:
    if not terminal.close_action(params["id"]):
        raise ServiceError("not_found", f"no terminal {params['id']}", 404)
    return {"terminal": params["id"], "closed": True}


def put_key(db: DB, params: dict, body: Body) -> Any:
    """Store ``value`` as key ``name``, as ``brindle keys set NAME`` does.
    Write-only: the reply carries the last four characters, never the value,
    and neither the value nor the body is logged or put on the bus. Agent
    callers are refused; over --tcp that check can't run and the token is the only gate."""
    from brindle import keys_cmds, keystore

    name, repo = params["name"], _get(body, "repo")
    value = body.pop("value", None)
    if not isinstance(value, str) or not value.strip():
        raise ServiceError("invalid", "value must be a non-empty string")
    try:
        keys_cmds.store(name, value, repo)
    except keystore.KeyNameError as e:
        raise ServiceError("invalid", str(e)) from None
    except keys_cmds.PolicyDenied as e:
        raise ServiceError("forbidden", str(e), 403) from None
    except keystore.CredentialError as e:
        raise ServiceError("not_stored", str(e), 422) from None
    except Exception:  # noqa: BLE001 - no traceback: its frames held the value
        raise ServiceError("internal", "couldn't store the key", 500) from None
    return {"name": name, "last4": value.strip()[-4:], "set": True}


def delete_key(db: DB, params: dict, body: Body) -> Any:
    """``brindle keys unset NAME``. GEMINI_API_KEY also gives agy back the
    modelProvider brindle replaced for it (connections.key_removed)."""
    from brindle import connections, keys_cmds, keystore

    name = params["name"]
    try:
        keys_cmds.remove(name)
    except keystore.KeyNameError as e:
        raise ServiceError("invalid", str(e)) from None
    except keystore.CredentialError as e:
        raise ServiceError("not_stored", str(e), 422) from None
    connections.key_removed(name)
    return {"name": name, "set": False}


def connect_github(db: DB, params: dict, body: Body) -> Any:
    """Give brindle its own GitHub sign-in (brindle.github_connect): ``route`` "gh"
    copies the GitHub CLI's, "token" takes ``token``, "device" starts GitHub's device
    flow, or with ``device_code`` polls it once (``cancel``: ends it). The reply is the connection (and the
    flow's ``device`` while it isn't done), never the token, which is neither logged
    nor put on the bus. Agent callers are refused, as for every route here."""
    from brindle import github_connect
    from brindle.service.dto import GitHubConnectionDTO

    token = body.pop("token", None)
    device_code = body.pop("device_code", None)
    route = _get(body, "route", required=True)
    try:
        if route == "gh":
            state = github_connect.connect_gh(local=True)
        elif route == "token":
            state = github_connect.connect_token(token, local=True)
        elif route == "device" and device_code is None:
            state = github_connect.device_start(local=True)
        elif route == "device" and isinstance(device_code, str) and body.get("cancel") is True:
            state = github_connect.device_cancel(device_code, local=True)
        elif route == "device":
            interval = body.get("interval")
            if not isinstance(device_code, str) or not isinstance(interval, int):
                raise ServiceError("invalid", "device_code and interval are what the device flow gave")
            state = github_connect.device_poll(device_code, interval, local=True)
        else:
            raise ServiceError("invalid", 'route must be "gh", "token" or "device"')
    except github_connect.ConnectError as e:
        status = {"github_token_invalid": 422, "github_gh_unavailable": 409, "github_device_unavailable": 409,
                  "github_device_expired": 410, "github_device_denied": 409,
                  "github_device_disabled": 409, "github_device_cancelled": 409}.get(e.code, 502)
        raise ServiceError(e.code, str(e), status) from None
    except ServiceError:
        raise
    except Exception:  # noqa: BLE001 - no traceback: its frames held the token
        raise ServiceError("internal", "couldn't connect GitHub", 500) from None
    return GitHubConnectionDTO(**state).to_json()


def disconnect_github(db: DB, params: dict, body: Body) -> Any:
    """Forget brindle's GitHub sign-in; nothing is revoked on GitHub. An error when it
    couldn't be forgotten: the reply never says disconnected of one still in place."""
    from brindle import github_connect
    from brindle.service.dto import GitHubConnectionDTO

    try:
        state = github_connect.disconnect(local=True)
    except github_connect.ConnectError as e:
        raise ServiceError(e.code, str(e), 500) from None
    return GitHubConnectionDTO(**state).to_json()


def github_credential(db: DB, params: dict, body: Body) -> Any:
    """git's credential helper, in another of brindle's processes, passing git's
    question on (github_connect.answer): the daemon holds the token when it is in
    the keychain. The one route here that answers with the token, as git needs it,
    and the one an agent's processes may call, since git in a pane signs in this
    way too: on the Unix socket only (daemon.auth). Its body is never logged."""
    from brindle import github_connect

    action, request = _get(body, "action", default=""), _get(body, "request", default="")
    return {"answer": github_connect.answer(action, request, local=True)}


def github_request(db: DB, params: dict, body: Body) -> Any:
    """A pull request or CI read made with brindle's GitHub sign-in for a process that
    doesn't hold the token, or, with no method, who is connected. On the Unix socket only,
    open to agents' processes as the git helper's route is (daemon.auth): autopilot's checks
    run under them. So it changes nothing: that is github_write's."""
    from brindle import github_connect

    method = _get(body, "method", default="")
    if not method:
        return {"login": github_connect.login()}
    if method != "GET":
        raise ServiceError("forbidden", "a change to a pull request is the person's to make", 403)
    return github_write(db, params, body)


def github_write(db: DB, params: dict, body: Body) -> Any:
    """A request made with brindle's GitHub sign-in (github_connect.api, which limits what may
    be asked), a change to a pull request included. A person's route: daemon.auth refuses
    agents. Answers never carry the token."""
    from brindle import github_connect

    method, path = _get(body, "method", default=""), _get(body, "path", default="")
    try:
        with github_connect.request_budget(end=_get(body, "deadline", (int, float))):
            status, answer = github_connect.api(method, path, _get(body, "body", dict), local=True,
                                                start_by=_get(body, "start_by", (int, float)))
    except github_connect.ConnectError as e:
        raise ServiceError(e.code, str(e), 500) from None
    except spawn.Busy as e:
        raise ServiceError("busy", str(e), 503) from None
    return {"status": status, "body": answer}


def retest_key(db: DB, params: dict, body: Body) -> Any:
    """Re-check the stored key with its provider; the reply says how it came out."""
    from brindle import keys_cmds, keystore

    name = params["name"]
    try:
        status = keys_cmds.retest(name)
        checked_at = keystore.get_record(name).get("checked_at")
    except keystore.KeyNameError as e:
        raise ServiceError("invalid", str(e)) from None
    except keystore.CredentialError as e:
        raise ServiceError("not_found", str(e), 404) from None
    return {"name": name, "status": status, "checked_at": checked_at}


def import_key(db: DB, params: dict, body: Body) -> Any:
    """Store the daemon's environment value of ``name``, as a save would (never returned)."""
    from brindle import keys_cmds, keystore

    name, repo = params["name"], _get(body, "repo")
    try:
        last4 = keys_cmds.import_env(name, repo)
    except keystore.KeyNameError as e:
        raise ServiceError("invalid", str(e)) from None
    except keys_cmds.PolicyDenied as e:
        raise ServiceError("forbidden", str(e), 403) from None
    except keystore.CredentialError as e:
        raise ServiceError("not_stored", str(e), 422) from None
    except Exception:  # noqa: BLE001 - no traceback: its frames held the value
        raise ServiceError("internal", "couldn't store the key", 500) from None
    return {"name": name, "last4": last4, "set": True}


def set_key(db: DB, params: dict, body: Body) -> Any:
    """``brindle keys set NAME``: the value goes into the terminal's hidden prompt."""
    from brindle import keystore, providers

    name, repo = params["name"], _get(body, "repo")
    try:
        keystore.check_name(name, repo)
    except keystore.CredentialError as e:
        raise ServiceError("invalid", str(e)) from e
    return terminal.open_action(f"key {name}", [*providers.brindle_invocation(), "keys", "set", name], cwd=repo)


# -- engine ----------------------------------------------------------------------


UPGRADE_TAIL = 20
_upgrading: Job | None = None
_upgrade_lock = threading.Lock()


def _run_upgrade() -> tuple[int, str]:
    """``uv tool upgrade brindle``: its exit status and output. uv is looked
    up where its installer puts it too, since an app-started daemon's PATH
    may not have it."""
    import shutil
    from pathlib import Path

    uv = shutil.which("uv") or next((str(p) for p in (Path.home() / ".local/bin/uv", Path.home() / ".cargo/bin/uv")
                                     if p.is_file()), None)
    if uv is None:
        return 127, "uv isn't installed: see https://docs.astral.sh/uv/"
    proc = spawn.start([uv, "tool", "upgrade", "brindle"], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                       stderr=subprocess.STDOUT, text=True)
    try:
        out, _ = proc.communicate(timeout=UPGRADE_SECONDS)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.communicate()
        return 124, "uv tool upgrade brindle took over 15 minutes and was stopped"
    return proc.returncode, out or ""


UPGRADE_SECONDS = 15 * 60


def upgrade_engine(db: DB, params: dict, body: Body) -> Any:
    """Upgrade brindle in the background, no terminal: ``job.progress``
    (stage "upgrading") when it starts, then ``job.done`` or ``job.failed``,
    the failure carrying the last lines of uv's output (the only time any of
    it goes on the bus). A press while one runs gets that job back."""
    global _upgrading
    with _upgrade_lock:
        if _upgrading is not None:
            return _upgrading
        _upgrading = job = Job(secrets.token_hex(8), "engine.upgrade")

    def work(db: DB, job: Job) -> Any:
        global _upgrading
        try:
            bus.publish(db, "job.progress", job=job.id, stage="upgrading")
            code, output = _run_upgrade()
        finally:
            with _upgrade_lock:
                _upgrading = None
        if code != 0:
            raise ServiceError("upgrade_failed", f"uv tool upgrade brindle exited {code}", 500,
                               tail=output.splitlines()[-UPGRADE_TAIL:])
        return {"upgraded": True}

    return start_job("engine.upgrade", work, job=job)


_trusting: Job | None = None
_trust_lock = threading.Lock()


def setup_codex_hook(db: DB, params: dict, body: Body) -> Any:
    """What ``brindle permissions install-codex-hook --yes`` does, in the
    background (the inbox's ``codex_hook_trust`` fix): Codex trusts brindle's
    permission hook again. ``job.done`` or ``job.failed`` ends it. A press
    while one runs gets that job back."""
    global _trusting
    with _trust_lock:
        if _trusting is not None:
            return _trusting
        _trusting = job = Job(secrets.token_hex(8), "setup.codex_hook")

    def work(db: DB, job: Job) -> Any:
        global _trusting
        from brindle import codex_hook
        from brindle.providers import codex_binary

        try:
            binary = codex_binary()
            codex_hook.trust(binary, codex_hook.inspect(binary), turn_on=True)
        except codex_hook.CodexHookError as e:
            raise ServiceError("codex_hook_failed", f"couldn't trust brindle's Codex hook: {e}", 422) from e
        finally:
            with _trust_lock:
                _trusting = None
        return {"trusted": True}

    return start_job("setup.codex_hook", work, job=job)


# -- projects: the app's picker ----------------------------------------------------


def clone_repo(db: DB, params: dict, body: Body) -> Any:
    """``git clone <url>`` into ``parent_dir/<repo name>`` as the person's own
    git would (their credentials and SSH keys; brindle handles none). Git's
    progress lines go out as ``job.progress`` ``text``; ``job.done`` carries
    ``{"path": ...}``, and a failure carries git's message (code ``auth_failed``
    when it was refused for credentials). An existing destination is refused (409)."""
    from brindle import clone

    url = _get(body, "url", required=True)
    parent = _get(body, "parent_dir", required=True)
    key = str(Path(parent).expanduser().resolve() / clone.repo_name(clone.validate_url(url)))
    job = Job(secrets.token_hex(8), "repo.clone")
    with _CLONE_LOCK:
        running = _CLONING.get(key)
        if running:
            if running[1] != url:
                raise ServiceError("exists", f"{key} is being cloned from another address", 409)
            return running[0]                  # pressed again: the one already running
        clone.destination(url, parent)
        _CLONING[key] = (job, url)
    dest = Path(key)

    def work(db: DB, job: Job) -> Any:
        def progress(text: str) -> None:
            bus.publish(db, "job.progress", job=job.id, text=text)

        try:
            path = clone.clone(url, dest, progress)
            workspaces.adopt_root(db, path)
            return {"path": path}
        finally:
            with _CLONE_LOCK:
                _CLONING.pop(key, None)

    try:
        return start_job("repo.clone", work, job=job)
    except BaseException:
        with _CLONE_LOCK:
            _CLONING.pop(key, None)
        raise


_CLONE_LOCK = threading.Lock()
_CLONING: dict[str, tuple[Job, str]] = {}      # destination -> (its clone job, the url)


def set_repo_git_identity(db: DB, params: dict, body: Body) -> Any:
    """Save only missing identity fields in the repository's shared config."""
    repo = git.main_repo_root(_get(body, "repo", required=True))
    name = _get(body, "name", required=True).strip()
    email = _get(body, "email", required=True).strip()
    if not name or not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", email):
        raise ServiceError("invalid", "Enter your name and a valid email address.")
    with git.checkout_lock(repo):
        for field in git.missing_user_identity(repo):
            git.run(["config", "--local", "--", f"user.{field}", name if field == "name" else email], repo)
    return {"saved": True}


def open_repo(db: DB, params: dict, body: Body) -> Any:
    """Register the folder ``path`` as session start does (workspaces.adopt_root).
    A folder that isn't a git repo is refused (409 ``not_a_repo``) unless the
    body says ``init``: then initialize it with an empty initial commit so
    session worktrees have a starting point without committing the person's files."""
    path = Path(_get(body, "path", required=True)).expanduser()
    if not path.is_dir():
        raise ServiceError("invalid", f"not a folder: {path}")
    initialized = False
    if git.run(["rev-parse", "--show-toplevel"], path, check=False).returncode != 0:
        if not _get(body, "init", bool, False):
            raise ServiceError("not_a_repo", f"{path} isn't a git repository", 409)
        git.run(["init", "-q"], path)
        git.run(["-c", "user.name=brindle", "-c", "user.email=brindle@localhost",
                 "-c", "commit.gpgSign=false", "commit", "--allow-empty", "-qm", "Initial commit"], path)
        initialized = True
    ws = workspaces.adopt_root(db, str(path))
    return {"workspace_id": ws.id, "repo_root": ws.repo_root, "path": ws.path, "branch": ws.branch,
            "initialized": initialized}


def install_developer_tools(db: DB, params: dict, body: Body) -> Any:
    """Start Apple's installer for the Command Line Developer Tools
    (``xcode-select --install``). Only ever answers a click on the app's Install
    button: nothing else starts it. The installer is a dialog of its own and
    outlives this request."""
    spawn.detach(["xcode-select", "--install"])
    return {"started": True}


def _post(path: str, fn: Action, body_limit: Callable[[], int] | None = None) -> Route:
    return Route(f"/v1{path}", _endpoint(fn, body_limit), methods=["POST"])


ROUTES = [
    _post("/sessions", start_session, body_limit=_start_limit),
    _post("/demo", start_demo),
    _post("/developer-tools/install", install_developer_tools),
    Route("/v1/demo", _endpoint(cancel_demo), methods=["DELETE"]),
    _post("/sessions/{root}/continue", continue_session),
    _post("/sessions/{root}/pause", pause_session),
    _post("/sessions/{root}/close", close_session),
    _post("/sessions/{root}/rename", rename_session),
    _post("/sessions/{root}/handover", handover_session),
    Route("/v1/sessions/{root}/switch-provider", _endpoint(switch_provider_targets), methods=["GET"]),
    Route("/v1/sessions/{root}/token-saving", _endpoint(session_token_saving), methods=["GET"]),
    Route("/v1/sessions/{root}/token-saving", _endpoint(put_session_token_saving), methods=["PUT"]),
    _post("/sessions/{root}/switch-provider", switch_session_provider),
    _post("/sessions/{root}/transfer", transfer_session),
    _post("/sessions/{root}/provider-switch", provider_switch),
    _post("/handovers/{id}", handover_choice),
    # GET on the file path reads (routes_read); agent callers are refused by the guard.
    Route("/v1/sessions/{root:path}/file", _endpoint(put_session_file), methods=["PUT"]),
    Route("/v1/sessions/{root:path}/file", _endpoint(delete_session_file), methods=["DELETE"]),
    _post("/sessions/{root:path}/pr/push", push_session_pr),
    _post("/sessions/{root:path}/pr", open_session_pr),
    _post("/inbox/read", inbox_read),
    _post("/inbox/{id}/{action}", inbox_action),
    _post("/agents/{id}/message", message_agent),
    _post("/agents/{id}/permission", answer_native_permission),
    _post("/agents/{id}/resend", resend_native_request),
    _post("/agents/{id}/chat/send", chat_send),
    _post("/agents/{id}/chat/queue", chat_enqueue),
    Route("/v1/agents/{id}/chat/queue/{message_id}", _endpoint(chat_remove), methods=["DELETE"]),
    _post("/agents/{id}/chat/queue/{message_id}/send-now", chat_send_now),
    _post("/agents/{id}/attachments", attach_agent),
    _post("/agents/{id}/close", close_agent),
    _post("/agents/{id}/kill", kill_agent),
    _post("/agents/{id}/peek", peek_agent),
    _post("/agents/{id}/stop", stop_agent_turn),
    _post("/agents/{id}/rewind", rewind_agent),
    # Workspace ids are ``slug/name``, so the id spans path segments.
    _post("/workspaces/{id:path}/review", review_workspace),
    _post("/workspaces/{id:path}/merge", merge_workspace),
    _post("/workspaces/{id:path}/sync", sync_workspace),
    _post("/workspaces/{id:path}/pr", pr_workspace),
    _post("/workspaces/{id:path}/remove", remove_workspace),
    _post("/storage/clean", clean_storage),
    Route("/v1/workspaces/{id:path}/file", _endpoint(edit_file), methods=["PUT"]),
    _post("/goal", set_goal),
    _post("/goal/check", check_goal),
    _post("/goal/enabled", enable_goal),
    _post("/goal/plan-offer", goal_plan_offer),
    _post("/decisions", record_decision),
    _post("/coordinator/undo", coordinator_undo),
    _post("/kb/sources", add_kb_source),
    Route("/v1/kb/sources/{id}", _endpoint(remove_kb_source), methods=["DELETE"]),
    _post("/kb/sources/{id}/sync", sync_kb_source),
    _post("/kb/sources/{id}/library", kb_library),
    Route("/v1/kb/sources/{id}/library", _endpoint(unlibrary_kb_source), methods=["DELETE"]),
    Route("/v1/config", _endpoint(patch_config), methods=["PATCH"]),
    Route("/v1/doc-format", _endpoint(put_doc_format), methods=["PUT"]),
    # Agents never get here: the guard refuses them (see brindle.daemon.auth).
    Route("/v1/user-settings", _endpoint(patch_user_settings), methods=["PATCH"]),
    Route("/v1/routing", _endpoint(put_routing), methods=["PUT"]),
    Route("/v1/routing/rules/{size}", _endpoint(put_routing_rule), methods=["PUT"]),
    Route("/v1/agents/doctor", _endpoint(put_agents_doctor), methods=["PUT"]),
    Route("/v1/routing/migration/dismiss", _endpoint(dismiss_routing_migration), methods=["POST"]),
    Route("/v1/debug", _endpoint(put_debug), methods=["PUT"]),
    _post("/debug/log", post_debug_log),
    _post("/profiles", create_profile),
    Route("/v1/profiles/{name}", _endpoint(put_profile), methods=["PUT"]),
    _post("/definitions/preview", preview_definition),
    _post("/definitions/export", export_definition),
    _post("/definitions/suggestions", definition_suggestions),
    Route("/v1/definitions/{name}", _endpoint(put_definition), methods=["PUT"]),
    Route("/v1/definitions/{name}", _endpoint(delete_definition), methods=["DELETE"]),
    _post("/permissions", change_permissions),
    # The permission policy (brindle.permissions, brindle.permission_grants); agents never get here.
    Route("/v1/permissions", _endpoint(patch_permissions), methods=["PATCH"]),
    Route("/v1/permissions/preset", _endpoint(set_permission_preset), methods=["PUT"]),
    Route("/v1/permissions/groups", _endpoint(set_permission_groups), methods=["PUT"]),
    _post("/permissions/rules", create_permission_rule),
    Route("/v1/permissions/rules/{id}", _endpoint(update_permission_rule), methods=["PUT"]),
    Route("/v1/permissions/rules/{id}", _endpoint(delete_permission_rule), methods=["DELETE"]),
    _post("/permissions/rules/{id}/exceptions", add_permission_exception),
    _post("/permissions/saved", create_saved_action),
    Route("/v1/permissions/saved/{id}", _endpoint(update_saved_action), methods=["PUT"]),
    Route("/v1/permissions/saved/{id}", _endpoint(delete_saved_action), methods=["DELETE"]),
    _post("/permissions/asks/decide", decide_asks),
    _post("/permissions/asks/allow-all", allow_all_asks),
    _post("/permissions/asks/unblock", unblock_asks),
    _post("/account/changed", account_changed),
    _post("/account/login", account_login),
    _post("/account/logout", account_logout),
    _post("/account/org-invite", account_org_invite),
    _post("/account/switch-org", account_switch_org),
    _post("/account/org-link", account_org_link),
    # GET on these paths reads (routes_read).
    # Before /analysis-docs/{id}.
    Route("/v1/analysis-docs/destination", _endpoint(put_doc_destination), methods=["PUT"]),
    Route("/v1/analysis-docs/destination", _endpoint(delete_doc_destination), methods=["DELETE"]),
    Route("/v1/analysis-docs/switches", _endpoint(put_doc_switch), methods=["PUT"]),
    Route("/v1/org-settings", _endpoint(put_org_settings), methods=["PUT"]),
    _post("/library/folders", create_library_folder),
    _post("/library/docs/bulk", bulk_docs),
    _post("/library/docs/export", export_docs),
    Route("/v1/library/designs/{id}/work-items", _endpoint(design_work_items), methods=["GET"]),
    Route("/v1/library/designs/{id}/work-items", _endpoint(create_design_work_items), methods=["POST"]),
    Route("/v1/library/designs/{id}/work-items/links", _endpoint(link_design_work_item), methods=["POST"]),
    Route("/v1/library/designs/{id}/work-items/links/{link_id}", _endpoint(unlink_design_work_item),
          methods=["DELETE"]),
    Route("/v1/library/work-items", _endpoint(library_work_items), methods=["GET"]),
    Route("/v1/integrations/trackers", _endpoint(tracker_integrations), methods=["GET"]),
    Route("/v1/integrations/trackers/settings", _endpoint(put_tracker_settings), methods=["PUT"]),
    _post("/integrations/trackers/{tracker}/test", check_tracker),
    Route("/v1/integrations/trackers/{tracker}", _endpoint(disconnect_tracker), methods=["DELETE"]),
    Route("/v1/analysis-docs/{id}/folder", _endpoint(move_doc_to_folder), methods=["PUT"]),
    _post("/analysis-docs/{id}/share", share_doc),
    Route("/v1/analysis-docs/{id}/share", _endpoint(unshare_doc), methods=["DELETE"]),
    _post("/analysis-docs/{id}/export", export_doc),
    _post("/analysis-docs/{id}/archive", archive_doc),
    _post("/analysis-docs/{id}/unarchive", unarchive_doc),
    Route("/v1/analysis-docs/{id}", _endpoint(delete_doc), methods=["DELETE"]),
    Route("/v1/plans/{id}", _endpoint(delete_kept_plan), methods=["DELETE"]),
    _post("/plans/{id}/archive", archive_plan),
    _post("/plans/{id}/unarchive", unarchive_plan),
    # Like every route, refused to agent callers by the guard.
    _post("/providers/{provider}/login", provider_login),
    _post("/providers/{provider}/preflight", profile_preflight),
    _post("/providers/{provider}/logout", provider_logout),
    _post("/providers/{provider}/trust", provider_trust),
    _post("/providers/{provider}/consent", provider_consent),
    _post("/providers/{provider}/install", install_provider),
    _post("/providers/{provider}/use-mine", use_provider_install),
    Route("/v1/providers/{provider}/connection", _endpoint(put_provider_connection), methods=["PUT"]),
    _post("/providers/{provider}/cloud-sign-in", provider_cloud_sign_in),
    _post("/providers/{provider}/sign-out", provider_sign_out),
    Route("/v1/providers/{provider}", _endpoint(turn_off_provider), methods=["DELETE"]),
    _post("/keys/{name}/set", set_key),
    Route("/v1/keys/{name}", _endpoint(put_key), methods=["PUT"]),
    Route("/v1/keys/{name}", _endpoint(delete_key), methods=["DELETE"]),
    _post("/keys/{name}/test", retest_key),
    _post("/keys/{name}/import", import_key),
    _post("/github/connection", connect_github),
    Route("/v1/github/connection", _endpoint(disconnect_github), methods=["DELETE"]),
    _post("/github/credential", github_credential),
    _post("/github/request", github_request),
    _post("/github/request/write", github_write),
    _post("/terminals/{id}/input", terminal_input),
    _post("/terminals/shell", shell_terminal),
    Route("/v1/terminals/{id}", _endpoint(close_terminal), methods=["DELETE"]),
    _post("/repos/clone", clone_repo),
    _post("/repos/git-identity", set_repo_git_identity),
    _post("/repos/open", open_repo),
    _post("/engine/upgrade", upgrade_engine),
    _post("/setup/codex-hook", setup_codex_hook),
]
