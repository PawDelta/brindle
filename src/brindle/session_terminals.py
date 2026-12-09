"""Closing a session ends the idle terminals of its workspaces.

A worker's workspace whose branch isn't merged is kept when its session is
closed (its branch and worktree stay). Its multiplexer session then holds
nothing but the plain shell ``tmux.ensure_session`` opened for it, and on
Windows each such session is a psmux server process of its own, which
outlives ``brindle daemon stop``. ``end_idle`` ends those sessions, and only
those, after ``service.sessions.close_session`` has closed the agents.

A terminal is ended only on positive evidence that it is idle (``_idle``):

- its workspace is a worktree of this session alone: no agent of another
  session that hasn't been closed has it, and it names no other session root;
- the session is listed on brindle's server, belongs to this brindle home
  (``reap._ours``) and has no client attached;
- no pane is a live agent's (``view.live_agents``, by pane and by tag);
- every pane is a live, plain shell brindle started (no start command: the
  first window ``tmux.ensure_session`` opens), running nothing in front
  (``tmux.PaneInfo.idle``), whose process the process table shows as that
  shell, with no child process at all.

Work a shell runs within its own process (a builtin-only loop, a cmdlet such
as ``Get-Content -Wait``) can't be told from an idle prompt this way, as for
brindle's other idle rules (``tmux.session_idle``).

Anything unknown (a session not listed, a pane whose process isn't in the
table, a table that can't be read) counts as in use. Each session is planned
again from a fresh listing just before it is ended, and left if anything
about it changed. Nothing here raises: an error while planning or ending
one terminal is logged and the rest are still tried, and closing a session
never fails for it (the kill itself is best effort, as tmux.kill_session is).
"""

from __future__ import annotations

import logging
import ntpath

from brindle import agents, procs, reap, tmux, view
from brindle.db import DB, Workspace

log = logging.getLogger(__name__)


def own_worktrees(db: DB, root_id: str) -> list[Workspace]:
    """The worktree workspaces of ``root_id``'s session and no other's: one
    an agent of its tree works in, or that names it as its session root."""
    tree = agents.tree(db, root_id)
    members = {a.id for a in tree}
    ids = {a.workspace_id for a in tree}
    ids |= {ws.id for ws in db.find_workspaces() if ws.session_root == root_id}
    out = []
    for wid in sorted(ids):
        ws = db.get_workspace(wid)
        if ws is None or ws.kind != "worktree" or ws.session_root not in (None, root_id):
            continue
        if any(a.id not in members and a.dismissed_at is None for a in db.list_agents(ws.id)):
            continue    # another session's agent has it too
        out.append(ws)
    return out


def _is_shell(p: procs.Proc) -> bool:
    """Whether the process table shows ``p`` as a bare shell."""
    cmd = procs.command_line(p)
    if cmd.startswith('"'):
        first = cmd[1:].partition('"')[0]
    else:
        first = cmd.split(None, 1)[0] if cmd else ""
    name = ntpath.basename(first).lower().lstrip("-")
    name = name[:-4] if name.endswith(".exe") else name
    return name in tmux.SHELLS | tmux.DIALECT.shells


def _idle(s: tmux.SessionInfo, live_panes: set[str], live: set[str],
          tags: dict[str, dict[str, str]], table: dict[int, procs.Proc]) -> bool:
    if s.attached or not reap._ours(s) or not s.panes:
        return False
    for p in s.panes:
        if p.id in live_panes or tags.get(p.id, {}).get(agents.AGENT_TAG) in live:
            return False
        if p.dead or p.start.strip() or not p.idle():
            return False
        shell = table.get(p.pid)
        if shell is None or not _is_shell(shell):
            return False
        if any(q.ppid == p.pid for q in table.values()):
            return False    # a job it started, in front or in the background
    return True


def _state(s: tmux.SessionInfo) -> tuple:
    """What about ``s`` must not change between planning and ending it."""
    return (s.attached, s.created, s.home,
            tuple((p.id, p.pid, p.command, p.start, p.dead, p.path) for p in s.panes))


def _plan(db: DB, root_id: str, only: str | None = None,
          fresh: bool = False) -> list[tuple[Workspace, tuple]]:
    """The workspaces of ``root_id``'s session whose terminal is idle now,
    each with its session's state; ``only``: just that tmux session."""
    wss = [ws for ws in own_worktrees(db, root_id) if only is None or ws.tmux_session == only]
    if not wss:
        return []
    listed = {s.name: s for s in tmux.session_infos(prefix="", fresh=fresh)}
    found = [(ws, listed[ws.tmux_session]) for ws in wss if ws.tmux_session in listed]
    if not found:
        return []
    panes = tmux.list_panes()
    live = view.live_agents(db, panes)
    live_panes = {a.tmux_window for a in db.list_agents() if a.id in live and a.tmux_window}
    table = procs.table()
    return [(ws, _state(s)) for ws, s in found if _idle(s, live_panes, live, panes.tags, table)]


def end_idle(db: DB, root_id: str) -> list[str]:
    """End the idle terminal of each of ``root_id``'s session's workspaces
    (see the module's docstring). Returns the tmux sessions it asked to end."""
    try:
        planned = _plan(db, root_id)
    except Exception:  # noqa: BLE001 - unknown is in use, and a close never fails for it
        log.exception("brindle: couldn't tell which terminals session %s left idle", root_id)
        return []
    ended = []
    for ws, state in planned:
        try:
            again = _plan(db, root_id, only=ws.tmux_session, fresh=True)
            if not any(w.id == ws.id and st == state for w, st in again):
                continue    # changed since the plan: left as it is
            tmux.kill_session(ws.tmux_session)
        except Exception:  # noqa: BLE001 - the next one still runs
            log.exception("brindle: couldn't end the idle terminal %s", ws.tmux_session)
            continue
        ended.append(ws.tmux_session)
    return ended
