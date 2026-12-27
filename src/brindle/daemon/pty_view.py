"""``WS /v1/pty_view``: a tmux pane shown through a real tmux client on a pty
in the engine's host, for the Windows app, whose shell can't open a pty on
WSL's tmux (app/docs/terminal-architecture.md, step 4).

The engine's side of app/src-tauri/src/pty_view.rs, and it does as that
does: each open view gets a tmux session of its own
(``brindle-view-<the daemon's pid>-<n>``) holding only the pane's window
(``link-window``), with no status line, no prefix, the mouse on, the key
table ``brindle-view`` (tmux's stock pane mouse bindings for the server's
version, and the app's copy keys) in place of the server's root table and,
once its client is attached, ``destroy-unattached``. Nothing global on the
server changes. The view session goes when the socket closes or drops.

On native Windows (psmux) there is no pty and no view session: a view is a
control-mode client over pipes (:class:`ControlView`).

Only brindle's own tmux servers are served (:func:`admit`): the one the
daemon uses (its action terminals') and those its agents' windows are on.

Frames, after the token the guard takes:

- up, first: ``{"server": <-L name, socket path or null>, "target": <window>, "cols": c, "rows": r}``;
- down: the client's bytes as binary frames, a redraw at a time (:func:`forward`);
  ``{"crop": {"cols", "left", "width"}}`` before the first bytes and on each change;
  ``{"exit": code}`` last; ``{"error": message}`` when the view can't open;
  ``{"input_lost": {"bytes", "reason"}}`` for input the client didn't take;
  on psmux, ``{"history": {"lines", "scrollback"}}`` at the start and before each seed
  (ControlView: the bytes after it replace xterm.js's scrollback and screen);
- up, after: ``{"type": "input", "data"}``, ``{"type": "resize", "cols", "rows"}``,
  ``{"type": "focus"}`` and ``{"type": "look"}`` (the crop looked at now), as
  app/src-tauri/examples/pty_ws.rs takes them."""

from __future__ import annotations

import asyncio
import bisect
import contextlib
import dataclasses
import itertools
import json
import logging
import os
import queue
import re
import signal
import socket
import struct
import subprocess
import sys
import threading
import time
from pathlib import Path

from starlette.websockets import WebSocket, WebSocketDisconnect

from brindle import pidctl, spawn, sweep_timing, tmux
from brindle.daemon import peer
from brindle.sidebar_follow import SIDEBAR_COLUMNS

try:
    import fcntl
    import pty
    import termios
except ImportError:     # Windows: PtyView.open opens a ControlView, on psmux
    fcntl = pty = termios = None  # type: ignore[assignment]

log = logging.getLogger(__name__)

# What tmux is told xterm.js can do (`terminal-features`); hyperlinks (3.4) last,
# as a 3.2 server reads the list up to the first name it doesn't know.
FEATURES = ("RGB,256,mouse,title,bpaste,focus,sync,usstyle,strikethrough,overline,cstyle,"
            "clipboard,hyperlinks")
MIN_TMUX = (3, 2)               # `-T` (client features) is 3.2's
VIEW_PREFIX = tmux.VIEW_PREFIX
KEY_TABLE = "brindle-view"
# tmux's stock root-table bindings for the pane's own mouse, by the oldest
# server each is for (pty_view.rs's MOUSE_BINDINGS: a later one replaces its key's).
MOUSE_BINDINGS = (
    ((3, 2), r'MouseDown1Pane select-pane -t = \; send-keys -M'),
    ((3, 2), r'MouseDown2Pane select-pane -t = \; if-shell -F "#{||:#{pane_in_mode},#{mouse_any_flag}}" "send -M" "paste -p"'),
    ((3, 2), r'MouseDrag1Pane if-shell -F "#{||:#{pane_in_mode},#{mouse_any_flag}}" "send -M" "copy-mode -M"'),
    ((3, 2), r'WheelUpPane if-shell -F "#{||:#{pane_in_mode},#{mouse_any_flag}}" "send -M" "copy-mode -e"'),
    ((3, 2), r'DoubleClick1Pane select-pane -t = \; if-shell -F "#{||:#{pane_in_mode},#{mouse_any_flag}}" "send -M" "copy-mode -H ; send -X select-word ; run -d0.3 ; send -X copy-pipe-and-cancel"'),
    ((3, 2), r'TripleClick1Pane select-pane -t = \; if-shell -F "#{||:#{pane_in_mode},#{mouse_any_flag}}" "send -M" "copy-mode -H ; send -X select-line ; run -d0.3 ; send -X copy-pipe-and-cancel"'),
    ((3, 7), r'WheelUpPane if-shell -F "#{||:#{alternate_on},#{pane_in_mode},#{mouse_any_flag}}" { send-keys -M } { copy-mode -e }'),
    ((3, 7), r'MouseDown1ScrollbarUp if-shell -F -t = "#{pane_in_mode}" { send-keys -X page-up } { copy-mode -u }'),
    ((3, 7), r'MouseDown1ScrollbarDown if-shell -F -t = "#{pane_in_mode}" { send-keys -X page-down } { copy-mode -d }'),
    ((3, 7), r'MouseDrag1ScrollbarSlider if-shell -F -t = "#{pane_in_mode}" { send-keys -X scroll-to-mouse } { copy-mode -S }'),
)
# ⌘C and Ctrl+C with nothing selected in xterm.js (PtyTerminal's COPY_KEY and COPY_OR_INTERRUPT).
COPY_BINDING = r'C-M-S-F12 if-shell -F "#{selection_present}" "send-keys -X copy-selection-no-clear"'
COPY_OR_INTERRUPT_BINDING = (r'C-M-S-F11 if-shell -F "#{selection_present}" '
                             r'"send-keys -X copy-selection-and-cancel" "send-keys C-c"')
# A paste is written behind this key: a pane scrolled back (copy mode) leaves it, where
# tmux would swallow the whole bracketed paste (pty_view.rs's LEAVE_COPY_MODE_BINDING).
LEAVE_COPY_MODE_BINDING = r'C-M-S-F10 if-shell -F "#{pane_in_mode}" "send-keys -X cancel"'
LEAVE_COPY_MODE_KEY = b"\x1b[21;8~"
COPY_KEY, COPY_OR_INTERRUPT_KEY = b"\x1b[24;8~", b"\x1b[23;8~"
PASTE_START = b"\x1b[200~"
MAX_SIZE = 1000                 # the largest pty a view asks for

# What crop_of reads, a line a pane, and what crop_now reads of the view's client.
LAYOUT_FORMAT = ("#{@brindle_sidebar}\t#{pane_left}\t#{pane_right}\t#{pane_top}\t#{pane_bottom}"
                 "\t#{window_width}\t#{window_height}\t#{window_zoomed_flag}\t#{pane_active}\t#{cursor_x}")
CLIENT_FORMAT = "#{client_pid}\t#{client_width}\t#{window_offset_x}"

# A synchronized update's start and end (DEC 2026): tmux brackets each redraw so.
SYNC_START = b"\x1b[?2026h"
SYNC_END = b"\x1b[?2026l"
QUIET = 0.001                   # outside one, what follows a read this soon goes with it,
GATHER_MAX = 0.008              # up to this long from the first byte;
SYNC_MAX = 0.05                 # inside one, up to this long
GATHER_BYTES = 1 << 18          # the most bytes sent as one
CROP_SECONDS = 1.0              # the crop is looked at after each redraw, and this often besides
LOOK_GAP = 0.05                 # and no sooner than this after the last look
RELEASE_GAP = 0.015             # a mouse release waits this long behind the input before it
CLOSE_SECONDS = 5.0             # the client's time to exit once its session has gone
LOCAL_PEERCRED, XUCRED_SIZE = 1, 76     # macOS <sys/un.h>, <sys/ucred.h>: the peer's struct xucred

_views = itertools.count(1)
_control_views: set[ControlView] = set()    # those open in this process, which opens all of them on psmux


class ViewError(Exception):
    """Why a view can't open, or a command on it failed, in words the app shows."""


class InputLost(Exception):
    """Input written that the client didn't take: how many bytes, and why (never what)."""

    def __init__(self, data_bytes: int, reason: str) -> None:
        super().__init__(reason)
        self.bytes, self.reason = data_bytes, reason


def parse_version(version: str) -> tuple[int, int] | None:
    """A tmux version's major and minor: ``tmux 3.7c``, ``3.2a``, ``next-3.4``,
    ``openbsd-7.5`` (OpenBSD's own, which is new); ``master`` is the newest."""
    v = version.strip().removeprefix("tmux").strip()
    if v == "master" or v.startswith("openbsd-"):
        return (sys.maxsize, 0)
    major, _, rest = v.removeprefix("next-").partition(".")
    if not major.isdigit():
        return None
    return int(major), int("".join(itertools.takewhile(str.isdigit, rest)) or 0)


def check_version(version: str, what: str) -> None:
    """Refuses a tmux older than 3.2. ``what`` says which tmux it is."""
    major, minor = MIN_TMUX
    v = parse_version(version)
    if v is None:
        raise ViewError(f"{what} says its version is {version.strip()!r}, which brindle can't read: "
                        f"it needs tmux {major}.{minor} or newer.")
    if v < MIN_TMUX:
        raise ViewError(f"{what} is {version.strip()}, and brindle needs tmux {major}.{minor} or newer "
                        "to show a session. Update tmux, then reopen the session.")


def server_args(server: str | None) -> list[str]:
    """The arguments that name ``server``: ``-S`` for a socket path, ``-L``
    for a name, none for the default server (no server, or ``default``)."""
    s = (server or "").strip()
    if not s:
        return []
    if "/" in s:
        return ["-S", s]
    if not all(c.isascii() and (c.isalnum() or c in "-_.") for c in s):
        raise ViewError(f"not a tmux server name: {s}")
    return [] if s.lower() == "default" else ["-L", s]


def valid_target(target: str) -> bool:
    """A tmux target (``session:window``, ``%pane``, ``@window``): never a command, never a flag."""
    return bool(target) and not target.startswith("-") \
        and all(c.isascii() and (c.isalnum() or c in "-_.:@%$=+") for c in target)


def view_bindings(version: tuple[int, int]) -> str:
    """The view's key table for a server of ``version``, as ``source-file`` reads it."""
    lines = [b for since, b in MOUSE_BINDINGS if version >= since] + [COPY_BINDING, COPY_OR_INTERRUPT_BINDING,
                                                                      LEAVE_COPY_MODE_BINDING]
    return "".join(f"bind-key -T {KEY_TABLE} {b}\n" for b in lines)


def prepare_args(view: str, target: str, cols: int, rows: int) -> list[str]:
    """One tmux command list that makes the view session ``view`` of ``cols``
    x ``rows`` showing only ``target``'s window, with the app's options, and
    reads the view's key table (view_bindings) from stdin."""
    placeholder = "brindle-view-placeholder"
    session = f"={view}:"       # set-option's -t is a pane's: the session's current window
    cmds = [
        # A session's first window is a command's; `cat` waits on a pty and does nothing.
        ["new-session", "-d", "-s", view, "-n", placeholder, "-x", str(cols), "-y", str(rows), "cat"],
        ["link-window", "-s", target, "-t", session],
        ["kill-window", "-t", f"={view}:{placeholder}"],
        ["set-option", "-t", session, "status", "off"],
        ["set-option", "-t", session, "prefix", "None"],
        ["set-option", "-t", session, "prefix2", "None"],
        ["set-option", "-t", session, "mouse", "on"],
        ["set-option", "-t", session, "key-table", KEY_TABLE],
        ["source-file", "-"],
    ]
    return [*itertools.chain.from_iterable([*c, ";"] for c in cmds)][:-1]


def attach_args(view: str) -> list[str]:
    """The client's command line. ``destroy-unattached`` only once it is
    attached: set on a session with no client, it takes the session at once."""
    session = f"={view}:"
    return ["-u", "-T", FEATURES, "attach-session", "-t", session,
            ";", "set-option", "-t", session, "destroy-unattached", "on"]


def view_owner(session: str) -> int | None:
    """The pid in a view session's name, if it is one."""
    pid, _, n = session.removeprefix(VIEW_PREFIX).partition("-")
    if not session.startswith(VIEW_PREFIX) or not pid.isdigit() or not n.isdigit():
        return None
    return int(pid)


def _clamp(n: int) -> int:
    return max(1, min(int(n), MAX_SIZE))


def _socket(args: list[str]) -> Path:
    """The socket the server ``args`` (server_args) names."""
    if args[:1] == ["-S"]:
        return Path(args[1]).resolve()
    return (tmux.socket_dir() / (args[1] if args else "default")).resolve()


def own_servers() -> set[str | None]:
    """The tmux servers brindle's panes are on: the daemon's own (its action
    terminals') and each agent's window's. None is the default server."""
    from brindle import agents
    from brindle.db import DB

    db = DB()
    try:
        return {tmux.current_server(), *(agents.server_of(a) for a in db.list_agents() if a.tmux_window)}
    finally:
        db.conn.close()


def admit(server: str | None) -> list[str]:
    """``server``'s arguments (server_args) if it is one of brindle's own
    servers (by its socket, however it is named), else ViewError: no other
    of this user's tmux servers is shown, the default one included."""
    args = server_args(server)
    # psmux has no sockets: its servers are told apart by name (-L), and -S isn't served.
    which = tuple if isinstance(tmux.DIALECT, tmux.Psmux) else _socket
    sockets = set()
    for own in own_servers():
        try:
            sockets.add(which(server_args(own)))
        except ViewError:
            continue
    if which(args) not in sockets:
        raise ViewError(f"only brindle's own tmux servers are shown, not {server or 'the default one'}")
    return args


def _tmux(server: list[str], *args: str, input: str | None = None,
          binary: str | None = None) -> subprocess.CompletedProcess:
    """A tmux command on ``server``, run by ``binary`` (the engine's tmux by
    default; a view's own, client_for). ``-u``: UTF-8 whatever the locale.
    One that only asks runs as a brindle.spawn read (stopped at its time
    limit), anything else as an action, as brindle.tmux runs them."""
    argv = [binary or tmux._bin(), "-u", *server, *args]
    env = {k: v for k, v in os.environ.items() if k != "TMUX"}
    try:
        if args == ("-V",) or tmux._is_read(args):
            return spawn.read(argv, env=env, input=input, timeout=tmux.timeout())
        return spawn.action(argv, env=env, input="" if input is None else input, timeout=tmux.timeout())
    except (OSError, subprocess.TimeoutExpired, spawn.Busy) as e:
        raise ViewError(f"couldn't run tmux: {e}") from None


def client_version(binary: str) -> str:
    """What the tmux ``binary`` says its version is (``tmux 3.8``)."""
    return _tmux([], "-V", binary=binary).stdout.strip()


def _peer_of(socket_path: Path) -> tuple[int, int] | None:
    """Who listens on the Unix socket at ``socket_path``, as the kernel says
    (not as the server answers): its uid and pid."""
    try:
        with socket.socket(socket.AF_UNIX) as sock:
            sock.connect(str(socket_path))
            pid = peer.peer_pid(sock)
            if sys.platform == "darwin":
                # struct xucred: cr_version, then cr_uid.
                uid = struct.unpack_from("I", sock.getsockopt(peer.SOL_LOCAL, LOCAL_PEERCRED, XUCRED_SIZE), 4)[0]
            else:
                cred = sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
                uid = struct.unpack("3i", cred)[1]
    except (OSError, AttributeError, struct.error):
        return None
    return None if pid is None else (uid, pid)


def _exe_of(pid: int) -> Path | None:
    """The executable process ``pid`` runs."""
    if sys.platform == "darwin":
        import ctypes

        buf = ctypes.create_string_buffer(4096)
        try:
            n = ctypes.CDLL("/usr/lib/libproc.dylib").proc_pidpath(pid, buf, len(buf))
        except OSError:
            return None
        return Path(os.fsdecode(buf.raw[:n])) if n > 0 else None
    try:
        return Path(os.readlink(f"/proc/{pid}/exe"))
    except OSError:
        return None


def _trusted_exe(exe: Path) -> bool:  # posix-only: only client_for calls it
    """Whether ``exe`` is safe to run as this user: it and its folder owned
    by root or this user, and writable by no one else."""
    def safe(p: Path) -> bool:
        try:
            st = p.stat()
        except OSError:
            return False
        return st.st_uid in (0, os.getuid()) and not st.st_mode & 0o022

    try:
        exe = exe.resolve(strict=True)
    except OSError:
        return False
    return safe(exe) and safe(exe.parent)


def client_for(binary: str, ours: str, socket_path: Path, theirs: str) -> str:  # posix-only: PtyView.open calls it past its no-pty refusal
    """The tmux the view's client runs. A client attaches only to a server
    of its own version, so ``binary`` (``ours``: its -V) when the server runs
    the same (``theirs``), else the executable of the process listening on
    its socket: only one of this user's, that no one else can write to, and
    that says it is that version. Nothing the server answers picks it
    (pty_view.rs's client_for)."""
    if ours == theirs:
        return binary
    found = _peer_of(socket_path)
    exe = _exe_of(found[1]) if found is not None and found[0] == os.getuid() else None
    try:
        if exe is not None and _trusted_exe(exe) and client_version(str(exe)) == theirs:
            return str(exe)
    except ViewError:
        pass
    raise ViewError(f"The agents' tmux server is {theirs} and the engine's is {ours}: a tmux client "
                    "only attaches to a server of its own version, and the server's own tmux couldn't be found.")


def _clear_stale(server: list[str], binary: str) -> None:
    """View sessions a daemon that is gone left on the server (it died before
    its client attached): killed. Another running process's stay."""
    out = _tmux(server, "list-sessions", "-F", "#{session_name}", binary=binary)
    for session in out.stdout.splitlines():
        pid = view_owner(session)
        if pid is not None and pid != os.getpid() and not pidctl.exists(pid):
            _tmux(server, "kill-session", "-t", f"={session}", binary=binary)


@dataclasses.dataclass(frozen=True)
class Crop:
    """Columns of the view's window the app doesn't show: brindle's CLI
    sidebar and its border (pty_view.rs's Crop). The client is ``cols``
    wider than the view, which shows its columns from ``left`` on;
    ``width``: the agent's columns there, when fewer than the view's."""
    cols: int = 0
    left: int = 0
    width: int | None = None

    def json(self) -> dict:
        return dataclasses.asdict(self)


def crop_of(panes: str, visible: int, client: tuple[int, int] | None) -> Crop:
    """The crop for a window's panes as LAYOUT_FORMAT lists them, for a view
    ``visible`` columns wide, on a client ``client`` (its width, and how far
    tmux has panned the window in it) when it is there to say: a sidebar pane
    the window's full height at its left or right edge, beside another pane,
    is cropped with its border. None while a pane is zoomed, for a sidebar
    along the bottom, or one alone."""
    rows = [line.split("\t") for line in panes.splitlines()]
    rows = [r for r in rows if len(r) == 10]
    for sidebar, *nums, zoomed, _active, _cursor in rows:
        if not sidebar or zoomed == "1" or not all(n.isdigit() for n in nums):
            continue
        left, right, top, bottom, width, height = map(int, nums)
        if top != 0 or bottom + 1 != height:
            continue
        # The client's columns the sidebar and its border take, and the agent's columns (end exclusive).
        if left == 0 and right + 1 < width:
            cols, agent = right + 2, (right + 2, width)
        elif left > 0 and right + 1 == width:
            cols, agent = width - left + 1, (0, left - 1)
        else:
            continue
        client_width, panned = client or (_clamp(visible + cols), 0)
        start = min(max(agent[0] - panned, 0), client_width)
        end = min(max(agent[1] - panned, 0), client_width)
        shown, at_left = end - start, start
        if shown > visible:
            # Panned: more of the agent's columns are on the client than the view
            # shows. Its cursor kept in view, as tmux keeps it on the client.
            cursor = next((int(r[1]) + int(r[9]) for r in rows
                           if r[8] == "1" and not r[0] and r[1].isdigit() and r[9].isdigit()), None)
            if cursor is not None and cursor - panned >= start + visible:
                at_left = min(cursor - panned + 1 - visible, end - visible)
        return Crop(cols, at_left, shown if shown < visible else None)
    return Crop()


def sidebar_beside(rows: list[str]) -> tuple[str, int] | None:
    """The target of the sidebar crop_of would crop from the window ControlView.LAYOUT lists as
    ``rows``, and its columns with its border."""
    panes = [row.partition(" ") for row in rows]
    cols = crop_of("\n".join(rest.replace(" ", "\t") for _, _, rest in panes), 1, None).cols
    return next(((target, cols) for target, _, rest in panes if cols and not rest.startswith(" ")), None)


def crop_now(server: list[str], view: str, visible: int, client: int | None, binary: str) -> Crop | None:
    """The crop of the view session's window as it is now, if tmux can say.
    ``client``: the pid of the view's client, once it is attached."""
    try:
        out = _tmux(server, "list-panes", "-t", f"={view}:", "-F", LAYOUT_FORMAT, binary=binary)
        if out.returncode:
            return None
        on = None
        if client is not None:
            listed = _tmux(server, "list-clients", "-t", f"={view}", "-F", CLIENT_FORMAT, binary=binary)
            for line in listed.stdout.splitlines():
                pid, width, panned = (line.split("\t") + ["", "", ""])[:3]
                if pid == str(client) and width.isdigit():
                    on = (int(width), int(panned) if panned.isdigit() else 0)
    except ViewError:
        return None
    return crop_of(out.stdout, visible, on)


def sync_open_after(open_: bool, before: bytes, data: bytes) -> bool:
    """Whether a synchronized update is open after ``data``, given whether one
    was before it; ``before``: the bytes just ahead (a marker split between them)."""
    keep = min(len(before), len(SYNC_START) - 1)
    seen = before[len(before) - keep:] + data
    start, end = seen.rfind(SYNC_START), seen.rfind(SYNC_END)
    return open_ if start == end == -1 else start > end


def sgr_releases(data: bytes) -> list[int]:
    """Where in ``data`` each SGR mouse release (``ESC [ < b ; x ; y m``) starts."""
    at, i = [], 0
    while i + 3 <= len(data):
        if not data.startswith(b"\x1b[<", i):
            i += 1
            continue
        end = i + 3
        while end < len(data) and (data[end:end + 1].isdigit() or data[end] == ord(";")):
            end += 1
        if end == len(data):
            break
        if data[end] == ord("m") and end > i + 3:
            at.append(i)
        i = end
    return at


async def _pause(seconds: float) -> None:
    """Let ``seconds`` go by: a rate limit or a gap, never a poll."""
    loop = asyncio.get_running_loop()
    done = loop.create_future()
    handle = loop.call_later(seconds, done.set_result, None)
    try:
        await done
    finally:
        handle.cancel()


async def forward(reads: asyncio.Queue, on_data, now, on_frame=None) -> int:
    """The client's reads (bytes, then its exit code) to ``on_data`` a redraw
    at a time; returns the exit code. All of a synchronized update goes as
    one (nothing of it is painted before its end anyway), and outside one,
    what comes within QUIET of the last read (pty_view.rs's forward). A JSON
    frame among them (a dict: history_frame) goes to ``on_frame`` in its place,
    after the bytes before it."""
    open_, tail = False, b""
    taken = None                # a frame read while gathering, for the next turn

    def read(data: bytes) -> None:
        nonlocal open_, tail
        open_ = sync_open_after(open_, tail, data)
        tail = (tail + data)[-(len(SYNC_START) - 1):]

    while True:
        first, taken = (await reads.get() if taken is None else taken), None
        if isinstance(first, int):
            return first
        if isinstance(first, dict):
            await on_frame(first)
            continue
        data, code = bytearray(first), None
        read(first)
        began = now()
        while len(data) < GATHER_BYTES:
            until = began + (SYNC_MAX if open_ else GATHER_MAX)
            left = max(0.0, until - now())
            try:
                more = await asyncio.wait_for(reads.get(), left if open_ else min(QUIET, left))
            except TimeoutError:
                break
            if isinstance(more, int):
                code = more
                break
            if isinstance(more, dict):
                taken = more
                break
            read(more)
            data += more
            if now() >= until:
                break
        await on_data(bytes(data))
        if code is not None:
            return code


class PtyView:  # posix-only: open() gives Windows a ControlView or refuses (no pty) before one is made
    """One open view: a tmux client on a pty of its own. Its methods block
    (tmux runs as a process): the route calls them on threads."""

    def __init__(self, binary: str, server: list[str], view: str, proc: subprocess.Popen, master: int,
                 tty: str, size: tuple[int, int], crop: Crop) -> None:
        self.binary, self.server, self.view, self.proc, self.tty = binary, server, view, proc, tty
        self.size, self.crop = size, crop
        self._master = master
        self._lock = threading.Lock()       # the master fd, its size, and closing
        self._closed = False
        self._reader: threading.Thread | None = None
        self.last_input = 0.0

    @classmethod
    def open(cls, server: str | None, target: str, cols: int, rows: int) -> PtyView | ControlView:
        """Make the view session for ``target`` on ``server`` (one of brindle's
        own) and attach a client to it, ``cols`` x ``rows`` and the crop's columns.
        On psmux, a ControlView instead."""
        if isinstance(tmux.DIALECT, tmux.Psmux):
            return ControlView.open(tmux.DIALECT, server, target, cols, rows)
        if pty is None:
            raise ViewError("Terminal views are not supported on Windows yet.")
        args = admit(server)
        if not valid_target(target):
            raise ViewError(f"not a tmux target: {target}")
        engine = tmux._bin()
        ours = client_version(engine)
        check_version(ours, "The engine's tmux")
        running = _tmux(args, "display-message", "-p", "#{version}", binary=engine)
        if running.returncode:
            raise ViewError(f"the agent's tmux server isn't there: {running.stderr.strip()}")
        theirs = f"tmux {running.stdout.strip()}"
        check_version(theirs, "The agents' tmux server")
        # Every tmux command of the view from here on is the client's tmux's.
        binary = client_for(engine, ours, _socket(args), theirs)
        _clear_stale(args, binary)
        cols, rows = _clamp(cols), _clamp(rows)
        view = f"{VIEW_PREFIX}{os.getpid()}-{next(_views)}"
        try:
            return cls._attach(binary, args, parse_version(theirs), view, target, cols, rows)
        except BaseException:
            # Whatever failed, after the session may have been made: it goes (it
            # has no destroy-unattached yet), and the first error is the one raised.
            try:
                _tmux(args, "kill-session", "-t", f"={view}", binary=binary)
            except ViewError:
                log.debug("brindle: couldn't kill %s", view, exc_info=True)
            raise

    @classmethod
    def _attach(cls, binary: str, args: list[str], version: tuple[int, int], view: str, target: str,
                cols: int, rows: int) -> PtyView:
        """The view session made and a client attached to it (open's second half)."""
        made = _tmux(args, *prepare_args(view, target, cols, rows), input=view_bindings(version), binary=binary)
        if made.returncode:
            raise ViewError(f"tmux couldn't make the view: {made.stderr.strip()}")
        crop = crop_now(args, view, cols, None, binary) or Crop()
        try:
            master, slave = pty.openpty()
        except OSError as e:
            raise ViewError(f"couldn't attach: {e}") from None
        proc = None
        try:
            _set_size(slave, (cols, rows), crop)
            env = {k: v for k, v in os.environ.items() if k != "TMUX"} | {"TERM": "xterm-256color"}
            # No controlling terminal: resize() tells the client its size changed itself.
            # The view owns it from here: close() ends it with its session.
            proc = spawn.start([binary, *args, *attach_args(view)], stdin=slave, stdout=slave,
                               stderr=slave, env=env, start_new_session=True)
            tty = os.ttyname(slave)
        except (OSError, spawn.Busy) as e:
            os.close(master)
            if proc is not None:
                proc.kill()
                proc.wait()
            raise ViewError(f"couldn't attach: {e}") from None
        finally:
            os.close(slave)     # the client's alone: its exit ends the master's reads
        return cls(binary, args, view, proc, master, tty, (cols, rows), crop)

    def start_reading(self, post) -> None:
        """The client's bytes to ``post`` as the pty gives them, then its exit code."""
        def run() -> None:
            while True:
                try:
                    data = os.read(self._master, 1 << 16)
                except InterruptedError:
                    continue
                except OSError:     # EIO on Linux once the client's side has closed
                    break
                if not data:
                    break
                post(data)
            post(self.proc.wait())

        self._reader = threading.Thread(target=run, name=f"{self.view}-reader", daemon=True)
        self._reader.start()

    def write(self, data: bytes) -> None:
        """What the person typed, to the client, all of it; else InputLost, with what wasn't."""
        with self._lock:
            while data:
                if self._closed:
                    raise InputLost(len(data), "the view has closed")
                try:
                    data = data[os.write(self._master, data):]
                except OSError as e:
                    raise InputLost(len(data), str(e)) from e

    def resize(self, cols: int, rows: int) -> None:
        """The view is ``cols`` x ``rows``: its client's pty is that and the crop's columns."""
        with self._lock:
            self.size = (_clamp(cols), _clamp(rows))
            self._fit()

    def look(self) -> Crop | None:
        """The window's crop looked at again: the new one when it has changed, else None."""
        crop = crop_now(self.server, self.view, self.size[0], self.proc.pid, self.binary)
        if crop is None or crop == self.crop:
            return None
        self.crop = crop
        return crop

    def fit(self) -> None:
        """The client's pty sized to the view and the crop as it is now."""
        with self._lock:
            self._fit()

    def _fit(self) -> None:
        if self._closed:
            return
        _set_size(self._master, self.size, self.crop)
        if self.proc.poll() is None:
            os.kill(self.proc.pid, signal.SIGWINCH)

    def take(self) -> None:
        """The person is at the view: the window takes its size, as it would
        had they typed in it. Switching the view's own client to the session
        it is already on makes it the window's latest client, and sends the
        pane nothing (pty_view.rs's take_window)."""
        out = _tmux(self.server, "switch-client", "-E", "-c", self.tty, "-t", f"={self.view}", binary=self.binary)
        if out.returncode:
            raise ViewError(f"tmux couldn't give the view the window: {out.stderr.strip()}")
        # tmux sizes the window before it marks the client latest (server_client_set_session),
        # and any message from another client (the person's terminal) makes that one latest
        # again: the switch alone can leave the window at its size. The client's resize
        # message, sent last, sizes the window to the view.
        self.fit()

    def close(self) -> None:
        """The view session goes, which detaches its client; the agent's window
        stays in the agent's session. Then the pty."""
        try:
            _tmux(self.server, "kill-session", "-t", f"={self.view}", binary=self.binary)
        except ViewError:
            log.debug("brindle: couldn't kill %s", self.view, exc_info=True)
        try:
            self.proc.wait(CLOSE_SECONDS)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait()
        if self._reader is not None:
            self._reader.join()
        with self._lock:
            if not self._closed:
                self._closed = True
                os.close(self._master)


# The private modes a view puts back with a screen it asked for (cursor keys, the cursor
# shown, mouse reports, focus, bracketed paste), and how they are set.
MODES = frozenset({b"1", b"25", b"1000", b"1002", b"1003", b"1004", b"1006", b"2004"})
MODE_SET = re.compile(rb"\x1b\[\?([\d;]+)([hl])")
# What a program asks its terminal. psmux has answered it, so xterm.js mustn't: its
# answer would be typed into the pane. DA, DSR, DECRQM, XTVERSION and the colours.
QUERY = re.compile(rb"\x1b\[(?:[>=]?[\d;]*c|\??[\d;]*n|\??[\d;]*\$p|>[\d;]*q)"
                   rb"|\x1b\](?:4;\d+|1[0-2]);\?(?:\x07|\x1b\\)")
# A sequence that may yet be one: cut off at the end of an output line.
CUT_OFF = re.compile(rb"\x1b(?:\[[0-?]*\$?|\][\d;?]{0,9}\x1b?)?\Z")
STATE_FORMAT = ("#{pane_id} #{pane_width} #{cursor_x} #{cursor_y} #{alternate_on} #{mouse_standard_flag} "
                "#{mouse_button_flag} #{mouse_all_flag} #{mouse_sgr_flag} #{pane_height} #{history_size}")
STATE_FIELDS = 11
STATE_MODES = (b"1049", b"1000", b"1002", b"1003", b"1006")     # what its fields from the fifth on say
STILL = 0.03                    # a screen asked for is the pane's when nothing came of it this long around it,
STILL_MAX = 1.0                 # which is waited for this long: a pane that never stops is shown as it was
# psmux reads a pane's output 64 KiB at a time, and in a flood drops what came between two full reads.
FULL_READ = 1 << 16
SETTLE = 0.3                    # a view's size goes to psmux once it has stood this long (a drag's steps don't)
REDRAW_WAIT = 5.0               # how long after a resize the program's redraw of it is looked for
REDRAW_SEEDS = 4                # in this many seeds at most
REPEAT_WORDS = 8                # the fewest words of a redraw that make the history they repeat an earlier copy
PLAIN = re.compile(rb"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[()][0-9A-Za-z]")
later = threading.Timer         # what waits SETTLE (tests stand in for it)


def plain(row: bytes) -> bytes:
    """A captured row's text: its colours and other sequences taken out, its end trimmed."""
    return PLAIN.sub(b"", row).rstrip()


def kept(history: list[bytes], capture: list[bytes], cut: int) -> tuple[list[bytes], bool]:
    """A pane's history rows as the view keeps them: ``history`` (each row as it was
    first captured) brought up to date with a new ``capture`` of them, and whether
    the two lined up. psmux never reflows: a narrower pane cuts each row at its width
    (capture-pane gives no more of it until the pane is wider again), so each row is
    the longer of the two. ``cut``: the narrowest width either was captured at. Unless
    every row lines up (one's text starts the other's, and a blank row only with a
    blank one, or with one whose text starts past ``cut``), the history was cleared or
    trimmed at its limit: the rows are the capture's."""
    if len(capture) < len(history):
        return list(capture), False
    rows = []
    for old, new in zip(history, capture):
        if old != new:
            old_text, new_text = plain(old), plain(new)
            lined_up = old_text.startswith(new_text) or new_text.startswith(old_text)
            if lined_up and bool(old_text) != bool(new_text):
                # Blank against text: only a row whose text starts past the cut is blank where it was cut.
                text = old_text or new_text
                lined_up = len(text) - len(text.lstrip(b" ")) >= cut
            if not lined_up:
                return list(capture), False
            # The longer: of two blank rows (a coloured fill and its cut), the longer bytes.
            new = old if (len(old_text), len(old)) > (len(new_text), len(new)) else new
        rows.append(new)
    return rows + capture[len(history):], True


def repeated(history: list[bytes], start: int, screen: list[bytes], reach: int) -> tuple[int, int] | None:
    """Where a program's redraw repeats history it had printed before (Claude Code
    redraws its whole frame on a resize, from the screen's top: the part of it already
    in the history is printed again, at the new width). The redraw starts at a row
    ``s`` from ``start`` (the history's length when the resize was sent) to ``reach``
    rows after it, and goes on onto the ``screen``. Its first rows may be lost (written
    over), so it may start in the middle of a line; and between it and the earlier copy
    of what it starts with may stand up to ``reach`` rows the terminal pushed up as it
    narrowed the program's screen: each of those says nothing either copy doesn't.
    ``(q, s)``: the rows ``q`` to ``s`` to leave out (the earlier copy, what stands
    between, and the redraw's rows that the row kept before them already says), or None
    when no run of at least REPEAT_WORDS words repeats."""
    # Only rows an earlier copy can reach: no more words than come after it, and those between.
    told = sum(len(plain(row).split()) for row in history[start:] + screen)
    base = max(0, start - reach)
    while base > 0 and told > 0:
        base -= 1
        told -= len(plain(history[base]).split())
    rows = history[base:] + screen
    start -= base
    words: list[bytes] = []
    first = []                      # each row's first word, in words; and the end
    for row in rows:
        first.append(len(words))
        words += plain(row).split()
    first.append(len(words))
    starts = range(start, min(len(history) - base, start + reach) + 1)
    # Where, before the resize, each word a redraw may start with was printed.
    seen: dict[bytes, list[int]] = {words[first[s]]: [] for s in starts if first[s] < len(words)}
    for p in range(first[start]):
        if words[p] in seen:
            seen[words[p]].append(p)

    def between(p: int, e: int, s: int) -> bool:
        """Whether each row from e to s is blank or a piece of the program's frame: of the earlier copy
        (from word p to row e), or of the redraw (from row s)."""
        copy = b" " + b" ".join(words[p:first[e]]) + b" "
        redraw = b" " + b" ".join(words[first[s]:]) + b" "
        pieces = (b" " + b" ".join(words[first[r]:first[r + 1]]) + b" " for r in range(e, s) if first[r] < first[r + 1])
        return all(piece in copy or piece in redraw for piece in pieces)

    best = None                     # (words, where the earlier copy starts, its end row, the redraw's row): the longest
    for s in starts:
        a = first[s]
        for e in range(min(s, start), max(0, s - reach) - 1, -1):
            end = first[e]
            for p in seen.get(words[a], []) if a < len(words) else ():
                n = end - p
                if (REPEAT_WORDS <= n <= len(words) - a and (best is None or n > best[0])
                        and words[p:end] == words[a:a + n] and between(p, e, s)):
                    best = (n, p, e, s)
                    break
    if best is None:
        return None
    n, p, e, s = best
    # A repeat wholly in the history is what goes, with what stands before it: the rows as first printed stay.
    repeat = s
    while repeat < len(history) - base and first[repeat + 1] <= first[s] + n:
        repeat += 1
    if first[s] + n <= first[len(history) - base] and repeat > e:
        return e + base, repeat + base
    q = bisect.bisect_right(first, p) - 1   # the row the earlier copy starts in
    if p != first[q]:
        # It starts inside row q: that row is kept, and the redraw's rows it already says wholly are left out.
        covered = first[s] + first[q + 1] - p
        q += 1
        while s < len(history) - base and first[s + 1] <= covered:
            s += 1
    return q + base, s + base


def history_frame(lines: int) -> dict:
    """The frame before a seed: the lines of history it brings, and how many xterm.js keeps."""
    return {"history": {"lines": lines, "scrollback": tmux.HISTORY_LINES}}


def split_capture(capture: list[bytes], history: int, height: int) -> tuple[list[bytes], list[bytes]]:
    """capture-pane's rows of a pane with ``history`` lines of history and a
    screen ``height`` rows tall, as its history and its screen (``height`` rows)."""
    if len(capture) >= history + height:
        return capture[:len(capture) - height], capture[len(capture) - height:]
    screen = capture[history:]
    return capture[:history], screen + [b""] * (height - len(screen))


def seed(history: list[bytes], screen: list[bytes], rows_shown: int, cursor: tuple[int, int],
         modes: dict[bytes, bytes]) -> bytes:
    """A pane's ``history`` and ``screen`` (capture-pane's rows) as one update
    that leaves xterm.js's normal buffer holding them: its scrollback the
    history, its ``rows_shown`` rows the screen's foot, the cursor at ``cursor``
    (the screen's column and row) and ``modes`` set. Whatever xterm.js had, its
    scrollback too, goes first. Each row's colours end with it."""
    # A pane shorter than the view (another, smaller client shares its window) is padded to the view's rows: its
    # output places the cursor from its own top row, which must be the view's.
    screen = screen + [b""] * (rows_shown - len(screen))
    rows = history + screen
    out = [SYNC_START, b"\x1b[?1049l\x1b[m\x1b[H\x1b[2J\x1b[3J", b"\x1b[m\r\n".join(rows), b"\x1b[m"]
    out += [b"\x1b[?%s%s" % mode for mode in modes.items() if mode[0] != b"1049"]
    # The screen's top row as xterm.js shows it: the rows fill it from its top, then scroll it.
    top = min(len(rows), rows_shown) - len(screen)
    out += [b"\x1b[%d;%dH" % (max(1, top + cursor[1] + 1), cursor[0] + 1), SYNC_END]
    return b"".join(out)


def view_on(pane: str) -> bool:
    """Whether the app shows ``pane`` now. psmux can only say that its session has a
    view (Psmux.app_view_on), so there it is the daemon, which holds the views, that knows."""
    if isinstance(tmux.DIALECT, tmux.Psmux):
        return any(view.pane == pane for view in _control_views.copy())
    return tmux.DIALECT.app_view_on(pane)


class ControlView:
    """One open view on psmux: a control-mode client (``psmux -C``) over pipes, with
    PtyView's methods. It has no session, prefix, key table or crop of its own:
    the pane's output comes as the program wrote it, what is typed goes to the pane
    byte for byte, and the client sizes the pane's window alone. While it is open the
    window is no larger than it (psmux takes the smallest of its control clients'),
    but for the columns of a sidebar beside the pane, which the view doesn't show.

    A view starts from the screen as capture-pane gives it. psmux sends a first
    control client what it kept of the pane's output before (up to 64 KB), only once
    the pane prints again, and its replies and output come on two threads: so what
    comes before the first screen, or first of all after it, isn't shown, and the
    screen is asked for until the pane is STILL around the answer.

    xterm.js keeps the scrollback (a shell sets no mouse mode, so the wheel scrolls
    it): the screen comes with the pane's history (capture-pane -S -) as a seed that
    replaces all xterm.js has, after a history_frame. On the alternate screen only
    the screen is drawn, and the seed comes when the program leaves it. The pane is
    seeded again, once STILL, when what xterm.js holds has drifted from psmux's
    history: the pane resized (xterm.js reflows its rows, and ConPTY repaints over
    them), a full read in a flood (FULL_READ), or the history grown by more lines
    than line feeds came.

    A resize goes to psmux once the view's size has stood SETTLE (a drag's every step
    would have ConPTY reflow and the program redraw at each), after a capture of the
    history as it was. Seeds come from the history as the view keeps it (kept: each row
    as first captured, which a narrower pane cuts). After a resize the program may redraw
    the part of its screen already in the history, at the new width (Claude Code does):
    for REDRAW_WAIT the pane is seeded again whenever it has printed and is still, until
    the redraw is found (repeated); the earlier copy of what it repeats isn't shown again."""

    # The window's panes: what crop_of reads, after each pane's own target. A space between: @brindle_sidebar has none.
    LAYOUT = f"#{{session_id}}:.#{{pane_id}}\t{LAYOUT_FORMAT}".replace("\t", " ")

    def __init__(self, dialect: tmux.Psmux, proc: subprocess.Popen, window: str, pane: str,
                 size: tuple[int, int], width: int, sidebar: tuple[str, int] | None = None) -> None:
        self.dialect, self.proc, self.window, self.pane, self.size = dialect, proc, window, pane, size
        self._sidebar = sidebar                     # brindle's sidebar beside the pane (sidebar_beside)
        self._looked = time.monotonic()             # when look last asked for the layout
        self.view = f"control-{proc.pid}"
        self.last_input = 0.0
        self._width = width                         # the pane's columns now
        self._laid: tuple[int, int] | None = None   # the pane's columns and its window's, by the last layout
        self.crop = self._crop()
        self._lock = threading.Lock()               # the client's stdin, what was asked on it, and the settling
        self._sent = 0                              # commands sent: psmux numbers its replies by them
        self._asked: dict[int, str] = {}            # those whose reply is read: "state", "screen" or "before"
        self._settle: threading.Timer | None = None     # the view's size waiting to stand SETTLE
        self._settle_count = 0                      # sizes that waited: the latest is the one sent
        self._sizing = False                        # a size of the view's not yet sent to psmux
        self._taking = False                        # the window is to be sized on the layout asked for
        self._history: list[bytes] = []             # the pane's history rows, as kept
        self._narrowest = width                     # the narrowest the pane was when they were captured
        self._hidden: list[tuple[int, int]] = []    # rows of it not shown: earlier copies of a redraw
        # A redraw looked for: the history's length when the resize went, since when, seeds left, and the
        # person's writes by then (what the pane prints after another answers the person: a redraw comes unasked).
        self._redraw: tuple[int, float, int, int] | None = None
        self._writes = 0                            # the person's writes to the pane
        self._settled_writes = 0                    # those by the time the latest size had stood
        self._typed = 0                             # the second last recorded as Psmux.TYPED
        self._reader: threading.Thread | None = None
        number = re.search(r"\d+", pane)
        self._own = f"%{int(number[0]) % dialect.ID_SPAN}"      # psmux's number for the pane, as %output names it

    @classmethod
    def open(cls, dialect: tmux.Psmux, server: str | None, target: str, cols: int, rows: int) -> ControlView:
        """A control client on the session ``target`` is in, its window ``cols`` x ``rows``."""
        args = admit(server)
        if not valid_target(target):
            raise ViewError(f"not a tmux target: {target}")
        name = args[1] if args else None
        proc = None
        try:
            found = tmux._tmux("display-message", "-p", "-t", target,
                               "#{window_id}\t#{pane_id}\t#{pane_width}\t#{session_name}", server=name).stdout
            window, pane, width, session = found.rstrip("\n").split("\t")
            # psmux answers for the active pane when the target is gone.
            if target[0] in "%@" and target not in (window, pane):
                raise ViewError(f"the pane isn't there: {target}")
            layout = tmux._tmux("list-panes", "-t", window, "-F", cls.LAYOUT, check=False, server=name).stdout.splitlines()
            dialect.keep_no_view_log()
            env = {k: v for k, v in os.environ.items() if k not in ("TMUX", "PSMUX_SESSION")}
            proc = spawn.start(dialect.view_command(session, name), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                               stderr=subprocess.DEVNULL, env=env,
                               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            view = cls(dialect, proc, window, pane, (_clamp(cols), _clamp(rows)), int(width), sidebar_beside(layout))
            view.fit()
            _control_views.add(view)
            return view
        except (tmux.TmuxError, spawn.Busy, OSError, ValueError) as e:
            if proc is not None:
                proc.kill()
                proc.wait()
            raise ViewError(f"couldn't attach: {e}") from None

    def _send(self, *commands: tuple[str, ...], reply: str | None = None) -> None:
        """Commands to the client, a line each (the lock is held). ``reply``: what the last one's is for."""
        assert self.proc.stdin is not None
        self._sent += len(commands)
        if reply is not None:
            self._asked[self._sent] = reply
        self.proc.stdin.write("".join(" ".join(c) + "\n" for c in commands).encode())
        self.proc.stdin.flush()

    def _ask(self, *replies: str) -> None:
        """Ask for the pane's ``state``, ``screen`` or its screen ``before`` a resize, or its window's ``layout``:
        the reader reads the replies."""
        target = self.dialect.native(self.pane)
        capture = ("capture-pane", "-e", "-p", "-S", "-", "-t", target)    # its history too
        commands = {"state": ("display-message", "-p", "-t", target, f"'{STATE_FORMAT}'"),
                    "layout": ("list-panes", "-t", self.dialect.native(self.window), "-F", f"'{self.LAYOUT}'"),
                    "screen": capture, "before": capture}
        try:
            with self._lock:
                for reply in replies:
                    self._send(commands[reply], reply=reply)
        except (OSError, ValueError):       # the client has gone: its output ends too
            log.debug("brindle: %s didn't take a question", self.view, exc_info=True)

    def start_reading(self, post) -> None:
        """The pane's screen, then its output, to ``post``; then an exit code, when
        the client has ended or the pane has gone."""
        lines: queue.Queue[bytes | None] = queue.Queue()

        def pump() -> None:
            for line in self.proc.stdout:
                lines.put(line)
            lines.put(None)

        threading.Thread(target=pump, name=f"{self.view}-lines", daemon=True).start()
        self._reader = threading.Thread(target=self._read, args=(lines, post), name=f"{self.view}-reader", daemon=True)
        self._reader.start()

    def _read(self, lines: queue.Queue, post) -> None:
        now = time.monotonic
        # The screen wanted: since when, the last output, the asking under way, and the answer.
        wanted: float | None = now()
        last_output, asking, screen = now(), False, None
        # While it is wanted, output still goes on to xterm.js (a re-seed: what xterm.js has is the
        # pane's but for some rows) or doesn't (what it has isn't the pane's at all).
        showing = False
        stale = False                   # output came since it was asked for
        any_output = False              # psmux has sent what it kept
        modes: dict[bytes, bytes] = {}  # set by output that wasn't shown
        state: list[bytes] = []
        size: tuple[bytes, bytes] | None = None     # the pane's, as the last state said
        # The pane's history_size at the last seed, the line feeds shown since, and whether to
        # compare them once the pane is still: history grown past them is output psmux dropped.
        seeded: int | None = None
        feeds, check = 0, False
        block: tuple[bytes, str | None, list[bytes]] | None = None  # a reply's end line, what it's for, its lines
        held = b""
        while True:
            if wanted is not None and not asking:
                hurry = not showing and now() - wanted > STILL_MAX
                if screen is not None and (hurry or now() - last_output >= STILL):
                    for item in self._shown(screen, state, modes):
                        post(item)
                    seeded = None if state[4] == b"1" else int(state[10])
                    modes, held, screen, wanted, feeds, check = {}, b"", None, None, 0, False
                elif screen is None and (hurry or now() - last_output >= STILL):
                    asking, stale = True, False
                    self._ask("state", "screen")
            elif check and now() - last_output >= STILL:
                check = False
                self._ask("state")
            try:
                left = None if (wanted is None and not check) or asking else max(0.0, last_output + STILL - now())
                line = lines.get(timeout=left)
            except queue.Empty:
                continue
            if line is None:
                post(self.proc.wait())
                return
            if block is not None:
                end, reply, body = block
                if line.rstrip() not in (end, end.replace(b"%end", b"%error", 1)):
                    body.append(line.rstrip(b"\r\n"))
                    continue
                block = None
                if reply == "state":
                    state = body[0].split() if body else []
                    # psmux answers for the active pane once this one has gone.
                    if len(state) != STATE_FIELDS or state[0].decode() != self._own:
                        post(0)
                        return
                    self._width = int(state[1])
                    if wanted is None and (
                            # Resized: xterm.js reflowed its rows, and ConPTY repaints the screen over them.
                            size not in (None, (state[1], state[9]))
                            or seeded is not None and state[4] == b"0" and (
                                int(state[10]) - seeded > feeds or self._redraw_due())):
                        wanted, showing = now(), True
                    size = (state[1], state[9])
                elif reply == "before":
                    if len(state) == STATE_FIELDS and state[4] == b"0":
                        aligned = self._keep(split_capture(body, int(state[10]), int(state[9]))[0], int(state[1]))
                        self._hidden = self._hidden if aligned else []
                        # A program may redraw once for several resizes: from the first not yet redrawn.
                        start = len(self._history)
                        if aligned and self._redraw_due():
                            start = min(start, self._redraw[0])
                        self._redraw = (start, now(), REDRAW_SEEDS, self._settled_writes)
                    log.debug("brindle: %s resized to %s with %d rows of history", self.view, self.size, len(self._history))
                    self._sized()
                elif reply == "layout":
                    self._laid_out([row.decode(errors="replace") for row in body])
                elif reply == "screen":
                    asking = False
                    hurry = wanted is not None and not showing and now() - wanted > STILL_MAX
                    screen = None if stale and not hurry else body
                    last_output = now()     # still for STILL after the answer too
                continue
            if line.startswith(b"%begin "):
                number = line.split()[2]
                with self._lock:
                    reply = self._asked.pop(int(number), None)
                block = (line.rstrip().replace(b"%begin", b"%end", 1), reply, [])
                continue
            if line.startswith((b"%layout-change ", b"%window-close ")):
                self._ask("state", "layout")
                continue
            output = self.dialect.view_output(line)
            if output is None or output[0] != self._own:
                continue
            data, last_output = output[1], now()
            if not any_output or wanted is None and b"\x1b[?1049l" in data:
                # What psmux kept comes with the first output; what a full-screen program leaves was never sent.
                wanted, showing = now() if wanted is None else wanted, False
            elif wanted is None and len(data) == FULL_READ:
                # A flood: what came between this read and the next may never come.
                wanted, showing = now(), True
            any_output = True
            if wanted is not None:
                screen, stale = None, True
                if not showing:
                    for m in MODE_SET.finditer(data):
                        modes |= {mode: m[2] for mode in m[1].split(b";") if mode in MODES}
                    continue
            data = QUERY.sub(b"", held + data)
            cut = CUT_OFF.search(data)
            held = data[cut.start():] if cut else b""
            if data := data[:len(data) - len(held)]:
                post(data)
                feeds += data.count(b"\n")
                check = seeded is not None

    def _shown(self, capture: list[bytes], state: list[bytes], modes: dict[bytes, bytes]) -> list[bytes | dict]:
        """What to post for capture-pane's rows and the state asked with them: on the
        alternate screen, its screen drawn (_drawn), xterm.js's scrollback left as it is
        for the seed when the program leaves it; else the history frame and the seed."""
        modes = modes | {m: b"h" if on == b"1" else b"l" for m, on in zip(STATE_MODES, state[4:9])}
        history, screen = split_capture(capture, int(state[10]), int(state[9]))
        if modes[b"1049"] == b"h":
            return [self._drawn(screen, state, modes)]
        history = self._shown_history(history, screen, int(state[1]))
        return [history_frame(len(history)), seed(history, screen, self.size[1], (int(state[2]), int(state[3])), modes)]

    def _keep(self, capture: list[bytes], width: int) -> bool:
        """The history as kept, ``capture`` (taken ``width`` columns wide) brought into it; whether they lined up."""
        cut = min(self._narrowest, width)
        self._history, aligned = kept(self._history, capture, cut)
        self._narrowest = cut if aligned else width
        return aligned

    def _shown_history(self, capture: list[bytes], screen: list[bytes], width: int) -> list[bytes]:
        """The history rows a seed shows: as kept (``capture``, ``width`` columns wide, brought into
        it), with a redraw looked for, and without the earlier copies of what redraws repeated."""
        aligned = self._keep(capture, width)
        if not aligned:
            self._hidden, self._redraw = [], None
        # A redraw is looked for only in what came within REDRAW_WAIT of the resize (and STILL_MAX for its
        # seed), and before the person typed.
        if self._redraw is not None and (time.monotonic() - self._redraw[1] > REDRAW_WAIT + STILL_MAX
                                         or self._writes != self._redraw[3]):
            self._redraw = None
        shown = [i for i in range(len(self._history)) if not any(q <= i < s for q, s in self._hidden)]
        if self._redraw is not None:
            # What a redraw repeats is what was shown: matched on those rows, hidden by the history's.
            start, since, left, writes = self._redraw
            found = repeated([self._history[i] for i in shown], bisect.bisect_left(shown, start), screen, len(screen))
            log.debug("brindle: %s looked for a redraw from row %d of %d: %s", self.view, start, len(self._history), found)
            if found:
                q, s = (shown[n] if n < len(shown) else len(self._history) for n in found)
                self._hidden.append((q, s))
                shown = [i for i in shown if not q <= i < s]
            self._redraw = None if found or left <= 1 else (start, since, left - 1, writes)
        return [self._history[i] for i in shown]

    def _redraw_due(self) -> bool:
        """Whether a redraw of a resize is still looked for."""
        redraw = self._redraw
        return redraw is not None and time.monotonic() - redraw[1] <= REDRAW_WAIT and self._writes == redraw[3]

    def _drawn(self, screen: list[bytes], state: list[bytes], modes: dict[bytes, bytes]) -> bytes:
        """The pane's screen, cursor and ``modes`` (the state's put in), as one update for xterm.js."""
        modes = dict(modes)
        # The alternate screen first: turning it on or off moves the cursor and clears.
        out = [SYNC_START, b"\x1b[?1049" + modes.pop(b"1049"), b"\x1b[m\x1b[2J"]
        out += [b"\x1b[%d;1H%s\x1b[m" % (row, text) for row, text in enumerate(screen[:self.size[1]], 1)]
        out += [b"\x1b[?%s%s" % mode for mode in modes.items()]
        out += [b"\x1b[%d;%dH" % (int(state[3]) + 1, int(state[2]) + 1), SYNC_END]
        return b"".join(out)

    def write(self, data: bytes) -> None:
        """What the person typed, to the pane, all of it; else InputLost. The app's keys
        for tmux's copy mode aren't the pane's: the one that copies or interrupts interrupts."""
        data = (data.replace(LEAVE_COPY_MODE_KEY + PASTE_START, PASTE_START).replace(COPY_KEY, b"")
                .replace(COPY_OR_INTERRUPT_KEY, b"\x03"))
        with self._lock:
            # Typed, not only xterm.js telling the pane it gained or lost the focus (mode 1004).
            self._writes += bool(data.replace(b"\x1b[I", b"").replace(b"\x1b[O", b""))
            left = len(data)
            try:
                # Recorded before the keys are in the pane, for whoever is about to type there (tmux.pane_input).
                if data and (second := int(time.time())) != self._typed:
                    self._send(("set-option", "-p", "-t", self.dialect.native(self.pane), self.dialect.TYPED, str(second)))
                    self._typed = second
                for command in self.dialect.view_input(self.pane, data):
                    self._send(command)
                    left -= len(command) - command.index("-H") - 1
            except (OSError, ValueError) as e:      # ValueError: the pipe is closed
                raise InputLost(left, str(e)) from e

    def resize(self, cols: int, rows: int) -> None:
        """The view is ``cols`` x ``rows``, and so is the pane's window once that has
        stood SETTLE: then the history is captured as it was (the "before" reply) and the
        size sent (_sized)."""
        with self._lock:
            self.size = (_clamp(cols), _clamp(rows))
            self._resize()

    def _resize(self) -> None:
        """The window is to be sized to the view, once that has stood SETTLE (the lock held)."""
        if self._settle is not None:
            self._settle.cancel()
        self._sizing = True
        self._settle = later(SETTLE, self._settled, (self._settle_count + 1,))
        self._settle_count += 1
        self._settle.daemon = True
        self._settle.start()

    def _laid_out(self, rows: list[str]) -> None:
        """What LAYOUT says of the window now. Its size is the view's and the sidebar's: it is sized
        again when the sidebar came or went (or was zoomed out of sight, or shown again), or when its
        border was dragged: a narrower one leaves the pane wider than the view, a wider one takes
        columns the view had. Not when the window's own width changed too: a view of another size
        sized it, and the two would go on resizing it for each other."""
        own = next((row for row in rows if row.startswith(f"{self.dialect.native(self.pane)} ")), None)
        if own is None:
            return      # no answer, or the pane has gone, which its state says
        left, right, _, _, whole = map(int, own.split(" ")[2:7])
        sidebar = sidebar_beside(rows)
        with self._lock:
            before, self._sidebar = self._sidebar, sidebar
            had, self._laid = self._laid, (right - left + 1, whole)
            took = before and sidebar and had == (self.size[0], whole) and self._laid < had
            came_or_went = (before and before[0]) != (sidebar and sidebar[0])
            taking, self._taking = self._taking, False
            if came_or_went or took or sidebar != before and self._width > self.size[0]:
                self._resize()
            elif taking and not self._sizing:
                with contextlib.suppress(OSError, ValueError):      # as _sized
                    self._fit()

    def _settled(self, count: int) -> None:
        with self._lock:
            if count != self._settle_count:     # a newer size is waiting its own SETTLE
                return
            self._settle, self._settled_writes = None, self._writes
        self._ask("layout", "state", "before")      # the sidebar can have gone to another window since

    def _sized(self) -> None:
        """The view's size to psmux, now that the history before it is kept: unless a
        newer size came meanwhile, which waits its own SETTLE. A broken pipe is the
        reader's to find."""
        with self._lock:
            if self._settle is not None:
                return
            self._sizing = False
            try:
                self._fit()
            except (OSError, ValueError):       # ValueError: the pipe is closed
                pass

    def fit(self) -> None:
        """The pane's window sized to the view."""
        with self._lock:
            self._fit()

    def _fit(self) -> None:
        """fit, the lock held. A default-size change (no window named) would size every window of the session.
        A window with a sidebar is wider by it, as PtyView's client is, for the pane to have the view's columns.
        psmux scales both panes with the window, so the sidebar's percent is sent right behind the size."""
        window = self.dialect.native(self.window).partition(":")[2]
        cols, rows = self.size
        if self._sidebar is None:
            self._send(("refresh-client", "-C", f"{window}:{cols}x{rows}"))
            return
        wide, percent = self.dialect.beside_sidebar(cols, SIDEBAR_COLUMNS)
        self._send(("refresh-client", "-C", f"{window}:{wide}x{rows}"),
                   ("resize-pane", "-t", self._sidebar[0], "-x", str(percent)))

    def take(self) -> None:
        """The person is at the view: the window is sized to it, unless a size of its own is on its way.
        On the layout as it is by then: the sidebar follows the person, and can have left it."""
        if not self._sizing:
            self._taking = True
            self._ask("layout")

    def _crop(self) -> Crop:
        """No columns hidden: only the pane's own output is shown, never a sidebar beside it.
        The pane's, when fewer than the view's."""
        return Crop(width=self._width if self._width < self.size[0] else None)

    def look(self) -> Crop | None:
        """The crop, when it has changed: psmux says when the window's layout does, but not when
        a pane in it is tagged the sidebar, so the layout is asked for each CROP_SECONDS besides."""
        if time.monotonic() - self._looked >= CROP_SECONDS:
            self._looked = time.monotonic()
            self._ask("layout")
        crop = self._crop()
        if crop == self.crop:
            return None
        self.crop = crop
        return crop

    def close(self) -> None:
        """The client is killed: it outlives its stdin. The window then is sized by whoever is left."""
        _control_views.discard(self)
        self.proc.kill()
        self.proc.wait()
        if self._reader is not None:
            self._reader.join()
        with self._lock:
            if self._settle is not None:
                self._settle.cancel()
            try:
                self.proc.stdin.close()
            except OSError:     # what it hadn't taken
                pass


def _set_size(fd: int, size: tuple[int, int], crop: Crop) -> None:
    cols, rows = size
    fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", _clamp(rows), _clamp(cols + crop.cols), 0, 0))


async def _type(view: PtyView | ControlView, data: bytes) -> None:
    """What the person typed, to the client: as it comes, but each mouse
    release RELEASE_GAP after the write before it, so tmux reads it apart
    from a drag's last motion (whose copy it would otherwise lose), and a
    paste behind the key that leaves copy mode."""
    loop = asyncio.get_running_loop()
    if data.startswith(PASTE_START):
        data = LEAVE_COPY_MODE_KEY + data

    async def write(part: bytes) -> None:
        await asyncio.to_thread(view.write, part)
        view.last_input = loop.time()

    start = 0
    for at in sgr_releases(data):
        if start < at:
            await write(data[start:at])
        gap = view.last_input + RELEASE_GAP - loop.time()
        if gap > 0:
            await _pause(gap)
        start = at
    if start < len(data):
        await write(data[start:])


async def _up(ws: WebSocket, view: PtyView | ControlView, redrawn: asyncio.Event) -> None:
    """The app's frames, until it closes."""
    while True:
        message = await ws.receive()
        if message["type"] == "websocket.disconnect":
            return
        try:
            up = json.loads(message.get("text") or "")
            kind = up.get("type")
            if kind == "input":
                await _type(view, str(up["data"]).encode())
            elif kind == "resize":
                view.resize(int(up["cols"]), int(up["rows"]))
            elif kind == "focus":
                await asyncio.to_thread(view.take)
            elif kind == "look":
                redrawn.set()
        except InputLost as e:
            log.info("brindle: pty view %s: %d bytes of input lost: %s", view.view, e.bytes, e.reason)
            await ws.send_json({"input_lost": {"bytes": e.bytes, "reason": e.reason}})
        except (ValueError, KeyError, TypeError, AttributeError, ViewError, OSError) as e:
            log.info("brindle: pty view %s: %s", view.view, e)


async def _crops(ws: WebSocket, view: PtyView | ControlView, redrawn: asyncio.Event) -> None:
    """The crop looked at again after each redraw (a layout change, the
    window panned, is redrawn) and each CROP_SECONDS besides (a sidebar
    marked after it was drawn redraws nothing); told before the bytes drawn
    at its new size."""
    while True:
        try:
            await asyncio.wait_for(redrawn.wait(), CROP_SECONDS)
        except TimeoutError:
            pass
        redrawn.clear()
        cols = view.crop.cols
        crop = await asyncio.to_thread(sweep_timing.run, "pty_view_crop", view.look)
        if crop is not None:
            await ws.send_json({"crop": crop.json()})
            if crop.cols != cols:
                await asyncio.to_thread(sweep_timing.run, "pty_view_fit", view.fit)
        await _pause(LOOK_GAP)


async def _down(ws: WebSocket, view: PtyView | ControlView, redrawn: asyncio.Event) -> None:
    """The client's bytes, the crop's changes, then its exit code."""
    loop = asyncio.get_running_loop()
    reads: asyncio.Queue = asyncio.Queue()

    def post(item: bytes | int) -> None:
        try:
            loop.call_soon_threadsafe(reads.put_nowait, item)
        except RuntimeError:    # the loop has closed: nobody to tell
            pass

    async def send(data: bytes) -> None:
        await ws.send_bytes(data)
        redrawn.set()

    view.start_reading(post)
    looks = asyncio.ensure_future(_crops(ws, view, redrawn))
    try:
        code = await forward(reads, send, loop.time, ws.send_json)
    finally:
        looks.cancel()
    await ws.send_json({"exit": code})


def _quietly(task: asyncio.Future) -> None:
    task.add_done_callback(lambda t: t.cancelled() or t.exception())
    task.cancel()


async def pty_view(ws: WebSocket) -> None:
    await ws.accept()
    try:
        ask = json.loads(await ws.receive_text())
        server, target = ask.get("server"), ask.get("target")
        cols, rows = int(ask["cols"]), int(ask["rows"])
        if not isinstance(target, str) or not isinstance(server, (str, type(None))):
            raise TypeError("server and target")
    except (WebSocketDisconnect, RuntimeError):
        return
    except (ValueError, KeyError, TypeError, AttributeError):
        await ws.send_json({"error": "the frame after the token says what to show: "
                                     '{"server", "target", "cols", "rows"}'})
        await ws.close()
        return
    opening = asyncio.ensure_future(asyncio.to_thread(PtyView.open, server, target, cols, rows))
    try:
        view = await asyncio.shield(opening)
    except ViewError as e:
        await ws.send_json({"error": str(e)})
        await ws.close()
        return
    except asyncio.CancelledError:
        # Gone while it opened: the view, once open, is closed.
        opening.add_done_callback(lambda f: f.cancelled() or f.exception()
                                  or asyncio.ensure_future(asyncio.to_thread(f.result().close)))
        raise
    down = up = None
    try:
        await ws.send_json({"crop": view.crop.json()})
        if isinstance(view, ControlView):
            # xterm.js keeps a scrollback from the start, so it fits itself (beside its scroll bar) before the first seed.
            await ws.send_json(history_frame(0))
        redrawn = asyncio.Event()
        down = asyncio.ensure_future(_down(ws, view, redrawn))
        up = asyncio.ensure_future(_up(ws, view, redrawn))
        done, _ = await asyncio.wait({down, up}, return_when=asyncio.FIRST_COMPLETED)
        if down in done and not down.cancelled() and not down.exception():
            await ws.close()
    except (WebSocketDisconnect, RuntimeError):
        pass
    finally:
        for task in (down, up):
            if task is not None:
                _quietly(task)
        # Shielded: the session goes even when the route is cancelled meanwhile.
        await asyncio.shield(asyncio.to_thread(view.close))
