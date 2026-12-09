"""An agent's processes, wherever they run.

Closing an agent's tmux window isn't enough to stop it. Claude Code can host
the real session under its own background daemon (the pane holds only a
client), and the daemon pre-starts spare processes with the same arguments,
so the agent, its brindle MCP server and anything it started (a test run, a
dev server) can outlive the window.

The environment can't tell whose a process is: the daemon inherits the
environment of whichever agent first started it, and passes it to every
session it hosts, other agents' and the person's own. So an agent's
processes are found from what brindle sets explicitly:

- its tmux pane,
- any process whose command line carries the MCP config brindle launched it
  with (``"BRINDLE_AGENT_ID": "<id>"`` in Claude Code's --mcp-config,
  ``BRINDLE_AGENT_ID = "<id>"`` in Codex's mcp_servers.brindle.env): the pane's
  client and the daemon-hosted session alike. Only the first such config
  counts, parsed, as brindle passes its own before any prompt,
- its brindle MCP server (a command line that is ``brindle mcp``, whose
  environment brindle sets itself), and the pre-started spare that owns it, if
  that's what it hangs off,

never an id that text on a command line (a prompt quoting a diff, say) merely
mentions: a process is an agent's only on that positive evidence,

plus everything those started. Claude Code's daemon itself, this process and
its ancestors are never included.

Windows shows no environment, and a parent's pid there may be another process's
by now. So a parent counts only when it began first (windows_table), an agent's
pane is the launcher there that names the agent and this brindle home
(_launcher_of), never a pid psmux gives, and a process is ended only as the one
the list showed: its pid and when it began (end, pidctl.windows_end).
"""

from __future__ import annotations

import base64
import json
import logging
import ntpath
import os
import re
import shutil
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from brindle import filelock, pidctl, spawn, sweep_timing

# Seconds ``ps`` may take, waiting for room included (see brindle.spawn).
PS_LIMIT = 30.0
PROC = Path("/proc")   # Linux's process table; absent on macOS
log = logging.getLogger(__name__)


@dataclass
class Proc:
    pid: int
    ppid: int
    text: str    # command line, plus the process's environment
    cmd: str | None = None   # the command line alone (None: a hand-made table's ``text`` is one)
    birth: str | None = None   # when it was started (lineage); None in a plain table


def command_line(p: Proc) -> str:
    """``p``'s command line, without its environment: what it runs, not
    what it inherited (TMUX=, a PWD, whatever its parent had)."""
    return p.text.split(" BRINDLE_", 1)[0].strip() if p.cmd is None else p.cmd.strip()


def _ps(flags: str) -> dict[int, tuple[int, str]]:
    listing = spawn.read(["ps", flags, "-o", "pid=,ppid=,command="], timeout=PS_LIMIT).stdout
    out = {}
    for line in listing.splitlines():
        parts = line.split(None, 2)
        if len(parts) == 3 and parts[0].isdigit() and parts[1].isdigit():
            out[int(parts[0])] = (int(parts[1]), parts[2])
    return out


_cond = threading.Condition()
_arrived = threading.Condition()
_begun = 0          # reads of the table started
_done = 0           # the newest read finished
_reading = False
_waiting = 0        # callers waiting for a read someone else makes
_latest: dict[int, Proc] = {}


def table() -> dict[int, Proc]:
    """Every process of this user, as of a read that began after this call.

    Callers at the same moment share reads rather than each listing every
    process (on macOS two ``ps`` listings with every environment: a restart
    resumes sessions side by side, and five such listings at once took 2.8 s
    each where one alone took 0.1 s). A read already under way began before
    the caller came, so it isn't used: the caller waits for the next, which
    serves every caller that came meanwhile (never older than the call, as
    stopping a process by it needs)."""
    global _begun, _done, _reading, _waiting, _latest
    with _cond:
        need = _begun + 1
        while _done < need:
            if _reading:
                _waiting += 1
                with _arrived:      # for whoever counts the waiting (never the waiters themselves)
                    _arrived.notify_all()
                try:
                    _cond.wait()
                finally:
                    _waiting -= 1
                continue
            _reading = True
            _begun += 1
            mine = _begun
            _cond.release()
            try:
                found = _read_table()
            except BaseException:
                _cond.acquire()
                _reading = False
                _cond.notify_all()
                raise
            _cond.acquire()
            _latest, _done, _reading = found, mine, False
            _cond.notify_all()
        return dict(_latest)


@sweep_timing.timed("process_table")
def _read_table() -> dict[int, Proc]:
    if pidctl.WINDOWS:
        return windows_table()
    out: dict[int, Proc] = {}
    proc = PROC
    if (proc / "self" / "stat").exists():
        for d in proc.iterdir():
            if not d.name.isdigit():
                continue
            try:
                stat = (d / "stat").read_text()
                cmd = (d / "cmdline").read_bytes().replace(b"\0", b" ").decode(errors="replace")
                env = (d / "environ").read_bytes().replace(b"\0", b" ").decode(errors="replace")
            except OSError:
                continue
            ppid = int(stat.rsplit(")", 1)[1].split()[1])
            out[int(d.name)] = Proc(int(d.name), ppid, f"{cmd} {env}", cmd)
        return out
    # macOS (BSD ps): `e` appends each process's environment to its command,
    # with nothing to tell where one ends, so the command line is read apart.
    # A process that started between the two has no command line: it counts
    # as a command (see is_command), whatever its environment says.
    commands = _ps("xww")
    for pid, (ppid, text) in _ps("xeww").items():
        out[pid] = Proc(pid, ppid, text, commands.get(pid, (ppid, ""))[1])
    return out


class Unlisted(spawn.Busy):
    """Windows' process list can't be read, so which processes are whose is
    unknown: nothing was stopped, and asking again is safe."""


_WINDOWS_LIST = ("$ErrorActionPreference='Stop'; [Console]::OutputEncoding=[Text.Encoding]::UTF8; "
                 "Get-CimInstance Win32_Process | Select-Object ProcessId,ParentProcessId,CommandLine,"
                 "@{n='Began';e={if ($_.CreationDate) {$_.CreationDate.ToFileTimeUtc()}}} "
                 "| ConvertTo-Json -Compress")


def windows_table() -> dict[int, Proc]:
    """Every Windows process with its parent, its command line (no environment
    can be read) and its birth (microseconds, all the precision the list has).
    A parent's pid is never updated, and may be a newer process's by now: a
    parent that has gone, or that isn't known to have begun first, is given as
    0, which nothing has, so a walk down the tree never enters another's.
    Raises Unlisted when the list can't be read, never returning a partial one."""
    try:
        done = spawn.read(["powershell", "-NoProfile", "-NonInteractive", "-Command", _WINDOWS_LIST],
                          timeout=PS_LIMIT)
        if done.returncode:
            raise OSError(f"Get-CimInstance failed ({done.stderr.strip()[:200] or done.returncode})")
        rows = {row["ProcessId"]: row for row in json.loads(done.stdout) if row["ProcessId"]}
        if not (rows.get(os.getpid()) or {}).get("CommandLine"):
            raise OSError("it is incomplete: this process isn't in it")
    except (OSError, ValueError, TypeError, KeyError, spawn.Busy, subprocess.SubprocessError) as e:
        raise Unlisted(f"Windows' process list can't be read, so nothing was stopped: {e}") from e
    out = {}
    for pid, row in rows.items():
        cmd = (row["CommandLine"] or "").replace('\\"', '"')     # Windows' quoting inside an argument
        began, parent = row.get("Began"), rows.get(row["ParentProcessId"], {}).get("Began")
        real = began is not None and parent is not None and parent <= began
        out[pid] = Proc(pid, row["ParentProcessId"] if real else 0, cmd, cmd, _windows_birth(began))
    return out


def _windows_birth(began: int | None) -> str | None:
    """``began`` (Windows' ticks of 100 ns) as a Proc's birth."""
    return None if began is None else str(began // 10)


_LAUNCHER = re.compile(r'-I -m brindle\.tmux @brindle_agent "?([\w.-]+)"? "?[\w.-]+"? "?([\w=-]+)"?\s*$')


def _launcher_of(p: Proc) -> str | None:
    """The agent (``-``: none) whose pane on psmux ``p`` is the first process
    of, None when it isn't one this brindle home started (Psmux.pane_argv: the
    launch file it names is in the home)."""
    from brindle.config import brindle_home

    m = _LAUNCHER.search(command_line(p))
    try:
        spec = base64.urlsafe_b64decode(m[2]).decode() if m else ""
    except ValueError:
        return None
    home = os.path.dirname(os.path.dirname(spec))
    mine = os.path.normcase(os.path.abspath(brindle_home()))
    return m[1] if m and home and os.path.normcase(home) == mine else None


_PSMUX = frozenset({"psmux.exe", "pmux.exe", "tmux.exe"})


def _is_psmux(p: Proc) -> bool:
    """A psmux process. A server's panes are never those of the agent that
    started it, as a tmux server's aren't (it leaves the one that started it)."""
    m = re.match(r'\s*(?:"([^"]+)"|(\S+))', command_line(p))
    name = ntpath.basename(m[1] or m[2]).lower() if m else ""
    return name in _PSMUX or f"{name}.exe" in _PSMUX


def _ancestors(procs: dict[int, Proc]) -> set[int]:
    out, pid = set(), os.getpid()
    while pid in procs and pid not in out:
        out.add(pid)
        pid = procs[pid].ppid
    out.add(os.getpid())
    return out


def _is_daemon(p: Proc) -> bool:
    if pidctl.WINDOWS and _is_psmux(p):
        return True
    return bool(re.search(r"\bclaude daemon\b|\bdaemon run\b", command_line(p)))


# Where brindle's MCP config starts on a CLI's command line (mcp_server_spec):
# Claude Code's --mcp-config JSON, Codex's -c mcp_servers.brindle.env={...}.
_CONFIG_FLAG = re.compile(r"""--mcp-config[= ]["']?|mcp_servers\.brindle\.env=(\{[^}]*\})""")
# brindle's MCP server itself: mcp_server_spec's command, ``mcp`` its last argument.
_MCP_SERVER = re.compile(r'(?:-m brindle|\bbrindle(?:\.exe)?"?) mcp\s*$')
_MCP_MENTION = re.compile(r"-m brindle mcp\b|\bbrindle mcp\b")


def _environment(p: Proc) -> str:
    """``p``'s environment alone, never its command line: whatever a prompt
    on the command line quotes isn't in it. Empty where it isn't known: on
    Windows, or for a process that started between macOS's two ``ps`` reads
    (no command line to tell the two apart)."""
    if p.cmd is None:       # a hand-made table, or one process read alone (process_probe)
        at = p.text.find(" BRINDLE_")
        return p.text[at:] if at >= 0 else ""
    return p.text[len(p.cmd):] if p.cmd and p.text.startswith(p.cmd) else ""


def _launch_config(p: Proc) -> dict | None:
    """The environment brindle gave its MCP server in the config it launched
    ``p``'s CLI with, or None. Only the first config on the command line
    counts: brindle passes its own before the prompt, and a prompt (a diff
    under review, say) may quote anything after it."""
    cmd = p.text if p.cmd is None else p.cmd
    m = _CONFIG_FLAG.search(cmd)
    if m is None:
        return None
    try:
        if m[1] is None:        # Claude Code's JSON
            env = json.JSONDecoder().raw_decode(cmd, m.end())[0]["mcpServers"]["brindle"]["env"]
        else:                   # Codex's TOML inline table, its quotes escaped where a shell or Windows quoted it
            import tomllib

            body = m[1] if '\\"' not in m[1] else m[1].replace('\\"', '"')
            env = tomllib.loads(f"env = {body}")["env"]
    except (ValueError, KeyError, TypeError, IndexError):
        return None
    return env if isinstance(env, dict) else None


def _config_agent(p: Proc) -> str | None:
    """The agent whose CLI ``p`` is (or hosts, under Claude Code's daemon),
    by the MCP config brindle launched it with, for this brindle home only (a
    test run, or a second install, uses its own BRINDLE_HOME)."""
    env = _launch_config(p) or {}
    aid = env.get("BRINDLE_AGENT_ID")
    if isinstance(aid, str) and aid and env.get("BRINDLE_HOME") == os.environ.get("BRINDLE_HOME"):
        return aid
    return None


def _server_agent(p: Proc) -> str | None:
    """The agent ``p`` is the brindle MCP server of: its command line is
    brindle's MCP server, and its environment (which brindle set) names the
    agent and this brindle home. A command line that merely mentions an id,
    or a server whose environment can't be read, names none."""
    if p.cmd is not None:
        if not _MCP_SERVER.search(p.cmd):
            return None
    # One process read alone (daemon.process_probe) or a hand-made table:
    # where its command line ends isn't known, only that it runs brindle's server.
    elif not _MCP_MENTION.search(p.text):
        return None
    env = _environment(p)
    aid = re.search(r"(?:^|\s)BRINDLE_AGENT_ID=(\S+)", env)
    home = re.search(r"(?:^|\s)BRINDLE_HOME=(\S+)", env)
    return aid[1] if aid and (home[1] if home else None) == os.environ.get("BRINDLE_HOME") else None


def root_agent(p: Proc) -> str | None:
    """The agent ``p`` is a root process of, read from ``p`` alone (its text
    holds its command line and environment): a CLI launched with brindle's
    MCP config, or a brindle MCP server. :func:`agent_pids` finds the same
    roots by scanning every process."""
    return _config_agent(p) or _server_agent(p)


def is_spare(p: Proc) -> bool:
    """A pre-started spare session: a root when its brindle MCP server is."""
    return "bg-spare" in command_line(p)


def is_daemon(p: Proc) -> bool:
    """Claude Code's daemon (on Windows psmux too): what it hosts isn't the
    agent's that started it."""
    return _is_daemon(p)


def _panes_stamp() -> Path:
    from brindle.config import brindle_home

    return brindle_home() / "agent-panes.stamp"


def agent_panes_changed() -> None:
    """Note that an agent got a new tmux pane, so every process's cached
    snapshot of agent panes (brindle.daemon.peer) stops clearing callers."""
    path = _panes_stamp()
    path.parent.mkdir(parents=True, exist_ok=True)
    token = os.urandom(16).hex()
    tmp = path.with_name(f"{path.name}.{token}")
    tmp.write_text(token)
    os.replace(tmp, path)


def agent_panes_stamp() -> str:
    """Changes whenever :func:`agent_panes_changed` is called, in any process."""
    try:
        return _panes_stamp().read_text()
    except OSError:
        return ""


@sweep_timing.timed("process_agent_pids")
def agent_pids(agent_ids: set[str] | list[str], pane_pids: dict[str, list[int]] | None = None,
               procs: dict[int, Proc] | None = None, through_ancestors: bool = False) -> dict[str, set[int]]:
    """Process ids by agent. ``pane_pids``: agent id -> the pids of its tmux
    panes (taken before the window was closed). The caller's own ancestors are
    left out, so stopping an agent never signals the process doing it;
    ``through_ancestors`` (read-only discovery) walks through them instead, to
    find commands beside a hook running under the agent's CLI."""
    procs = table() if procs is None else procs
    skip = {os.getpid()} if through_ancestors else _ancestors(procs)
    children: dict[int, list[int]] = {}
    for p in procs.values():
        children.setdefault(p.ppid, []).append(p.pid)

    out: dict[str, set[int]] = {}
    for aid in set(agent_ids):
        roots = set()
        if pidctl.WINDOWS:      # psmux may give the pid of a pane's process that has ended
            roots.update(p.pid for p in procs.values() if _launcher_of(p) == aid)
        else:
            roots.update((pane_pids or {}).get(aid, []))
        for p in procs.values():
            if _config_agent(p) == aid:
                roots.add(p.pid)
            elif _server_agent(p) == aid:
                roots.add(p.pid)
                parent = procs.get(p.ppid)
                if parent and is_spare(parent):
                    roots.add(parent.pid)   # a pre-started spare made for this agent
        found, queue = set(), [r for r in roots if r in procs]
        while queue:
            pid = queue.pop()
            if pid in found or pid in skip or _is_daemon(procs[pid]):
                continue
            found.add(pid)
            queue.extend(children.get(pid, []))
        if found:
            out[aid] = found
    return out


_SHELLS = {"sh", "bash", "zsh", "fish", "dash", "ksh"}
_PLUMBING = re.compile(r"claude|brindle|\bmcp\b|tmux|node_modules|\bnpm exec\b|caffeinate")
_CLI_NAMES = {"codex", "agy", "antigravity", "opencode"}
_LAUNCHERS = {"node", "python", "python3", "npx"}


def _is_cli(cmd: str) -> bool:
    """Whether the command is a provider CLI itself: its executable (or the
    script a launcher runs) is named for it, not just mentioned in arguments."""
    words = cmd.split()
    for word in words[:1] + (words[1:2] if words and os.path.basename(words[0]) in _LAUNCHERS else []):
        if os.path.splitext(os.path.basename(word))[0] in _CLI_NAMES:
            return True
    return False


def descendants(roots: list[int], procs: dict[int, Proc] | None = None) -> set[int]:
    """``roots`` and every process they started, whatever they run: for a
    pane nobody owns any more, whose CLI carries no agent id to find it by."""
    procs = table() if procs is None else procs
    children: dict[int, list[int]] = {}
    for p in procs.values():
        children.setdefault(p.ppid, []).append(p.pid)
    found: set[int] = set()
    queue = list(roots)
    while queue:
        pid = queue.pop()
        if pid in found:
            continue
        found.add(pid)
        queue.extend(children.get(pid, []))
    return found - _ancestors(procs)


def running_commands(agent_id: str, pane_pids: list[int] | None = None,
                     procs: dict[int, Proc] | None = None) -> list[Proc]:
    """Processes of this agent that look like a command it started (a test
    run, a build, a sleep), not its CLI, its MCP servers, hooks or a bare shell."""
    procs = table() if procs is None else procs
    pids = agent_pids([agent_id], {agent_id: pane_pids or []}, procs,
                      through_ancestors=True).get(agent_id, set())
    return [procs[pid] for pid in pids if pid in procs and is_command(procs[pid])]


def is_command(p: Proc, inside: str | None = None) -> bool:
    """Whether ``p`` looks like a command (a test run, a build, a dev server),
    not a provider CLI, its MCP servers, hooks or a bare shell. Only its
    command line counts, never its environment. ``inside``: a folder (a
    worktree) whose paths count by their last part alone, so a
    ``node_modules`` or a "brindle" in the folder's own path doesn't make
    what runs from it plumbing."""
    cmd = command_line(p)
    for folder in sorted({inside, os.path.realpath(inside)}, key=len, reverse=True) if inside else ():
        cmd = re.sub(re.escape(folder.rstrip(os.sep)) + r"(?:/(\S*))?",
                     lambda m: os.path.basename(m.group(1) or "") or ".", cmd)
    first = os.path.basename(cmd.split(None, 1)[0]) if cmd else ""
    return not (first.lstrip("-") in _SHELLS or _PLUMBING.search(cmd) or _is_cli(cmd))


def all_agent_ids(procs: dict[int, Proc] | None = None) -> set[str]:
    """Every agent id some process is a root of (root_agent): named by the MCP
    config brindle launched a CLI with, or by a brindle MCP server's own
    environment. Never an id a prompt on some command line merely quotes."""
    procs = table() if procs is None else procs
    return {aid for p in procs.values() if (aid := root_agent(p))}


def _status(d: Path) -> dict[str, list[str]]:
    """``d/status`` (``/proc/<pid>/status``, readable by anyone) by field."""
    out = {}
    for line in (d / "status").read_text().splitlines():
        key, _, value = line.partition(":")
        out[key] = value.split()
    return out


# Processes of this user whose folder the kernel may refuse to show this user
# (systemd's user manager holds CAP_WAKE_ALARM, say) but which never live in a
# project folder, so a refusal of theirs keeps no worktree. By Name (as
# /proc/<pid>/status gives it), with why each qualifies.
NEVER_IN_A_PROJECT = {
    # The user's service manager (``systemd --user``): PID 1 starts it in /
    # for each logged-in user and it stays there; the services it starts are
    # processes of their own. It runs on nearly every Linux desktop and server.
    "systemd": "the user's service manager",
    # Both chdir to / when they daemonize, so they never hold a folder.
    "ssh-agent": "the SSH agent",
    "gpg-agent": "the GnuPG agent",
}


class Refused(OSError):
    """A process of this user whose folder can't be read: it could be in any
    worktree. ``name`` (its Name, or ``?``) and ``pid`` say which, so a
    refusal can name it."""

    def __init__(self, pid: int, name: str):
        super().__init__(f"the folder of process {name} (pid {pid}) can't be read")
        self.pid, self.name = pid, name


def _is_known_manager(name: str, status: dict[str, list[str]], argv0: str) -> bool:
    """Whether the process is one of NEVER_IN_A_PROJECT: systemd only as the
    user's manager (started by PID 1, argv[0] ``systemd``), not anything
    else that calls itself that."""
    if name not in NEVER_IN_A_PROJECT:
        return False
    return name != "systemd" or (status.get("PPid") == ["1"] and argv0 == "systemd")


def _argv0(d: Path) -> str:
    """The basename of argv[0] of the process at ``d``, or ``?``."""
    try:
        argv0 = (d / "cmdline").read_bytes().split(b"\0", 1)[0].decode(errors="replace")
    except OSError:
        return "?"
    return os.path.basename(argv0) or "?"


def _excused(d: Path, ignore: frozenset[str] = frozenset()) -> bool:  # posix-only: only cwds' /proc walk calls it, past its Windows raise
    """Whether the process at ``d`` (``/proc/<pid>``), whose folder this user
    was refused, can be left out of ``cwds``:

    - it runs with another's ids: a uid or gid (real, effective, saved or
      filesystem) other than this user's. That is one thing the kernel
      refuses it for (ptrace_may_access), though ``d`` shows this user as its
      owner when only its effective uid is this user's: a system service like
      that is no more this user's than a root process, which ``cwds`` leaves
      out too;
    - it has this user's ids but is a known process that never lives in a
      project folder (NEVER_IN_A_PROJECT), or one the person excused by name
      (``ignore``: a repo's ``live_check_ignore``, matched against its Name
      or the basename of its argv[0]).

    Anything else refused (capabilities, say, non-dumpable, or a security
    module refused it), or whose ids can't be read, can't be told: False.
    Except for a known or excused process, it logs one warning saying what
    the process is (``_describe``)."""
    try:
        status = _status(d)
        uids, gids = [int(u) for u in status["Uid"]], [int(g) for g in status["Gid"]]
    except (OSError, KeyError, ValueError) as e:
        log.warning("brindle: a process's folder can't be read and nor can its ids (%s), so it counts "
                    "as in use: %s", type(e).__name__, _describe(d, {}))
        return False
    slots = ("real", "effective", "saved", "filesystem")
    differ = [f"{kind} {slot} {n}" for kind, ids, mine in (("uid", uids, os.getuid()), ("gid", gids, os.getgid()))
              for slot, n in zip(slots, ids) if n != mine]
    if differ:
        log.warning("brindle: a process's folder can't be read, but it runs with another's ids (%s), so it "
                    "isn't this user's: %s", ", ".join(differ), _describe(d, status))
        return True
    name, argv0 = " ".join(status.get("Name", [])), _argv0(d)
    if _is_known_manager(name, status, argv0):
        log.debug("brindle: %s (pid %s) has a folder that can't be read, but never runs in a project",
                  NEVER_IN_A_PROJECT[name], d.name)
        return True
    if name in ignore or argv0 in ignore:
        log.debug("brindle: %s (pid %s) has a folder that can't be read; live_check_ignore excuses it",
                  name, d.name)
        return True
    log.warning("brindle: a process with this user's ids has a folder that can't be read, so it counts "
                "as in use: %s", _describe(d, status))
    return False


def _name(d: Path) -> str:
    """The Name of the process at ``d``, or ``?``."""
    try:
        return " ".join(_status(d).get("Name", [])) or "?"
    except OSError:
        return "?"


def _describe(d: Path, status: dict[str, list[str]]) -> str:  # posix-only: only _excused calls it
    """What the process at ``d`` is, for a log: its pid, Name, State, parent
    (pid and Name), ids, CapEff, NoNewPrivs, Seccomp, start (seconds since
    boot) and the basename of argv[0]. Nothing else of its command line and
    never its environment. Whatever can't be read shows as ``?``."""
    def field(st: dict[str, list[str]], key: str) -> str:
        return " ".join(st.get(key, [])) or "?"

    ppid, start = field(status, "PPid"), "?"
    try:
        after = (d / "stat").read_text().rsplit(")", 1)[1].split()   # fields 3 on
        ppid = after[1] if ppid == "?" else ppid
        start = f"{int(after[19]) / os.sysconf('SC_CLK_TCK'):.2f}s"   # field 22, in clock ticks
    except (OSError, IndexError, ValueError):
        pass
    try:
        parent = field(_status(PROC / ppid), "Name") if ppid.isdigit() else "?"
    except OSError:
        parent = "?"
    argv0 = _argv0(d)
    return (f"pid {d.name}, Name {field(status, 'Name')}, State {field(status, 'State')}, PPid {ppid} "
            f"({parent}), Uid {field(status, 'Uid')}, Gid {field(status, 'Gid')}, "
            f"CapEff {field(status, 'CapEff')}, NoNewPrivs {field(status, 'NoNewPrivs')}, "
            f"Seccomp {field(status, 'Seccomp')}, started {start} after boot, argv[0] {argv0}")


@sweep_timing.timed("process_cwds")
def cwds(ignore: frozenset[str] | set[str] | list[str] = frozenset()) -> dict[int, str]:
    """The current folder of every process of this user, whatever started it
    (a detached dev server, a shell on any tmux server or terminal). Raises
    OSError when it can't be told: a caller deciding whether something is in
    use must then assume it is: one process of this user it can't read
    (``Refused``; not one that exited during the scan, one running with
    another's ids, a known service manager or agent, nor one named in
    ``ignore``: see ``_excused``) or an lsof that failed part way. Windows:
    read from each process's memory (``_windows_cwds``)."""
    from brindle import wincwd

    ignore = frozenset(ignore)
    if wincwd.API is not None:   # Windows
        return _windows_cwds(wincwd.API, ignore)
    if pidctl.WINDOWS:           # Windows without a way to read them: unknown, never "nobody"
        raise OSError("can't read which folder each process is in here")
    proc = PROC
    if (proc / "self" / "cwd").exists():
        out: dict[int, str] = {}
        for d in proc.iterdir():
            if d.name.isdigit():
                try:
                    if d.stat().st_uid == os.getuid():
                        out[int(d.name)] = os.readlink(d / "cwd")
                except (FileNotFoundError, ProcessLookupError):
                    continue   # it exited meanwhile (or is a zombie): no folder to hold
                except PermissionError as e:
                    if not _excused(d, ignore):
                        raise Refused(int(d.name), _name(d)) from e
        return out
    lsof = shutil.which("lsof") or "/usr/sbin/lsof"
    try:
        listing = spawn.read([lsof, "-w", "-n", "-P", "-a", "-u", str(os.getuid()), "-d", "cwd", "-Fpn"],
                             timeout=PS_LIMIT)
    except (spawn.Busy, subprocess.SubprocessError) as e:
        raise OSError(f"lsof: {e}") from e
    if listing.returncode != 0:   # some process it couldn't look at: the rest isn't all
        raise OSError(f"lsof failed ({listing.stderr.strip() or listing.returncode})")
    out, listed = {}, []
    for line in listing.stdout.splitlines():
        if line.startswith("p") and line[1:].isdigit():
            listed.append(int(line[1:]))
        elif line.startswith("n") and listed:
            out[listed[-1]] = line[1:]
    if os.getpid() not in out or set(listed) - set(out):   # this process has a folder too
        raise OSError(f"lsof left out a process's folder ({listing.stderr.strip() or 'no error'})")
    return out


def _windows_cwds(api, ignore: frozenset[str]) -> dict[int, str]:
    """``cwds`` on Windows (``wincwd``): the folder of every process of this
    user, read from its memory. A process another user's token runs (a
    system service, say) is left out, as ``cwds`` leaves out another user's
    elsewhere, and so is a protected process (``wincwd.Protected``:
    Windows' or an antivirus's own signed helper, System included) and one
    Windows names no user for that this user may not open at all
    (``wincwd.Closed``). Any other is this user's: if its folder can't be
    read it raises ``Refused``, unless ``ignore`` names its image
    (``node.exe`` or ``node``). One that exited meanwhile holds nothing."""
    from brindle import wincwd

    me = api.me()
    out: dict[int, str] = {}
    for pid, name, sid in api.processes():
        if sid is not None and sid != me:
            continue    # another user's
        try:
            out[pid] = api.folder(pid)
        except wincwd.Gone:
            continue
        except wincwd.Protected:
            log.debug("brindle: %s (pid %s) is a protected process: its folder can't be read, and it never "
                      "runs in a project", name, pid)
            continue
        except (wincwd.Closed, OSError) as e:
            if isinstance(e, wincwd.Closed) and sid is None:
                continue    # whose Windows won't say, and not this user's: it could open its own
            if wincwd.image_names(name) & ignore:
                log.debug("brindle: %s (pid %s) has a folder that can't be read; live_check_ignore excuses it",
                          name, pid)
                continue
            log.warning("brindle: the folder of process %s (pid %s) of this user can't be read, so it counts "
                        "as in use: %s", name, pid, e)
            raise Refused(pid, name) from e
    if os.getpid() not in out:   # this process has a folder too: the list isn't all
        raise OSError("the process list left out this process's folder")
    return out


def alive(pid: int) -> bool:
    """Whether ``pid`` is a running process. On Linux a process that has
    exited but isn't reaped yet (a zombie, e.g. an orphan waiting on its
    new parent) still answers kill(0); it runs nothing, so it isn't alive."""
    try:
        pidctl.probe(pid)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    try:
        stat = (PROC / str(pid) / "stat").read_text()
    except OSError:   # no /proc (macOS), or it exited just now
        return True
    return stat.rpartition(")")[2].split()[:1] != ["Z"]


def terminate(pids: set[int] | list[int], grace: float = 3.0, owned: dict[int, str] | None = None) -> int:
    """SIGTERM, then SIGKILL whatever is left after ``grace`` seconds.
    Returns how many processes were signalled. ``owned`` (pid -> birth, from
    lineage): each signal goes only to a pid that is still the process its
    birth names, read for that pid alone just before its own signal is sent
    (birth_of), so a pid that came round again meanwhile (another's process,
    perhaps after an earlier signal of this batch ended the one it was) is
    spared. On Windows ``owned`` is needed (see end), and nothing is
    asked: what is still ``owned`` ends at once."""
    if pidctl.WINDOWS:
        if owned is None:
            raise ValueError("a Windows process is ended by its pid and birth")
        return pidctl.windows_end({pid: int(owned[pid]) for pid in pids if owned.get(pid)})

    def still(pid: int) -> bool:
        return owned is None or birth_of(pid) == owned.get(pid)

    sent = []
    for pid in pids:
        if not still(pid):
            continue
        try:
            pidctl.terminate(pid)
            sent.append(pid)
        except (ProcessLookupError, PermissionError):
            pass
    deadline = time.time() + grace
    while sent and time.time() < deadline and any(alive(p) for p in sent):
        time.sleep(0.1)
    for pid in sent:
        if alive(pid) and still(pid):
            try:
                pidctl.kill(pid)
            except (ProcessLookupError, PermissionError):
                pass
    return len(sent)


def stop(agent_ids: set[str] | list[str], pane_pids: dict[str, list[int]] | None = None,
         grace: float = 3.0) -> int:
    """Stop every process belonging to these agents. Returns how many. On
    Windows, Unlisted when it can't be told which those are."""
    if pidctl.WINDOWS:
        listed = table()
        found = agent_pids(agent_ids, pane_pids, listed)
        return end({p for pids in found.values() for p in pids}, listed)
    found = agent_pids(agent_ids, pane_pids)
    return terminate({p for pids in found.values() for p in pids}, grace)


def end(pids: set[int], listed: dict[int, Proc]) -> int:
    """End ``pids``, chosen from ``listed`` (a :func:`table`). On Windows only
    those that are still the processes listed, with what they have started
    since; one without a birth is left running."""
    if not pidctl.WINDOWS:
        return terminate(pids)
    owned = {pid: int(birth) for pid in pids if (birth := listed[pid].birth)}
    return pidctl.windows_end(owned, listed, _PSMUX)


def stop_panes(pane_pids: list[int]) -> int:
    """End the programs of panes nobody owns any more, and all they started.
    On Windows a pane's pid counts only while it is a launcher of this home."""
    if not pidctl.WINDOWS:
        return terminate(descendants(pane_pids))
    listed = table()
    return end(_tree(_launchers(pane_pids, listed), listed), listed)


def _launchers(pids: list[int], procs: dict[int, Proc]) -> list[int]:
    return [pid for pid in pids if pid in procs and _launcher_of(procs[pid])]


# -- panes closed with their processes left for later --------------------------------
#
# Closing a pane ends the CLI in it, and what that CLI started in a session of
# its own (a Bash tool's shell, a background job) is left with launchd as its
# parent: no agent's process tree reaches it any more, and its command line
# names no agent. A close that doesn't stop the processes first (a pause that
# leaves them to a cull, a batch of pauses on the daemon's way out, stale panes
# settled) notes here what ran under the panes, and the cull ends whatever of
# it was left that way (handed_orphans).

HANDED = "closing-procs.json"
HANDED_MAX_AGE = 24 * 3600.0     # a record this old is dropped: its pid may be anyone's by now


def _handed_path() -> Path:
    from brindle.config import brindle_home

    return brindle_home() / HANDED


def birth_of(pid: int, steady: bool = False) -> str | None:
    """The birth of the process ``pid`` is now (as lineage gives it), read
    for it alone; None when no process has that pid.

    ``steady``: the same string whoever reads it, for a birth one process
    records and another compares. It matters on macOS, where ps writes the date
    in the caller's locale and timezone; such a birth isn't lineage's."""
    if pidctl.WINDOWS:
        try:
            return _windows_birth(pidctl.windows_began(pid))
        except OSError:
            return None
    if (PROC / "self" / "stat").exists():
        try:
            boot = (PROC / "sys" / "kernel" / "random" / "boot_id").read_text().strip()
        except OSError:
            boot = "?"
        try:
            after = (PROC / str(pid) / "stat").read_text().rsplit(")", 1)[1].split()
        except (OSError, IndexError):
            return None
        return f"{boot}:{after[19]}" if len(after) > 19 else None
    env = {**os.environ, "LC_ALL": "C", "TZ": "UTC"} if steady else None
    started = spawn.read(["ps", "-o", "lstart=", "-p", str(int(pid))], env=env, timeout=PS_LIMIT).stdout.split()
    return " ".join(started) if len(started) == 5 else None


@sweep_timing.timed("process_lineage")
def lineage() -> dict[int, Proc]:
    """Every process with its parent, its command line and its birth (when
    the kernel started it: with the pid, who a process is), each process's
    three read together, so a parent and a command are never another
    process's that took the pid between two reads. A pid that comes round
    again has a later birth; a process that execs another program keeps its
    own. Linux: the start time in clock ticks since boot, with the boot's id,
    from one read of its stat (its command line is kept only if a second read
    finds the same birth); macOS: one ``ps`` listing, its start time to the
    second, a wall-clock date. Windows: its one list (windows_table)."""
    if pidctl.WINDOWS:
        return windows_table()
    out: dict[int, Proc] = {}
    if (PROC / "self" / "stat").exists():
        try:
            boot = (PROC / "sys" / "kernel" / "random" / "boot_id").read_text().strip()
        except OSError:
            boot = "?"
        for d in PROC.iterdir():
            if not d.name.isdigit():
                continue
            try:
                first = (d / "stat").read_text().rsplit(")", 1)[1].split()
                cmd = (d / "cmdline").read_bytes().replace(b"\0", b" ").decode(errors="replace").strip()
                again = (d / "stat").read_text().rsplit(")", 1)[1].split()
            except (OSError, IndexError):
                continue
            if len(first) > 19 and len(again) > 19 and first[19] == again[19]:   # field 22: starttime
                out[int(d.name)] = Proc(int(d.name), int(first[1]), cmd, cmd, f"{boot}:{first[19]}")
        return out
    listing = spawn.read(["ps", "-axww", "-o", "pid=,ppid=,lstart=,command="], timeout=PS_LIMIT).stdout
    for line in listing.splitlines():
        parts = line.split(None, 7)     # pid, ppid, then lstart's five words, then the command
        if len(parts) >= 7 and parts[0].isdigit() and parts[1].isdigit():
            cmd = parts[7] if len(parts) == 8 else ""
            out[int(parts[0])] = Proc(int(parts[0]), int(parts[1]), cmd, cmd, " ".join(parts[2:7]))
    return out


def _tree(roots: list[int], procs: dict[int, Proc]) -> set[int]:
    """``roots`` and what they started, as :func:`descendants`, but never
    Claude Code's daemon or anything under it (the sessions it hosts are
    other agents' too), nor this process or its ancestors."""
    children: dict[int, list[int]] = {}
    for p in procs.values():
        children.setdefault(p.ppid, []).append(p.pid)
    skip, found, queue = _ancestors(procs), set(), [r for r in roots if r in procs]
    while queue:
        pid = queue.pop()
        if pid in found or pid in skip or _is_daemon(procs[pid]):
            continue
        found.add(pid)
        queue.extend(children.get(pid, []))
    return found


def _update_handed(change) -> object:
    """Apply ``change`` to the records ({pid: [birth, noted at]}) under
    an exclusive lock, written to a temporary file of its own and moved into
    place; returns what ``change`` returned."""
    import json

    path = _handed_path()
    with filelock.locked(path.with_name(path.name + ".lock")):
        try:
            records = {int(k): v for k, v in json.loads(path.read_text()).items()}
        except (OSError, ValueError, AttributeError):
            records = {}
        result = change(records)
        tmp = path.with_name(f"{path.name}.{os.getpid()}.{os.urandom(4).hex()}")
        try:
            tmp.write_text(json.dumps({str(k): v for k, v in records.items()}))
            os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)
    return result


def hand_off(roots: list[int], now: float | None = None) -> int:
    """Note ``roots`` (the programs of panes about to close) and everything
    under them, for the cull to end what the close leaves behind. Returns how
    many processes were noted."""
    if not roots:
        return 0
    seen = lineage()     # parent and birth from the same read: the tree is the noted processes'
    now = time.time() if now is None else now
    if pidctl.WINDOWS:
        roots = _launchers(roots, seen)
    found = {pid: [seen[pid].birth, now] for pid in _tree(roots, seen) if seen[pid].birth}

    def add(records: dict) -> None:
        records.update(found)

    if found:
        _update_handed(add)
    return len(found)


def handed_orphans(now: float | None = None) -> dict[int, str]:
    """What closed panes left running (hand_off), to be ended at once
    (terminate with ``owned``), by pid with its birth: each noted process that is
    still the one noted (its birth) and whose noted parents lead to launchd
    (they lost the CLI that started them), with whatever it has started
    since (never Claude Code's daemon or what it hosts). Read as things are
    now, in one lineage read. What is returned is noted too, until a later
    look finds it gone; records of processes gone, or grown too old, are
    dropped."""
    if not _handed_path().exists():
        return {}
    now = time.time() if now is None else now

    def take(records: dict) -> dict[int, str]:
        current = lineage()
        for pid in [pid for pid, (birth, at) in records.items()
                    if pid not in current or current[pid].birth != birth or now - at > HANDED_MAX_AGE]:
            del records[pid]

        def orphaned(pid: int) -> bool:
            seen = set()
            while pid in records and pid not in seen:
                seen.add(pid)
                pid = current[pid].ppid
            return pid == (0 if pidctl.WINDOWS else 1)     # 0: its parent has gone (windows_table)

        out = {pid: current[pid].birth for pid in _tree([pid for pid in records if orphaned(pid)], current)
               if current[pid].birth}
        for pid, birth in out.items():
            records.setdefault(pid, [birth, now])   # started since the note: noted from here on
        return out

    return _update_handed(take)  # type: ignore[return-value]
