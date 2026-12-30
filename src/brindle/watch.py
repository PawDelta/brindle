"""`brindle watch`: a live view of every workspace and agent.

``render`` turns a snapshot into styled lines and knows nothing about the
terminal; ``run`` is a thin curses loop around it. ``--once`` prints a
single render without curses.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import textwrap
import threading
import time
import traceback
from dataclasses import dataclass, field

import brindle
from brindle import (agents, airgap, check_scope, pricing, provider_health, quota, redact, sessions, sidebar_follow,
                     sidebar_logo, status_cache, tmux, upgrade, view, watch_costs)
from brindle.db import DB
from brindle.service.inbox import awaiting_review, needs_you, summary  # noqa: F401 - moved; callers keep using watch.*

try:
    import curses       # on Windows from the windows-curses package (PDCurses)
except ImportError:     # run refuses; --once and the rendering work without it
    curses = None  # type: ignore[assignment]

RESTART = "restart"      # what _loop returns when brindle was upgraded under it
REFRESH_SECONDS = 2.0
REPAINT = 12  # Ctrl-L: redraw everything; the follow hook sends it after a session switch
# How often the running dashboards cull leftover processes and stale workers
# (see brindle.cull), on a thread of its own so the screen never waits on it:
# one sweep a minute between all of them and the daemon (cull.claim).
CULL_SECONDS = 60.0
HOME_SECONDS = 3.0       # how often a sidebar checks it isn't stranded (agents.sidebar_come_home)
# While nothing changes (no key, no database commit, no tmux look due) a tick reads
# no view: every IDLE_SECONDS the shown worktrees' git files are stamped (no git
# run; see _git_stamp) and the view is read only if a stamp moved, and the frame
# is redrawn this often, for the "ago" ages.
IDLE_SECONDS = 10.0
# The tmux side of an idle refresh (TmuxLook) is kept while nothing changes, and
# taken again this often anyway, for what changes in tmux alone: a CLI that died
# without a word, a terminal switching sessions with its follow hook missed, an
# agent's status its hooks left stale (agents.reconcile reads its screen).
TMUX_LOOK_SECONDS = 60.0


class TmuxLook:
    """What a sidebar refresh reads from tmux: the pane snapshot, and whether
    this is a fresh look (so screens, the viewer and the sidebar's home may be
    read too). Kept between refreshes until something says tmux may have
    changed (``invalidate``: a key, a database commit, a failed pass) or
    TMUX_LOOK_SECONDS pass: an idle sidebar's refresh starts no process."""

    def __init__(self) -> None:
        self.panes: tmux.PaneSnapshot | None = None
        self.at = 0.0          # when this look took its snapshot
        self.taken = 0         # fresh looks so far
        self.fresh = False     # whether the last take() replaced its snapshot
        self._invalidated = False

    def invalidate(self) -> None:
        self.panes = None
        self._invalidated = True

    def take(self, now: float) -> tmux.PaneSnapshot:
        """The panes, read again when due. Raises tmux.TmuxTimeout as
        list_panes does (and keeps nothing then)."""
        if self.panes is not None and 0 <= now - self.at < TMUX_LOOK_SECONDS:
            self.fresh = False
            return self.panes
        self.panes = None
        panes = tmux.list_panes() if self._invalidated else tmux.shared_panes()
        self._invalidated = False
        self.panes, self.at, self.fresh = panes, now, True
        self.taken += 1
        return panes

_cull_lock = threading.Lock()
_cull_thread: threading.Thread | None = None


def _claim_cull() -> bool:
    """Claim this minute's cull for this sidebar, on the stamp every sidebar
    and the daemon's watch share (cull.claim)."""
    from brindle import cull

    return cull.claim(time.time())


def _git_stamp(snap: list[dict]) -> dict[str, tuple | None]:
    """Each shown worktree's git stamp now, without git (status_cache.stamp): a
    commit, a stage or a ref move in one of them changes it, and so does its
    safety look coming due, so a read is due. None for a missing folder, nothing
    for a workspace with no base."""
    return {ws["path"]: status_cache.stamp(ws["path"], ws["base_branch"])
            for ws in snap if ws.get("base_branch") and ws.get("path")}


def _git_observed(snap: list[dict]) -> dict[str, tuple | None]:
    """The stamps the status cache left when it last counted each shown
    worktree: the baseline a successful read sets, so that a change made since
    the count (even during the read) is a change, not a part of the view."""
    return {ws["path"]: status_cache.observed(ws["path"])
            for ws in snap if ws.get("base_branch") and ws.get("path")}


def _cull_in_background() -> None:
    """Keep at most one sweep running in this watch process, and one a
    minute between all the sidebars (``_claim_cull``)."""
    from brindle import cull

    global _cull_thread

    def sweep() -> None:
        db = DB()
        try:
            cull.sweep_quietly(db)
        finally:
            db.conn.close()

    with _cull_lock:
        if _cull_thread is not None and _cull_thread.is_alive():
            return
        if not _claim_cull():
            return
        thread = threading.Thread(target=sweep, daemon=True)
        thread.start()
        _cull_thread = thread

# Styles are names, mapped to curses attributes (or ANSI for --once) later.
STATUS_STYLE = {
    "processing": "busy",
    "starting": "busy",
    "idle": "ok",
    "waiting": "alert",
    "failed": "alert",
    "exited": "bad",
    "paused": "dim",
    "done": "ok",
}

# How each status reads on screen: (icon, label).
STATUS_LABEL = {
    "processing": ("●", "working"),
    "starting": ("◌", "starting up"),
    "idle": ("○", "idle"),
    "waiting": ("◆", "needs you"),
    "failed": ("◆", "credentials need attention"),
    "exited": ("✕", "stopped"),
    "paused": ("‖", "paused"),
    "done": ("✓", "done"),
}


@dataclass
class Line:
    text: str
    style: str = "normal"          # normal | dim | bold | busy | ok | alert | bad
    agent: dict | None = None      # set on agent rows; these are selectable
    workspace: dict | None = None
    group: str | None = None       # set on workspace headers (the workspace id); selectable too
    needs: int = 0                 # rows here that need you (1 on such an agent row)


@dataclass
class NavState:
    """What the person has done to the sidebar, kept between refreshes."""
    selected: str | None = None    # row_key of the selected row
    pos: int = 0                   # its position among selectable rows, for when it goes away
    group: str | None = None       # the selected row's workspace id
    collapsed: set[str] = field(default_factory=set)  # workspace ids folded away
    filter: str = ""
    filtering: bool = False        # typing into the filter
    rename_id: str | None = None   # the session being renamed, even if the selection moves
    rename_text: str = ""
    help: bool = False
    offset: int = 0
    follow: bool = True            # scroll the selection into view on the next draw
    notice: str = ""               # a message for the loop to show briefly


def fit(text: str, width: int) -> str:
    """``text`` cut to ``width`` columns, ending in "…" when it was cut."""
    if len(text) <= width:
        return text
    return text[:width - 1] + "…" if width > 0 else ""


def elide_middle(text: str, width: int) -> str:
    """``text`` cut to ``width`` by dropping its middle, so a long branch keeps
    both its prefix and the distinctive end."""
    if len(text) <= width:
        return text
    if width <= 1:
        return text[:max(width, 0)]
    tail = (width - 1) // 2
    return text[:width - 1 - tail] + "…" + (text[-tail:] if tail else "")


def ago(seconds: float | None) -> str:
    if seconds is None or seconds < 0:
        return ""
    if seconds < 60:
        return f"{int(seconds)}s"
    if seconds < 3600:
        return f"{int(seconds // 60)}m"
    if seconds < 86400:
        return f"{int(seconds // 3600)}h{int(seconds % 3600 // 60):02d}m"
    return f"{int(seconds // 86400)}d"


def plural(n: int, word: str) -> str:
    return f"{n} {word}{'s' * (n != 1)}"


def git_summary(ws: dict) -> str:
    if ws["ahead"] is None:
        return "folder missing" if not os.path.isdir(ws["path"]) else ""
    parts = []
    if ws["ahead"]:
        parts.append(f"{ws['ahead']} ahead")
    if ws["behind"]:
        parts.append(f"{ws['behind']} behind")
    parts = [" · ".join(parts) + f" {ws['base_branch']}"] if parts else [f"up to date with {ws['base_branch']}"]
    if ws["dirty"]:
        parts.append(f"{plural(ws['dirty'], 'file')} changed")
    return " · ".join(parts)


def _wrap(text: str, width: int, indent: str) -> list[str]:
    """Wrap at spaces only; a word too long for a line of its own is elided
    rather than split across two."""
    wrapped = textwrap.wrap(text, max(width, len(indent) + 8), initial_indent=indent,
                            subsequent_indent=indent, break_long_words=False,
                            break_on_hyphens=False) or [indent]
    return [fit(t, width) for t in wrapped]


MILESTONE_MARK = {"passed": ("✓", "ok"), "failed": ("✗", "bad"), "regressed": ("✗", "bad"),
                  "not_done": ("○", "dim"), "pending": ("○", "dim"),
                  "working": ("◐", "busy"), "waiting": ("◌", "alert"), "checking": ("◌", "busy")}


def render_autopilot(pilot: dict, width: int) -> list[Line]:
    """The goal and its milestones, above the agents."""
    if not pilot["enabled"]:
        return [Line("Autopilot off", "dim"), Line("")]
    if not pilot["goal"]:
        lines = [Line("Autopilot on", "accent")]
        lines += [Line(t, "dim") for t in _wrap("Tell the supervisor what we're building.", width, "  ")]
        return lines + [Line("")]
    lines = [Line(t, "accent") for t in _wrap(f"Autopilot · {pilot['goal']}", width, "")]
    for m in pilot["milestones"]:
        mark, style = MILESTONE_MARK.get(m["status"], ("·", "dim"))
        title = m["title"] + (" · checking…" if m["status"] == "checking" else "")
        wrapped = _wrap(title, width - 4, "")
        lines.append(Line(f"  {mark} {wrapped[0]}", style))
        lines += [Line(f"    {t}", style) for t in wrapped[1:]]
        if m.get("label") and m["status"] not in ("working", "waiting"):
            lines += [Line(f"    {t}", style) for t in _wrap(m["label"], width - 4, "")]
    done = sum(m["status"] == "passed" for m in pilot["milestones"])
    total = len(pilot["milestones"])
    state = {"done": ("goal reached", "ok"), "blocked": ("needs you", "alert"),
             "stalled": ("stalled: needs you", "alert"),
             "auditing": ("final audit running", "dim")}.get(pilot["state"])
    if pilot["state"] == "usage_paused":
        until = pilot.get("usage_resets_at")
        when = f" until {quota.clock(until)}" if isinstance(until, (int, float)) else ""
        state = (f"paused for usage{when}", "alert")
    parts = [f"{done} of {total} verified"]
    if state:
        parts.append(state[0])
    elif pilot.get("workers"):
        parts.append(f"{plural(pilot['workers'], 'worker')} on it")
    lines += [Line(t, state[1] if state else "dim") for t in _wrap(" · ".join(parts), width, "  ")]
    if pilot["state"] in ("blocked", "stalled") and pilot.get("note"):
        lines += [Line(t, "dim") for t in _wrap(pilot["note"], width, "  ")]
    if pilot.get("wait"):
        lines += [Line(t, "dim") for t in _wrap(pilot["wait"], width, "  ")]
    u = pilot.get("usage")
    if "quota" in pilot:
        # The per-provider notes (Claude's included); a near-full one is an alert.
        for n in pilot["quota"]:
            hot = (any(int(p) >= provider_health.CLOSING_PERCENT for p in re.findall(r"(\d+)% of", n))
                   or "limit reached" in n)
            lines += [Line(t, "alert" if hot else "dim") for t in _wrap(n, width, "  ")]
    elif u and u["used"] >= provider_health.CLOSING_PERCENT:
        from brindle.autopilot import usage_note

        lines += [Line(t, "alert") for t in _wrap(usage_note(u), width, "  ")]
    return lines + [Line("")]


def matching_agents(ws: dict, text: str) -> list[dict] | None:
    """The agents of ``ws`` the filter ``text`` keeps, or None to hide the
    whole workspace. A match on the branch keeps all of them."""
    text = text.strip().lower()
    if not text or text in ws["branch"].lower() or text in (ws.get("name") or "").lower():
        return ws["agents"]
    kept = [a for a in ws["agents"]
            if any(text in sessions.clean_label(a.get(k)).lower()
                   for k in ("id", "profile", "provider", "session_name", "session_summary"))]
    return kept or None


def group_title(ws: dict, count: int, needing: int, width: int, collapsed: bool,
                repo: str | None = None) -> str:
    """A workspace's header: its branch, elided in the middle to fit, and on a
    folded group how many agents (and how many needing you) it hides. In a
    session spanning several repos ``repo`` names the branch's repo."""
    arrow = "▸ " if collapsed else "▾ "
    suffix = f" ({count})" + (f" {needing}◆" if needing else "") if collapsed else ""
    room = width - len(arrow) - len(suffix)
    tags = ("  (your checkout)", " (yours)") if ws.get("name") == "root" else ()
    title = f"{repo} · {ws['branch']}" if repo else ws["branch"]
    tag = next((t for t in tags if len(title) + len(t) <= room), "")
    return fit(arrow + elide_middle(title, max(room - len(tag), 1)) + tag + suffix, width)


def render_agent(a: dict, ws: dict, now: float, width: int, spend: float | str | None = None) -> list[Line]:
    icon, label = STATUS_LABEL.get(a["status"], ("·", a["status"]))
    style = STATUS_STYLE.get(a["status"], "normal")
    if a.get("waiting_on"):
        label = a["waiting_on"]
    elif a.get("deciding"):     # a permission still its supervisor's or the rules': not the person's yet
        icon, label, style = "◌", "permission being decided", "busy"
    if a["status"] == "idle" and a.get("reported"):
        icon, label = "✓", "done"
    if (reason := needs_you(a, ws)):
        icon, label, style = "◆", reason, "alert"
    elif (pending_review := awaiting_review(a, ws)):  # autopilot will review it
        icon, label, style = "◇", pending_review, "dim"
    session_name = sessions.clean_label(a.get("session_name"))
    goal_summary = sessions.clean_label(a.get("session_summary"))
    name = session_name or goal_summary
    if not name:
        name = sessions.fallback_label(a["profile"], a["provider"], a.get("headless"))
    lines = [Line(fit(f"  {icon} {name}", width), style, agent=a, workspace=ws,
                  needs=1 if reason else 0)]
    if session_name and goal_summary and goal_summary != session_name and width > 5:
        lines.append(Line(fit(f"    {goal_summary}", width), "dim", workspace=ws))
    since = a.get("status_since")
    if a.get("waiting_on"):
        detail = [label]
    else:
        detail = [label + (f" for {ago(now - since)}" if since else "")]
    if a.get("pending"):
        detail.append(f"{plural(a['pending'], 'message')} queued")
    if a.get("unread"):
        detail.append(f"✉ {a['unread']} unread")
    if a.get("tokens"):
        detail.append(a["tokens"])
    if spend is not None:
        detail.append(spend if isinstance(spend, str) else pricing.money(spend))
    detail.append(a["id"][:6])
    lines += [Line(t, "dim", workspace=ws) for t in _wrap(" · ".join(detail), width, "    ")]
    if a.get("hooks_off"):
        # Its CLI runs none of brindle's hooks: say why, and how to fix it.
        warning = (f"⚠ hooks off ({a['hooks_off']}): status is read from its screen. "
                   "Turn them back on: /hooks, or disableAllHooks false.")
        lines += [Line(t, "alert", workspace=ws) for t in _wrap(warning, width, "    ")]
    for sub in a.get("subagents") or []:
        sub_name = sub.get("agent_type") or "subagent"
        if sub["ended_at"] is None:
            text, style = f"↳ {sub_name} · running {ago(now - sub['started_at'])}", "busy"
        else:
            text, style = f"↳ {sub_name} · ✓ done", "dim"
        # Not selectable: no `agent=`, so it can't be attached to or peeked.
        lines += [Line(t, style, workspace=ws) for t in _wrap(text, width, "    ")]
    return lines


def render_group(ws: dict, ags: list[dict], now: float, width: int, collapsed: bool,
                 repo: str | None = None, spend: dict[str, float | str] | None = None) -> list[Line]:
    """A workspace header and, unless folded, its agents: the ones needing
    you first, otherwise in their usual order."""
    needing = sum(bool(needs_you(a, ws)) for a in ags)
    lines = [Line(group_title(ws, len(ags), needing, width, collapsed, repo),
                  "alert" if collapsed and needing else "bold", workspace=ws, group=ws["id"],
                  needs=needing if collapsed else 0)]
    if collapsed:
        return lines
    if (info := git_summary(ws)):
        lines += [Line(t, "dim", workspace=ws) for t in _wrap(info, width, "  ")]
    if not ags:
        lines.append(Line("  no agents", "dim", workspace=ws))
    for a in sorted(ags, key=lambda a: not needs_you(a, ws)):
        lines += render_agent(a, ws, now, width, (spend or {}).get(a["id"]))
    return lines


def render(snap: list[dict], now: float, width: int = 80, pilot: dict | None = None,
           state: NavState | None = None,
           costs: tuple[watch_costs.Local, watch_costs.Remote | None] | None = None,
           messages=None) -> list[Line]:
    """``costs`` is the local figures and the (cached) remote ones; without it
    there is no Costs section. ``messages`` is the org's saved status
    (``pro.status.Saved``): its unread notices get a Messages section."""
    state = state or NavState()
    spend = costs[0].workers if costs else None
    # A workspace id is "<repo slug>/<name>": a session spanning several
    # repos (brindle.repos) labels each group with its repo.
    several = len({ws["id"].partition("/")[0] for ws in snap if "/" in ws["id"]}) > 1
    shown = snap
    if state.filter:
        shown = [dict(ws, agents=ags) for ws in snap
                 if (ags := matching_agents(ws, state.filter)) is not None]
    count = sum(len(ws["agents"]) for ws in shown)
    needing = any(needs_you(a, ws) for ws in shown for a in ws["agents"])
    lines = [Line(fit(summary(shown), width), "alert" if needing else "bold")]
    if snap:
        lines.append(Line(fit(f"{plural(count, 'agent')} in {plural(len(shown), 'workspace')}",
                              width), "dim"))
    lines.append(Line(""))
    if pilot:
        lines += render_autopilot(pilot, width)
    if messages is not None:
        from brindle.pro import status

        if box := status.render_messages(messages, width, status.GROUP in state.collapsed):
            lines += box
            lines.append(Line(""))
    if costs:
        lines += watch_costs.render(costs[0], costs[1], now, width, watch_costs.GROUP in state.collapsed)
        lines.append(Line(""))
    if not snap:
        for t in _wrap("Nothing running yet. Start a supervisor with `brindle`.", width, ""):
            lines.append(Line(t, "dim"))
        return lines
    if not shown:
        lines += [Line(t, "dim") for t in _wrap(f"Nothing matches “{state.filter}”.", width, "")]
        return lines
    for ws in shown:
        lines += render_group(ws, ws["agents"], now, width, ws["id"] in state.collapsed,
                              ws["id"].partition("/")[0] if several else None, spend)
        lines.append(Line(""))
    return lines


# -- --once ------------------------------------------------------------------

ANSI = {"bold": "1", "dim": "2", "busy": "35", "ok": "32", "alert": "1;33", "bad": "31",
        "accent": "1;32"}


def print_once(db: DB, repo_root: str | None, color: bool) -> str:
    out = []
    width = shutil.get_terminal_size().columns - 1
    panes = tmux.list_panes()
    snap = view.snapshot(db, repo_root, panes=panes)
    feed = watch_costs.Feed(repo_root)
    feed.get()
    feed.wait()                  # a one-shot print has nothing to draw meanwhile
    costs = (watch_costs.local(db, repo_root, snap), feed.get())
    # Inside a supervisor's tmux session, show that session's own goal.
    session = tmux.current_session()
    root_id = sidebar_follow.root_for_session(db, session) if session else None
    pilot = view.autopilot_entry(db, repo_root, panes=panes, root_id=root_id)
    for line in render(snap, time.time(), width, pilot, costs=costs):
        code = ANSI.get(line.style) if color else None
        out.append(f"\033[{code}m{line.text}\033[0m" if code else line.text)
    return "\n".join(out)


# -- interactive ---------------------------------------------------------------

# The footer: the first of these that fits, when there's room for one.
HELP = ["↑↓ ⏎ open  x close  ? keys", "? keys"]

# What `?` lists: (keys, what they do). Kept short enough for a 30-column
# sidebar: the keys in a 9-column field, then at most 19 columns of text.
KEYS = [
    ("↑↓ j k", "move"),
    ("PgUp/Dn", "page"),
    ("Home/End", "top / bottom"),
    ("⏎ a", "open the agent"),
    ("p", "peek at its screen"),
    ("x", "close (2× if busy)"),
    ("n", "next needing you"),
    ("Spc Tab", "fold group"),
    ("/", "filter, Esc clears"),
    ("r", "refresh"),
    ("?", "this help"),
    ("q", "quit"),
]
# In the sidebar, q quits brindle itself: the session pauses, as when the chat
# ends, and the person gets their prompt back.
SIDEBAR_QUIT = ("q", "quit brindle (2×)")
SIDEBAR_RENAME = ("r", "rename session")
# h hides the sidebar (the chat zooms; prefix S or prefix z brings it back). psmux has no prefix S.
SIDEBAR_SHOW_KEY = "prefix S" if tmux.DIALECT.hooks else "prefix z"
SIDEBAR_HIDE = ("h", f"hide ({SIDEBAR_SHOW_KEY})")
KEY_COLUMN = 9


def help_lines(width: int, in_tmux: bool = False, sidebar: bool = False) -> list[Line]:
    """The `?` overlay, drawn in place of the list."""
    overrides = {"q": SIDEBAR_QUIT, "r": SIDEBAR_RENAME} if sidebar else {}
    keys = [overrides.get(k, (k, what)) for k, what in KEYS]
    if sidebar:
        keys.insert(-1, SIDEBAR_HIDE)
    lines = [Line("Keys", "bold")]
    lines += [Line(fit(f"{k:<{KEY_COLUMN}}{what}", width)) for k, what in keys]
    lines += [Line(""), Line(fit("◆ needs you", width), "alert"),
              Line(fit("◇ autopilot will review", width), "dim")]
    if in_tmux:
        lines += [Line(t, "dim") for t in _wrap("prefix L: back from an agent", width, "")]
        if sidebar:
            lines += [Line(t, "dim") for t in _wrap(
                f"{SIDEBAR_SHOW_KEY}: show the sidebar again. To copy chat text: drag in the chat, "
                "or prefix z zooms it", width, "")]
    lines += [Line(t, "dim") for t in _wrap("any key to go back", width, "")]
    return lines


def footer(state: NavState, width: int) -> Line | None:
    """The bottom line: the filter while there is one, else a key hint."""
    if state.rename_id is not None or state.filtering or state.filter:
        if state.rename_id is not None:
            prompt = "Name: " if state.rename_text else "Name (blank clears): "
            text, editing = prompt + state.rename_text + "▏", True
        else:
            text = "/" + state.filter + ("▏" if state.filtering else "  Esc clears")
            editing = state.filtering
        if len(text) > width:  # keep the end, where the typing happens
            text = "…" + text[len(text) - width + 1:] if width > 1 else ""
        return Line(text, "accent" if editing else "dim")
    return next((Line(h, "dim") for h in HELP if len(h) <= width), None)

# Closing a running agent stops it, so it takes a second `x` on the same row
# within this many seconds. A stopped one closes on the first press.
CLOSE_CONFIRM_SECONDS = 4.0
STOPPED = ("exited", "paused", "done")


def close_request(agent: dict, armed: tuple[str, float] | None,
                  now: float) -> tuple[bool, tuple[str, float] | None, str]:
    """What an `x` press on ``agent``'s row does: (close it now, the new
    armed state, a notice to show). ``armed`` is (agent id, when) from an
    earlier press waiting for its confirmation; closing a stopped row leaves
    another row's arming as it was."""
    if agent["status"] in STOPPED:
        return True, armed, f"closed {agent['id'][:6]}"
    if armed and armed[0] == agent["id"] and now - armed[1] <= CLOSE_CONFIRM_SECONDS:
        return True, None, f"stopped and closed {agent['id'][:6]}"
    return False, (agent["id"], now), "still running: x again to stop and close it"


def quit_request(armed: tuple[str, float] | None, now: float,
                 key: str = "q") -> tuple[bool, tuple[str, float] | None, str]:
    """What quitting brindle from the sidebar does: the first press arms it,
    a second within CLOSE_CONFIRM_SECONDS goes. ``armed`` is shared with
    close_request, under the id "quit"."""
    if armed and armed[0] == "quit" and now - armed[1] <= CLOSE_CONFIRM_SECONDS:
        return True, None, "quitting brindle: this session is paused"
    return False, ("quit", now), f"{key} again to quit brindle (brindle continue resumes)"

def wheel_down_mask() -> int:
    """The bstate bit for wheel-down. ncurses only defines BUTTON5_PRESSED
    when built with mouse version > 1; under version 1 (e.g. some macOS
    builds) wheel-down arrives as REPORT_MOUSE_POSITION instead."""
    return getattr(curses, "BUTTON5_PRESSED", curses.REPORT_MOUSE_POSITION)


def mouse_mask() -> int:
    """The mouse events the dashboard asks for: clicks and the wheel."""
    mask = curses.BUTTON1_CLICKED | curses.BUTTON4_PRESSED | wheel_down_mask()
    if sys.platform == "win32":
        # PDCurses drops wheel events unless the mask also has its MOUSE_WHEEL_SCROLL
        # bit, which Python doesn't name (and which ncurses gives another meaning).
        mask |= 0x02000000
    return mask


def wheel_step(bstate: int) -> int:
    """Lines to scroll for a mouse event: -3 for wheel-up, 3 for wheel-down,
    0 for anything else."""
    if bstate & curses.BUTTON4_PRESSED:
        return -3
    if bstate & wheel_down_mask():
        return 3
    return 0


def clamp_scroll(offset: int, total: int, visible: int) -> int:
    """Keep a scroll offset from running past the content or negative."""
    return max(0, min(offset, max(0, total - visible)))


def scroll_into_view(offset: int, index: int, visible: int, total: int) -> int:
    """Adjust ``offset`` so row ``index`` is on screen, then clamp."""
    if index < offset:
        offset = index
    elif visible and index >= offset + visible:
        offset = index - visible + 1
    return clamp_scroll(offset, total, visible)


def content_layout(total: int, height: int, offset: int) -> tuple[int, bool, bool]:
    """How many rows of ``lines`` actually fit in ``height``, and whether the
    "more above"/"more below" indicators are needed -- each gets its own
    reserved row rather than overwriting a content row. Top's need doesn't
    depend on how many rows remain (only on ``offset``), so this doesn't have
    to iterate: reserving a row for it can only ever make "more below" more
    true, never flip it back to false."""
    show_above = offset > 0
    content_rows = max(0, height - (1 if show_above else 0))
    show_below = content_rows > 0 and offset + content_rows < total
    if show_below:
        content_rows -= 1
    return content_rows, show_above, show_below


def nearest_visible_row(rows: list[int], offset: int, visible: int) -> int:
    """After a page-only scroll (PageUp/PageDown/Home/End), the index into
    ``rows`` (agent row positions) closest to the new page, so the selection
    follows it instead of scrolling off screen."""
    if not rows:
        return 0
    in_view = [i for i, r in enumerate(rows) if offset <= r < offset + max(visible, 1)]
    if in_view:
        return in_view[0]
    return min(range(len(rows)), key=lambda i: abs(rows[i] - offset))


# -- navigation ----------------------------------------------------------------

ESC = 27
ENTER_KEYS = (curses.KEY_ENTER, 10, 13) if curses else (10, 13)
BACKSPACE_KEYS = (curses.KEY_BACKSPACE, 127, 8) if curses else (127, 8)
# curses' own codes for the rest (PDCurses' differ from ncurses'), with ncurses' where there is no
# curses module, so handle_key (the keyboard logic, which draws nothing) also runs there.
KEY_DOWN, KEY_UP, KEY_HOME, KEY_NPAGE, KEY_PPAGE, KEY_END, KEY_RESIZE = (
    getattr(curses, name, code) for name, code in (
        ("KEY_DOWN", 258), ("KEY_UP", 259), ("KEY_HOME", 262), ("KEY_NPAGE", 338),
        ("KEY_PPAGE", 339), ("KEY_END", 360), ("KEY_RESIZE", 410)))


def selectable(lines: list[Line]) -> list[int]:
    """Indices of the rows the cursor can sit on: agents and workspace headers."""
    return [i for i, ln in enumerate(lines) if ln.agent or ln.group]


def row_key(ln: Line) -> str:
    """What identifies a row across refreshes, however the rows reorder."""
    return f"a:{ln.agent['id']}" if ln.agent else f"g:{ln.group}"


def _select(state: NavState, lines: list[Line], rows: list[int], pos: int) -> int:
    i = rows[pos]
    state.selected, state.pos = row_key(lines[i]), pos
    state.group = lines[i].workspace["id"] if lines[i].workspace else None
    return i


def selection(state: NavState, lines: list[Line]) -> int | None:
    """The index in ``lines`` of the selected row, or None if nothing can be
    selected. It stays on the same agent (or header) when rows move. If that
    row is gone: its group's header when the group was folded, else whatever
    now sits where it was. With nothing chosen yet, the first agent."""
    rows = selectable(lines)
    if not rows:
        return None
    keys = [row_key(lines[i]) for i in rows]
    if state.selected in keys:
        return _select(state, lines, rows, keys.index(state.selected))
    if state.selected is None:
        first = next((p for p, i in enumerate(rows) if lines[i].agent), 0)
        return _select(state, lines, rows, first)
    if state.group in state.collapsed and f"g:{state.group}" in keys:
        return _select(state, lines, rows, keys.index(f"g:{state.group}"))
    return _select(state, lines, rows, min(state.pos, len(rows) - 1))


def _toggle_group(state: NavState, lines: list[Line], i: int) -> None:
    ws = lines[i].workspace
    if not ws:
        if lines[i].group == watch_costs.GROUP:    # the Costs header
            state.collapsed ^= {watch_costs.GROUP}
            state.selected, state.group, state.follow = f"g:{watch_costs.GROUP}", None, True
        elif lines[i].group == "@messages":        # the Messages header (pro.status.GROUP)
            state.collapsed ^= {"@messages"}
            state.selected, state.group, state.follow = "g:@messages", None, True
        return
    state.collapsed ^= {ws["id"]}
    state.selected, state.group, state.follow = f"g:{ws['id']}", ws["id"], True


def handle_key(state: NavState, key: int | str, lines: list[Line], visible: int,
               sidebar: bool = True) -> str | None:
    """Apply ``key`` to ``state``. Returns what the loop has to do beyond
    redrawing: "quit", "refresh", or "attach"/"peek"/"close" on the selected
    agent, or "rename" on the session captured when the prompt opened.
    ``visible`` is how many rows of ``lines`` fit on screen."""
    if key in (-1, KEY_RESIZE):
        return "refresh"
    if state.help:  # any key closes it, and does nothing else
        state.help = False
        return None
    if state.rename_id is not None:
        if key == ESC:
            state.rename_id, state.rename_text = None, ""
        elif key in ENTER_KEYS:
            return "rename"
        elif key in BACKSPACE_KEYS:
            state.rename_text = state.rename_text[:-1]
        elif isinstance(key, str):
            state.rename_text += key
        elif 32 <= key < 127:
            state.rename_text += chr(key)
        return None
    if isinstance(key, str):
        return None
    if state.filtering:
        if key == ESC:
            state.filter, state.filtering = "", False
        elif key in ENTER_KEYS:
            state.filtering = False
        elif key in BACKSPACE_KEYS:
            state.filter = state.filter[:-1]
        elif 32 <= key < 127:
            state.filter += chr(key)
        elif key in (KEY_UP, KEY_DOWN):  # move through the matches meanwhile
            _move(state, lines, -1 if key == KEY_UP else 1)
        state.follow = True
        return None
    i = selection(state, lines)
    agent = lines[i].agent if i is not None else None
    if key == ESC and state.filter:
        state.filter, state.follow = "", True
        return None
    if key in quit_keys(sidebar):
        return "quit"
    if key == ord("r"):
        if (sidebar and agent and agent["mode"] == "interactive"
                and agent.get("parent_id") is None and not agent.get("locked")):
            state.rename_id = agent["id"]
            return None
        return "refresh"
    if key == ord("h") and sidebar:
        return "hide"
    if key == ord("?"):
        state.help = True
    elif key == ord("/"):
        state.filtering = True
    elif key in (KEY_UP, ord("k")):
        _move(state, lines, -1)
    elif key in (KEY_DOWN, ord("j")):
        _move(state, lines, 1)
    elif key == ord("n"):
        _next_needing(state, lines)
    elif key in (ord(" "), ord("\t")) and i is not None:
        _toggle_group(state, lines, i)
    elif key in (*ENTER_KEYS, ord("a")) and i is not None:
        if agent:
            return "attach"
        _toggle_group(state, lines, i)
    elif key == ord("p") and agent:
        return "peek"
    elif key == ord("x") and agent:
        return "close"
    elif key in (KEY_NPAGE, KEY_PPAGE, KEY_HOME, KEY_END):
        step = max(1, visible)
        state.offset = clamp_scroll({KEY_NPAGE: state.offset + step,
                                     KEY_PPAGE: state.offset - step,
                                     KEY_HOME: 0,
                                     KEY_END: len(lines)}[key], len(lines), visible)
        rows = selectable(lines)
        if rows:
            _select(state, lines, rows, nearest_visible_row(rows, state.offset, visible))
    return None


def _move(state: NavState, lines: list[Line], step: int) -> None:
    i = selection(state, lines)
    if i is None:
        return
    rows = selectable(lines)
    _select(state, lines, rows, max(0, min(len(rows) - 1, rows.index(i) + step)))
    state.follow = True


def _next_needing(state: NavState, lines: list[Line]) -> None:
    """Select the next row needing you after the current one, wrapping
    round; a folded group hiding some counts as one."""
    i = selection(state, lines)
    rows = selectable(lines)
    if i is None:
        return
    start = rows.index(i)
    order = rows[start + 1:] + rows[:start + 1]
    target = next((r for r in order if lines[r].needs), None)
    if target is None:
        state.notice = "nothing needs you"
        return
    _select(state, lines, rows, rows.index(target))
    state.follow = True


# The desktop app's dark palette (app/src/styles.css) as xterm-256 colours.
PALETTE_256 = {
    "accent": 78,     # pass green
    "busy": 140,      # branch lavender: working
    "ok": 78,         # pass green: idle / done
    "alert": 173,     # sap orange: needs you
    "bad": 210,       # fail red: stopped
    "dim": 245,
    "strand_o": 173, "strand_p": 140, "strand_g": 78, "strand_b": 180,  # the text lens
    "text": 255,
    "select_bg": 234, # subtle row highlight
}
PALETTE_256_LIGHT = {
    **PALETTE_256,
    "accent": 94, "busy": 61, "ok": 29, "alert": 130, "bad": 160,
    "strand_o": 130, "strand_p": 61, "strand_g": 29, "strand_b": 94,
    "dim": 243, "text": 234, "select_bg": 255,
}


def _styles(bg: tuple[int, int, int] | None = None) -> dict[str, int]:
    """Curses attributes by role; bg is the terminal background, dark if unknown."""
    attrs = {"normal": curses.A_NORMAL, "bold": curses.A_BOLD, "dim": curses.A_DIM,
             "accent": curses.A_BOLD, "select": curses.A_REVERSE, "bar": curses.A_BOLD}
    if not curses.has_colors():
        attrs.update(busy=curses.A_NORMAL, ok=curses.A_NORMAL,
                     alert=curses.A_BOLD, bad=curses.A_DIM, strand_o=curses.A_NORMAL,
                     strand_p=curses.A_NORMAL, strand_g=curses.A_NORMAL, strand_b=curses.A_NORMAL)
        return attrs
    curses.use_default_colors()
    if curses.COLORS >= 256:
        light = bg is not None and sidebar_logo.theme(bg) == "light"
        p = PALETTE_256_LIGHT if light else PALETTE_256
        pairs = [("accent", p["accent"], -1), ("busy", p["busy"], -1), ("ok", p["ok"], -1),
                 ("alert", p["alert"], -1), ("bad", p["bad"], -1), ("dim", p["dim"], -1),
                 ("normal", p["text"], -1), ("select", p["text"], p["select_bg"]),
                 ("strand_o", p["strand_o"], -1), ("strand_p", p["strand_p"], -1),
                 ("strand_g", p["strand_g"], -1), ("strand_b", p["strand_b"], -1),
                 ("bar", p["accent"], p["select_bg"])]
    else:
        pairs = [("accent", curses.COLOR_GREEN, -1), ("busy", curses.COLOR_MAGENTA, -1),
                 ("ok", curses.COLOR_GREEN, -1), ("alert", curses.COLOR_YELLOW, -1),
                 ("bad", curses.COLOR_RED, -1), ("dim", -1, -1), ("normal", -1, -1),
                 ("select", curses.COLOR_WHITE, curses.COLOR_BLACK),
                 ("strand_o", curses.COLOR_YELLOW, -1), ("strand_p", curses.COLOR_MAGENTA, -1),
                 ("strand_g", curses.COLOR_GREEN, -1), ("strand_b", curses.COLOR_RED, -1),
                 ("bar", curses.COLOR_GREEN, curses.COLOR_BLACK)]
    for i, (name, fg, bg) in enumerate(pairs, start=1):
        curses.init_pair(i, fg, bg)
        attrs[name] = curses.color_pair(i)
    attrs["accent"] |= curses.A_BOLD
    attrs["bold"] = attrs["normal"] | curses.A_BOLD
    attrs["alert"] |= curses.A_BOLD
    attrs["bar"] |= curses.A_BOLD
    if curses.COLORS < 256:
        attrs["dim"] |= curses.A_DIM
    return attrs


def _attach(agent: dict, ws: dict, db: DB) -> str | None:
    """Leave curses, attach to the agent's tmux window, come back on detach.
    Returns why this terminal can't be moved there, on Windows."""
    record = db.get_workspace(ws["id"])
    if not record or not agent.get("window"):
        return None
    tmux.select_window(agent["window"])
    curses.endwin()
    if tmux.inside_this_server():
        # Never a second client attached from inside this server's own pane
        # (see tmux.inside_this_server): switch the one we're in.
        try:
            tmux.switch_client(agent["window"])
        except tmux.TmuxError as e:
            if sys.platform == "win32":     # psmux: switch_client is off, and says why
                return str(e)
    else:
        subprocess.run(tmux.attach_command(record.tmux_session))
    return None


def _peek(stdscr, agent: dict, styles: dict[str, int]) -> None:
    try:
        # The agent's own server: its pane id names another pane elsewhere.
        screen = tmux.capture(agent["window"], lines=200,
                              server=agent.get("tmux_server") or None).rstrip().splitlines()
    except tmux.TmuxError as e:
        screen = [f"(can't read the agent's terminal: {e})"]
    h, w = stdscr.getmaxyx()
    stdscr.erase()
    title = f" {agent['id']} ({agent['profile']}) — last lines of its terminal · any key to go back "
    stdscr.addnstr(0, 0, title, w - 1, styles["bold"] | curses.A_REVERSE)
    body = screen[-(h - 2):]
    for i, text in enumerate(body, start=1):
        stdscr.addnstr(i, 0, text, w - 1)
    stdscr.refresh()
    stdscr.timeout(-1)
    stdscr.getch()
    stdscr.timeout(int(REFRESH_SECONDS * 1000))


# The lens as text, for terminals that can't show the braid image: three rows,
# each a (text, style) run list, 8 columns wide.
LENS_WIDTH = 8
LENS = [
    [("  ╭──╮", "strand_o")],
    [("━━", "strand_b"), ("┿━━┿", "strand_p"), ("━━", "strand_g")],
    [("  ╰──╯", "strand_g")],
]
COMPACT_LOGO = [("━", "strand_b"), ("Θ", "strand_o"), ("━", "strand_g")]  # for one-line headers


def _braid_fits(w: int, braid: int) -> bool:
    """Whether the name fits beside a lens or braid image `braid` cells wide."""
    return 0 < braid and 2 + braid + len("brindle") < w - 1


def _header_rows(h: int, w: int, braid: int) -> int:
    """The first row below the header: see _draw_logo."""
    return 2 if h < 18 else sidebar_logo.ROWS + 1


def _draw_logo(stdscr, w: int, styles: dict[str, int], braid: int = 0) -> int:
    """The header. `braid` is the width in cells of the braid image the caller
    puts over rows 0-2 from column 1 (0: none): its cells are left alone. Without
    it, or when the name wouldn't fit beside it, the text lens is drawn instead.
    The name and version go beside either. Returns the first free row."""
    clock = time.strftime("%H:%M")
    if not _braid_fits(w, braid):
        braid = 0
        for y, runs in enumerate(LENS):
            x = 1
            for text, style in runs:
                if x < w - 2:
                    stdscr.addnstr(y, x, text, w - 2 - x, styles[style])
                x += len(text)
    rows, x = sidebar_logo.ROWS, 2 + (braid or LENS_WIDTH)
    if x < w - 1:
        stdscr.addnstr(1, x, "brindle", w - 1 - x, styles["bold"])
        stdscr.addnstr(2, x, f"v{brindle.__version__}", w - 1 - x, styles["dim"])
    if w > len(clock) + 16 and w - 1 - len(clock) > 1 + braid:
        stdscr.addnstr(0, w - 1 - len(clock), clock, len(clock), styles["dim"])
    stdscr.addnstr(rows, 1, "─" * max(0, w - 3), w - 2, styles["dim"])
    return rows + 1


def _draw_compact_logo(stdscr, w: int, styles: dict[str, int]) -> int:
    """One-line header for short panes."""
    for x, (text, style) in enumerate(COMPACT_LOGO, start=1):
        if x < w - 2:
            stdscr.addnstr(0, x, text, w - 2 - x, styles[style])
    if w > 6:
        stdscr.addnstr(0, 5, "brindle", w - 6, styles["bold"])
    stdscr.addnstr(1, 1, "─" * max(0, w - 3), w - 2, styles["dim"])
    return 2


def quit_keys(sidebar: bool) -> tuple[int, ...]:
    """Keys that close the dashboard. In the sidebar only `q` does: a stray
    Esc (easy to hit after clicking into the pane) shouldn't dismiss it."""
    return (ord("q"),) if sidebar else (ord("q"), 27)


def _agents_running(db: DB, repo_root: str | None) -> bool:
    """Whether any agent of the view's workspaces is at work: marked busy and,
    as a row may outlive its pane, running. Only the busy rows are checked,
    with one pane listing for each tmux server they are on."""
    # Each server's panes and their owners; None for one that couldn't be
    # listed, which isn't asked again (a hung one would stall for every row).
    listed: dict[str | None, tuple[tmux.PaneSnapshot, dict[str, str]] | None] = {}
    for ws in view.session_workspaces(db, repo_root):
        for a in db.list_agents(ws.id):
            if a.status not in ("processing", "starting") or view.past_worker(a):
                continue
            server = agents.server_of(a)
            if server not in listed:
                try:
                    panes = tmux.list_panes(server=server)
                    listed[server] = panes, agents.pane_owners(db, panes)
                except tmux.TmuxError:
                    listed[server] = None
            if (found := listed[server]) and agents.is_alive(a, found[0]) and agents.owns_pane(db, a, found[1]):
                return True
    return False


def _start_status():
    """The org status poller for this sidebar, started; None when brindle isn't
    signed in (or in air-gap mode). It keeps the entitlement renewed and, for a
    team, polls the org status, only while a brindle session is open."""
    try:
        from brindle.pro import license, status

        if airgap.enabled():
            return None
        license.current(refresh=False)  # raises when not logged in: nothing to renew
        # Running workers touch() the activity clock from the loop, which keeps the pace at 60s.
        poller = status.Poller()
        return poller if poller.start() else None
    except Exception:  # noqa: BLE001 - no license, no Pro: no poll
        return None


def _read_key(stdscr, state: NavState) -> int | str:
    if state.rename_id is None:
        key = stdscr.getch()
        # PDCurses (Windows) gives the keypad's Enter and slash codes of their own.
        if key == getattr(curses, "PADENTER", None):
            return 10
        if key == getattr(curses, "PADSLASH", None):
            return ord("/")
        return key
    try:
        key = stdscr.get_wch()
    except curses.error:  # no key arrived before the next refresh
        return -1
    return ord(key) if isinstance(key, str) and not key.isprintable() else key


def _loop(stdscr, repo_root: str | None, sidebar: bool = False,
          logo: sidebar_logo.Braid | None = None) -> str | None:
    install = upgrade.InstallWatch()
    # The session this sidebar belongs to: quitting the sidebar quits it.
    home_pane = tmux.DIALECT.own_pane() if sidebar else None
    own_root = agents.sidebar_root(home_pane) if sidebar else None
    # Without hooks (psmux) this loop keeps the sidebar's place itself.
    keeper = sidebar_follow.SidebarKeeper(own_root, home_pane) \
        if own_root and home_pane and not tmux.DIALECT.hooks else None
    kept_at = 0.0
    curses.curs_set(0)
    styles = _styles(logo.bg if logo is not None else None)
    stdscr.timeout(int(REFRESH_SECONDS * 1000))
    try:
        curses.mousemask(mouse_mask())
    except curses.error:
        pass
    db = DB()
    state = NavState()
    snap: list[dict] = []
    pilot: dict | None = None
    stale = True
    armed: tuple[str, float] | None = None
    shown: tuple | None = None  # the braid image last sent, by pane size and sixel
    seen_by: str | None = None  # who is showing this pane (sidebar_logo.viewer)
    held = -1                        # a key typed into an unseen pane, for the pass that reads the view
    unseen_version = None            # the database at the last unseen tick
    active_at = 0.0                  # when an unseen sidebar last looked for running agents
    notice, notice_until = "", 0.0
    culled_at = homed_at = viewed_at = 0.0
    look = TmuxLook()
    homed_look = viewed_look = -1   # the look (TmuxLook.taken) each last went with
    feed = watch_costs.Feed(repo_root)
    spend = watch_costs.Local()
    poller, bar, delivered_at = _start_status(), None, 0.0
    scoped_at = 0.0
    seen_version, refreshed_at, drawn_at, quiet, last_clock = None, 0.0, 0.0, False, ""
    git_at, git_seen = 0.0, {}       # the last git stamp check, and the stamps the view was read with
    last_frame: tuple | None = None  # what is on screen; None forces a repaint
    if poller is not None and (own_pane := tmux.DIALECT.own_pane()):
        from brindle.pro import status as org_status

        bar = org_status.Bar(tmux.pane_session(own_pane))
    while True:
      # One pass: a failure in it is logged and the next pass carries on. Only
      # a deliberate quit (or the pane closing) ends the sidebar.
      try:
        if install.changed():
            return RESTART
        if own_root and repo_root and time.time() - scoped_at >= 30.0:
            scoped_at = time.time()
            try:
                check_scope.deliver_notice(db, repo_root, own_root)
            except Exception:  # noqa: BLE001 - a notice never takes the sidebar down
                pass
        if poller is not None and own_root and time.time() - delivered_at >= 5.0:
            try:
                from brindle.pro import status as org_status

                org_status.deliver_ended(db, own_root)
            except Exception:  # noqa: BLE001 - a notice never takes the sidebar down
                pass
        if poller is not None and poller.saved is not None:
            if bar is not None:
                bar.publish(poller.saved)      # sets the tmux option only on a change
            if own_root and time.time() - delivered_at >= 5.0:
                delivered_at = time.time()
                try:
                    from brindle.pro import status as org_status

                    org_status.deliver_notices(db, own_root, poller.saved)
                except Exception:  # noqa: BLE001 - a notice never takes the sidebar down
                    pass
        if time.time() - culled_at >= CULL_SECONDS:
            culled_at = time.time()
            _cull_in_background()
        if keeper is not None and time.time() - kept_at >= REFRESH_SECONDS:
            kept_at = time.time()
            _keep_place(keeper, db)
        # While quiet, the two tmux looks below go with a fresh TmuxLook (at most
        # one each per look), not with every idle refresh. An unseen sidebar takes
        # no looks, so it comes home at the look's pace. Neither is for psmux: no
        # pane leaves its session there, and it can't say who is viewing one.
        if (own_root and keeper is None and time.time() - homed_at >= (IDLE_SECONDS if quiet else HOME_SECONDS)
                and not (quiet and homed_look == look.taken and time.time() - homed_at < TMUX_LOOK_SECONDS)):
            homed_at, homed_look = time.time(), look.taken
            try:
                agents.sidebar_come_home(db, own_root, tmux.DIALECT.own_pane())
            except Exception:  # noqa: BLE001 - never let a move take the sidebar down
                pass
        # A terminal newly showing this pane (a session switch, a new session's
        # first attach) gets a blank pane from iTerm2 until it's all redrawn.
        # Once per refresh, not per key: each look is a tmux call, and a mouse
        # wheel sends a burst of keys.
        viewed = False
        # An unseen sidebar is asked every refresh, so that a viewer appearing
        # reads at once: what it shows may be old even with no commit.
        unseen = sidebar and seen_by == ""
        if (keeper is None and time.time() - viewed_at >= (IDLE_SECONDS if quiet and not unseen else REFRESH_SECONDS)
                and not (quiet and not unseen and viewed_look == look.taken)):
            viewed_at, viewed_look, viewed = time.time(), look.taken, True
            if (viewer := sidebar_logo.viewer()) != seen_by:
                if unseen:
                    stale = True
                    look.invalidate()
                seen_by = viewer
                stdscr.clear()
                shown = last_frame = None
                if logo is not None:
                    logo.recheck()
        if sidebar and seen_by == "":
            # Nobody is looking: no read and no drawing. What acts outside the
            # pane ran above; the org poll's pace still follows working agents.
            # Once a minute is plenty: the poll slows only after a quarter hour without activity.
            if poller is not None and time.time() - active_at >= TMUX_LOOK_SECONDS:
                active_at = time.time()
                if _agents_running(db, repo_root):
                    from brindle.pro import status as org_status

                    org_status.touch()
            key = _read_key(stdscr, state)
            version = db.data_version()
            quiet, unseen_version = version == unseen_version, version
            if key != -1:   # a resize, the follow hook's redraw: someone may be there
                held, seen_by, viewed_at, quiet, stale = key, None, time.time(), False, True
                look.invalidate()
            continue
        h, w = stdscr.getmaxyx()
        # The braid image's sixel and width in cells, when the terminal shows it.
        braid = (logo.image(ask=viewed or not quiet) if logo is not None and h >= 18 else None) \
            or ("", 0)
        width = max(1, w - 2)  # text starts at column 1, after the selection bar
        # The git files of the shown worktrees move with no commit or tmux change
        # (an edit, a stage), so they are stamped on the idle cadence and read again
        # when a stamp moved.
        if time.time() - git_at >= IDLE_SECONDS:
            git_at = time.time()
            if _git_stamp(snap) != git_seen:
                stale = True
        # The full read: after a key, a commit, a failed pass or a git change (stale),
        # or when the tmux look is due. A tick that is neither only redraws, below.
        snap_changed = stale or time.time() - refreshed_at >= TMUX_LOOK_SECONDS
        if snap_changed:
            version = db.data_version()     # before the read: a commit made during it stays pending
            try:
                panes = look.take(time.time())
            except tmux.TmuxTimeout as e:
                # A hung server: keep the last snapshot on screen (an empty
                # pane list would show every agent as stopped) and say so.
                state.notice = f"{str(e).partition(':')[0]}; showing the last snapshot"
                refreshed_at = time.time() - TMUX_LOOK_SECONDS + IDLE_SECONDS   # asked again at the idle pace
            else:
                snap = view.snapshot(db, repo_root, panes=panes, read_screens=look.fresh)
                pilot = view.autopilot_entry(db, repo_root, panes=panes, root_id=own_root)
                # The baseline is what this read counted (only a read that ran sets it):
                # a git change since that count, even mid-read, stays pending.
                git_seen = _git_observed(snap)
                # Local figures come from the read they were summed over, also while help hides
                # them (a held key re-reads, so it re-totals too).
                spend = watch_costs.local(db, repo_root, snap)
                refreshed_at = look.at      # a read with kept panes doesn't put off the next look
            stale = False
            seen_version = version
        # Re-rendered every pass: folding, filtering and `?` change it between refreshes.
        drawn_at = time.time()
        if state.help:
            lines = help_lines(width, bool(os.environ.get("TMUX")), sidebar)
            selected = None
        else:
            # The network figures come from the feed's thread.
            lines = render(snap, time.time(), width, pilot, state, costs=(spend, feed.get()),
                           messages=poller.saved if poller is not None else None)
            selected = selection(state, lines)
        if state.notice:
            notice, notice_until, state.notice = state.notice, time.time() + CLOSE_CONFIRM_SECONDS, ""

        top = _header_rows(h, w, braid[1])
        bottom = [Line(t, "dim") for t in _wrap(notice, width, "")] \
            if notice and time.time() < notice_until else []
        # The key hint only when it leaves room for a few rows; prompts always.
        if (last := footer(state, width)) and (h - top - len(bottom) >= 8 or state.filter
                                               or state.filtering or state.rename_id is not None):
            bottom.append(last)
        raw_visible = max(0, h - top - 1 - len(bottom))
        state.offset = clamp_scroll(state.offset, len(lines), raw_visible)
        visible, show_above, show_below = content_layout(len(lines), raw_visible, state.offset)
        if state.follow and selected is not None:
            state.offset = scroll_into_view(state.offset, selected, visible, len(lines))
            visible, show_above, show_below = content_layout(len(lines), raw_visible, state.offset)
            state.follow = False
        offset = state.offset
        content_top = top + (1 if show_above else 0)
        if stdscr.getmaxyx() != (h, w):
            continue  # resized while this frame was laid out: lay it out again
        page = lines[offset:offset + visible]
        last_clock = time.strftime("%H:%M")  # the header's clock: a new minute is a new frame
        frame = (last_clock, h, w, braid[1], offset, selected, top, content_top, visible, show_above,
                 show_below, tuple((ln.text, ln.style) for ln in page),
                 tuple((ln.text, ln.style) for ln in bottom))
        try:
            if frame != last_frame:  # an unchanged frame is not redrawn
                _paint(stdscr, h, w, styles, braid[1], page, offset,
                       selected, top, content_top, visible, show_above, show_below, bottom)
                last_frame = frame
        except curses.error:
            # The pane changed size under the frame (curses refuses a cell past
            # its edge): skip it, the next tick repaints at the new size.
            shown = last_frame = None
        else:
            # The image goes over the cells _draw_logo left blank, once: again only
            # when something may have written over them (a resize, a clear, a peek).
            image = (h, w, braid[0]) if h >= 18 and _braid_fits(w, braid[1]) else None
            if image is not None and image != shown:
                sidebar_logo.show(1, braid[0])
            shown = image

        key, held = held if held != -1 else _read_key(stdscr, state), -1
        # A complete frame, nothing typed, nothing committed, no notice to expire, no
        # redraw due for the ages, no git stamp check or tmux look due: this tick has
        # nothing to do. Waiting here, not looping back, keeps a quiet tick from
        # reading or re-rendering; it ends on a key, a commit, or one of those being due.
        quiet = False
        while (key == -1 and last_frame is not None and not stale
               and not (notice and time.time() < notice_until)
               and db.data_version() == seen_version
               and time.time() - git_at < IDLE_SECONDS
               and time.time() - refreshed_at < TMUX_LOOK_SECONDS
               and time.time() - drawn_at < IDLE_SECONDS
               and time.strftime("%H:%M") == last_clock):
            quiet = True
            if keeper is not None and time.time() - kept_at >= REFRESH_SECONDS:
                kept_at = time.time()
                _keep_place(keeper, db)
            key = _read_key(stdscr, state)
        if key == curses.KEY_RESIZE:
            shown = last_frame = None
        if key != -1 or any(a["status"] in ("processing", "starting") for ws in snap
                            for a in ws["agents"]):
            from brindle.pro import status as org_status

            org_status.touch()          # keeps the org status poll at its 60s pace
        if key == REPAINT:
            stdscr.clear()
            shown = last_frame = None
            continue
        if key == curses.KEY_MOUSE:
            try:
                _, mx, my, _, bstate = curses.getmouse()
            except curses.error:
                bstate = 0
            if step := wheel_step(bstate):
                state.offset = clamp_scroll(offset + step, len(lines), visible)
            elif bstate & curses.BUTTON1_CLICKED and not state.help:
                clicked = my - content_top + offset
                if clicked in (rows := selectable(lines)):
                    _select(state, lines, rows, rows.index(clicked))
                    state.follow = True
            continue
        action = handle_key(state, key, lines, visible, sidebar)
        if action == "refresh":
            # An idle tick (the clock alone) reads nothing: the full read is due with
            # the tmux look, see above. A key or a commit may mean a pane came or
            # went, so it re-reads now, and the tmux look with it.
            if key != -1 or db.data_version() != seen_version:
                stale = True
                look.invalidate()
        elif action == "quit":
            if not own_root:
                return
            now = time.time()
            go, armed, notice = quit_request(armed, now)
            notice_until = now + CLOSE_CONFIRM_SECONDS
            if go:
                agents.quit_later(own_root)
                return
        elif action == "hide":
            if sidebar and (own_pane := tmux.DIALECT.own_pane()):
                tmux.toggle_sidebar(own_pane)
        elif action == "rename" and state.rename_id is not None:
            root_id, name = state.rename_id, state.rename_text
            state.rename_id, state.rename_text = None, ""
            try:
                sessions.rename(db, root_id, name)
            except agents.AgentError as e:
                state.notice = str(e)
            stale = True
        elif action == "attach" and selected is not None:
            if why := _attach(lines[selected].agent, lines[selected].workspace, db):
                state.notice = why
            if sys.platform == "win32":
                # PDCurses comes back at the size it left with, and a resize made
                # meanwhile was the attached program's to read: ask the console.
                stdscr.refresh()
                curses.resize_term(0, 0)
            stdscr.clear()
            stale, shown, last_frame = True, None, None
            look.invalidate()
        elif action == "peek" and selected is not None:
            _peek(stdscr, lines[selected].agent, styles)
            stale, shown, last_frame = True, None, None
            look.invalidate()
        elif action == "close" and selected is not None:
            agent = lines[selected].agent
            now = time.time()
            if own_root and agent["id"] == own_root:
                # This sidebar's own session: closing its chat is quitting brindle.
                go, armed, notice = quit_request(armed, now, key="x")
                notice_until = now + CLOSE_CONFIRM_SECONDS
                if go:
                    agents.quit_later(own_root)
                    return
                continue
            close_now, armed, notice = close_request(agent, armed, now)
            notice_until = now + CLOSE_CONFIRM_SECONDS
            if close_now:
                try:
                    agents.close(db, agent["id"])
                except agents.AgentError as e:
                    notice = str(e)
                stale = True
                look.invalidate()
      except Exception:  # noqa: BLE001 - one bad pass never ends the sidebar
        _log_error("sidebar pass failed")
        stale, shown, last_frame = True, None, None
        look.invalidate()
        # Wait out the refresh (a pass that fails every time mustn't spin), still
        # honouring a quit typed meanwhile.
        if stdscr.getch() in quit_keys(sidebar):
            if not own_root:
                return
            now = time.time()
            go, armed, notice = quit_request(armed, now)
            notice_until = now + CLOSE_CONFIRM_SECONDS
            if go:
                agents.quit_later(own_root)
                return


def _keep_place(keeper: sidebar_follow.SidebarKeeper, db: DB) -> None:
    """The sidebar where the person is, at its size. A failure waits for the next look."""
    try:
        keeper.look(db)
    except Exception as e:  # noqa: BLE001 - never let a move take the sidebar down
        import logging

        logging.getLogger(__name__).warning("the sidebar couldn't keep its place: %s", e)


class _Clipped:
    """A curses window that drops what falls outside an ``h`` x ``w`` pane:
    curses refuses a write that starts off-screen, or that would fill the
    bottom-right cell (the cursor can't move past it)."""

    def __init__(self, stdscr, h: int, w: int):
        self.stdscr, self.h, self.w = stdscr, h, w

    def addnstr(self, y: int, x: int, text: str, n: int, attr: int = 0) -> None:
        if not (0 <= y < self.h and 0 <= x < self.w):
            return
        n = min(n, self.w - x - (1 if y == self.h - 1 else 0))
        if n > 0 and text:
            self.stdscr.addnstr(y, x, text, n, attr)

    def __getattr__(self, name):
        return getattr(self.stdscr, name)


def _paint(stdscr, h: int, w: int, styles: dict[str, int], braid: int, page: list, offset: int,
           selected: int | None, top: int, content_top: int, visible: int,
           show_above: bool, show_below: bool, bottom: list) -> None:
    """One frame of the dashboard, laid out by _loop for an ``h`` x ``w`` pane."""
    stdscr = _Clipped(stdscr, h, w)
    stdscr.erase()
    _draw_logo(stdscr, w, styles, braid) if h >= 18 else _draw_compact_logo(stdscr, w, styles)
    for y, (i, ln) in enumerate(enumerate(page, start=offset), start=content_top):
        attr = styles.get(ln.style, curses.A_NORMAL)
        if i == selected:
            # A green bar and a subtle highlight, not inverted colours.
            stdscr.addnstr(y, 0, "▌", 1, styles["bar"])
            stdscr.addnstr(y, 1, ln.text.ljust(w - 2), w - 2,
                           styles["select"] | (attr & curses.A_BOLD))
            continue
        stdscr.addnstr(y, 1, ln.text, w - 2, attr)
    if show_above:
        text = "↑ more"
        stdscr.addnstr(top, max(0, w - 1 - len(text)), text, w - 1, styles["dim"])
    if show_below:
        text = "↓ more"
        stdscr.addnstr(content_top + visible, max(0, w - 1 - len(text)), text, w - 1, styles["dim"])
    for y, ln in enumerate(bottom, start=h - len(bottom)):
        stdscr.addnstr(y, 1, ln.text, w - 2, styles.get(ln.style, curses.A_NORMAL))
    stdscr.refresh()


def run(repo_root: str | None, sidebar: bool = False) -> bool:
    """The dashboard, until it is quit. False, at once, for a sidebar whose
    session root already has one running (sidebar_follow.running_sidebar):
    it didn't start, so it wasn't quit either."""
    if curses is None:
        raise SystemExit("The live dashboard needs Python's curses module, which this Python doesn't have; "
                         "`brindle watch --once` prints it once.")
    pane = tmux.DIALECT.own_pane()
    own_root = None
    if sidebar:
        # The root the launcher started this pane for; a pane started before
        # it said so asks its tag, and a tmux that can't answer ends this start
        # (the pane's hook starts it again) rather than letting it run unguarded.
        own_root = os.environ.get(sidebar_follow.SIDEBAR_ROOT_ENV) or agents.sidebar_root(pane)
    if not own_root:
        _run(repo_root, sidebar)
        return True
    with sidebar_follow.running_sidebar(own_root, pane) as running:
        if running is None:
            restart = _run(repo_root, sidebar, reexec=False)
    if running is not None:
        _log_note(f"sidebar for {own_root} already runs in {running or 'another pane'}; "
                  f"{pane} closes instead of starting a second")
        sidebar_follow.defer_to_running(DB(), own_root, pane, running)
        return False
    if restart:
        upgrade.reexec()     # after the lock is let go: the upgraded sidebar takes it again
    return True


def _log_note(what: str) -> None:
    from brindle.config import brindle_home

    try:
        brindle_home().mkdir(parents=True, exist_ok=True)
        with open(brindle_home() / "sidebar.log", "a", encoding="utf-8") as f:
            f.write(redact.mask(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {what}\n"))
    except OSError:
        pass


def _run(repo_root: str | None, sidebar: bool, reexec: bool = True) -> bool:
    """The dashboard itself. With ``reexec`` False, True instead of re-running
    from an upgraded install, for the caller to do once it has let go of what it holds."""
    # Esc clears the filter; don't make it wait curses' default second to
    # tell a lone Esc from the start of an arrow key's escape sequence.
    os.environ.setdefault("ESCDELAY", "25")
    if sidebar:
        redact.guard_std(("stderr",))   # tmux keeps the sidebar's stderr in sidebar.log
    _log_to_file()
    # tmux hangs up the sidebar as it closes the pane: exit cleanly, stopping
    # whatever a thread may be waiting on (in a session of its own).
    from brindle import providers, spawn

    spawn.exit_on_hangup()
    # shortcut: the text logo everywhere; the braid image (sidebar_logo.probe())
    # broke the sidebar in iTerm2 after a session switch. Bring it back once fixed.
    logo = None
    try:
        # One dashboard per session: none of its threads (costs, org status) starts a provider's CLI.
        with providers.no_sign_in_probes(whole_process=True):
            result = curses.wrapper(_loop, repo_root, sidebar, logo)
    except Exception:
        # Down despite _loop's guard (curses setup, say): leave the traceback
        # where it can be read once the pane has gone.
        if sidebar:
            _log_error("sidebar crashed")
        raise
    if result == RESTART:
        # Run again from the upgraded install, in this same pane (curses.wrapper
        # has put the terminal back); returning would count as quitting the sidebar.
        if not reexec:
            return True
        upgrade.reexec()
    return False


def _log_error(what: str) -> None:
    """Append ``what`` and the exception being handled, with its traceback, to
    ``sidebar.log``: the curses screen has nowhere to show it."""
    from brindle.config import brindle_home

    try:
        brindle_home().mkdir(parents=True, exist_ok=True)
        with open(brindle_home() / "sidebar.log", "a", encoding="utf-8") as f:
            f.write(redact.mask(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {what}\n{traceback.format_exc()}\n"))
    except OSError:
        pass


def _log_to_file() -> None:
    """Send warnings and errors to ``watch.log``: without a handler, logging
    falls back to stderr, which prints tracebacks over the curses screen."""
    import logging

    from brindle.config import brindle_home

    try:
        brindle_home().mkdir(parents=True, exist_ok=True)
        handler: logging.Handler = logging.FileHandler(brindle_home() / "watch.log", encoding="utf-8")
        handler.setFormatter(redact.MaskingFormatter("%(asctime)s %(name)s %(levelname)s %(message)s"))
    except OSError:
        handler = logging.NullHandler()
    root = logging.getLogger()
    root.addHandler(handler)
    if root.level == logging.NOTSET or root.level > logging.WARNING:
        root.setLevel(logging.WARNING)
