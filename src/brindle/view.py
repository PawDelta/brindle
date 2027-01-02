"""What `brindle ls` and `brindle watch` show: one entry per workspace, with its
agents. Git fields are None when they can't be computed."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Literal, NamedTuple

from brindle import agents, bus, config, git, identity_lock, model_names, paths, pipeline, profiles, providers, signin_pause, status_cache, sweep_timing, tmux
from brindle import usage as usage_mod
from brindle.db import DB, NATIVE_SUBAGENT_STALE, Agent, NativeSubagent, Workspace
from brindle.native import route as native_route
from brindle.native import supervisor as native_supervisor
from brindle.view_reads import ViewReads

log = logging.getLogger(__name__)

# How long a *finished* native subagent still shows "done" in the sidebar
# before disappearing entirely. Display-only, so it lives here rather than
# with NATIVE_SUBAGENT_STALE/_PRUNE_AFTER in db.py, which govern the table
# itself (when a "running" row counts as crashed, and when rows are dropped).
NATIVE_SUBAGENT_LINGER = 30
# Parent states where a subagent can never really be "running" any more:
# a paused or killed parent's own SubagentStop hooks never fire, and
# end_native_subagents (called from agents.pause/kill) may not have caught
# up yet, so this is a display-side backstop.
_PARENT_NOT_RUNNING = ("paused", "exited", "done")
# How long a session root (a supervisor chat) whose terminal is gone still
# shows as stopped before it leaves the sidebar, counted from its last status
# change. It stays resumable (`brindle continue`); it just stops cluttering the
# sidebar once none of its workers is running either. A newer session
# running in the same repo cuts this short: launching `brindle` pauses the old
# chat, and it shouldn't sit next to the new one.
STOPPED_ROOT_LINGER = NATIVE_SUBAGENT_LINGER
# A worktree that never had an agent is only treated as finished (see
# ``retired``) once it's this old, so one just made by hand isn't hidden
# before anything is started in it.
UNUSED_WORKTREE_GRACE = 600.0
# How much of a transcript's tail last_tool reads.
LAST_ACTIVITY_TAIL_BYTES = 65_536


def _ago(seconds: float) -> str:
    s = max(int(seconds), 0)
    if s < 90:
        return f"{s}s ago"
    if s < 90 * 60:
        return f"{s // 60}m ago"
    return f"{s // 3600}h ago"


def last_tool(transcript: str) -> str | None:
    """Name of the last tool call in the tail of a session transcript (Claude
    Code's or a native worker's JSONL). Reads only the last few KB."""
    try:
        with open(transcript, "rb") as f:
            f.seek(0, os.SEEK_END)
            f.seek(max(f.tell() - LAST_ACTIVITY_TAIL_BYTES, 0))
            tail = f.read().decode("utf-8", errors="ignore")
    except OSError:
        return None
    for line in reversed(tail.splitlines()):
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if not isinstance(entry, dict):
            continue
        blocks = (entry.get("message") or {}).get("content") if isinstance(entry.get("message"), dict) else None
        for b in reversed(blocks if isinstance(blocks, list) else []):
            if isinstance(b, dict) and b.get("type") == "tool_use" and b.get("name"):
                return str(b["name"])
        calls = entry.get("tool_calls")
        if isinstance(calls, list) and calls and isinstance(calls[-1], dict) and calls[-1].get("name"):
            return str(calls[-1]["name"])
    return None


def last_activity(a: Agent) -> str:
    """`` last: WebFetch 40s ago`` from the agent's transcript (its mtime is
    the last activity), or empty when it has none."""
    who = identity_lock.locked_by(a.id) if getattr(a, "id", None) else None
    if who:
        return f" locked: {who}"
    if not a.transcript_path:
        return ""
    try:
        age = time.time() - os.stat(a.transcript_path).st_mtime
    except OSError:
        return ""
    tool = last_tool(a.transcript_path)
    return f" last: {tool + ' ' if tool else ''}{_ago(age)}"


class GitCounts(NamedTuple):
    """A workspace's commits ahead of and behind its base, and its changed
    files; None where they aren't known."""
    ahead: int | None = None
    behind: int | None = None
    dirty: int | None = None


def _counts(st: git.Status) -> GitCounts:
    return GitCounts(st.ahead, st.behind, len(st.dirty_files))


def git_counts(ws: Workspace, now: float | None = None) -> GitCounts:
    """``ws``'s counts as ``status_cache.cached_status`` has them (git runs
    when nothing is cached); unknown when it has no base or git can't say."""
    if not ws.base_branch:
        return GitCounts()
    if not os.path.isdir(ws.path):
        status_cache.unreadable(ws.path)
        return GitCounts()
    try:
        return _counts(status_cache.cached_status(ws.path, ws.base_branch, now=now))
    except git.GitError:
        return GitCounts()


class KnownGit:
    """Git counts for a read that answers at once (the daemon's snapshot and
    inbox): what this process counted last (``status_cache.known``), else the
    counts stored for the very commits HEAD and the base refs name now
    (``db.git_counts``), else unknown. Starts no git and walks no tree; the
    workspaces whose count is missing or no longer stands are in ``pending``,
    with what was shown for them, for ``warm_later``."""

    def __init__(self, db: DB, now: float | None = None) -> None:
        self.stored = db.git_counts()
        self.now = now
        self.pending: list[tuple[Workspace, GitCounts]] = []
        self._seen: dict[str, GitCounts] = {}

    def __call__(self, ws: Workspace) -> GitCounts:
        if ws.id not in self._seen:
            self._seen[ws.id] = self._look(ws)
        return self._seen[ws.id]

    def _look(self, ws: Workspace) -> GitCounts:
        if not ws.base_branch or not os.path.isdir(ws.path):
            return GitCounts()
        st, stands = status_cache.known(ws.path, ws.base_branch, now=self.now)
        if st is not None or stands:
            shown = GitCounts() if st is None else _counts(st)   # None standing: its base names no commit
            if not stands:
                self.pending.append((ws, shown))   # the last count, until it is counted again
            return shown
        row = self.stored.get(ws.id)
        shown = GitCounts()
        if row is not None and row["base_branch"] == ws.base_branch and \
                (row["head"], row["local_base"], row["origin_base"]) == status_cache.commits(ws.path, ws.base_branch):
            shown = GitCounts(row["ahead"], row["behind"], row["dirty"])
        self.pending.append((ws, shown))
        return shown


GIT_KNOWN_EVENT = "workspace.git"
_warming_lock = threading.Lock()
_warming: set[str] = set()      # ids of the workspaces a warm_later is counting


def warm_later(pending: list[tuple[Workspace, GitCounts]]) -> threading.Thread | None:
    """Count the workspaces a ``KnownGit`` read had no live count for, on a
    thread of their own (the reader has already answered), store the counts,
    and publish ``workspace.git`` in each repo where one came out other than
    shown (the app then reads its snapshot again: a merged worktree leaves the
    sidebar, say). One already being counted is left to that count. Returns
    the thread, None when there was nothing to count."""
    with _warming_lock:
        todo = [(ws, shown) for ws, shown in pending if ws.id not in _warming]
        _warming.update(ws.id for ws, _ in todo)
    if not todo:
        return None
    thread = threading.Thread(target=_warm_and_tell, args=(todo,), name="brindle-git-counts", daemon=True)
    thread.start()
    return thread


# The statuses agents.screen_status may correct from a screen.
_SCREEN_READ_STATUSES = ("starting", "idle", "processing", "waiting")
_reading_lock = threading.Lock()
_reading: set[str] = set()      # ids of the agents a read_screens_later is reading


def read_screens_later(rows: list[dict]) -> threading.Thread | None:
    """Correct the status of the running agents that ``rows`` (a
    ``snapshot`` rendered without reading screens) show, from their screens
    (``agents.reconcile``, a tmux capture each), on a thread of their own:
    read in the snapshot, a slow capture (a tmux server busy opening a new
    session's window, a loaded machine) held the rendering and every read
    queued behind it. A status the screen corrects is published
    (``agent.status``), and the app reads its snapshot again. One already
    being read is left to that read. Returns the thread, None when there was
    nothing to read."""
    ids = [a["id"] for ws in rows for a in ws["agents"]
           if not a.get("locked") and a.get("status") in _SCREEN_READ_STATUSES]
    with _reading_lock:
        todo = [agent_id for agent_id in dict.fromkeys(ids) if agent_id not in _reading]
        _reading.update(todo)
    if not todo:
        return None
    thread = threading.Thread(target=_read_screens, args=(todo,), name="brindle-screens", daemon=True)
    thread.start()
    return thread


@sweep_timing.timed("read_screens")
def _read_screens(ids: list[str]) -> None:
    try:
        db = DB()
        try:
            for agent_id in ids:
                a = db.get_agent(agent_id)
                if a is None or past_worker(a) or not agents.runs_process(a):
                    continue
                try:
                    agents.reconcile(db, a, samples=1)
                except Exception:  # noqa: BLE001 - one agent's screen never stops the others'
                    log.exception("brindle: couldn't read the screen of %s", agent_id)
        finally:
            db.conn.close()
    except Exception:  # noqa: BLE001 - a status correction is a display extra; the next read tries again
        log.exception("brindle: couldn't read agents' screens")
    finally:
        with _reading_lock:
            _reading.difference_update(ids)


def store_counts(db: DB, workspaces: list[Workspace]) -> None:
    """Store the counts this process has for each of ``workspaces``
    (``status_cache.counted``) where they differ from those stored, for the
    next process's ``KnownGit``."""
    stored = None
    for ws in workspaces:
        got = status_cache.counted(ws.path, ws.base_branch) if ws.base_branch else None
        if got is None:
            continue
        stored = db.git_counts() if stored is None else stored
        row = stored.get(ws.id)
        counts = _counts(got[1])
        if row is None or (row["base_branch"], (row["head"], row["local_base"], row["origin_base"]),
                           GitCounts(row["ahead"], row["behind"], row["dirty"])) != (ws.base_branch, got[0], counts):
            db.set_git_counts(ws.id, ws.base_branch, got[0], *counts)


@sweep_timing.timed("count_git_later")
def _warm_and_tell(todo: list[tuple[Workspace, GitCounts]]) -> None:
    try:
        status_cache.warm([(ws.path, ws.base_branch) for ws, _ in todo])
        db = DB()
        try:
            told: dict[str, Workspace] = {}
            for ws, shown in todo:
                if git_counts(ws) != shown:    # cached by warm (warm leaves a single one to this)
                    told.setdefault(ws.repo_root, ws)
            store_counts(db, [ws for ws, _ in todo])
            for ws in told.values():
                bus.publish_ws(db, GIT_KNOWN_EVENT, ws)
        finally:
            db.conn.close()
    except Exception:  # noqa: BLE001 - the counts are a display extra; the next read tries again
        log.exception("brindle: couldn't count workspaces' git status")
    finally:
        with _warming_lock:
            _warming.difference_update(ws.id for ws, _ in todo)


def workspace_entry(db: DB, ws: Workspace, *, detail: bool = False,
                    native_subagents: dict[str, list[NativeSubagent]] | None = None,
                    now: float | None = None,
                    panes: dict[str, bool] | None = None,
                    agent_list: list[Agent] | None = None,
                    alive: set[str] | None = None,
                    read_screens: bool = True,
                    counts: GitCounts | None = None) -> dict:
    """``agent_list`` limits the agents shown (default: all of ``ws``'s);
    ``alive`` is the ids of the ones known to be running, when the caller
    has already worked that out (see ``snapshot``). ``read_screens``: as
    for ``agent_entry``. ``counts``: its git counts, when the caller has them
    (default: ``git_counts``)."""
    ahead, behind, dirty = git_counts(ws, now) if counts is None else counts
    return {
        "id": ws.id,
        "name": ws.name,
        "branch": ws.branch,
        "base_branch": ws.base_branch,
        "path": ws.path,
        "ahead": ahead,
        "behind": behind,
        "dirty": dirty,
        "agents": [
            agent_entry(db, a, detail=detail,
                       native_subagents=None if native_subagents is None else native_subagents.get(a.id, []),
                       now=now, panes=panes, alive=None if alive is None else a.id in alive,
                       read_screen=read_screens, repo_root=ws.repo_root)
            for a in (db.list_agents(ws.id) if agent_list is None else agent_list)
        ],
    }


def _visible_native_subagents(subs: list[NativeSubagent], now: float) -> list[dict]:
    out = []
    for s in subs:
        if s.ended_at is None:
            if now - s.started_at > NATIVE_SUBAGENT_STALE:
                continue
        elif now - s.ended_at > NATIVE_SUBAGENT_LINGER:
            continue
        out.append({"id": s.id, "agent_type": s.agent_type, "started_at": s.started_at,
                    "ended_at": s.ended_at})
    return out


def _agent_role(a: Agent, repo_root: str | None) -> str | None:
    """The role of ``a``'s agent if it is composed, else of its profile
    (profiles.base_role); None when it can't be read."""
    try:
        return profiles.base_role(a.agent or a.profile, repo_root)
    except Exception:  # noqa: BLE001 - a display extra: a bad profile file never breaks the sidebar
        log.exception("brindle: couldn't read the role of %s", a.profile)
        return None


def _native_base_profile(a: Agent, repo_root: str | None) -> profiles.Profile | None:
    if a.provider != "native":
        return None
    try:
        return profiles.load_profile(a.profile, repo_root)
    except (KeyError, OSError, ValueError):
        return None


def _agent_surface(profile: profiles.Profile | None) -> Literal["native", "terminal"]:
    if profile is None:
        return "terminal"
    try:
        enabled = config.user_settings().get("native_view")
    except (OSError, ValueError):
        return "terminal"
    if enabled is not True and enabled != "on":
        return "terminal"

    if profile.auth != "subscription" and not profiles.subscription_token_problem(profile):
        return "native"
    return "terminal"


def _native_meter(a: Agent, profile: profiles.Profile, repo_root: str | None, u) -> dict:
    """What the drawn session view's header says of a native agent: its route
    (``route``, ``local``): where its last request went, else its profile's;
    its tokens (``tokens_total``) and, when every billed request's price is
    known on the route it took, an estimate of what they cost (``cost_usd``)
    with the date of the rates behind it (``cost_as_of``)."""
    from brindle import pricing

    configured = native_route.of_profile(profile)

    def route_of(where) -> native_route.Route:
        return native_route.of(*where) if any(where) else configured

    spent = native_route.spend(a.transcript_path) if a.transcript_path else native_route.Spend()
    r = route_of(spent.last) if spent.last else configured
    out: dict = {"route": r.label, "local": r.local}
    if u is None or not u.total:
        return out
    out["tokens_total"] = u.total
    overrides = pricing.repo_overrides(repo_root)
    cost, as_of = 0.0, None
    for (*where, model), (input_tokens, output_tokens, cache_read) in spent.by.items():
        taken = route_of(tuple(where))
        if taken.local:
            continue    # nothing billed
        estimate = pricing.route_estimate(taken.api, model or profile.model, region=taken.region,
                                          list_price=taken.list_price, extra=overrides)
        if estimate is None:
            return out  # one request's price unknown: tokens only, never a partial sum
        cost += estimate.price.cost(input_tokens, output_tokens, 0, cache_read)
        as_of = max(as_of, estimate.as_of) if as_of else estimate.as_of
    if as_of is not None:
        out["cost_usd"] = cost
        out["cost_as_of"] = as_of.isoformat()
    return out


def agent_entry(db: DB, a: Agent, *, detail: bool = False,
                native_subagents: list[NativeSubagent] | None = None,
                now: float | None = None,
                panes: dict[str, bool] | None = None,
                alive: bool | None = None, read_screen: bool = True,
                repo_root: str | None = None) -> dict:
    """``read_screen``: correct a running agent's status from its screen
    (agents.reconcile, a tmux capture); False takes the status as recorded.
    ``repo_root``: where its profile is looked up (default: its workspace's repo)."""
    if repo_root is None:
        ws = db.get_workspace(a.workspace_id)
        repo_root = ws.repo_root if ws else None
    role = _agent_role(a, repo_root)
    base_profile = _native_base_profile(a, repo_root)
    recorded = native_supervisor.recorded_route(db, a, base_profile) if base_profile is not None else None
    profile = recorded or base_profile
    if profile is not None and profile.provider != "native":
        profile = None
    surface = _agent_surface(profile)
    who = identity_lock.locked_by(a.id)
    if who:
        # Another identity's session: structure only, nothing read from its
        # conversation (usage, last activity, unread messages, subagents).
        entry = {"id": a.id, "profile": a.profile, "provider": a.provider,
                 "status": f"locked: {who}", "mode": a.mode, "locked": who, "role": role, "surface": surface}
        if detail:
            entry.update(parent_id=a.parent_id, dismissed_at=a.dismissed_at, status_since=a.status_since, pending=0,
                         reported=a.result is not None, window=None, tmux_server=None,
                         headless=bool(a.headless), subagents=[])
        return entry
    # Usage is a display extra: a bad transcript must never break the sidebar.
    try:
        u = usage_mod.agent_usage(db, a)
    except Exception:
        log.exception("brindle: couldn't read usage for %s", a.id)
        u = None
    if past_worker(a) or not agents.runs_process(a):
        status = a.status  # history and supervisor-owned subagents need no pane probe
    elif a.status in ("done", "failed"):
        status = a.status
    elif agents.is_alive(a, panes) if alive is None else alive:
        if read_screen:
            a = agents.reconcile(db, a, samples=1)
        status = a.status
    else:
        status = "exited"
    entry = {"id": a.id, "profile": a.profile, "provider": a.provider,
             "status": status, "mode": a.mode, "role": role, "surface": surface,
             "accepts_files": providers.PROVIDERS.get(a.provider, providers.Provider()).accepts_files}
    if agents.agent_state(db, a) == "waiting":
        wait = db.get_agent_wait(a.id)
        if wait is not None:
            from brindle import autopilot

            entry["waiting_on"] = autopilot.agent_wait_display(wait, now=now)
    if status == "waiting":
        from brindle import permission_routing

        if permission_routing.being_decided(db, a):
            entry["deciding"] = True
    if status == "failed" and a.failed_why:
        entry["failed_why"] = a.failed_why
    milestone = db.agent_milestone(a.id)
    if milestone:
        entry["milestone"] = milestone
    if u and u.total:
        entry["tokens"] = usage_mod.short_summary(u)
    model = (recorded.model if recorded else None) or (u.model if u else None) or db.agent_launch_model(a.id)
    local = False
    if profile is not None:
        model = model or profile.model
        if surface == "native":
            entry.update(_native_meter(a, profile, repo_root, u))
            local = entry["local"]
        else:
            local = native_route.of(profile.api, profile.base_url).local
    if model:
        entry["model"] = model
    # How a person reads the worker: its job size, and its model as brindle.model_names names it.
    if a.weight:
        entry["weight"] = a.weight
    entry["model_display"] = model_names.model_name(model, a.provider, local=local,
                                                   api=profile.api if profile else None).display
    unread = db.unread_count(a.id)
    if unread:
        entry["unread"] = unread
    from brindle import chat

    queued = chat.queue_snapshot(db, a.id)
    if queued:
        entry["chat_queue"] = [item.to_json() for item in queued]
    if a.hooks_off and status not in _PARENT_NOT_RUNNING:
        entry["hooks_off"] = a.hooks_off
    if detail:
        subs = db.native_subagents(a.id) if native_subagents is None else native_subagents
        visible = _visible_native_subagents(subs, now if now is not None else time.time())
        if status in _PARENT_NOT_RUNNING:
            visible = [s for s in visible if s["ended_at"] is not None]
        entry.update(
            dismissed_at=a.dismissed_at,
            parent_id=a.parent_id,
            status_since=a.status_since,
            pending=db.pending_count(a.id),
            reported=a.result is not None,
            window=a.tmux_window,
            tmux_server=a.tmux_server,
            headless=bool(a.headless),
            subagents=visible,
        )
        if a.parent_id is None and a.mode == "interactive":
            from brindle.session_switch import completed_receipt

            if completed_receipt(db, a.id) is not None:
                entry["provider_switch_done"] = True
            if a.session_ref or a.transcript_path:
                # Changes with the conversation its pane shows, which a resume inside the CLI
                # can switch without touching the pane or status.
                shown = json.dumps([a.session_ref, a.transcript_path]).encode()
                entry["conversation"] = hashlib.sha256(shown).hexdigest()[:12]
            ap = db.get_autopilot(a.id)
            entry.update(session_name=a.name, session_summary=ap.summary if ap else None)
    return entry


def past_worker(a: Agent) -> bool:
    """Dismissed/replaced records are history, regardless of pane liveness."""
    return a.dismissed_at is not None or a.status == "rewound"


def current_agents(everyone: list[Agent], alive: set[str]) -> list[Agent]:
    """Workers shown in a worktree reused by another assignment.

    A stopped worker replaced by a newer worker of the same parent is history.
    Reviewers and helpers are separate roles; running workers still show even
    when several were deliberately started in the same worktree.
    """
    modes = ("assign", "handoff", "handoff_detached")
    newest: dict[str | None, float] = {}
    for a in everyone:
        if a.mode in modes and a.parent_id is not None:
            newest[a.parent_id] = max(newest.get(a.parent_id, a.created_at), a.created_at)
    return [a for a in everyone if not past_worker(a)
            and not (a.mode in modes and a.parent_id is not None and a.id not in alive
                     and a.created_at < newest.get(a.parent_id, a.created_at))]


def live_agents(db: DB, panes: dict[str, bool]) -> set[str]:
    """Ids of every agent that is running (see agents.owns_pane). An agent on
    another tmux server is asked of its own: this server's owner of the same
    pane id is no claim on it."""
    owners = agents.pane_owners(db, panes)
    return {a.id for a in db.list_agents()
            if agents.is_alive(a, panes)
            and agents.owns_pane(db, a, owners if agents.same_server(a, panes) else None)}


def _stopped_root(db: DB, a: Agent, alive: set[str], now: float,
                  newest_live_root: float = 0.0) -> bool:
    """A session root (a supervisor chat) whose terminal is gone, with none
    of its workers still running, that has been stopped long enough to leave
    the sidebar, or has been replaced by a newer session (one started at
    ``newest_live_root``)."""
    if a.mode != "interactive" or a.parent_id or not agents.runs_process(a) or a.id in alive:
        return False
    members = agents.tree(db, a.id)
    if any(m.id in alive for m in members[1:]):
        return False  # its workers still show, so it does too
    superseded = newest_live_root > a.created_at
    recent = now - max(a.status_since or 0, a.created_at) <= STOPPED_ROOT_LINGER
    # A superseded session leaves at once only once it is paused or done. One
    # whose status says it runs may be launching: a launch (a resume's after a
    # restart) records its status before its window opens, and ``alive`` was
    # listed before that, so it isn't gone, and pausing it here would get its
    # new chat stopped (cull) right after its resume reported it back.
    if recent and not (superseded and a.status in ("paused", "done")):
        return False
    if a.status not in ("paused", "done"):
        record_stopped(db, members)
    return True


def record_stopped(db: DB, members: list[Agent]) -> None:
    """``members`` of a session ended without pausing it (agents.ended runs from inside
    the chat's own pane, so it never runs when tmux itself goes away).
    Record what agents.pause would have, so `brindle continue` can bring
    it back and sessions.enforce's retention eventually drops it."""
    for m in members:
        if m.status in ("paused", "done"):
            continue
        db.writer.end_native_subagents(m.id)
        agents._set_stopped(db.writer, m.id, "done" if m.mode != "interactive" and m.result is not None
                            else "paused")


def _finished(a: Agent) -> bool:
    """Closed, done or reported."""
    if a.dismissed_at is not None or a.status == "done" or a.result is not None:
        return True
    # A reviewer that isn't running (callers rule out running ones) holds no
    # work of its own: one left "paused" without a report (its session
    # paused, or a newer round replaced it) mustn't keep a merged worktree.
    if a.mode == "review":
        return True
    return False


def retired(db: DB, ws: Workspace, alive: set[str], now: float | None = None,
            everyone: list[Agent] | None = None,
            counts: Callable[[Workspace], GitCounts] | None = None) -> bool:
    """A worker's worktree whose branch is merged into its base (it has no
    commit the base lacks) and whose agents are all finished: closed, done or
    reported, none still running. Uncommitted changes don't count against
    it: the sidebar hides it all the same, but ``cull.prune_retired`` only
    removes a clean one. ``counts``: where its commits ahead come from
    (default: ``git_counts``); not known, it isn't retired."""
    now = time.time() if now is None else now
    if ws.kind != "worktree" or not ws.base_branch or not os.path.isdir(ws.path):
        return False
    everyone = db.list_agents(ws.id) if everyone is None else everyone
    if any(a.id in alive or not _finished(a) for a in everyone):
        return False
    if not everyone and now - ws.created_at <= UNUSED_WORKTREE_GRACE:
        return False
    from brindle import repos

    if repos.is_session_branch(db, ws.repo_root, ws.branch):
        return False   # a session's merge target in a repo it has attached, whoever ran there

    if counts is not None:
        return counts(ws).ahead == 0
    try:
        st = status_cache.cached_status(ws.path, ws.base_branch, now=now)
    except git.GitError:
        return False
    return st.ahead == 0


def attached_roots(db: DB, repo_root: str) -> list[str]:
    """Repos attached (brindle.repos) to sessions rooted in ``repo_root``,
    in the order they were attached, without duplicates."""
    out: list[str] = []
    for r in db.session_repos():
        root = db.get_agent(r.root_id)
        ws = db.get_workspace(root.workspace_id) if root else None
        if ws and paths.same(ws.repo_root, repo_root) and r.repo_root not in out \
                and not paths.same(r.repo_root, repo_root):
            out.append(r.repo_root)
    return out


def session_workspaces(db: DB, repo_root: str | None) -> list[Workspace]:
    """``repo_root``'s workspaces, then those of the repos attached to its
    sessions (every workspace when ``repo_root`` is None)."""
    rows = db.find_workspaces(repo_root)
    if repo_root:
        for other in attached_roots(db, repo_root):
            rows += db.find_workspaces(other)
    return rows


@contextmanager
def _one_look() -> Iterator[None]:
    """What every agent's row asks alike (its profile's files, the entitlement
    they are looked up with, who is signed in) is read once for the whole
    rendering, not once per agent. The next rendering reads it again."""
    from brindle.pro import license

    with profiles.reading(join=True), license.reading(join=True), signin_pause.reading():
        yield


@_one_look()
def snapshot(db: DB, repo_root: str | None, panes: dict[str, bool] | None = None,
             read_screens: bool = True, known_git: KnownGit | None = None,
             *, omit_finished_reviews: bool = False) -> list[dict]:
    """What the sidebar shows: agents closed with `brindle close`, and stopped
    sessions with nothing left running, are left out, as is a worktree
    whose agents are all left out that way, and a finished worktree whose
    branch is already merged (see ``retired``). ``read_screens`` False
    reads no agent's screen (see ``agent_entry``). ``known_git``: take git
    counts only from it (no git for a workspace this process hasn't counted
    yet; see ``KnownGit``) instead of counting every workspace first.
    ``omit_finished_reviews`` hides completed private checkouts from the app."""
    if panes is None:
        panes = tmux.list_panes()
    finished_reviews = set()
    db = ViewReads(db, finished_reviews=finished_reviews)
    if omit_finished_reviews:
        from brindle.pr_review import finished_private_workspaces

        with db.snapshot():
            finished_reviews.update(finished_private_workspaces(db, panes, db.find_workspaces()))
    now = time.time()
    by_parent = db.all_native_subagents()
    alive = live_agents(db, panes)
    found = [(ws, db.list_agents(ws.id)) for ws in session_workspaces(db, repo_root)
             if ws.id not in finished_reviews]
    by_id = {a.id: a for _, everyone in found for a in everyone}
    newest_live_root = max((a.created_at for a in by_id.values()
                            if a.id in alive and not a.parent_id and a.mode == "interactive"),
                           default=0.0)
    hidden_roots = {a.id for a in by_id.values()
                    if _stopped_root(db, a, alive, now, newest_live_root)}

    def hidden(a: Agent) -> bool:
        # A stopped session leaves with everything it started that isn't
        # running: its paused workers come back with `brindle continue`.
        if a.id in hidden_roots:
            return True
        if a.id in alive:
            return False
        seen = set()
        while a.parent_id and a.parent_id not in seen:
            seen.add(a.id)
            parent = by_id.get(a.parent_id) or db.get_agent(a.parent_id)
            if parent is None:
                return False
            a = parent
        return a.id in hidden_roots

    listed = []
    for ws, everyone in found:
        current = current_agents(everyone, alive) if ws.kind == "worktree" else everyone
        shown = [a for a in current if not past_worker(a) and not hidden(a)]
        if everyone and not shown and ws.kind != "main":
            continue
        if retired(db, ws, alive, now, everyone, counts=known_git):
            continue
        listed.append((ws, shown))
    if known_git is None:
        status_cache.warm([(ws.path, ws.base_branch) for ws, _ in listed if os.path.isdir(ws.path)], now=now)
    db.prepare_autopilots({agents.root_of(db, a.id) for _, shown in listed for a in shown})
    db.prepare_usage([a for _, shown in listed for a in shown if not identity_lock.locked_by(a.id)])
    out = []
    for ws, shown in listed:
        entry = workspace_entry(db, ws, detail=True, native_subagents=by_parent, now=now,
                                panes=panes, agent_list=shown, alive=alive, read_screens=read_screens,
                                counts=None if known_git is None else known_git(ws))
        review = db.last_review(ws.id)
        # The latest reviewer verdict, so the sidebar can flag rows that need you.
        entry["review"] = None if review is None else ("approved" if review.approved else "changes")
        entry["review_state"] = pipeline.review_state(db, ws, head_reader=lambda: status_cache.read_head(ws.path),
                                                      for_person=True, now=now, panes=panes)
        entry["autopilot"], entry["asking"] = _autopilot_flags(db, shown)
        out.append(entry)
    return out


def session_entry(db: DB, root: Agent, panes: dict[str, bool], owners: dict[str, str] | None = None) -> dict | None:
    """A session's chat alone, in its workspace's row as ``snapshot`` gives
    it: the app shows a session's pane from this as soon as the session is
    back after a restart, without waiting for a whole snapshot (seconds each
    while the rest come back). No git, no screen read, no other agent of the
    workspace: the next snapshot fills those in. None for a checkout gone."""
    ws = db.get_workspace(root.workspace_id)
    if ws is None:
        return None
    alive = agents.is_alive(root, panes) and agents.owns_pane(
        db, root, owners if agents.same_server(root, panes) else None)
    return workspace_entry(db, ws, detail=True, panes=panes, agent_list=[root],
                           alive={root.id} if alive else set(), read_screens=False, counts=GitCounts())


def _autopilot_flags(db: DB, shown: list[Agent]) -> tuple[bool, str | None]:
    """Whether these agents' session runs on autopilot (it reviews its own
    workers, so their reports don't wait on the person), and the id of the one
    among them that is a session root with an open need_user question. A
    root that handed its session to another (a provider switch, which keeps
    the workspace) asks nothing."""
    from brindle import sessions

    on, asking = False, None
    for a in shown:
        ap = db.get_autopilot(agents.root_of(db, a.id))
        on = on or bool(ap and ap.enabled)
        if ap and a.parent_id is None and ap.state == "blocked" and not sessions.handed_away(ap):
            asking = a.id
    return on, asking


def autopilot_root(db: DB, repo_root: str | None, panes: dict[str, bool] | None = None,
                   root_id: str | None = None) -> Agent | None:
    """Select a goal's session without collecting the legacy dashboard's details."""
    if not repo_root:
        return None
    if root_id:
        root = db.get_agent(root_id)
        if root is None or db.get_autopilot(root_id) is None:
            return None
    else:
        roots = [a for ws in db.find_workspaces(repo_root) for a in db.list_agents(ws.id)
                 if a.mode == "interactive" and a.status not in ("paused", "done")
                 and db.get_autopilot(a.id) and agents.is_alive(a, panes)]
        if not roots:
            return None
        # A session with no goal yet mustn't hide another's recorded milestones.
        with_goal = [a for a in roots if db.get_autopilot(a.id).goal]
        root = max(with_goal or roots, key=lambda a: a.created_at)
    return root


def autopilot_entry(db: DB, repo_root: str | None, panes: dict[str, bool] | None = None,
                    root_id: str | None = None) -> dict | None:
    """Legacy dashboard summary for the selected session or newest live goal.

    Pass the snapshot's panes to share its liveness check.
    """
    from brindle import autopilot, quota

    root = autopilot_root(db, repo_root, panes, root_id)
    if root is None:
        return None
    ap = db.get_autopilot(root.id)
    assert ap is not None
    ms = db.milestones(root.id)
    w = autopilot.work_state(db, root.id, panes) if any(m.status == "failed" for m in ms) else None
    return {
        "root_id": root.id,
        "enabled": bool(ap.enabled),
        "goal": ap.goal,
        "state": ap.state,
        "note": autopilot.person_note(ap),
        "wait": autopilot.wait_summary(ap),
        "usage_resets_at": ap.usage_resets_at,
        "milestones": [{"position": m.position, "title": m.title,
                        "status": w if m.status == "failed" and w else (m.state or m.status),
                        "label": autopilot.state_text(m),
                        "check": m.check_cmd} for m in ms],
        "usage": autopilot.usage(),
        "quota": quota.notes(repo_root, native=False),
        "workers": len(autopilot.working_workers(db, root.id, panes)),
    }
