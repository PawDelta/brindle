"""Who is on the other end of the daemon's Unix socket.

Agents run as the same OS user as the person, so they can read the token in
``daemon.json`` like anyone else. On the Unix socket the kernel names the
connecting process (LOCAL_PEERPID on macOS, SO_PEERCRED on Linux), so the
guard refuses a caller that is, or descends from, a live brindle agent's
process (its tmux pane, its CLI, its MCP server: see :mod:`brindle.procs`),
or one whose environment carries BRINDLE_AGENT_ID. A platform that names no
peer keeps token-only, as TCP does."""

from __future__ import annotations

import asyncio
import os
import re
import shutil
import socket
import struct
import sys
import time
from collections.abc import Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from threading import Lock

from brindle import procs
from brindle.daemon import process_probe

PEER_PID = "brindle.peer_pid"   # scope key: the pid of a Unix-socket caller
PEER_TCP = "brindle.peer_tcp"   # scope key: a TCP connection's (far end, this end), from its socket
SOL_LOCAL = 0                    # macOS <sys/un.h>
LOCAL_PEERPID = 2
PANE_TTL = 5.0
_pane_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="brindle-agent-panes")
_pane_lock = Lock()
# (when taken, agent_panes_stamp it was taken under, agent id -> pane pids)
_pane_cache: tuple[float, str, dict[str, list[int]]] | None = None
_pane_refresh: tuple[str, Future] | None = None


def peer_pid(sock) -> int | None:
    """The pid of the process connected to Unix socket ``sock``, or None
    where the OS doesn't say."""
    try:
        if sys.platform == "darwin":
            return struct.unpack("i", sock.getsockopt(SOL_LOCAL, LOCAL_PEERPID, 4))[0]
        if hasattr(socket, "SO_PEERCRED"):
            cred = sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
            return struct.unpack("3i", cred)[0]
    except OSError:
        pass
    return None


def tcp_ends(sock) -> tuple[tuple[str, int], tuple[str, int]] | None:
    """A TCP socket's (address, port) at the far end and at this one, as the
    kernel has them, or None for any other socket."""
    try:
        if sock.family not in (socket.AF_INET, socket.AF_INET6):
            return None
        far, near = sock.getpeername(), sock.getsockname()
        return (far[0], int(far[1])), (near[0], int(near[1]))
    except (OSError, AttributeError, IndexError, TypeError, ValueError):
        return None


def with_peer(base: type[asyncio.Protocol]) -> type[asyncio.Protocol]:
    """``base`` (one of uvicorn's HTTP or WebSocket protocols), handing each
    Unix-socket connection's peer pid to the app as ``scope[PEER_PID]``, and
    each TCP connection's own endpoints, as its socket has them, as
    ``scope[PEER_TCP]`` (``scope["client"]`` can be rewritten from a
    forwarding header: it names no caller)."""

    class PeerProtocol(base):  # type: ignore[valid-type, misc]
        def connection_made(self, transport) -> None:
            super().connection_made(transport)
            sock = transport.get_extra_info("socket")
            if sock is None:
                return
            key, value = PEER_TCP, tcp_ends(sock)
            if sock.family == socket.AF_UNIX:
                key, value = PEER_PID, peer_pid(sock)
            if value is None:
                return
            app = self.app

            async def app_with_peer(scope, receive, send) -> None:
                scope[key] = value
                await app(scope, receive, send)

            self.app = app_with_peer

    PeerProtocol.__name__ = PeerProtocol.__qualname__ = f"Peer{base.__name__}"
    return PeerProtocol


class _Panes(dict):
    """Agent id -> the pids of its panes, and the pid of the tmux server
    they are on (None when unknown)."""
    server: int | None = None


def _agent_panes() -> dict[str, list[int]]:
    """Live agents on this tmux server -> the pids of their panes."""
    from brindle import agents, tmux
    from brindle.db import DB

    db = DB()
    try:
        server = tmux.server_pid()
        panes = tmux.list_panes()
        owners = agents.pane_owners(db, panes)
        found = _Panes({a.id: tmux.window_pids(a.tmux_window) for a in db.list_agents()
                        if a.status not in ("done", "paused") and a.tmux_window
                        and agents.same_server(a, panes) and panes.get(a.tmux_window)
                        and agents.owns_pane(db, a, owners)})
        found.server = server
        return found
    finally:
        db.conn.close()


def _claude_daemon(p: procs.Proc) -> bool:
    """Claude Code's own daemon, which carries the environment of whoever
    started it. Its command line alone proves nothing (``exec -a "claude
    daemon"``): it must also be detached (its parent pid 1, launchd or init),
    and run Claude Code's executable, by the kernel's account. A process an
    agent starts has that agent's process for its parent, so it can't pass."""
    if p.ppid != 1 or not procs.is_daemon(p):
        return False
    from brindle import providers

    exe = process_probe.executable(p.pid)
    binary = providers.claude_binary()
    binary = shutil.which(binary) or binary
    if not exe or not os.path.isabs(binary):
        return False
    exe, binary = os.path.realpath(exe), os.path.realpath(binary)
    # A daemon started before an update runs the previous version's file.
    return exe == binary or os.path.dirname(exe) == os.path.dirname(binary)


def _ancestry(pid: int, identity: bool, *, climb: bool = False) -> Iterator[procs.Proc]:
    """``pid`` and then every one of its ancestors, read one process at a
    time: nothing when ``pid`` can't be read. ``identity`` reads each one's
    command line and environment too. Never cut short by what a process
    says of itself: an agent can write anything into a command line.
    ``climb``: an ancestor that can't be read (``login``, root's for this
    user; a nondumpable ``sshd-session``; another user's) is passed, with
    nothing said of it, to its parent, which the kernel gives for any
    process; else the walk ends there."""
    seen: set[int] = set()
    current = process_probe.process(pid, environment=identity, command=identity)
    while current is not None and current.pid not in seen:
        yield current
        seen.add(current.pid)
        current = _ancestor(current.ppid, identity, climb) if current.ppid > 1 else None


def _ancestor(pid: int, identity: bool, climb: bool) -> procs.Proc | None:
    try:
        found = process_probe.process(pid, environment=identity, command=identity)
    except OSError:
        if not climb:
            raise
        found = None
    if found is not None or not climb:
        return found
    parent = process_probe.identity(pid)
    return None if parent is None else procs.Proc(pid, parent[0], "")


def _launched_by(p: procs.Proc) -> str | None:
    """The agent whose environment, launch command or brindle MCP server
    makes ``p`` one of its processes (see :mod:`brindle.procs`)."""
    if (m := re.search(r"(?:^|\s)BRINDLE_AGENT_ID=(\S+)", p.text)):
        return m.group(1)
    if (aid := procs.root_agent(p)) is not None:
        return aid
    if procs.is_spare(p):
        for child in process_probe.children(p.pid):
            c = process_probe.process(child, environment=True, command=True)
            if c is not None and (aid := procs.root_agent(c)) is not None:
                return aid
    return None


def agent_caller(pid: int) -> str | None:
    """Why process ``pid`` is refused: it belongs to a brindle agent (it or an
    ancestor has BRINDLE_AGENT_ID in its environment, is an agent's CLI or
    brindle MCP server, or is one of a live agent's panes), or it can't be
    checked. None for anyone else's. Reads only ``pid``'s own ancestry, never
    the whole process table.

    The pane check covers the whole ancestry. What processes say of
    themselves counts for every ancestor below this process (known by its
    pid), except Claude Code's daemon itself (:func:`_claude_daemon`), which
    carries the environment of whoever started it. Being detached, it is
    always the top of the ancestry, so skipping it skips nothing else."""
    chain: set[int] = set()
    parents: set[int] = set()
    mine = False
    for i, p in enumerate(_ancestry(pid, identity=True, climb=True)):
        chain.add(p.pid)
        parents.add(p.ppid)
        if mine or (i and p.pid == os.getpid()):
            mine = True
        elif not (i and _claude_daemon(p)) and (aid := _launched_by(p)) is not None:
            return f"the caller runs under brindle agent {aid}"
    if not chain:
        # Gone already (a request sent before exiting) or not this user's:
        # unchecked is refused, or an agent could fire and exit.
        return "the caller can't be checked (it exited, or isn't this user's process)"
    owners = _pane_owners(chain, parents=parents)
    return next((f"the caller runs under brindle agent {aid}" for aid in sorted(owners)), None)


def coding_agent_marker(pid: int) -> str | None:
    """The coding-agent marker (active_ping.agent_marker: CLAUDECODE,
    CODEX_SANDBOX, ...) in the environment of process ``pid`` or one of its
    ancestors up to this one, as far as their environments can be read:
    None when none shows one, or none can be read. A caller that is this
    process is read from its environment as it is now."""
    from brindle import active_ping

    if pid == os.getpid():
        return active_ping.agent_marker(os.environ)
    seen: set[int] = set()
    try:
        while pid > 1 and pid not in seen and pid != os.getpid():
            seen.add(pid)
            found = process_probe.environment(pid)
            if found is None:
                return None
            ppid, environ = found
            if (marker := active_ping.agent_marker(environ)) is not None:
                return marker
            pid = ppid
    except Exception:  # noqa: BLE001 - an environment that can't be read shows no marker
        return None
    return None


# Coding agents' CLIs, by the file their process runs (Claude Code's own
# builds live under .../claude/versions/<version>): what a caller still runs
# under when it stripped the markers from its environment (env -i), and
# what shows through a shell whose environment macOS hides (a system
# binary's, /bin/zsh's and /bin/bash's included, reads as empty). An IDE
# (Antigravity, VS Code, Cursor) isn't one: a person's terminal in it runs
# under it just as its agent's commands do.
AGENT_EXECUTABLES = frozenset({"claude", "codex", "gemini", "cursor-agent", "opencode", "qwen", "agy",
                               "aider", "goose", "amp", "copilot", "crush", "cline", "droid", "auggie", "cn",
                               "openhands"})
_CLAUDE_BUILD = re.compile(r"/claude/versions/[^/]+$")
# Interpreters an agent CLI installed with npm or pip runs under (node
# .../bin/claude, python .../bin/aider): their script names the agent. Any
# case: macOS's framework Python runs as .../Python.app/Contents/MacOS/Python.
_INTERPRETER = re.compile(r"(node|nodejs|bun|deno|python[0-9.]*|pypy[0-9.]*)", re.IGNORECASE)
# The packages agent CLIs come in, as a script's path shows them.
AGENT_PACKAGES = ("@anthropic-ai/claude-code", "@google/gemini-cli", "@openai/codex", "opencode-ai",
                  "@qwen-code/", "@sourcegraph/amp", "aider-chat", "/aider/", "@github/copilot",
                  "@charmland/crush", "@augmentcode/auggie", "@continuedev/cli", "/openhands/")
# What a person's session starts from, by the file it runs: a terminal
# multiplexer's server (it detaches to launchd or init), and on Linux the
# terminal emulators, IDEs and brindle's own app a desktop starts (below the
# user's service manager or the desktop's shell). On macOS a terminal, an
# IDE or brindle's app is an app bundle launchd started.
MULTIPLEXERS = frozenset({"tmux", "screen"})
LINUX_TERMINALS = frozenset({
    "gnome-terminal-server", "kgx", "ptyxis", "ptyxis-agent", "konsole", "xfce4-terminal", "mate-terminal",
    "lxterminal", "qterminal", "tilix", "terminator", "terminology", "xterm", "uxterm", "urxvt", "rxvt",
    "kitty", "alacritty", "wezterm-gui", "foot", "st", "ghostty", "code", "code-oss", "codium", "cursor",
    "zed", "zed-editor", "brindle-desktop"})
# Root daemons that start a job of this user's for whoever scheduled it
# (an agent can write a crontab): never where a person's session starts.
SCHEDULERS = frozenset({"cron", "crond", "atd", "atrun", "anacron", "fcron"})


def _base(exe: str) -> str:
    name = os.path.basename(exe)
    return name[:-4] if name.lower().endswith(".exe") else name


def _agent_executable(pid: int) -> str | None:
    """The coding agent whose CLI process ``pid`` is: by the file it runs,
    or for an interpreter (node, python), by the name it gives itself
    (argv[0]: node's process.title, "claude") or the script it was given."""
    exe = process_probe.executable(pid)
    if not exe:
        return None
    name = _base(exe)
    if _CLAUDE_BUILD.search(exe):
        return "claude"
    if name in AGENT_EXECUTABLES:
        return name
    if (kind := _INTERPRETER.fullmatch(name)) is not None:
        argv = process_probe.arguments(pid) or []
        if argv and (title := _base(argv[0])) in AGENT_EXECUTABLES:
            return title
        return _agent_script(argv, kind.group(1).lower())
    return None


# The interpreters' options that take the next argument as their value (an
# option given as --name=value holds its own), so that value is never taken
# for the script: python's -W and -X (and -c, -m, handled apart, which may
# also hold it: -Wignore, -mfoo, -Bm foo), node's, bun's and deno's.
_PYTHON_VALUE = frozenset("cmWX")
_PYTHON_LONG_VALUE = frozenset({"--check-hash-based-pycs"})
# Node's: every option `node --help` (v22) shows with a required value, and
# older ones (policies). V8's take theirs only as --name=value.
_NODE_VALUE = frozenset({
    "-r", "--require", "--import", "--loader", "--experimental-loader", "-C", "--conditions", "--input-type",
    "--experimental-default-type", "--experimental-config-file", "--experimental-sea-config",
    "--experimental-test-isolation", "--build-snapshot-config", "--snapshot-blob", "--title", "--env-file",
    "--env-file-if-exists", "--inspect-port", "--debug-port", "--inspect-publish-uid", "--diagnostic-dir",
    "--disable-proto", "--disable-warning", "--dns-result-order", "--icu-data-dir", "--openssl-config",
    "--redirect-warnings", "--report-dir", "--report-directory", "--report-filename", "--report-signal",
    "--secure-heap", "--secure-heap-min", "--cpu-prof-dir", "--cpu-prof-name", "--cpu-prof-interval",
    "--heap-prof-dir", "--heap-prof-name", "--heap-prof-interval", "--heapsnapshot-signal",
    "--heapsnapshot-near-heap-limit", "--localstorage-file", "--max-http-header-size",
    "--max-old-space-size-percentage", "--network-family-autoselection-attempt-timeout",
    "--test-concurrency", "--test-coverage-branches", "--test-coverage-exclude", "--test-coverage-functions",
    "--test-coverage-include", "--test-coverage-lines", "--test-name-pattern", "--test-reporter",
    "--test-reporter-destination", "--test-shard", "--test-skip-pattern", "--test-timeout",
    "--tls-cipher-list", "--tls-keylog", "--trace-event-categories", "--trace-event-file-pattern",
    "--trace-require-module", "--unhandled-rejections", "--use-largepages", "--v8-pool-size",
    "--watch-kill-signal", "--watch-path", "--allow-fs-read", "--allow-fs-write", "--experimental-policy",
    "--policy-integrity"})
_BUN_VALUE = frozenset({
    "-r", "--require", "--preload", "--import", "--cwd", "-c", "--config", "--env-file", "--tsconfig-override",
    "-d", "--define", "-l", "--loader", "--main-fields", "--conditions", "--jsx-factory", "--jsx-fragment",
    "--jsx-import-source", "--jsx-runtime", "--port", "--install", "-F", "--filter", "--elide-lines",
    "--console-depth", "--shell", "--fetch-preconnect", "--max-http-header-size", "--dns-result-order",
    "--unhandled-rejections", "--title", "--user-agent"})
_DENO_VALUE = frozenset({
    "-c", "--config", "--import-map", "--lock", "--cert", "--location", "--seed", "--ext", "-L", "--log-level",
    "--preload", "--require", "--minimum-dependency-age", "--tunnel"})
# Code given on the command line, not a file (-e, --eval, -p, --print): no script.
_EVAL = frozenset({"-e", "--eval", "-p", "--print"})
# Subcommands the script comes after (bun run x.js, bun x pkg, deno run x.ts);
# any other subcommand runs no script of the caller's.
_RUNS_A_SCRIPT = {"bun": frozenset({"run", "x"}), "deno": frozenset({"run", "serve", "x"})}
_DENO_SUBCOMMANDS = frozenset({
    "add", "approve-scripts", "audit", "bench", "bundle", "cache", "check", "clean", "compile", "completions",
    "coverage", "deploy", "doc", "eval", "fmt", "help", "info", "init", "install", "jupyter", "lint", "lsp",
    "outdated", "publish", "remove", "repl", "run", "sandbox", "serve", "task", "test", "types", "uninstall",
    "update", "upgrade", "vendor", "x"})
_BUN_SUBCOMMANDS = frozenset({
    "run", "test", "x", "repl", "exec", "install", "i", "add", "a", "remove", "rm", "update", "outdated",
    "audit", "link", "unlink", "publish", "patch", "patch-commit", "pm", "info", "why", "build", "init",
    "create", "c", "upgrade", "help", "completions", "discord", "feedback"})


def _python_target(args) -> tuple[str, str] | None:
    """What python's command line runs: ("module", name) for -m, ("script",
    path), or None (-c, stdin, nothing)."""
    for arg in args:
        if arg == "--":
            return ("script", next(args, ""))
        if arg in _PYTHON_LONG_VALUE:
            next(args, None)
            continue
        if arg.startswith("--"):
            continue
        if arg == "-":
            return None
        if not arg.startswith("-"):
            return ("script", arg)
        for at, flag in enumerate(arg[1:], 2):     # -Bm foo, -Wignore, -X dev
            if flag in _PYTHON_VALUE:
                operand = arg[at:] or next(args, "")
                if flag == "c":
                    return None
                if flag == "m":
                    return ("module", operand)
                break
    return None


def _js_target(args, interpreter: str) -> str | None:
    """What node's, bun's or deno's command line runs: its script (a path,
    a package or a specifier holding one), or None (code given inline, a
    subcommand that runs no script, nothing)."""
    value = {"node": _NODE_VALUE, "bun": _BUN_VALUE, "deno": _DENO_VALUE}[interpreter]
    subcommands = {"bun": _BUN_SUBCOMMANDS, "deno": _DENO_SUBCOMMANDS}.get(interpreter, frozenset())
    first = True
    for arg in args:
        if arg == "--":
            return next(args, "")
        if arg.startswith("-") and arg != "-":
            option = arg.split("=", 1)[0]
            if interpreter == "node" and option.startswith("--"):
                option = option.replace("_", "-")     # node takes --icu_data_dir as --icu-data-dir
            if option in _EVAL:
                return None
            if "=" not in arg and option in value:
                next(args, None)
            continue
        if arg == "-":
            return None
        if first and arg in subcommands:
            first = False
            if arg in _RUNS_A_SCRIPT.get(interpreter, ()):
                continue
            return None
        return arg
    return None


def _agent_script(argv: list[str], interpreter: str) -> str | None:
    """The agent an interpreter's command line (``argv``, its own name
    first) runs: its script or ``-m`` module, found past the options (and
    their values) and a runner's subcommand, by its name (AGENT_EXECUTABLES)
    or the package its path is in (AGENT_PACKAGES)."""
    args = iter(argv[1:])
    family = "python" if interpreter.startswith(("python", "pypy")) else (
        "node" if interpreter.startswith("node") else interpreter)
    if family == "python":
        target = _python_target(args)
        if target is None:
            return None
        kind, arg = target
        if kind == "module":
            module = arg.split(".")[0]
            return module if module in AGENT_EXECUTABLES else None
        return _agent_file(arg)
    script = _js_target(args, family)
    return _agent_file(script) if script is not None else None


def _agent_file(arg: str) -> str | None:
    """The agent a script argument runs, by its file's name or its package."""
    name = _base(arg)
    name = name.rsplit(".", 1)[0] if name.endswith((".js", ".mjs", ".cjs", ".ts", ".py")) else name
    if name in AGENT_EXECUTABLES:
        return name
    return next((package.strip("/@") for package in AGENT_PACKAGES if package in arg), None)


def _session_origin(top: int, chain: list[int]) -> bool:
    """Whether the walk up from a caller to launchd or init (``chain``, the
    caller first, ``top`` the last, launchd's or init's own child) shows a
    person's session: it starts from a system daemon (``top`` none of whose
    credentials is this user's: sshd, a console's login; not a scheduler),
    a terminal multiplexer's server, or on macOS an app (a terminal, an
    IDE); on Linux a terminal emulator or an IDE is in it. A shell or a
    script launchd or init took over when its parent exited (detached:
    ``(brindle privacy on &)``) is none of these."""
    found = process_probe.identity(top)
    if found is None:
        return False
    exe = process_probe.executable(top) or ""
    name = _base(process_probe.name(top) or "")
    if os.getuid() not in found[1]:
        return bool(name) and name not in SCHEDULERS
    # iTerm2's session server (iTermServer-<version>, in its Application
    # Support folder) holds its shells under launchd, apart from the app.
    if name in MULTIPLEXERS or name.startswith("iTermServer"):
        return True
    if sys.platform == "darwin":
        return ".app/Contents/MacOS/" in exe
    return any(_base(process_probe.name(pid) or "") in LINUX_TERMINALS for pid in chain)


def coding_agent_refusal(pid: int, *, fail_closed: bool) -> str | None:
    """Why process ``pid`` counts as a coding agent's: a marker (CLAUDECODE,
    CODEX_SANDBOX, ...) in its environment or an ancestor's, or a coding
    agent's CLI among them (AGENT_EXECUTABLES, or an interpreter running
    one's script), all the way up to launchd or init. An ancestor whose
    environment can't be read (``login``, which runs as root for this user;
    Linux's nondumpable ``sshd-session: user@pts/0``; another user's
    process) is climbed past by its parent, which the kernel gives for any
    process, its CLI still checked; one whose environment reads as empty
    (macOS hides a system binary's) shows no marker. ``fail_closed`` (a
    turn-on: the ping, usage counts, the notice): a caller detached from
    whoever started it (``pid`` 1, launchd or init), gone, or whose
    ancestry can't be read is refused, saying why, and so is one whose
    ancestry doesn't start from a person's session (_session_origin: a
    shell launchd or init took over is none); else (a send) only a caller
    shown to be an agent's is. A caller that is this process is read from
    its environment."""
    from brindle import active_ping

    unknown = "who ran it can't be checked (it exited, was detached from its terminal, or isn't this user's)"
    if pid == os.getpid():
        marker = active_ping.agent_marker(os.environ)
        return None if marker is None else f"it runs under a coding agent ({marker} is set)"
    if pid <= 1:
        return unknown if fail_closed else None
    chain: list[int] = []
    try:
        while pid > 1 and pid not in chain:
            if pid == os.getpid():
                return None     # started by this process (the daemon), which checked its own caller
            chain.append(pid)
            if (name := _agent_executable(pid)) is not None:
                return f"it runs under a coding agent ({name})"
            try:
                found = process_probe.environment(pid)
            except OSError:     # this user's, but its environment is kept from us (nondumpable)
                found = None
            if found is None:
                parent = process_probe.identity(pid)
                if parent is None:      # gone: the walk can't be finished
                    return unknown if fail_closed else None
                pid = parent[0]
                continue
            ppid, environ = found
            if (marker := active_ping.agent_marker(environ)) is not None:
                return f"it runs under a coding agent ({marker} is set)"
            pid = ppid
        if not fail_closed or (pid <= 1 and _session_origin(chain[-1], chain)):
            return None
    except Exception:  # noqa: BLE001 - can't be read
        pass
    return unknown if fail_closed else None


def turn_on_refusal(pid: int) -> str | None:
    """Why process ``pid`` (for a command, its parent) may not turn the
    activity ping or usage counts on: it belongs to a brindle agent, found
    through its whole ancestry (agent_caller, which an agent can't strip
    as it can its own environment's markers), or to a coding agent
    (coding_agent_refusal), or it can't be checked (fails closed). An
    opt-out never asks."""
    if pid <= 1:
        return coding_agent_refusal(pid, fail_closed=True)
    try:
        refused = agent_caller(pid)
    except Exception:  # noqa: BLE001 - the pane check couldn't be taken
        return "who ran it can't be checked (brindle's agent panes couldn't be read)"
    return refused or coding_agent_refusal(pid, fail_closed=True)


def _pane_owners(chain: set[int], *, fresh_only: bool = False,
                 parents: set[int] | None = None) -> set[str]:
    """The agents one of whose pane processes is in ``chain``.

    A snapshot is fresh while younger than PANE_TTL and taken since the last
    new agent pane (brindle.procs.agent_panes_changed). An old one still
    shows that a pane is an agent's, which may only ever refuse a caller, so
    ``fresh_only`` (whoever grants authority by it) never trusts that. A
    fresh one shows that a pane isn't an agent's only once tmux confirms
    that none of ``chain``'s panes was split into an agent's window since
    (``parents``, the parent pids of ``chain``, spare that read when none
    is the snapshot's tmux server).
    Otherwise this waits for a new snapshot, shared by every caller, and
    raises if it can't be taken, so the guard answers "unavailable" rather
    than letting the caller through.
    """
    global _pane_cache, _pane_refresh
    stamp = procs.agent_panes_stamp()
    fresh: dict[str, list[int]] | None = None
    with _pane_lock:
        if _pane_refresh is not None and _pane_refresh[1].done():
            (taken, finished), _pane_refresh = _pane_refresh, None
            if not finished.cancelled() and finished.exception() is None:
                _pane_cache = (time.monotonic(), taken, finished.result())
        if _pane_cache is not None:
            when, taken, panes = _pane_cache
            current = taken == stamp and time.monotonic() - when <= PANE_TTL
            if (owners := _owners(panes, chain)) and (current or not fresh_only):
                return owners
            if current:
                fresh = panes
        if fresh is None:
            if _pane_refresh is None or _pane_refresh[0] != stamp:
                _pane_refresh = (stamp, _pane_executor.submit(_agent_panes))
            pending = _pane_refresh
    if fresh is not None:
        return _split_owners(fresh, chain, parents)
    panes = pending[1].result()
    with _pane_lock:
        if _pane_refresh is pending:
            _pane_cache = (time.monotonic(), pending[0], panes)
            _pane_refresh = None
    return _owners(panes, chain)


def _owners(panes: dict[str, list[int]], chain: set[int]) -> set[str]:
    return {aid for aid, pids in panes.items() if chain.intersection(pids)}


def _split_owners(panes: dict[str, list[int]], chain: set[int], parents: set[int] | None) -> set[str]:
    """The agents of ``panes`` (a fresh snapshot) one of whose windows holds,
    by tmux now, a pane in ``chain``: a pane split into an agent's own
    window since the snapshot (``tmux split-window -t "$TMUX_PANE"``) runs
    under the tmux server, not the agent, and is the agent's all the same.
    Every pane's first process is the server's child, so tmux is asked only
    when one of ``parents`` is the snapshot's server, or that is unknown or
    no longer running: a caller outside tmux (the app) costs no tmux call."""
    from brindle import tmux

    server = getattr(panes, "server", None)
    if server is not None and parents is not None and server not in parents:
        running = process_probe.process(server, command=True)
        if running is not None and "tmux" in running.text:
            return set()
    windows = tmux.pane_windows()
    if not (mine := {windows[pid] for pid in chain if pid in windows}):
        return set()
    return {aid for aid, pids in panes.items() if any(windows.get(pid) in mine for pid in pids)}


def caller_agents(pid: int) -> set[str]:
    """The live agents (in brindle's database, with a tmux pane brindle owns)
    one of whose pane processes ``pid`` descends from: empty when none, or it
    can't be checked. Only what brindle itself knows counts, never what a
    process says of itself (its environment, its command line), which an
    agent could set to pass for another, and only from a fresh snapshot of
    agent panes: an old one may name a pid that an exited pane's process
    had and another process has now. A permission hook holds requests only
    for these (brindle.daemon.holds), and a supervisor answers as one. Like :func:`agent_caller`, it
    reads only ``pid``'s own ancestry."""
    try:
        ancestry = list(_ancestry(pid, identity=False))
        chain, parents = {p.pid for p in ancestry}, {p.ppid for p in ancestry}
        return _pane_owners(chain, fresh_only=True, parents=parents) if chain else set()
    except Exception:
        return set()


# -- who is on the other end of a loopback TCP connection --------------------------------------
#
# The kernel names no TCP peer, so a route that must refuse agents on TCP too
# (the activity ping's notice and turn-ons, brindle.daemon.routes_active_ping)
# looks the connection up: the process of this user whose socket's own end is
# the client's address and whose other end is the daemon's.

TCP_LOOKUP_LIMIT = 5.0      # seconds lsof gets to name the process


def names_tcp_peers() -> bool:
    """Whether this platform can name a TCP peer (macOS with lsof, Linux's /proc)."""
    if sys.platform == "darwin":
        return bool(shutil.which("lsof") or os.path.exists("/usr/sbin/lsof"))
    return sys.platform.startswith("linux") and os.path.isdir("/proc/net")


def tcp_peer_pid(client: tuple[str, int], server: tuple[str, int]) -> int | None:
    """The pid of this user's process whose TCP socket runs from ``client``
    to ``server`` (both (address, port) as the daemon sees them), or None
    when it can't be found (it closed already, or the lookup failed)."""
    try:
        if sys.platform == "darwin":
            return _tcp_peer_lsof(client, server)
        if sys.platform.startswith("linux"):
            return _tcp_peer_proc(client, server)
    except Exception:  # noqa: BLE001 - not found
        return None
    return None


def _endpoint(host: str, port: int) -> str:
    import ipaddress

    return f"[{host}]:{port}" if ipaddress.ip_address(host).version == 6 else f"{host}:{port}"


def _tcp_peer_lsof(client: tuple[str, int], server: tuple[str, int]) -> int | None:
    from brindle import spawn

    lsof = shutil.which("lsof") or "/usr/sbin/lsof"
    mine, theirs = _endpoint(*client), _endpoint(*server)
    listing = spawn.read([lsof, "-w", "-n", "-P", "-a", "-u", str(os.getuid()), f"-iTCP@{mine}", "-Fpn"],
                         timeout=TCP_LOOKUP_LIMIT)
    pid = None
    for line in (listing.stdout or "").splitlines():
        if line.startswith("p") and line[1:].isdigit():
            pid = int(line[1:])
        elif line.startswith("n") and line[1:] == f"{mine}->{theirs}" and pid is not None:
            return pid
    return None


def _proc_address(hexed: str):
    import ipaddress

    host, _, port = hexed.partition(":")
    raw = bytes.fromhex(host)
    # Each 32-bit word in the kernel's byte order (little-endian on every host brindle runs on).
    raw = b"".join(raw[i:i + 4][::-1] for i in range(0, len(raw), 4))
    address = ipaddress.ip_address(raw)
    if address.version == 6 and address.ipv4_mapped is not None:
        address = address.ipv4_mapped
    return address, int(port, 16)


def _tcp_peer_proc(client: tuple[str, int], server: tuple[str, int]) -> int | None:
    import ipaddress

    def norm(end: tuple[str, int]):
        address = ipaddress.ip_address(end[0])
        if address.version == 6 and address.ipv4_mapped is not None:
            address = address.ipv4_mapped
        return address, int(end[1])

    mine, theirs = norm(client), norm(server)
    inode = None
    for table in ("/proc/net/tcp", "/proc/net/tcp6"):
        try:
            rows = open(table, encoding="ascii").read().splitlines()[1:]
        except OSError:
            continue
        for row in rows:
            fields = row.split()
            if len(fields) > 9 and _proc_address(fields[1]) == mine and _proc_address(fields[2]) == theirs:
                inode = fields[9]
                break
        if inode:
            break
    if not inode:
        return None
    target = f"socket:[{inode}]"
    for entry in os.listdir("/proc"):
        if not entry.isdigit():
            continue
        try:
            if os.stat(f"/proc/{entry}").st_uid != os.getuid():
                continue
            for fd in os.listdir(f"/proc/{entry}/fd"):
                if os.readlink(f"/proc/{entry}/fd/{fd}") == target:
                    return int(entry)
        except OSError:
            continue
    return None
