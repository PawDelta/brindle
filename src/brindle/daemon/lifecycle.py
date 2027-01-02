"""Starting, finding and stopping the daemon.

A start binds its sockets itself (so their permissions are brindle's, not the
server's defaults), makes a fresh token and writes ``~/.brindle/daemon.json``
(0600, or an ACL for this user alone on Windows: socket, port, token, version,
pid), which is how the app and ``daemon status`` / ``daemon stop`` find it. TCP
binds 127.0.0.1 only. Windows has only TCP, and no signal there reaches the
daemon's handlers: ``daemon stop`` asks it to stop instead (``POST
/v1/engine/stop`` with the token, StopRequests), and it stops as it does on
SIGTERM. The daemon exits on SIGTERM or that request, after
an upgrade of brindle's install (the app starts the new one), and with
``--idle-exit`` once nobody has used it for IDLE_SECONDS while no agent runs.
It removes its files on the way out.

The app's daemon (``--idle-exit``) is a job of the person's launchd that the
app loaded. It outlives the app (quit, force quit, restarted into an update):
the sessions it runs carry on, and the next app adopts it when its build matches.
Reopening the app onto a surviving daemon neither pauses sessions nor consumes
a resume record. It stops when an app of a newer build replaces it, at
``brindle daemon stop`` (``stop``), at logout, once its install has changed,
or once idle. With that job switched off the daemon is the app's own child:
the app stops it when it exits, and it stops itself once the app has gone
after a force quit (APP_PID_ENV). On its way out it pauses every session it runs
(``pause_for_exit``), as the person's Pause does, saying so meanwhile
(``say_pausing``: only then does whoever stops it wait more than a moment for
it to go), and the next daemon the app starts resumes them (``resume_after_start``).
Nothing else holds up its exit, not a second stop (``serve``, ``_run``, ``leave``)."""

from __future__ import annotations

import asyncio
import atexit
import contextvars
import gc
import ipaddress
import json
import logging
import os
import signal
import socket
import stat
import sys
import tempfile
import threading
import time
from collections import deque
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from pathlib import Path

import brindle
from brindle import (app_install, debuglog, filelock, pidctl, private_file, procs, spawn, sweep_timing,
                     upgrade)
from brindle.config import brindle_home
from brindle.daemon import peer

HOST = "127.0.0.1"
MACOS = sys.platform == "darwin"
IDLE_SECONDS = 600.0
WATCH_INTERVAL = 5.0     # seconds between the idle / upgrade checks
CODEX_HOOK_EVERY = 60.0  # seconds between looks at the Codex hook's trust (codex_hook.keep_trusted)
SHARED_DOCS_EVERY = 30.0  # seconds between bringing back what teammates wrote on shared plans
CULL_EVERY = 60.0       # seconds between cull sweeps when no sidebar has run one (cull.claim)
PROVIDER_SWITCH_EVERY = 30.0  # seconds between provider switch sweeps (offers, and automatic switches)
CODEX_HOOK_SETTLE = 120.0    # and how long another install's fresh trust is left alone
STOP_GRACE = 5.0         # seconds `daemon stop` waits before SIGKILL
SHUTDOWN_GRACE = 1.0     # seconds for requests on shutdown, within the app's replacement budget

log = logging.getLogger(__name__)


def _raise_file_limit() -> None:
    """Finder/launchd can give the daemon a soft limit of just 256 fds."""
    try:
        import resource
    except ImportError:     # Windows: no such limit
        return
    try:
        soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
        # An unlimited hard limit needn't mean an unlimited daemon; some
        # kernels also reject RLIM_INFINITY as the soft limit.
        target = 65536 if hard == resource.RLIM_INFINITY else min(hard, 65536)
        if soft != resource.RLIM_INFINITY and soft < target:
            resource.setrlimit(resource.RLIMIT_NOFILE, (target, hard))
    except (OSError, ValueError):
        log.warning("brindle: couldn't raise the daemon's file descriptor limit", exc_info=True)


# Collections, by generation: allocations between gen-0 collections (CPython's
# default 700), then gen-0 runs per gen-1 and gen-1 runs per gen-2.
GC_THRESHOLD = (20_000, 50, 100)


def tune_gc() -> None:
    """Keep the collector off the daemon's hot paths. Everything alive once
    the daemon has started (modules, the app, caches) goes to the permanent
    generation, out of every later collection, and collections come after
    more allocations. A live sample during the app's reads had the collector
    in ~17% of the samples that held the GIL, each collection stopping every
    other thread while it walked the whole heap."""
    gc.collect()
    gc.freeze()
    gc.set_threshold(*GC_THRESHOLD)


class DaemonError(Exception):
    pass


def info_path() -> Path:
    return brindle_home() / "daemon.json"


def socket_path() -> Path:
    return brindle_home() / "daemon.sock"


def read_info() -> dict | None:
    try:
        with private_file.open_shared(info_path()) as f:     # the daemon may replace it meanwhile
            info = json.loads(f.read())
    except (OSError, ValueError):
        return None
    return info if isinstance(info, dict) and isinstance(info.get("pid"), int) else None


def _is_daemon(pid: int) -> bool:
    """Whether ``pid`` is alive and still a brindle daemon (not a process
    that got the pid of one that died without cleaning up)."""
    if not procs.alive(pid):
        return False
    if pidctl.WINDOWS:      # no ps: the process that wrote daemon.json, by when it began
        info = read_info()
        try:
            return info is not None and info["pid"] == pid and info.get("began") == pidctl.windows_began(pid)
        except OSError:
            return False
    cmd = spawn.read(["ps", "-o", "command=", "-p", str(pid)], timeout=procs.PS_LIMIT).stdout
    return "brindle" in cmd and "daemon" in cmd


def running() -> dict | None:
    """``daemon.json`` of the daemon that runs now, or None."""
    info = read_info()
    return info if info and _is_daemon(info["pid"]) else None


# Seconds a look at a recorded daemon's listener may take (_refuses): well past the
# second or so Windows takes to report a refused loopback connection (it sends the SYN
# again after each reset), so a refusal there is never cut short and read as no answer.
CONNECT_LIMIT = 5.0


def _refuses(info: dict) -> bool:
    """Whether every listener ``info`` names refuses a connection now: nothing
    listens there. A daemon slow to answer still takes connections into its
    backlog (only a hung one with its queue full would refuse), and one that
    can't be reached for any other reason (no answer in time, no socket
    file) can't be told apart: neither counts."""
    listeners = []
    if info.get("socket") and not peer.TCP_ONLY:
        listeners.append((socket.AF_UNIX, str(info["socket"])))
    if isinstance(info.get("port"), int):
        listeners.append((socket.AF_INET, (HOST, info["port"])))
    for family, address in listeners:
        s = socket.socket(family, socket.SOCK_STREAM)
        s.settimeout(CONNECT_LIMIT)
        try:
            s.connect(address)
        except ConnectionRefusedError:
            continue
        except OSError:
            return False
        finally:
            s.close()
        return False
    return bool(listeners)


def _stopped_listening(info: dict) -> bool:
    """Whether the running daemon ``info`` names has stopped serving: its
    record says its sockets listened (Server.startup; one still starting
    doesn't), every listener it named refuses now, and it doesn't say it is
    pausing (say_pausing: an app's daemon closes its listener to pause its
    sessions). Pausing is read after the refusal: a daemon says so before it
    closes its listener, so one that began its pause meanwhile is seen. A
    plain ``brindle daemon`` (no --idle-exit) says nothing on its way out: one
    found in the second it drains is ended, with nothing of it lost, unless it
    is saving the sign-in (say_saving)."""
    return info.get("listening") is True and _refuses(info) and not _says_pausing(info["pid"]) \
        and not _says_saving(info["pid"])


def _end_stopped(info: dict) -> bool:
    """End the running daemon ``info`` names if it has stopped serving
    (``_stopped_listening``), so a start can take its place: it never answers
    again, and while it runs no other daemon may start (the app said "the
    brindle daemon is unreachable" until the person ended it by hand). All of
    it is read again right before it is ended: still this record, still a
    brindle daemon's process, still not listening. On Windows it is ended by
    the handle its start time is checked through, so a pid that came round
    again is left alone. True once it has been ended. Called under the
    lifecycle lock (prepare)."""
    if not _stopped_listening(info):
        return False
    pid = info["pid"]
    if read_info() != info or not _is_daemon(pid) or not _stopped_listening(info):
        return False
    log.warning("brindle: the daemon (pid %d) runs but no longer listens; ending it so a new one can start", pid)
    try:
        if pidctl.WINDOWS:
            return pidctl.windows_end({pid: info["began"] // 10}) == 1
        pidctl.kill(pid)
    except (OSError, KeyError, TypeError):
        log.warning("brindle: couldn't end the daemon (pid %d) that no longer listens", pid, exc_info=True)
        return False
    return True


def _private_dir(d: Path) -> None:
    """``d`` (brindle home, the socket's folder) made this user's alone: 0700, or on
    Windows an ACL of its own (never left to the interpreter: only CPython 3.12.4+
    gives ``mkdir(mode=0o700)`` one)."""
    private_file.make_dir(d)
    os.chmod(d, 0o700)      # POSIX: tightens one made before; Windows: only the read-only flag


@contextmanager
def _lifecycle_lock() -> Iterator[None]:
    """Serialize daemon startup and cleanup across processes."""
    home = brindle_home()
    _private_dir(home)
    lock = home / "daemon.lock"
    fd = os.open(lock, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        if pidctl.WINDOWS:     # its files have no such mode: its ACL says who may open it
            private_file.restrict_file(lock)
        else:
            os.fchmod(fd, 0o600)
        with filelock.held(fd):
            yield
    finally:
        os.close(fd)


def _socket_identity(path: Path) -> tuple[int, int] | None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISSOCK(info.st_mode):
        return None
    return info.st_dev, info.st_ino


def _unlink_socket_if_identity(path: Path, identity: tuple[int, int] | None) -> bool:
    """Unlink a socket only while it still has the captured device and inode."""
    if identity is None:
        return False
    try:
        current = path.lstat()
    except FileNotFoundError:
        return False
    if not stat.S_ISSOCK(current.st_mode):
        return False
    actual = current.st_dev, current.st_ino
    if actual != identity:
        return False
    path.unlink(missing_ok=True)
    return True


def _close_socket(sock: socket.socket, original_exc: BaseException, context: str) -> None:
    try:
        sock.close()
    except BaseException as cleanup_exc:
        original_exc.add_note(f"failed to close {context}: {cleanup_exc!r}")


def _bind_unix_with_identity(path: Path) -> tuple[socket.socket, tuple[int, int]]:
    _private_dir(path.parent)
    path.unlink(missing_ok=True)    # a dead daemon's; a live one is refused before this
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    # Not under a narrowed umask: that is every thread's. Nobody else reaches the socket
    # before the chmod either, in a folder of this user's alone (_private_dir).
    try:
        sock.bind(str(path))
    except BaseException as exc:
        _close_socket(sock, exc, "Unix socket descriptor")
        raise
    try:
        identity = _socket_identity(path)
    except BaseException as exc:
        _close_socket(sock, exc, "Unix socket descriptor")
        raise
    if identity is None:
        exc = OSError(f"Unix socket ownership identity is unknown for {path}")
        _close_socket(sock, exc, "Unix socket descriptor")
        raise exc
    try:
        os.chmod(path, 0o600)
    except BaseException as exc:
        _close_socket(sock, exc, "Unix socket descriptor")
        try:
            _unlink_socket_if_identity(path, identity)
        except BaseException as cleanup_exc:
            exc.add_note(f"failed to remove Unix socket {path}: {cleanup_exc!r}")
        raise
    return sock, identity


def bind_unix(path: Path) -> socket.socket:
    sock, _identity = _bind_unix_with_identity(path)
    return sock


def bind_tcp(port: int = 0) -> socket.socket:
    # TCP has no OS user boundary: it must never reach past this machine.
    if not ipaddress.ip_address(HOST).is_loopback:
        raise DaemonError(f"refusing to listen on {HOST}: the daemon binds loopback only")
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    # Windows: SO_REUSEADDR there lets any process bind the same port too and take
    # the daemon's connections, tokens and all; SO_EXCLUSIVEADDRUSE forbids it.
    try:
        sock.setsockopt(socket.SOL_SOCKET, getattr(socket, "SO_EXCLUSIVEADDRUSE", socket.SO_REUSEADDR), 1)
        sock.bind((HOST, port))
    except BaseException as exc:
        _close_socket(sock, exc, "TCP socket descriptor")
        raise
    return sock


def _write_private(path: Path, text: str) -> None:
    # A name no file has: one left by a dead process may be open to someone, and on
    # Windows a file another process has open can't be removed, so none is reused.
    fd, name = private_file.create_temp(path.parent, f".{path.name}.")
    tmp = Path(name)
    try:
        with os.fdopen(fd, "w") as f:
            f.write(text)
        private_file.replace(tmp, path)       # it keeps its mode or its ACL; readers open_shared
    except BaseException as exc:
        try:
            tmp.unlink(missing_ok=True)     # it may hold the token
        except BaseException as cleanup_exc:
            exc.add_note(f"failed to clean temporary file {tmp}: {cleanup_exc!r}")
        raise


def prepare(token: str, *, unix: bool = True, tcp: bool = False,
            sock_path: Path | None = None) -> tuple[list[socket.socket], dict]:
    """Bind the listening sockets and write ``daemon.json``. Refuses when a
    daemon already runs. Where the daemon has no Unix socket (peer.TCP_ONLY)
    it listens on TCP alone, whatever is asked for."""
    if peer.TCP_ONLY:
        unix, tcp = False, True
    if not (unix or tcp):
        raise DaemonError("nothing to listen on: drop --no-socket or add --tcp")
    with _lifecycle_lock():
        if (other := running()) and not _end_stopped(other):
            raise DaemonError(f"a brindle daemon is already running (pid {other['pid']})")
        _pausing_path().unlink(missing_ok=True)     # a daemon killed while it paused said so last
        if _says_saving(os.getpid()):       # a killed one that had this pid; another's may still be saving
            _saving_path().unlink(missing_ok=True)
        socks: list[socket.socket] = []
        info: dict = {"socket": None, "port": None, "token": token,
                      "version": brindle.__version__, "pid": os.getpid()}
        unix_identity: tuple[int, int] | None = None
        if pidctl.WINDOWS:
            info["began"] = pidctl.windows_began(os.getpid())     # for _is_daemon
        if MACOS:
            stamp = upgrade.install.start_stamp
            info["install_stamp"] = list(stamp) if stamp is not None else None
        try:
            if unix:
                path = sock_path or socket_path()
                sock, unix_identity = _bind_unix_with_identity(path)
                socks.append(sock)
                info["socket"] = str(path)
            if tcp:
                socks.append(bind_tcp())
                info["port"] = socks[-1].getsockname()[1]
            _write_private(info_path(), json.dumps(info, indent=2) + "\n")
        except BaseException as startup_exc:
            for s in socks:
                _close_socket(s, startup_exc, "startup socket")
            if unix and unix_identity is not None:
                try:
                    _unlink_socket_if_identity(path, unix_identity)
                except BaseException as cleanup_exc:
                    startup_exc.add_note(
                        f"failed to remove Unix socket {path}: {cleanup_exc!r}"
                    )
            raise
        return socks, info


def connection(info: dict | None) -> dict:
    """How a client reaches the daemon ``info`` describes (None: none runs),
    for ``brindle daemon --print-connection``. The token stays in
    ``daemon.json``: inside WSL, ``windows_info_path`` names that file as
    Windows sees it (``\\\\wsl$\\<distro>\\...``), where the Windows app reads
    the token before it calls ``url`` (WSL2 forwards localhost)."""
    path = info_path().absolute()     # BRINDLE_HOME may be relative; a UNC path can't be
    distro = os.environ.get("WSL_DISTRO_NAME")
    port = info.get("port") if info else None
    return {"running": info is not None,
            "pid": info["pid"] if info else None,
            "url": f"http://{HOST}:{port}" if port else None,
            "socket": info.get("socket") if info else None,
            "info_path": str(path),
            "windows_info_path": "\\\\wsl$\\" + distro + str(path).replace("/", "\\") if distro else None}


def cleanup(info: dict) -> None:
    """Remove this daemon's files, unless another daemon has replaced them."""
    with _lifecycle_lock():
        current = read_info()
        if current and current.get("pid") == info["pid"]:
            info_path().unlink(missing_ok=True)
        if info.get("socket") and (current is None or current.get("pid") == info["pid"]):
            Path(info["socket"]).unlink(missing_ok=True)


class Activity:
    """ASGI wrapper that counts open connections and when the last one ended."""

    def __init__(self, app) -> None:
        self.app = app
        self.open = 0
        self.last = time.monotonic()

    @property
    def state(self):
        """The wrapped app's state (heavy_read_lane), as if unwrapped."""
        return self.app.state

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] == "lifespan":
            await self.app(scope, receive, send)
            return
        self.open += 1
        try:
            await self.app(scope, receive, send)
        finally:
            self.open -= 1
            self.last = time.monotonic()


def _agents_running() -> bool:
    from brindle import agents, tmux
    from brindle.db import DB

    try:
        panes = tmux.list_panes()
        db = DB.reader()
        try:
            return (any(job.source == "owned" for job in db.list_active_jobs())
                    or any(agents.is_alive(a, panes) for a in db.list_live_agents()
                           if a.status != "paused"))
        finally:
            db.done()
    except Exception:
        return True     # can't tell: stay up rather than strand an app


RESUME_FILE = "resume-on-start.json"    # sessions from the last daemon shutdown, not the last app quit


def _resume_path() -> Path:
    return brindle_home() / RESUME_FILE


def _record_resume(entries: list[dict]) -> bool:
    """Replace the resume record with ``entries`` in one step: a reader sees
    the old record or the new one, never half of one. False when it couldn't
    be written: the old record, if any, is left as it was."""
    # Not one name per process: the way out and the recovery thread both record, and on
    # Windows a file one has open or is replacing can't be replaced by the other. Readers
    # (_read_resume) share delete, so the replace goes ahead while one has it open.
    try:
        _write_private(_resume_path(), json.dumps(entries))
    except OSError:
        log.warning("brindle: couldn't record the paused sessions for the next daemon", exc_info=True)
        return False
    return True


PAUSING_FILE = "daemon-pausing"     # the pid of the app daemon pausing on its way out (daemon.rs PAUSING_FILE)
PAUSE_BUDGET = 10.0     # seconds pause_for_exit may take (its stopper waits up to PAUSE_GRACE while it says it's pausing)


def _pausing_path() -> Path:
    return brindle_home() / PAUSING_FILE


def _read_pausing() -> str:
    """The pausing file's text, read as the app reads it: sharing delete on Windows, so
    say_pausing's replace goes ahead while it is open here."""
    with private_file.open_shared(_pausing_path()) as f:
        return f.read()


def say_pausing() -> None:
    """Tell whoever stops this daemon (the app, daemon.rs stop_daemon;
    ``brindle daemon stop``, stop) to give it time: it is on its way to
    pausing its sessions (pause_for_exit). Without this they kill it after a
    short wait."""
    try:
        _write_private(_pausing_path(), f"{os.getpid()}\n")
    except OSError:
        log.warning("brindle: couldn't say the daemon is pausing", exc_info=True)


def done_pausing() -> None:
    """The pause is over: the app's short wait applies again."""
    try:
        if _read_pausing().strip() == str(os.getpid()):
            _pausing_path().unlink()
    except OSError:
        pass


SAVING_FILE = "daemon-saving-sign-in"   # the pid of the daemon renewing the sign-in (daemon.rs SAVING_FILE)


def _saving_path() -> Path:
    return brindle_home() / SAVING_FILE


def say_saving(under_way: bool) -> None:
    """Tell whoever stops this daemon that a sign-in refresh is ``under_way`` (auth.on_rotation),
    or over: killed between the server's answer and its save, it would sign the person
    out, so they give it longer (_save_grace). Said while it lasts, the daemon stopping or not. OSError when it can't
    be said: no token is spent then."""
    if under_way:
        _write_private(_saving_path(), f"{os.getpid()}\n")
        return
    try:
        if _says_saving(os.getpid()):       # not a daemon's that took over while this one ends
            _saving_path().unlink(missing_ok=True)
    except OSError:     # at worst, a stop gives this daemon longer than it needs
        log.warning("brindle: couldn't say that the sign-in is saved", exc_info=True)


@contextmanager
def _exit_span(step: str):
    began = time.monotonic()
    try:
        yield
    finally:
        debuglog.recovery_timing(log, "daemon exit %s wall_ms=%.1f", step,
                                 (time.monotonic() - began) * 1000)


def pause_for_exit(recovery: Recovery | None = None) -> list[str]:
    """The app's daemon on its way out: every running session on this
    daemon's own tmux server is paused as the person's Pause does
    (agents.pause: windows closed, work kept), for the next daemon to bring
    back (resume_after_start). An app quitting while this daemon survives
    does not enter this path.
    A session on another tmux server (a demo's, a test's, another home's
    daemon's) is not this daemon's to pause: its windows aren't reachable from
    here, and its workspace's session name may name some other session here.

    The record of what is paused, with the server each session is on, is
    written before the pause, so a pause cut short (a tmux failure, the
    daemon killed mid-way) still leaves its sessions to recover: each stays
    on the record, with its count of tries, until the next start's reconcile
    with tmux confirms it, so whatever this pause leaves open is settled
    there. No record, no pause: a session paused with nothing to bring it back would stay
    paused, so one that can't be recorded is left running. Processes the
    panes hosted are left to a detached cull: the time to go is short (the
    next start stops what the cull left, resume_after_start). A pause that
    fails is only logged. Returns the roots paused.

    Whoever stops the daemon waits for this (daemon.rs PAUSE_GRACE, stop's), so it is quick and has
    an end: the sessions are paused all at once (agents.record_pauses, then
    agents.close_paused: a few tmux commands in all, not a few per
    session), and what isn't closed after PAUSE_BUDGET seconds (a tmux
    server that stopped answering) is left as a pause cut short.

    ``recovery``: this daemon's own start bringing sessions back
    (resume_after_start), stopped first: nothing is launched past this
    pause, and what it hadn't brought back yet is recorded again with the
    rest."""
    from brindle import agents, tmux
    from brindle.db import DB
    from brindle.service import sessions as svc

    try:
        # What is still to be brought back, by this daemon's start or the next: recorded again.
        with _exit_span("stop recovery"):
            unresumed = (recovery.stop() if recovery else []) + (_read_resume() or [])
        record_began = time.monotonic()
        db = DB()
        try:
            roots = [a for a in db.list_agents() if a.parent_id is None and a.mode == "interactive"
                     and a.status not in ("done", "paused") and agents.same_server(a)]
            server = tmux.current_server()
            left, seen = [], {root.id for root in roots}
            tries = {e["id"]: e.get("tries") for e in reversed(unresumed)}      # stopping is no fresh start for them
            # A record can outlive recovery (a missing worker, or a manual resume).
            # Once the whole session is back at work, this pause begins a new
            # recovery, rather than spending an old attempt budget again. A chat
            # still starting or missing any worker keeps its count across starts.
            for root in roots:
                if (tries.get(root.id) and root.status in ("idle", "processing", "waiting")
                        and agents.panes_match(db, root.id, set())):
                    tries.pop(root.id)

            def recorded(session: str) -> dict:
                return {"id": session, "server": server, **({"tries": tries[session]} if tries.get(session) else {})}

            for entry in unresumed:
                root = db.get_agent(entry["id"])
                if (entry["id"] not in seen and entry.get("server") == server
                        and root is not None and root.status == "paused"):
                    left.append(recorded(entry["id"]))
                    seen.add(entry["id"])
            if not roots and not left:
                _resume_path().unlink(missing_ok=True)
                return []
            entries = [recorded(root.id) for root in roots]
            if not _record_resume(left + entries) or not roots:
                return []
            _record_window_size()       # before the windows close; after the record, which matters more
            closings = agents.record_pauses(db, [entry["id"] for entry in entries])
        finally:
            db.conn.close()
            debuglog.recovery_timing(log, "daemon exit record pauses wall_ms=%.1f",
                                     (time.monotonic() - record_began) * 1000)
        finished = threading.Event()

        def close() -> None:
            try:
                db = DB()       # its own: SQLite connections stay on their thread
                try:
                    agents.close_paused(db, closings)
                finally:
                    db.conn.close()
                finished.set()
            except Exception:  # noqa: BLE001 - the next start finishes it
                log.warning("brindle: couldn't pause the running sessions on the way out", exc_info=True)

        worker = threading.Thread(target=close, name="brindle-pause-for-exit", daemon=True)
        with _exit_span("close session windows"):
            worker.start()
            worker.join(PAUSE_BUDGET)
        if not finished.is_set():
            if worker.is_alive():
                log.warning("brindle: the sessions weren't paused within %gs; the next start finishes it",
                            PAUSE_BUDGET)
            return []
        with _exit_span("dispatch cull"):
            svc.cull_detached()
        return [entry["id"] for entry in entries]
    except Exception:  # noqa: BLE001 - leaving must not fail over this
        log.warning("brindle: couldn't pause the running sessions on the way out", exc_info=True)
        return []


def _read_resume(*, strict: bool = False) -> list[dict] | None:
    """Read the resume entries. Cleanup uses strict reads: a missing record
    is empty, while an unreadable or malformed record returns None."""
    try:
        with private_file.open_shared(_resume_path()) as f:     # _record_resume may replace it meanwhile
            entries = json.loads(f.read())
    except FileNotFoundError:
        return [] if strict else None
    except (OSError, ValueError):
        return None
    if not isinstance(entries, list):
        return None if strict else []
    valid = [e for e in entries if isinstance(e, dict) and isinstance(e.get("id"), str)]
    return None if strict and len(valid) != len(entries) else valid


WINDOW_SIZE_FILE = "agent-window-size"      # the size recovered windows start at (_record_window_size)


def _window_size_path() -> Path:
    return brindle_home() / WINDOW_SIZE_FILE


def _record_window_size() -> None:
    """The size the agents' windows were last shown at, for the next start:
    no view is attached while it brings them back and the daemon has no
    terminal, so they would come back at tmux's 80x24 and the resumed chats
    draw there. Kept when nothing can be read now. A hint: failing is only logged."""
    from brindle import tmux

    try:
        size = tmux.agent_window_size()
        if size:
            _write_private(_window_size_path(), json.dumps(size))
    except (tmux.TmuxError, OSError):
        log.warning("brindle: couldn't record the agents' window size", exc_info=True)


def _read_window_size() -> tuple[int, int] | None:
    """What _record_window_size kept, or None when there is nothing usable."""
    try:
        cols, rows = json.loads(_window_size_path().read_text())
    except (OSError, ValueError, TypeError):
        return None
    return (cols, rows) if isinstance(cols, int) and isinstance(rows, int) and cols > 0 and rows > 0 else None


VIEWED_FILE = "viewed-session"      # the session the app last showed (record_viewed)


def _viewed_path() -> Path:
    return brindle_home() / VIEWED_FILE


def record_viewed(root_id: str) -> None:
    """The app is showing session ``root_id``: the next start brings it back
    first, alone (resume_after_start). Replaced in one step, through a staging
    file of its own, so a reader sees one session or the other, never half."""
    path = _viewed_path()
    try:
        fd, staged = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    except OSError:
        log.warning("brindle: couldn't record the session on screen", exc_info=True)
        return
    try:
        with os.fdopen(fd, "w") as f:
            f.write(root_id)
        os.replace(staged, path)
    except OSError:
        Path(staged).unlink(missing_ok=True)
        log.warning("brindle: couldn't record the session on screen", exc_info=True)


def _read_viewed() -> str | None:
    """The session the app last showed, or None when none is recorded or it
    can't be read (a hint only: recovery goes on without it)."""
    try:
        return _viewed_path().read_text().strip() or None
    except (OSError, ValueError):
        return None


RESUME_WAIT = 5.0     # seconds the way out waits for a start's resume still under way (Recovery)
LAUNCH_WAIT = 8.0      # and in all, launches under way included (within daemon.rs PAUSE_GRACE, with PAUSE_BUDGET)
RESUME_STALL = 120.0   # seconds with no session finished after which a start stops waiting (a resume that hangs)
RESUME_TRIES = 2       # starts that may fail to bring one session back before it is left paused
# Sessions a start brings back at once (resume_after_start). Each holds its thread until
# its panes are running (spawn.wait_for_room still holds a launch the machine has no room for).
RESUME_PARALLEL = 12
RESUME_BUSY_WAIT = 3.0  # seconds a session other than the person's own waits on a machine short of CPU only
RESUME_PROMPT_WAIT = 90.0   # seconds a session's own follow-up waits for Claude's input box (_after_prompt)


class Recovery:
    """One daemon's resume_after_start as its own pause_for_exit sees it: the
    daemon may be stopped while it still brings sessions back. Once it is
    stopping, no further session is launched; the way out waits (up to
    RESUME_WAIT) for those under way and leaves the rest for the next start.

    Every launch of a resume is counted in ``launches``, under ``launch_lock``
    (launching, the gate agents.resume holds from a launch's first change of
    what runs to its end, not over its preflight), and stop waits for that
    count to reach none once ``stopping`` is set: sessions launch side by
    side, the launches under way finish before stop returns, and none begins
    after, however long a resume was held up, so the way out's pause sees
    every session launched. Only a launch that hangs (LAUNCH_WAIT) is left
    behind, and whatever it opens is the next start's to reconcile.

    The record stays on disk throughout: a session leaves it only once its
    reconcile has confirmed its panes (settled), so a daemon that dies at any
    point leaves the next start what is still to do. ``pending`` is those
    whose turn in this start isn't over, ``lanes`` those not yet begun."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.launch_lock = threading.Lock()
        self.launches = 0               # launches under way, under launch_lock
        self.launch_ended = threading.Condition(self.launch_lock)
        self.stopping = threading.Event()
        self.idle = threading.Event()
        self.idle.set()
        self.sweeps_ready = threading.Event()
        self.sweeps_ready.set()      # the event loop reads this without taking recovery.lock
        self.record: list[dict] = []    # what is on disk: sessions not confirmed back yet
        self.pending: list[dict] = []   # those whose turn in this start isn't over
        self.returning: set[str] = set()  # eligible sessions queued or launching in this start
        # The record's sessions as the daemon found it, until this start has sorted out which it brings
        # back (``returning``): from the daemon's first answer they read as resuming, not paused (expect).
        self.expected: set[str] | None = None
        self.released: set[str] = set()   # those whose chat runs: shown back while their workers come
        self.members: set[str] = set()    # all this start brings back, released or finished too (brought)
        self.lead_id: str | None = None   # the session opened before the update, for startup sweep priority
        self.startup_swept = False        # the first git sweep was handed out: later ones aren't batched
        self.outcomes: dict[str, str] = {}   # per expected root: released, failed, skipped or finished
        self.root_ids: set[str] = set()      # roots tracked in progress()["roots"] for this start
        self.head = threading.Event()   # the first session is back (or its turn ended): the rest may start
        self.lanes: deque[list[dict]] = deque()     # those whose turn hasn't begun, under lock
        self.total = 0                  # how many entries the record had
        self.handed_over = False        # stop has returned: the record is the way out's now
        self.ordered = False            # ``lanes`` is in place: a prioritize moves them at once
        self.wanted: list[str] = []     # sessions opened before then, in order, under lock
        self.born = time.monotonic()    # the daemon's start (serve makes it just before serving): the log's +0

    def at(self) -> float:
        """Seconds since this daemon's start, for recovery's timing log."""
        return time.monotonic() - self.born

    def _save(self) -> bool:
        if self.handed_over:
            return False
        if self.record:
            return _record_resume(self.record)
        _resume_path().unlink(missing_ok=True)
        return True

    def trying(self, entry: dict) -> bool:
        """``entry``'s session is about to be brought back: counted on disk
        first, or it isn't (False), lest it kill the daemon at every start."""
        with self.lock:
            entry["tries"] = entry.get("tries", 0) + 1
            return self._save()

    def settled(self, entry: dict) -> None:
        """``entry``'s session is as it should be: nothing is left to do for it."""
        with self.lock:
            self.record.remove(entry)
            self._save()

    def finished(self, entry: dict, outcome: str | None = None) -> None:
        """``entry``'s turn in this start is over, back or not."""
        with self.lock:
            self.pending.remove(entry)
            self.returning.discard(entry["id"])
            if entry["id"] not in self.released:
                if outcome in ("failed", "skipped"):
                    self.outcomes[entry["id"]] = outcome
                else:
                    self.outcomes.setdefault(entry["id"], outcome or "finished")

    def expect(self, ids: Iterable[str]) -> None:
        """The sessions this start will bring back, read as the daemon starts, before it serves
        (expect_on_start): until resume_after_start has its own say, they are the ones it is
        bringing back (resuming, progress), so the app never sees them paused in between."""
        with self.lock:
            self.expected = set(ids)
            self.members = set(self.expected)
            self.root_ids = set(self.expected)

    def brought(self) -> list[str]:
        """Every session this start brings back (or brought: released, finished and after it has
        ended), for the app: a row it read before one came back can't say so (meta)."""
        with self.lock:
            return sorted(self.members)

    def release(self, root_id: str) -> bool:
        """Session ``root_id``'s chat pane runs: it is shown as back (resuming,
        progress), though it stays on the record, and pending, until its whole
        reconcile is over. Whether this released it (False: already was)."""
        with self.lock:
            if root_id in self.released:
                return False
            self.released.add(root_id)
            self.returning.discard(root_id)
            self.outcomes[root_id] = "released"
            return True

    def resuming(self) -> set[str]:
        """Sessions this start is bringing back, until their attempt ends."""
        with self.lock:
            if self.stopping.is_set():
                return set()
            if self.expected is not None:
                return set(self.expected)
            return set() if self.idle.is_set() else set(self.returning)

    def next_lane(self) -> list[dict] | None:
        with self.lock:
            return self.lanes.popleft() if self.lanes else None

    def prioritize(self, root_id: str) -> None:
        """Bring session ``root_id``'s lane to the front of those not yet begun
        (the person has opened it). Nothing, if it has begun or none is under way.
        Opened before the start has put its sessions in order, it goes first
        once it has (order)."""
        with self.lock:
            if not self.ordered:
                self.wanted.append(root_id)
                return
            self._forward(root_id)

    def _forward(self, root_id: str) -> list[dict] | None:
        for lane in self.lanes:
            if any(e["id"] == root_id for e in lane):
                self.lanes.remove(lane)
                self.lanes.appendleft(lane)
                return lane
        return None

    def order(self, lanes: deque[list[dict]]) -> None:
        """The start's ``lanes`` in place, behind any session opened meanwhile."""
        with self.lock:
            self.lanes, self.ordered = lanes, True
            for root_id in self.wanted:
                self._forward(root_id)

    def progress(self) -> dict | None:
        """How far the start's resume has come (the app's "3 of 6"): sessions
        finished with, whether they came back or not, and those tmux hasn't yet
        confirmed back. None when none is under way."""
        with self.lock:
            if self.expected and self.idle.is_set():
                return {"done": 0, "total": len(self.expected), "pending": sorted(self.expected),
                        "roots": {rid: self.outcomes.get(rid, "pending") for rid in sorted(self.expected)},
                        "finished": []}
            if self.idle.is_set() or not self.total:
                return None
            pending_ids = {e["id"] for e in self.pending}
            tracked = self.root_ids | set(self.outcomes) | pending_ids
            return {"done": self.total - len(self.pending), "total": self.total,
                    "pending": [e["id"] for e in self.record if e["id"] not in self.released],
                    "roots": {rid: self.outcomes.get(rid, "pending") for rid in sorted(tracked)},
                    "finished": sorted(tracked - pending_ids)}

    def sweeps_open(self, now: float | None = None) -> bool:
        """Whether background checks may run, without taking the recovery lock.

        A resume record write can hold ``lock`` across I/O, so sweep callers use
        this event/deadline instead of ``progress()``. The deadline is the
        existing stall bound from recovery start, even if recovery is stuck
        before its coordinator can clean up.
        """
        return self.sweeps_ready.is_set() or (time.monotonic() if now is None else now) >= self.born + RESUME_STALL

    @contextmanager
    def launching(self):
        """One launch of a resume: never once the daemon is stopping
        (agents.Cancelled instead)."""
        from brindle import agents

        with self.launch_lock:
            if self.stopping.is_set():
                raise agents.Cancelled("the daemon is stopping")
            self.launches += 1
        try:
            yield
        finally:
            with self.launch_lock:
                self.launches -= 1
                self.launch_ended.notify_all()

    def stop(self) -> list[dict]:
        """Stop resuming; once those under way are done (or RESUME_WAIT has
        passed, and LAUNCH_WAIT for a launch that hangs), the entries still to
        resume. Nothing is launched after it returns."""
        began = time.monotonic()
        self.stopping.set()
        self.head.set()     # sessions waiting for the first to come back see the stop at once
        if not self.idle.wait(RESUME_WAIT):
            log.warning("brindle: a session still being resumed after %gs on the way out; "
                        "the next start resumes it again", RESUME_WAIT)
        with self.launch_lock:      # the launches under way end first; any later one sees stopping
            if not self.launch_ended.wait_for(lambda: self.launches == 0,
                                              max(0.0, began + LAUNCH_WAIT - time.monotonic())):
                log.warning("brindle: a launch still under way after %gs on the way out", LAUNCH_WAIT)
        with self.lock:
            self.handed_over = True
            return list(self.record)


def _most_recent_first(db, entries: list[dict]) -> list[dict]:
    """``entries``, the session last at work first. Not by status_since: the
    pause that recorded them set that, all at the same moment. What happened
    before the pause is in the event bus; a session whose events have been
    pruned hasn't done anything lately, and goes by when it was started."""
    def active(entry: dict) -> float:
        root = db.get_agent(entry["id"])
        if root is None:
            return 0.0
        return db.last_activity(root.id, root.status_since or time.time()) or root.created_at

    return sorted(entries, key=active, reverse=True)


def _lanes(db, entries: list[dict]) -> deque[list[dict]]:
    """``entries`` (in order) as work for resume_after_start's threads, one
    lane per tmux session: sessions sharing one come back one after another,
    as the first launch creates it (tmux.ensure_session)."""
    lanes: dict[str, list[dict]] = {}
    for entry in entries:
        root = db.get_agent(entry["id"])
        ws = db.get_workspace(root.workspace_id) if root else None
        lanes.setdefault(ws.tmux_session if ws else entry["id"], []).append(entry)
    return deque(lanes.values())


@contextmanager
def _timed(steps: list[str], step: str):
    """Note in ``steps`` how long ``step`` took and how it ended, however it
    ended: the step that fails may well be the slow one."""
    from brindle import agents

    began, outcome = time.monotonic(), "failed"
    try:
        yield
        outcome = "ok"
    except agents.Cancelled:
        outcome = "cancelled"
        raise
    finally:
        steps.append(f"{step} {time.monotonic() - began:.2f}s ({outcome})")


def _resume_session(db, entry: dict, server: str | None, recovery: Recovery, env: dict[str, str],
                    *, waited: float = 0.0, on_chat_up=None) -> bool:
    """One idempotent reconcile of ``entry``'s session against tmux, on its
    thread's own ``db``, safe to run again after a crash at any point: what
    runs is left, what shouldn't is closed, what is missing is launched, and
    the session leaves the record only once tmux confirms it. Whether it was
    brought back. Raises agents.Cancelled once the daemon is stopping. Under
    the session's resume lock, against a sign-in sweep's or the person's resume."""
    from brindle import agents, sessions, signin_pause

    with agents.resume_lock(entry["id"]):
        root = db.get_agent(entry["id"])
        if root is None or root.status == "done":       # closed meanwhile (failed isn't: its pane may well be alive)
            recovery.settled(entry)
            return False
        if db.mark(root.id, sessions.TRANSFERRED_TO) or db.unused_launch(root.id):    # the switch sweep's to stop
            recovery.settled(entry)
            return False
        if entry.get("server") != server or not agents.same_server(root):
            log.info("brindle: session %s is on another tmux server; not resumed here", root.id)
            recovery.settled(entry)
            return False
        tree = agents.tree(db, root.id)
        # What the sign-in sweep holds is its own: it alone knows the account each may come back under.
        held = set(signin_pause.paused_for_signin())
        if entry.get("tries", 0) > RESUME_TRIES:    # nothing more is launched, and it isn't left half-running
            if not agents.panes_match(db, root.id, held):
                log.warning("brindle: session %s isn't resumed: tried %d times", root.id, RESUME_TRIES)
                agents.settle_panes(db, [a for a in tree if a.status != "done"], keep=False)
            recovery.settled(entry)
            return False
        steps: list[str] = [f"room {waited:.2f}s"]     # how long it waited for the machine to have room
        size = _read_window_size()
        chat_up = False

        def chat_released() -> None:
            nonlocal chat_up
            chat_up = True
            if on_chat_up is not None:
                on_chat_up()

        try:
            with _timed(steps, "resume"):
                agents.resume(db, root.id, only={a.id for a in tree} - held, settle=True, on_chat_up=chat_released,
                              gate=recovery.launching, recovery_env=env, **({"window_size": size} if size else {}))
        finally:
            # A warning, so it's seen: the daemon's log is its stderr (app-daemon.log), warnings only.
            debuglog.recovery_timing(log, "brindle: session %s recovery: %s", root.id, ", ".join(steps))
        if not chat_up and root.id not in held:
            latest = db.get_agent(root.id)
            if latest is not None and latest.tmux_window and latest.status not in ("paused", "done", "failed", "exited"):
                chat_released()
        if agents.panes_match(db, root.id, held):
            recovery.settled(entry)
        return True


def _await_resume_prompt(db, root_id: str, recovery: Recovery, until: float) -> bool:
    """Whether Claude's input box came up in session ``root_id``'s pane by
    ``until`` (RESUME_PROMPT_WAIT on). SessionStart marks it idle before a
    large conversation has finished loading; neither that status nor a live
    pane means its prompt is up. Read the pane using the provider's existing input detection,
    outside the resume/launch locks. False once the daemon is stopping, or for
    other providers and headless sessions (they keep their own readiness path).

    A chat whose live pane the reconcile kept (settle_panes: the last daemon's
    pause cut short, its Claude Code never stopped) is 'unknown': its screen
    gives it its true status first (agents.read_kept, as for its kept
    workers). Idle, its prompt is up; at work, False: the turn under way ends
    with a Stop hook, which releases the queue then (agents._chat_turn_ended).
    Still unreadable at the end, the cull's sweep reads it again.
    """
    from brindle import agents, providers, tmux

    while not recovery.stopping.is_set():
        root = db.get_agent(root_id)
        if (root is None or root.provider != "claude" or root.headless or root.mode != "interactive"
                or root.status not in ("starting", "idle", "processing", "waiting", "unknown")
                or not root.tmux_window):
            return False
        left = until - time.monotonic()
        if left <= 0:
            return False
        if root.status == "unknown":
            state = agents.read_kept(db, root)
            if state in ("processing", "waiting"):
                return False
            if state is None:   # unreadable, or it changed between reads: looked at again
                recovery.stopping.wait(min(left, 0.5))
                continue
            root = db.get_agent(root_id) or root
        try:
            screen = sweep_timing.run("resume_prompt_capture", tmux.capture, root.tmux_window,
                                      lines=40, server=agents.server_of(root))
            if providers.get_provider(root.provider).input_ready(screen):
                return True
        except tmux.TmuxError:
            pass   # a transient capture failure must not announce that it is ready
        recovery.stopping.wait(min(left, 0.5))
    return False


def _read_kept_workers(db, root_id: str, recovery: Recovery, until: float) -> None:
    """Give each worker and reviewer of session ``root_id`` whose live pane the
    reconcile kept (agents.kept_unread) its true status from its screen, by
    the chat's own read (agents.read_kept): each read once, even when the
    chat's wait used up the time, then again until ``until``. One still
    unreadable then stays 'unknown' for the cull's sweep to read."""
    from brindle import agents

    while not recovery.stopping.is_set():
        kept = [a for a in agents.tree(db, root_id) if a.id != root_id and agents.kept_unread(a)]
        if not kept:
            return
        for a in kept:
            if recovery.stopping.is_set():
                return
            agents.read_kept(db, a)
        left = until - time.monotonic()
        if left <= 0:
            return
        recovery.stopping.wait(min(left, 0.5))


def _after_prompt(root_id: str, recovery: Recovery) -> threading.Thread:
    """What of session ``root_id``'s return needs Claude's input box, off
    recovery's path: the session is back as soon as its panes run (the
    terminal shows Claude loading its conversation in place), and this waits
    for the prompt on a thread of its own, then delivers what was queued for
    the chat meanwhile (agents.flush), unless the daemon is stopping. Returns
    the thread (``recovery.stopping`` ends it).

    The turn the pause cut short ran no Stop hook, so nothing else releases
    what the person queued in the chat while it ran (chat.on_turn_end): its
    head goes in now, as at a turn's end, under this start's own turn id. A
    turn end or a second follow-up at the same moment respects the delivery
    in flight and finds the item gone; a repeat of this start's id releases
    nothing more. An inbox message delivered first makes the chat busy: the
    item then waits for that turn's end. So does mail a person's chat is
    woken with rather than typed into (agents.mail_turn_starting): flush only
    pokes it, and the item waits for the end of the turn the waiter starts.

    A chat the reconcile kept running (agents.kept_unseen), whatever status
    the cut-short pause did or didn't record, never stopped: its turn's end
    is seen, by its Stop or its screen read (agents.read_kept, which the wait
    for its prompt makes), and that releases its head. The follow-up
    releases nothing of its own for it, so
    a Stop that moved the chat on before the follow-up first looked can't
    have a second item typed in as the first one's turn starts. Its workers
    and reviewers kept running are read too, within the same
    RESUME_PROMPT_WAIT (_read_kept_workers)."""
    from brindle import agents, chat
    from brindle.db import DB

    resumed_turn = f"resume:{os.getpid()}:{recovery.born:.6f}"

    def follow() -> None:
        until = time.monotonic() + RESUME_PROMPT_WAIT
        try:
            db = DB()
        except Exception:  # noqa: BLE001 - the next flush (a hook, the sweep) delivers it instead
            log.warning("brindle: couldn't follow session %s's prompt", root_id, exc_info=True)
            return
        try:
            root = db.get_agent(root_id)
            kept = root is not None and agents.kept_unseen(db, root)
            if _await_resume_prompt(db, root_id, recovery, until) and not recovery.stopping.is_set():
                if db.pending_count(root_id):
                    agents.flush(db, root_id)
                # A waiter may have taken the mail before the look above too: one read decides.
                if not kept and not agents.mail_turn_starting(db, root_id):
                    chat.on_turn_end(db, root_id, resumed_turn)
        except Exception:  # noqa: BLE001 - as above
            log.warning("brindle: couldn't deliver session %s's queue once its prompt was up", root_id,
                        exc_info=True)
        try:
            _read_kept_workers(db, root_id, recovery, until)
        except Exception:  # noqa: BLE001 - the cull's sweep reads them again
            log.warning("brindle: couldn't read session %s's kept workers", root_id, exc_info=True)
        finally:
            db.conn.close()

    thread = threading.Thread(target=follow, name=f"brindle-resume-prompt-{root_id[:8]}", daemon=True)
    thread.start()
    return thread


def _join(threads: list[threading.Thread], recovery: Recovery, headed: Callable[[], bool]) -> None:
    """Wait for ``threads``, or until no session has finished for RESUME_STALL
    seconds: what hangs mustn't keep the app waiting or its progress up for
    good. Give other lanes a turn if the viewed session stalls before opening
    its chat. Hung sessions stay on the record for the next start."""
    finished, since = -1, 0.0
    while alive := [t for t in threads if t.is_alive()]:
        left = len(recovery.pending)    # only a count, as it stands: not worth holding the work up for
        if left != finished:
            finished, since = left, time.monotonic()
        wait = since + RESUME_STALL - time.monotonic()
        if wait <= 0:
            if len(alive) > 1 and headed():
                log.warning("brindle: viewed session stalled for %gs; starting other recovery lanes", RESUME_STALL)
                since = time.monotonic()
                continue
            log.warning("brindle: no session came back for %gs; %d left to the next start", RESUME_STALL, left)
            return
        alive[0].join(min(wait, 1.0))


def _returning(db, entries: list[dict], server: str | None) -> set[str]:
    """Those of the record's ``entries`` a start brings back: tried fewer than
    RESUME_TRIES times, recorded on and still on this daemon's tmux ``server``,
    not closed, and not held by the sign-in sweep (its own to bring back)."""
    from brindle import agents, sessions, signin_pause

    held = set(signin_pause.paused_for_signin())
    return {entry["id"] for entry in entries
            if entry.get("tries", 0) < RESUME_TRIES and entry.get("server") == server
            and (root := db.get_agent(entry["id"])) is not None
            and root.status != "done" and not db.mark(root.id, sessions.TRANSFERRED_TO) and not db.unused_launch(root.id)
            and agents.same_server(root) and root.id not in held}


def expect_on_start(recovery: Recovery) -> None:
    """Before the daemon serves: the sessions its start will bring back, from
    the record and the DB as they are now (_returning), so its first answer
    already shows those as resuming and the rest as paused, never one, then
    the other. Read in full if the DB can't be: shown resuming, until the start
    has sorted them out, rather than paused."""
    from brindle import tmux
    from brindle.db import DB

    entries = _read_resume() or []
    if not entries:
        return
    try:
        db = DB()
    except Exception:  # noqa: BLE001 - the start reads them again
        log.warning("brindle: couldn't read which sessions come back before serving", exc_info=True)
        recovery.expect(e["id"] for e in entries)
        return
    try:
        recovery.expect(_returning(db, entries, tmux.current_server()))
    except Exception:  # noqa: BLE001 - as above
        log.warning("brindle: couldn't read which sessions come back before serving", exc_info=True)
        recovery.expect(e["id"] for e in entries)
    finally:
        db.conn.close()


def resume_after_start(recovery: Recovery | None = None) -> list[str]:
    """Recover sessions before optional timing authorization can contact the backend."""
    with debuglog.recovery_timings():
        return _resume_after_start(recovery)


def _resume_after_start(recovery: Recovery | None = None) -> list[str]:
    """Bring back the sessions on the record (pause_for_exit), each by one
    reconcile with tmux (_resume_session). A session stays on the record until
    tmux confirms it, so a start that dies leaves the rest to the next; each is
    counted as tried first, so one that can't come back isn't tried at every
    start. None that the person has closed meanwhile is resumed, and only those
    on this daemon's own tmux server, recorded there and still there.

    Up to RESUME_PARALLEL sessions come back at once, the one last at work
    first (_most_recent_first), each when the machine has room for it
    (spawn.wait_for_room): for the person's own (interactive) sessions,
    only critical memory pressure holds them, a machine short of CPU doesn't
    (the person is waiting for them; workers keep their gate, spawn.no_room);
    sessions sharing a tmux session go one after
    another (_lanes). A session that fails doesn't hold up the others.
    The session the app showed last (record_viewed) comes back first, alone:
    the others start once its chat's pane runs, its turn ends, or it stalls, and
    then come back beside each other. That adds its launch to theirs (a
    10.8 s recovery whose sessions took 2.6-5.3 s each), and is meant to:
    begun beside it, even only to work out their launches (keys, checks,
    preflight) while it opened its own, they held it back by a third to half
    a second, more on a loaded machine, and the whole took no less there
    (scripts/bench_recovery.py). A session is shown back as soon as its
    chat runs (Recovery.release), while its workers still come.
    Their launches share each model check and preflight per provider and
    identity (agents.shared_launch_checks), rather than run them per agent.

    ``recovery``: the daemon's (serve), which may be stopped meanwhile: then
    nothing more is launched, and what is left stays on the record."""
    from brindle import agents, bus, secrets, tmux
    from brindle.db import DB

    recovery = recovery or Recovery()
    with recovery.lock:
        if recovery.stopping.is_set():
            return []       # stopped before it began: the record stays as it is
        entries = _read_resume()
        if not entries:
            recovery.expected = None
            return []
        recovery.record, recovery.pending = list(entries), list(entries)
        recovery.total = len(entries)
        recovery.outcomes = {}
        recovery.root_ids = (set(recovery.expected) if recovery.expected is not None else set()) | {e["id"] for e in entries}
        recovery.idle.clear()
    began = time.monotonic()
    resumed: list[str] = []
    ordered = 0.0
    # When each step happened, in seconds since the daemon started (Recovery.at): its timing log.
    marks: dict[str, float] = {"began": recovery.at()}
    stamps: dict[str, dict[str, float]] = {}    # per session: its start, its chat up, its end
    try:
        server = tmux.current_server()
        # Give every returning session the same snapshot of the startup environment.
        env = {k: v for k, v in os.environ.items() if v and not secrets.is_job_secret(k)}
        db = DB()
        try:
            returning = _returning(db, entries, server)
            with recovery.lock:
                recovery.returning = returning
                recovery.members = set(returning)
                # Sorted out: those it won't bring back read as paused again, and are told so too.
                told, recovery.expected = recovery.expected or set(), None
                recovery.root_ids = set(returning) | told | {e["id"] for e in entries}
                by_id = {e["id"]: e for e in entries}
                for root_id in recovery.root_ids - returning:
                    entry = by_id.get(root_id)
                    recovery.outcomes.setdefault(
                        root_id, "failed" if entry and entry.get("tries", 0) >= RESUME_TRIES else "skipped")
            lanes = _lanes(db, _most_recent_first(db, entries))
            for root_id in sorted(told | recovery.resuming()):
                bus.publish_agent(db, "session.changed", root_id)
        finally:
            db.conn.close()
        # The session the app showed last is taken first, before its lane's others.
        viewed = _read_viewed()
        first = next((lane for lane in lanes if any(e["id"] == viewed for e in lane)), None)
        if first is not None:
            lanes.remove(first)
            first.sort(key=lambda e: e["id"] != viewed)
            lanes.appendleft(first)
        recovery.order(lanes)     # behind any session the person opened meanwhile
        ordered = time.monotonic() - began
        marks["ordered"] = recovery.at()

        # The session the person had open comes back before any other starts: the others wait until
        # its chat's pane runs, its turn ends, or _join detects a stall.
        # The daemon stopping opens the gate too, so those threads can exit.
        lead_id = viewed if first is not None and viewed in recovery.resuming() else None
        recovery.lead_id = lead_id
        if lead_id is None:
            recovery.head.set()

        def headed() -> bool:
            with recovery.lock:
                if recovery.head.is_set() or recovery.stopping.is_set():
                    return False
                marks["head"] = recovery.at()
                recovery.head.set()
                return True

        def back(db, root_id: str) -> None:
            """Session ``root_id``'s chat runs: shown back now, its prompt followed on the side,
            while its workers may still be coming back (the record keeps it till they are)."""
            if recovery.release(root_id):
                stamps.setdefault(root_id, {})["chat"] = recovery.at()
                _after_prompt(root_id, recovery)
                bus.publish_agent(db, "session.changed", root_id)
            if root_id == lead_id:
                headed()

        def work() -> None:
            db = DB()       # its own: SQLite connections stay on their thread
            try:
                while not recovery.stopping.is_set():
                    lane = recovery.next_lane()
                    if lane is None:
                        return
                    for entry in lane:
                        lead = entry["id"] == lead_id
                        if not lead:
                            recovery.head.wait()
                        try:
                            if not entry_turn(db, entry):
                                return
                        finally:
                            if lead:
                                headed()    # however its turn ended, the others go on
            finally:
                db.conn.close()

        def entry_turn(db, entry: dict) -> bool:
            """``entry``'s session's turn in this start; False once the start is stopping."""
            waiting = time.monotonic()
            stamps.setdefault(entry["id"], {})["start"] = recovery.at()
            root = db.get_agent(entry["id"])
            # The person's own session: they are waiting for it, so only critical memory holds it.
            busy = 0.0 if root is not None and root.mode == "interactive" else RESUME_BUSY_WAIT
            spawn.wait_for_room(recovery.stopping, busy_limit=busy)
            waited = time.monotonic() - waiting
            if recovery.stopping.is_set():
                return False
            outcome = "skipped"
            try:
                if not recovery.trying(entry):
                    log.warning("brindle: session %s couldn't be noted as tried; left to the next start", entry["id"])
                    outcome = "failed"
                elif _resume_session(db, entry, server, recovery, env, waited=waited,
                                     on_chat_up=lambda: back(db, entry["id"])):
                    resumed.append(entry["id"])
                    outcome = "released" if entry["id"] in recovery.released else "finished"
                elif entry.get("tries", 0) > RESUME_TRIES:
                    outcome = "failed"
            except agents.Cancelled:
                entry["tries"] -= 1     # stopped, it didn't fail
                return False    # launched now, it would run on past the way out's pause: left pending
            except Exception:  # noqa: BLE001 - the others still come back
                log.warning("brindle: couldn't resume session %s", entry["id"], exc_info=True)
                outcome = "failed"
            stamps[entry["id"]]["end"] = recovery.at()
            recovery.finished(entry, outcome=outcome)
            bus.publish_agent(db, "session.changed", entry["id"])
            return True

        with agents.shared_launch_checks():
            # Warm the viewed session's inputs alongside its key load. Warming peers here
            # makes their graph reads and account probes compete with the viewed chat.
            db = DB()
            try:
                with recovery.lock:
                    returning = sorted(recovery.returning)
                warmers = agents.warm_launch_profiles(db, [lead_id] if lead_id else returning)

                def warmed() -> None:
                    for warmer in warmers:
                        warmer.join()
                    marks["warmed"] = recovery.at()

                threading.Thread(target=warmed, name="brindle-warmed", daemon=True).start()
            except Exception:  # noqa: BLE001 - only a head start: each launch reads them itself
                log.warning("brindle: couldn't warm the launch checks", exc_info=True)
            finally:
                db.conn.close()
            # A copy of this context each (one can't be entered twice at once): a new thread starts with none.
            threads = [threading.Thread(target=contextvars.copy_context().run, args=(work,),
                                        name=f"brindle-resume-{n}", daemon=True)
                       for n in range(min(RESUME_PARALLEL, len(lanes)))]
            for thread in threads:
                thread.start()
            _join(threads, recovery, headed)
    finally:
        with recovery.lock:
            recovery.expected = None
        recovery.idle.set()
        marks["ended"] = recovery.at()
        for root_id, at in sorted(stamps.items(), key=lambda kv: kv[1].get("start", 0.0)):
            debuglog.recovery_timing(log, "brindle: session %s recovery at %s", root_id, _stamped(at))
        debuglog.recovery_timing(log, "brindle: recovery of %d session(s) took %.2fs (%d back; ordering %.2fs) at %s",
                                len(entries), time.monotonic() - began, len(resumed), ordered, _stamped(marks))
    return resumed


def _stamped(marks: dict[str, float]) -> str:
    """``marks`` as the timing log shows them: each step and when, from the daemon's start."""
    return ", ".join(f"{step} +{at:.2f}s" for step, at in sorted(marks.items(), key=lambda kv: kv[1]))


async def _elapse(seconds: float) -> None:
    """Return once ``seconds`` have passed on the event loop's timer."""
    loop = asyncio.get_running_loop()
    done = loop.create_future()
    handle = loop.call_later(seconds, done.set_result, None)
    try:
        await done
    finally:
        handle.cancel()


APP_PID_ENV = "BRINDLE_APP_PID"     # the app that started this daemon as its child (daemon.rs start_child)


def _app_parent() -> int | None:
    """The pid of the app this daemon is a child of, from APP_PID_ENV, which
    is taken out of the environment so nothing the daemon starts inherits it."""
    value = os.environ.pop(APP_PID_ENV, "")
    return int(value) if value.isdigit() else None


async def _report_sweeps() -> None:
    """Report completed work even while the watch is awaiting maintenance."""
    while True:
        await _elapse(sweep_timing.REPORT_INTERVAL)
        sweep_timing.report()


UPDATE_SETTLE_SECONDS = 300.0   # the longest a replaced daemon waits for its check of the new copy


def _restart_on_update(server, now: float) -> None:
    """The install changed (seen by the watch, or by an agent launch it
    refused): restart on it once this engine has settled the app's new copy,
    on its own thread. A downloaded copy keeps its mark until then, and hooks'
    launchers wait for that, never clearing a mark themselves. Waits at most
    UPDATE_SETTLE_SECONDS from the first time either saw the change; the
    watch comes back to it on every pass from then on, whichever saw it
    first, and finishes the restart."""
    first = getattr(server, "update_seen", None)
    if first is None:
        first = server.update_seen = now
    if not app_install.settling() or now - first >= UPDATE_SETTLE_SECONDS:
        server.should_exit = True


def _stopped_listening_here(server) -> bool:
    """Whether a listening socket of this daemon's server has closed while the
    server still runs. On Windows, asyncio's proactor closes a server's
    listener for good when one accept fails (a client that resets before it is
    accepted: WinError 64), tells the server nothing and serves on: the daemon
    then took no connection ever again, while its sweeps and its sessions went
    on, and no app could reach it or start another in its place."""
    return any(listener.fileno() == -1
               for served in getattr(server, "servers", ()) or ()
               for listener in served.sockets)


class _InboxPoll:
    """One watch task per source, with a full interval after each completion."""

    def __init__(self, refresh: Callable[[], None], clock: Callable[[], float]):
        self.refresh = refresh
        self.clock = clock
        self.due = clock()
        self.task: asyncio.Task | None = None

    def tick(self) -> None:
        if self.task is None and self.clock() >= self.due:
            self.task = asyncio.create_task(asyncio.to_thread(self.refresh))
            self.task.add_done_callback(self._finished)

    def _finished(self, task: asyncio.Task) -> None:
        self.task = None
        self.due = self.clock() + SHARED_DOCS_EVERY


async def _watch(server, activity: Activity, idle_exit: bool, *,
                 wait=_elapse, clock=time.monotonic, parent: int | None = None) -> None:
    """The daemon's periodic checks. ``parent``: the app whose child this
    daemon is (``_app_parent``); once it has gone (force quit: it had no
    chance to stop its daemon) the daemon shuts down, gracefully, so the
    sessions it ran are paused on its way out (``serve``). So it does once a
    listener has closed under it (``_stopped_listening_here``): it can never
    be reached again, and a new daemon can take its place."""
    from brindle.daemon import health
    from brindle.daemon.session_review import ReadinessWatch
    from brindle.jobs import JOB_MONITOR_INTERVAL
    from brindle.media.missed import HEARTBEAT_EVERY
    from brindle.native.serve import ModelVerification
    from brindle.provider_updates import DAY as PROVIDER_POLICY_EVERY

    # Compared with the install this process started on, not as it is now: a
    # copy dropped in while the daemon was starting would otherwise be this
    # watch's baseline, and never restart it.
    install = upgrade.InstallWatch(since=upgrade.install)
    ready = ReadinessWatch()
    monitor = health.Monitor(clock)
    hook_due = clock() + CODEX_HOOK_EVERY
    shared_due = clock()
    media_due = time.time()
    media_interval = HEARTBEAT_EVERY.total_seconds()
    media_pending = False
    cull_due = clock() + CULL_EVERY
    jobs_started = clock()
    jobs_due = jobs_started + JOB_MONITOR_INTERVAL
    # Persist epoch timestamps for restart while using elapsed time within this watch.
    wall_origin = time.time() - jobs_started
    switch_due = clock() + PROVIDER_SWITCH_EVERY
    update_policy_due = clock()
    sharing: asyncio.Task | None = None     # on its own task: a slow Library never holds up these checks
    github = _InboxPoll(_refresh_github_reviews, clock)
    waits = _InboxPoll(_poll_team_waits, clock)

    media: asyncio.Task | None = None
    release_link: asyncio.Task | None = None
    refreshing_folders: asyncio.Task | None = None
    kept_folders = getattr(getattr(activity, "state", None), "kept_folders", None)
    inviting: asyncio.Task | None = None
    updating: asyncio.Task | None = None
    verification = ModelVerification(clock)
    verifying: asyncio.Task | None = None
    while not server.should_exit:
        due = clock() + WATCH_INTERVAL      # the wait's deadline, before any maintenance below
        await wait(WATCH_INTERVAL)
        if parent is not None and not sweep_timing.run("app_parent_check", procs.alive, parent):
            server.should_exit = True
            break
        if not server.should_exit and _stopped_listening_here(server):
            log.warning("brindle: the daemon's listener has closed under it; stopping, so a new daemon "
                        "can take its place")
            server.should_exit = True
            break
        try:
            sweep_timing.run("daemon_health", monitor.tick, activity, due)
        except Exception:  # noqa: BLE001 - health logging must never stop the watch
            log.debug("brindle: couldn't record the daemon's health", exc_info=True)
        if verifying is None or verifying.done():
            verifying = asyncio.create_task(asyncio.to_thread(_model_verification_sweep, verification))
        recovery = getattr(getattr(activity, "state", None), "recovery", None)
        if recovery is None or recovery.sweeps_open(clock()):
            with spawn.waits_for_room():                # background work: it waits for room
                await asyncio.to_thread(sweep_timing.run, "readiness", ready.sweep_safely)
        await asyncio.to_thread(_purge_typed_words)
        if clock() >= hook_due:
            hook_due = clock() + CODEX_HOOK_EVERY
            await asyncio.to_thread(_keep_codex_hook, CODEX_HOOK_SETTLE)
        if clock() >= cull_due:
            cull_due = clock() + CULL_EVERY
            await asyncio.to_thread(_cull_sweep)
            await asyncio.to_thread(_end_spares)
        if clock() >= jobs_due:
            observed = clock()
            jobs_due = observed + JOB_MONITOR_INTERVAL
            await asyncio.to_thread(_jobs_sweep, wall_origin + observed)
        if clock() >= switch_due:
            switch_due = clock() + PROVIDER_SWITCH_EVERY
            await asyncio.to_thread(_provider_switch_sweep)
            if updating is None or updating.done():
                refresh_policy = clock() >= update_policy_due
                if refresh_policy:
                    update_policy_due = clock() + PROVIDER_POLICY_EVERY
                updating = asyncio.create_task(asyncio.to_thread(_provider_update_sweep, refresh_policy))
        if clock() >= shared_due and (sharing is None or sharing.done()):
            shared_due = clock() + SHARED_DOCS_EVERY
            sharing = asyncio.create_task(asyncio.to_thread(_sync_shared_docs))
        github.tick()
        waits.tick()
        # Wall time advances across Mac suspension even if the watch clock does not.
        wall_now = time.time()
        if wall_now >= media_due or wall_now < media_due - media_interval:
            media_due = wall_now + media_interval
            await asyncio.to_thread(_media_heartbeat)
            media_pending = True
            if release_link is None or release_link.done():
                release_link = asyncio.create_task(asyncio.to_thread(_release_link_sweep))
        if media_pending and (media is None or media.done()):
            media_pending = False
            media = asyncio.create_task(asyncio.to_thread(_media_sweep))
        if (kept_folders is not None and (refreshing_folders is None or refreshing_folders.done())
                and sweep_timing.run("kept_folders_pending", kept_folders.pending)):
            refreshing_folders = asyncio.create_task(
                asyncio.to_thread(sweep_timing.run, "kept_folders", kept_folders.refresh))
        if inviting is None or inviting.done():
            inviting = asyncio.create_task(asyncio.to_thread(_send_share_invites))
        replaced = sweep_timing.run("install_check", install.changed)
        # A restart a refused launch asked for is finished here too, whatever
        # this watch sees now (the install may look as it started again).
        if replaced or getattr(server, "update_seen", None) is not None:
            _restart_on_update(server, clock())
        elif (idle_exit and activity.open == 0
              and (updating is None or updating.done())
              and (media is None or media.done())
              and (release_link is None or release_link.done())
              and github.task is None
              and time.monotonic() - activity.last >= IDLE_SECONDS
              and not await asyncio.to_thread(sweep_timing.run, "idle_exit_check", _agents_running)):
            server.should_exit = True


def _publish_media_missed() -> None:
    from contextlib import closing

    from brindle import bus
    from brindle.db import DB

    db = DB()
    with closing(db.conn):
        bus.publish(db, "media.missed_changed")


def _media_heartbeat() -> None:
    from contextlib import closing

    from brindle.media import missed
    from brindle.media.clock import SystemClock
    from brindle.media.store import MediaStore

    try:
        with closing(MediaStore()) as store:
            if missed.heartbeat(store, SystemClock()):
                _publish_media_missed()
    except Exception as exc:  # noqa: BLE001 - background failures must not stop the watch
        log.warning("Media heartbeat failed (%s)", type(exc).__name__)


@sweep_timing.timed("media")
def _media_sweep(*, first_setup: bool = False) -> None:
    from contextlib import closing

    from brindle.daemon.routes_media_support import publish_drafts_changed
    from brindle.media.store import MediaStore

    try:
        with closing(MediaStore()) as store:
            if store.switched_on():
                from brindle.media import entry, missed
                from brindle.media.clock import SystemClock

                with spawn.after_response(), spawn.waits_for_room():
                    result = entry.tick(store, SystemClock(), app=True, first_setup=first_setup,
                                        on_drafts_changed=publish_drafts_changed)
                if result.new_items and missed.report(store)["report"]:
                    _publish_media_missed()
    except Exception as exc:  # noqa: BLE001 - background failures must not stop the watch
        log.warning("Media pass failed (%s)", type(exc).__name__)


@sweep_timing.timed("media-release-link")
def _release_link_sweep() -> None:
    from brindle.media import release_link

    try:
        with spawn.waits_for_room():
            release_link.tick()
    except Exception as exc:
        log.warning("Media release link pass failed (%s)", type(exc).__name__)


@sweep_timing.timed("model_verification")
def _model_verification_sweep(verification) -> None:
    try:
        verification.sweep()
    except BlockingIOError:
        pass  # The server or its setup lock is busy.
    except Exception as exc:  # noqa: BLE001 - a sweep must never stop the watch
        log.warning("Local model verification pass failed (%s)", type(exc).__name__)


@sweep_timing.timed("jobs")
def _jobs_sweep(now: float) -> None:
    """Check owned jobs and hand committed wakes to the normal inbox delivery."""
    from brindle import agents, identity_lock, jobs, jobs_executor, tmux, wake
    from brindle.db import DB

    try:
        db = DB()
        try:
            sweep_timing.run("job_reconcile_wrappers", jobs_executor.reconcile_completed_wrappers, db, now=now)
            for incident in sweep_timing.run("job_monitor_output", jobs.monitor_active_jobs, db, now=now):
                if (incident.is_resolved or incident.rung == jobs.IncidentRung.PERSON
                        or incident.rung_state != "delivered" or incident.recipient_id is None):
                    continue
                agent = db.get_agent(incident.recipient_id)
                if agent is None or agent.headless or not agents.is_alive(agent):
                    continue
                try:
                    identity_lock.ensure(agent)
                    if wake.pokeable(agent):
                        wake.poke(agent)
                    elif not wake.enabled(agent):
                        agents.flush(db, agent.id)
                except (agents.AgentError, tmux.TmuxError):
                    log.debug("brindle: job wake remains queued for %s", agent.id, exc_info=True)
        finally:
            db.conn.close()
    except Exception:  # noqa: BLE001 - a sweep must never stop the watch
        log.debug("brindle: couldn't run the jobs sweep", exc_info=True)


def _rearm_waits_on_reboot(db) -> None:
    boot = spawn.boot_id()
    if not boot or boot.endswith("-boot"):  # spawn.boot_id's fallback is not an identity
        # Without a reliable identity (including Windows), assume a reboot.
        db.rearm_agent_waits()
        return
    marker = brindle_home() / "agent-waits-boot"
    try:
        try:
            with private_file.open_shared(marker) as stream:
                previous_boot = stream.read().strip()
        except FileNotFoundError:
            previous_boot = ""
        if previous_boot == boot:
            return
        # Upgrades can leave persisted waits without a marker from the previous boot.
        db.rearm_agent_waits()
        _write_private(marker, boot + "\n")
    except OSError:
        log.warning("brindle: couldn't update the wait clock boot marker", exc_info=True)


def _recover_jobs() -> None:
    from brindle import jobs, plan_ownership
    from brindle.db import DB

    try:
        db = DB()
        try:
            _rearm_waits_on_reboot(db)
            # A plan release a crash cut short before it was sent; one that may have been sent waits for the
            # background pass, which asks the Library. Never raises.
            plan_ownership.recover_releases(db, network=False)
            jobs.recover_jobs_on_startup(db)
        finally:
            db.conn.close()
    except Exception:
        log.warning("brindle: couldn't reconcile jobs on startup", exc_info=True)


async def _recover_after_start(
    activity: Activity, recovery: Recovery, *, idle_exit: bool,
) -> asyncio.Task | None:
    await asyncio.to_thread(_recover_jobs)
    if not idle_exit:
        return None
    recovery.sweeps_ready.clear()

    async def resume() -> None:
        try:
            await asyncio.to_thread(resume_after_start, recovery)
        finally:
            activity.state.recovered_at = time.time()
            activity.state.resuming = False
            recovery.sweeps_ready.set()

    return asyncio.create_task(resume())


@sweep_timing.timed("cull_check")
def _cull_sweep() -> None:
    """The sweep the sidebars run (cull.sweep_quietly), for sessions no
    sidebar watches (the app alone, --no-watch): without it a worker held on
    its CLI's own prompt was never marked waiting nor its supervisor told.
    Claimed on the stamp the sidebars share (cull.claim), so one sweep runs a
    minute between them all; a failure is only logged."""
    from brindle import active_ping, cull
    from brindle.db import DB

    try:
        db = DB()
        try:
            active_ping.sweep_supervisor_prompts(db)
            if cull.claim(time.time()):
                cull.sweep_quietly(db)
            db.reclaim_free_pages()
        finally:
            db.conn.close()
    except Exception:  # noqa: BLE001 - a sweep must never stop the watch
        log.debug("brindle: couldn't run the cull sweep", exc_info=True)


@sweep_timing.timed("provider_switch")
def _provider_switch_sweep() -> None:
    """provider_switch.sweep, off the daemon's way: offers, and automatic
    switches, without a manual call. Run one tick at a time by the watch, so a
    slow switch never overlaps the next; a failure is only logged."""
    from brindle import provider_switch
    from brindle.db import DB

    try:
        db = DB()
        try:
            provider_switch.sweep(db, time.time())
        finally:
            db.conn.close()
    except Exception:  # noqa: BLE001 - a sweep must never stop the watch
        log.debug("brindle: couldn't run the provider switch sweep", exc_info=True)


@sweep_timing.timed("provider_updates")
def _provider_update_sweep(refresh_policy: bool) -> None:
    from brindle import provider_updates
    from brindle.db import DB

    try:
        db = DB()
        try:
            provider_updates.sweep(db, refresh_policy=refresh_policy)
        finally:
            db.conn.close()
    except Exception:  # background maintenance can leave the update pending
        log.debug("brindle: couldn't run the provider update sweep", exc_info=True)
    _refresh_provider_usage()       # here, so no CLI is asked while it is being updated


def _refresh_provider_usage() -> None:
    """Ask claude and agy for the plan's usage when it is due (quota paces both), for
    every session: the sidebars only show what is recorded."""
    from brindle import quota

    for refresh in (quota.refresh_claude_usage, quota.refresh_antigravity_usage):
        try:
            refresh()
        except Exception:  # noqa: BLE001 - a sweep must never stop the watch
            log.debug("brindle: couldn't refresh a provider's usage", exc_info=True)


@sweep_timing.timed("purge_typed_words")
def _purge_typed_words() -> None:
    """visual_offers.purge_words, off the daemon's way: a failure is only logged."""
    from brindle import visual_offers
    from brindle.db import DB

    try:
        db = DB()
        try:
            visual_offers.purge_words(db)
        finally:
            db.conn.close()
    except Exception:  # noqa: BLE001 - a purge must never stop the watch
        log.debug("brindle: couldn't purge old typed words", exc_info=True)


@sweep_timing.timed("shared_docs")
def _sync_shared_docs() -> None:
    """visuals.refresh_stale_kept, plan_revision_requests.recover and shared_docs.sync_open, off the
    daemon's way: a failure is only logged."""
    from brindle import plan_revision_requests, visuals
    from brindle.db import DB
    from brindle.pro import shared_docs

    try:
        db = DB()
        try:
            visuals.refresh_stale_kept(db)      # first, both: signed out, the sync below raises
            plan_revision_requests.recover(db)
            shared_docs.sync_open(db)
        finally:
            db.conn.close()
    except Exception:  # noqa: BLE001 - a sync must never stop the watch
        log.debug("brindle: couldn't sync shared plans", exc_info=True)
    _poll_review_queue()


@sweep_timing.timed("github_reviews")
def _refresh_github_reviews() -> None:
    """inbox_github.refresh: it needs no brindle account, only the person's GitHub
    sign-in; a failure is only logged."""
    from brindle import inbox_github
    from brindle.daemon.routes_read import listed_repos
    from brindle.db import DB

    try:
        db = DB()
        try:
            inbox_github.refresh(db, listed_repos=listed_repos)
        finally:
            db.conn.close()
    except Exception:  # noqa: BLE001 - a poll must never stop the watch
        log.debug("brindle: couldn't refresh the GitHub review requests", exc_info=True)


@sweep_timing.timed("team_waits")
def _poll_team_waits() -> None:
    from contextlib import closing

    from brindle import inbox_team_work
    from brindle.db import DB
    from brindle.pro import auth, review_queue

    try:
        signin = auth.signin_generation_or_none()
        captured = review_queue.account(include_org=True)
        if captured is None:
            return
        client, sub, token, org_id = captured
        db = DB()
        with closing(db.conn):
            inbox_team_work.poll(db, (client, sub, token), org=org_id, signin=signin, coalesce=True)
    except Exception:  # noqa: BLE001 - a poll must never stop the watch
        log.debug("brindle: couldn't poll Team chat waits", exc_info=True)


@sweep_timing.timed("share_invites")
def _send_share_invites() -> None:
    """share_invites.run: the share panel's invites that are due, those a
    restart left out included; a failure is only logged (the rows keep it)."""
    from brindle.db import DB
    from brindle.pro import share_invites

    try:
        db = DB()
        try:
            share_invites.run(db)
        finally:
            db.conn.close()
    except Exception:  # noqa: BLE001 - sending must never stop the watch
        log.debug("brindle: couldn't send the share panel's invites", exc_info=True)


@sweep_timing.timed("poll_review_queue")
def _poll_review_queue() -> None:
    """review_queue.poll and the team Inbox's feed (inbox_team.poll) for the
    signed-in account; a failure is only logged. A change is announced on the
    bus (``review_queue.changed``, ``inbox.changed``): the app re-reads its
    Inbox only when an event arrives, and it notifies for each new card, so
    without one a request waited for some unrelated event."""
    from brindle import bus, inbox_team, inbox_waiting
    from brindle.db import DB
    from brindle.pro import auth, review_queue

    try:
        signin = auth.signin_generation_or_none()
        captured = review_queue.account(include_org=True)
        if captured is None:
            return
        client, sub, token, org_id = captured
        signed = (client, sub, token)
        changed = review_queue.poll(signed=signed, signin=signin)
        db = DB()
        try:
            if changed:
                bus.publish(db, "review_queue.changed")
            team_changed = inbox_team.poll(db, signed=signed)
            inbox_waiting.refresh(db, signed, org_id=org_id, changed=changed or team_changed)
        finally:
            db.conn.close()
    except Exception:  # noqa: BLE001 - a poll must never stop the watch
        log.debug("brindle: couldn't poll the review queue", exc_info=True)


def _reset_window_sizes() -> None:
    """terminal.reset_window_sizes, off the daemon's way: a failure is only logged."""
    from brindle.daemon import terminal

    try:
        terminal.reset_window_sizes()
    except Exception:
        log.warning("brindle: couldn't reset the old daemon's window sizes", exc_info=True)


def _end_spares() -> None:
    """tmux.end_spares, before the daemon first answers and then with each cull
    sweep (_watch): the app removes an old engine folder once nothing runs from
    it, and checks at each launch (native_engine.rs sweep). A spare an older
    build's psmux left runs from that folder, outlives every session and kept it
    for good. An older build's session server still running starts its spare
    again within seconds of it being ended, so the sweep ends the one it left
    once that session ends too. A failure is only logged."""
    from brindle import tmux

    try:
        if ended := tmux.end_spares():
            log.info("brindle: ended %d processes of a spare psmux server an older build left", ended)
    except Exception:
        log.warning("brindle: couldn't end a spare psmux server an older build left", exc_info=True)


def _end_idle_terminals() -> None:
    """session_terminals.end_idle_closed at the daemon's stop: on psmux an idle
    terminal a session's close left (in use then) is a server of its own that
    would outlive the daemon. A failure is only logged."""
    from brindle import session_terminals
    from brindle.db import DB

    try:
        if ended := session_terminals.end_idle_closed(DB()):
            log.info("brindle: ended %d idle terminals of closed sessions", len(ended))
    except Exception:
        log.warning("brindle: couldn't end the idle terminals of closed sessions", exc_info=True)


def _retheme_sessions() -> None:
    """Re-apply the tmux theme to every live brindle session, off the daemon's
    way: panes started before an update keep the old window-style until
    something re-themes them. Only ``brindle_`` sessions, never the person's own."""
    from brindle import tmux

    try:
        for name, _attached in tmux.list_sessions():
            if name.startswith("brindle_"):
                tmux.apply_theme(name)
    except Exception:
        log.warning("brindle: couldn't re-theme the running sessions", exc_info=True)


@sweep_timing.timed("codex_hook")
def _keep_codex_hook(settle: float = 0.0) -> None:
    """codex_hook.keep_trusted, off the daemon's way, by the one daemon this
    brindle home answers to: one left running from another install (an app on
    its disk image) would otherwise take the hook's one slot back and forth with it."""
    from brindle import codex_hook

    info = read_info()
    if info is None or info["pid"] != os.getpid():
        return
    with spawn.waits_for_room():    # background work: it waits for room
        codex_hook.keep_trusted(settle)


def _upgrade_sweep() -> None:
    """disk.upgrade_sweep (once per machine), off the daemon's way."""
    from brindle import disk
    from brindle.db import DB

    try:
        db = DB()
        try:
            disk.upgrade_sweep(db)
        finally:
            db.conn.close()
    except Exception:
        log.warning("brindle: the one-time disk sweep didn't run", exc_info=True)


def start_live_docs(state):
    """The shared docs' relay links (pro.live_docs), on the running loop, where
    the local live socket finds them. None if they couldn't start: shared docs
    still edit together on this machine."""
    from brindle.pro import live_docs

    try:
        manager = live_docs.Manager()
        manager.start()
    except Exception:  # noqa: BLE001 - co-editing between machines is never worth the daemon
        log.warning("brindle: the live relay links didn't start", exc_info=True)
        return None
    state.live_docs = manager
    return manager


async def stop_live_docs(manager) -> None:
    """Close every relay link cleanly on the way out: a clean close is not an
    author dropping mid-edit. Unsent edits wait in the outbox for the next daemon."""
    if manager is None:
        return
    try:
        await manager.stop()
    except Exception:  # noqa: BLE001
        log.warning("brindle: the live relay links didn't close cleanly", exc_info=True)


def start_chat_link(state):
    """Team chat's link to the server (pro.chat_link), beside the live docs' relay links and failing
    soft the same way: it waits for a signed-in account, and is None if it couldn't start."""
    from brindle.pro import chat_link

    try:
        link = chat_link.AccountLink()
        link.start()
    except Exception:  # noqa: BLE001 - chat between machines is never worth the daemon
        log.warning("brindle: the Team chat link didn't start", exc_info=True)
        return None
    state.chat_link = link
    return link


async def stop_chat_link(link) -> None:
    """Close the chat link on the way out; unsent messages wait in the outbox for the next daemon."""
    if link is None:
        return
    try:
        await link.stop()
    except Exception:  # noqa: BLE001
        log.warning("brindle: the Team chat link didn't close cleanly", exc_info=True)


def _exit(sig, frame) -> None:
    raise SystemExit(0)


class StopRequests:
    """A stop asked over the daemon's API (app.stop_engine): where no signal
    reaches this process's handlers (Windows) it is how ``daemon stop`` stops
    it. It takes the path SIGTERM takes: uvicorn's graceful shutdown, then the
    pause and cleanup in serve. A second request while one is under way
    changes nothing; unlike a second SIGTERM it never forces the exit."""

    def __init__(self, server) -> None:
        self._server = server

    def pending(self) -> bool:
        """Whether this daemon is already on its way out, whoever started it."""
        return bool(self._server.should_exit)

    def begin(self) -> None:
        self._server.should_exit = True


def make_server(app):
    """The uvicorn server the daemon runs ``app`` with, on sockets handed to
    its ``serve``."""
    import uvicorn
    from uvicorn.protocols.http.auto import AutoHTTPProtocol
    from uvicorn.protocols.websockets.auto import AutoWebSocketsProtocol

    from brindle.daemon.peer import with_peer

    class Server(uvicorn.Server):
        stopping = None     # called as it starts to shut down, however it was told to
        connection_info = None
        drain_ms = None

        async def startup(self, sockets=None) -> None:
            await super().startup(sockets)
            if self.started:
                app.state.first_meta_listening_at = time.monotonic()
            if self.started and self.connection_info is not None:
                # Publish again once the sockets are listening, saying so: for the app's handover,
                # and so a start that finds it refusing can tell it from one still starting.
                listening = {**self.connection_info, "listening": True}
                _write_private(info_path(), json.dumps(listening, indent=2) + "\n")

        async def shutdown(self, sockets=None) -> None:
            began = time.monotonic()
            try:
                if self.stopping is not None:
                    self.stopping()
                await super().shutdown(sockets)
            finally:
                self.drain_ms = (time.monotonic() - began) * 1000

    # with_peer: the guard learns who calls on the Unix socket (see brindle.daemon.peer).
    return Server(uvicorn.Config(
        app, lifespan="off", log_level="warning", access_log=False,
        timeout_graceful_shutdown=SHUTDOWN_GRACE,
        http=with_peer(AutoHTTPProtocol),
        ws=with_peer(AutoWebSocketsProtocol) if AutoWebSocketsProtocol else "none"))


def serve(*, unix: bool = True, tcp: bool = False, idle_exit: bool = False) -> dict:
    """Run the daemon in this process until it's stopped. Returns its info."""
    from brindle.daemon.app import build_app
    from brindle.daemon.auth import new_token
    from brindle.daemon.routes_chat import stop_chat_routes

    parent = _app_parent()      # before anything is started that would inherit it
    _raise_file_limit()
    token = new_token()
    socks, info = prepare(token, unix=unix, tcp=tcp)
    from brindle import spawn

    spawn.enable()      # every process the daemon starts waits for room (brindle.spawn)
    sweep_timing.enable()
    from brindle import login_shell_env

    # The person's proxy and certificate settings, read once, for the CLIs this daemon launches.
    login_shell_env.load_in_background()
    from brindle.daemon.events import start_poller

    poller = start_poller()
    from brindle import debuglog

    debuglog.Uploader().start()
    activity = Activity(build_app(token, port=info["port"], poller=poller))
    activity.state.resuming = idle_exit
    server = make_server(activity)
    desktop_swap_started: float | None = None
    exit_timing_staff = False
    live_docs_close_ms: float | None = None
    server.connection_info = info       # written again, saying it listens, once it does
    if MACOS:
        async def restart_for_update() -> None:
            nonlocal desktop_swap_started, exit_timing_staff
            if desktop_swap_started is not None:
                return
            desktop_swap_started = time.monotonic()
            app_install.vouch_for_restart()
            exit_timing_staff = debuglog.enabled()
            # The desktop is waiting for the record to go away. Start the pause
            # now and keep that record until the background vouch finishes.
            server.should_exit = True

        activity.state.restart_for_update = restart_for_update
    activity.state.stop_requests = StopRequests(server)     # daemon stop, where no signal reaches us
    recovery = Recovery()
    activity.state.recovery = recovery      # /v1/meta reports its progress to the app
    if idle_exit:
        # What this start will bring back, decided before the first answer: never paused in between.
        expect_on_start(recovery)
        def stopping() -> None:
            recovery.stopping.set()     # nothing more is resumed: it would outlive the pause
            say_pausing()               # the app's daemon pauses what it runs on its way out: the app gives it time

        server.stopping = stopping
    # As the watch does: the restart waits for this engine to settle the app's new copy.
    upgrade.on_stale_launch = lambda: _restart_on_update(server, time.monotonic())
    app_install.launcher()      # written, and this copy of the app vouched for, before any hook needs it

    async def run() -> None:
        nonlocal live_docs_close_ms
        await asyncio.to_thread(_end_spares)
        resumer = await _recover_after_start(activity, recovery, idle_exit=idle_exit)
        watcher = asyncio.create_task(_watch(server, activity, idle_exit, parent=parent))
        reporter = asyncio.create_task(_report_sweeps())
        resizer = asyncio.create_task(asyncio.to_thread(_reset_window_sizes))
        sweeper = asyncio.create_task(asyncio.to_thread(_upgrade_sweep))
        hook = asyncio.create_task(asyncio.to_thread(_keep_codex_hook))   # an update may have changed it
        retheme = asyncio.create_task(asyncio.to_thread(_retheme_sessions))   # so may the theme
        live = start_live_docs(activity.state)
        chat = start_chat_link(activity.state)
        try:
            await server.serve(sockets=socks)
        finally:
            watcher.cancel()
            reporter.cancel()
            resizer.cancel()
            sweeper.cancel()
            hook.cancel()
            retheme.cancel()
            if resumer is not None:
                resumer.cancel()
            began = time.monotonic()
            stop_chat_routes()
            try:
                await stop_chat_link(chat)
                await stop_live_docs(live)
            finally:
                live_docs_close_ms = (time.monotonic() - began) * 1000

    # uvicorn shuts down gracefully on SIGTERM, then raises it again with the
    # handler it found: make that an exit that still runs the cleanup below.
    signal.signal(signal.SIGTERM, _exit)
    from brindle.pro import auth, warm_token

    auth.on_rotation = say_saving
    # Its requests take the Pro access token from memory: none waits on a sign-in refresh.
    warm = warm_token.start()
    tune_gc()       # everything the start has built stays: out of later collections
    try:
        _run(run())
    finally:
        with debuglog.recovery_timings(
            exit_timing_staff,
            publish=lambda records: debuglog.write_exit_timings(records, staff_authorized=exit_timing_staff),
        ):
            # Another SIGTERM would cut the pause and cleanup short.
            signal.signal(signal.SIGTERM, signal.SIG_IGN)
            if (drain_ms := getattr(server, "drain_ms", None)) is not None:
                debuglog.recovery_timing(log, "daemon exit drain server wall_ms=%.1f", drain_ms)
            if live_docs_close_ms is not None:
                debuglog.recovery_timing(log, "daemon exit close live Docs wall_ms=%.1f", live_docs_close_ms)
            with _exit_span("stop token warmer"):
                warm_token.stop(warm)
            try:
                if idle_exit and server.started:
                    with _exit_span("pause sessions"):
                        pause_for_exit(recovery)
                with _exit_span("end idle terminals of closed sessions"):
                    _end_idle_terminals()
                if desktop_swap_started is not None:
                    with _exit_span("wait for bundle vouch after pause"):
                        remaining = max(0.0, desktop_swap_started + UPDATE_SETTLE_SECONDS - time.monotonic())
                        app_install.wait_for_vouch(remaining)
                with _exit_span("close sockets and remove connection record"):
                    for s in socks:
                        s.close()
                    cleanup(info)
            finally:
                done_pausing()
            if desktop_swap_started is not None:
                debuglog.recovery_timing(log, "daemon exit desktop restart total wall_ms=%.1f",
                                         (time.monotonic() - desktop_swap_started) * 1000)
    return info


def _run(main) -> None:
    """asyncio.run(``main``) without its last step, which waits for every
    thread asyncio.to_thread started to finish: a sweep or a request's git
    still at work would hold up a stopping daemon (and the pause the app is
    waiting for) for as long as it runs. The request that wanted it has
    gone, and a sweep runs again at the next start."""
    loop = asyncio.new_event_loop()
    loop.set_default_executor(sweep_timing.Workers(thread_name_prefix="asyncio"))
    asyncio.set_event_loop(loop)
    try:
        loop.run_until_complete(main)
    finally:
        try:
            tasks = asyncio.all_tasks(loop)
            for task in tasks:
                task.cancel()
            loop.run_until_complete(asyncio.gather(*tasks, return_exceptions=True))
            loop.run_until_complete(loop.shutdown_asyncgens())
        finally:
            asyncio.set_event_loop(None)
            loop.close()     # its threads are left to finish, or to end with the process (leave)


EXIT_GRACE = 1.0    # seconds the at-exit hooks get once the daemon has stopped (leave)


def _finish_sign_in_refresh() -> None:
    """Wait for a sign-in refresh under way to be saved: ended between the server's
    answer and its save, the daemon would sign the person out. It may take
    auth.ROTATION_LIMIT; whoever stops the daemon waits for it too (say_saving)."""
    from brindle.pro import auth

    if not auth.finish_rotation(auth.ROTATION_LIMIT):
        log.warning("brindle: leaving with a sign-in refresh still not saved")


def leave(code: int = 0) -> None:
    """End the process of a daemon that has stopped (serve has returned: its
    pause and cleanup are done) at once. Threads still at work for requests
    or sweeps aren't waited for; the reads brindle started are stopped; the
    at-exit hooks (Pro's queued events onto their spools, which the next
    daemon sends) get EXIT_GRACE seconds between them. Only a sign-in refresh
    is waited for (_finish_sign_in_refresh)."""
    _finish_sign_in_refresh()
    spawn._stop_reads_at_exit()
    finished = threading.Event()

    def at_exit() -> None:
        try:
            atexit._run_exitfuncs()
        finally:
            finished.set()

    threading.Thread(target=at_exit, name="brindle-at-exit", daemon=True).start()
    finished.wait(EXIT_GRACE)
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.flush()
        except Exception:  # noqa: BLE001 - a closed stream: nothing left to say
            pass
    os._exit(code)


PAUSE_GRACE = 20.0     # seconds in all `daemon stop` waits while the daemon says it is pausing (daemon.rs PAUSE_GRACE)


def _save_grace() -> float:
    """Seconds in all `daemon stop` waits once the daemon said it is saving the sign-in: a
    refresh that starts as the pause ends still gets all it may take (daemon.rs SAVE_GRACE)."""
    from brindle.pro import auth

    return PAUSE_GRACE + auth.ROTATION_LIMIT


def _says_saving(pid: int) -> bool:
    """Whether the daemon ``pid`` says it is renewing the sign-in (say_saving)."""
    try:
        with private_file.open_shared(_saving_path()) as f:
            return f.read().strip() == str(pid)
    except OSError:
        return False


def _says_pausing(pid: int) -> bool:
    """Whether the daemon ``pid`` says it is pausing on its way out (say_pausing)."""
    try:
        return _read_pausing().strip() == str(pid)
    except OSError:
        return False


def _signal(pid: int, end: Callable[[int], None]) -> None:
    try:
        end(pid)
    except (ProcessLookupError, PermissionError):
        pass


ASKS_TO_STOP = pidctl.WINDOWS     # its terminate ends a process at once: no handler of the daemon's runs
STOP_ASK_LIMIT = 5.0    # seconds the stop request may take to be answered
ACCEPTED = 202          # the stop request's answer once the daemon is stopping


def _ask_to_stop(info: dict) -> bool:
    """Ask the daemon ``info`` describes to stop (app.stop_engine), with the
    token from daemon.json. True once it has said it is stopping, or was
    already; False when it couldn't be asked or didn't answer so (one already
    shutting down has closed its listener). Straight to the daemon's port,
    never through a proxy the environment or the system names: the token
    is for the daemon alone."""
    import http.client

    port, token = info.get("port"), info.get("token")
    if not port or not isinstance(token, str):
        return False
    conn = http.client.HTTPConnection(HOST, port, timeout=STOP_ASK_LIMIT)
    try:
        conn.request("POST", "/v1/engine/stop", b"", {"Authorization": f"Bearer {token}"})
        return conn.getresponse().status == ACCEPTED
    except (OSError, ValueError, http.client.HTTPException):    # refused, unanswered, or garbled
        return False
    finally:
        conn.close()


def stop(*, clock=time.monotonic, wait=threading.Event().wait,
         ask: Callable[[dict], bool] = _ask_to_stop) -> dict | None:
    """Stop the running daemon. Returns its info, or None if none ran (and
    clears a dead one's files). SIGTERM (where no signal reaches its handlers,
    Windows: ``ask``, the stop request), then SIGKILL once STOP_GRACE has
    passed; while the daemon says it is pausing its sessions (say_pausing),
    the wait goes on, up to PAUSE_GRACE in all, and ends STOP_GRACE after it
    stops saying so, as the app's own stop does (daemon.rs stop_daemon). Once
    it says it is saving the sign-in (say_saving), the same holds with
    _save_grace in all, its pause included. The
    app's daemon outlives the app, so this is how it is stopped with no app
    about, and it pauses what it runs on its way out.

    A request that isn't answered is no reason to end the daemon early: one
    stopped by someone else first has closed its listener and says it is
    pausing, so this waits for that stop as for its own. It is ended only once
    the wait is over and it neither exited nor said it is pausing."""
    info = read_info()
    if info is None:
        return None
    pid = info["pid"]
    if not _is_daemon(pid):
        cleanup(info)
        return None
    if ASKS_TO_STOP:
        ask(info)
    else:
        _signal(pid, pidctl.terminate)
    stopped = clock()
    deadline, said, most = stopped + STOP_GRACE, False, PAUSE_GRACE
    while procs.alive(pid):
        if saving := _says_saving(pid):
            most = _save_grace()
        if saving or _says_pausing(pid):
            deadline, said = stopped + most, True
        elif said:      # that is over: what it still does on its way out gets the short wait
            deadline, said = min(clock() + STOP_GRACE, stopped + most), False
        if clock() >= deadline:
            _signal(pid, pidctl.kill)
            break
        wait(0.1)
    cleanup(info)
    return info
