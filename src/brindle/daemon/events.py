"""``WS /v1/events``: the bus, live.

After the guard has taken the token (the socket's first frame), the client gets
every bus event above ``?since=<id>`` (replayed, then tailed every 250 ms),
plus what no process publishes: a liveness sweep every 2 s, a shared git sweep
every 5 s, and the Pro status poller's bar text and org notices. With
``?agent=<id>&agent_since=<seq>`` it also follows that native agent's steps
(``agent_events``: its events after the seq, and the reply being streamed). When
the client's ``since`` can't be honoured (events pruned, or from another
database) it is told to ``resnapshot``: fetch the snapshot and inbox afresh."""

from __future__ import annotations

import asyncio
import dataclasses
import logging
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache
from pathlib import Path
from threading import Lock, Thread
from weakref import WeakValueDictionary

from starlette.websockets import WebSocket, WebSocketDisconnect

from brindle import airgap, bus, paths, sweep_timing
from brindle.status_cache import git_file_stamp

log = logging.getLogger(__name__)

TAIL_SECONDS = 0.25
LIVENESS_SECONDS = 2.0
GIT_SECONDS = 5.0
# Working-tree edits need not touch Git's metadata. Check live workspaces
# every sweep, and periodically recheck the rest.
GIT_IDLE_SECONDS = 60.0
# Completed worktrees still track their own Git changes every sweep. Shared
# refs and unstaged changes have a longer cadence once all agents are done.
GIT_FINISHED_SECONDS = 900.0
GIT_RECOVERY_BATCH = 4
# A checkout whose status can't be read (its folder or git files gone: a
# benchmark's temp repo the OS cleaned up, say) is looked at again after twice
# as long each time it fails, up to this, and at once when its .git changes.
# Without it each sweep started git there again: on the owner's machine 24
# such workspaces cost 46 failing git processes per sweep, every 5 s per app
# client, each a fork of the whole daemon.
GIT_BACKOFF_MAX = 300.0
PAGE = 500
connected = 0       # open /v1/events clients: with none, nobody is there to answer a held request


def _stamp(path: Path) -> tuple | None:
    try:
        s = path.stat()
    except (FileNotFoundError, NotADirectoryError):
        return None
    return git_file_stamp(s)


@dataclasses.dataclass(frozen=True)
class _CheckoutMarker:
    index: tuple | None
    local: tuple
    shared: tuple | None


@dataclasses.dataclass(frozen=True)
class _Failing:
    look_at: float      # the sweep clock's time of its next look
    delay: float        # the wait that set look_at: doubled on the next failure
    marker: _CheckoutMarker | None


@lru_cache(maxsize=512)
def _symbolic_target(path: Path, stamp: tuple) -> str | None:
    # The stamp invalidates the cached text when a symbolic ref is rewritten.
    value = path.read_text().removesuffix("\n")
    return value[5:] if value.startswith("ref: ") else None


def _ref_stamps(private: Path, common: Path, refs: tuple[str, ...]) -> tuple:
    from brindle import status_cache

    stamps = {}
    pending = list(refs)
    while pending:
        path = status_cache._loose_ref_path(private, common, pending.pop())
        if path is None:
            raise ValueError("invalid Git ref")
        if path in stamps:
            continue
        stamp = stamps[path] = _stamp(path)
        if stamp is not None and (target := _symbolic_target(path, stamp)) is not None:
            pending.append(target)
    return tuple(stamps.items())


def _checkout_marker(path: str, base: str | None,
                     upstream: tuple[str, ...] | None) -> _CheckoutMarker | None:
    """Pass None for a marker of the checkout's own Git state only."""
    from brindle import status_cache

    try:
        checkout = Path(path)
        dotgit = (checkout / ".git").stat()
        private = status_cache._worktree_gitdir(checkout, dotgit)
        head = private / "HEAD"
        head_stamp = _stamp(head)
        if head_stamp is None:
            return None
        target = _symbolic_target(head, head_stamp)
        # A detached worktree's HEAD is entirely private.
        common = status_cache._common_gitdir(private) if target is not None or upstream is not None else private
        head_refs = _ref_stamps(private, common, (target,)) if target is not None else ()
        if any(stamp is None for _, stamp in head_refs):
            # A packed branch has no file of its own to stamp: keep the commit it names.
            head_refs += (status_cache._resolve(private, common, f"ref: {target}"),)
        local = (private, git_file_stamp(dotgit), head_stamp, _stamp(private / "logs" / "HEAD"), head_refs)
        shared = None
        if upstream is not None:
            base_refs = (f"refs/heads/{base}", f"refs/remotes/origin/{base}") if base else ()
            shared = (common, base, _stamp(common / "packed-refs"), _stamp(common / "config"),
                      _stamp(private / "config.worktree"), _ref_stamps(private, common, (*base_refs, *upstream)))
        return _CheckoutMarker(_stamp(private / "index"), local, shared)
    except (OSError, ValueError, IndexError, RuntimeError):
        return None


@dataclasses.dataclass(frozen=True)
class _GitObservation:
    marker: _CheckoutMarker | None
    checked_at: float
    roots: tuple[str, ...]
    status: dict
    settled: bool
    finished_checkout: tuple | None


class _SessionChanges:
    def __init__(self) -> None:
        self.lock = Lock()
        self.live_lock = Lock()
        self.live_due = 0.0
        self.live = None
        self.signatures: dict[str, tuple] = {}
        self.git_due = 0.0
        self.git: dict[str, tuple[str, dict]] = {}
        self.observed: dict[str, _GitObservation] = {}
        # Workspaces whose status read failed, by id: shared by every feed on
        # this database, so N clients don't each ask git about a broken checkout again.
        self.failing: dict[str, _Failing] = {}
        self.sweeping = False
        self.git_pending: list[str] = []


_changes_lock = Lock()
_changes: WeakValueDictionary[object, _SessionChanges] = WeakValueDictionary()


def _session_changes(db) -> _SessionChanges:
    # Connections to one on-disk database share observations; independent
    # in-memory databases must keep their identities. State lives only as
    # long as at least one feed holds it.
    key = db.conn if db.path == ":memory:" else Path(db.path).resolve()
    with _changes_lock:
        shared = _changes.get(key)
        if shared is None:
            shared = _SessionChanges()
            _changes[key] = shared
        return shared


def _read_status(shared: _SessionChanges, status, ws, now: float, marker: _CheckoutMarker | None) -> dict | None:
    """``ws``'s status as a dict, or None when it can't be read now: it
    failed, or failed before and its next look isn't due (see GIT_BACKOFF_MAX)."""
    failing = shared.failing
    held = failing.get(ws.id)
    if held is not None and now < held.look_at and held.marker == marker:
        return None
    try:
        st = dataclasses.asdict(status(ws.path, ws.base_branch))
    except Exception:  # noqa: BLE001 - a vanished worktree is the liveness cull's business
        delay = min(GIT_BACKOFF_MAX, 2 * (held.delay if held is not None else GIT_SECONDS))
        failing[ws.id] = _Failing(now + delay, delay, marker)
        return None
    failing.pop(ws.id, None)
    return st


@sweep_timing.timed("event_git_status")
def _sweep_git(shared: _SessionChanges, db, now: float, git_status,
               alive: dict[str, bool], panes, workspace_ids: list[str] | None = None) -> None:
    """Count every workspace into ``shared.git``, each as soon as it is read: a slow
    checkout never holds back another's count until a client has a newer one."""
    from brindle import agents, status_cache
    from brindle.pr_review import finished_private_workspaces

    def tell(ws, st: dict) -> None:
        with shared.lock:
            shared.git = {**shared.git, ws.id: (ws.repo_root, st)}

    status = git_status or status_cache.cached_any_status
    changed = []
    roots = {}
    candidates = {}
    for workspace_id, agent_id in db.conn.execute(
            "SELECT workspace_id, id FROM agents WHERE parent_id IS NULL ORDER BY created_at, rowid"):
        roots.setdefault(workspace_id, []).append(agent_id)
    with_done_agents = {workspace_id for (workspace_id,) in db.conn.execute(
        "SELECT DISTINCT workspace_id FROM agents WHERE status = 'done'")}
    for agent in db.list_live_agents():
        candidates.setdefault(agent.workspace_id, []).append(agent)
    observed = {}
    with db.snapshot():
        all_workspaces = db.find_workspaces()
        finished_reviews = finished_private_workspaces(db, panes, all_workspaces)
    if workspace_ids is None:
        workspaces = all_workspaces
    else:
        by_id = {ws.id: ws for ws in all_workspaces}
        workspaces = [by_id[workspace_id] for workspace_id in workspace_ids if workspace_id in by_id]
    for ws in workspaces:
        if ws.id in finished_reviews:
            shared.observed.pop(ws.id, None)
            shared.failing.pop(ws.id, None)
            continue
        previous = shared.observed.get(ws.id)
        root_ids = tuple(roots.get(ws.id, ()))
        held = shared.failing.get(ws.id)
        finished_checkout = None
        if ws.id in with_done_agents and ws.id not in candidates:
            finished_checkout = (ws.path, ws.branch, ws.base_branch, ws.created_at)
            if (held is None and previous is not None and previous.settled
                    and previous.marker is not None
                    and previous.finished_checkout == finished_checkout and previous.roots == root_ids
                    and now - previous.checked_at < GIT_FINISHED_SECONDS):
                local = _checkout_marker(ws.path, ws.base_branch, None)
                if (local is not None and local.local == previous.marker.local
                        and local.index == previous.marker.index):
                    observed[ws.id] = previous
                    tell(ws, previous.status)
                    continue
        upstream = status_cache.upstream_ref_names(ws.path)
        marker = _checkout_marker(ws.path, ws.base_branch, upstream)
        if (finished_checkout is None and marker is not None and previous is not None and previous.settled
                and previous.marker == marker and previous.roots == root_ids
                and previous.finished_checkout == finished_checkout
                and held is None and now - previous.checked_at < GIT_IDLE_SECONDS
                and (ws.id not in candidates or panes is not None)
                and not any(alive[agent.id] if agent.id in alive else agents.is_alive(agent, panes)
                            for agent in candidates.get(ws.id, ()))):
            observed[ws.id] = previous
            tell(ws, previous.status)
            continue
        st = _read_status(shared, status, ws, now, marker)
        if st is None:
            if previous is not None:
                observed[ws.id] = previous
            continue
        if previous is None or previous.status != st:
            changed.append(ws)
        else:
            st = previous.status
        # A newly reported upstream has no pre-read stamp. Observe its
        # refs before sampling again on the next sweep.
        settled = status_cache.upstream_ref_names(ws.path) == upstream
        observed[ws.id] = _GitObservation(marker, now, root_ids, st, settled, finished_checkout)
        tell(ws, st)
        if not root_ids or marker is None:
            continue
        # Counts miss an amend, reset, or staging a different patch in an
        # already dirty file. Read HEAD through linked/packed refs.
        signature = (status_cache.read_head(ws.path), marker.index, st)
        for root in root_ids:
            before = shared.signatures.get(root)
            if before is not None and before != signature:
                bus.publish_ws(db, "session.changed", ws, root_id=root)
            shared.signatures[root] = signature
    shared.observed.update(observed)
    if changed:
        from brindle import view

        try:
            view.store_counts(db, changed)    # what the next daemon shows before it has counted
        except Exception:  # noqa: BLE001 - a display extra: never stops the feed
            log.exception("brindle: couldn't store git counts")


class Feed:
    """What one client is told, as plain dicts. Every method is synchronous and
    blocking (SQLite, tmux, git): the route runs them on one worker thread,
    except the shared git sweep which runs off the tail thread when
    ``background_git`` is set."""

    def __init__(self, db, since: int = 0, repo_root: str | None = None, poller=None,
                 panes=None, git_status=None, follow: tuple[str, int] | None = None,
                 *, background_git: bool = False, clock=None, recovery=None) -> None:
        # The database keeps folders in one spelling (paths.native); a client may spell its filter otherwise.
        self.db, self.poller = db, poller
        self.repo_root = None if repo_root is None else paths.native(repo_root)
        self.last = since
        # A native agent whose steps the client follows: (agent id, seq it has).
        self._follow = follow
        self._follower = None
        self._panes = panes
        self._git_status = git_status
        self._background_git = background_git
        self._clock = clock
        self._recovery = recovery
        self._alive: dict[str, bool] | None = None
        self._debug_enabled: bool | None = None
        self._changes = _session_changes(db)
        self._git: dict[str, dict] = {}
        self._git_seen: dict[str, tuple[str, dict]] | None = None
        self._last_panes = None
        self._bar: object = False        # nothing sent yet (None is a real "no bar")
        self._live_due = 0.0

    def start(self) -> list[dict]:
        """The replay: events above ``since``. A ``since`` that is ahead of the
        table, or behind its oldest row (pruned), means the client has lost
        events, so it resnapshots."""
        newest = self.db.conn.execute("SELECT MAX(id) FROM events").fetchone()[0] or 0
        oldest = self.db.conn.execute("SELECT MIN(id) FROM events").fetchone()[0]
        gap = self.last > newest or (self.last > 0 and oldest is not None and oldest > self.last + 1)
        if self.last == 0 and oldest is not None and oldest > 1:
            gap = True      # asked for everything, but the start is pruned away
        if gap:
            self.last = newest
            return [{"type": "resnapshot", "reason": "events_lost"}]
        return self.events() + self.agent_events()

    def agent_events(self) -> list[dict]:
        """The followed native agent's new events and streamed text, as one
        ``agent_events`` message (none when nothing is new). Its owner is
        checked every time: a session that turns out to belong to another
        identity ends the following with an ``error``."""
        if self._follow is None:
            return []
        from brindle.daemon.routes_read import native_events_path
        from brindle.native import events as native_events
        from brindle.service.errors import ServiceError

        agent_id, since = self._follow
        try:
            path = native_events_path(self.db, agent_id)
        except ServiceError as e:
            self._follow = self._follower = None
            return [{"type": "agent_events", "agent_id": agent_id, "error": e.code}]
        if not path:
            return []
        if self._follower is None or str(self._follower.path) != path:
            self._follower = native_events.Follower(path, since)
        # One page per message: a long backlog goes out over several, the
        # next asked for at once (agent_behind), and the reply being
        # streamed only once the client has every event before it.
        events = self._follower.events(native_events.PAGE)
        self._follow = (agent_id, self._follower.seq)
        deltas = [] if self._follower.behind else self._follower.deltas()
        if not events and not deltas:
            return []
        return [{"type": "agent_events", "agent_id": agent_id, "events": events, "deltas": deltas}]

    @property
    def agent_behind(self) -> bool:
        """The followed agent's events aren't all sent yet: tick again now."""
        return self._follower is not None and self._follower.behind

    def events(self) -> list[dict]:
        out: list[dict] = []
        newest = 0
        if self.repo_root is not None:      # the filter hides rows: step over those here before it reads
            newest = self.db.conn.execute("SELECT MAX(id) FROM events").fetchone()[0] or 0
        while True:
            rows = bus.tail(self.db, self.last, repo_root=self.repo_root, limit=PAGE)
            if not rows:
                break
            self.last = rows[-1]["id"]
            out += [{"type": "event", **r} for r in rows]
            if len(rows) < PAGE:
                break
        self.last = max(self.last, newest)
        return out

    @sweep_timing.timed("event_feed")
    def tick(self, now: float) -> list[dict]:
        out = self.events() + self.agent_events()
        if now >= self._live_due:
            self._live_due = now + LIVENESS_SECONDS
            out += self._liveness(now)
        out += self._git_sweep(now)
        out += self._status()
        return out

    def _read_liveness(self):
        from brindle import debuglog, tmux

        try:
            panes = self._panes() if self._panes else tmux.shared_panes()
        except tmux.PanesUnknown:
            # Keep the last published state, but don't infer idleness from stale panes.
            log.warning("brindle: skipping liveness update for an unknown pane listing", exc_info=True)
            return None
        live = self.db.list_live_agents()
        repos = {ws_id: root for ws_id, root in self.db.conn.execute("SELECT id, repo_root FROM workspaces")}
        entries = [(repos.get(a.workspace_id), a) for a in live]
        try:
            recording = debuglog.enabled()
        except (OSError, ValueError):
            # Unreadable settings stop recording and leave the event feed connected.
            recording = False
        return panes, entries, recording

    @sweep_timing.timed("event_liveness")
    def _liveness(self, now: float) -> list[dict]:
        from brindle import agents

        shared = self._changes
        if self._panes is None:
            with shared.live_lock:
                if now >= shared.live_due:
                    shared.live = self._read_liveness()
                    shared.live_due = now + LIVENESS_SECONDS
                snapshot = shared.live
                self._live_due = shared.live_due
        else:
            # An explicitly supplied pane source belongs to this feed.
            snapshot = self._read_liveness()
        if snapshot is None:
            self._last_panes = None
            return []
        self._last_panes, entries, recording = snapshot
        # Asked per feed: an agent on another tmux server has that server asked, and one that
        # hangs must hold up only the feeds that show its repo.
        alive = {a.id: agents.is_alive(a, self._last_panes) for repo, a in entries
                 if self.repo_root is None or self.repo_root == repo}
        was, self._alive = self._alive, alive
        recording_changed = self._debug_enabled != recording
        self._debug_enabled = recording
        if was is None:
            return [{"type": "liveness", "agents": alive, "debug_enabled": recording}]
        changed = {k: v for k, v in alive.items() if was.get(k) != v}
        gone = [k for k in was if k not in alive]
        if changed or gone or recording_changed:
            return [{"type": "liveness", "agents": changed, "gone": gone, "debug_enabled": recording}]
        return []

    def _git_sweep(self, now: float) -> list[dict]:
        from brindle.pr_review import finished_private_workspaces

        shared = self._changes
        start_sweep = False
        batch: list[str] | None = None
        more = False
        recovery = self._recovery
        if recovery is not None and not recovery.sweeps_open(now):
            return []
        with shared.lock:
            if now >= shared.git_due and not shared.sweeping:
                startup = recovery is not None and not recovery.startup_swept
                if not shared.git_pending:
                    with self.db.snapshot():
                        workspaces = self.db.find_workspaces()
                        finished_reviews = finished_private_workspaces(self.db, self._last_panes, workspaces)
                    workspaces = [ws for ws in workspaces if ws.id not in finished_reviews]
                    lead_id = recovery.lead_id if startup else None
                    lead = self.db.get_agent(lead_id) if lead_id else None
                    if lead is not None:
                        workspaces.sort(key=lambda ws: ws.id != lead.workspace_id)
                    shared.git_pending = [ws.id for ws in workspaces]
                    current_ids = {ws.id for ws in workspaces}
                    shared.observed = {ws_id: observation for ws_id, observation in shared.observed.items()
                                       if ws_id in current_ids}
                    shared.git = {}     # a client that joins mid-sweep hears only this new sweep
                if shared.git_pending:
                    count = GIT_RECOVERY_BATCH if startup else len(shared.git_pending)
                    batch = shared.git_pending[:count]
                    del shared.git_pending[:count]
                    more = bool(shared.git_pending)
                    if startup and not more:
                        recovery.startup_swept = True
                    shared.sweeping = True
                    start_sweep = True
                else:
                    shared.git_due = now + GIT_SECONDS
            snapshot = shared.git
        if start_sweep:
            if self._background_git and self.db.path != ":memory:":
                try:
                    self._start_git_sweep(now, batch or [], more)
                except BaseException:
                    with shared.lock:
                        shared.sweeping = False
                        shared.git_pending = (batch or []) + shared.git_pending
                    raise
            else:
                snapshot = self._finish_sync_git_sweep(now, batch or [], more)
        if self._git_seen is snapshot:
            return []
        self._git_seen = snapshot
        out = []
        for ws_id, (repo_root, st) in snapshot.items():
            if (self.repo_root is None or self.repo_root == repo_root) and self._git.get(ws_id) != st:
                self._git[ws_id] = st
                out.append({"type": "git", "workspace_id": ws_id, "status": st})
        return out

    def _finish_sync_git_sweep(self, now: float, batch: list[str], more: bool) -> dict[str, tuple[str, dict]]:
        shared = self._changes
        try:
            _sweep_git(shared, self.db, now, self._git_status, self._alive or {}, self._last_panes, batch)
            with shared.lock:
                shared.git_due = now if more else now + GIT_SECONDS
                return shared.git
        except Exception:  # noqa: BLE001 - a missed count is retried on the next sweep
            log.exception("brindle: git sweep failed")
            with shared.lock:
                shared.git_pending = batch + shared.git_pending
                shared.git_due = now + GIT_SECONDS
                return shared.git
        finally:
            with shared.lock:
                shared.sweeping = False

    def _start_git_sweep(self, now: float, batch: list[str], more: bool) -> None:
        shared = self._changes
        db_path = self.db.path
        git_status = self._git_status
        alive = self._alive or {}
        panes = self._last_panes
        clock = self._clock

        def run() -> None:
            from brindle.db import DB

            sweep_db = None
            succeeded = False
            try:
                sweep_db = DB(db_path)
                _sweep_git(shared, sweep_db, now, git_status, alive, panes, batch)
                succeeded = True
            except Exception:  # noqa: BLE001 - a sweep error never kills the feed
                log.exception("brindle: git sweep failed")
            finally:
                if sweep_db is not None:
                    try:
                        sweep_db.conn.close()
                    except Exception:  # noqa: BLE001
                        log.exception("brindle: couldn't close git sweep db")
                try:
                    due = ((max(now, clock()) if clock is not None else now) + (0 if more and succeeded else GIT_SECONDS))
                except Exception:  # noqa: BLE001
                    due = now + GIT_SECONDS
                with shared.lock:
                    if not succeeded:
                        shared.git_pending = batch + shared.git_pending
                    shared.git_due = due
                    shared.sweeping = False

        Thread(target=run, name="brindle-git-sweep", daemon=True).start()

    def _status(self) -> list[dict]:
        saved = getattr(self.poller, "saved", None)
        if self.poller is None:
            return []
        from brindle.pro import status

        bar = status.bar_text(saved)
        notices = status.unread(saved)
        state = (bar, tuple(n.get("id") for n in notices))
        if state == self._bar:
            return []
        self._bar = state
        return [{"type": "status", "bar": list(bar) if bar else None, "notices": notices}]


def start_poller():
    """The daemon's one org status poller, started; None when brindle isn't
    signed in or is in air-gap mode (nothing to poll then)."""
    try:
        from brindle.pro import license, status

        if airgap.enabled():
            return None
        license.current(refresh=False)  # raises when not logged in: nothing to renew
        poller = status.Poller()
        return poller if poller.start() else None
    except Exception:  # noqa: BLE001 - no license, no Pro: no poll
        return None


async def events(ws: WebSocket) -> None:
    from brindle.db import DB
    from brindle.pro import status

    try:
        since = max(0, int(ws.query_params.get("since", "0")))
    except ValueError:
        since = 0
    # ?agent=<id>&agent_since=<seq>: also follow that native agent's steps.
    follow = None
    if ws.query_params.get("agent"):
        try:
            agent_since = max(0, int(ws.query_params.get("agent_since", "0")))
        except ValueError:
            agent_since = 0
        follow = (ws.query_params["agent"], agent_since)
    global connected
    await ws.accept()
    connected += 1
    loop = asyncio.get_running_loop()
    # SQLite connections stay on their thread: one worker owns this client's.
    pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="brindle-events")
    db: DB | None = None
    disconnected: asyncio.Future | None = None

    def open_feed() -> Feed:
        nonlocal db
        db = DB()
        return Feed(db, since, ws.query_params.get("repo"), getattr(ws.app.state, "poller", None),
                    follow=follow, background_git=True, clock=loop.time,
                    recovery=getattr(ws.app.state, "recovery", None))

    def close_db() -> None:
        if db is not None:
            db.conn.close()

    # The app's reads answered busy are read again once their lane frees up.
    from brindle.daemon.routes_read import LANES
    lane = getattr(ws.app.state, "local_read_lane", None)
    seen = lane.turned_away() if lane is not None else ()
    try:
        feed = await loop.run_in_executor(pool, open_feed)
        disconnected = asyncio.ensure_future(_wait_for_disconnect(ws))
        for message in await loop.run_in_executor(pool, feed.start):
            await ws.send_json(message)
        while not disconnected.done():
            status.touch()      # an open app is activity: keeps the org poll brisk
            for message in await loop.run_in_executor(pool, feed.tick, loop.time()):
                await ws.send_json(message)
            freed = lane.freed_since(seen) if lane is not None else None
            if freed is not None:
                lanes = [name for name, now, was in zip(LANES, freed, seen) if now != was]
                seen = freed
                await ws.send_json({"type": "resnapshot", "reason": "reads_free", "lanes": lanes})
            if feed.agent_behind:
                continue        # the next page of a followed agent's backlog, now
            await asyncio.wait({disconnected}, timeout=TAIL_SECONDS)
    except (WebSocketDisconnect, RuntimeError):
        pass
    finally:
        connected -= 1
        if disconnected is not None:
            disconnected.cancel()
        try:
            # Queue cleanup on the owner thread even if cancellation arrived
            # while open_feed/tick was still running. Never close SQLite on
            # the event loop's thread or leave it to garbage collection.
            await asyncio.shield(loop.run_in_executor(pool, close_db))
        finally:
            pool.shutdown(wait=False)


async def _wait_for_disconnect(ws: WebSocket) -> None:
    """Returns when the client closes (frames it sends are ignored)."""
    try:
        while True:
            await ws.receive_text()
    except (WebSocketDisconnect, RuntimeError):
        return
