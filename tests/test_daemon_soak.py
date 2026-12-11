"""The daemon under repeated use: the read routes and the events feed, on a
real tmux server, must hand back every fd and SQLite connection they open."""

import asyncio
import contextlib
import faulthandler
import gc
import json
import os
import signal
import sqlite3
import socket
import subprocess
import sys
import _thread
import threading
import time
from collections import Counter

import anyio
import httpx2 as httpx
import pytest
from starlette.testclient import TestClient

from brindle import git, identity_lock, spawn, tmux, workspaces
from brindle.daemon import lifecycle, session_review
from brindle.daemon.app import build_app
from brindle.db import Agent, Workspace

TOKEN = "t" * 43
# One load round: each read route once, then this many events-feed clients. Three rounds (the warm-up
# and two measured) do no more of either than the two rounds of twice the routes and 10 clients before.
ROUNDS = 1
EVENT_CLIENTS = 7

DEADLINE = 120.0 if sys.platform == "win32" else 50.0   # seconds the whole test may wait on the daemon (Windows takes ~40)
pause = threading.Event()   # never set: pause.wait(n) is a plain timed wait

# path -> the status it must answer; the 404s and the 402 are deliberate error paths
READ_PATHS = {
    "/v1/meta": 200, "/v1/repos": 200, "/v1/sessions?repo={repo}": 200, "/v1/snapshot": 200,
    "/v1/goal?repo={repo}": 200, "/v1/inbox": 200, "/v1/agents/w1": 200, "/v1/agents/missing": 404,
    "/v1/workspaces/{ws}/diff": 200, "/v1/workspaces/{ws}/file?path=app.py": 200,
    "/v1/workspaces/{ws}/file?path=nope.py": 404, "/v1/decisions?repo={repo}": 200,
    "/v1/kb/sources?repo={repo}": 200, "/v1/kb/search?repo={repo}&q=x": 200, "/v1/profiles": 200,
    "/v1/profiles/developer": 200, "/v1/config?repo={repo}": 200, "/v1/routing?repo={repo}": 200,
    "/v1/doctor": 200, "/v1/providers/claude/preflight?repo={repo}": 200, "/v1/account": 200,
    "/v1/cost": 402,    # Pro-gated: refused after the route opened its DB
}


@contextlib.contextmanager
def wall_clock(seconds: float):
    """Interrupt the test thread after ``seconds`` wherever it is waiting (a
    handshake, an HTTP call, a receive, cleanup): the client's own waits have
    no timeout. The serial pass runs tests on the main thread, where alarms land.
    Windows has no interval timer signal: a watchdog thread raises KeyboardInterrupt
    in the main thread (``_thread.interrupt_main``), turned into the same TimeoutError."""
    message = f"the daemon soak took over {seconds:.0f}s: it is stalled"
    # Should the raise itself be swallowed or cleanup block, print where and kill the run.
    faulthandler.dump_traceback_later(seconds + 5, exit=True)
    if sys.platform == "win32":
        expired = threading.Event()
        watchdog = threading.Timer(seconds, lambda: (expired.set(), _thread.interrupt_main()))
        watchdog.daemon = True
        watchdog.start()
        try:
            yield
        except KeyboardInterrupt:
            if expired.is_set():
                raise TimeoutError(message) from None
            raise
        finally:
            watchdog.cancel()
            faulthandler.cancel_dump_traceback_later()
        return

    def expire(signum, frame):
        raise TimeoutError(message)

    old = signal.signal(signal.SIGALRM, expire)
    signal.setitimer(signal.ITIMER_REAL, seconds)
    try:
        yield
    finally:
        faulthandler.cancel_dump_traceback_later()
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, old)


class Tracked(sqlite3.Connection):
    """A connection that says whether it is still open."""

    live: set = set()

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        Tracked.live.add(id(self))

    def close(self):
        super().close()
        Tracked.live.discard(id(self))


# Kinds of handle no growth is allowed in: a POSIX descriptor, and on Windows a File (a file, pipe or
# socket, what a descriptor is on POSIX) or a Process (a child whose Popen was never let go). Other kinds
# may grow once, by less than one handle per request: the system's own thread pool workers (Thread, Event,
# ALPC Port) come and go on idle timers. The 425 handles against 407 that CI runs (47734613858,
# 47890839488, 47946824961) found were not those: they were Semaphores of locks only a reference cycle
# held (a cached LicenseError's traceback, fixed in license.request_cached), which the old count, taken
# without a collection, saw or not by when the collector last ran (soak-handles.md in scripts/windows).
# A stopped Thread still held (STOPPED_THREAD, counted on every platform) is strict too: it is a few
# bytes on POSIX but two kernel Semaphores on Windows, and a daemon that runs for days must not keep them.
STOPPED_THREAD = "stopped Thread"
STRICT = frozenset({"fd", "File", "Process", STOPPED_THREAD})
UNKNOWN = "?"       # a handle closed while its kind was being asked


def census() -> Counter:
    """This process's open handles by kind: ``fd`` for each descriptor on POSIX,
    each handle's object type on Windows. Counted after a garbage collection:
    what only a reference cycle holds (a Popen's process handle, a file) is let
    go at whichever collection comes next, and two counts must agree on it."""
    gc.collect()
    if sys.platform != "win32":
        return Counter({"fd": len(os.listdir("/dev/fd"))})
    return Counter(_windows_handle_types())


def _windows_handle_types() -> list[str]:
    """The object type of each handle this process has open, from
    NtQueryInformationProcess(ProcessHandleInformation) and NtQueryObject."""
    import ctypes
    from ctypes import wintypes

    class Entry(ctypes.Structure):     # PROCESS_HANDLE_TABLE_ENTRY_INFO
        _fields_ = [("handle", wintypes.HANDLE), ("handle_count", ctypes.c_size_t),
                    ("pointer_count", ctypes.c_size_t), ("access", wintypes.DWORD),
                    ("type_index", wintypes.ULONG), ("attributes", wintypes.ULONG), ("reserved", wintypes.ULONG)]

    class Name(ctypes.Structure):      # UNICODE_STRING, at the start of OBJECT_TYPE_INFORMATION
        _fields_ = [("length", wintypes.USHORT), ("maximum", wintypes.USHORT), ("buffer", ctypes.c_void_p)]

    handle_information, type_information, length_mismatch = 51, 2, 0xC0000004
    ntdll = ctypes.WinDLL("ntdll")
    for call in (ntdll.NtQueryInformationProcess, ntdll.NtQueryObject):
        call.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.ULONG,
                         ctypes.POINTER(wintypes.ULONG)]
        call.restype = ctypes.c_ulong
    size, needed = 64 * 1024, wintypes.ULONG()
    for _ in range(8):      # the table can grow between asking its size and reading it
        table = ctypes.create_string_buffer(size)
        status = ntdll.NtQueryInformationProcess(wintypes.HANDLE(-1), handle_information, table, size,
                                                 ctypes.byref(needed))
        if status != length_mismatch:
            break
        size = max(2 * size, needed.value + 4096)
    if status:
        raise OSError(f"no handle list: NTSTATUS {status:#x}")
    count = ctypes.c_size_t.from_buffer(table).value
    entries = (Entry * count).from_buffer(table, 2 * ctypes.sizeof(ctypes.c_size_t))
    names: dict[int, str] = {}      # type index: its name, asked of the first handle of the type
    info, kinds = ctypes.create_string_buffer(4096), []
    for entry in entries:
        name = names.get(entry.type_index)
        if name is None:
            if ntdll.NtQueryObject(entry.handle, type_information, info, len(info), None):
                kinds.append(UNKNOWN)   # the next handle of its type is asked instead
                continue
            got = Name.from_buffer(info)
            name = names[entry.type_index] = ctypes.wstring_at(got.buffer, got.length // 2)
        kinds.append(name)
    return kinds


LOCK_TYPES = (type(threading.Lock()), type(threading.RLock()))


def lock_owners() -> Counter:
    """Each live ``_thread.lock`` and ``_thread.RLock`` reachable from an object the
    collector tracks, counted by the type of the first such object found holding it.
    On CPython 3.12 for Windows each of these locks holds a kernel Semaphore (its
    emulated condition variable), so this explains that kind of the census."""
    owners: dict[int, str] = {}
    for holder in gc.get_objects():
        for ref in gc.get_referents(holder):
            if type(ref) in LOCK_TYPES and id(ref) not in owners:
                owners[id(ref)] = f"{type(holder).__module__}.{type(holder).__qualname__}"
    return Counter(owners.values())


def stopped_threads() -> int:
    """How many Thread objects that have finished something still holds. Each keeps
    its locks, so on Windows these grow the census's Semaphores: two CI runs
    (47903386646, 47909598863) found 188, 190, 192, one such thread per round,
    which the test's own fixture kept (soak-semaphores.md in scripts/windows)."""
    return sum(1 for o in gc.get_objects() if isinstance(o, threading.Thread) and o.ident and not o.is_alive())


def strict(counts: Counter) -> int:
    """How many of ``counts`` are of a kind in STRICT: what the soak waits on to settle."""
    return sum(n for kind, n in counts.items() if kind in STRICT)


def leaks(counts: list[Counter], requests: int) -> dict[str, list[int]]:
    """What grew like a leak across ``counts``, a census after the warm-up and
    one after each load round of ``requests`` requests: each kind (and
    ``total``) that did, with its growth at each round from the first count.

    A leak grows with the work; a bundle opened once does not. So: a STRICT
    kind above its first count at all (one that dipped and came back is not);
    growth of another kind, or of the total, of one handle per request or more,
    from the first count (half that rate shows by the second round) or within
    a single round."""
    def total(c: Counter) -> int:
        return sum(c.values())

    found = {}
    for kind in sorted({kind for c in counts for kind in c} | {"total"}):
        at = [total(c) if kind == "total" else c[kind] for c in counts]
        grown = [n - at[0] for n in at[1:]]
        each = [n - previous for previous, n in zip(at, at[1:])]
        if max(grown) >= (1 if kind in STRICT else requests) or (kind not in STRICT and max(each) >= requests):
            found[kind] = grown
    return found


@pytest.mark.parametrize("rounds, leaked", [
    pytest.param([Counter(), Counter({"Event": 8, "IRTimer": 4, "WaitCompletionPacket": 4, "TpWorkerFactory": 1,
                                      "IoCompletion": 1}), Counter({"Event": 8})], False,
                 marks=pytest.mark.variant("a bundle of the system thread pool's kinds opened once, other than "
                                           "File (the mix is invented: a pool's workers come and go)")),
    pytest.param([Counter({"Event": 20, "Semaphore": 20}), Counter({"Event": 40, "Semaphore": 40})], True,
                 marks=pytest.mark.variant("a leak spread over two kinds, each under the limit: only the total shows it")),
    pytest.param([Counter({"File": -1}), Counter()], False,
                 marks=pytest.mark.variant("a file closed after one count and opened again by the next is no leak")),
    pytest.param([Counter({"Key": 27}), Counter({"Key": 54})], True,
                 marks=pytest.mark.variant("a leak at half a handle per request shows only by the second round")),
    pytest.param([Counter({"File": 1}), Counter({"File": 1})], True,
                 marks=pytest.mark.variant("a single file, pipe or socket left open")),
])
def test_the_soak_tells_a_leak_from_a_bundle_opened_once(rounds, leaked):
    after_warm_up = Counter({"File": 230, "Process": 1, "Event": 96, "Thread": 38, "Key": 28, "ALPC Port": 6})
    assert bool(leaks([after_warm_up] + [after_warm_up + grown for grown in rounds], requests=54)) is leaked


def control(tmp_path) -> None:
    """Check that the census sees what a leak holds: a file and a child process
    held open must show in it, and kinds it can't name must stay few, so a
    census that counts nothing can't let the soak pass."""
    before = census()
    assert sum(before.values()) > 0 and before[UNKNOWN] <= sum(before.values()) // 20, before
    with open(tmp_path / "held", "w"), \
            subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE) as child:
        grown = census() - before
        child.stdin.close()
    if sys.platform == "win32":     # the file and the child's stdin pipe; the child itself
        assert grown["File"] >= 2 and grown["Process"] >= 1, grown
    else:
        assert grown["fd"] >= 2, grown


def settled(measure, key=lambda value: value, limit: float = 5.0):
    """``measure()`` once ``key`` of it has stopped changing for a second
    (worker threads are still winding down after a socket closes)."""
    deadline, last, same = time.monotonic() + limit, None, 0
    while time.monotonic() < deadline:
        now = measure()
        same = same + 1 if key(now) == last else 0
        if same >= 5:
            return now
        last = key(now)
        pause.wait(0.2)
    return measure()


class Sockets:
    """WebSockets whose receives give up at ``deadline`` (a monotonic time):
    a daemon that never answers fails the test instead of hanging it."""

    def __init__(self, client, deadline: float) -> None:
        self.client, self.deadline = client, deadline

    @contextlib.contextmanager
    def connect(self, path):
        with self.client.websocket_connect(path) as sock:
            sock.send_text(TOKEN)
            yield sock

    def receive(self, sock):
        """The next frame's payload (text parsed as JSON, else bytes)."""
        async def next_message():
            with anyio.fail_after(max(0.0, self.deadline - time.monotonic())):
                return await sock._send_rx.receive()    # what sock.receive() waits on, with a timeout

        try:
            message = sock.portal.call(next_message)
        except TimeoutError:
            pytest.fail("no frame from the daemon before the deadline")
        assert message["type"] == "websocket.send", message
        return json.loads(message["text"]) if message.get("text") is not None else message["bytes"]


@pytest.mark.serial
@pytest.mark.slow("a leak soak must repeat every read route and the events feed against a real tmux server")
def test_daemon_leaks_nothing_under_load(db, repo, monkeypatch, tmp_path, record_property):
    control(tmp_path)
    ws = workspaces.create(db, str(repo), "feat/soak").workspace
    shell = "cmd" if sys.platform == "win32" else "sh"
    pane = tmux._tmux("new-session", "-d", "-s", "soak", "-P", "-F", "#{pane_id}", shell).stdout.strip()
    db.add_agent(Agent("w1", ws.id, "developer", "claude", None, "assign", "idle", pane, None, 1000.0,
                       tmux_server=tmux.current_server()))
    # The daemon is the file's only user, as in production: SQLite keeps the fd
    # of a connection closed beside another open one, which is not a leak.
    db.conn.close()
    monkeypatch.setattr(identity_lock, "locked_by", lambda a: None)
    real_connect = sqlite3.connect
    monkeypatch.setattr(sqlite3, "connect", lambda *a, **kw: real_connect(*a, **{**kw, "factory": Tracked}))
    paths = {p.format(repo=repo, ws=ws.id): status for p, status in READ_PATHS.items()}
    headers = {"Authorization": f"Bearer {TOKEN}"}

    def hammer(client, socks) -> int:
        """One load round; returns how many requests it made."""
        requests = 0
        for _ in range(ROUNDS):
            for path, status in paths.items():
                got = client.get(path, headers=headers).status_code
                requests += 1
                assert got == status, f"{path}: {got}, expected {status}"
        for _ in range(EVENT_CLIENTS):
            with socks.connect("/v1/events") as sock:
                requests += 1
                socks.receive(sock)     # the replay: the feed has its DB open
        return requests

    def record(name: str) -> Counter:
        """The settled census, recorded with the test's result, pass or fail:
        the kinds Windows' handles are of are known only from such records."""
        # The read's background threads (view.read_screens_later) may still be ending: settle on them too.
        counts = settled(lambda: census() + Counter({STOPPED_THREAD: stopped_threads()}), key=strict)
        record_property(f"handles_{name}", dict(sorted(counts.items())))
        record_property(f"locks_{name}", dict(sorted(lock_owners().items())))
        return counts

    deadline = time.monotonic() + DEADLINE
    with wall_clock(DEADLINE), TestClient(build_app(TOKEN)) as client:
        socks = Sockets(client, deadline)
        requests = hammer(client, socks)   # warm-up: lazily opened files and thread pools are not leaks
        counts = [record("after_warm_up")]
        conns = settled(lambda: len(Tracked.live))
        for round_ in ("after_round_1", "after_round_2"):
            hammer(client, socks)
            counts.append(record(round_))
        found = leaks(counts, requests)
        assert not found, f"grew like a leak over {requests} requests a round (growth per round): {found}"
        assert settled(lambda: len(Tracked.live)) <= conns


@pytest.mark.serial
@pytest.mark.variant("Long supervisor history with clients abandoning and re-asking for attributed diffs")
def test_session_diff_overload(db, repo, monkeypatch):
    # Import 204 worker commits and 12 genuine two-parent supervisor merges.
    # The final merge deletes a base file, making attribution walk the whole history.
    base, stream = git.out(["rev-parse", "HEAD"], repo), []
    parent = base
    for step in range(3):
        for part in range(18):
            mark = step * 18 + part + 1
            branch = "session" if part == 17 else f"worker-{step}"
            subject = f"Merge branch 'worker-{step}'" if part == 17 else f"edit {mark}"
            content = f"worker {step}, revision {min(part, 16)}\n"
            first = f":{mark - 1}" if 0 < part < 17 else parent
            stream += [f"commit refs/heads/{branch}\nmark :{mark}\n",
                       f"committer Test <test@example.com> {1700000000 + mark} +0000\n",
                       f"data {len(subject)}\n{subject}\nfrom {first}\n"]
            if part == 17:
                stream.append(f"merge :{mark - 1}\n")
            for file in range(2):
                stream.append(f"M 100644 inline file-{step}-{file}.txt\ndata {len(content)}\n{content}")
            if step == 2:
                stream.append("D app.py\n")
            stream.append("\n")
        parent = f":{mark}"
    git.run(["fast-import", "--quiet"], repo, input="".join(stream))
    git.run(["checkout", "-q", "session"], repo)
    db.add_workspace(Workspace("overload", str(repo), "session", "root", "session", "main",
                               str(repo), None, "unused", 1000.0))
    db.add_agent(Agent("overload", "overload", "supervisor", "claude", None, "interactive",
                       "idle", "", None, 1000.0))
    db.conn.close()
    local, started, completed, stopped = threading.local(), [], [], []
    # Heavy diffs hold their worker until the sampler has seen the lane busy, so overlap is forced.
    heavy_busy, gate_armed = threading.Event(), threading.Event()
    real_git, real_diff = git.run, session_review.diff

    def counted(*args, **kwargs):
        if hasattr(local, "count"):
            local.count += 1
        return real_git(*args, **kwargs)

    def measured(*args):
        if gate_armed.is_set():
            heavy_busy.wait()       # hold the heavy lane until a cheap read has seen it busy
        start, local.count = time.monotonic(), 0
        started.append(start)
        try:
            result = real_diff(*args)
            completed.append((local.count, time.monotonic() - start, len(result["files"])))
            return result
        except spawn.Busy:          # its client left: brindle.spawn stopped its reads
            stopped.append(start)
            raise
        finally:
            del local.count

    monkeypatch.setattr(git, "run", counted)
    monkeypatch.setattr(session_review, "diff", measured)

    async def exercise():
        # 5x under the 5 s starvation it guards; CI macOS runners hit 146 ms. Windows: half of it, as
        # one read of eight took 1.219 s there with every pool free (ci-failure-causes.md in scripts/windows).
        short, cheap_bound = 0.075, 2.5 if sys.platform == "win32" else 1.0
        lag_step = 0.05     # the loop-lag probe's interval: how late the loop runs a callback due then
        limiter = anyio.to_thread.current_default_thread_limiter()
        samples, abandoned, shed, answered, latencies = [], [], [], [], {}
        loop = asyncio.get_running_loop()
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        app = build_app(TOKEN)
        lane = app.app.state.heavy_read_lane
        server = lifecycle.make_server(app)
        server.config.load()
        server.lifespan = server.config.lifespan_class(server.config)
        await server.startup(sockets=[sock])
        url = f"http://127.0.0.1:{sock.getsockname()[1]}"
        try:
            async with httpx.AsyncClient(base_url=url, headers={"Authorization": f"Bearer {TOKEN}"},
                                         timeout=DEADLINE, trust_env=False) as client:
                async def read(path, key):
                    start = time.monotonic()
                    response = await client.get(path)
                    response.raise_for_status()
                    latencies[key] = time.monotonic() - start
                    return response

                response = await read("/v1/sessions/overload/diff", "diff_baseline")
                nfiles = len(response.json()["files"])
                assert nfiles == 7
                await read("/v1/meta", "meta_baseline")
                await read("/v1/repos", "repos_baseline")

                async def poll():
                    for _ in range(3):
                        try:
                            response = await client.get("/v1/sessions/overload/diff",
                                                        timeout=httpx.Timeout(DEADLINE, read=short))
                            if response.status_code == 503 and response.json().get("error", {}).get("code") == "busy":
                                shed.append(time.monotonic())
                            else:
                                response.raise_for_status()
                                answered.append(time.monotonic())
                        except httpx.ReadTimeout:
                            abandoned.append(time.monotonic())
                        stats = limiter.statistics()
                        samples.append((stats.borrowed_tokens, stats.tasks_waiting, lane.workers.borrowed_tokens))

                async def sample_cheap():
                    # Cheap reads while the pollers' diffs are really running.
                    while not pollers_done.is_set():
                        for path in ("/v1/meta", "/v1/repos"):
                            busy = lane.workers.borrowed_tokens > 0
                            start = time.monotonic()
                            (await client.get(path)).raise_for_status()
                            # Busy if the heavy lane held a worker when the request began or ended.
                            # The route and start time too: a slow read is then named, and set
                            # against the loop lag at that moment.
                            during.append((time.monotonic() - start,
                                           busy or lane.workers.borrowed_tokens > 0, path, start - began))
                            if during[-1][1]:
                                heavy_busy.set()

                async def probe_lag():
                    # How late the loop runs a callback due lag_step on: a large lag while a read
                    # is slow is sync work on the loop; a read slow with the loop on time is the machine.
                    while not pollers_done.is_set():
                        due, woke = time.monotonic() + lag_step, loop.create_future()
                        loop.call_later(lag_step, woke.set_result, None)
                        await woke
                        lags.append((due - began, time.monotonic() - due))

                # Drop the cached diff: the first poll recomputes the full history.
                session_review._forget()
                gate_armed.set()
                pollers_done, during, lags, began = asyncio.Event(), [], [], time.monotonic()
                sampler, prober = asyncio.ensure_future(sample_cheap()), asyncio.ensure_future(probe_lag())
                outcomes = await asyncio.gather(*(poll() for _ in range(4)), return_exceptions=True)
                pollers_done.set()
                await asyncio.gather(sampler, prober)
                assert all(outcome is None for outcome in outcomes), outcomes
                overlapped = [seconds for seconds, busy, _, _ in during if busy]
                assert overlapped, "no cheap read overlapped heavy work"
                window = [seconds for seconds, _, _, _ in during]
                slowest = sorted(during)[-1]
                # Each read: its route, when it began and took (s from the sampling's start); the
                # loop's largest lag, and its largest while the slowest read ran.
                reads = [[path, round(at, 3), round(seconds, 3)] for seconds, _, path, at in during]
                lag_max = max(lags, key=lambda lag: lag[1], default=(0.0, 0.0))
                lag_during_slowest = max((late for due, late in lags
                                          if slowest[3] <= due <= slowest[3] + slowest[0] + lag_step), default=0.0)
                timing = {"slowest_read": [slowest[2], round(slowest[3], 3), round(slowest[0], 3)],
                          "loop_lag_during_slowest_s": round(lag_during_slowest, 3),
                          "loop_lag_max_at_s": [round(lag_max[1], 3), round(lag_max[0], 3)], "reads": reads}
                executor = loop._default_executor
                executor_at_probe = [len(executor._threads), executor._work_queue.qsize()] if executor else [0, 0]
                executor_start = time.monotonic()
                await asyncio.to_thread(lambda: None)
                executor_latency = time.monotonic() - executor_start
                occupancy = limiter.statistics()
                heavy_at_probe = [lane.admission.borrowed_tokens, lane.workers.borrowed_tokens]
                await asyncio.gather(read("/v1/meta", "meta_loaded"), read("/v1/repos", "repos_loaded"))
        finally:
            # Disconnected requests still own real workers; drain before closing the loop.
            await asyncio.gather(*list(server.server_state.tasks))
            await server.shutdown(sockets=[sock])
            sock.close()
        print("OVERLOAD " + json.dumps({
            "latencies_s": latencies, "cheap_during_diffs": [len(overlapped), len(window), max(window)],
            "abandoned": len(abandoned), "shed": len(shed), "answered": len(answered),
            "diffs_completed": len(completed), "git_per_diff": sorted({c[0] for c in completed}),
            "diffs_stopped": len(stopped),
            "diff_seconds_min_max": [min(c[1] for c in completed[1:] or completed),
                                     max(c[1] for c in completed[1:] or completed)],
            "anyio_capacity": limiter.total_tokens, "anyio_peak_active": max(s[0] for s in samples),
            "anyio_peak_queued": max(s[1] for s in samples),
            "anyio_at_probe": [occupancy.borrowed_tokens, occupancy.tasks_waiting],
            "heavy_capacity": lane.workers.total_tokens, "heavy_peak_active": max(s[2] for s in samples),
            "heavy_admission_workers_at_probe": heavy_at_probe,
            "executor_probe_s": executor_latency, "executor_threads_queued_at_probe": executor_at_probe,
            **timing,
        }, sort_keys=True))
        # A busy response can itself arrive after the client's short bound.
        assert len(answered) + len(abandoned) + len(shed) == 12
        # Every diff either finished in full or was stopped with its client; none is lost.
        # How many start depends on how fast the cache answers and the lane sheds the rest
        # (a fast runner starts just one); `overlapped` above proves heavy work really ran.
        assert len(completed) + len(stopped) == len(started) >= 1
        assert all(c[2] == nfiles for c in completed)
        assert limiter.borrowed_tokens == 0
        assert lane.admission.borrowed_tokens == lane.workers.borrowed_tokens == 0
        assert occupancy.tasks_waiting == 0
        assert occupancy.borrowed_tokens < occupancy.total_tokens
        assert max(latencies["meta_loaded"], latencies["repos_loaded"]) < cheap_bound, latencies
        assert max(window) < cheap_bound, timing

    with wall_clock(DEADLINE):
        asyncio.run(exercise())
