"""A repo's supervisor sessions: start, continue, pause, hand over and list
them, plus the workspace and agent actions next to them (ls, close, send,
merge, rm). The CLI and the desktop app both call these.

Nothing here prints or asks. Where the CLI asks the person (which running
session to open, which paused one to resume), the function returns a
``Conflict`` listing the choices, and the caller asks and calls again with
the answer. What the CLI prints along the way comes back as ``Note``s, in
order."""

from __future__ import annotations

import contextlib
import contextvars
import logging
import os
import subprocess
import threading
import time
from concurrent.futures import Future
from contextlib import ExitStack
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Iterator

from brindle import (agents, app_install, codemap, debuglog, git, scratch, session_sync, session_terminals, spawn,
                     tmux, view, workspaces)
from brindle import sessions as sessions_mod
from brindle.db import DB, Agent, Workspace
from brindle.service.dto import SessionDTO
from brindle.service.errors import ServiceError

if TYPE_CHECKING:
    from brindle.profiles import Profile

RUNNING_CHOICES = {"o": "open", "a": "start another here, alongside it",
                   "n": "new session in its own worktree", "p": "pause it and start fresh"}
PAUSED_CHOICES = {"r": "resume it"}
NO_PAUSED = "no paused sessions here. Run `brindle` to start a fresh one."

log = logging.getLogger(__name__)


def _start_local_models(repo_root: str) -> None:
    """brindle's own model server for a chat started or continued from the app:
    an unused one was stopped, and only this brings it back."""
    from brindle.native import serve

    serve.start_managed_in_background(repo_root)


@dataclass(frozen=True)
class Note:
    text: str
    tone: str = ""                # "", "ok" or "warn"


@dataclass
class Conflict:
    """The person has to choose before anything happens: ``sessions`` are the
    candidates (LiveSession for "running", sessions.Session for "paused"),
    newest first, and ``choices`` what can be done with the one picked."""
    kind: str
    message: str
    choices: dict[str, str]
    sessions: list
    here: str | None = None       # the caller's workspace id: its session is the default

    @property
    def default(self) -> int:
        return next((i for i, s in enumerate(self.sessions) if s.workspace.id == self.here), 0)

    def to_json(self) -> dict[str, Any]:
        return {"conflict": {
            "kind": self.kind, "message": self.message, "default": self.default,
            "choices": [{"key": k, "label": label} for k, label in self.choices.items()],
            "sessions": [SessionDTO.from_agent(s.root, getattr(s, "goal", None) or None).to_json()
                         for s in self.sessions],
        }}


@dataclass
class Placed:
    workspace: Workspace          # where the new session runs
    notes: list[Note] = field(default_factory=list)
    # A worktree made for it just now, from origin's default branch as just fetched:
    # nothing to tidy or pull, and its setup (``finish``) still to run, after the launch.
    fresh: bool = False
    finish: Callable[[], Any] | None = None


@dataclass
class Opened:
    """Open this running session instead of starting one."""
    workspace: Workspace
    root: Agent


@dataclass
class Started:
    agent: Agent
    workspace: Workspace
    autopilot: bool
    notes: list[Note] = field(default_factory=list)

    def to_json(self) -> dict[str, Any]:
        return SessionDTO.from_agent(self.agent).to_json()


@dataclass
class Continued:
    """``state``: "recovered" (a live session's agents restarted),
    "running" (nothing paused; ``root`` is still running) or "resumed"."""
    state: str
    root: Agent
    workspace: Workspace
    restarted: int = 0
    session: sessions_mod.Session | None = None
    others: list[sessions_mod.Session] = field(default_factory=list)
    notes: list[Note] = field(default_factory=list)

    def to_json(self) -> dict[str, Any]:
        return {"state": self.state, "restarted": self.restarted,
                "session": SessionDTO.from_agent(self.root).to_json()}


@dataclass
class Paused:
    session: sessions_mod.Session
    disk: int                     # bytes its members' worktrees use

    def to_json(self) -> dict[str, Any]:
        return {**SessionDTO.from_agent(self.session.root).to_json(),
                "branches": self.session.branches, "disk": self.disk}


@dataclass
class Handed:
    old_id: str
    agent: Agent
    workspace: Workspace
    why: str | None = None        # why a live supervisor there didn't take the session


def ago(seconds: float) -> str:
    if seconds < 3600:
        return f"{max(1, int(seconds // 60))}m"
    if seconds < 86400:
        return f"{int(seconds // 3600)}h"
    return f"{int(seconds // 86400)}d"


def describe(s: sessions_mod.Session) -> str:
    workers = len(s.members) - 1
    since = ago(time.time() - s.paused_at)
    what = f", {workers} worker(s)" if workers else ""
    branches = f": {', '.join(s.branches[:3])}" + (" …" if len(s.branches) > 3 else "") if s.branches else ""
    return f"{s.root.id}  paused {since} ago{what}{branches}"


def live_here(db: DB, ws: Workspace) -> list[Agent]:
    """The live sessions (interactive agents) in this checkout, newest first:
    several can run in one checkout at once."""
    return [s.root for s in sessions_mod.live(db, ws.repo_root) if s.workspace.id == ws.id]


def cull_detached(repo_root: str | None = None) -> None:
    """Clean up leftover agent processes and stale workers (and, given
    ``repo_root``, apply its paused-session retention) without making the
    person wait for it (see brindle.cull, brindle.sessions.enforce)."""
    from brindle.providers import brindle_invocation

    repo = ["--repo", repo_root] if repo_root else []
    try:
        spawn.detach([*brindle_invocation(), "_cull", *repo])
    except (app_install.BeingReplaced, FileNotFoundError):
        # The app is gone, or being replaced and named without its launcher
        # (an unsigned dev build, or one whose launcher couldn't be written):
        # the next start's cull does it. Through the launcher, the usual case,
        # the cull is never refused (app_install.check).
        pass


# -- start -------------------------------------------------------------------


def prefetch(repo_root: str) -> Future[str]:
    """Where a new session worktree starts (session_sync.fresh_start: origin's
    tip, as just fetched), fetched on a thread of its own under the request's
    deadline, so a start's checks run while it fetches (start's ``fetched``)."""
    done: Future[str] = Future()
    work = spawn.carry_deadline(session_sync.fresh_start)

    def run() -> None:
        try:
            done.set_result(work(repo_root))
        except BaseException as e:  # noqa: BLE001 - handed to whoever waits on it
            done.set_exception(e)

    threading.Thread(target=run, name="brindle-session-fetch", daemon=True).start()
    return done


def session_worktree(db: DB, ws: Workspace) -> Workspace:
    """A worktree for a second session in this repo: branch brindle/session-N,
    cut from origin's default branch as just fetched (session_sync.fresh_start:
    WorkspaceError when it can't be), so the two sessions never share files
    or a branch."""
    return _new_session_worktree(db, ws).workspace


def _new_session_worktree(db: DB, ws: Workspace, *, defer_setup: bool = False,
                          fetched: Future[str] | None = None) -> workspaces.Created:
    """session_worktree's; ``defer_setup``: its setup is left in ``finish``.
    ``fetched``: origin's tip, already being fetched (prefetch), to wait for
    instead of fetching here."""
    # Every session branch in one read, not a git call per number taken (a repo
    # many sessions old waited a second or two on those).
    taken = set(git.out(["for-each-ref", "--format=%(refname)", "refs/heads/brindle/session-*"],
                        ws.repo_root).split())
    n = 2
    while f"refs/heads/brindle/session-{n}" in taken:
        n += 1
    with create_step("fetch_s"):
        start = fetched.result() if fetched is not None else session_sync.fresh_start(ws.repo_root)
    with create_step("worktree_s"):
        created = workspaces.create(db, ws.repo_root, f"brindle/session-{n}",
                                    base=session_sync.default_branch(ws.repo_root), start=start,
                                    apply_prefix=False, defer_setup=defer_setup)
    with create_step("codemap_s"):
        codemap.seed_session(created.workspace.path, created.workspace.repo_root)
    return created


def place(db: DB, ws: Workspace, choice: str | None = None, session_id: str | None = None, *,
          live: list | None = None, fetched: Future[str] | None = None) -> Placed | Opened | Conflict:
    """Where a new session in ``ws``'s checkout runs, given the repo's live
    sessions (in any worktree). With some running and no ``choice``, a
    Conflict: open one ("o"), start another here alongside them ("a"), start
    in a new worktree ("n"), or pause one and start fresh here ("p").
    "n" needs no session picked, nor any running: the app's Send asks for it
    whenever a session is there, running or paused.
    ``live`` is the Conflict's list, to skip asking tmux again. ``fetched``:
    for "n", origin's tip already being fetched (prefetch)."""
    if choice == "n":
        made = _new_session_worktree(db, ws, defer_setup=True, fetched=fetched)
        created = made.workspace
        return Placed(created, [Note(f"✓ new session in its own worktree: {created.path} ({created.branch})")],
                      fresh=True, finish=made.finish)
    live = sessions_mod.live(db, ws.repo_root) if live is None else live
    if not live:
        return Placed(ws)
    if choice is None:
        return Conflict("running", "Sessions running in this repo:", RUNNING_CHOICES, live, here=ws.id)
    picked = next((s for s in live if s.root.id == session_id), None)
    if choice not in RUNNING_CHOICES or picked is None:
        raise ServiceError("invalid", f"no running session {session_id!r} to {RUNNING_CHOICES.get(choice, choice)}")
    if choice == "o":
        return Opened(picked.workspace, picked.root)
    if choice == "a":
        return Placed(ws)
    # A session starts here next: keep its local models loaded.
    agents.pause(db, picked.root.id, stop_procs=False, stop_local_models=False)
    return Placed(ws, [Note(f"Paused session {picked.root.id}; `brindle continue {picked.root.id}` brings it back.")])


def pull_main(db: DB, ws: Workspace) -> list[Note]:
    """Before a session starts or resumes in ``ws``: merge origin's default
    branch into its branch (brindle.session_sync), before any worker runs."""
    text = session_sync.on_session_start(db, ws)
    return [Note(text, "ok" if text.startswith("brindle merged") else "warn")] if text else []


def tidy_branch(db: DB, ws: Workspace) -> tuple[Workspace, list[Note]]:
    """Before a session starts in a checkout: off a branch that's already
    merged (when nothing is uncommitted), and the default branch fast-forwarded."""
    notes: list[Note] = []
    if scratch.is_scratch(ws.path):
        return ws, notes
    curr_b = git.current_branch(ws.path)
    default_b = git.default_branch(ws.repo_root) if curr_b else None
    if curr_b and git.merged_into_default(ws.repo_root, curr_b):
        notes.append(Note(f"! Branch '{curr_b}' is already merged into '{default_b}'.", "warn"))
        try:
            if not git.dirty_files(ws.path):
                git.run(["checkout", default_b], ws.path)
                ws = workspaces.refresh_branch(db, ws)
                curr_b = default_b
                notes.append(Note(f"✓ Switched to '{default_b}'.", "ok"))
        except Exception:
            pass
    elif curr_b != default_b and git.upstream_gone(ws.path, curr_b):
        # (the default branch is left out: a network probe for the common case)
        notes.append(Note(f"! Branch '{curr_b}' was deleted on origin but has unmerged changes.", "warn"))
    try:
        if curr_b and curr_b == default_b:
            if warning := git.fast_forward(ws.path, curr_b):
                notes.append(Note(f"! {warning}", "warn"))
    except git.GitError:
        pass
    return ws, notes


def preflight(agent: str, provider: str | None, repo_root: str, *, route=None,
              credentials: dict[str, str] | None = None) -> list[str]:
    """Why the chat can't start (no tmux, no CLI), if it can't. A native
    lead has no CLI: its ``route`` is checked against the ``credentials`` its
    pane will get (native.supervisor.supervisor_problem)."""
    from brindle import doctor as doctor_mod
    from brindle.profiles import load_profile

    provider = provider or load_profile(agent, repo_root).provider
    if provider == "native":
        from brindle.native import supervisor as native_supervisor

        problems = [p for p in doctor_mod.preflight(provider) if p]
        why = (native_supervisor.supervisor_problem(route, credentials or {}) if route is not None
               else "no model was chosen for brindle's own loop to lead this session")
        return [*problems, why] if why else problems
    return doctor_mod.preflight(provider)


def native_route(db: DB, ws: Workspace, *, model: str | None = None, profile: str | None = None):
    """The effective route a native lead in ``ws`` runs, resolved once (the
    supervisor profile's whole composition, agents._profile_for, on the
    person's pick: ``profile``, a native profile, and/or ``model``, a
    ``<maker>/<model>`` the catalog resolves; neither: the owner's choice),
    with the credentials its pane will get: (route, credentials). The launch
    records this route and runs it as recorded. A ServiceError when the pick
    can't be read or the org's policy refuses it."""
    from brindle.native import supervisor as native_supervisor
    from brindle.profiles import ProfileError, _with_catalog_model, load_profile

    choice = None
    try:
        if profile:
            choice = load_profile(profile, ws.repo_root)
            if model and model != choice.model:
                choice = _with_catalog_model(replace(choice, model=model))
        elif model:
            base = load_profile(agents.SUPERVISOR, ws.repo_root)
            choice = _with_catalog_model(replace(
                base, provider="native", model=model, api=None, base_url=None, api_key_env=None,
                region=None, project=None, local=False, context_tokens=None))
    except (KeyError, ProfileError) as e:
        raise ServiceError("invalid", str(e).strip("'\""), 400) from None
    # The lead the launch will insert, unsaved: its route is worked out as the runner's.
    agent = Agent(agents.new_id(), ws.id, agents.SUPERVISOR, "native", None, "interactive", "starting", "",
                  None, time.time(), headless=1)
    if choice is not None:
        agent._native_choice = choice
    try:
        m = agents.managed(ws.repo_root)
        route = agents._profile_for(db, agent, ws, m)
    except agents.AgentError as e:
        raise ServiceError("forbidden", str(e), 403) from None
    if choice is None and route.provider != "native":
        raise ServiceError("invalid", "Pick a model for brindle's own loop to lead on (New session lists "
                           "them), or make supervisor_profile a native profile", 400)
    if why := native_supervisor.route_refusal(route, ws.repo_root, m):
        raise ServiceError("forbidden", why, 403)
    credentials = native_supervisor.launch_credentials(agent, ws, route, m)
    if model and not profile and route.api_key_env and not credentials.get(route.api_key_env):
        # The catalog picks a key name from this process's environment. Try the
        # same maker's aliases in case the pane gets a different one from the store.
        from brindle.native.catalog import KEY_PROVIDERS

        maker = KEY_PROVIDERS.get(model.partition("/")[0])
        aliases = maker.key_envs if maker and route.api_key_env in maker.key_envs else ()
        for alias in aliases:
            if alias == route.api_key_env:
                continue
            other = replace(route, api_key_env=alias)
            got = native_supervisor.launch_credentials(agent, ws, other, m)
            if got.get(alias):
                route, credentials = other, got
                break
    return route, credentials


def pause_transferred(db: DB, ws: Workspace) -> list[Note]:
    """Before a session starts or resumes in ``ws``'s repo: pause the chats
    left running in scratch sessions whose work moved into it. Live sessions
    in the repo keep running: several can share a checkout (their merges
    into its branch take turns, see pipeline.base_lock)."""
    return [Note(f"Paused scratch session chat {aid}: its work moved into this repo; "
                 f"`brindle continue {aid}` brings it back.")
            for aid in scratch.pause_transferred_to(db, ws.repo_root)]


# -- which CLI a new supervisor chat runs on ----------------------------------
#
# One rule, for the daemon's POST /sessions, its GET /providers/usable and the
# CLI's `brindle -s`: a CLI is usable when the org's policy allows it, it isn't
# turned off in brindle, and it is installed and signed in (supervisor_problem).
# Asked for by name, it runs only if usable (else the start is refused, naming
# why); asked for by nobody, the first usable one in preference order runs,
# and with none usable nothing does: never the supervisor profile's own CLI
# on the strength of nothing else being found.


def supervisor_problem(provider: str, repo_root: str | None, acc=None) -> tuple[str, str] | None:
    """Why a new supervisor chat can't run on ``provider`` here, as (kind,
    why): "policy" (the org's policy doesn't allow it), "off" (turned off in
    brindle) or "setup" (not installed or not signed in, which the preflight's
    items fix); None when it is usable. ``acc``: the person's team_policy
    access, when the caller has it already."""
    from brindle import providers, providers_install
    from brindle.pro import team_policy

    acc = acc if acc is not None else team_policy.access(repo_root)
    if provider == "native":
        if not acc.offers_native():
            return "policy", acc.error or f"org {acc.org_id} doesn't allow any models in brindle's own loop"
    elif why := acc.refusal(provider):
        return "policy", why
    if providers_install.turned_off(provider):
        return "off", f"{cli_name(provider)} is turned off in brindle"
    if why := providers.unusable(provider):
        return "setup", why
    return None


def cli_name(provider: str) -> str:
    from brindle.pro.team_policy import PROVIDER_NAMES

    return PROVIDER_NAMES.get(provider, provider)


def _usable(repo_root: str | None):
    """The usable supervisor CLIs (see supervisor_problem), lazily, in
    preference order: the owner's configured supervisor choice (in a repo),
    the person's remembered pick, the supervisor profile's own, Claude, then
    the rest."""
    from brindle.config import supervisor_pick
    from brindle.pro import team_policy
    from brindle.profiles import ProfileError, load_profile

    acc = team_policy.access(repo_root)
    # The owner's choice is judged with its own profile's env (agents.supervisor_choice).
    choice = agents.supervisor_choice(repo_root) if repo_root else None
    chosen = choice.provider if choice is not None and (
        acc.offers_native() if choice.provider == "native" else acc.allows(choice.provider)) else None
    if chosen:
        yield chosen
    try:
        own = load_profile(agents.SUPERVISOR, repo_root).provider
    except (KeyError, ProfileError):
        own = None
    for p in dict.fromkeys((supervisor_pick(), own, "claude", *team_policy.CLI_NAMES)):
        if p in team_policy.CLI_NAMES and p != chosen and supervisor_problem(p, repo_root, acc) is None:
            yield p


def usable_providers(repo_root: str | None) -> list[str]:
    """Every CLI a new supervisor chat here could run on, in preference order."""
    return list(_usable(repo_root))


def default_provider(repo_root: str | None) -> str | None:
    """The CLI a start with none asked for runs on; None when none is usable."""
    return next(_usable(repo_root), None)


def supervisor_provider(repo_root: str, provider: str | None = None) -> str | None:
    """The provider a new supervisor chat runs on: ``provider`` if given and
    usable here (a ServiceError naming why when the org's policy doesn't allow
    it or it's turned off; one only installing or signing in fixes is left to
    the preflight, which lists what to do), else default_provider: None when
    no CLI is usable here."""
    if not provider:
        return default_provider(repo_root)
    problem = supervisor_problem(provider, repo_root)
    if problem is None or problem[0] == "setup":
        return provider
    kind, why = problem
    usable = usable_providers(repo_root)
    if kind == "policy":
        raise ServiceError("forbidden", f"{cli_name(provider)} isn't allowed by your organization's policy",
                           403, reason=why, usable=usable)
    raise ServiceError("turned_off", why, 409, usable=usable)


def no_usable_provider() -> ServiceError:
    """The refusal of a start when no CLI is usable and nothing the person
    could install or sign in to would make one so."""
    return ServiceError("no_provider", "No CLI a supervisor runs on is installed, signed in, turned on "
                        "and allowed by your organization's policy here", 409, usable=[])


def launch(db: DB, ws: Workspace, *, provider: str | None = None, prompt: str | None = None,
           watch: bool = True, autopilot: bool | None = None,
           defer: Callable[[], None] | None = None, route=None,
           carried: dict[str, str] | None = None, preset: str | None = None,
           write_files: bool = False,
           on_row: Callable[[Agent], None] | None = None,
           on_created: Callable[[], None] | None = None) -> Started:
    """Start the supervisor chat in ``ws`` with the goal driver always on.
    ``on_row``: called with the agent once its row exists, before its CLI starts
    (after the preset's record, when there is one).
    ``preset``: a session preset (permissions.SESSION_PRESETS) recorded for the
    session before its CLI starts, and no goals.md claimed: if the record can't
    be written, nothing launches. ``write_files``: whether it may write files.
    ``route``: a native lead's route (native_route), recorded and run as is;
    ``carried``: its key values as checked, for its pane.
    ``defer``: answer once its row exists and start the CLI behind that; the
    callable runs when its window is up (agents.spawn's defer_launch)."""
    ready = _ready_now.get()

    def launched() -> None:
        # On the launch's own thread, its window up and announced (agent.pane_registered):
        # what the launch behind the answer took, step by step, for the "ready detail" line.
        if ready is not None:
            ready.launch_steps = dict(agents._launch_steps.get() or {})
            ready.window = time.time()
        if defer is not None:
            defer()

    restricted: dict[str, Any] = {}
    if preset is not None:
        restricted = {"claim_goals": False}

    def row_made(agent: Agent) -> None:
        if on_created is not None:
            on_created()
        if preset is not None:
            from brindle import permissions

            permissions.set_session_preset(agent.id, preset, write_files=write_files)
        if on_row is not None:
            on_row(agent)

    a = agents.spawn(db, ws, agents.SUPERVISOR, prompt=prompt, provider_name=provider,
                     watch_pane=watch, background_setup=True, autopilot=True, person_prompt=True,
                     **({"on_row": row_made} if preset is not None or on_row is not None or on_created is not None else {}),
                     **({"route": route, "carried": carried} if route is not None else {}), **restricted,
                     **({"defer_launch": True, "launched": launched} if defer else {}))
    _start_local_models(ws.repo_root)
    if defer is None and ready is not None:
        ready.window = time.time()      # launched before answering
    return Started(a, ws, True)


_create_steps: contextvars.ContextVar[dict[str, Any] | None] = contextvars.ContextVar(
    "brindle_create_steps", default=None)


@dataclass
class _Ready:
    """A new session's way from the person's click to a pane they can use, in
    wall-clock seconds since the epoch (the app and its CLI's start hook are
    other processes on this Mac): the click (the app's word), the start
    request here, its answer, its window opened and announced (the app shows
    the pane from that event), its CLI up (agents.CLI_STARTED_MARK), and the
    app's terminal attached to the pane (note_attached)."""
    began: float
    root: str = ""
    answered: float | None = None
    window: float | None = None
    launch_steps: dict[str, float] | None = None
    clicked: float | None = None
    attached: float | None = None

    def detail(self, cli_started: float | None) -> dict[str, Any]:
        zero = self.began if self.clicked is None else self.clicked

        def since(t: float | None) -> float | None:
            return None if t is None else t - zero

        up = None if self.attached is None or cli_started is None else max(self.attached, cli_started)
        out: dict[str, Any] = {"root": self.root, "from": "request" if self.clicked is None else "click",
                               "request_s": since(self.began), "answered_s": since(self.answered),
                               "window_s": since(self.window), "cli_started_s": since(cli_started),
                               "attached_s": since(self.attached), "ready_s": since(up)}
        if self.launch_steps:
            out["launch_steps"] = {k: round(v, 3) for k, v in self.launch_steps.items()}
        return out


_ready_now: contextvars.ContextVar[_Ready | None] = contextvars.ContextVar("brindle_ready_now", default=None)
_readying: dict[str, _Ready] = {}       # root id → a new session not ready yet
_readying_lock = threading.Lock()
READY_LINGER = 120.0     # seconds: a session not ready by then is logged as far as it got


@contextlib.contextmanager
def create_timing() -> Iterator[dict[str, Any]]:
    """Time a session's start, step by step (create_step), and log what each
    took as a "create detail" line, as a resume logs its "resume detail"
    (debuglog.recovery_timing: staff only). Nested: the outer one's.
    A session it starts is followed until the app's terminal is attached to
    its pane and its CLI is up: its "ready detail" line (note_attached)."""
    outer = _create_steps.get()
    if outer is not None:
        yield outer
        return
    steps: dict[str, Any] = {}
    ready = _Ready(time.time())
    token, ready_token = _create_steps.set(steps), _ready_now.set(ready)
    began = time.monotonic()
    try:
        yield steps
    finally:
        _create_steps.reset(token)
        _ready_now.reset(ready_token)
        steps["total_s"] = time.monotonic() - began
        if "root" in steps:     # a supervisor launched (not a conflict or a refusal)
            ready.root, ready.answered = steps["root"], time.time()
            with _readying_lock:
                _readying[ready.root] = ready
            _log_steps("create detail", steps)


def following(root: str) -> bool:
    """Whether new session ``root`` is being followed to its "ready detail" line."""
    return root in _readying


def note_attached(db: DB, root: str, at: float, clicked: float | None = None) -> bool:
    """The app's word that new session ``root``'s terminal is attached to its
    pane, at ``at``, its start clicked at ``clicked`` (the app's clock: this
    Mac's). Logs its "ready detail" line once its CLI is up too. False for a
    session not being followed (not started here, or already logged)."""
    with _readying_lock:
        r = _readying.get(root)
        if r is None:
            return False
        r.attached, r.clicked = at, clicked if clicked is not None else r.clicked
    _settle(db, r, time.time())
    return True


def note_ready(db: DB) -> None:
    """Log the "ready detail" line of each new session the app has attached to
    (note_attached) whose CLI is up now; one not there within READY_LINGER, as
    far as it got. The daemon's reads call this; with no session starting it
    reads nothing."""
    if not _readying:
        return
    with _readying_lock:
        pending = list(_readying.values())
    now = time.time()
    for r in pending:
        _settle(db, r, now)


def _settle(db: DB, r: _Ready, now: float) -> None:
    """Log ``r``'s "ready detail" line, once, when both the app's terminal is
    attached and its CLI is up (its start hook ran), or READY_LINGER after its
    start request, as far as it got."""
    raw = db.mark(r.root, agents.CLI_STARTED_MARK) if r.window is not None else None
    try:
        cli_started = float(raw) if raw else None
    except ValueError:
        cli_started = None
    if cli_started is not None and cli_started < r.began:
        cli_started = None      # an earlier start's
    if (r.attached is None or cli_started is None) and now - r.began < READY_LINGER:
        return
    with _readying_lock:
        if _readying.pop(r.root, None) is None:
            return              # logged already
    _log_steps("ready detail", r.detail(cli_started))


@contextlib.contextmanager
def create_step(name: str) -> Iterator[None]:
    """Add the seconds the block takes to the start being timed, if any."""
    steps = _create_steps.get()
    if steps is None:
        yield
        return
    began = time.monotonic()
    try:
        yield
    finally:
        steps[name] = steps.get(name, 0.0) + time.monotonic() - began


def _log_steps(what: str, steps: dict[str, Any]) -> None:
    root = steps.pop("root", None)
    detail = {k: round(v, 3) if isinstance(v, float) else v for k, v in steps.items()}
    with debuglog.recovery_timings():
        debuglog.recovery_timing(log, "brindle: session %s %s: %s", root or "-", what, detail)


def after_launch(work: Callable[[], None]) -> None:
    """Run what a new session's supervisor doesn't need to start (its
    worktree's setup, its code map's rebuild) once it has started, on a
    thread of its own: the start answers without waiting for it, and none of
    the request's deadline applies (the thread starts with a fresh context)."""
    threading.Thread(target=work, name="brindle-after-launch").start()


def _finish_start(root_id: str, refreshes: list[tuple[str, str | None]],
                  finish: Callable[[], Any] | None) -> None:
    steps: dict[str, Any] = {"root": root_id}
    began = time.monotonic()
    for checkout, repo in refreshes:
        try:
            codemap.refresh_later(checkout, repo)
        except Exception:  # noqa: BLE001 - an optional rebuild never keeps the setup from running
            log.exception("brindle: rebuilding session %s's code map failed", root_id)
    steps["codemap_refresh_s"] = time.monotonic() - began
    if finish is not None:
        began = time.monotonic()
        try:
            result = finish()
        except Exception:  # noqa: BLE001 - the session runs either way
            log.exception("brindle: setting up session %s's worktree failed", root_id)
        else:
            if result is not None and not result.ok:
                log.warning("brindle: session %s's worktree setup failed: %s", root_id, result.log)
        steps["setup_s"] = time.monotonic() - began
    _log_steps("create after-launch detail", steps)


def _places_irreversibly(repo_root: str, branch: str | None, worktree: str | None, choice: str | None) -> bool:
    """Whether placing this start can't be undone if its launch is then refused:
    it pauses a running session ("p") or creates a worktree ("n", or a branch
    or worktree path that has none yet)."""
    if branch or worktree:
        if worktree:
            return not (Path(worktree).expanduser().resolve() / ".git").exists()
        return not git.worktree_for_branch(git.main_repo_root(repo_root), branch)
    return choice in ("p", "n")


def _launch_checks(db: DB, ws: Workspace, provider: str | None, model: str | None,
                   profile: str | None) -> tuple[str, dict[str, Any]]:
    """The supervisor's provider for a lead starting in ``ws``, and for a
    native lead its route and that route's key values ({"route", "credentials"}),
    resolved against ``ws`` as it is now, after the launch's preflight. Raises
    when it can't start."""
    with create_step("provider_s"):
        provider = supervisor_provider(ws.repo_root, provider)
    if provider is None:
        raise no_usable_provider()
    route, lead = None, {}
    if provider == "native":
        with create_step("route_s"):
            route, credentials = native_route(db, ws, model=model, profile=profile)
        lead = {"route": route, "credentials": credentials}
    with create_step("preflight_s"):
        problems = preflight(agents.SUPERVISOR, provider, ws.repo_root, **lead)
    if problems:
        raise ServiceError("unavailable", "; ".join(problems), 503)
    return provider, lead


def _with_files(db: DB, ws: Workspace, provider: str, prompt: str | None, attachments: list[dict[str, str]],
                notes: list[Note], saved: list[str]) -> str:
    """The first message with its files, saved in ``ws``, as the CLI's file references. The session is placed by
    now (another may be paused for it), so one that can't be saved doesn't stop the start: the message says so."""
    from brindle import attachments as files
    from brindle import identity_lock, providers

    identity_lock.ensure_workspace(db, ws)
    cli = providers.get_provider(provider)
    references, lost = [], []
    for a in attachments:
        try:
            attached = files.attach(ws.path, cli, a)
            saved.extend(attached["paths"])
            references.append(attached["text"])
        except ServiceError as exc:
            lost.append(files.safe_name(a["name"]))
            notes.append(Note(f"! {exc}", "warn"))
    lines = [prompt or "Look at the attached files."]
    if references:
        lines.append(" ".join(references))
    if lost:
        lines.append(f"(brindle couldn't save these attached files: {', '.join(lost)}. Ask me for them if you need them.)")
    return "\n".join(lines)


def start(db: DB, repo_root: str, *, provider: str | None = None, prompt: str | None = None,
          watch: bool = True, autopilot: bool | None = None, branch: str | None = None,
          worktree: str | None = None, choice: str | None = None,
          session_id: str | None = None, fetched: Future[str] | None = None,
          defer: bool = False, model: str | None = None, profile: str | None = None,
          preset: str | None = None, write_files: bool = False,
          before_launch: Callable[[], None] | None = None,
          on_row: Callable[[Agent], None] | None = None,
          new_branch: bool = False,
          attachments: list[dict[str, str]] | None = None) -> Started | Opened | Conflict:
    """A fresh supervisor session in ``repo_root``'s checkout, or (with
    ``branch``/``worktree``) in that worktree. With a session already running
    in the repo, a Conflict until ``choice`` and ``session_id`` say what to do
    (see place); only "p" pauses one, "a" starts this one alongside them.

    Only what the supervisor needs runs before it starts: a new worktree's
    setup commands and its code map's rebuild (graphify, which takes every
    core) run after, on their own thread (after_launch). ``fetched``: a new
    worktree's start point already being fetched (prefetch). ``defer``: the
    answer comes once the session's row exists and its CLI starts behind it
    (a failed launch marks the session failed and says why on the bus, see
    agents._launch_deferred); a caller that prints errors (the CLI) leaves it off.
    ``model`` and ``profile``: the person's pick for a lead on brindle's own
    loop (provider "native"; see native_route). ``preset`` and ``write_files``:
    a session preset for the new session (launch; an accepted work request's,
    docs/design/team-chat/spec.md 5.12). ``on_row``: called with the new session's
    agent once its row exists and before its CLI starts (a caller records the
    root there, so a stop after the launch can resume on it); if it raises, the
    session is marked failed and nothing launches. ``new_branch`` (with
    ``branch``): the session gets a new worktree on a new branch, never a
    checkout that is there already (workspaces.checkout_for). ``attachments``:
    files ({name, data_base64}) the first message comes with, saved in the
    session's checkout and named at its end."""
    with create_timing() as steps, codemap.refreshes_held() as refreshes:
        notes: list[Note] = []
        finish, fresh = None, False
        checked = None
        if _places_irreversibly(repo_root, branch, worktree, choice):
            # Placing would pause a running session ("p") or create a worktree: check
            # the launch first, against the checkout's environment as it is now, and
            # launch on what was checked. Pausing can close the tmux session (or the
            # server) whose environment held the key, and a new worktree's session
            # never had it, so the key values checked go to the lead's pane as they are.
            checked = _launch_checks(db, workspaces.adopt_root(db, repo_root), provider, model, profile)
        if branch or worktree:
            deferred: list[Callable[[], Any]] = []
            with create_step("place_s"):
                ws = workspaces.checkout_for(db, repo_root, branch=branch, worktree=worktree, deferred=deferred,
                                             **({"fresh": True} if new_branch else {}))
            finish = deferred[0] if deferred else None
        else:
            with create_step("place_s"):
                got = place(db, workspaces.adopt_root(db, repo_root), choice, session_id, fetched=fetched)
            if not isinstance(got, Placed):
                return got
            ws, notes, finish, fresh = got.workspace, got.notes, got.finish, got.fresh
            if not fresh:     # a worktree cut just now is on origin's tip already
                with create_step("tidy_s"):
                    ws, more = tidy_branch(db, ws)
                notes = notes + more
        provider, lead = checked or _launch_checks(db, ws, provider, model, profile)
        route = lead.get("route")
        with create_step("pause_transferred_s"):
            notes += pause_transferred(db, ws)
        if not fresh:
            with create_step("pull_main_s"):
                notes += pull_main(db, ws)
        saved: list[str] = []
        owned = False

        def row_created() -> None:
            nonlocal owned
            owned = True

        launch_steps: dict[str, float] = {}
        token = agents._launch_steps.set(launch_steps)
        try:
            if attachments:
                prompt = _with_files(db, ws, provider, prompt, attachments, notes, saved)
            with create_step("launch_s"):
                # After the chat's window exists and is recorded: the cull's session
                # retention closes dropped sessions' windows by their stored pane ids,
                # which a freshly started tmux server hands out again from %0.
                if before_launch is not None:
                    before_launch()
                started = launch(db, ws, provider=provider, prompt=prompt, watch=watch, autopilot=autopilot,
                                 **({"route": route, "carried": lead["credentials"]} if route is not None else {}),
                                 **({"preset": preset, "write_files": write_files} if preset else {}),
                                 **({"on_row": on_row} if on_row is not None else {}),
                                 **({"on_created": row_created} if attachments else {}),
                                 defer=(lambda: cull_detached(ws.repo_root)) if defer else None)
        except BaseException:
            if not owned:
                for path in saved:
                    with contextlib.suppress(OSError):
                        Path(path).unlink()
            raise
        finally:
            agents._launch_steps.reset(token)
        steps["root"] = started.agent.id
        if launch_steps:
            steps["launch_steps"] = {k: round(v, 3) for k, v in launch_steps.items()}
        if not defer:
            cull_detached(ws.repo_root)
    if refreshes or finish is not None:
        held = list(refreshes)
        after_launch(lambda: _finish_start(started.agent.id, held, finish))
    started.notes = notes
    return started


# -- continue ----------------------------------------------------------------


def continue_workspace(db: DB, cwd: str) -> Workspace:
    """The checkout (or, outside git, the scratch session) ``continue`` works in."""
    try:
        git.main_repo_root(cwd)
    except git.GitError:
        ws = scratch.for_origin(db, cwd)
        if ws is None:
            raise ServiceError("not_found", "no scratch session started from this folder to continue; "
                               "run `brindle` to start one", 404)
        return ws
    return workspaces.adopt_root(db, cwd)


def clear_credentials_block(db: DB, root_id: str) -> bool:
    ap = db.get_autopilot(root_id)
    if not ap or ap.state != "blocked":
        return False
    note = (ap.note or "").lower()
    if "credential" not in note and "sign in" not in note and "api key" not in note and "auth" not in note:
        return False
    tree = agents.tree(db, root_id)
    failed = [a for a in tree if a.status == "failed" and _has_checkout(db, a)]
    if failed:
        return False
    db.update_autopilot(root_id, state="running", note=None)
    return True


def _has_checkout(db: DB, a: Agent) -> bool:
    home = db.get_workspace(a.workspace_id)
    return home is not None and os.path.isdir(home.path)


def _in_a_pane(a: Agent, *, launched: bool = False) -> bool:
    return any(p.agent == a.id and p.alive and (p.launched or not launched) for p in tmux.agent_panes())


def _gone(db: DB, a: Agent | None) -> bool:
    """Whether chat ``a``, still marked at work, has lost its pane or had it taken by a newer
    agent (tmux reuses ids after a restart): cull's rule for a chat that is gone."""
    if not (a and a.status not in ("paused", "failed", "done") and a.dismissed_at is None
            and a.tmux_window and agents.runs_process(a) and agents.same_server(a)):
        return False
    if agents.owns_pane(db, a):     # a pane merely not alive may be one still being launched
        if agents.is_alive(a) or time.time() - max(a.created_at, a.status_since or 0) <= agents.LAUNCH_GRACE:
            return False
    return not _in_a_pane(a)        # else it runs in another pane than the one recorded


def _working(db: DB, a: Agent) -> bool:
    """Whether ``a`` still has a pane or a process of its own at work, whatever its status says."""
    return _in_a_pane(a) or (agents.runs_process(a) and agents.alive_or_starting(a) and agents.owns_pane(db, a))


class _LeftAlone(ServiceError):
    """A gone chat that can't be settled just now; the message says why."""

    def __init__(self, message: str):
        super().__init__("conflict", message, 409)


def _check_can_relaunch(db: DB, root_id: str, recovery_env: dict[str, str], ended: list[Agent],
                        spared: set[str]) -> None:
    """Refuse what a resume would refuse, before anything is stopped or merged for it.
    ``ended``: members about to be recorded as paused, so about to be relaunched too."""
    from brindle import identity_lock

    if agents.preset_missing(db, root_id):
        agents.resume(db, root_id, recovery_env=recovery_env)     # launches nothing: it stops the session
        raise ServiceError("conflict", f"Session {root_id} can't be continued: its permission preset "
                           "is gone.", 409)
    reported = [m for m in ended if m.status == "done" or (m.mode != "interactive" and m.result is not None)]
    for a in agents.resume_candidates(db, root_id) + [m for m in ended if m not in reported]:
        if a.id not in spared:
            identity_lock.ensure(a)


def _relaunch(db: DB, root_id: str, recovery_env: dict[str, str],
              before_merge: Callable[[], list[Note]] = list) -> tuple[list[Agent], list[str], list[Note]]:
    """Resume session ``root_id``, holding its resume lock throughout, so what is read here
    still holds when main is merged and agents are launched. Returns what was relaunched,
    what failed to, and the notes.

    A chat that is gone is first recorded as paused, as cull would, but members still running
    are left as they are, and not relaunched. No window or tmux session is closed (the person may have a shell in
    it); what is left of the members recorded is stopped, so nothing keeps acting beside their
    relaunch. _LeftAlone if that can't be done."""
    from brindle import procs, session_switch

    with ExitStack() as lock:
        try:    # don't wait to settle a gone chat: a resume under way is relaunching it
            lock.enter_context(agents.resume_lock(root_id, wait=not _gone(db, db.get_agent(root_id))))
        except BlockingIOError:
            raise _LeftAlone(f"Session {root_id} is still being resumed elsewhere; "
                             "try again once that finishes.") from None
        # Read again, before anything is touched: the wait may have outlasted the session.
        root = db.get_agent(root_id)
        if root is None:
            raise ServiceError("not_found", f"Session {root_id} was removed while waiting to resume it.", 404)
        session_switch.check_ready_to_resume(db, root_id)     # moved, or switching
        gone = _gone(db, root)
        # A worker still at work under a chat that isn't: a resume would close a failed one's pane.
        spared = {m.id for m in agents.tree(db, root_id)[1:]
                  if m.status != "paused" and _working(db, m)} if gone or root.status == "paused" else set()
        ended = []
        if gone:
            # A member with no process of its own (a subagent) ended with the chat.
            ended = [m for m in agents.tree(db, root_id)
                     if m.id == root_id or (m.id not in spared and not _working(db, m))]
        _check_can_relaunch(db, root_id, recovery_env, ended, spared)
        if ended:
            try:
                procs.stop([m.id for m in ended], grace=2.0)
            except (spawn.Busy, subprocess.TimeoutExpired, OSError):    # includes procs.Unlisted
                log.warning("brindle: couldn't check what session %s left running", root_id, exc_info=True)
                raise _LeftAlone(f"Session {root_id} was left as it is: its old processes couldn't be "
                                 "checked just now; try again.") from None
            # Preserve a failed launch's diagnosis without pausing its live workers.
            if agents.ended_at_launch(db, root, pause_workers=False):
                ended = [m for m in ended if m.id != root_id]
            view.record_stopped(db, ended)
        notes = before_merge()
        root = db.get_agent(root_id)
        home = db.get_workspace(root.workspace_id)
        # A healthy chat must not have main merged under it: only one this resume relaunches.
        if home and (root.status == "failed"
                     or (root.status == "paused" and not _in_a_pane(root, launched=True))):
            notes += pull_main(db, home)
        tried = {a.id for a in agents.resume_candidates(db, root_id)} - spared
        only = {a.id for a in agents.tree(db, root_id)} - spared if spared else None
        resumed = agents.resume(db, root_id, only=only, recovery_env=recovery_env)
        clear_credentials_block(db, root_id)
        if home:
            _start_local_models(home.repo_root)
        # A worker that fails to launch is only marked failed, so it isn't in ``resumed``.
        # One whose checkout is gone can't be relaunched, so it isn't named.
        failed = [a.id for a in agents.tree(db, root_id)
                  if a.id in tried and a.status == "failed" and _has_checkout(db, a)]
        if failed:
            notes.append(Note(f"! Couldn't restart {', '.join(failed)}; "
                              f"run `brindle continue {root_id}` to try again.", "warn"))
        return resumed, failed, notes


def continue_(db: DB, ws: Workspace, session_id: str | None = None, *,
              ask: bool = False) -> Continued | Conflict:
    """Pick up a paused session in ``ws``'s repo (``session_id``: one whose id
    starts with it; else the newest, or with ``ask`` and several paused, a
    Conflict listing them). A live session there with failed agents (or the
    one ``session_id`` names) gets those restarted instead. Other sessions
    live in the checkout keep running either way."""
    from brindle import keystore, secrets, session_switch

    match = None
    if session_id:
        named = [a for home in db.find_workspaces(ws.repo_root) for a in db.list_agents(home.id)
                 if a.parent_id is None and a.mode == "interactive" and a.id.startswith(session_id)]
        match = next((a for a in named if a.id == session_id), named[0] if len(named) == 1 else None)
        if match:
            session_switch.check_ready_to_resume(db, match.id)

    def running(a: Agent) -> bool:
        return agents.is_alive(a) and agents.owns_pane(db, a)

    chats = (a for a in reversed(db.list_agents(ws.id))
             if a.mode == "interactive" and (not session_id or a.id.startswith(session_id))
             and not db.mark(a.id, sessions_mod.TRANSFERRED_TO)
             and (a.status == "failed" or running(a)))
    live = None if session_id else agents.find_running(db, ws, "supervisor")
    if not live or db.mark(live.id, sessions_mod.TRANSFERRED_TO) or not agents.owns_pane(db, live):
        live = next(chats, None)
    # A named session can be running in any of the repo's workspaces. Only a live
    # one that still owns its pane (tmux reuses ids after a restart): the rest are
    # paused()'s to resume.
    elsewhere = bool(not live and match and not db.mark(match.id, sessions_mod.TRANSFERRED_TO)
                     and running(match))
    if elsewhere:
        live = match
    live_needs_recovery = False
    if live:
        workers = agents.tree(db, live.id)
        # One whose checkout is gone can't be relaunched: it mustn't keep this session "recovering".
        failed_workers = [a for a in workers if a.status == "failed" and _has_checkout(db, a)]
        ap = db.get_autopilot(live.id)
        is_blocked = ap and ap.state == "blocked"
        if failed_workers or is_blocked or live.status == "failed":
            live_needs_recovery = True

    recovery_env = {k: os.environ[k] for k in keystore.known_names() if k in os.environ and os.environ[k] and not secrets.is_job_secret(k)}

    if live and (live.id.startswith(session_id) if session_id else live_needs_recovery):
        resumed, failed, notes = _relaunch(db, live.id, recovery_env)
        state = "running" if not live_needs_recovery and not resumed and not failed else "recovered"
        return Continued(state, db.get_agent(live.id) or live, db.get_workspace(live.workspace_id) or ws,
                         len(resumed), notes=notes)

    # A gone chat is offered like a paused one, ahead of them (it was at work last), but
    # recorded as paused only if it is the one resumed: the rest are cull's.
    gone = {a.id for home in db.find_workspaces(ws.repo_root) for a in db.list_agents(home.id)
            if a.parent_id is None and a.mode == "interactive" and _gone(db, a)}
    available = sorted(sessions_mod.paused(db, ws.repo_root, also=gone), key=lambda s: s.root.id not in gone)
    order = available
    if session_id and available:
        order = [s for s in available if s.root.id.startswith(session_id)]
        if len(order) != 1:
            raise ServiceError("not_found", f"no single paused session matches {session_id!r}. Available:\n  "
                               + "\n  ".join(describe(s) for s in available), 404)
    elif len(available) > 1 and ask:
        return Conflict("paused", "Paused sessions:", PAUSED_CHOICES, available)
    left: dict[str, str] = {}     # gone chats that couldn't be settled: why
    for chosen in order:
        try:
            resumed, _, notes = _relaunch(db, chosen.root.id, recovery_env,
                                          before_merge=lambda: pause_transferred(db, ws))
        except _LeftAlone as why:
            left[chosen.root.id] = str(why)
            continue
        others = [s for s in available if s.root.id != chosen.root.id and s.root.id not in left]
        return Continued("resumed", db.get_agent(chosen.root.id) or chosen.root, chosen.workspace,
                         len(resumed), chosen, others, [Note(why, "warn") for why in left.values()] + notes)

    if left and (session_id or not live):     # not "no such session": there is one, and why it was left
        raise ServiceError("conflict", " ".join(left.values()), 409)
    if not live:
        raise ServiceError("not_found", NO_PAUSED, 404)
    skipped = [Note(why, "warn") for why in left.values()]
    # Not restarted here (they may be held on purpose), so say how.
    paused = [a.id for a in agents.resume_candidates(db, live.id)
              if a.id != live.id and a.status == "paused" and a.dismissed_at is None and _has_checkout(db, a)
              and a.mode != "review"]     # an old round's reviewer holds no work to restart
    if paused:
        skipped.append(Note(f"Still paused: {', '.join(paused)}. `brindle continue {live.id}` restarts them."))
    return Continued("running", live, ws, notes=skipped)


# -- hand over and list --------------------------------------------------------


def session_root(db: DB, cwd: str) -> str:
    """This repo's current session: the one the calling agent belongs to,
    else the newest running here, else the newest paused one."""
    from brindle import autopilot as pilot

    try:
        ws = workspaces.adopt_root(db, cwd)
    except git.GitError:
        ws = scratch.for_origin(db, cwd) or workspaces.current(db)
        if ws is None:
            raise ServiceError("not_found", "no brindle session here", 404)
    if caller := os.environ.get("BRINDLE_AGENT_ID"):
        # Several sessions can run in one checkout: a command from a session's
        # pane means that session, not the newest.
        root = db.get_agent(pilot.root_of(db, caller))
        home = db.get_workspace(root.workspace_id) if root else None
        if home and home.repo_root == ws.repo_root:
            return root.id
    live = agents.find_running(db, ws, "supervisor")
    if live:
        return live.id
    found = sessions_mod.paused(db, ws.repo_root)
    if found:
        return found[0].root.id
    raise ServiceError("not_found", "no brindle session here. Run `brindle` to start one.", 404)


def handover(db: DB, cwd: str, to: str, note: str | None = None) -> Handed:
    """Hand this repo's session to a new supervisor on the branch or worktree ``to``."""
    from brindle import session_switch

    root_id = session_root(db, cwd)
    session_switch.check_may_move(db, root_id)      # before a checkout is made for it
    dest = workspaces.checkout_for_target(db, cwd, to)
    h = sessions_mod.handover_to(db, root_id, dest, note)
    cull_detached(dest.repo_root)
    return Handed(root_id, h.agent, dest, h.why)


def transfer_to_repo(db: DB, ws: Workspace, target_path: str, branch: str | None = None,
                     keep_running: str | None = None) -> scratch.Transferred:
    """Move a scratch session's work onto a new branch of the repository at
    ``target_path``. ``keep_running``: a chat to leave up so it can deliver the
    reply (the next session started in the target pauses it)."""
    if not scratch.is_scratch(ws.path):
        raise ServiceError("invalid", "This isn't a scratch session; the work is already in a real repository.")
    try:
        return scratch.transfer(db, ws, target_path, branch, keep_running=keep_running)
    except (scratch.ScratchError, git.GitError, workspaces.WorkspaceError) as e:
        raise ServiceError("conflict", str(e), 409) from e


def list_(db: DB, repo_root: str) -> list[Paused]:
    """Paused sessions in ``repo_root``, newest first, with the disk their worktrees use."""
    out = []
    for s in sessions_mod.paused(db, repo_root):
        # Members can share a workspace (a worker and its reviewer): count each once.
        spaces = {m.workspace_id: db.get_workspace(m.workspace_id) for m in s.members[1:]}
        size = sum(sessions_mod.disk_usage(w.path) for w in spaces.values()
                   if w and w.kind == "worktree" and os.path.isdir(w.path))
        out.append(Paused(s, size))
    return out


# -- workspaces and agents -------------------------------------------------------


def ls(db: DB, repo_root: str | None = None) -> list[tuple[Workspace, dict[str, Any]]]:
    """The sessions' workspaces (every repo's with no ``repo_root``), each
    with its view.workspace_entry."""
    panes = tmux.list_panes()
    return [(ws, view.workspace_entry(db, ws, panes=panes))
            for ws in view.session_workspaces(db, repo_root)]


def close(db: DB, agent_id: str) -> tuple[Agent, bool]:
    """Hide an agent from the dashboard for good; True when it had to be stopped first."""
    panes = tmux.list_panes()
    target = agents.get(db, agent_id)
    was_running = agents.is_alive(target, panes) and agents.owns_pane(db, target)
    return agents.close(db, agent_id, panes), was_running


def close_session(db: DB, root_id: str) -> list[tuple[Agent, bool]]:
    """Close a session's supervisor and every agent under it, as ``close`` does
    one (branches and worktrees stay). Each comes back with whether it had to
    be stopped; agents already closed are skipped, so closing twice is a no-op.
    Then each of its workspaces' terminals left holding only an idle shell is
    ended (session_terminals.end_idle: on Windows each is a psmux server)."""
    root = agents.get(db, root_id)
    closed = []
    for a in agents.tree(db, root.id):
        if a.dismissed_at is None:
            try:
                closed.append(close(db, a.id))
            except agents.CloseUnconfirmed:
                continue
    session_terminals.end_idle(db, root.id)
    return closed


def close_exited(db: DB, repo_root: str | None = None) -> list[Agent]:
    """Close every agent (in ``repo_root``, else every repo) that has stopped or finished."""
    panes = tmux.list_panes()
    alive = view.live_agents(db, panes)
    candidates = [a for ws in db.find_workspaces(repo_root) for a in db.list_agents(ws.id)
                  if a.dismissed_at is None and (a.id not in alive or a.status == "done")]
    closed = []
    for a in candidates:
        try:
            agents.close(db, a.id, panes)
        except agents.CloseUnconfirmed:
            continue
        closed.append(a)
    return closed


def send(db: DB, agent_id: str, message: str, typed: bool = False) -> str:
    """Send the person's message to an agent (queued until it's idle).
    ``typed``: the app watched them key it in."""
    return agents.send_message(db, agent_id, message, person=True, typed=typed, answer_complete=True)


def merge(db: DB, ws: Workspace, squash: bool = False) -> str:
    """Merge the workspace branch into its base branch locally."""
    from brindle import autopilot, milestone_gate, pipeline

    home = session_sync.session_checkout(db, ws)
    with pipeline.base_lock(ws.repo_root, ws.base_branch):
        gate = milestone_gate.for_branch(db, ws)
        target, old, _, _ = pipeline.land_workspace(db, ws, squash, gate, track_base=home is not None)
        if home is not None:
            try:
                if old is not None:
                    autopilot.recheck_after_merge(db, home, old, git.head(target))
            except Exception:
                log.exception("couldn't schedule milestone rechecks after merging %s", ws.branch)
            session_sync.start_checks(db, home)
        return target


def unpushed_note(ws: Workspace, delete_branch: bool | None = None) -> str | None:
    """Before ``remove``: the branch has commits that are in neither its base nor its remote."""
    if not ws.base_branch or not os.path.isdir(ws.path) or delete_branch:
        return None
    try:
        st = git.status(ws.path, ws.base_branch)
    except git.GitError:
        return None  # e.g. the base branch is gone; the note is only a courtesy
    if st.ahead and st.unpushed != 0:
        return f"note: {ws.branch} has {st.ahead} commit(s) not in {ws.base_branch} and not pushed; the branch is kept."
    return None


def remove(db: DB, ws: Workspace, *, force: bool = False,
           delete_branch: bool | None = None) -> workspaces.Removed:
    """Stop a workspace's agents and remove its worktree (see workspaces.remove)."""
    return workspaces.remove(db, ws, force=force, delete_branch=delete_branch)
