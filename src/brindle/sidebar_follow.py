"""Small runtime for the tmux sidebar-follow hook.

Keep this module independent of the CLI and agent launch stack: tmux invokes
it on every window/session change.
"""

from __future__ import annotations

import contextlib
import time

from brindle import filelock, tmux
from brindle.config import brindle_home
from brindle.db import DB, Agent, Workspace

SIDEBAR_COLUMNS = 30
SIDEBAR_TAG = tmux.SIDEBAR_TAG
# Stored in place of a pane id once the person quits the sidebar themselves;
# sidebar_follow then leaves it gone instead of recreating it.
SIDEBAR_DISMISSED = "dismissed"
# The session root a sidebar pane was started for (_create_sidebar), in its environment.
SIDEBAR_ROOT_ENV = "BRINDLE_SIDEBAR_ROOT"


def root_of(db: DB, agent_id: str) -> str:
    seen: set[str] = set()
    current = agent_id
    while current not in seen:
        seen.add(current)
        agent = db.get_agent(current)
        if agent is None or agent.parent_id is None:
            return current
        current = agent.parent_id
    return current


@contextlib.contextmanager
def _sidebar_lock(root_id: str, timeout: float | None = None):
    lock_dir = brindle_home() / "locks"
    lock_dir.mkdir(parents=True, exist_ok=True)
    with open(lock_dir / f"sidebar-{root_id}.lock", "w") as f:
        if timeout is None:
            filelock.acquire(f)
        else:
            deadline = time.monotonic() + timeout
            while True:
                try:
                    filelock.acquire(f, blocking=False)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise
                    time.sleep(0.05)
        try:
            yield
        finally:
            filelock.release(f)


@contextlib.contextmanager
def running_sidebar(root_id: str, pane: str | None):
    """Held by ``root_id``'s `brindle watch --sidebar` for as long as it runs:
    one per session root, even when a launch made a second pane (tmux too slow
    to answer, so its sidebar looked gone, see _valid_sidebar). Yields None
    while this process holds it; else, at once, the pane the running one wrote
    ("" when it wrote none): this one must not start, since each sidebar reads
    its whole repo again on every database commit. The lock goes with the
    process, however it ends."""
    lock_dir = brindle_home() / "locks"
    lock_dir.mkdir(parents=True, exist_ok=True)
    with open(lock_dir / f"sidebar-running-{root_id}.lock", "a+") as f:
        try:
            filelock.acquire(f, blocking=False)
        except BlockingIOError:
            f.seek(0)
            yield f.read().strip()
            return
        try:
            f.seek(0)
            f.truncate()
            f.write(pane or "")
            f.flush()
            yield None
        finally:
            filelock.release(f)


def defer_to_running(db: DB, root_id: str, pane: str | None, running: str) -> None:
    """A second sidebar for ``root_id`` is in ``pane`` while one already runs in
    ``running`` (see running_sidebar): record the running one as the root's
    sidebar where ``pane`` was, so the follow hooks move that one instead of
    starting another as this pane closes."""
    if not pane or not running:
        return
    try:
        if tmux.get_pane_tag(running, SIDEBAR_TAG) != root_id:
            return
    except tmux.TmuxError:
        return      # can't tell where it runs: leave the row; this pane closes all the same
    with _sidebar_lock(root_id):
        if db.get_sidebar_pane(root_id) == pane:
            db.set_sidebar_pane(root_id, running)


def _agent_for_window(db: DB, ws: Workspace, window: str, windows: dict[str, str] | None = None) -> Agent | None:
    """``windows``: each pane's window, when a listing already said."""
    # An old paused root can share the workspace (and a stale window id) with
    # the live one: while any agent here is live, only live ones count.
    agents_here = db.list_agents(ws.id)
    agents_here = [a for a in agents_here if a.status not in ("paused", "done")] or agents_here
    for agent in agents_here:
        if not agent.tmux_window:
            continue
        at = tmux.pane_window(agent.tmux_window) if windows is None else windows.get(agent.tmux_window)
        if at == window:
            return agent
    return agents_here[0] if agents_here else None


def _valid_sidebar(pane: str | None, root_id: str) -> bool:
    """``pane`` is ``root_id``'s sidebar. A dead one still is: tmux keeps a
    crashed sidebar's pane (see tmux.start_sidebar) while its respawn is on
    the way, or after too many crashes to show the error, and following or
    replacing it then would start a second sidebar with a fresh restart count.
    On psmux nothing respawns it, and its pane closes with it (Psmux.pane_main)."""
    return (bool(pane) and pane != SIDEBAR_DISMISSED
            and (tmux.window_alive(pane) or tmux.pane_window(pane) is not None)
            and tmux.get_pane_tag(pane, SIDEBAR_TAG) == root_id)


def _drop_dead_sidebar(pane: str) -> bool:
    """For a launch or `brindle sidebar` (the person asking for it): close a
    sidebar pane left dead by too many crashes, so a fresh one replaces it.
    True if it was. Only once its hook has given up: a pane that is merely
    dead has its respawn on the way, and killing it would cancel that (or
    the process it just started) and reset its restart count. Without hooks
    (psmux) nothing respawns a dead one."""
    dead = not tmux.DIALECT.hooks and tmux.pane_window_tag(pane, "pane_dead")[1] == "1"
    if not dead and tmux.get_pane_tag(pane, tmux.SIDEBAR_GAVE_UP) != "1":
        return False
    tmux.kill_pane(pane)
    return True


def _note_sidebar_move(why: str, pane: str, target_pane: str) -> None:
    try:
        src, dst = tmux.pane_session(pane), tmux.pane_session(target_pane)
        line = (f"{time.strftime('%Y-%m-%d %H:%M:%S')} {why}: {src} -> {dst} "
                f"(attached: {src}={tmux.session_attached(src or '')}, "
                f"{dst}={tmux.session_attached(dst or '')})\n")
        path = brindle_home() / "sidebar.log"
        lines = path.read_text().splitlines(keepends=True)[-199:] if path.exists() else []
        path.write_text("".join(lines) + line)
    except Exception:
        pass


def _repaint(pane: str) -> None:
    """Have the sidebar redraw itself in full (Ctrl-L, see watch._loop): after a
    client switches sessions, iTerm2 shows the pane mostly blank and without the
    braid image until the sidebar writes it all out again."""
    with contextlib.suppress(tmux.TmuxError):
        tmux.send_keys(pane, "C-l")


def _sidebar_position(ws: Workspace) -> str:
    from brindle.config import load_repo_config

    if not tmux.DIALECT.hooks:
        return "left"       # psmux: the app's view makes room beside a chat, not under it (pty_view)
    try:
        return "bottom" if load_repo_config(ws.repo_root).sidebar == "bottom" else "left"
    except ValueError:
        return "left"


def _create_sidebar(db: DB, root_id: str, ws: Workspace, target_pane: str) -> str:
    from brindle.providers import brindle_invocation
    from brindle.workspaces import workspace_env

    command = [*brindle_invocation(), "watch", "--sidebar"]
    # The root rides in the pane's environment (its restarts too): the sidebar
    # takes its root's lock (running_sidebar) without asking tmux whose it is.
    env = {**workspace_env(ws), SIDEBAR_ROOT_ENV: root_id}
    if not tmux.DIALECT.hooks:
        # Nothing could respawn it: the pane opens on the sidebar itself, held until it is
        # placed and tagged.
        command, gate = tmux.gated(command)
        pane = tmux.split_left(target_pane, ws.path, command, env,
                               columns=SIDEBAR_COLUMNS, position=_sidebar_position(ws))
        try:
            tmux.set_pane_tag(pane, SIDEBAR_TAG, root_id)
            if tmux.pane_window_tag(pane, SIDEBAR_TAG)[1] != root_id:
                raise tmux.TmuxError(f"the sidebar's pane {pane} couldn't be tagged")
            db.set_sidebar_pane(root_id, pane)
            tmux.open_gate(gate)
        except BaseException:
            tmux.kill_pane(pane)        # nothing would find it again
            raise
        return pane
    # The pane opens on a stand-in: the sidebar itself starts only once the
    # pane is set to respawn it, so even a crash on startup comes back.
    pane = tmux.split_left(target_pane, ws.path, tmux.SIDEBAR_STAND_IN, {},
                           columns=SIDEBAR_COLUMNS, position=_sidebar_position(ws))
    tmux.set_pane_tag(pane, SIDEBAR_TAG, root_id)
    db.set_sidebar_pane(root_id, pane)
    tmux.start_sidebar(pane, ws.path, command, env, brindle_home() / "sidebar.log")
    return pane


def root_for_session(db: DB, session: str) -> str | None:
    """The session root whose chat or worker is in tmux ``session``'s active
    window (or, failing that, any of its agents)."""
    ws = db.workspace_by_tmux_session(session)
    if ws is None:
        return None
    window = tmux.active_window(session)
    agent = _agent_for_window(db, ws, window) if window else None
    return root_of(db, agent.id) if agent else None


def bring_sidebar(db: DB, root_id: str, session: str, *, revive: bool = False) -> bool:
    """Put ``root_id``'s sidebar in ``session``'s active window, wherever it
    is now and whether or not anyone is attached to either session. With
    ``revive`` (the person asked for it), a sidebar that's dead or was quit
    is created fresh. True when the sidebar ends up there."""
    with _sidebar_lock(root_id):
        window = tmux.active_window(session)
        root = db.get_agent(root_id)
        if not window or root is None:
            return False
        sidebar = db.get_sidebar_pane(root_id)
        valid = _valid_sidebar(sidebar, root_id)
        if valid and revive and _drop_dead_sidebar(sidebar):
            valid = False
        if valid and tmux.pane_window(sidebar) == window:
            return True
        root_ws = db.get_workspace(root.workspace_id)
        if valid:
            target_pane = tmux.agent_pane_in_window(window, sidebar)
            if not target_pane:
                return False
            _note_sidebar_move(f"bring to {session}", sidebar, target_pane)
            tmux.move_pane(sidebar, target_pane, SIDEBAR_COLUMNS,
                           _sidebar_position(root_ws) if root_ws else "left")
            return True
        if revive and root_ws:
            target_pane = tmux.agent_pane_in_window(window, None)
            if target_pane:
                _create_sidebar(db, root_id, root_ws, target_pane)
                return True
        return False


def sidebar_here(db: DB, session: str) -> str:
    """`brindle sidebar`: bring the sidebar of the root ``session`` belongs to
    into ``session``. Returns what happened; raises ValueError if it can't."""
    root_id = root_for_session(db, session)
    if root_id is None:
        raise ValueError(f"tmux session {session} doesn't belong to a brindle session")
    root = db.get_agent(root_id)
    if root is not None and root.status == "paused":
        raise ValueError("this brindle session is paused: resume it first")
    before = db.get_sidebar_pane(root_id)
    was_there = _valid_sidebar(before, root_id) and tmux.pane_session(before) == session
    if not bring_sidebar(db, root_id, session, revive=True):
        raise ValueError("couldn't place the sidebar here (is this window just the sidebar?)")
    window = tmux.active_window(session)
    if window and tmux.window_zoomed(window):
        # A zoomed window hides the sidebar, so unzoom it for the person to see it.
        tmux.unzoom(window)
        return "unzoomed the window: the sidebar is shown now"
    return "the sidebar is already here" if was_there else "sidebar brought here"


def rescue_sidebar(db: DB, ws: Workspace) -> None:
    """Call before ``ws``'s tmux session goes away: if a root's sidebar lives
    in it, move it back to that root's own session first. Never raises."""
    try:
        for agent in db.list_agents(ws.id):
            root_id = root_of(db, agent.id)
            root = db.get_agent(root_id)
            root_ws = db.get_workspace(root.workspace_id) if root else None
            if root_ws is None or root_ws.tmux_session == ws.tmux_session:
                continue
            sidebar = db.get_sidebar_pane(root_id)
            # If the root's own window is gone, bring_sidebar declines and the
            # sidebar goes down with this session: nowhere left to show it.
            if _valid_sidebar(sidebar, root_id) and tmux.pane_session(sidebar) == ws.tmux_session:
                bring_sidebar(db, root_id, root_ws.tmux_session)
    except Exception:  # noqa: BLE001 - cleanup must not fail because of the sidebar
        pass


def _home_session(db: DB, root_id: str, sidebar: str) -> str | None:
    """The brindle session whose agent window ``sidebar`` sits in. Not
    ``tmux.pane_session``: a window the app linked into its own
    ``brindle-view-*`` session reports that one, and that session being
    attached says nothing about the person's terminal on the brindle session."""
    window = tmux.pane_window(sidebar)
    for agent in db.list_agents():
        if (window and agent.tmux_window and root_of(db, agent.id) == root_id
                and tmux.pane_window(agent.tmux_window) == window):
            ws = db.get_workspace(agent.workspace_id)
            if ws is not None:
                return ws.tmux_session
    return tmux.pane_session(sidebar)


def rescue_sidebar_from_window(db: DB, agent: Agent) -> None:
    """Call before ``agent``'s tmux window is killed: if its root's sidebar is
    a pane in that window, move it to a window of the root's session that
    survives (the root's active one, else any other agent's there: a worker
    sharing the root's workspace has its window in the same session). Never
    raises."""
    try:
        if not agent.tmux_window:
            return
        root_id = root_of(db, agent.id)
        root = db.get_agent(root_id)
        root_ws = db.get_workspace(root.workspace_id) if root else None
        if root is None or root_ws is None or agent.id == root_id:
            return
        with _sidebar_lock(root_id):
            sidebar = db.get_sidebar_pane(root_id)
            doomed = tmux.pane_window(agent.tmux_window)
            if not (_valid_sidebar(sidebar, root_id) and doomed
                    and tmux.pane_window(sidebar) == doomed):
                return
            candidates = [tmux.active_window(root_ws.tmux_session)]
            candidates += [tmux.pane_window(a.tmux_window) for a in db.list_agents(root_ws.id)
                           if a.tmux_window and a.status not in ("paused", "done")]
            for window in candidates:
                target_pane = window and window != doomed and tmux.agent_pane_in_window(window, sidebar)
                if target_pane:
                    _note_sidebar_move(f"rescue to {root_ws.tmux_session}", sidebar, target_pane)
                    tmux.move_pane(sidebar, target_pane, SIDEBAR_COLUMNS, _sidebar_position(root_ws))
                    return
    except Exception:  # noqa: BLE001 - cleanup must not fail because of the sidebar
        pass


def sidebar_follow(db: DB, session: str, pane: str | None = None) -> None:
    """Bring the sidebar of the root whose window is ``session``'s active one there.
    With ``pane`` (a sidebar's own SidebarKeeper), only that one is moved: another
    root's is neither opened nor redrawn for it."""
    ws = db.workspace_by_tmux_session(session)
    if ws is None:
        return
    window = tmux.active_window(session)
    if not window:
        return
    agent = _agent_for_window(db, ws, window)
    if agent is None:
        return
    root_id = root_of(db, agent.id)

    # The common path needs no lock or agent/root queries: validate the tag
    # and window in one tmux display-message call and leave the pane alone.
    # Skipping a paused-root check here is harmless: no pane is moved.
    sidebar = db.get_sidebar_pane(root_id)
    if pane is not None and sidebar != pane:
        return
    if sidebar and sidebar != SIDEBAR_DISMISSED:
        pane_window, pane_tag = tmux.pane_window_tag(sidebar, SIDEBAR_TAG)
        if pane_window == window and pane_tag == root_id:
            _repaint(sidebar)
            return

    with _sidebar_lock(root_id):
        window = tmux.active_window(session)
        if not window:
            return
        agent = _agent_for_window(db, ws, window)
        if agent is None or root_of(db, agent.id) != root_id:
            return
        root = db.get_agent(root_id)
        if root is None or root.status == "paused":
            return
        sidebar = db.get_sidebar_pane(root_id)
        if sidebar is None or sidebar == SIDEBAR_DISMISSED or (pane is not None and sidebar != pane):
            return
        if not _valid_sidebar(sidebar, root_id):
            if pane is not None:
                return
            target_pane = tmux.agent_pane_in_window(window, None)
            root_ws = db.get_workspace(root.workspace_id)
            if target_pane and root_ws:
                _create_sidebar(db, root_id, root_ws, target_pane)
            return
        if tmux.pane_window(sidebar) == window:
            _repaint(sidebar)
            return
        # Never take it out of another session someone still looks at: the
        # person's own switch-client leaves that session first, so it reads
        # unattached by now. A second client (the app's, attached to a
        # worker's session) changing windows must not pull it from their terminal.
        home = _home_session(db, root_id, sidebar)
        if home and home != session and tmux.session_attached(home):
            return
        target_pane = tmux.agent_pane_in_window(window, sidebar)
        if not target_pane:
            return
        root_ws = db.get_workspace(root.workspace_id)
        _note_sidebar_move(f"follow {session}", sidebar, target_pane)
        tmux.move_pane(sidebar, target_pane, SIDEBAR_COLUMNS,
                       _sidebar_position(root_ws) if root_ws else "left")
        _repaint(sidebar)


class SidebarKeeper:
    """What the tmux hooks do for a sidebar, done by its own refresh loop where there are
    none (Dialect.hooks): it follows the person to the window they went to, and has its
    size again once its window's changed."""

    def __init__(self, root_id: str, pane: str) -> None:
        self.root_id, self.pane = root_id, pane
        # The window it was last sized in, and that window's size: a width the person
        # gave it since is theirs, as with the hook, which fires on a resize alone.
        self._fitted: tuple[str, str] | None = None

    def look(self, db: DB) -> None:
        """One listing while nothing changed. A window gone to during a move is seen by the next look."""
        place, mux = tmux.sidebar_place(self.pane), tmux.DIALECT
        if place is None or not isinstance(mux, tmux.Psmux):    # tmux has hooks, and no keeper
            return
        if place.window != place.active:
            ws = db.workspace_by_tmux_session(place.session)
            agent = _agent_for_window(db, ws, place.active, place.windows) if ws else None
            # In another root's window it stays where it is. Only the root's recorded sidebar
            # moves: not one it quit, or another took over from.
            if agent and root_of(db, agent.id) == self.root_id and db.get_sidebar_pane(self.root_id) == self.pane:
                sidebar_follow(db, place.session, self.pane)
            return
        if place.zoomed or self._fitted == (place.window, place.size):
            return
        root = db.get_agent(self.root_id)
        ws = db.get_workspace(root.workspace_id) if root else None
        if mux.fit_sidebar(self.pane, SIDEBAR_COLUMNS, _sidebar_position(ws) if ws else "left"):
            self._fitted = (place.window, place.size)
