"""Minimal tmux driver: one session per workspace, one window per agent."""

from __future__ import annotations

import logging
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import time
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from threading import Lock
from typing import IO, Callable, Iterable, Iterator, cast
from unicodedata import combining, east_asian_width

from brindle import __version__, spawn, sweep_timing

log = logging.getLogger(__name__)


class TmuxError(RuntimeError):
    pass


class TmuxTimeout(TmuxError):
    """The tmux server took longer than ``timeout()`` to answer one command:
    it is hung (one accepted connections but answered nothing for 17 minutes
    after a client attached to it from inside one of its own panes), or the
    machine is badly overloaded. Never a verdict about any pane or session:
    a caller that would otherwise judge agents by the answer (a cull, a
    pause, a session drop) must give up instead, which is why list_panes
    raises this rather than returning an empty snapshot."""


class PanesUnknown(TmuxTimeout):
    """A pane listing that failed without saying "no server running": the
    server, or on psmux a session's server, didn't give its panes. Like a
    timeout it says nothing about any pane, so a caller judging agents by the
    listing gives up the same way, never reading it as "every pane is dead".
    ``outcome`` is the listing's raw answer (PaneSnapshot.outcome's fields),
    so the next one explains itself."""

    def __init__(self, message: str, outcome: dict) -> None:
        super().__init__(message)
        self.outcome = outcome


class TmuxBusy(TmuxTimeout, spawn.Busy):
    """A tmux read the machine had no room for, or that its request stopped
    (see brindle.spawn). Like a timeout, the answer says nothing about any
    pane or session, so a caller judging agents by it gives up the same way."""


DEFAULT_TIMEOUT = 30.0


def timeout() -> float:
    """How long one tmux command may take, in seconds (BRINDLE_TMUX_TIMEOUT,
    default DEFAULT_TIMEOUT). Without a limit, a wedged server hung every
    brindle process that touched it: `brindle` at its first has-session,
    the sidebar's refresh, `brindle doctor`, every hook."""
    try:
        return float(os.environ.get("BRINDLE_TMUX_TIMEOUT") or DEFAULT_TIMEOUT)
    except ValueError:
        return DEFAULT_TIMEOUT


def _hung(base: list[str], args: tuple[str, ...]) -> TmuxTimeout:
    # the server name follows -L (the flags -u and -L may come in either order)
    server = (f"the tmux server -L {base[base.index('-L') + 1]}" if "-L" in base
              else "the default tmux server")
    return TmuxTimeout(
        f"tmux {args[0] if args else ''} got no answer within {timeout():g}s: {server} is not "
        "responding, so every tmux command on it hangs. If it stays stuck, `tmux kill-server` "
        "(or, failing that, `pkill -x tmux`) restarts it, at the cost of every session on it."
    )


def current_server() -> str | None:
    """The private tmux server brindle is using (BRINDLE_TMUX_SOCKET: the
    test suite's, or a demo recording's), or None for the default server.
    Recorded on each agent at launch (agents.tmux_server): pane ids are only
    meaningful on the server that issued them, so nothing may judge an agent
    by another server's panes."""
    return os.environ.get("BRINDLE_TMUX_SOCKET") or None


def _server_pid(server: str | None) -> int | None:
    proc = _tmux("display-message", "-p", "#{pid}", check=False, server=server)
    out = proc.stdout.strip()
    return int(out) if proc.returncode == 0 and out.isdigit() else None


def cwd_gone(server: str | None) -> bool:
    """Whether the running tmux ``server``'s working directory was deleted
    (and maybe recreated at the same path: a new directory, a different
    inode). Every window such a server opens then starts in the dead
    directory, whatever ``-c`` says (tmux 3.8), and Claude Code exits at once
    with "The current directory no longer exists" unless the pane changes
    directory itself (in_dir, which every pane brindle starts does).
    `brindle doctor` warns about it. False when the server isn't running or
    its directory can't be read."""
    pid = _server_pid(server)
    if pid is None:
        return False
    if os.path.isdir("/proc/self"):     # Linux: the link names a deleted directory so
        try:
            return os.readlink(f"/proc/{pid}/cwd").endswith(" (deleted)")
        except OSError:
            return False
    if not shutil.which("lsof"):
        return False
    try:
        proc = spawn.read(["lsof", "-a", "-p", str(pid), "-d", "cwd", "-Fin"], timeout=timeout())
    except (spawn.Busy, subprocess.TimeoutExpired, OSError):
        return False
    fields = {line[0]: line[1:] for line in proc.stdout.splitlines() if line[:1] in ("i", "n")}
    if not fields.get("i", "").isdigit() or not fields.get("n"):
        return False
    try:
        return os.stat(fields["n"]).st_ino != int(fields["i"])
    except OSError:
        return True




def _bin(dialect: Dialect | None = None) -> str:
    """BRINDLE_TMUX_BIN, else ``tmux`` (``psmux`` on Windows) on PATH."""
    return os.environ.get("BRINDLE_TMUX_BIN") or (dialect or DIALECT).binary


def _argv(server: str | None) -> list[str]:
    # -u: UTF-8 output even when the caller's locale is unset (the desktop
    # app's bundled engine starts from launchd with no LANG/LC_*, and tmux
    # would otherwise print every non-ASCII byte as "_").
    return [_bin(), "-u", "-L", server] if server else [_bin(), "-u"]


def _base() -> list[str]:
    """``tmux``, or ``tmux -L <name>`` when BRINDLE_TMUX_SOCKET selects a
    private server (used by the test suite so runs can't collide)."""
    return _argv(current_server())


# The default ``server`` of the calls that can ask another tmux server: the
# one brindle is using (see current_server).
_THIS_SERVER: object = object()

# Commands that only ask (and can't start a server): they run as brindle.spawn
# reads, at background priority in the daemon and stopped at their request's
# deadline. Everything else runs as it always has: a command that starts the
# server must not hand it (and every agent pane) background priority.
_READS = frozenset({"capture-pane", "has-session", "list-clients", "list-panes", "list-sessions",
                    "list-windows", "show-environment", "show-options"})
_PANE_CHANGES = frozenset({"new-session", "new-window", "split-window", "join-pane", "move-pane",
                           "break-pane", "swap-pane", "move-window", "swap-window", "link-window",
                           "unlink-window", "respawn-pane", "respawn-window", "kill-pane",
                           "kill-window", "kill-session", "kill-server", "if-shell"})


def _is_read(args: tuple[str, ...]) -> bool:
    """Whether ``args`` only asks: a chain (``cmd ; cmd``) only if every command in it does."""
    if not args:
        return False
    if ";" in args:
        cut = args.index(";")
        return _is_read(args[:cut]) and _is_read(args[cut + 1:])
    return args[0] in _READS or (args[0] == "display-message" and "-p" in args)


def _changes_panes(args: tuple[str, ...]) -> bool:
    if not args:
        return False
    if ";" in args:
        cut = args.index(";")
        return _changes_panes(args[:cut]) or _changes_panes(args[cut + 1:])
    return args[0] in _PANE_CHANGES or (args[0] == "set-option" and "-p" in args)


def _start(base: list[str], args: tuple[str, ...], input: str | None = None,
           authorize: Callable[[], None] | None = None) -> subprocess.CompletedProcess:
    try:
        if _is_read(args):
            return spawn.read([*base, *args], input=input, timeout=timeout())
        # A change: refused past the request's deadline, else the request runs to its end
        # (brindle.spawn.begin_write). At tmux's normal priority, not through spawn.action.
        spawn.begin_write()
        argv, limit = [*base, *args], timeout()
        if authorize is not None:
            authorize()  # after command preparation, immediately before the external write
        try:
            return subprocess.run(argv, capture_output=True, text=True, input=input, timeout=limit, cwd=Path.home() if Path.home().is_dir() else os.sep)
        finally:
            # Even a failed batch might have applied some of its commands.
            if _changes_panes(args):
                server = base[base.index("-L") + 1] if "-L" in base else None
                _PANE_CACHES.pop(server, None)
                if server in (None, DEFAULT_SOCKET):
                    _PANE_CACHES.pop(None if server else DEFAULT_SOCKET, None)
    except spawn.Busy as e:
        raise TmuxBusy(f"tmux {args[0] if args else ''}: {e}") from None
    except subprocess.TimeoutExpired:
        raise _hung(base, args) from None


def _redacted(args: tuple[str, ...]) -> list[str]:
    """``args`` as an error may show them: the values given with ``-e
    NAME=VALUE`` and ``set-environment NAME VALUE`` can be secrets, so only
    the names stay."""
    out = [f"{a.partition('=')[0]}=***" if before == "-e" and "=" in a else a
           for before, a in zip(("", *args), args)]
    start = 0
    for end in [*(i for i, a in enumerate(args) if a == ";"), len(args)]:
        if args[start:end][:1] == ("set-environment",):
            i = start + 1
            while i < end and args[i].startswith("-"):
                i += 2 if re.fullmatch(r"-[Fhgru]*t", args[i]) else 1     # -t takes the next argument
            out[i + 1:end] = ["***"] * len(out[i + 1:end])      # everything after the name
        start = end + 1
    return out


def _tmux(*args: str, input: str | None = None, check: bool = True,
          server: object = _THIS_SERVER,
          authorize: Callable[[], None] | None = None) -> subprocess.CompletedProcess:
    if not shutil.which(_bin()):
        from brindle.doctor import tmux_install

        raise TmuxError(f"tmux is not installed. Install: {tmux_install()}")
    base = _base() if server is _THIS_SERVER else _argv(server)  # type: ignore[arg-type]
    proc = DIALECT.run(base, args, input, authorize)
    if check and proc.returncode != 0:
        raise TmuxError(f"tmux {' '.join(_redacted(args))}: {proc.stderr.strip()}")
    return proc


def _chain(cmds: list[list[str]]) -> list[str]:
    """``cmds`` as one tmux argv, joined by tmux's own separator ``;``."""
    args: list[str] = []
    for cmd in cmds:
        if args:
            args.append(";")
        # an argument ending in ";" would read as a separator: escape it
        args.extend(a[:-1] + "\\;" if a.endswith(";") and not a.endswith("\\;") else a for a in cmd)
    return args


def _tmux_batch(cmds: list[list[str]], *,
                fallbacks: dict[tuple[str, ...], list[str]] | None = None) -> None:
    """Run several tmux commands in one process (``cmd ; cmd``) instead of one
    process each. Best effort like ``check=False``. tmux stops a sequence at the
    first command it rejects (an option an older tmux lacks), so on failure each
    command is run on its own. A rejected command can have a fallback."""
    args = _chain(cmds)
    if args and _tmux(*args, check=False).returncode != 0:
        for cmd in cmds:
            result = _tmux(*cmd, check=False)
            if fallbacks and result.returncode != 0:
                fallback = fallbacks.get(tuple(cmd))
                if fallback:
                    _tmux(*fallback, check=False)


def has_session(session: str) -> bool:
    return _tmux("has-session", "-t", f"={session}", check=False).returncode == 0


def terminal_size() -> tuple[int, int] | None:
    """This process's terminal (columns, rows), the size a client attached
    from it has. None without a terminal (the daemon, a helper, the MCP
    server), or from inside tmux, where the terminal is a pane and not the
    client's size."""
    if os.environ.get("TMUX"):
        return None
    try:
        cols, rows = os.get_terminal_size(sys.__stdout__.fileno())
    except (AttributeError, OSError, ValueError):
        return None
    return (cols, rows) if cols > 0 and rows > 0 else None


def status_lines(session: str) -> int:
    """How many rows ``session``'s status line takes from a client's: its
    ``status`` option as it applies there (the person's config can turn it
    off or make it taller)."""
    status = _tmux("display-message", "-p", "-t", f"={session}:", "#{status}", check=False).stdout.strip()
    return 0 if status == "off" else int(status) if status.isdigit() else 1


def _default_size(session: str, size: tuple[int, int]) -> None:
    """New windows of ``session`` start ``size`` (columns, rows) while no client
    says otherwise. On its own and best effort: a tmux that refuses the option
    refuses only this."""
    _tmux("set-option", "-t", session, "default-size", f"{size[0]}x{size[1]}", check=False)


# The lines of history a brindle session's panes keep (tmux's default is 2,000): the
# Windows app's view shows all of it, scrolled in xterm.js (pty_view.ControlView).
HISTORY_LINES = 50_000


def ensure_session(session: str, cwd: str, env: dict[str, str], size: tuple[int, int] | None = None) -> None:
    """Create a detached session whose first window is a plain shell, sized
    for the terminal that will attach to it (see terminal_size): its new
    windows start at the size that terminal shows them at, its rows less
    the session's status line, so a chat draws once at the size it's seen
    at. Detached sessions are otherwise 80x24, and attaching resized a chat
    that had already drawn: Claude Code resuming a conversation went blank.

    ``size``: the window size to start them at instead, for a caller with no
    terminal that knows it (a daemon's recovery: agent_window_size, as the
    last daemon left it). It applies to a session that already exists too.

    A session that exists takes one tmux process for all of it: the check
    and every update chained (``cmd ; cmd``). tmux stops a chain at its first
    failing command, so when it fails (no session, or an older tmux refusing
    an option) the session is checked on its own and each update applied on
    its own, and only a rejected one is skipped."""
    updates = [["set-environment", "-t", f"={session}", k, v] for k, v in env.items()]
    if size:
        updates.append(["set-option", "-t", session, "default-size", f"{size[0]}x{size[1]}"])
    chained = _tmux(*_chain([["has-session", "-t", f"={session}"], *updates]), check=False).returncode == 0
    if chained or (updates and has_session(session)):
        if not chained:
            for cmd in updates:
                _tmux(*cmd, check=False)
        for key in [k for k in _SESSION_HOMES if k[1] == session]:
            del _SESSION_HOMES[key]     # session_infos reads its BRINDLE_HOME again
        return
    env_args = [a for k, v in env.items() for a in ("-e", f"{k}={v}")]
    terminal = None if size else terminal_size()
    first = size or terminal
    size_args = ["-x", str(first[0]), "-y", str(first[1])] if first else []
    # With the history its panes keep: those made from now on (an agent's window) take it.
    _tmux(*_chain([["new-session", "-d", "-s", session, "-n", "shell", "-c", cwd, *size_args, *env_args],
                   ["set-option", "-t", f"={session}:", "history-limit", str(HISTORY_LINES)]]))
    if terminal:
        # Known only now: the server (and the person's config) may have just started.
        size = (terminal[0], max(terminal[1] - status_lines(session), 1))
    if size:
        _default_size(session, size)


# tmux refuses a command over its message size (about 16 KB) with "command
# too long". An agent's argv carries its whole system prompt and first
# message, which a supervisor's brief plus a long goal can exceed.
MAX_COMMAND = 8000


def _short(command: list[str], env: dict[str, str] | None = None) -> list[str]:
    """``command``, or, when it is too long for tmux or ``env`` is given, a
    private script that runs it: written 0600 under brindle's home, it
    deletes itself as it starts, exports ``env`` and then execs the original
    argv, so nothing else changes. ``env`` goes this way, never as tmux ``-e
    NAME=VALUE`` arguments, which any user can read in ``ps``."""
    if not env and sum(len(a.encode()) + 1 for a in command) <= MAX_COMMAND:
        return command
    import re
    import shlex
    import tempfile

    from brindle import private_file
    from brindle.config import brindle_home

    exports = ""
    for k, v in (env or {}).items():
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", k):
            raise TmuxError(f"not a valid environment variable name: {k!r}")
        exports += f"export {k}={shlex.quote(v)}\n"
    d = brindle_home() / "launch"
    private_file.make_dir(d)
    fd, path = tempfile.mkstemp(prefix="launch-", suffix=".sh", dir=d)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(f'#!/bin/sh\nrm -f "$0"\n{exports}exec {shlex.join(command)}\n')
    return ["/bin/sh", path]


def inherited_names(session: str) -> set[str]:
    """The names of every variable a new pane of ``session`` would inherit:
    the tmux server's global environment, the session's own, and this
    process's (which started the server, in the common case). Names only,
    never values. Inside inherited_names_once, tmux is asked once per session."""
    asked = _NAMES_ASKED.get()
    if asked is not None and session in asked:
        return set(asked[session])
    names = _inherited_names(session)
    if asked is not None:
        asked[session] = set(names)
    return names


# The answers of inherited_names inside inherited_names_once, by session.
_NAMES_ASKED: ContextVar[dict | None] = ContextVar("brindle_tmux_names_asked", default=None)


@contextmanager
def inherited_names_once() -> Iterator[None]:
    """Within it, tmux is asked for a session's environment once: one
    window's launch reads it for its scrub, its report and its credential
    record, and nothing changes the session's environment in between."""
    token = _NAMES_ASKED.set({})
    try:
        yield
    finally:
        _NAMES_ASKED.reset(token)


def _inherited_names(session: str) -> set[str]:
    names = set(os.environ)
    both = _show_environments(session)
    outs = ([both.stdout] if both.returncode == 0 else
            [p.stdout for p in (_tmux("show-environment", *scope, check=False) for scope in _env_scopes(session))
             if p.returncode == 0])
    for out in outs:
        for line in out.splitlines():
            if line and not line.startswith("-"):   # "-NAME": marked unset already
                names.add(line.partition("=")[0])
    return names


def _env_scopes(session: str) -> tuple[tuple[str, ...], ...]:
    """The tmux server's global environment, then ``session``'s. On psmux each
    session has a global one, and a bare -g is the newest session's: a secret
    this session's panes inherit would be missed by the scrub."""
    return ("-g", *(["-t", f"={session}"] if isinstance(DIALECT, Psmux) else [])), ("-t", f"={session}")


def _show_environments(session: str) -> subprocess.CompletedProcess:
    """``show-environment`` for both of _env_scopes in one tmux process
    (``cmd ; cmd``): their output follows in that order. tmux stops a chain at
    its first failing command, so a caller asks each on its own after a failure."""
    asked = _NAMES_ASKED.get()
    if asked is not None and ("show", session) in asked:
        return asked["show", session]
    shown = _tmux(*_chain([["show-environment", *scope] for scope in _env_scopes(session)]), check=False)
    if asked is not None:
        asked["show", session] = shown
    return shown


def _read_env(env: dict[str, str], out: str) -> dict[str, str]:
    for line in out.splitlines():
        if line.startswith("-"):
            env.pop(line[1:], None)
        elif "=" in line:
            name, _, value = line.partition("=")
            env[name] = value
    return env


def inherited_env(session: str) -> dict[str, str]:
    """Snapshot the environment a new pane inherits, without logging values."""
    try:
        both = _show_environments(session)
    except TmuxError:
        return dict(os.environ)
    if both.returncode == 0:    # the global's lines, then the session's: read in turn, as below
        return _read_env({}, both.stdout)
    env: dict[str, str] = {}
    for scope in _env_scopes(session):
        try:
            proc = _tmux("show-environment", *scope, check=False)
        except TmuxError:
            return dict(os.environ) if scope[0] == "-g" else env
        if proc.returncode != 0:
            if scope[0] == "-g":
                # A new server will inherit the process that creates it.
                return dict(os.environ)
            continue
        _read_env(env, proc.stdout)
    return env


def scrubbed(command: list[str], unset: list[str]) -> list[str]:
    """``command`` started without the variables ``unset``: panes inherit the
    tmux server's whole environment, and tmux has no per-pane way to take a
    variable out of it, so the pane runs ``env -u NAME ... -- command``
    (which execs ``command``, so the pane's process is still the command)."""
    if not unset:
        return command
    return ["/usr/bin/env", *(a for n in unset for a in ("-u", n)), "--", *command]


# The pane tag of the daemon's action terminals (sign-ins, upgrades, the
# app's shell tabs): the person's own terminals, not agents' (see new_window).
TERMINAL_TAG = "@brindle_terminal"
# The sessions the app's terminal views make (daemon.pty_view): each links one
# window it shows, so that window's panes are listed under it too.
VIEW_PREFIX = "brindle-view-"


def in_dir(cwd: str, command: list[str]) -> list[str]:
    """``command`` run in ``cwd``: the pane changes there itself, so it never
    depends on tmux's start directory (a server sitting in a deleted
    directory starts every window there, whatever ``-c`` says)."""
    return ["/bin/sh", "-c", 'cd -- "$0" && exec "$@"', cwd, *command]


def set_window_title(pane: str, agent: str, title: str, server: object = _THIS_SERVER) -> bool:
    """Name the window ``pane`` is in, shown as ``title`` exactly, and keep tmux
    from renaming it after the running command; only while ``pane`` is live
    and tagged as ``agent``'s (owned_by), checked by tmux in the same command
    as each change. Each option is its own call, so an older tmux refusing one
    still gets the others. Returns whether the rename was sent."""
    if isinstance(DIALECT, Psmux):
        return False   # psmux can't check ownership in the same command: a reused pane would be retitled
    if not re.fullmatch(r"%\d+", pane) or not re.fullmatch(r"[\w.-]+", agent):
        return False
    literal = title.replace("#", "##")   # rename-window expands formats: #{..} and #(..) stay text
    cmds = [["rename-window", "-t", pane, literal],
            *(["set-option", "-w", "-t", pane, option, "off"] for option in ("automatic-rename", "allow-rename"))]
    results = [_tmux("if-shell", "-F", "-t", pane, owned_by(agent), shlex.join(cmd),
                     check=False, server=server).returncode == 0 for cmd in cmds]
    return results[0]


def new_window(session: str, name: str, cwd: str, command: list[str], env: dict[str, str],
               tag: tuple[str, str] | None = None, keep: Iterable[str] = (),
               allow: Iterable[str] | None = None, deny: Iterable[str] = (),
               agent_env: Iterable[str] = (), enforce: bool = False) -> str:
    """Open a window running ``command``. Returns the agent's PANE id (``%<n>``),
    not the window's: a window can hold more than one pane (e.g. the watch
    dashboard beside a supervisor), and keys sent to a window go to whichever
    pane happens to be active. ``tag`` (a pane option name and value, see
    set_pane_tag) is set on the pane before this returns, so the pane says
    whose it is from the moment anything else can see it.

    An agent's pane starts without any secret-looking variable
    (secrets.secret_looking: brindle's own secrets, and a SLACK_BOT_TOKEN the
    person's shell exported), which it would otherwise inherit from the tmux
    server. Whatever ``env`` sets (a profile's own key) and the names in
    ``keep`` (the agent's provider's credentials, see
    secrets.provider_credentials) are left alone. With ``enforce`` (a repo's
    ``agent_env_mode``), every inherited variable off the allowlist (see
    secrets.env_allowed, with the repo's ``agent_env``) is taken out too;
    with ``allow`` (a profile's ``env_allow``) the allowlist is that, always
    enforced. The names in ``deny`` (an org's managed models: the person's
    own keys) are taken out whatever else says. A pane tagged TERMINAL_TAG
    (an action terminal the person types into) loses only brindle's own
    secrets.

    The pane changes to ``cwd`` itself (in_dir)."""
    from brindle import secrets

    deny = secrets.pane_deny(deny, env)
    names = inherited_names(session)
    if not tag or tag[0] != TERMINAL_TAG:
        # What the launch sets itself is filtered too: a secret-looking name in a
        # profile's env passes only as the provider's credential.
        unset = secrets.pane_unset({*names, *env}, keep=secrets.launch_keep(keep, env), allow=allow,
                                   deny=deny, agent_env=agent_env, enforce=enforce)
        env = {k: v for k, v in env.items() if k not in unset}
    else:
        unset = secrets.pane_unset([n for n in names if secrets.is_job_secret(n)], keep=(*keep, *env),
                                   allow=allow, deny=deny)
    launch = uuid.uuid4().hex[:12]
    argv = (DIALECT.pane_argv(command, cwd, env, unset, tag, launch) if isinstance(DIALECT, Psmux)
            else _tags_itself(_short(scrubbed(in_dir(cwd, command), unset), env), tag, launch))
    proc = _tmux("new-window", "-d", "-P", "-F", "#{pane_id}", "-t", f"={session}:", "-n", name, "-c", cwd, "--", *argv)
    target = NewPane(proc.stdout.strip())
    target.launch = launch
    if tag and tag[0] != AGENT_TAG:
        set_pane_tag(target, *tag)
    try:
        if tag and tag[0] == AGENT_TAG:
            _set_for_launch(target, launch, *tag)
        # Keep the agent's pane around after it exits so its output can be read.
        _tmux("set-option", "-p", "-t", target, "remain-on-exit", "on", check=False)
    except (OSError, TmuxError):
        log.warning("Could not finish setting options on pane %s", target)
    return target


class NewPane(str):
    """A pane id as new_window returns it, with the launch that opened it (mark_launched)."""
    launch = ""


def _tags_itself(command: list[str], tag: tuple[str, str] | None, launch: str = "") -> list[str]:
    """``command`` run only once its agent's pane has tagged itself. Whose it
    is doesn't then depend on whoever opened the window living to say so: the
    tag and the launch are arguments here, so tmux's start command names both
    from the moment the pane exists (agent_panes), before this has even run,
    and nothing can change them after."""
    if not tag or tag[0] != AGENT_TAG:
        return command
    setter = shlex.join([shutil.which(_bin()) or _bin(), *_base()[1:], "set-option", "-p", "-t"])
    return ["/bin/sh", "-c", f'{setter} "$TMUX_PANE" "$0" "$1" 2>/dev/null && shift 2 && exec "$@"; '
            "echo 'brindle: this pane could not say whose it is, so nothing was started' >&2; exit 1",
            *tag, launch or "-", *command]


def _set_for_launch(pane: str, launch: str, key: str, value: str) -> None:
    """Set ``key`` on ``pane`` only if it is still the one ``launch`` opened.
    Pane ids come round again after a tmux restart; tmux itself decides this,
    so nothing can come between the look and the write."""
    _tmux("if-shell", "-F", "-t", pane, f"#{{m:*{AGENT_TAG} * {launch} *,#{{pane_start_command}}}}",
          f"set-option -p -t {pane} {key} {value}", check=False)


def mark_launched(pane: str) -> None:
    """The last step of a launch. A pane new_window didn't return has no launch to finish."""
    if launch := getattr(pane, "launch", ""):
        _set_for_launch(pane, launch, LAUNCHED_TAG, launch)


@dataclass(frozen=True)
class AgentPane:
    pane: str
    agent: str
    alive: bool
    launched: bool      # the launch that opened it finished (mark_launched): one cut off part way isn't set up to run
    launch: str = ""    # the launch that opened it, as its start command names it


@sweep_timing.timed("tmux_agent_panes")
def agent_panes() -> list[AgentPane]:
    """Every pane on this server that is an agent's, from tmux alone: the only
    record of what is running (agents.settle_panes). Empty when no server runs;
    TmuxError when one doesn't answer."""
    fmt = "\t".join(["#{pane_id}", "#{pane_dead}", f"#{{{AGENT_TAG}}}", f"#{{{LAUNCHED_TAG}}}", "#{pane_start_command}"])
    proc = _tmux("list-panes", "-a", "-F", fmt, check=False)
    if proc.returncode != 0:
        if _NO_SERVER.search(getattr(proc, "stderr", None) or ""):
            return []
        raise TmuxError(f"tmux list-panes: {proc.stderr.strip()}")
    panes = []
    names = (Psmux.START_COMMAND if isinstance(DIALECT, Psmux)
             else rf'/bin/sh -c .*? {AGENT_TAG} "?([\w.-]+)"? "?([\w.-]+)')
    for line in proc.stdout.splitlines():
        pane, dead, tag, finished, command = line.split("\t", 4)
        named = re.match(names, command)
        if agent := named.group(1) if named else tag:   # what a pane was started as can't be written over
            panes.append(AgentPane(pane, agent, dead.strip() == "0", bool(named and finished == named.group(2)),
                                   named.group(2) if named else ""))
    return panes


def gated(command: list[str]) -> tuple[list[str], str]:
    """``command`` held back until open_gate is called with the channel
    returned alongside it: a window's layout (the sidebar split beside it)
    is settled first, so the program draws once, at the size it stays.
    The gate is a tmux channel lock, taken here and left locked: the pane's own ``wait-for -L`` blocks on
    it, and open_gate unlocks it. A lock is state, not an event, so the order never hangs (a pane that
    arrives after the unlock takes the lock at once), and opening the gate again is harmless; a
    ``wait-for -S`` signal is not (a second one with no waiter cancels the first, and the pane waits
    forever), which is why an interrupted launch can be finished by opening the gate again."""
    if isinstance(DIALECT, Psmux):
        return DIALECT.gated(command)
    channel = f"brindle-layout-{uuid.uuid4().hex}"
    wait = shlex.join([shutil.which(_bin()) or _bin(), *_base()[1:], "wait-for"])
    _tmux("wait-for", "-L", channel)
    # The pane lets the lock go again once through, so none is left behind; a lock already let go by a
    # second open_gate (or never taken) is no failure of the gate.
    return ["/bin/sh", "-c", f'{{ {wait} -L "$0" && {{ {wait} -U "$0"; :; }}; }} 2>/dev/null && exec "$@"',
            channel, *command], channel


def open_gate(channel: str, *, again: bool = False) -> None:
    """Let the gated program run. ``again`` repeats an earlier call that may or may not have been made
    (a channel already gone or unlocked is then the gate being open already, not a failure)."""
    if isinstance(DIALECT, Psmux):
        return DIALECT.open_gate(channel)
    proc = _tmux("wait-for", "-U", channel, check=False)
    if proc.returncode != 0 and not (again and re.search(r"not (found|locked)", proc.stderr or "")):
        raise TmuxError(f"tmux wait-for -U: {(proc.stderr or '').strip()}")


def discard_gated_launch(pane: str) -> bool:
    """Remove the unopened launch only while its pane still belongs to it and has no attached client."""
    launch = getattr(pane, "launch", "")
    if not re.fullmatch(r"[0-9a-f]{12}", launch) or not re.fullmatch(r"%\d+", pane):
        return False
    if isinstance(DIALECT, Psmux):
        return DIALECT.discard_gated_launch(pane, launch)
    owned = f"#{{m:*{AGENT_TAG} * {launch} *,#{{pane_start_command}}}}"
    unattended = f"#{{&&:{owned},#{{==:#{{session_attached}},0}}}}"
    try:
        _tmux("if-shell", "-F", "-t", pane, unattended, f"kill-pane -t {pane}")
        remaining = _tmux("list-panes", "-a", "-F", "#{pane_id}\t" + owned)
    except (OSError, TmuxError):
        return False
    return f"{pane}\t1" not in remaining.stdout.splitlines()


def launch_pane_gone(pane: str, launch: str, server: str | None) -> bool:
    """Confirm that the given launch has no live pane on its recorded server."""
    if not re.fullmatch(r"%\d+", pane) or (launch and not re.fullmatch(r"[0-9a-f]{12}", launch)):
        return False
    match = f"#{{m:*{AGENT_TAG} * {launch} *,#{{pane_start_command}}}}" if launch else "1"
    try:
        panes = _tmux("list-panes", "-a", "-F", "#{pane_id}\t#{pane_dead}\t" + match, server=server)
    except (OSError, TmuxError):
        # A live server can lose its socket and keep running the pane.
        return False
    for line in panes.stdout.splitlines():
        target, *state = line.split("\t")
        if target == pane:
            return state in (["1", "1"], ["0", "0"], ["1", "0"])
    return True


def windows(session: str) -> list[str]:
    proc = _tmux("list-windows", "-t", f"={session}", "-F", "#{window_name}", check=False)
    return proc.stdout.split() if proc.returncode == 0 else []


# The desktop app's dark palette (app/src/styles.css).
THEME = {
    "bg2": "#121a16", "line": "#1e3529",  # --surface-2; --shell-line over the dark background
    "accent": "#34d399", "on_accent": "#070b09",  # --pass, --shell-bg
    "warn": "#e8875a", "error": "#f08c88",  # --sap, --fail
    "muted": "#889a90", "muted2": "#afbfb6",  # --ink-3, --ink-2
}


def set_alert(session: str, text: str, style: str = "warn") -> None:
    """Show ``text`` next to the version in ``session``'s status bar (empty: clear it)
    through the session option the status line reads. Called only when it changes."""
    colour = THEME["warn" if style == "warn" else "error"]
    value = f"#[fg={colour},bold]{text.replace('#', '##')} #[default]" if text else ""
    _tmux("set-option", "-t", session, "@brindle_alert", value, check=False)


def apply_theme(session: str) -> None:
    """Style one brindle session (never the person's global tmux config)."""
    from brindle import updates

    update = updates.notice(compact=True)
    t = THEME
    opts = {
        "status-style": f"bg={t['bg2']},fg={t['muted2']}",
        # Which brindle runs this session: one started before an upgrade keeps
        # running the old code until it is restarted.
        "status-left": (f"#[bg={t['accent']},fg={t['on_accent']},bold] brindle "
                        f"#[bg={t['bg2']},fg={t['muted2']},nobold] {__version__} " +
                        (f"{update} " if update else "") +
                        "#{@brindle_alert}"),   # org warning/messages, set by pro.status
        "status-left-length": "120",
        "status-right": f"#[fg={t['muted']}]#{{session_name}}  %H:%M ",
        "status-right-length": "60",
        "window-status-format": f"#[fg={t['muted']}] #W ",
        "window-status-current-format": f"#[fg={t['accent']},bold] #W ",
        "pane-border-style": f"fg={t['line']}",
        "pane-active-border-style": f"fg={t['accent']}",
        "pane-border-lines": "single",
        "message-style": f"bg={t['accent']},fg={t['on_accent']}",
        "mode-style": f"bg={t['accent']},fg={t['on_accent']}",
        # Wheel scrolling and click-to-focus between the sidebar and the chat.
        "mouse": "on",
    }
    # Lets Claude Code notice when its pane gains or loses focus (it asks for
    # this). Server-wide in tmux, and harmless for other sessions.
    cmds = [["set-option", "-s", "focus-events", "on"]]
    # set-option doesn't accept the "=name" exact-match form other commands do.
    cmds += [["set-option", "-t", session, key, value] for key, value in opts.items()]
    # window options: set on every window of the session
    wins = _tmux("list-windows", "-t", f"={session}", "-F", "#{window_id}", check=False).stdout.split()
    for key in ("pane-border-style", "pane-active-border-style", "pane-border-lines", "mode-style",
                "window-status-format", "window-status-current-format"):
        cmds += [["set-option", "-w", "-t", win, key, opts[key]] for win in wins]
    # Pane defaults set by OSC 10/11 survive a style of bg=default. Ask tmux
    # for each client's own palette so its default cells follow live switches.
    palette_cmds = [
        ["set-option", "-w", "-t", win, key, "fg=terminal,bg=terminal"]
        for win in wins or [session]
        for key in ("window-style", "window-active-style")
    ]
    fallbacks = {tuple(cmd): [*cmd[:-1], "bg=default"] for cmd in palette_cmds}
    # Put the palette commands last. If tmux rejects the batch, each command
    # runs on its own and only a rejected palette command uses its fallback.
    _tmux_batch([*cmds, *_follow_hook_cmds(session), *_session_key_cmds(session), *palette_cmds],
                fallbacks=fallbacks)


# Fired whenever a brindle session's active window changes (picking a different
# window with the mouse, `next-window`, ...) or a client switches into it
# (switch-client from elsewhere): both are how the sidebar's home window can
# change, so both relocate it (see agents.sidebar_follow). Session-scoped
# only, like the rest of this function: never -g, so a plain tmux session the
# person opened themselves is never touched.
FOLLOW_HOOKS = ("session-window-changed", "client-session-changed")


def set_follow_hooks(session: str) -> None:
    """``session`` is baked in literally rather than read back from tmux's
    own ``#{hook_session_name}`` format variable: that variable came back
    empty for client-session-changed in testing (with and without -b), while
    a hook set with ``-t <session>`` only ever fires for that session anyway,
    so there's nothing it would tell us that we don't already know. The
    command redirects its own output and always exits 0, so a bug in it can
    never surface as a visible tmux error or message popup."""
    _tmux_batch(_follow_hook_cmds(session))


def _follow_hook_cmds(session: str) -> list[list[str]]:
    from brindle.providers import brindle_invocation

    cmd = " ".join(shlex.quote(a) for a in [*brindle_invocation(), "_sidebar-follow", session])
    shell = f"{cmd} >/dev/null 2>&1 || true"
    return [["set-hook", "-t", session, hook, f"run-shell -b {shlex.quote(shell)}"] for hook in FOLLOW_HOOKS]


SIDEBAR_BOTTOM_LINES = 12


def _sidebar_geometry(position: str, size: int) -> tuple[list[str], str]:
    """split/join-pane flags and the resize-pane flag for a sidebar at
    ``position`` ("left", or "bottom" under the chat, full width)."""
    if position == "bottom":
        return ["-v", "-l", str(min(size, SIDEBAR_BOTTOM_LINES))], "-y"
    return ["-h", "-b", "-l", str(size)], "-x"


def split_left(target: str, cwd: str, command: list[str], env: dict[str, str],
               columns: int = 30, position: str = "left") -> str:
    """Open a narrow pane to the LEFT of ``target`` (or, for ``position``
    "bottom", a short one under it) running ``command``, keeping focus on
    ``target``. Returns the new pane's id."""
    if isinstance(DIALECT, Psmux):
        return DIALECT.open_sidebar(target, cwd, command, env, columns, position)
    env_args = [a for k, v in env.items() for a in ("-e", f"{k}={v}")]
    geometry, axis = _sidebar_geometry(position, columns)
    proc = _tmux(
        "split-window", "-d", *geometry, "-P", "-F", "#{pane_id}",
        "-t", target, "-c", cwd, *env_args, "--", *in_dir(cwd, command),
    )
    pane = proc.stdout.strip()
    size = min(columns, SIDEBAR_BOTTOM_LINES) if position == "bottom" else columns
    _pin_sidebar(target, pane, axis, size)
    return pane


# The window hooks that can hold the sidebar at its size, best first, each with
# the command that wraps the resize. ``window-resized`` is the one made for it,
# but tmux 3.2 (Ubuntu 22.04's) doesn't have it and rejects it as an invalid
# option. There a window's resize fires ``window-layout-changed`` instead. So
# does zooming a pane, and resize-pane unzooms the window, so under that hook
# the sidebar is left alone while the window is zoomed (toggle_sidebar hides it
# that way) and pinned again by the unzoom.
SIDEBAR_PIN_HOOKS = (
    ("window-resized", "{resize}"),
    ("window-layout-changed", "if-shell -F '#{{?window_zoomed_flag,0,1}}' '{resize}'"),
)


def _pin_sidebar(target: str, pane: str, axis: str, size: int) -> None:
    """tmux grows every pane proportionally when a client attaches at a bigger
    size; keep the sidebar ``pane`` at its size whenever ``target``'s window
    is resized, with the first hook this tmux server accepts."""
    resize = f"resize-pane -t {pane} {axis} {size}"
    for hook, command in SIDEBAR_PIN_HOOKS:
        if _tmux("set-hook", "-w", "-t", target, hook, command.format(resize=resize),
                 check=False).returncode == 0:
            return


def _unpin_sidebar(window: str) -> None:
    """Clear the pin from ``window``: the hook _pin_sidebar set there."""
    for hook, _ in SIDEBAR_PIN_HOOKS:
        if _tmux("set-hook", "-w", "-t", window, "-u", hook, check=False).returncode == 0:
            return


# Pane options counting a sidebar's crash restarts (see keep_sidebar_alive).
SIDEBAR_RESTARTS = "@brindle_sidebar_restarts"
SIDEBAR_RESTARTS_SINCE = "@brindle_sidebar_restarts_since"
# Set once the hook has stopped restarting the pane: nothing will revive it.
SIDEBAR_GAVE_UP = "@brindle_sidebar_gave_up"
SIDEBAR_MAX_RESTARTS = 5
SIDEBAR_RESTART_WINDOW = 60


def sidebar_respawn_script(pane: str, cwd: str, env: dict[str, str], log: Path) -> str:
    """The shell script ``pane``'s pane-died hook runs, with the dead
    process's exit status as ``$1``: it runs the sidebar's command again in
    ``pane`` (respawn-pane keeps neither the cwd nor the ``-e`` environment,
    so both are given again) and logs that to ``log``, unless the pane has
    already been restarted SIDEBAR_MAX_RESTARTS times within
    SIDEBAR_RESTART_WINDOW seconds: then it logs that it gives up and leaves
    the dead pane showing its error. It prints nothing and always exits 0,
    whatever fails (the pane already gone, say). Plain sh and tmux, so it still works
    when the engine itself is what fails to start."""
    t = shlex.join([shutil.which(_bin()) or _bin(), *_base()[1:]])
    env_args = [a for k, v in env.items() for a in ("-e", f"{k}={v}")]
    respawn = shlex.join(["respawn-pane", "-t", pane, "-c", cwd, *env_args])
    show = f"{t} show-options -p -q -v -t {shlex.quote(pane)}"
    log_q = shlex.quote(str(log))
    stamp = "$(date '+%Y-%m-%d %H:%M:%S') sidebar exited with status $1"
    # The hook's output and a nonzero exit are shown by tmux in view mode
    # over whatever pane the person is looking at (another session's agent,
    # say), so everything goes to the log and the script always exits 0.
    return f"""exec >>{log_q} 2>&1
now=$(date +%s)
n=$({show} {SIDEBAR_RESTARTS}); since=$({show} {SIDEBAR_RESTARTS_SINCE})
if [ -z "$since" ] || [ $((now - since)) -ge {SIDEBAR_RESTART_WINDOW} ]; then n=0; since=$now; fi
n=${{n:-0}}
if [ "$n" -ge {SIDEBAR_MAX_RESTARTS} ]; then
  {t} set-option -p -t {shlex.quote(pane)} {SIDEBAR_GAVE_UP} 1
  echo "{stamp}; restarted $n times in {SIDEBAR_RESTART_WINDOW}s, leaving it down" >> {log_q}
  exit 0
fi
{t} set-option -p -t {shlex.quote(pane)} {SIDEBAR_RESTARTS} $((n + 1))
{t} set-option -p -t {shlex.quote(pane)} {SIDEBAR_RESTARTS_SINCE} "$since"
echo "{stamp}; restarting it ($((n + 1))/{SIDEBAR_MAX_RESTARTS})" >> {log_q}
{t} {respawn} || echo "{stamp}; restarting it failed"
exit 0
"""


# What a new sidebar pane runs until start_sidebar replaces it: anything
# that waits without exiting.
SIDEBAR_STAND_IN = ["cat"]


def start_sidebar(pane: str, cwd: str, command: list[str], env: dict[str, str], log: Path) -> None:
    """Run the sidebar ``command`` in ``pane`` (opened on SIDEBAR_STAND_IN),
    restarted whenever it exits nonzero (a crash, or an upgrade re-exec into
    a half-installed engine), with no waiting between tries: ``remain-on-exit
    failed`` keeps just that pane around after a failed exit, and a hook on
    just that pane respawns it (see sidebar_respawn_script). Both are set
    before ``command`` starts, so a crash on startup comes back too. A zero
    exit, the person quitting, closes the pane as before. Both are pane
    options, never global ones, so no other pane is touched; they move with
    the pane wherever the sidebar goes."""
    # run-shell expands formats: keep any "#" of ours literal.
    script = sidebar_respawn_script(pane, cwd, env, log).replace("#", "##")
    shell = shlex.join(["/bin/sh", "-c", script, "brindle-sidebar"]) + " #{pane_dead_status}"
    env_args = [a for k, v in env.items() for a in ("-e", f"{k}={v}")]
    _tmux_batch([["set-option", "-p", "-t", pane, "remain-on-exit", "failed"],
                 ["set-hook", "-p", "-t", pane, "pane-died", f"run-shell -b {shlex.quote(shell)}"],
                 ["respawn-pane", "-k", "-t", pane, "-c", cwd, *env_args, "--", *in_dir(cwd, command)]])


def window_alive(target: str, server: object = _THIS_SERVER) -> bool:
    """Whether ``target`` (a pane or window id) is alive. ``server`` names
    another tmux server to ask (a private socket name, or None for the
    default server): an agent's own, when it isn't the one brindle is using."""
    proc = _tmux("display-message", "-p", "-t", target, "#{pane_dead}", check=False, server=server)
    return proc.returncode == 0 and proc.stdout.strip() == "0"


# Pane-level user options brindle sets to say what a pane is: an agent's (its
# id; see agents.AGENT_TAG) or the dashboard's (its session root's id; see
# agents.SIDEBAR_TAG). list_panes reads them along with liveness, in the same
# call, so no caller needs a second one.
AGENT_TAG = "@brindle_agent"
SIDEBAR_TAG = "@brindle_sidebar"
LAUNCHED_TAG = "@brindle_launched"      # on an agent's pane: the launch that finished in it (mark_launched)
PANE_TAGS = (AGENT_TAG, SIDEBAR_TAG)


class PaneSnapshot(dict):
    """list_panes' result: pane (and window) id -> alive, plus ``tags``,
    pane id -> {tag: value} for every live-or-dead pane that carries one of
    PANE_TAGS, and ``server``, the tmux server it was taken from (see
    current_server): it says nothing about panes on any other server.
    ``exits``: dead pane id -> (exit status, signal), each None when tmux
    doesn't give it: a status for a program that exited, a signal (its
    number; see _signal_number) for one a signal killed. ``activity``: pane
    id -> its window's last output (#{window_activity}, epoch seconds), for
    a reader that skips a screen nothing has printed to since its last look;
    a pane missing from it is unknown. ``read_at`` is the monotonic time when
    the read began. ``outcome``: the listing's raw answer (exit status,
    stderr, how many lines, how long it took), None until list_panes reads one."""

    tags: dict[str, dict[str, str]]
    server: str | None
    exits: dict[str, tuple[int | None, int | str | None]]
    activity: dict[str, float]

    def __init__(self, server: str | None = None) -> None:
        super().__init__()
        self.tags = {}
        self.server = server
        self.exits = {}
        self.activity = {}
        self.pane_windows: dict[str, str] = {}
        self.window_processes: dict[str, dict[str, int | None]] = {}
        self.read_at: float | None = None
        self.outcome: dict | None = None

    def window_pids(self, target: str) -> list[int]:
        """Pids in the target's window from a listing with process IDs."""
        processes = self.window_processes.get(self.pane_windows.get(target, target), {})
        if not processes or None in processes.values():
            raise PanesUnknown("tmux did not report all process IDs for an agent window", self.outcome or {})
        return [pid for pid in processes.values() if pid is not None]


class _PaneCache:
    def __init__(self) -> None:
        self.lock = Lock()
        self.snapshot: PaneSnapshot | None = None
        self.at = 0.0


_PANE_CACHES: dict[str | None, _PaneCache] = {}
_PANE_CACHE_SECONDS = 1.0


def shared_panes(server: object = _THIS_SERVER) -> PaneSnapshot:
    """A short-lived per-server snapshot for polling. Treat it as read-only.

    Use list_panes when making a decision that requires a fresh read.
    """
    key = current_server() if server is _THIS_SERVER else cast(str | None, server)
    # A mutation removes the entry without waiting for its reader. A read
    # already in flight then fills only the detached entry.
    entry = _PANE_CACHES.get(key)
    if entry is None:
        entry = _PANE_CACHES.setdefault(key, _PaneCache())
    with entry.lock:
        now = time.monotonic()
        if entry.snapshot is not None and 0 <= now - entry.at < _PANE_CACHE_SECONDS:
            return entry.snapshot
        panes = list_panes() if server is _THIS_SERVER else list_panes(server=key)
        entry.snapshot, entry.at = panes, now
        return panes


def _signal_number(text: str) -> int | str | None:
    """#{pane_dead_signal} as a signal number. tmux names the signal
    (sig2name: sys_signame's "term" on macOS and the BSDs) or, where the
    platform has no names, gives its number. A name Python doesn't know is
    kept as tmux gave it; None when the program wasn't killed by a signal."""
    text = text.strip()
    if not text:
        return None
    if text.isdigit():
        return int(text)
    name = text.upper()
    try:
        return signal.Signals[name if name.startswith("SIG") else f"SIG{name}"].value
    except KeyError:
        return text


@sweep_timing.timed("tmux_panes")
def list_panes(server: object = _THIS_SERVER, *, include_pids: bool = False) -> PaneSnapshot:
    """Every pane's liveness across every session on this server (or on
    ``server``, another one's name, or None for the default server), in one
    call, keyed by pane id (and also by window id, for agents whose stored
    ``tmux_window`` predates pane-id tracking -- a window counts as alive if
    any of its panes are), with each pane's brindle tags (see PANE_TAGS). A
    snapshot with several agents can share this instead of one
    ``display-message`` per agent. Empty (not an error) when there is no
    server running, or tmux isn't installed at all. Any other failure raises
    PanesUnknown, as a hung server raises TmuxTimeout: a listing that failed
    is no verdict on any pane.

    psmux pane ids repeat across sessions, so use these bare ids only where
    they are unique. Within one session, use ``tagged_panes``, and give
    ``pane_session`` and the like a session-qualified target. With
    ``include_pids``, the snapshot can also resolve a target's window pids."""
    result = PaneSnapshot(current_server() if server is _THIS_SERVER else server)  # type: ignore[arg-type]
    columns = ["#{window_id}", "#{pane_id}", "#{pane_dead}", "#{pane_dead_status}",
               "#{pane_dead_signal}", *(f"#{{{k}}}" for k in PANE_TAGS), "#{window_activity}"]
    if include_pids:
        columns.append("#{pane_pid}")
    fmt = "\t".join(columns)
    result.read_at = time.monotonic()
    try:
        proc = _tmux("list-panes", "-a", "-F", fmt, check=False, server=server)
    except TmuxTimeout:
        raise  # a hung server says nothing about its panes: never "all dead"
    except TmuxError:
        return result   # tmux isn't installed: no panes
    stderr = getattr(proc, "stderr", None) or ""
    result.outcome = {"exit": proc.returncode, "stderr": stderr.strip()[:500],
                      "lines": len(proc.stdout.splitlines()),
                      "seconds": round(time.monotonic() - result.read_at, 3)}
    if proc.returncode != 0:
        if _NO_SERVER.search(stderr):
            return result
        raise PanesUnknown(f"tmux list-panes failed, so no pane is known dead or alive: {result.outcome}",
                           result.outcome)
    for line in proc.stdout.splitlines():
        fields = line.split("\t")
        if (len(fields) != len(columns) or fields[2].strip() not in ("0", "1")
                or not re.fullmatch(r"@[0-9]+", fields[0]) or not re.fullmatch(r"%[0-9]+", fields[1])):
            # A partial owner tag would override the database's full pane claim, and a
            # pane listed under no id, or a wrong one, would read as gone.
            raise PanesUnknown(f"incomplete tmux pane listing: {result.outcome}", result.outcome)
        window_id, pane_id, dead, status, sig, *values = fields
        alive = dead.strip() == "0"
        if include_pids:
            pid = values.pop()
            result.pane_windows[pane_id] = window_id
            processes = result.window_processes.setdefault(window_id, {})
            if pid.isascii() and pid.isdecimal() and int(pid) > 0:
                processes[pane_id] = int(pid)
            elif alive:
                processes[pane_id] = None
        result[pane_id] = alive
        result[window_id] = result.get(window_id, False) or alive
        if dead.strip() == "1":
            result.exits[pane_id] = (int(status) if status.strip().isdigit() else None,
                                     _signal_number(sig))
        tags = {k: v for k, v in zip(PANE_TAGS, values) if v}
        if tags:
            result.tags[pane_id] = tags
        if (values[-1].strip().isdigit()
                and not isinstance(DIALECT, Psmux)):    # its window_activity never moves: unknown here (window_activity)
            result.activity[pane_id] = float(values[-1])
    return result


def agent_window_size() -> tuple[int, int] | None:
    """The largest window holding an agent's pane on this server, (columns,
    rows): the size the app or a person's terminal last showed one at, as
    tmux keeps a window at its last client's size. None without one."""
    fmt = "\t".join(["#{window_width}", "#{window_height}", f"#{{{AGENT_TAG}}}"])
    sizes = []
    for line in _tmux("list-panes", "-a", "-F", fmt, check=False).stdout.splitlines():
        width, height, tag = (line.split("\t") + ["", ""])[:3]
        if tag and width.isdigit() and height.isdigit():
            sizes.append((int(width), int(height)))
    return max(sizes, key=lambda s: s[0] * s[1], default=None)


def window_pids(target: str, server: object = _THIS_SERVER) -> list[int]:
    """The process ids of the programs in ``target``'s panes."""
    out = _tmux("list-panes", "-t", target, "-F", "#{pane_pid}", check=False, server=server).stdout
    return [int(p) for p in out.split() if p.isdigit()]


@sweep_timing.timed("tmux_pane_pids")
def pane_pids() -> dict[str, int]:
    """The process id of the program in every pane on this server, by pane
    id, in one call (empty when no server runs)."""
    out = _tmux("list-panes", "-a", "-F", "#{pane_id}\t#{pane_pid}", check=False).stdout
    pids: dict[str, int] = {}
    for line in out.splitlines():
        pane, _, pid = line.partition("\t")
        if pid.isdigit():
            pids[pane] = int(pid)
    return pids


def window_activity(target: str, server: object = _THIS_SERVER) -> float | None:
    """When ``target``'s window last printed anything (epoch seconds), or
    None if tmux can't say."""
    if isinstance(DIALECT, Psmux):
        return DIALECT.activity(target, server)
    proc = _tmux("display-message", "-p", "-t", target, "#{window_activity}", check=False,
                 server=server)
    try:
        return float(proc.stdout.strip())
    except ValueError:
        return None


def kill_window(target: str) -> None:
    _tmux("kill-window", "-t", target, check=False)


def kill_pane(target: str) -> None:
    _tmux("kill-pane", "-t", target, check=False)


def pane_window(pane: str) -> str | None:
    """The id of the window ``pane`` is currently in, or None if it's gone."""
    proc = _tmux("display-message", "-p", "-t", pane, "#{window_id}", check=False)
    if proc.returncode != 0:
        return None
    return proc.stdout.strip() or None


def pane_window_tag(pane: str, key: str) -> tuple[str | None, str | None]:
    """Read a pane's window id and user option together in one tmux call."""
    proc = _tmux("display-message", "-p", "-t", pane,
                 f"#{{window_id}}\t#{{{key}}}", check=False)
    if proc.returncode != 0:
        return None, None
    fields = proc.stdout.rstrip("\n").split("\t", 1)
    if len(fields) != 2:
        return fields[0] or None, None
    return fields[0] or None, fields[1] or None


def pane_session(pane: str, server: object = _THIS_SERVER) -> str | None:
    """The name of the session ``pane`` is currently in, or None if it's gone.
    ``server`` as for capture."""
    proc = _tmux("display-message", "-p", "-t", pane, "#{session_name}", check=False,
                 server=server)
    if proc.returncode != 0:
        return None
    return proc.stdout.strip() or None


def session_attached(session: str) -> bool:
    """Whether any client is attached to ``session`` (someone is looking at
    it). False for a session that doesn't exist."""
    # "=name:" (exact session, its current window): tmux 3.7's display-message
    # prints nothing for a bare "=name", which read as "nobody's attached" and
    # let the sidebar follow any worker session that changed windows.
    proc = _tmux("display-message", "-p", "-t", f"={session}:", "#{session_attached}", check=False)
    if proc.returncode != 0:
        return False
    return proc.stdout.strip() not in ("", "0")


def client_activity(session: str) -> float | None:
    """When a client attached to ``session`` last had input (epoch seconds,
    the latest across its clients), or None with no client attached."""
    proc = _tmux("list-clients", "-t", f"={session}", "-F", "#{client_activity}", check=False)
    if proc.returncode != 0:
        return None
    times = [float(t) for t in proc.stdout.split() if t.isdigit()]
    if times and isinstance(DIALECT, Psmux):
        times += DIALECT.view_typed("-s", "-t", f"={session}")
    return max(times) if times else None


def last_input(*, typed: bool = False) -> float | None:
    """When anyone last typed in any brindle session: the latest input of any
    client attached to brindle's server, or None with nobody attached.
    ``typed``: a person's input only. The app attaches its views by itself,
    and its terminal answers a program's requests by itself, so nothing of
    those views counts: the app says itself when the person uses it. A
    terminal is attached by a person."""
    proc = _tmux("list-clients", "-F", "#{client_activity}\t#{client_control_mode}\t#{session_name}", check=False)
    if proc.returncode != 0:
        return None
    rows = [row for row in (line.split("\t", 2) for line in proc.stdout.splitlines())
            if len(row) == 3 and row[0].isdigit()]
    times = [float(at) for at, control, session in rows if not (typed and DIALECT.is_app_view(control, session))]
    if rows and not typed and isinstance(DIALECT, Psmux):
        times += DIALECT.view_typed("-a")
    return max(times) if times else None


def pane_input(pane: str, server: object = _THIS_SERVER) -> float | None:
    """When a client showing ``pane`` (its session's active pane) last had
    input: the person's keys reach tmux before the program in the pane has
    drawn them. Epoch seconds, the latest across those clients; None when no
    client shows it. Raises TmuxError when the server can't be asked.
    ``server`` as for capture."""
    proc = _tmux("list-clients", "-F", "#{pane_id}\t#{client_activity}", check=False, server=server)
    if proc.returncode != 0:
        if _NO_SERVER.search(proc.stderr):
            return None
        raise TmuxError(f"tmux list-clients: {proc.stderr.strip()}")
    rows = (line.split("\t") for line in proc.stdout.splitlines())
    times = [float(row[1]) for row in rows if len(row) == 2 and row[0] == pane and row[1].isdigit()]
    if isinstance(DIALECT, Psmux):
        # A view isn't among these clients: it can show a window that isn't its session's active one.
        typed = _tmux("display-message", "-p", "-t", pane, f"#{{pane_id}}\t#{{{DIALECT.TYPED}}}", server=server)
        at, _, when = typed.stdout.strip().partition("\t")
        if at == pane and when.isdigit():      # a pane that is gone raised above (Psmux._asked)
            times.append(float(when))
    return max(times) if times else None


def display_width(text: str) -> int:
    """Count the terminal columns of a line of plain text."""
    return sum(0 if combining(char) else 2 if east_asian_width(char) in "WF" else 1 for char in text)


def cursor(pane: str, server: object = _THIS_SERVER) -> tuple[int, int] | None:
    """The column and row of ``pane``'s cursor on its visible screen, or None
    when tmux doesn't say. ``server`` as for capture."""
    at = _tmux("display-message", "-p", "-t", pane, "#{cursor_x}\t#{cursor_y}", server=server).stdout.split()
    return (int(at[0]), int(at[1])) if len(at) == 2 and all(n.isdigit() for n in at) else None


def current_session() -> str | None:
    """The tmux session this process runs in (from its pane), or None."""
    pane = DIALECT.own_pane()
    if not pane:
        return None
    return pane_session(pane)


def active_window(session: str) -> str | None:
    """The id of ``session``'s currently active window, or None if the
    session doesn't exist."""
    target = session if session.startswith("=") else f"={session}:"
    proc = _tmux("display-message", "-p", "-t", target, "#{window_id}", check=False)
    if proc.returncode != 0:
        return None
    return proc.stdout.strip() or None


def set_pane_tag(pane: str, key: str, value: str) -> None:
    _tmux("set-option", "-p", "-t", pane, key, value, check=False)


def get_pane_tag(pane: str, key: str) -> str | None:
    """The pane-level user option ``key``, or None if unset or ``pane`` is
    gone. Pane ids (``%N``) are a per-server counter that restarts at 0 after
    a tmux server restart, so an id from a stale DB row can silently mean a
    completely different, unrelated pane; tagging the pane at creation with
    an id of ours (see agents.SIDEBAR_TAG) lets callers tell the two apart."""
    proc = _tmux("show-options", "-p", "-q", "-t", pane, "-v", key, check=False)
    if proc.returncode != 0:
        return None
    return proc.stdout.strip() or None


def tagged_panes(session: str, key: str) -> list[tuple[str, str, bool, str]]:
    """(pane id, window name, alive, value) of each pane of ``session`` that
    sets the pane-level user option ``key``; empty when there is no such session."""
    fmt = f"#{{pane_id}}\t#{{window_name}}\t#{{pane_dead}}\t#{{{key}}}"
    proc = _tmux("list-panes", "-s", "-t", f"={session}", "-F", fmt, check=False)
    if proc.returncode != 0:
        return []
    out = []
    for line in proc.stdout.splitlines():
        pane, name, dead, tag = (line.split("\t") + ["", "", ""])[:4]
        if tag:
            out.append((pane, name, dead.strip() == "0", tag))
    return out


def agent_pane_in_window(window: str, sidebar: str | None) -> str | None:
    """The pane to anchor the sidebar beside in ``window``: its active pane,
    or (if that's the sidebar itself) any other pane there. None if the
    sidebar is the only pane (never join it onto itself)."""
    proc = _tmux("display-message", "-p", "-t", window, "#{pane_id}", check=False)
    active = proc.stdout.strip() if proc.returncode == 0 else None
    if active and active != sidebar:
        return active
    panes = _tmux("list-panes", "-t", window, "-F", "#{pane_id}", check=False).stdout.split()
    others = [p for p in panes if p != sidebar]
    return others[0] if others else None


def move_pane(pane: str, target: str, columns: int = 30, position: str = "left") -> None:
    """Relocate ``pane`` (e.g. the sidebar) to sit at the left of ``target``'s
    window, keeping focus on whatever's already active there. Re-points the
    window-resize pin (see split_left) at the new window and clears it from
    the old one, so a resize never tries to resize a pane that's moved on.
    If ``pane`` is the only pane left in its window (whatever it sat beside
    has exited), that window closes behind it: the pane itself moves and
    keeps running, and a window holding nothing but the sidebar is no use to
    anyone. Refusing instead would strand the sidebar there, out of sight."""
    spawn.begin_write()     # the move and its hooks run to their end, client or not
    if isinstance(DIALECT, Psmux):
        return DIALECT.place_sidebar(pane, target, columns, position)
    old_window = pane_window(pane)
    geometry, axis = _sidebar_geometry(position, columns)
    _tmux("join-pane", "-d", *geometry, "-s", pane, "-t", target, check=False)
    if old_window and old_window != pane_window(pane):
        _unpin_sidebar(old_window)
    size = min(columns, SIDEBAR_BOTTOM_LINES) if position == "bottom" else columns
    _pin_sidebar(target, pane, axis, size)


@dataclass(frozen=True)
class SidebarPlace:
    """Where a sidebar's pane is (its session, window and that window's size), whether that
    window is zoomed, and which window of the session is the active one. ``windows``: the
    window of each pane in the session."""
    session: str
    window: str
    size: str
    zoomed: bool
    active: str
    windows: dict[str, str]


def sidebar_place(pane: str) -> SidebarPlace | None:
    """``pane``'s place, from one listing of its session. None when it can't be told."""
    fmt = "\t".join(f"#{{{f}}}" for f in ("pane_id", "window_id", "window_active", "window_zoomed_flag",
                                         "window_width", "window_height", "session_name"))
    proc = _tmux("list-panes", "-s", "-t", pane, "-F", fmt, check=False)
    rows = [r for line in proc.stdout.splitlines() if len(r := line.split("\t", 6)) == 7] if proc.returncode == 0 else []
    active = next((r[1] for r in rows if r[2] == "1"), None)
    own = next((r for r in rows if r[0] == pane), None)
    if active is None or own is None:
        return None
    return SidebarPlace(own[6], own[1], f"{own[4]}x{own[5]}", own[3] == "1", active, {r[0]: r[1] for r in rows})


def window_zoomed(window: str) -> bool:
    zoomed = _tmux("display-message", "-p", "-t", window, "#{window_zoomed_flag}", check=False)
    return zoomed.stdout.strip() == "1"


def unzoom(window: str) -> None:
    if window_zoomed(window):
        _tmux("resize-pane", "-Z", "-t", window, check=False)


def toggle_sidebar(pane: str) -> None:
    """Hide or show the sidebar ``pane`` without ending it: zoom the chat
    beside it (the sidebar keeps running, unseen), or unzoom. Same as the
    ``prefix S`` binding (see bind_session_keys)."""
    window = pane_window(pane)
    if not window:
        return
    zoomed = _tmux("display-message", "-p", "-t", window, "#{window_zoomed_flag}", check=False)
    if zoomed.stdout.strip() != "1":
        beside = f"{window}.+"
        if isinstance(DIALECT, Psmux):      # its ids are translated only as a whole target
            if (chat := agent_pane_in_window(window, pane)) is None:
                return
            beside = chat
        _tmux("select-pane", "-t", beside, check=False)  # off the sidebar
    _tmux("resize-pane", "-Z", "-t", window, check=False)


def clipboard_command() -> str | None:
    """The tool that puts stdin on the system clipboard, if there is one."""
    if shutil.which("pbcopy"):
        return "pbcopy"
    if os.environ.get("WAYLAND_DISPLAY") and shutil.which("wl-copy"):
        return "wl-copy"
    if shutil.which("xclip"):
        return "xclip -selection clipboard -i"
    if shutil.which("wl-copy"):
        return "wl-copy"
    return None


# Whether the key-pressing window holds a sidebar pane. tmux expands formats in
# an if-shell command before running it, so the inner one is escaped (##) to
# reach `list-panes` intact and be read per pane; the window is named by id
# (expanded to the key-pressing window) rather than left to the shell's context.
HAS_SIDEBAR_SHELL = "tmux list-panes -t '#{window_id}' -F '##{@brindle_sidebar}' | grep -q ."


# A brindle chat pane (an agent's, not the sidebar's), for the mouse bindings
# below: ``@brindle`` is the session option bind_session_keys sets, and the
# sidebar's pane carries SIDEBAR_TAG. Evaluated with ``if-shell -F -t =``, so
# it reads the pane under the mouse, not the active one.
CHAT_PANE = "#{&&:#{@brindle},#{!:#{@brindle_sidebar}}}"

# Mirrors tmux 3.x's own root-table mouse bindings: the fallback that keeps
# every non-brindle pane (and the sidebar) on tmux's default behaviour. Each
# hands the event to the program when it tracks the mouse itself
# (``mouse_any_flag``), and selects text in copy mode otherwise.
_DEFAULT_MOUSE = {
    "MouseDown1Pane": "select-pane -t = ; send-keys -M",
    "MouseDrag1Pane": ('if-shell -F "#{||:#{pane_in_mode},#{mouse_any_flag}}" '
                       '{ send-keys -M } { copy-mode -M }'),
    "DoubleClick1Pane": ('select-pane -t = ; if-shell -F "#{||:#{pane_in_mode},#{mouse_any_flag}}" '
                         '{ send-keys -M } { copy-mode -H ; send-keys -X select-word ; '
                         'run-shell -d 0.3 ; send-keys -X copy-pipe-and-cancel }'),
    "TripleClick1Pane": ('select-pane -t = ; if-shell -F "#{||:#{pane_in_mode},#{mouse_any_flag}}" '
                         '{ send-keys -M } { copy-mode -H ; send-keys -X select-line ; '
                         'run-shell -d 0.3 ; send-keys -X copy-pipe-and-cancel }'),
    # Unbound in tmux, which then passes the release straight to a program
    # that tracks the mouse (and drops it otherwise): the same, spelled out.
    "MouseUp1Pane": "send-keys -M",
}


# Said once a selection is on the clipboard. Selecting is copying in a chat
# pane: the release (or a double or triple click) pipes the text to the
# clipboard tool, so Cmd+C is not needed, and in Apple Terminal it can't do
# anything anyway (it copies only Terminal's own selection, which a pane that
# tracks the mouse never has). The highlight is gone once tmux has copied, so
# without this the copy looked like it had failed.
COPIED_NOTICE = 'display-message -d 1500 "copied to the clipboard"'


def chat_mouse_bindings(clip: str | None) -> dict[str, str]:
    """What the mouse does in a brindle chat pane, by key: tmux keeps it.

    Claude Code (2.1.29x, fullscreen TUI) asks the terminal for mouse
    tracking, and with ``mouse on`` tmux obliges: every click and drag is
    forwarded to it and none reaches tmux. That lost brindle's drag-to-copy
    (the selection never happened), and a click can land Claude Code's
    focus in a widget that then swallows keys: its Settings dialog (what
    /usage and /config open) has a filter box in which Esc only clears the
    text and never closes the dialog, so the "panel" looks frozen. So in a
    chat pane a press just focuses the pane (and the release goes nowhere:
    tmux would otherwise still pass it on), a drag selects in copy mode
    (and MouseDragEnd1Pane copies it to the clipboard), and a double or
    triple click copies the word or line. The wheel isn't touched: a
    fullscreen chat scrolls its own transcript with it. The sidebar and
    any other pane keep tmux's defaults."""
    pipe = f"send-keys -X copy-pipe-and-cancel {shlex.quote(clip)}" if clip else "send-keys -X copy-pipe-and-cancel"
    if clip:
        pipe += f" ; {COPIED_NOTICE}"
    return {
        "MouseDown1Pane": "select-pane -t =",
        "MouseUp1Pane": "",
        "MouseDrag1Pane": "if-shell -F -t = '#{pane_in_mode}' 'send-keys -M' 'copy-mode -M'",
        "DoubleClick1Pane": f"select-pane -t = ; copy-mode -H ; send-keys -X select-word ; run-shell -d 0.3 ; {pipe}",
        "TripleClick1Pane": f"select-pane -t = ; copy-mode -H ; send-keys -X select-line ; run-shell -d 0.3 ; {pipe}",
    }


def bind_session_keys(session: str) -> None:
    """Chat-friendly mouse selection and the sidebar toggle. Key tables are
    server-wide in tmux, so every binding is guarded on the ``@brindle`` session
    option set here and falls back to tmux's own default for any other
    session: only brindle's sessions behave differently."""
    _tmux_batch(_session_key_cmds(session))


def _session_key_cmds(session: str) -> list[list[str]]:
    cmds = [["set-option", "-t", session, "@brindle", "1"]]
    clip = clipboard_command()
    for table in ("copy-mode", "copy-mode-vi"):
        default = "send-keys -X copy-pipe-and-cancel"
        ours = f"send-keys -X copy-pipe-and-cancel {shlex.quote(clip)} ; {COPIED_NOTICE}" if clip else default
        cmds.append(["bind-key", "-T", table, "MouseDragEnd1Pane",
                     "if-shell", "-F", "#{@brindle}", ours, default])
        # A drag that ends outside the pane (or any other way tmux misses the
        # release) leaves a chat pane in copy mode, where C-c only cancels the
        # mode: the chat never saw it, so Ctrl+C looked dead. In a chat pane
        # it leaves copy mode and passes the key on, as the person meant it.
        cmds.append(["bind-key", "-T", table, "C-c", "if-shell", "-F", CHAT_PANE,
                     "send-keys -X cancel ; send-keys C-c", "send-keys -X cancel"])
    # The mouse stays tmux's in a chat pane (see chat_mouse_bindings), even
    # when the chat asks to track it.
    for key, ours in chat_mouse_bindings(clip).items():
        cmds.append(["bind-key", "-T", "root", key,
                     "if-shell", "-F", "-t", "=", CHAT_PANE, ours, _DEFAULT_MOUSE[key]])
    # prefix S: hide/show the sidebar (unbound in stock tmux); if this window
    # has none (it lives in another session), pull it here instead.
    from brindle.providers import brindle_invocation

    pull = " ".join(shlex.quote(a) for a in [*brindle_invocation(), "sidebar", "--session", "#{session_name}"])
    pull = f"run-shell -b {shlex.quote(pull + ' >/dev/null 2>&1 || true')}"
    hide = "if-shell -F '#{@brindle_sidebar}' 'select-pane -t :.+'; resize-pane -Z"
    has_sidebar = HAS_SIDEBAR_SHELL
    unzoomed = f"if-shell {shlex.quote(has_sidebar)} {shlex.quote(hide)} {shlex.quote(pull)}"
    toggle = f"if-shell -F '#{{window_zoomed_flag}}' 'resize-pane -Z' {shlex.quote(unzoomed)}"
    cmds.append(["bind-key", "S", "if-shell", "-F", "#{@brindle}", toggle, ""])
    return cmds


# The default server's socket name: the one `tmux` without -L uses. It holds
# the person's own sessions and every brindle session started without a
# private socket, so nothing in brindle may stop it or remove its socket.
DEFAULT_SOCKET = "default"


def _ours(server: str | None) -> str:
    """``server`` as a private server brindle may stop, or TmuxError."""
    if not server or server == DEFAULT_SOCKET:
        raise TmuxError("refusing to stop the default tmux server: it holds sessions that "
                        "aren't brindle's to end (only a private -L server, such as a test "
                        "run's, is)")
    return server


def kill_server() -> None:
    """Stop the private tmux server brindle is using (BRINDLE_TMUX_SOCKET: a
    test run's, a demo recording's) and remove its socket. Never the default
    server: TmuxError when no private socket is selected."""
    sock = _ours(current_server())
    _tmux("kill-server", check=False)
    # tmux leaves a killed server's socket file behind; a private server's
    # is ours to tidy.
    remove_socket(sock)


def socket_dir() -> Path:
    """Where tmux keeps its named sockets (``tmux -L <name>``). OSError on
    Windows, where psmux keeps no socket files (``Psmux`` answers instead)."""
    if not hasattr(os, "getuid"):
        raise OSError("Windows has no tmux socket directory")
    return Path(os.environ.get("TMUX_TMPDIR") or "/tmp") / f"tmux-{os.getuid()}"


def abandoned(name: str) -> bool:
    """Whether nothing serves the named server's socket: it is gone, no
    socket, or a connection to it is refused. Anything else is no proof: a
    failed tmux command, or a process that may not look (a sandbox:
    "Operation not permitted", on the connection or the file's metadata),
    can't tell, and deleting a live server's socket leaves the server
    running unreachable, while the next tmux call starts a second one."""
    import errno
    import socket
    import stat

    if isinstance(DIALECT, Psmux):
        return DIALECT.abandoned(name)
    path = socket_dir() / name
    try:
        if not stat.S_ISSOCK(os.stat(path).st_mode):
            return True
    except FileNotFoundError:
        return True
    except OSError:
        return False
    with socket.socket(socket.AF_UNIX) as s:
        try:
            s.connect(str(path))
        except OSError as e:
            return e.errno == errno.ECONNREFUSED
    return False


def remove_socket(name: str) -> None:
    """Remove a private server's socket file (never the default server's)."""
    if not name or name == DEFAULT_SOCKET:
        return
    if isinstance(DIALECT, Psmux):
        return DIALECT.forget_server(name)
    try:
        (socket_dir() / name).unlink()
    except OSError:
        pass


def end_spares() -> int:
    """End the spare servers an older build's psmux left on the server brindle
    uses (Psmux.end_spares); tmux has none. Returns how many processes ended."""
    return DIALECT.end_spares(current_server()) if isinstance(DIALECT, Psmux) else 0


def other_servers(prefix: str = "brindle-") -> list[str]:
    """Names of the named tmux servers (sockets) starting with ``prefix``,
    other than the one brindle is using, live or not."""
    try:
        found = DIALECT.servers() if isinstance(DIALECT, Psmux) else (p.name for p in socket_dir().iterdir())
        names = [n for n in found if n.startswith(prefix)]
    except OSError:
        return []
    return sorted(n for n in names if n != os.environ.get("BRINDLE_TMUX_SOCKET"))


def _on(server: str, *args: str) -> subprocess.CompletedProcess:
    return DIALECT.run(_argv(server), args)


def server_homes(server: str) -> list[str | None] | None:
    """The BRINDLE_HOME of each session on the named ``server`` (None for a
    session without one), or None when no server is listening there. A
    server that is listening but not answering raises TmuxTimeout: it is
    not "nothing listening", and its socket must stay."""
    if not shutil.which(_bin()):
        return None
    proc = _on(server, "list-sessions", "-F", "#{session_name}")
    if proc.returncode != 0:
        return None
    homes: list[str | None] = []
    for name in proc.stdout.split():
        env = _on(server, "show-environment", "-t", f"={name}", "BRINDLE_HOME").stdout.strip()
        home = env.partition("=")[2] if env.startswith("BRINDLE_HOME=") else ""
        homes.append(home or None)
    return homes


def reap_server(server: str) -> None:
    """Stop the named private ``server`` (if it's running) and remove its
    socket. Never the default server (TmuxError)."""
    server = _ours(server)
    if shutil.which(_bin()):
        _on(server, "kill-server")
    remove_socket(server)


@sweep_timing.timed("tmux_sessions")
def list_sessions() -> list[tuple[str, bool]]:
    """``(name, attached)`` for every session on brindle's server; empty when
    there is no server (a hung one raises TmuxTimeout instead)."""
    try:
        proc = _tmux("list-sessions", "-F", "#{session_name} #{session_attached}", check=False)
    except TmuxTimeout:
        raise
    except TmuxError:
        return []
    if proc.returncode != 0:
        return []
    out = []
    for line in proc.stdout.splitlines():
        name, _, attached = line.rpartition(" ")
        out.append((name, attached.strip() not in ("", "0")))
    return out


def session_pane_ids(session: str) -> list[str]:
    proc = _tmux("list-panes", "-s", "-t", f"={session}", "-F", "#{pane_id}", check=False)
    return proc.stdout.split() if proc.returncode == 0 else []


@dataclass(frozen=True)
class Place:
    window: str     # its window's id
    session: str
    name: str       # its window's name


@sweep_timing.timed("tmux_pane_places")
def pane_places() -> dict[str, Place]:
    """Where every pane on this server is, by pane id, in one call: empty
    when no server runs. Raises TmuxTimeout when the server doesn't answer."""
    proc = _tmux("list-panes", "-a", "-F", "#{pane_id}\t#{window_id}\t#{session_name}\t#{window_name}",
                 check=False)
    places = {}
    for line in proc.stdout.splitlines() if proc.returncode == 0 else []:
        pane, window, session, name = (line.split("\t", 3) + ["", "", ""])[:4]
        places[pane] = Place(window, session, name)
    return places


def close(panes: Iterable[str] = (), windows: Iterable[str] = (), sessions: Iterable[str] = ()) -> None:
    """Kill ``panes``, then ``windows``, then the sessions named ``sessions``,
    in one tmux command (_tmux_batch: best effort)."""
    _tmux_batch([*(["kill-pane", "-t", p] for p in panes), *(["kill-window", "-t", w] for w in windows),
                 *(["kill-session", "-t", f"={s}"] for s in sessions)])


def session_panes(session: str) -> list[tuple[int, str]]:
    """``(pid, current folder)`` of every pane of ``session``; the folder is
    empty when tmux can't say (the process's folder was deleted, say)."""
    proc = _tmux("list-panes", "-s", "-t", f"={session}", "-F",
                 "#{pane_pid}\t#{pane_current_path}", check=False)
    if proc.returncode != 0:
        return []
    out = []
    for line in proc.stdout.splitlines():
        pid, _, path = line.partition("\t")
        if pid.isdigit():
            out.append((int(pid), path.strip()))
    return out


@dataclass
class PaneInfo:
    id: str
    pid: int             # 0: a dead pane tmux gives none (strict listings only), so no process to signal
    path: str            # its current folder; '' when tmux can't say (deleted, dead)
    command: str         # what runs in it now
    dead: bool
    start: str           # the command it was started with
    activity: float      # its window's last output (epoch seconds)

    def idle(self) -> bool:
        """Dead, a bare shell, or a brindle sidebar (see session_idle)."""
        return (self.dead or "watch --sidebar" in self.start
                or self.command.lstrip("-") in SHELLS | DIALECT.shells)


@dataclass
class SessionInfo:
    name: str
    attached: bool
    created: float
    activity: float      # the last input any client gave it (tmux's session_activity)
    home: str | None     # its BRINDLE_HOME, None if it has none
    panes: list[PaneInfo]

    def idle(self) -> bool:
        return all(p.idle() for p in self.panes)


_INFO_FORMAT = "\t".join([
    "#{session_name}", "#{session_attached}", "#{session_created}", "#{session_activity}",
    "#{pane_id}", "#{pane_pid}", "#{pane_dead}", "#{window_activity}", "#{pane_current_command}",
    "#{pane_current_path}", "#{pane_start_command}"])


def session_infos(prefix: str = "brindle_", fresh: bool = False, *, strict: bool = False) -> list[SessionInfo]:
    """Every session on brindle's server whose name starts with ``prefix``,
    with its panes, in one listing (plus one environment read each, then
    remembered: ``fresh`` reads them again, for a check just before a session
    is stopped, as another process may have given it to another home). Empty
    with no server; a hung one raises TmuxTimeout. With ``strict``, other
    listing failures raise TmuxError instead of hiding potentially live panes."""
    try:
        proc = _tmux("list-panes", "-a", "-F", _INFO_FORMAT, check=False)
    except TmuxTimeout:
        raise
    except TmuxError:
        if strict:
            raise
        return []
    if proc.returncode != 0:
        if strict and (proc.stdout.strip() or not _NO_SERVER.search(proc.stderr or "")):
            raise TmuxError(f"tmux list-panes: {(proc.stderr or '').strip()}")
        return []
    if strict and not proc.stdout.strip():
        raise TmuxError("tmux listed no panes")
    found: dict[str, SessionInfo] = {}

    def num(text: str) -> float:
        return float(text) if text.strip().isdigit() else 0.0

    for line in proc.stdout.splitlines():
        parts = line.split("\t", 10)
        # tmux gives a dead pane no pid (and no path).
        if strict and (len(parts) < 11 or not parts[0] or not parts[4]
                       or not (parts[5].isdigit() or (not parts[5] and parts[6] == "1"))
                       or parts[6] not in ("0", "1") or not parts[1].isdigit()):
            raise TmuxError("Incomplete tmux pane listing")
        if len(parts) < 11 or not parts[0].startswith(prefix):
            continue
        name, attached, created, activity, pane, pid, dead, wact, cmd, path, start = parts
        s = found.get(name)
        if s is None:
            s = found[name] = SessionInfo(name, attached.strip() not in ("", "0"), num(created),
                                          num(activity), None, [])
        # A pid-less dead pane is left out of an ordinary listing: idle-terminal
        # cleanup leaves alone any session it sees a dead pane in.
        if pid.isdigit() or (strict and not pid and dead == "1"):
            s.panes.append(PaneInfo(pane, int(pid or 0), path.strip(), cmd.strip(), dead == "1",
                                    start, num(wact)))
    if isinstance(DIALECT, Psmux):
        DIALECT.settle_activity(found.values())
    server = current_server()
    for s in found.values():
        key = (server, s.name, s.created)
        if key in _SESSION_HOMES and not fresh:
            s.home = _SESSION_HOMES[key]
            continue
        env = _tmux("show-environment", "-t", f"={s.name}", "BRINDLE_HOME", check=False).stdout.strip()
        s.home = (env.partition("=")[2] if env.startswith("BRINDLE_HOME=") else "") or None
        _SESSION_HOMES[key] = s.home
    for key in [k for k in _SESSION_HOMES if k[0] == server and k[1] not in found]:
        del _SESSION_HOMES[key]
    return list(found.values())


# Each session's BRINDLE_HOME as session_infos read it, by (server, name, created):
# set when brindle creates the session, so read once (the cull lists sessions every minute).
_SESSION_HOMES: dict[tuple[str | None, str, float], str | None] = {}


SHELLS = {"sh", "bash", "zsh", "fish", "dash", "ksh", "tcsh", "csh", "nu"}


def session_idle(session: str) -> bool:
    """Whether every pane of ``session`` is dead, an idle shell, or a brindle
    sidebar: nothing the person started (a dev server, an editor) runs in it."""
    proc = _tmux("list-panes", "-s", "-t", f"={session}", "-F",
                 "#{pane_dead}\t#{pane_current_command}\t#{pane_start_command}", check=False)
    if proc.returncode != 0:
        return False
    for line in proc.stdout.splitlines():
        dead, _, rest = line.partition("\t")
        current, _, start = rest.partition("\t")
        if dead == "1" or "watch --sidebar" in start:
            continue
        if current.lstrip("-") not in SHELLS | DIALECT.shells:
            return False
    return True


def kill_session(session: str) -> None:
    _tmux("kill-session", "-t", f"={session}", check=False)


def capture(target: str, lines: int = 200, escapes: bool = False,
            server: object = _THIS_SERVER, join: bool = True) -> str:
    """``escapes`` includes SGR colour/attribute codes (capture-pane -e):
    needed to tell styled placeholder text apart from something typed.
    ``join`` glues wrapped lines back together (-J); False keeps one line
    per screen row, for a caller that redraws rows in place.
    ``server``: the tmux server ``target`` is on, when it isn't the one
    brindle is using (an agent's own; see agents.server_of)."""
    flags = (["-J"] if join else []) + (["-e"] if escapes else [])
    text = _tmux("capture-pane", "-p", *flags, "-t", target, "-S", f"-{lines}",
                 server=server).stdout
    if join and isinstance(DIALECT, Psmux):
        width = _tmux("display-message", "-p", "-t", target, "#{pane_width}", server=server).stdout.strip()
        # A pane that has gone since raised, as it does on tmux. With no width
        # there is no wrapping to undo, so the rows stay as captured.
        return DIALECT.join(text, int(width)) if width.isdigit() else text
    return text


def paste(target: str, text: str, submit: bool = True, lead: str | None = None,
          server: object = _THIS_SERVER, authorize: Callable[[], None] | None = None,
          debounce: Callable[[], None] | None = None,
          progress: Callable[[str], None] | None = None, resume: str | None = None,
          before_write: Callable[[], Callable[[], None] | None] | None = None) -> None:
    """Paste ``text`` as one bracketed paste (so newlines don't submit early),
    then press Enter. ``lead``, a single line, is typed before it instead of
    pasted: agent CLIs treat pasted text as untrusted content, and typed
    text as the person's own words, so the lead is what vouches for it.
    ``server`` as for capture. ``authorize`` is checked at each external write,
    after preparation: buffer loading or a preceding command may have blocked
    across an identity change. ``progress`` records completed writes durably;
    ``resume`` skips a lead or body already verified in the same composer.
    ``before_write`` runs once, before the first command that writes into the
    pane (loading the buffer writes nothing there), and that command's
    ``authorize`` after it, so whatever changed while it ran is seen: a failure
    before it reached nobody. What it returns, if anything, is run when that
    authorization then refuses the write, which never started."""
    options = {"authorize": authorize} if authorize is not None else {}
    if before_write is not None:
        unwritten = [True]

        def first_write() -> None:
            undo = before_write() if unwritten[0] else None
            try:
                if authorize is not None:
                    authorize()
            except BaseException:
                if undo is not None:
                    undo()
                raise
            unwritten[0] = False

        writes = {"authorize": first_write}
    else:
        writes = options
    buf = f"brindle-{uuid.uuid4().hex[:8]}"
    try:
        if resume != "body":
            _tmux("load-buffer", *DIALECT.buffer_target(target), "-b", buf, "-", input=text, server=server, **options)
            if lead and resume != "lead":
                _tmux("send-keys", "-t", target, "-l", lead.replace("\n", " ") + " ", server=server, **writes)
                if progress is not None:
                    progress("lead")
            _tmux("paste-buffer", "-p", "-d", "-b", buf, "-t", target, server=server, **writes)
            if progress is not None:
                progress("body")
    except BaseException:
        # Discard a prepared buffer even when authorization was revoked. This
        # is cleanup only: it must never type into the now-locked pane.
        try:
            _tmux("delete-buffer", *DIALECT.buffer_target(target), "-b", buf, server=server, check=False)
        except (TmuxError, OSError):
            pass  # retain the original failure, so the caller releases its claim
        raise
    if submit and debounce is not None:
        debounce()
    if submit and debounce is None:
        # TUIs debounce paste events; Enter too soon gets folded into the paste.
        time.sleep(0.3)
    if submit:
        _tmux("send-keys", "-t", target, "Enter", server=server, **writes)
        if progress is not None:
            progress("submitted")


def send_keys(target: str, *keys: str, server: object = _THIS_SERVER,
              authorize: Callable[[], None] | None = None) -> None:
    """``server`` as for capture; ``authorize`` as for paste."""
    options = {"authorize": authorize} if authorize is not None else {}
    _tmux("send-keys", "-t", target, *keys, server=server, **options)


def owned_by(agent: str) -> str:
    """A tmux format true for a live pane tagged as ``agent``'s own (AGENT_TAG,
    which a pane sets on itself as it starts). A pane id reused after a tmux
    restart, by another agent or by an untagged shell, is false."""
    return f"#{{&&:#{{==:#{{{AGENT_TAG}}},{agent}}},#{{==:#{{pane_dead}},0}}}}"


def send_keys_to_agent(pane: str, agent: str, *keys: str, server: object = _THIS_SERVER) -> bool:
    """Send ``keys`` after checking that ``pane`` is live and tagged for ``agent``.
    tmux checks and sends in one command."""
    if isinstance(DIALECT, Psmux):
        return False   # psmux splits the check from the send
    if not re.fullmatch(r"%\d+", pane) or not re.fullmatch(r"[\w.-]+", agent):
        return False
    sent = f"brindle-sent-{agent}"
    then = f"{shlex.join(['send-keys', '-t', pane, *keys])} ; {shlex.join(['display-message', '-p', sent])}"
    proc = _tmux("if-shell", "-F", "-t", pane, owned_by(agent), then, server=server)
    return proc.stdout.strip() == sent


# What tmux says when no server listens on the socket (it is missing, or
# stale): older tmux names the errno. Any other "error connecting to" (a
# socket it may not open) says nothing about the server's windows.
_NO_SERVER = re.compile(r"no server running|error connecting to .*\((No such file or directory|Connection refused)\)")


@sweep_timing.timed("tmux_tagged_panes")
def tagged_pane_ids(keys: Iterable[str], server: object = _THIS_SERVER) -> list[str]:
    """Every pane on ``server`` (as for capture) that sets one of the pane
    options ``keys``; empty when no server runs there. Raises TmuxError when
    the server can't be asked, so an answer it never gave isn't read as "none"."""
    keys = list(keys)
    fmt = "\t".join(["#{pane_id}", *(f"#{{{k}}}" for k in keys)])
    proc = _tmux("list-panes", "-a", "-F", fmt, check=False, server=server)
    if proc.returncode != 0:
        if _NO_SERVER.search(proc.stderr):
            return []
        raise TmuxError(f"tmux list-panes: {proc.stderr.strip()}")
    rows = (line.split("\t") for line in proc.stdout.splitlines())
    return [pane for pane, *tags in rows if any(tags)]


def server_pid(server: object = _THIS_SERVER) -> int | None:
    """The pid of the tmux server itself (every pane's first process is its
    child), or None when it can't say (psmux has one per session)."""
    if isinstance(DIALECT, Psmux):
        return None
    try:
        out = _tmux("list-sessions", "-F", "#{pid}", check=False, server=server).stdout.split()
    except TmuxError:
        return None
    return int(out[0]) if out and out[0].isdigit() else None


@sweep_timing.timed("tmux_pane_windows")
def pane_windows(server: object = _THIS_SERVER) -> dict[int, str]:
    """Every pane's process id on ``server`` -> its window's id, as tmux has
    them now; empty when no server runs there. Raises TmuxError when the
    server can't be asked, so an answer it never gave isn't read as "none"."""
    proc = _tmux("list-panes", "-a", "-F", "#{pane_pid}\t#{window_id}", check=False, server=server)
    if proc.returncode != 0:
        if _NO_SERVER.search(proc.stderr):
            return {}
        raise TmuxError(f"tmux list-panes: {proc.stderr.strip()}")
    rows = (line.split("\t") for line in proc.stdout.splitlines())
    return {int(pid): window for pid, window in rows if pid.isdigit()}


def window_size_option(target: str, server: object = _THIS_SERVER) -> str | None:
    """The ``window-size`` set on ``target``'s window itself (not one it
    inherits from the global options); None when it sets none. Raises
    TmuxError when tmux can't say. ``server`` as for capture."""
    value = _tmux("show-options", "-w", "-v", "-t", target, "window-size", server=server).stdout.strip()
    return None if value in ("", DIALECT.inherited_window_size) else value


def unset_window_size(target: str, server: object = _THIS_SERVER) -> None:
    """Unset the ``window-size`` set on ``target``'s window: it is sized by
    tmux's own rule again. Never the global option. ``server`` as for capture."""
    _tmux("set-option", "-w", "-u", "-t", target, "window-size", server=server)


def attach_command(session: str, window: str | None = None) -> list[str]:
    if isinstance(DIALECT, Psmux):
        return DIALECT.attach_command(session, window)
    target = f"={session}" if window is None else window
    return [*_base(), "attach-session", "-t", target]


def inside_this_server() -> bool:
    """Whether this process runs in a pane of the tmux server brindle is
    using. TMUX is set in every pane; a launcher that unset it to get past
    tmux's nesting check (``env -u TMUX brindle``, run in a pane) still
    leaves TMUX_PANE, which this server will recognise. From inside, a
    session is opened with switch_client, never by attaching a second
    client from within one of the server's own panes: a client nested in
    its own server that way sat on the default server for 17 minutes while
    every other tmux command on it hung."""
    if os.environ.get("TMUX"):
        return True
    pane = DIALECT.own_pane()
    return bool(pane) and pane_session(pane) is not None


def own_client() -> str | None:
    """The client attached to the session this process's pane is in, or None
    (no TMUX_PANE, or nobody is attached to that session)."""
    pane = DIALECT.own_pane()
    if not pane:
        return None
    proc = _tmux("list-clients", "-t", pane, "-F", "#{client_name}", check=False)
    clients = proc.stdout.split() if proc.returncode == 0 else []
    return clients[0] if clients else None


def switch_client(target: str) -> bool:
    """Point the client attached to this process's own session at ``target``
    (a session, ``=name``, or a window or pane id). Returns False, switching
    nothing, when that session has no client: a bare ``switch-client`` would
    pick the most recently active client, i.e. someone else's terminal.
    On psmux it goes nowhere: True when the terminal is in that session already, else
    TmuxError, as moving one between sessions is untried there."""
    if isinstance(DIALECT, Psmux):
        session = target[1:] if target.startswith("=") else pane_session(target)
        if session and session == current_session():
            return True
        raise TmuxError("brindle can't move this terminal to another session on Windows: "
                        "attach from a terminal outside brindle's panes")
    client = own_client()
    if client is None:
        return False
    _tmux("switch-client", "-c", client, "-t", target)
    return True


def select_window(target: str) -> None:
    """Focus the window holding ``target`` and, for a pane id, that pane."""
    _tmux("select-window", "-t", target, check=False)
    if target.startswith("%"):
        _tmux("select-pane", "-t", target, check=False)


class Dialect:
    """What differs between multiplexers that speak tmux's command line; this one
    is tmux itself, and changes nothing. DIALECT is chosen once, by platform.
    Every command goes through ``run``; a function above whose tmux way can't
    work on psmux asks ``isinstance(DIALECT, Psmux)`` and uses its method."""

    binary = "tmux"
    # Whether hooks fire and key tables work: they pin the sidebar's width, move it to the window
    # the person goes to and start it again after a crash. Without them its own loop does the first
    # two (sidebar_follow.SidebarKeeper), and a crashed one closes.
    hooks = True
    # Whether killing a pane (or its window or session) ends every process started from it, one that
    # left its session and terminal too: tmux only hangs the pane up, psmux ends the process tree.
    kills_pane_tree = False
    shells: frozenset[str] = frozenset()        # more names a bare shell goes by (SHELLS)
    inherited_window_size = ""                  # what show-options -w prints for a window that sets no window-size

    def run(self, base: list[str], args: tuple[str, ...], input: str | None = None,
            authorize: Callable[[], None] | None = None) -> subprocess.CompletedProcess:
        return _start(base, args, input) if authorize is None else _start(base, args, input, authorize=authorize)

    def buffer_target(self, pane: str) -> list[str]:
        """What a paste buffer command needs besides ``-b`` for ``pane`` to see the buffer."""
        return []

    def own_pane(self) -> str | None:
        """The pane this process runs in, or None."""
        return os.environ.get("TMUX_PANE") or None

    def app_view_on(self, pane: str, server: object = _THIS_SERVER) -> bool:
        """Whether the app's view of ``pane`` is open: a client on its view session
        (``VIEW_PREFIX``), whose pane is the one linked in. ``server`` as for capture."""
        clients = _tmux("list-clients", "-F", "#{pane_id}\t#{session_name}", check=False, server=server)
        return clients.returncode == 0 and any(
            line.startswith(f"{pane}\t{VIEW_PREFIX}") for line in clients.stdout.splitlines())

    def is_app_view(self, control: str, session: str) -> bool:
        """Whether a client (its ``client_control_mode`` and ``session_name``) is one of the app's views."""
        return session.startswith(VIEW_PREFIX)


class Psmux(Dialect):
    """psmux 3.4.0 (native Windows). Every claim here was tried on Windows 11;
    scripts/windows/conformance.json has each divergence and its call sites.

    psmux runs one server PROCESS PER SESSION under a ``-L`` name. So ``%1`` and
    ``@1`` exist once in each session, and a bare one means the newest session:
    keys sent to ``-t %1`` can reach another agent. Buffers, global options and
    ``#{pid}`` are per session too; only ``list-sessions``, ``list-panes -a``,
    ``list-windows -a`` and ``list-clients`` cover the whole ``-L`` name.

    Methods that raise NotImplementedError are the work left:
    tests/test_mux_windows.py has a test for each."""

    binary = "psmux"
    hooks = False
    kills_pane_tree = True
    shells = frozenset({"powershell", "pwsh", "cmd"})
    inherited_window_size = "latest"

    # ---- commands: ids, formats, results ----

    ID_SPAN = 100_000       # an id brindle sees is session number * ID_SPAN + psmux's own number

    def run(self, base: list[str], args: tuple[str, ...], input: str | None = None,
            authorize: Callable[[], None] | None = None) -> subprocess.CompletedProcess:
        """A chain is sent one command at a time, stopping at the first failure:
        psmux hands a whole chain to one session's process, goes on past a
        rejected command, and keeps the ``\\;`` that stands for a literal ``;``.

        Every psmux this process starts, and every server it starts, runs with
        PSMUX_NO_WARM=1: without it a session's server starts a spare (``server -s
        __warm__``) from its own psmux.exe, which outlives every session and the
        daemon, and holds its engine folder open after an update. A new session
        claims any spare, whichever build started it; one started with it set
        neither makes nor claims one (tried on Windows 11, psmux 3.4.0)."""
        if os.environ.get("PSMUX_NO_WARM") != "1":
            os.environ["PSMUX_NO_WARM"] = "1"
        out = ""
        for cmd in self.split(args):
            proc = self.send(base, cmd, input, authorize)
            out += proc.stdout or ""
            if proc.returncode != 0:
                break
        return subprocess.CompletedProcess(proc.args, proc.returncode, out, proc.stderr)

    def split(self, args: tuple[str, ...]) -> list[tuple[str, ...]]:
        """The commands of a chain, with the ``;`` ending an argument that ``_chain``
        escaped put back (tmux reads a last ``\\;`` as ``;`` in a lone command too)."""
        cmds: list[list[str]] = [[]]
        for a in args:
            if a == ";":
                cmds.append([])
            else:
                cmds[-1].append(a[:-2] + ";" if a.endswith("\\;") else a)
        return [tuple(c) for c in cmds]

    def send(self, base: list[str], cmd: tuple[str, ...], input: str | None,
             authorize: Callable[[], None] | None) -> subprocess.CompletedProcess:
        """One command, in psmux's terms:

        - what is off (``hooks``) isn't sent, and answers 0 with no output: OFF, and
          the window and pane border STYLES;
        - display-message of a pane or window that has gone fails, as tmux's does: psmux
          answers for the active one instead (``_asked``);
        - ``native`` is put in for the value of ``-t``/``-s``, and for every id in
          if-shell's command string;
        - a format's ``#{pane_id}`` and ``#{window_id}`` fields come back as ``packed``
          ids (``ask``);
        - send-keys' ``-l`` is followed by ``--``: text starting with ``-`` is lost without;
        - ``default-size`` is kept as the session option ``@brindle_size``, which
          new-window's window is given while nobody is attached (``_sized``);
        - kill-pane of a window's only pane is sent as kill-window (``_close_pane``);
        - kill-window of a pane's window is sent the window's id, and isn't sent for a pane
          that has gone: given a pane, psmux kills the session's active window instead;
        - list-panes -a answers as tmux does with no server: psmux prints nothing and
          exits 0, so list-sessions is asked, which says "no server running". psmux
          also leaves out, at exit 0, a session that doesn't answer within half a
          second (a busy one): a listing missing a running session fails, and
          "no server running" is believed only once no session's server process
          runs (``_all_panes``)."""
        name, *args = cmd
        if name in self.OFF or (name == "set-option" and self.STYLES.intersection(args)):
            return subprocess.CompletedProcess(cmd, 0, "", "")
        if name == "kill-pane" and "-t" in args[:-1]:
            return self._close_pane(base, args[args.index("-t") + 1], authorize)
        if name == "kill-window" and "-t" in args[:-1] and args[args.index("-t") + 1].startswith("%"):
            at = args.index("-t") + 1
            window, _ = self._window_of(base, args[at])
            if window is None:
                return subprocess.CompletedProcess(cmd, 1, "", f"can't find pane: {args[at]}")
            args[at] = window
        asked = args[args.index("-t") + 1] if "-t" in args[:-1] else ""
        gone = asked if name == "kill-window" else ""
        if name == "if-shell":
            args = [a if a.startswith("#{") else re.sub(r"(?<!\S)[%@]\d+(?!\S)", lambda m: self.native(m[0]), a)
                    for a in args]
        for flag in ("-t", "-s"):
            if flag in args[:-1]:
                at = args.index(flag) + 1
                args[at] = self.native(args[at])
        if name == "send-keys" and "-l" in args[:-1] and args[args.index("-l") + 1] != "--":
            args.insert(args.index("-l") + 1, "--")
        if name == "set-option" and "default-size" in args[:-1]:
            args[args.index("default-size")] = "@brindle_size"
        fmt = self.format_at(name, args)
        if gone.startswith("@"):
            return self._killed(base, (name, *args), gone, input, authorize)
        if fmt is None:
            return self._send(base, (name, *args), input, authorize)
        if name == "new-window":
            return self._sized(base, (name, *args), fmt + 1, input, authorize)
        if name == "list-panes" and "-a" in args:
            return self._all_panes(base, (name, *args), fmt + 1, input, authorize)
        if name == "display-message" and re.fullmatch(r"[%@]\d+", asked):
            return self._asked(base, (name, *args), fmt + 1, asked, input, authorize)
        return self.ask(base, (name, *args), fmt + 1, input, authorize)

    def _asked(self, base: list[str], cmd: tuple[str, ...], at: int, target: str, input: str | None,
               authorize: Callable[[], None] | None) -> subprocess.CompletedProcess:
        """display-message of ``target`` (a packed id), its format argument ``at``: the id
        of what answered is asked for too, and an answer from anything else is no answer."""
        own = "#{pane_id}" if target.startswith("%") else "#{window_id}"
        proc = self.ask(base, (*cmd[:at], f"{cmd[at]}\t{own}", *cmd[at + 1:]), at, input, authorize)
        if proc.returncode != 0:
            return proc
        out, _, answered = proc.stdout.rstrip("\r\n").rpartition("\t")
        if answered != target:
            return subprocess.CompletedProcess(proc.args, 1, "", f"can't find {target}")
        return subprocess.CompletedProcess(proc.args, 0, out + "\n", proc.stderr)

    def _all_panes(self, base: list[str], cmd: tuple[str, ...], at: int, input: str | None,
                   authorize: Callable[[], None] | None) -> subprocess.CompletedProcess:
        """list-panes -a, whose format is argument ``at``. psmux asks each session
        and leaves out, still at exit 0, one that doesn't answer within half a
        second, so each line is asked for its session's name too: a session whose
        server process runs (its ``.pid`` file written before the listing began)
        and that has no line makes the listing fail, as no answer is no verdict on
        its panes. Such a failure keeps the lines that came: a pane listed there is
        still proof of that pane (``_window_of``). With no line at all,
        list-sessions says whether a server runs."""
        server = base[base.index("-L") + 1] if "-L" in base else None
        began = time.time()
        proc = self.ask(base, (*cmd[:at], cmd[at] + "\t#{session_name}", *cmd[at + 1:]), at, input, authorize)
        if proc.returncode != 0:
            return proc
        lines, listed = [], set()
        for line in proc.stdout.split("\n"):
            if "\t" not in line:        # a field's own line break, or the end: kept as it came
                lines.append(line)
                continue
            out, _, session = line.rpartition("\t")
            lines.append(out)
            listed.add(session.removeprefix(f"{server}__") if server else session)
        stdout = "\n".join(lines)
        if not listed:
            sessions = self._send(base, ("list-sessions",), None, None)
            if sessions.returncode != 0 and _NO_SERVER.search(sessions.stderr or "") and self.serving(server):
                return subprocess.CompletedProcess(proc.args, 1, "", "psmux reached none of its sessions, "
                                                   "though a session's server process runs")
            # Sessions without a pane between them is no answer either: every session has one.
            return subprocess.CompletedProcess(proc.args, sessions.returncode or 1, "",
                                               sessions.stderr or "psmux listed no panes")
        missing = (self.live_sessions(server, before=began) or set()) - listed
        if missing:
            return subprocess.CompletedProcess(proc.args, 1, stdout, f"psmux left out session(s) "
                                               f"{', '.join(sorted(missing))}, whose server process runs: no answer in time")
        return subprocess.CompletedProcess(proc.args, 0, stdout, proc.stderr)

    # Not sent: hooks (those the sidebar needs don't fire) and key tables, and the styles
    # psmux would put on every window of a session.
    OFF = frozenset({"set-hook", "bind-key", "unbind-key", "source-file"})
    STYLES = frozenset({"window-style", "window-active-style", "pane-border-style", "pane-active-border-style",
                        "pane-border-lines"})

    @staticmethod
    def _send(base: list[str], cmd: tuple[str, ...], input: str | None,
              authorize: Callable[[], None] | None) -> subprocess.CompletedProcess:
        return _start(base, cmd, input) if authorize is None else _start(base, cmd, input, authorize=authorize)

    def _killed(self, base: list[str], cmd: tuple[str, ...], window: str, input: str | None,
                authorize: Callable[[], None] | None) -> subprocess.CompletedProcess:
        """kill-window of ``window`` (its packed id), answered once it no longer lists: psmux
        answers before the window is gone, as it does for a killed pane (``discard_gated_launch``),
        and a caller that lists again right after (agents.settle_panes) would find it still there."""
        from threading import Event

        def session(packed: str) -> int | None:
            return int(packed[1:]) // self.ID_SPAN if packed[1:].isdigit() else None

        proc = self._send(base, cmd, input, authorize)
        for _ in range(self.GONE_LOOKS if proc.returncode == 0 else 0):
            listing = self.send(base, ("list-panes", "-a", "-F", "#{window_id}"), None, None)
            listed = listing.stdout.split()
            # A listing that left out a busy session (``_all_panes``) still has the
            # sessions that answered: if the window's own session is among them, its
            # absence is proof. No server left: gone too.
            if window not in listed and (listing.returncode == 0 or session(window) in map(session, listed)):
                break
            if listing.returncode != 0 and _NO_SERVER.search(listing.stderr or ""):
                break
            Event().wait(self.GATE_POLL)
        return proc

    def _close_pane(self, base: list[str], target: str,
                    authorize: Callable[[], None] | None) -> subprocess.CompletedProcess:
        """psmux's kill-pane leaves a ``remain-on-exit`` pane that is alone in its
        window behind, dead, and does nothing for it once dead; a pane that shares
        its window goes either way. So a window's only pane is closed with
        kill-window, as tmux closes the window with its last pane. The panes are
        read right before, so a window with another pane in it is never killed. For a
        pane that has gone, kill-pane answers "can't find pane" and closes nothing
        (as set-option -p and resize-pane do), so one not listed is still sent: its
        session may only have been too busy to answer."""
        window, count = self._window_of(base, target)
        if window is not None and count == "1":
            return self._send(base, ("kill-window", "-t", self.native(window)), None, authorize)
        return self._send(base, ("kill-pane", "-t", self.native(target)), None, authorize)

    def _window_of(self, base: list[str], target: str) -> tuple[str | None, str]:
        """The id of the window pane ``target`` is in now (None: no such pane is
        listed), and how many panes it has. A listing that left out a busy
        session still lists the rest (``_all_panes``): a pane there is there."""
        listing = self.send(base, ("list-panes", "-a", "-F", "#{pane_id}\t#{window_id}\t#{window_panes}"), None, None)
        for line in listing.stdout.splitlines():
            pane, _, rest = line.partition("\t")
            window, _, count = rest.partition("\t")
            if pane == target:
                return window, count
        return None, ""

    @staticmethod
    def format_at(name: str, args: list[str]) -> int | None:
        """Where in ``args`` the format is that the command prints, or None."""
        if name == "display-message" and "-p" in args:
            return len(args) - 1
        if (name.startswith("list-") or "-P" in args) and "-F" in args[:-1]:
            return args.index("-F") + 1
        return None

    def ask(self, base: list[str], cmd: tuple[str, ...], at: int, input: str | None,
            authorize: Callable[[], None] | None) -> subprocess.CompletedProcess:
        """``cmd``, whose argument ``at`` is a format of tab-separated fields. An id
        field is asked for with its session's (``$3%1``) and packed in the output by
        its place, so a person's text is never read as an id. The launcher's
        ``@brindle_exit`` (pane_main) stands for ``#{pane_dead_status}`` and nothing
        for ``#{pane_dead_signal}``: psmux says 0 for both, always."""
        fields = cmd[at].split("\t")
        ids = [i for i, f in enumerate(fields) if f in ("#{pane_id}", "#{window_id}")]
        fmt = "\t".join("#{session_id}" + f if i in ids else f for i, f in enumerate(fields))
        fmt = fmt.replace("#{pane_dead_status}", "#{@brindle_exit}").replace("#{pane_dead_signal}", "")
        proc = self._send(base, (*cmd[:at], fmt, *cmd[at + 1:]), input, authorize)
        if not ids or proc.returncode != 0:
            return proc
        lines = []
        for line in proc.stdout.split("\n"):
            values = line.split("\t", len(fields) - 1)
            for i in ids:
                if i < len(values) and (m := re.fullmatch(r"(\$\d+)([%@]\d+)", values[i])):
                    values[i] = self.packed(m[1], m[2])
            lines.append("\t".join(values))
        return subprocess.CompletedProcess(proc.args, 0, "\n".join(lines), proc.stderr)

    def _sized(self, base: list[str], cmd: tuple[str, ...], at: int, input: str | None,
               authorize: Callable[[], None] | None) -> subprocess.CompletedProcess:
        """new-window, then the size its session keeps for new windows (psmux ignores
        default-size) unless somebody is attached. Unsetting window-size after it
        keeps the size, and lets a client that attaches resize the window. Best
        effort: the window is open, and its caller must learn its id."""
        extra = "\t#{window_id}\t#{@brindle_size}\t#{session_attached}"
        proc = self.ask(base, (*cmd[:at], cmd[at] + extra, *cmd[at + 1:]), at, input, authorize)
        if proc.returncode != 0:
            return proc
        out, window, size, attached = proc.stdout.rstrip("\n").rsplit("\t", 3)
        if attached == "0" and (m := re.fullmatch(r"(\d+)x(\d+)", size)):
            target = self.native(window)
            try:
                self._send(base, ("resize-window", "-t", target, "-x", m[1], "-y", m[2]), None, None)
                self._send(base, ("set-option", "-w", "-u", "-t", target, "window-size"), None, None)
            except (OSError, TmuxError):
                log.warning("Could not size window %s", window)
        return subprocess.CompletedProcess(proc.args, 0, out + "\n", proc.stderr)

    def native(self, target: str) -> str:
        """``%300002`` as ``$3:.%2`` and ``@300004`` as ``$3:@4`` (the forms that reach
        a window that isn't the active one); any other target as it is."""
        m = re.fullmatch(r"([%@])(\d+)", target)
        if not m:
            return target
        session, number = divmod(int(m[2]), self.ID_SPAN)
        return f"${session}:{'.' if m[1] == '%' else ''}{m[1]}{number}"

    def packed(self, session: str, number: str) -> str:
        """``$3`` and ``%2`` as ``%300002``: one id, still ``%`` and digits, as
        brindle stores and matches them. Session numbers are never used twice
        (``~/.psmux/next_session_id``), so neither are these."""
        return f"{number[0]}{int(session[1:]) * self.ID_SPAN + int(number[1:])}"

    def buffer_target(self, pane: str) -> list[str]:
        return ["-t", pane]     # the buffer must be in the pane's own session

    # ---- launch: what runs in a pane ----

    # What a pane's start command says it was opened for: the agent, then the launch (agent_panes).
    # "-" is a pane of no agent's (pane_argv).
    START_COMMAND = rf'.*? -I -m brindle\.tmux {AGENT_TAG} "?(?!-["\s])([\w.-]+)"? "?([\w.-]+)'

    def pane_argv(self, command: list[str], cwd: str, env: dict[str, str], unset: Iterable[str],
                  tag: tuple[str, str] | None, launch: str, closes: Path | None = None) -> list[str]:
        """The argv new-window is given instead of ``command``: psmux passes a
        pane's argv through a shell-like pass that drops empty arguments, expands
        ``$x`` and breaks on ``;``, ``&``, ``(x)`` and newlines, and /bin/sh and
        /usr/bin/env aren't there. Always
        ``[sys.executable, "-I", "-m", "brindle.tmux", AGENT_TAG, agent, launch, <base64url path>]``
        (``-`` for the agent of an untagged pane), the path naming a private JSON
        file in brindle_home()/launch that pane_main reads and deletes: argv, cwd,
        env, unset, gate, the mux command, and ``closes``: the log of a pane that
        closes once its program ends (a sidebar's). ``-I``: the pane may start in a
        worktree, whose files must not be imported. An interpreter path psmux
        would change (``$``, ``&``, a backtick) is a TmuxError."""
        import base64
        import json

        from brindle import private_file

        if set("$&`").intersection(sys.executable):
            raise TmuxError(f"psmux can't start {sys.executable}: its path has a $, & or backtick in it")
        gate = None
        if command[:1] == [self.GATE]:
            gate, command = command[1], command[2:]
        spec = {"argv": command, "cwd": cwd, "env": env, "unset": sorted(unset), "gate": gate,
                "bin": shutil.which(_bin()) or _bin(), "server": current_server(),
                "closes": str(closes) if closes else None}
        fd, path = private_file.create_temp(self.launch_dir(), "launch-")     # its env may hold keys
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(spec, f)
        agent = tag[1] if tag and tag[0] == AGENT_TAG else "-"
        return [sys.executable, "-I", "-m", "brindle.tmux", AGENT_TAG, agent, launch,
                base64.urlsafe_b64encode(os.path.abspath(path).encode()).decode()]

    GATE = "brindle-gate"       # in front of a held command: this, then the gate's path (gated)
    GATE_POLL = 0.05            # between looks for a gate's file (pane_main), or a killed pane
    GONE_LOOKS = 40             # looks for a killed pane before it counts as still there
    SIDEBAR_HELD = 60.0         # seconds a sidebar's pane is held at its gate before it closes

    @staticmethod
    def launch_dir() -> Path:
        from brindle import private_file
        from brindle.config import brindle_home

        d = brindle_home().absolute() / "launch"
        private_file.make_dir(d)
        return d

    def gated(self, command: list[str]) -> tuple[list[str], str]:
        """wait-for returns at once without a signal. The channel is a path in
        brindle_home()/launch; ``command`` comes back with it in front, marked so
        that pane_argv can move it into the launch file."""
        channel = str(self.launch_dir() / f"gate-{uuid.uuid4().hex}")
        return [self.GATE, channel, *command], channel

    def open_gate(self, channel: str) -> None:
        """Create the gate's file. pane_main waits for it and deletes it."""
        Path(channel).touch()

    def discard_gated_launch(self, pane: str, launch: str) -> bool:
        """``#{&&:..}`` around a nested ``#{!:..}`` is always 0: read the pane's start
        command and session_attached, decide here, and close the pane right after
        (``_close_pane``). psmux answers before the pane is gone (about 0.2 s), so
        the pane is watched for."""
        from threading import Event

        def ours() -> str | None:
            """session_attached of ``pane``, or None when it isn't this launch's."""
            listing = _tmux("list-panes", "-a", "-F", "#{pane_id}\t#{session_attached}\t#{pane_start_command}")
            for line in listing.stdout.splitlines():
                target, attached, command = line.split("\t", 2)
                named = re.match(self.START_COMMAND, command)
                if target == pane and named and named[2] == launch:
                    return attached
            return None

        try:
            attached = ours()
            if attached != "0":
                return attached is None
            _tmux("kill-pane", "-t", pane)
            for _ in range(self.GONE_LOOKS):
                if ours() is None:
                    return True
                Event().wait(self.GATE_POLL)
            return False
        except (OSError, TmuxError):
            return False

    def pane_main(self, argv: list[str]) -> int:
        """The pane's first process (``python -I -m brindle.tmux ...``): read and
        delete the launch file, set remain-on-exit and the agent's tag on its own
        pane (own_pane; nothing starts if the tag can't be set), wait for the
        gate's file, then run the program as its child (run_child) and set
        ``@brindle_exit`` to its status before exiting with it. A pane respawned
        starts with ``@brindle_exit`` unset. A pane that ``closes`` has its
        program's stderr in that log, and is killed once the program ended: psmux
        may keep it otherwise, and a dead sidebar would hold its columns."""
        import base64
        import json
        from contextlib import suppress
        from threading import Event

        tag, agent, _launch, encoded = argv
        try:
            path = Path(base64.urlsafe_b64decode(encoded).decode())
            spec = json.loads(path.read_text(encoding="utf-8"))
            path.unlink()
        except (OSError, ValueError) as e:
            print(f"brindle: nothing was started, the launch file couldn't be read: {e}", file=sys.stderr)
            return 1
        # The program's environment: this pane's, without ``unset``, then the launch's
        # own. Windows names are one whatever their case. PSMUX_NO_WARM is brindle's own
        # psmux's (run), which the pane has from its server: a psmux the program starts keeps its spare.
        drop = {name.upper() for name in (*spec["unset"], *spec["env"], "PSMUX_NO_WARM")}
        env = {**{k: v for k, v in os.environ.items() if k.upper() not in drop}, **spec["env"]}
        # What this process asks is the multiplexer that opened it, whatever its pane inherited.
        os.environ["BRINDLE_TMUX_BIN"] = spec["bin"]
        if spec["server"]:
            os.environ["BRINDLE_TMUX_SOCKET"] = spec["server"]
        else:
            os.environ.pop("BRINDLE_TMUX_SOCKET", None)

        def option(*args: str) -> bool:
            try:
                return pane is not None and _tmux("set-option", "-p", *args, check=False).returncode == 0
            except (OSError, TmuxError):
                return False

        try:
            pane = self.own_pane()
        except (OSError, TmuxError):
            pane = None
        target = ("-t", pane or "")
        closes = spec.get("closes")
        if not closes:
            option(*target, "remain-on-exit", "on")
        option("-u", *target, "@brindle_exit")
        if agent != "-" and not option(*target, tag, agent):
            print("brindle: this pane could not say whose it is, so nothing was started", file=sys.stderr)
            status = 1
        else:
            if spec["gate"]:
                gate = Path(spec["gate"])
                held_since = time.monotonic()
                while not gate.exists():
                    if closes and pane is not None and time.monotonic() - held_since > self.SIDEBAR_HELD:
                        kill_pane(pane)     # what opened it stopped before it was the sidebar
                        return 1
                    Event().wait(self.GATE_POLL)
                with suppress(OSError):     # a scanner may hold a new file: leaving it harms nothing
                    gate.unlink()
            if not closes:
                status = self.run_child(spec["argv"], spec["cwd"], env)
            else:
                try:
                    with open(closes, "a", encoding="utf-8") as log_file:
                        status = self.run_child(spec["argv"], spec["cwd"], env, stderr=log_file)
                        if status:
                            log_file.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} sidebar exited with status {status}; "
                                           "its pane closes, and `brindle sidebar` opens it again\n")
                finally:
                    if pane is not None:
                        with suppress(OSError, TmuxError):
                            kill_pane(pane)     # ends this process too
                return status       # no pane is left to set an option on
        option(*target, "@brindle_exit", str(status))
        return status

    # ---- the sidebar's pane ----

    def open_sidebar(self, target: str, cwd: str, command: list[str], env: dict[str, str],
                     columns: int, position: str) -> str:
        """split-window's ``-b`` puts the new pane on the right, but join-pane's puts it on
        the left: the sidebar opens in a window of its own and is joined to ``target``'s."""
        from brindle.config import brindle_home

        session = pane_session(target)
        if session is None:
            raise TmuxError(f"can't find pane: {target}")
        argv = self.pane_argv(command, cwd, env, (), None, uuid.uuid4().hex[:12], brindle_home() / "sidebar.log")
        pane = _tmux("new-window", "-d", "-P", "-F", "#{pane_id}", "-t", f"={session}:", "-n", "sidebar",
                     "-c", cwd, "--", *argv).stdout.strip()
        try:
            self.place_sidebar(pane, target, columns, position)
        except BaseException:
            kill_pane(pane)
            raise
        return pane

    def place_sidebar(self, pane: str, target: str, columns: int, position: str) -> None:
        """Join ``pane`` to ``target``'s window and size it. TmuxError when either isn't
        there, or is in another session: each is a process of its own, and a pane can't
        leave it."""
        windows = dict(line.split("\t", 1) for line in _tmux(
            "list-panes", "-a", "-F", "#{pane_id}\t#{window_id}", check=False).stdout.splitlines() if "\t" in line)
        for found in (pane, target):
            if found not in windows:
                raise TmuxError(f"can't find pane: {found}")
        if int(pane[1:]) // self.ID_SPAN != int(target[1:]) // self.ID_SPAN:
            raise TmuxError("the sidebar can't move to another session on Windows: "
                            "psmux runs each session as a process of its own")
        if windows[pane] != windows[target]:
            _tmux("join-pane", "-d", *(["-v"] if position == "bottom" else ["-h", "-b"]), "-s", pane, "-t", target)
            if pane_window(pane) != windows[target]:
                raise TmuxError(f"psmux didn't move the sidebar beside {target}")
        self.fit_sidebar(pane, columns, position)

    @staticmethod
    def _percent(size: int, whole: int) -> int:
        return max(1, round(size * 100 / whole))

    def beside_sidebar(self, columns: int, sidebar: int) -> tuple[int, int]:
        """How wide a window is for the pane beside its sidebar to have exactly ``columns``, and
        the percent that gives the sidebar the rest: about ``sidebar``, near enough for
        fit_sidebar. psmux takes a percent of the window's columns less the border's, rounded down."""
        nearest = self._percent(sidebar, columns + 1 + sidebar)
        side, percent = min(((columns * p // (100 - p), p) for p in (nearest, nearest + 1) if p < 100),
                            key=lambda found: abs(found[0] - sidebar))
        return columns + 1 + side, percent

    def fit_sidebar(self, pane: str, columns: int, position: str) -> bool:
        """Give ``pane`` its size: resize-pane reads -x and -y as a PERCENT of the window.
        Its window is read right before. A zoomed one is left alone, as a resize would
        unzoom it, and so is a sidebar with no pane beside it. False when it may still
        need it: its window couldn't be read or is zoomed, or the resize failed."""
        bottom = position == "bottom"
        axis, side = ("-y", "height") if bottom else ("-x", "width")
        proc = _tmux("display-message", "-p", "-t", pane,
                     f"#{{window_zoomed_flag}}\t#{{window_panes}}\t#{{pane_{side}}}\t#{{window_{side}}}", check=False)
        zoomed, *numbers = (proc.stdout.strip().split("\t") + [""] * 4)[:4]
        if proc.returncode != 0 or zoomed == "1" or not all(n.isdigit() for n in numbers):
            return False
        panes, now, whole = map(int, numbers)
        size = min(columns, SIDEBAR_BOTTOM_LINES) if bottom else columns
        # A percent is whole/100 columns, so the nearest one can be half that off.
        if panes < 2 or whole <= size or abs(now - size) <= 1 + whole // 200:
            return True
        return _tmux("resize-pane", "-t", pane, axis, str(self._percent(size, whole)), check=False).returncode == 0

    # ---- running the program ----

    # What cmd.exe, which runs a .cmd or .bat, reads in an argument whatever Popen's quoting.
    CMD_READS = frozenset('\r\n"%&|<>^')

    def run_child(self, argv: list[str], cwd: str, env: dict[str, str], stderr: IO[str] | None = None) -> int:
        """Run ``argv`` in this console to its end, its stderr in the file ``stderr``
        when given. psmux starts its server with CREATE_NEW_PROCESS_GROUP, so every
        pane process starts out ignoring Ctrl-C and a child would inherit that: on
        Windows it is turned back on first.
        Ctrl-C then reaches the child by itself; this process takes SIGINT with a
        handler that does nothing. Once the child ends Ctrl-C is turned off again:
        one that comes late must stop neither this process nor the psmux command
        that keeps the exit status. 127 when the program can't be started, which
        includes a batch file given an argument cmd.exe would change (CMD_READS)."""
        kernel32 = None
        if sys.platform == "win32":
            import ctypes

            kernel32 = ctypes.windll.kernel32
        previous = signal.signal(signal.SIGINT, lambda *_: None)
        try:
            if kernel32:
                kernel32.SetConsoleCtrlHandler(None, False)
            program = spawn.find_program(argv[0], env)
            if program.lower().endswith((".cmd", ".bat")) and any(self.CMD_READS.intersection(a) for a in argv[1:]):
                print(f"brindle: not starting {program}: cmd.exe runs it and would change its arguments, or run "
                      "part of them. Install the program's own .exe instead.", file=sys.stderr)
                return 127
            return subprocess.Popen([program, *argv[1:]], cwd=cwd, env=env, stderr=stderr).wait()
        except OSError as e:
            print(f"brindle: couldn't start {argv[0]}: {e}", file=sys.stderr)
            return 127
        finally:
            if kernel32:
                kernel32.SetConsoleCtrlHandler(None, True)
            signal.signal(signal.SIGINT, previous)

    # ---- reading: screens, activity, servers ----

    SGR = re.compile(r"\x1b\[[0-9;:]*m")
    WRAPS = re.compile(r"[\w\-.~:/?#\[\]@!$&'()*+,;=%]")     # a character of a word or URL

    def join(self, text: str, width: int) -> str:
        """capture-pane -J joins nothing: glue a row to the next when its visible
        text (no SGR codes) fills ``width`` and both sides of the break are
        characters of a word or URL. Never a full-width rule. A row that ends in
        a space at the edge stays split."""
        def rule(seen: str) -> bool:
            return len(seen) > 1 and len(set(seen)) == 1 and not seen[0].isalnum()

        def wraps(above: str, below: str) -> bool:
            if not above or not below or rule(above) or rule(below):
                return False
            columns = display_width(above)
            # a wide character that didn't fit leaves the last column empty
            full = columns >= width - (east_asian_width(below[0]) in "WF")
            return full and bool(self.WRAPS.match(above[-1]) and self.WRAPS.match(below[0]))

        rows: list[str] = []
        above = ""
        for row in text.split("\n"):
            seen = self.SGR.sub("", row)
            if rows and wraps(above, seen):
                rows[-1] += row
            else:
                rows.append(row)
            above = seen
        return "\n".join(rows)

    SEEN = "@brindle_seen"      # ``<hash of the screen and cursor>:<when it was first seen>``

    def activity(self, target: str, server: object) -> float | None:
        """When ``target`` last changed. ``#{window_activity}`` stays at the
        window's creation, so it is no evidence that a pane is quiet. A hash of
        the screen and cursor is kept with its time in the pane option
        ``@brindle_seen``; a new hash, or a first look, is activity now. None when
        the pane can't be read. About 50 ms a pane."""
        from hashlib import sha256

        screen = _tmux("capture-pane", "-p", "-e", "-t", target, check=False, server=server)
        state = _tmux("display-message", "-p", "-t", target, f"#{{cursor_x}},#{{cursor_y}}\t#{{{self.SEEN}}}",
                      check=False, server=server)
        if screen.returncode != 0 or state.returncode != 0:
            return None
        cursor, _, kept = state.stdout.rstrip("\n").partition("\t")
        seen = sha256(f"{cursor}\n{screen.stdout}".encode(errors="replace")).hexdigest()[:16]
        before, _, since = kept.partition(":")
        if before == seen:
            try:
                return float(since)
            except ValueError:
                pass
        now = time.time()
        _tmux("set-option", "-p", "-t", target, self.SEEN, f"{seen}:{now}", check=False, server=server)
        return now

    def settle_activity(self, sessions: Iterable[SessionInfo]) -> None:
        """session_infos decides what may be stopped, so each live pane's activity is
        replaced by ``activity`` (now when that is None), and the session's by its
        clients' latest (list-clients; session_activity doesn't move either)."""
        for session in sessions:
            for pane in session.panes:
                if not pane.dead:
                    changed = self.activity(pane.id, _THIS_SERVER)
                    pane.activity = time.time() if changed is None else changed
            typed = client_activity(session.name)
            if typed is not None:
                session.activity = typed

    def own_pane(self) -> str | None:
        """TMUX_PANE is psmux's own ``%1``, the same in every session: packed with the
        id of the session PSMUX_SESSION names."""
        number, name = os.environ.get("TMUX_PANE"), os.environ.get("PSMUX_SESSION")
        if not number or not name:
            return None
        proc = _tmux("display-message", "-p", "-t", f"={name}:", "#{session_id}", check=False)
        session = proc.stdout.strip()
        if proc.returncode != 0 or not session.startswith("$"):
            return None
        return self.packed(session, number)

    def server_files(self) -> list[tuple[str, str, Path]]:
        """``(-L name, session, path)`` of every ``<name>__<session>.<kind>`` in ~/.psmux."""
        found = []
        for path in (Path.home() / ".psmux").iterdir():
            name, split, session = path.stem.partition("__")
            if name and split:
                found.append((name, session, path))
        return found

    def servers(self) -> set[str]:
        """The ``-L`` names with a file ``<name>__<session>.port`` in ~/.psmux: there
        are no sockets. Sessions called ``__warm__`` are psmux's own spares."""
        return {name for name, session, path in self.server_files()
                if path.suffix == ".port" and session != "__warm__"}

    def abandoned(self, name: str) -> bool:
        """Whether no process listed in ``name``'s ``.pid`` files (``pid:start time``)
        runs. A file that can't be read is no proof."""
        try:
            files = [path for server, _, path in self.server_files() if server == name and path.suffix == ".pid"]
        except FileNotFoundError:
            return True
        except OSError:
            return False
        return not any(self._runs(path) for path in files)     # None: its session ended just now

    @staticmethod
    def _runs(path: Path) -> bool | None:
        """Whether the process a ``.pid`` file names still runs, and is still that
        process: the file is ``pid:creation time``, Windows' FILETIME (0 when psmux
        couldn't read it), so a pid Windows has handed to another process since
        doesn't count. None when the file has gone; one that can't be read, or a
        process whose start can't be read, counts as running: no proof."""
        from brindle import pidctl

        try:
            pid_text, _, began = path.read_text().strip().partition(":")
            pid = int(pid_text)
            if pid > 0 and not pidctl.exists(pid):
                return False
        except FileNotFoundError:
            return None
        except (OSError, ValueError, OverflowError):
            return True
        if pid <= 0 or sys.platform != "win32" or not began.isdigit() or int(began) == 0:
            return True
        try:
            return pidctl.windows_began(pid) == int(began)
        except OSError:
            return True

    def live_sessions(self, name: str | None, before: float | None = None) -> set[str] | None:
        """The sessions of ``name``'s server (None: the default server's, whose
        files have no ``<name>__``) whose server process runs, by their ``.pid``
        files; psmux's spares (``__warm__``) aren't sessions. ``before``: only
        sessions whose file was written before then (epoch seconds), so a
        session made after a listing began isn't taken for one it left out.
        None when the files can't be read."""
        try:
            paths = list((Path.home() / ".psmux").glob("*.pid"))
        except FileNotFoundError:
            return set()
        except OSError:
            return None
        found = set()
        for path in paths:
            server, split, session = path.stem.partition("__")
            if (server != name or session == "__warm__") if name else bool(split):
                continue
            try:
                if before is not None and path.stat().st_mtime >= before:
                    continue
            except OSError:
                continue        # its session ended just now
            if self._runs(path):
                found.add(session if name else path.stem)
        return found

    def serving(self, name: str | None) -> bool:
        """Whether the server process of one of ``name``'s sessions runs (see
        live_sessions). What can't be read counts as running: no proof of "no server"."""
        return self.live_sessions(name) != set()

    def end_spares(self, name: str | None) -> int:
        """End the spare server (``__warm__``) of ``name`` (None: the default
        server, whose files have no ``<name>__``) that a build without
        PSMUX_NO_WARM (``run``) left, with the shells it started, and delete its
        files. Its ``.pid`` file names it by pid and start time, and one whose
        start can't be read is left running. A session that claims the spare
        keeps its process, pid and start time, and gives it the session's files:
        so the files are read again once the process is suspended and can't be
        claimed (pidctl.windows_end's ``still``), and it is ended only if its
        ``.pid`` file is still the spare's, no other names it, and no client has
        connected to its port (which a claim does before it renames a file). The default
        server is the person's own psmux's too: its spare is ended only if its
        program is in the engine folder this brindle runs from (``_engine``).
        Returns how many processes ended."""
        from brindle import pidctl

        default = not name or name == DEFAULT_SOCKET
        prefix = "" if default else f"{name}__"
        spare = Path.home() / ".psmux" / f"{prefix}__warm__.pid"
        # The spare's files as they are now: only these, unchanged, are its to delete
        # once it has ended. A new spare may write its own under the same names meanwhile.
        own = self._spare_files(spare.parent, prefix)
        try:
            pid_text, _, began = own[spare][3].decode().strip().partition(":")
            pid = int(pid_text)
        except (KeyError, ValueError, OverflowError):
            return 0
        if pid <= 0 or not began.isdigit() or int(began) == 0:
            return 0
        if default:
            engine = self._engine()
            try:
                started, program = pidctl.windows_program(pid)
            except OSError:
                return 0
            if engine is None or started != int(began) or not Path(program).is_relative_to(engine):
                return 0

        def unclaimed() -> bool:
            """Whether the suspended spare is still unclaimed: its file is the spare's, no
            session's names it, and no client is connected to its port (``.port``): a
            ``new-session`` claims it over that connection before it renames any file. What
            can't be read is no proof."""
            here = f"{pid}:{began}"
            try:
                if spare.read_text().strip() != here:
                    return False
                for path in spare.parent.glob("*.pid"):
                    try:
                        if path != spare and path.read_text().strip() == here:
                            return False
                    except FileNotFoundError:
                        continue        # its session ended just now
                port = int(spare.with_suffix(".port").read_text().strip())
                if any(local == port and state != pidctl.TCP_LISTEN for local, _, state in pidctl.windows_tcp(pid)):
                    return False
            except (OSError, ValueError):
                return False
            return True

        answers: list[bool] = []
        ended = pidctl.windows_end({pid: int(began) // 10}, listed=(),
                                   still=lambda: answers.append(unclaimed()) or answers[-1])
        # A spare that had ended already leaves its files; a claimed one's are a session's, or a new spare's.
        if ended or (False not in answers and self._runs(spare) is False):
            now = self._spare_files(spare.parent, prefix)
            for path, was in own.items():
                if now.get(path) != was:
                    continue        # written since: a new spare's
                try:
                    path.unlink()
                except OSError:
                    pass
        return ended

    @staticmethod
    def _spare_files(folder: Path, prefix: str) -> dict[Path, tuple[int, int, int, bytes]]:
        """Each of a spare's files (``<prefix>__warm__.*``) by its identity: file id,
        size, write time and content. One that can't be read is left out."""
        found = {}
        try:
            paths = list(folder.glob(f"{prefix}__warm__.*"))
        except OSError:
            return found
        for path in paths:
            try:
                st = path.stat()
                found[path] = (st.st_ino, st.st_size, st.st_mtime_ns, path.read_bytes())
            except OSError:
                continue
        return found

    @staticmethod
    def _engine() -> Path | None:
        """The app's ``engine`` folder, every build's (``engine\\<BUILD>\\python\\python.exe``
        runs this brindle), or None for a brindle not run from the app's engine."""
        parents = Path(sys.executable).resolve().parents
        return parents[2] if len(parents) > 2 and parents[2].name.lower() == "engine" else None

    def forget_server(self, name: str) -> None:
        """Delete an abandoned ``name``'s files. Never the default server's, which
        have no ``<name>__`` before the session, nor a running one's."""
        if not name or name == DEFAULT_SOCKET or not self.abandoned(name):
            return
        try:
            files = [path for server, _, path in self.server_files() if server == name]
        except OSError:
            return
        for path in files:
            try:
                path.unlink()
            except OSError:
                pass

    # ---- views: a person's terminal, and the app's ----

    def attach_command(self, session: str, window: str | None) -> list[str]:
        """attach-session has no ``-T``, takes ``=name`` and not ``$3``, and ignores a
        window in the target: select-window first, then attach to the session."""
        if window is not None:
            select_window(window)
        return [*_base(), "attach-session", "-t", f"={session}"]

    def view_command(self, session: str, server: object = _THIS_SERVER) -> list[str]:
        """The app's view of a session, over plain pipes (no ConPTY): control mode,
        ``psmux -u -L <server> -C attach-session -t =<session>``. link-window and
        grouped sessions don't work, and a terminal client shares its active window
        with the others; a control client gets every window's output and sizes one
        window alone (``refresh-client -C @4:90x25``). The first screen comes from
        capture-pane -e. Closing its stdin doesn't end it: kill it. ``%window-close``
        can name a window that is still there: ask for the pane."""
        base = _base() if server is _THIS_SERVER else _argv(server)  # type: ignore[arg-type]
        return [*base, "-C", "attach-session", "-t", f"={session}"]

    def keep_no_view_log(self) -> None:
        """psmux's control client writes every command it is sent to
        ~/.psmux/cc_debug.log, so each key typed in a view, passwords included, and
        nothing turns that off. It goes on without the log when it can't open the
        file: a folder of that name is in its place. OSError when it can't be put there."""
        log_path = Path(os.environ.get("PSMUX_DATA_DIR") or Path.home() / ".psmux") / "cc_debug.log"
        if not log_path.is_dir():
            log_path.unlink(missing_ok=True)
            log_path.mkdir(parents=True, exist_ok=True)

    OUTPUT = re.compile(rb"%output (%\d+) (.*)", re.DOTALL)
    ESCAPED = re.compile(rb"\\(\\|[0-3][0-7]{2})")

    def view_output(self, line: bytes) -> tuple[str, bytes] | None:
        """``%output %2 a\\033[0m`` as psmux's pane id and the bytes (octal escapes
        undone); None for any other line."""
        m = self.OUTPUT.fullmatch(line.rstrip(b"\r\n"))
        if not m:
            return None
        return m[1].decode(), self.ESCAPED.sub(
            lambda e: b"\\" if e[1] == b"\\" else bytes([int(e[1], 8)]), m[2])

    VIEW_BYTES = 2000       # typed by one send-keys -H, three characters each: well within MAX_COMMAND

    def view_input(self, pane: str, data: bytes) -> list[tuple[str, ...]]:
        """The send-keys commands that type ``data`` exactly: ``-H`` and hex, in
        commands short enough to send. ``-l`` turns a CR into the text ``\\r``."""
        return [("send-keys", "-t", self.native(pane), "-H", *data[at:at + self.VIEW_BYTES].hex(" ").split())
                for at in range(0, len(data), self.VIEW_BYTES)]

    # When a person last typed in the app's view of a pane (epoch seconds): a pane option
    # the view sets, as a control client's client_activity stays at its start.
    TYPED = "@brindle_typed"

    def view_typed(self, *where: str, server: object = _THIS_SERVER) -> list[float]:
        """The TYPED times of the panes list-panes lists for ``where``."""
        out = _tmux("list-panes", *where, "-F", f"#{{{self.TYPED}}}", check=False, server=server).stdout
        return [float(t) for t in out.split() if t.isdigit()]

    def app_view_on(self, pane: str, server: object = _THIS_SERVER) -> bool:
        """The app's view (view_command) makes no session: it is a control client on the
        pane's own, listed as ``client_control_mode`` 1 with that session's name. Its
        ``pane_id`` is only the session's active pane, so any view of the session counts."""
        found = _tmux("display-message", "-p", "-t", pane, "#{pane_id}\t#{session_name}", check=False, server=server)
        at, _, session = found.stdout.strip().partition("\t")
        if found.returncode != 0 or at != pane or not session:     # a pane that is gone answers as the active one
            return False
        clients = _tmux("list-clients", "-F", "#{client_control_mode}\t#{session_name}", check=False, server=server)
        return clients.returncode == 0 and f"1\t{session}" in clients.stdout.splitlines()

    def is_app_view(self, control: str, session: str) -> bool:
        return control == "1"


def dialect_for(platform: str) -> Dialect:
    """The multiplexer dialect brindle uses on ``platform`` (a ``sys.platform``)."""
    return Psmux() if platform == "win32" else Dialect()


DIALECT: Dialect = dialect_for(sys.platform)


if __name__ == "__main__":      # what a pane on psmux runs (Psmux.pane_argv)
    sys.exit(Psmux().pane_main(sys.argv[1:]))
