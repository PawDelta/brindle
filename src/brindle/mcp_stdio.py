"""The stdio transport ``brindle mcp`` serves on, which can hand its client
over to a newer brindle in place.

A brindle update under a running server leaves it on the old code (see
upgrade.py), and once the new version migrates the database the old code
must stop serving. Instead of refusing every call until the user reconnects,
the server replaces itself between requests: it waits until every request it
was serving has been answered, then execs the installed ``brindle mcp`` on the
same stdin and stdout. The client never sees a restart:

- the request that found the new install isn't served here: it, and every
  byte read past it, goes to the new process unread; unless a long call
  (a handoff, say) keeps the server busy past ``_MAX_HOLD``: then what was
  held is served here, and the reload waits for the next idle moment;
- the client's ``initialize`` is replayed there (its answer dropped, the
  client already has one), so the new process serves an initialized session;
- so are its open ``subscriptions/listen`` requests (MCP 2026-07-28: a
  request whose response is a stream of server events, open for as long as
  the client is connected, and Claude Code keeps one open from the start).
  They are never waited for, as they never end; the new process carries
  them on, and drops its acknowledgement of each the client was already
  sent in full (one never sent, it sends);
- no frame is cut: the exec waits for the one being written to finish;
- environment and argv are the same, so the caller's identity is too.

The SDK's own stdio transport can't do this: it reads ahead into buffers that
an exec would lose, and its duplicates of fds 0 and 1 are close-on-exec.

Windows can't wait on a pipe (select there takes only sockets), so there each
read and write is a thread's (``_in_thread``), and the event loop waits on
that. Nor can it exec in place: its execv starts another process and ends this
one, which the client takes for a server that died. So there this process
stays the client's server and starts the new install beside it (a
``Backend``), at the same idle moment and after the same check as the exec,
and passes everything on to it from then on: the client's ``initialize`` and
open listens are replayed to it as above, the held requests follow, and its
frames go back through this process's writer (settling requests, dropping the
replayed answers). What the in-process server still sends is dropped. A later
update starts a fresh backend the same way, and the one it replaces has its
input closed: one process between the client and the newest install, never a
chain (a backend is marked, BACKEND_ENV, and never reloads itself). A backend that can't start, or fails its check, leaves the current one
serving. One that dies ends this connection, as a server that died would.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import select
import sys
import tempfile
import threading
import time
import traceback
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

import anyio
import mcp_types as types
from mcp.shared.message import ServerMessageMetadata, SessionMessage

from brindle import upgrade
from brindle.config import brindle_home

HANDOVER_ENV = "BRINDLE_MCP_HANDOVER"
_INIT_ID = "brindle-reload-initialize"   # the replayed initialize's id; its answer isn't written
_INITIALIZED = '{"jsonrpc":"2.0","method":"notifications/initialized"}'
_LISTEN = "subscriptions/listen"
_LISTEN_ACK = "notifications/subscriptions/acknowledged"
_SUBSCRIPTION_ID = "io.modelcontextprotocol/subscriptionId"     # a listen stream's frames carry its request id
_CHUNK = 65536
_NEVER = object()
# Seconds a request is held for a reload that waits on the connection going
# idle: past that it's served here (a handoff or wait_for_worker in flight can
# take many minutes), and the reload waits for the next idle moment instead.
_MAX_HOLD = 3.0


# -- replies a tool waits on --------------------------------------------------

# Request id (as a string) -> what to call once its response is written, or
# once it never will be (``after_reply``).
_after: dict[str, Callable[[bool], None]] = {}
_cancelled: set[str] = set()
_serving = 0   # Connections serving in this process


def after_reply(request_id, settle: Callable[[bool], None]) -> bool:
    """Have ``settle(True)`` called once the response to ``request_id`` has
    been written to the client, or ``settle(False)`` once it never will be:
    the client cancelled the request, or went away (EOF, a failed write)
    first. Called on the event loop: ``settle`` must be quick. False, with
    nothing registered, when no Connection serves this process."""
    if not _serving:
        return False
    rid = str(request_id)
    if rid in _cancelled:
        _cancelled.discard(rid)
        settle(False)
        return True
    _after[rid] = settle
    return True


def _settle(request_id, written: bool) -> None:
    if request_id is None:
        return
    rid = str(request_id)
    if not written:
        _cancelled.add(rid)
    settle = _after.pop(rid, None)
    if settle is not None:
        _cancelled.discard(rid)
        settle(written)


def _settle_all() -> None:
    _cancelled.clear()
    for request_id in list(_after):
        settle = _after.pop(request_id, None)
        if settle is not None:
            settle(False)


_settlements_lock = threading.Lock()
_settlements: set[threading.Thread] = set()


def spawn_settlement(
    target: Callable[..., object],
    *args: object,
    name: str = "brindle-job-settle",
) -> threading.Thread:
    """Start a background settlement handoff thread tracked across shutdown and reload handover."""
    holder: list[threading.Thread] = []

    def _runner() -> None:
        try:
            target(*args)
        finally:
            with _settlements_lock:
                if holder:
                    _settlements.discard(holder[0])

    thread = threading.Thread(target=_runner, name=name, daemon=False)
    holder.append(thread)
    with _settlements_lock:
        _settlements.add(thread)
    try:
        thread.start()
    except BaseException:
        with _settlements_lock:
            _settlements.discard(thread)
        raise
    return thread


def has_pending_settlements() -> bool:
    """Return True while any after-reply settlement handoff thread is still in flight."""
    with _settlements_lock:
        return any(t.is_alive() for t in _settlements)


def drain_settlements(limit_seconds: float = 10.0) -> None:
    """Wait up to ``limit_seconds`` for in-flight settlement handoff threads to finish."""
    deadline = time.monotonic() + limit_seconds
    while True:
        with _settlements_lock:
            active = [t for t in _settlements if t.is_alive()]
            if not active:
                _settlements.clear()
                return
        remaining = max(0.0, deadline - time.monotonic())
        if remaining <= 0.0:
            return
        active[0].join(min(0.05, remaining))


STALL_AFTER = 120.0     # seconds a tools/call may go unanswered before it's logged
_STALL_POLL = 10.0


class StallWatchdog:
    """A daemon thread that records one debug-log entry per tools/call left
    unanswered past ``after`` seconds: the tool, its age, every thread's stack
    and the connection's state. It never touches the event loop, and nothing
    it does can raise into serving. ``clock`` is injectable for tests."""

    def __init__(self, conn: Connection, *, after: float = STALL_AFTER, poll: float = _STALL_POLL,
                 clock: Callable[[], float] | None = None) -> None:
        self._conn, self._after, self._poll = conn, after, poll
        self._clock = clock or conn._clock
        self._reported: set = set()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> bool:
        """Best-effort: serving goes on without a watchdog if no thread can start."""
        try:
            self._thread = threading.Thread(target=self._run, name="brindle-mcp-watchdog", daemon=True)
            self._thread.start()
            return True
        except Exception:  # noqa: BLE001
            return False

    def stop(self) -> None:
        self._stop.set()

    def _run(self) -> None:
        while not self._stop.wait(self._poll):
            self.check()

    def check(self) -> int:
        """Record each newly stalled call; how many were recorded."""
        try:
            now = self._clock()
            pending = list(self._conn._pending.items())
            self._reported &= {rid for rid, _ in pending}
            stalled = [(rid, tool, now - started) for rid, (tool, started) in pending
                       if now - started >= self._after and rid not in self._reported]
            if not stalled:
                return 0
            from brindle import debuglog

            if not debuglog.enabled():
                return 0
            state = self._conn.state()
            stacks = _thread_stacks()
            done = 0
            for rid, tool, age in stalled:
                self._reported.add(rid)
                done += bool(debuglog.record(
                    "mcp", "warning", f"tools/call {tool} unanswered for {age:.0f}s",
                    {"tool": tool, "request_id": str(rid), "age_s": round(age, 1),
                     "connection": state, "threads": stacks}))
            return done
        except Exception:  # noqa: BLE001 - a watchdog must never break serving
            return 0


_STACK_BYTES = 20 * 1024    # encoded stacks; debuglog drops a whole detail past MAX_ENTRY (32 KiB)
# (frames per thread, thread-name chars, frame-text chars), richest first: the first that fits is used.
_STACK_LEVELS = ((8, 24, 70), (4, 24, 60), (2, 16, 50), (1, 0, 40), (1, 0, 24))


def _thread_stacks() -> dict:
    """Every thread's innermost frames, innermost first, one short string per
    frame: so the blocking call survives debuglog's per-string cut. The keys
    start with the full thread id (unique). Many threads get fewer frames and
    shorter text, never dropped, so the whole entry stays loggable."""
    names = {t.ident: t.name for t in threading.enumerate()}
    current = [(ident, traceback.extract_stack(frame)[::-1])
               for ident, frame in sys._current_frames().items()]
    out: dict = {}
    for depth, name_len, text_len in _STACK_LEVELS:
        out = {(f"{ident}:{names.get(ident, '?')[:name_len]}" if name_len else str(ident)):
               [f"{os.path.basename(f.filename)}:{f.lineno} {f.name}"[:text_len] for f in frames[:depth]]
               for ident, frames in current}
        if len(json.dumps(out)) <= _STACK_BYTES:
            return out
    return _grouped(current)


def _grouped(current: list) -> dict:
    """Last resort, for thousands of threads: thread ids grouped under their
    shared innermost frame, in chunks short enough to survive debuglog's string
    cut. Ids that still don't fit the byte budget are counted, not logged, so
    the rest of the entry (tool, age, connection) is never lost to it."""
    groups: dict = {}
    for ident, frames in current:
        top = frames[0] if frames else None
        groups.setdefault(f"{os.path.basename(top.filename)}:{top.lineno} {top.name}"[:60] if top else "?",
                          []).append(str(ident))
    out: dict = {}
    room = _STACK_BYTES - 1024      # every key, id and bit of JSON structure is charged against it
    omitted = 0
    for text, ids in sorted(groups.items(), key=lambda kv: -len(kv[1])):
        cost = 2 * len(json.dumps(text)) + 16       # key, doubled for escaping by the scrubber, plus structure
        if cost + len(ids[0]) + 4 > room:
            omitted += len(ids)                     # not even its key and one id fit
            continue
        room -= cost
        kept = []
        for i in ids:
            if len(i) + 4 > room:
                omitted += 1
                continue
            room -= len(i) + 4
            kept.append(i)
        out[text] = [",".join(kept[n:n + 100]) for n in range(0, len(kept), 100)]
    if omitted:
        out["ids omitted"] = omitted
    return out


@dataclass
class Handover:
    """What the new process needs of the connection: the client's
    ``initialize`` request as sent, whether it sent ``initialized``, its
    open ``subscriptions/listen`` requests as sent, the ids of those whose
    acknowledgement the client was sent in full, and the bytes read from
    stdin but not served."""
    initialize: str | None = None
    initialized: bool = False
    unread: bytes = b""
    listens: tuple[str, ...] = ()
    acked: tuple = ()


def take_handover() -> Handover | None:
    """The handover this process was exec'd with, if it was; it's read once
    and not passed on to anything this process starts."""
    fd = os.environ.pop(HANDOVER_ENV, None)
    if fd is None:
        return None
    try:
        with os.fdopen(int(fd), "rb") as f:
            f.seek(0)
            head, _, unread = f.read().partition(b"\n")
        state = json.loads(head)
    except (OSError, ValueError):
        return None
    return Handover(state.get("initialize"), bool(state.get("initialized")), unread,
                    tuple(state.get("listens") or ()), tuple(state.get("acked") or ()))


def _write_handover(handover: Handover) -> int:
    """An unlinked file holding the handover, open on an fd the exec keeps."""
    home = brindle_home()
    home.mkdir(parents=True, exist_ok=True)
    f = tempfile.TemporaryFile(dir=home)
    head = json.dumps({"initialize": handover.initialize, "initialized": handover.initialized,
                       "listens": list(handover.listens), "acked": list(handover.acked)})
    f.write(head.encode() + b"\n" + handover.unread)
    f.flush()
    fd = os.dup(f.fileno())
    f.close()
    os.set_inheritable(fd, True)
    return fd


def _in_thread(fn: Callable, *args) -> asyncio.Future:
    """``fn(*args)``'s outcome, from a thread of its own. Giving up the wait for
    it doesn't end the call: a thread blocked on a pipe can't be stopped. It's
    a daemon, so it can't keep this process from exiting either."""
    loop = asyncio.get_running_loop()
    outcome = loop.create_future()

    def call() -> None:
        try:
            settle, value = outcome.set_result, fn(*args)
        except Exception as e:  # noqa: BLE001 - raised where it's awaited
            settle, value = outcome.set_exception, e
        try:
            loop.call_soon_threadsafe(settle, value)
        except RuntimeError:    # the loop closed: nobody waits for it any more
            pass

    threading.Thread(target=call, name="brindle-mcp-pipe", daemon=True).start()
    return outcome


def _write_fully(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        view = view[os.write(fd, view):]


@dataclass(eq=False)
class Backend:
    """A newer install's ``brindle mcp`` this process passes its client on
    to, where it can't exec in place (Windows): ``in_fd`` its stdin,
    ``out_fd`` its stdout, ``close()`` ends its input, ``wait()`` its exit,
    once its output has ended."""
    in_fd: int
    out_fd: int
    close: Callable[[], None]
    wait: Callable[[], object] = lambda: None
    # Made on the event loop once it is taken on (_pass_on), not where it was started (a thread):
    done: anyio.Event | None = None     # its output has ended and it has exited, or it was given up on
    scope: anyio.CancelScope | None = None  # gives up reading it (_end_backend)


BACKEND_DRAIN = 10.0    # seconds backends get to answer what they were sent once the client has gone
BACKEND_ENV = "BRINDLE_MCP_BACKEND"     # set for a server start_successor starts: it never reloads itself


def take_backend_mark() -> bool:
    """Whether this process is a backend (start_successor): the server in
    front of it moves the client on to each new install, so it never starts
    one of its own. Read once, and not passed on to what it starts."""
    return os.environ.pop(BACKEND_ENV, None) is not None


def start_successor() -> Backend | None:
    """Start the installed ``brindle mcp`` (the same argv this one was
    started with) beside this process, once it has shown it works (``_ready``).
    None when no install does, or it couldn't start."""
    from brindle import spawn

    argv = upgrade.ready_install(sys.argv[1:], _ready)
    if argv is None:
        return None
    env = {k: v for k, v in os.environ.items() if k != HANDOVER_ENV}
    env[BACKEND_ENV] = "1"
    try:
        proc = spawn.piped(argv, env=env)
    except OSError:
        return None
    def wait() -> None:
        proc.wait()
        proc.stdout.close()

    return Backend(proc.stdin.fileno(), proc.stdout.fileno(), proc.stdin.close, wait)


class Connection:
    """One client on ``in_fd``/``out_fd``. ``wants_reload(reloaded)`` is asked
    before each request is served (``reloaded``: this process was exec'd by a
    reload); ``replace()`` execs the new install and returns only if it
    couldn't (False) or the exec was a fake (True). ``std``: in_fd and
    out_fd are private duplicates of fds 0 and 1, to put back before an exec.
    ``start_backend()``: where there is no exec in place, the new install
    started beside this process (start_successor), or None."""

    def __init__(self, in_fd: int, out_fd: int, handover: Handover | None = None, *,
                 wants_reload: Callable[[bool], bool], replace: Callable[[], bool],
                 std: bool = False, start_backend: Callable[[], Backend | None] | None = None) -> None:
        self.in_fd, self.out_fd, self.std = in_fd, out_fd, std
        self.reloaded = handover is not None
        self._handover = handover
        self._initialize = handover.initialize if handover else None
        self._initialized = handover.initialized if handover else False
        self._buffer = handover.unread if handover else b""
        self._wants_reload, self._replace = wants_reload, replace
        self._in_flight: set = set()    # requests to answer before a hand over
        self._listens: dict = {}        # open listen streams: request id -> the request as sent
        self._acked: set = set()        # listens whose acknowledgement the client was sent in full
        # Replayed listens whose acknowledgement the client already has (from the replaced process).
        self._client_has_ack: set = set(handover.acked) if handover else set()
        self._idle = anyio.Event()
        self._idle.set()
        self._wrote = anyio.Event()     # set while no frame is part-written: an exec would cut it
        self._wrote.set()
        self._wake = anyio.Event()
        self._failed_on = _NEVER     # the install's stamp when an exec of it last failed
        self._max_hold = _MAX_HOLD
        self._hold_until = 0.0          # when held requests stop waiting for the hand over
        self._deferred = False          # held requests outwaited the hold: reload once idle
        self.replaced = False
        self._pending: dict = {}        # tools/call request id -> (tool name, first seen)
        self._clock: Callable[[], float] = time.monotonic
        self._threaded = not hasattr(select, "PIPE_BUF")    # Windows: pipes can't be waited on
        self._reading: asyncio.Future | None = None     # threaded: the read under way, or done and not taken
        self._start_backend = start_backend or start_successor
        self._backend: Backend | None = None    # the newer install this process passes the client on to
        self._backends: list[Backend] = []      # every one started, the replaced ones too
        self._backend_stamp = _NEVER    # the install's stamp when that backend was started
        self._backend_gone = False      # it died while it served: so does this connection
        self._write_send = None         # the writer's inbox (serve), for the backends' frames
        self._to_client = None          # the backends' way into it, made at the first
        self._tg = None

    def state(self) -> dict:
        """A read-only snapshot of the connection, for the stall watchdog."""
        return {"idle": self._idle.is_set(), "in_flight": len(self._in_flight),
                "deferred_reload": self._deferred,
                "held_for_reload": self._hold_until > time.monotonic(),    # anyio's clock is the loop's monotonic
                "writer_busy": not self._wrote.is_set(), "reloaded": self.reloaded,
                "backend": self._backend is not None}

    def _track(self, message) -> None:
        """Note a tools/call for the stall watchdog, keeping the time it was first seen."""
        if isinstance(message, types.JSONRPCRequest) and message.method == "tools/call":
            self._pending.setdefault(message.id, (str((message.params or {}).get("name", "?")), self._clock()))

    def wake(self) -> None:
        """Check for a reload now, without waiting for the client's next request."""
        self._wake.set()

    async def serve(self, run: Callable[..., Awaitable[None]]) -> None:
        """Serve until the client closes stdin, or this process is replaced.
        ``run(read_stream, write_stream)`` drives the MCP server."""
        global _serving
        read_send, read_recv = anyio.create_memory_object_stream(0)
        write_send, write_recv = anyio.create_memory_object_stream(0)
        _serving += 1
        watchdog = StallWatchdog(self)
        try:
            watchdog.start()
            async with anyio.create_task_group() as tg:
                self._tg, self._write_send = tg, write_send
                tg.start_soon(self._write_all, write_recv)
                tg.start_soon(run, read_recv, write_send)
                async with read_send:
                    await self._replay(read_send)
                    await self._read_all(read_send)
                await self._end_backend()
                if self.replaced:
                    tg.cancel_scope.cancel()
            if not self.replaced and _serving == 1:
                _settle_all()
            await self._drain_settlements()
        finally:
            watchdog.stop()
            _serving -= 1
            if not _serving:
                _settle_all()   # whatever is still unwritten never will be
            if has_pending_settlements():
                drain_settlements(1.0)

    async def _drain_settlements(self) -> None:
        # Only hand off to a thread when there is something to wait for: a server that can't start
        # threads must still shut down cleanly.
        if has_pending_settlements():
            await anyio.to_thread.run_sync(drain_settlements)

    # -- reading ---------------------------------------------------------------

    async def _replay(self, send, listens: tuple[str, ...] | None = None) -> None:
        """The client's session so far, to a server that hasn't seen it: its
        ``initialize`` (answered to nobody), ``initialized`` and open listens."""
        if self._initialize is not None:
            init = json.loads(self._initialize)
            init["id"] = _INIT_ID
            await self._dispatch(send, json.dumps(init).encode())
            if self._initialized:
                await self._dispatch(send, _INITIALIZED.encode())
        if listens is None:
            listens = self._handover.listens if self._handover else ()
        for line in listens:
            await self._dispatch(send, line.encode())

    async def _read_all(self, send) -> None:
        held: list[bytes] | None = None     # lines read while waiting to hand over
        while True:
            if self._backend_gone:
                _settle_all()   # the server that served this client has died: so does the connection
                return
            if self._wake.is_set():
                self._wake = anyio.Event()
                if held is None and not self._deferred and self._should_reload():
                    held = self._hold([])
            if self._deferred and self._idle.is_set():
                self._deferred = False      # idle, nothing held: the moment the hold gave up waiting for
                if self._should_reload():
                    held = self._hold([])
            if held is not None and self._idle.is_set():
                if not self._wrote.is_set():
                    await self._wrote.wait()    # finish the frame being written first
                    continue
                if has_pending_settlements():
                    await anyio.to_thread.run_sync(drain_settlements)
                    continue
                attempted = upgrade.stamp()     # what the readiness check is about to look at
                if self._threaded:
                    moved = await self._pass_on(send, attempted)    # the held requests go to the new install
                elif self._hand_over(b"".join(held)):
                    return
                else:
                    moved = False
                if not moved:
                    self._failed_on = attempted
                    if upgrade.stamp() != attempted:
                        self.wake()     # the update went on during the attempt: look at what it left
                        # (the loop tries again once the held requests are answered)
                for line in held:
                    await self._dispatch(send, line)
                held = None
                continue
            if held is not None and anyio.current_time() >= self._hold_until:
                # Still busy (a long call in flight): serve what waited here,
                # and hold nothing more until the connection is next idle.
                self._deferred = True
                for line in held:
                    await self._dispatch(send, line)
                held = None
                continue
            line = await self._next_line(waiting=held is not None or self._deferred,
                                         until=self._hold_until if held is not None else math.inf)
            if line is None:
                continue        # idle, or woken: look again
            if line == b"":
                _settle_all()   # the client closed stdin: no reply still to come reaches it
                return
            message = _parse(line)
            self._track(message)    # from the moment it's read: a hung reload check or hand over counts
            if held is not None:
                if _answers_old_work(message, self._in_flight | self._listens.keys()):
                    await self._dispatch(send, line)
                else:
                    held.append(line)
                continue
            if isinstance(message, types.JSONRPCRequest) and not self._deferred and self._should_reload():
                held = self._hold([line])
                continue
            await self._dispatch(send, line)

    def _hold(self, held: list[bytes]) -> list[bytes]:
        """Start holding requests for a hand over, for at most ``_max_hold`` seconds."""
        self._hold_until = anyio.current_time() + self._max_hold
        return held

    def _should_reload(self) -> bool:
        """After an exec failed, only once the install changed again (it was
        mid-update, say): each request would otherwise wait for every other
        to finish, only for the exec to fail again. Once a backend serves
        (Windows), only once the install moved past the one it was started
        from: what this process's own code would say no longer counts."""
        if self._failed_on is not _NEVER and upgrade.stamp() == self._failed_on:
            return False
        if self._backend is not None:
            return upgrade.stamp() != self._backend_stamp
        return self._wants_reload(self.reloaded)

    async def _next_line(self, *, waiting: bool, until: float = math.inf) -> bytes | None:
        """The next line from the client (b"" at EOF), or None once this
        connection became idle (``waiting``), was woken, or ``until`` (an
        anyio clock time) passed first."""
        while (nl := self._buffer.find(b"\n")) < 0:
            chunk = None

            async def read(scope):
                nonlocal chunk
                if self._threaded:
                    if self._reading is None:
                        self._reading = _in_thread(os.read, self.in_fd, _CHUNK)
                    await asyncio.wait({self._reading})     # interrupted, the read goes on: the next wait takes it
                    done, self._reading = self._reading, None
                    chunk = done.result()
                else:
                    await anyio.wait_readable(self.in_fd)
                    chunk = os.read(self.in_fd, _CHUNK)     # no await after the wait: nothing read is lost
                scope.cancel()

            async def interrupt(event, scope):
                await event.wait()
                scope.cancel()

            async with anyio.create_task_group() as tg:
                tg.cancel_scope.deadline = until    # cancels only the waits: no await after the read
                tg.start_soon(read, tg.cancel_scope)
                tg.start_soon(interrupt, self._wake, tg.cancel_scope)
                if waiting:
                    tg.start_soon(interrupt, self._idle, tg.cancel_scope)
            if chunk is None:
                return None
            if chunk == b"":
                rest, self._buffer = self._buffer, b""
                return rest + b"\n" if rest.strip() else b""
            self._buffer += chunk
        line, self._buffer = self._buffer[:nl + 1], self._buffer[nl + 1:]
        return line

    async def _dispatch(self, send, line: bytes) -> None:
        if not line.strip():
            return
        try:
            message = types.jsonrpc_message_adapter.validate_json(line, by_name=False)
        except Exception as exc:  # noqa: BLE001 - the SDK answers a malformed line itself
            if self._backend is not None:
                await self._to_backend(line)    # so does the backend's
            else:
                await send.send(exc)
            return
        metadata = None
        if isinstance(message, types.JSONRPCRequest):
            _cancelled.discard(str(message.id))
            if message.method == "initialize" and self._initialize is None:
                self._initialize = line.decode("utf-8", "replace")
            if message.method == _LISTEN:
                self._listens[message.id] = line.decode("utf-8", "replace").strip()
            else:
                self._in_flight.add(message.id)
                self._idle = anyio.Event()
                self._track(message)
            # A request the client cancelled is never answered: it ends here.
            metadata = ServerMessageMetadata(on_request_unanswered=lambda rid=message.id: self._unanswered(rid))
        elif isinstance(message, types.JSONRPCNotification) and message.method == "notifications/initialized":
            self._initialized = True
        elif isinstance(message, types.JSONRPCNotification) and message.method == "notifications/cancelled":
            # Also after its handler returned, while the response still waits to
            # be written: the client stops waiting for it either way.
            _settle((message.params or {}).get("requestId"), False)
        if self._backend is None:
            await send.send(SessionMessage(message, metadata))
            return
        await self._to_backend(line)
        if isinstance(message, types.JSONRPCNotification) and message.method == "notifications/cancelled":
            # The backend never answers a request the client cancelled: it ends here.
            cancelled = (message.params or {}).get("requestId")
            if cancelled in self._in_flight or cancelled in self._listens:
                await self._settled(cancelled)

    async def _to_backend(self, line: bytes) -> None:
        """Pass a line from the client on to the backend, whole."""
        backend = self._backend
        writing = _in_thread(_write_fully, backend.in_fd, line if line.endswith(b"\n") else line + b"\n")
        await asyncio.wait({writing})   # cancelled, this leaves the future for the thread to settle
        try:
            writing.result()
        except OSError:
            if backend is self._backend:
                self._backend_gone = True   # its input is closed: it died
                self.wake()

    # -- writing ---------------------------------------------------------------

    async def _write_all(self, recv) -> None:
        async with recv:
            async for item in recv:
                if isinstance(item, tuple):     # a backend's frame (_from_backend)
                    source, session_message = item
                    if source is not self._backend:
                        continue    # one that has been replaced: not the client's any more
                elif self._backend is not None:
                    continue        # the in-process server's, which a backend has replaced
                else:
                    session_message = item
                message = session_message.message
                answered = getattr(message, "id", None) if isinstance(
                    message, types.JSONRPCResponse | types.JSONRPCError) else None
                ack = _acknowledges(message)
                if ack in self._client_has_ack:
                    self._client_has_ack.discard(ack)   # the replaced process sent it
                    self._acked.add(ack)
                elif answered != _INIT_ID:
                    data = (message.model_dump_json(by_alias=True, exclude_unset=True) + "\n").encode()
                    self._wrote = anyio.Event()
                    try:
                        await self._write(data)
                    except BaseException:
                        _settle_all()   # the client is gone: nothing more reaches it
                        raise
                    finally:
                        self._wrote.set()
                    if ack is not None:
                        self._acked.add(ack)    # only now does the client have it
                if answered is not None:
                    _settle(answered, True)
                    await self._settled(answered)

    async def _write(self, data: bytes) -> None:
        """Write ``data`` to the client a pipe buffer's worth at a time,
        waiting (not blocking) for room in between: a client slow to read its
        end never stalls the event loop, so a cancel or EOF it sends
        meanwhile is still read, and settles the request before its response
        is through. A pipe only reports writable with PIPE_BUF bytes free,
        so a write of at most that never blocks. On Windows a thread blocks
        on the whole of it instead."""
        if self._threaded:
            writing = _in_thread(_write_fully, self.out_fd, data)
            await asyncio.wait({writing})   # cancelled, this leaves the future for the thread to settle
            return writing.result()
        view = memoryview(data)
        while view:
            await anyio.wait_writable(self.out_fd)
            view = view[os.write(self.out_fd, view[:select.PIPE_BUF]):]

    async def _unanswered(self, request_id) -> None:
        _settle(request_id, False)
        await self._settled(request_id)

    async def _settled(self, request_id) -> None:
        _cancelled.discard(str(request_id))
        self._in_flight.discard(request_id)
        self._pending.pop(request_id, None)
        self._listens.pop(request_id, None)     # a stream that ended isn't handed over
        self._acked.discard(request_id)
        if not self._in_flight:
            self._idle.set()

    # -- handing over ----------------------------------------------------------

    def _hand_over(self, held: bytes) -> bool:
        """Exec the new install with ``held`` and the unread buffer as its
        input. False, with nothing lost, when it couldn't."""
        drain_settlements()
        handover = Handover(self._initialize, self._initialized, held + self._buffer,
                            tuple(self._listens.values()), tuple(i for i in self._listens if i in self._acked))
        try:
            fd = _write_handover(handover)
        except OSError:
            return False
        os.environ[HANDOVER_ENV] = str(fd)
        logging.getLogger(__name__).warning(
            "brindle mcp: brindle or its database changed; reloading if the installed brindle is ready (pid %d)",
            os.getpid())
        if self.std:
            os.dup2(self.in_fd, 0)
            os.dup2(self.out_fd, 1)
        try:
            self.replaced = self._replace()
        finally:
            if not self.replaced:
                os.environ.pop(HANDOVER_ENV, None)
                os.close(fd)
                if self.std:
                    _divert()
        if self.replaced:
            self._buffer = b""
        else:
            logging.getLogger(__name__).warning("brindle mcp: no working newer install; not reloaded")
        return self.replaced

    # -- passing on to a backend (no exec in place) ------------------------------

    async def _pass_on(self, send, attempted) -> bool:
        """Where there is no exec in place: start the new install beside this
        process and pass the client on to it, replaying its session. Called
        idle, as a hand over is. False, with the current server (in-process,
        or the backend before) still serving, when it couldn't start."""
        log = logging.getLogger(__name__)
        log.warning("brindle mcp: brindle or its database changed; starting the installed brindle "
                    "for this client if it is ready (pid %d)", os.getpid())
        backend = await anyio.to_thread.run_sync(self._start_backend)
        if backend is None:
            log.warning("brindle mcp: no working newer install; this server goes on serving")
            return False
        if self._to_client is None:
            self._to_client = self._write_send.clone()
        backend.done, backend.scope = anyio.Event(), anyio.CancelScope()
        old, self._backend, self._backend_stamp = self._backend, backend, attempted
        self._backends.append(backend)
        self._tg.start_soon(self._from_backend, backend)
        if old is not None:
            old.close()     # idle: it has answered everything; its EOF ends it
        # Acknowledgements the client already has, of the listens replayed below: not sent again.
        self._client_has_ack = set(self._acked) & set(self._listens)
        await self._replay(send, tuple(self._listens.values()))
        self.reloaded = True
        return True

    async def _from_backend(self, backend: Backend) -> None:
        """Copy ``backend``'s frames to the writer while it is the one serving;
        once replaced, read on to its end, and drop what it sends. Given up
        (``backend.scope``) when the connection ends and it hasn't: the
        thread reading it and the wait for its exit are left, not stopped."""
        buffer = b""
        try:
            with backend.scope:
                while True:
                    reading = _in_thread(os.read, backend.out_fd, _CHUNK)
                    await asyncio.wait({reading})
                    try:
                        chunk = reading.result()
                    except OSError:
                        chunk = b""
                    if not chunk:
                        break
                    buffer += chunk
                    while (nl := buffer.find(b"\n")) >= 0:
                        line, buffer = buffer[:nl + 1], buffer[nl + 1:]
                        if backend is not self._backend or not line.strip():
                            continue
                        message = _parse(line)
                        if message is None:
                            logging.getLogger(__name__).warning("brindle mcp: the backend wrote a line "
                                                                "that isn't JSON-RPC; dropped")
                            continue
                        await self._to_client.send((backend, SessionMessage(message)))
                await anyio.to_thread.run_sync(backend.wait, abandon_on_cancel=True)
        finally:
            backend.done.set()
            if backend is self._backend and not self._backend_gone:
                self._backend_gone = True   # it ended while serving: the client sees a server that died
                self.wake()

    async def _end_backend(self) -> None:
        """The client has gone (or the backend died): close the backend's
        input, and let it and any it replaced that are still running answer
        what they were sent, up to BACKEND_DRAIN seconds. One that hasn't
        ended by then (it doesn't exit on EOF, or is stuck in a call) is no
        longer read, so this process can exit; it is left running, not ended.
        Then close the backends' way to the writer."""
        backend = self._backend
        if backend is not None and not backend.done.is_set():
            self._backend_gone = True   # it ends because we end: nothing to wake for
            backend.close()
        live = [b for b in self._backends if not b.done.is_set()]
        if live:
            with anyio.move_on_after(BACKEND_DRAIN):
                for b in live:
                    await b.done.wait()
            for b in live:
                b.scope.cancel()
        if self._to_client is not None:
            await self._to_client.aclose()


def _parse(line: bytes):
    try:
        return types.jsonrpc_message_adapter.validate_json(line, by_name=False)
    except Exception:  # noqa: BLE001 - _dispatch reports it
        return None


def _acknowledges(message):
    """The listen stream ``message`` acknowledges (its request id), or None."""
    if isinstance(message, types.JSONRPCNotification) and message.method == _LISTEN_ACK:
        return ((message.params or {}).get("_meta") or {}).get(_SUBSCRIPTION_ID)
    return None


def _answers_old_work(message, in_flight: set) -> bool:
    """Whether a line read while waiting to hand over belongs to a request
    this process is still serving: the client's answer to a request of ours
    (an elicitation), or a cancel of one of its requests."""
    if isinstance(message, types.JSONRPCResponse | types.JSONRPCError):
        return True
    if isinstance(message, types.JSONRPCNotification) and message.method == "notifications/cancelled":
        return (message.params or {}).get("requestId") in in_flight
    return False


def _divert() -> None:
    """Point fds 0 and 1 away from the wire, so children and stray prints
    can't read the client's input or corrupt its output."""
    null = os.open(os.devnull, os.O_RDONLY)
    os.dup2(null, 0)
    os.close(null)
    os.dup2(2, 1)


def claim_stdio() -> tuple[int, int]:
    """Private, close-on-exec duplicates of stdin and stdout; fds 0 and 1 are
    diverted while this process serves on them."""
    try:
        import fcntl
    except ImportError:     # Windows: os.dup's aren't inherited either
        in_fd, out_fd = os.dup(0), os.dup(1)
    else:
        in_fd = fcntl.fcntl(0, fcntl.F_DUPFD_CLOEXEC, 3)
        out_fd = fcntl.fcntl(1, fcntl.F_DUPFD_CLOEXEC, 3)
    _divert()
    return in_fd, out_fd


PREFLIGHT_SECONDS = 60.0


def _ready(argv: list[str]) -> bool:
    """Whether ``argv`` starts an MCP server that can take over: ``argv
    --check`` imports its whole server and finds the database no newer than
    its code. An install that is still being written, an interpreter left
    without its brindle, or an install as old as this one all fail it."""
    from brindle import spawn

    env = {k: v for k, v in os.environ.items() if k != HANDOVER_ENV}
    try:
        checked = spawn.read([*argv, "--check"], env=env, input="", timeout=PREFLIGHT_SECONDS)
    except Exception:  # noqa: BLE001 - a launcher that can't run, or hangs, isn't ready
        return False
    return checked.returncode == 0


def replace() -> bool:
    """Exec the installed ``brindle mcp`` (the same argv this one was started
    with), once it has shown it works."""
    return upgrade.exec_install(sys.argv[1:], ready=_ready)
