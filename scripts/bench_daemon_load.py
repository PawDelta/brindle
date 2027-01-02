"""Replay an app workload against a real, isolated POSIX brindle daemon.

Run from the checkout with uv run python scripts/bench_daemon_load.py.
The window starts after startup and ends before shutdown. Driver CPU,
including fixture mutations, is excluded. The total includes the daemon's
user/system CPU and its reaped children. Route rows show the daemon's own sweep counters: exclusive handler
thread CPU and inclusive process CPU observed during the handler (which can
include concurrent work, so those rows do not add up to the total).

Finished PR reviews represent closed reviewers whose clean checkouts and
verdicts remain. Inbox skips the closed reviewers while Git and database
sweeps still see their worktrees. Synthetic subscription windows, stage
history and holds exercise the expensive branches of token-saving, goal and
permission reads.

The final fixture at 17a6420ed used 0.2391 cores on base c26a06f6d on a Mac,
compared with about 0.67 on the real install. Mean handler thread CPU in ms
(fixture / install): goal 104 / 221, readiness 72 / 176, transcript 63 / 199,
list_sessions 69 / 107, snapshot 147 / 326, inbox 169 / 232,
routing 249 / 568, token-saving 108 / 512, permission asks 603 / 3410.
Readiness started 2.5 subprocesses per request versus 2 on the real install.

The fixture gives the polled supervisor two live workers,
matching the two subprocesses per read in more than 20 real-install log
entries. On the base revision, each additional live worker in that session
adds another tmux pane liveness query. The fixture has 20 live agents total
and retains the finished workers in the polled session's history.
"""

from __future__ import annotations

import argparse
import asyncio
from contextlib import closing, suppress
from datetime import datetime, timedelta, timezone
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
from threading import Event, Thread
import time
from urllib.parse import urlencode

ROOT = Path(__file__).resolve().parents[1]
BASE = "c26a06f6d"
ROOT_ID = "00000001"
ORDINARY_WORKSPACES = 24
GOAL_WORKSPACES = 16
POLLED_WORKERS = 2
LIVE_SESSION_WORKSPACES = range(GOAL_WORKSPACES, GOAL_WORKSPACES + 3)
LEFTOVER_REVIEWS = 258
QUEUED_TASKS = 1
CANCELLED_TASKS = 190
STARTED_TASKS = 9
WORKERS = 16
EVENTS = 21600
CLIENT_LIMIT = 60
START_LIMIT = 20
QUIET_LIMIT = 45
QUIET_INTERVAL = 1
QUIET_CORES = .2
SLOW_REPLY = 2
DRAIN_LIMIT = 2
LATE_LIMIT = 1
ROUTES = (
    ("goal", f"/v1/goal?root={ROOT_ID}", 39, "read goal", 221),
    ("readiness", f"/v1/sessions/{ROOT_ID}/pr/readiness", 17, "read session_readiness", 176),
    ("transcript", f"/v1/agents/{ROOT_ID}/transcript", 15, "read agent_transcript", 199),
    ("list_sessions", "/v1/sessions", 13, "read list_sessions", 107),
    ("snapshot", "/v1/snapshot", 6, "read snapshot", 326),
    ("inbox", "/v1/inbox", 5.4, "read inbox_", 232),
    ("routing", "/v1/routing?learned=0", 2.3, "read get_routing", 568),
    ("token-saving", f"/v1/sessions/{ROOT_ID}/token-saving", 2.1, "action session_token_saving", 512),
    ("permission asks", "/v1/permissions/asks", .4, "read get_permission_asks", 3410),
)


def git(cwd, env, *args):
    run = subprocess.run(["git", *args], cwd=cwd, env=env, check=True,
                         stdout=subprocess.PIPE, text=True)
    return run.stdout.strip()


def environment(folder: Path) -> dict[str, str]:
    from bench_recovery import FAKE_CLAUDE

    # Start with an allowlist so agent IDs, provider credentials, proxy URLs,
    # and tmux/login state from the invoking shell never reach the daemon.
    user = folder / "user"
    user.mkdir()
    binaries = folder / "bin"
    binaries.mkdir()
    for name in ("git", "tmux"):
        path = shutil.which(name)
        if path is None:
            raise RuntimeError(f"{name} must be on PATH")
        (binaries / name).symlink_to(path)
    fake = binaries / "claude"
    fake.write_text(FAKE_CLAUDE)
    fake.chmod(0o755)
    return {
        "HOME": str(user), "XDG_CONFIG_HOME": str(user / ".config"),
        "XDG_CACHE_HOME": str(user / ".cache"), "XDG_DATA_HOME": str(user / ".local/share"),
        "PATH": os.pathsep.join((str(binaries), os.defpath)), "SHELL": "/usr/bin/false",
        "TMPDIR": str(folder), "BRINDLE_TMUX_SOCKET": "load",
        "BRINDLE_CLAUDE_BIN": str(fake), "CLAUDE_CONFIG_DIR": str(user / ".claude"),
        "BRINDLE_CLAUDE_MANAGED_SETTINGS": "", "BRINDLE_CODEX_BIN": str(binaries / "codex"),
        "CODEX_HOME": str(user / ".codex"), "BRINDLE_PRO_CREDENTIAL_STORE": "file",
        "BRINDLE_AIRGAP": "1", "BRINDLE_NO_ACTIVE_PING": "1",
        "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_TERMINAL_PROMPT": "0",
        "GIT_AUTHOR_NAME": "Benchmark", "GIT_AUTHOR_EMAIL": "bench@example.invalid",
        "GIT_COMMITTER_NAME": "Benchmark", "GIT_COMMITTER_EMAIL": "bench@example.invalid",
    }


def write_transcript(path, size):
    with path.open("w", encoding="utf-8") as stream:
        for i in range(size // 1024):
            # Tool results dominate the bytes; chat still has real user and
            # assistant turns, plus a different first exchange in each file.
            if i % 16 < 2:
                kind = ("user", "assistant")[i % 16]
                content = f"{path.stem} turn {i}: inspect the fixture and report the result."
            else:
                kind = "user"
                content = [{"type": "tool_result", "content": f"file {i} " + "fixture output " * 63}]
            stream.write(json.dumps({"type": kind, "message": {"content": content}}) + "\n")


def review_scratch(folder, i):
    return folder / "reviews" / f"brindle-pr-review-{i:032x}"


def worker_session(workspace):
    """The root and checkout that own the workers on an ordinary workspace."""
    if workspace < POLLED_WORKERS:
        return ROOT_ID, "ws-0"
    if workspace < GOAL_WORKSPACES:
        workspace = LIVE_SESSION_WORKSPACES[workspace % len(LIVE_SESSION_WORKSPACES)]
    return f"{workspace:08x}-root", f"ws-{workspace}"


def seed(folder: Path, repo: Path, review_heads: list[str], review_base: str):
    from brindle import profiles, quota
    from brindle.db import DB

    now = datetime.now(timezone.utc)
    stamp = now.timestamp()
    current, earlier = folder / "current.jsonl", folder / "earlier.jsonl"
    write_transcript(current, 21_000_000)
    write_transcript(earlier, 2_000_000)
    home = Path(os.environ["BRINDLE_HOME"])
    (home / "config.json").write_text(json.dumps({"login_shell_env": "off", "make_it_last": True}))
    if claude_config := os.environ.get("CLAUDE_CONFIG_DIR"):
        config_dir = Path(claude_config)
        config_dir.mkdir(exist_ok=True)
        (config_dir / ".claude.json").write_text(json.dumps({
            "oauthAccount": {"accountUuid": "benchmark-account", "organizationUuid": "benchmark-org"},
        }))
        quota.record("claude", [quota.Window(94, stamp + 2400, minutes=300),
                                quota.Window(81, stamp + 86400, minutes=10080, name="Sonnet")],
                     source="benchmark")
    quota.record("codex", [quota.Window(83, stamp + 3600, minutes=300)], source="benchmark")
    agents = home / "agents"
    agents.mkdir()
    for i in range(30):
        name = f"load-profile-{i}"
        # Unpinned Codex profiles each ask an app-server for its default model.
        # Pin the synthetic profiles so routing does not start one per row.
        (agents / f"{name}.md").write_text(profiles.profile_text(
            name, f"Benchmark profile {i}", "Inspect the changes and record your findings.",
            provider=("claude", "codex")[i % 2],
            model=("claude-sonnet-4-6", "gpt-5.4")[i % 2]))

    db = DB()
    with closing(db.conn):
        seed_records(db, folder, repo, review_heads, review_base, now, os.environ["BRINDLE_TMUX_SOCKET"])
        workspaces = db.conn.execute("SELECT COUNT(*) FROM workspaces").fetchone()[0]
        agents, live = db.conn.execute("SELECT COUNT(*), SUM(status IN ('idle','waiting')) FROM agents").fetchone()
    print(f"Fixture: {workspaces} workspaces, {agents} agents, {live} live agents, {QUEUED_TASKS} queued tasks "
          f"({len(review_heads)} finished PR review worktrees)", flush=True)


def seed_records(database, folder, repo, review_heads, review_base, now, tmux_server):
    from brindle import bus, permissions

    stamp = now.timestamp()
    current, earlier = folder / "current.jsonl", folder / "earlier.jsonl"
    with database.tx() as db:
        db.executemany(
            "INSERT INTO workspaces (id,repo_root,name,kind,branch,base_branch,path,tmux_session,created_at,session_root)"
            " VALUES (?,?,?,?,?,?,?,?,?,?)",
            ((f"ws-{i}", str(repo), f"Work {i}", "worktree", f"bench-{i}", "main",
              str(folder / "trees" / str(i)), "load", stamp - i * 3600,
              worker_session(i)[0]) for i in range(ORDINARY_WORKSPACES)))
        # PR reviews adopt their detached checkout as kind "main" with a
        # private workspace ID and a base commit, like pr_review._workspace.
        review_rows = []
        for i, head in enumerate(review_heads):
            name = f"pr-review-{i:032x}"
            path = review_scratch(folder, i) / "tree"
            review_rows.append((f"repo/{name}", name, str(path), stamp - (i + 1) * 3600, head))
        db.executemany(
            "INSERT INTO workspaces (id,repo_root,name,kind,branch,base_branch,path,tmux_session,created_at)"
            " VALUES (?,?,?,'main','HEAD',?,?,?,?)",
            ((ws_id, str(repo), name, review_base, path, name, created)
             for ws_id, name, path, created, _ in review_rows))
        rows = [(ROOT_ID, "ws-0", "load-profile-0", None, "interactive", "idle",
                 stamp - 86400, str(current), "current", 0)]
        for i in range(ORDINARY_WORKSPACES):
            root, _ = worker_session(i)
            if i >= GOAL_WORKSPACES:
                status = "idle" if i in LIVE_SESSION_WORKSPACES else "paused"
                rows.append((root, f"ws-{i}", "load-profile-0", None, "interactive",
                             status, stamp - i * 3600, None, None, 0))
            for j in range(WORKERS):
                status = "waiting" if j == WORKERS - 1 and i < GOAL_WORKSPACES else "done"
                parent = ROOT_ID if status == "done" and i < GOAL_WORKSPACES else root
                rows.append((f"{i:04x}{j:04x}-worker", f"ws-{i}", f"load-profile-{(i + j) % 30}", parent,
                             "assign", status, stamp - i * 3600 + j, None, None, 0))
        db.executemany(
            "INSERT INTO agents (id,workspace_id,profile,parent_id,mode,status,created_at,"
            "transcript_path,session_ref,headless,provider,tmux_window,tmux_server,task)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,'claude','',?,'Review the synthetic change')",
            ((*row, tmux_server) for row in rows))
        db.executemany(
            "INSERT INTO agents (id,workspace_id,profile,mode,status,created_at,result,"
            "provider,tmux_window,tmux_server,review_sha,dismissed_at)"
            " VALUES (?,?,'load-profile-0','review','done',?,'Approved','claude','',?,?,?)",
            ((name, ws_id, created, tmux_server, head, created + 60)
             for ws_id, name, _, created, head in review_rows))
        db.executemany(
            "INSERT INTO reviews (workspace_id,sha,reviewer_id,approved,summary,created_at,reviewer_created_at)"
            " VALUES (?,?,?,1,'Approved',?,?)",
            ((ws_id, head, name, created + 60, created) for ws_id, name, _, created, head in review_rows))
        db.execute("INSERT INTO agent_marks (agent_id,kind,value) VALUES (?,'restart-history',?)",
                   (ROOT_ID, json.dumps([{"provider": "claude", "session_ref": "earlier",
                                          "transcript_path": str(earlier)}])))
        for d in range(14):
            day = (now.date() - timedelta(days=d)).isoformat()
            stages = ["review", "report_to_review", "report_to_merge", "fix_round"]
            stages.extend(f"build:load-profile-{i}" for i in range(8))
            for stage in stages:
                bus.record_stage(db, day, str(repo), stage, [float(20 + i) for i in range(160)])
        pipeline = ("pipeline.reported", "review.started", "pipeline.review", "pipeline.merged")
        event_rows = []
        for i in range(EVENTS):
            cycle, step = divmod(i, 12)
            ws = cycle % GOAL_WORKSPACES
            agent = f"{ws:04x}0000-worker"
            kind = pipeline[step] if step < len(pipeline) else "agent.status"
            payload = json.dumps({"actor": agent, "approved": True} if step == 2 else {"status": "done"})
            event_rows.append((stamp - 86400 + i * 4, kind, str(repo), ROOT_ID,
                               agent, f"ws-{ws}", payload))
        db.executemany(
            "INSERT INTO events (ts,kind,repo_root,root_id,agent_id,workspace_id,payload) VALUES (?,?,?,?,?,?,?)",
            event_rows)
        for i in range(GOAL_WORKSPACES):
            agent = f"{i:04x}{WORKERS - 1:04x}-worker"
            tree = str(folder / "trees" / str(i))
            requests = (
                permissions.Request("claude", "bash", "Bash", command=f"make verify-{i}"),
                permissions.Request("claude", "write", "Edit", path=f"{tree}/README.md"),
            )
            for j, req in enumerate(requests):
                request = {**req.to_dict(), "cwd": tree, "worktree": tree, "repo_root": str(repo), "agent": agent}
                db.execute("INSERT INTO permission_requests "
                           "(agent_id,tool_use_id,request,reason,created_at,channel,hold_until)"
                           " VALUES (?,?,?,?,?,'hook',?)", (agent, f"ask-{i}-{j}", json.dumps(request),
                                                          "Approval required", stamp, stamp + 3600))
        callers = [(ROOT_ID, "ws-0")]
        callers.extend((f"{i:08x}-root", f"ws-{i}") for i in range(GOAL_WORKSPACES, ORDINARY_WORKSPACES))
        cancelled = [
            (f"cancelled-{i}", str(repo), *callers[i % len(callers)], None, "cancelled", stamp - 3600 - i, None, None)
            for i in range(CANCELLED_TASKS)
        ]
        started = [
            (f"started-{i}", str(repo), *worker_session(i), f"{i:04x}{WORKERS - 1:04x}-worker",
             "started", stamp - 600 - i, stamp - 590 - i, None)
            for i in range(STARTED_TASKS)
        ]
        # This task waits for the main session's live worker to finish and
        # merge, so the normal dispatcher does not drain it during the run.
        pending = [
            (f"pending-{i}", str(repo), ROOT_ID, "ws-0", None, "pending", stamp - 30 - i,
             None, json.dumps(["started-0"]))
            for i in range(QUEUED_TASKS)
        ]
        db.executemany(
            "INSERT INTO tasks (id,repo_root,caller_id,caller_ws_id,agent_id,profile,task_text,mode,isolate,"
            "state,created_at,started_at,depends_on) VALUES (?,?,?,?,?,'load-profile-0',"
            "'Verify component change','assign',1,?,?,?,?)",
            cancelled + started + pending)
    database.add_autopilot(ROOT_ID, enabled=False)
    database.update_autopilot(ROOT_ID, goal="Ship the synthetic changes", detail="Check each component",
                              state="running")
    database.set_milestones(ROOT_ID, [(f"Component {i}", "make verify", "Review and verify its changes")
                                     for i in range(16)])


def processor_cycles() -> int | None:
    """Cycles this process has used, from macOS's rusage_info_v4. None elsewhere."""
    if sys.platform != "darwin":
        return None
    import ctypes

    # A 16-byte UUID, then 64-bit counters: ri_cycles is the 31st.
    info = (ctypes.c_uint64 * 64)()
    if ctypes.CDLL(None).proc_pid_rusage(os.getpid(), 4, ctypes.byref(info)):
        raise RuntimeError("could not read the daemon's processor cycles")
    return info[2 + 30]


def daemon(source: Path, panes: dict):
    """Child-only setup of synthetic holds and a local authenticated CPU probe."""
    import resource
    import brindle

    expected = (source / "src" / "brindle").resolve()
    if Path(brindle.__file__).resolve().parent != expected:
        raise RuntimeError(f"daemon imported brindle from {brindle.__file__}; expected {expected}")

    from starlette.responses import JSONResponse
    from starlette.routing import Route
    from brindle import permissions, sweep_timing
    from brindle.daemon import app, holds
    from brindle.db import DB
    from brindle.entry import main

    asks = []
    with closing(DB().conn) as db:
        db.executemany("UPDATE agents SET tmux_window=? WHERE id=?", ((pane, agent) for agent, pane in panes.items()))
        db.commit()
        for agent, ask, request in db.execute("SELECT agent_id,tool_use_id,request FROM permission_requests"):
            digest = permissions.request_digest(request, None)
            if not holds.HOLDS.register(agent, ask, digest, f"nonce-{ask}", time.time() + 3600):
                raise RuntimeError("could not install synthetic hold")
            asks.append(ask)

    # Keep the leases alive just as the waiting permission hooks would.
    def renew_holds():
        interval = holds.LEASE_SECONDS / 3
        tick = Event()
        while not tick.wait(interval):
            for ask in asks:
                holds.HOLDS.take(ask, f"nonce-{ask}")

    Thread(target=renew_holds, name="bench-permission-hooks", daemon=True).start()

    async def measure(_request):
        cpu = []
        for who in (resource.RUSAGE_SELF, resource.RUSAGE_CHILDREN):
            usage = resource.getrusage(who)
            cpu.append(usage.ru_utime + usage.ru_stime)
        return JSONResponse({"cpu": cpu, "cycles": processor_cycles(), "routes": sweep_timing.snapshot()})

    app.ROUTES.append(Route("/v1/bench-cpu", measure))
    sys.argv = ["brindle", "daemon", "--tcp", "--no-socket"]
    main()


def http(info, path):
    began = time.monotonic()
    route = path.split("?")[0]
    with closing(HTTPConnection("127.0.0.1", info["port"], timeout=CLIENT_LIMIT)) as conn:
        conn.request("GET", path, headers={"Authorization": f"Bearer {info['token']}"})
        with conn.getresponse() as response:
            body = response.read()
            if response.status != 200:
                raise RuntimeError(f"{route} returned HTTP {response.status}")
            value = json.loads(body)
            if isinstance(value, dict) and "error" in value:
                raise RuntimeError(f"{route} returned an error")
            elapsed = time.monotonic() - began
            if elapsed >= SLOW_REPLY:
                print(f"Slow reply {route}: {elapsed:.2f}s", flush=True)
            return value


async def events(info, since, ready):
    """Drain an authenticated WebSocket for the whole measurement window."""
    from wsproto import ConnectionType, WSConnection
    from wsproto.events import AcceptConnection, CloseConnection, Ping, Request, TextMessage

    reader, writer = await asyncio.open_connection("127.0.0.1", info["port"])
    ws = WSConnection(ConnectionType.CLIENT)
    try:
        writer.write(ws.send(Request(host=f"127.0.0.1:{info['port']}", target=f"/v1/events?since={since}")))
        await writer.drain()
        while data := await reader.read(65536):
            ws.receive_data(data)
            for event in ws.events():
                if isinstance(event, AcceptConnection):
                    writer.write(ws.send(TextMessage(data=info["token"])))
                elif isinstance(event, TextMessage) and event.message_finished:
                    ready.set()
                elif isinstance(event, Ping):
                    writer.write(ws.send(event.response()))
                elif isinstance(event, CloseConnection):
                    raise RuntimeError(f"events connection closed ({event.code})")
            await writer.drain()
        raise RuntimeError("events connection ended")
    finally:
        writer.close()
        await writer.wait_closed()


def schedule(seconds):
    """Invert a rate curve with a 4-second 3x burst every 20 seconds."""
    blocks, tail = divmod(seconds, 20)
    mass = blocks * 20 + min(tail, 4) * 3 + max(0, tail - 4) * .5
    for lane, (name, path, rate, _, _) in enumerate(ROUTES):
        count = max(1, round(seconds * rate / 60))
        if name == "permission asks":
            count = min(2, count)
        for i in range(count):
            at = (i + (lane + 1) / (len(ROUTES) + 1)) * mass / count
            block, rest = divmod(at, 20)
            due = block * 20 + (rest / 3 if rest < 12 else 4 + (rest - 12) * 2)
            yield due, name, path


def mutate(repo, env, index):
    if index == 0:
        with (repo / "README.md").open("a", encoding="utf-8") as file:
            file.write("\nRecord a benchmark component update.\n")
        git(repo, env, "commit", "-qam", "Synthetic app-side commit")
    else:
        # Publish a normal status event through the same DB API as hooks.
        subprocess.run([sys.executable, __file__, "_status"], cwd=repo, env=env, check=True)


def wait_for_quiet(info):
    began = previous_at = time.monotonic()
    previous_cpu = sum(http(info, "/v1/bench-cpu")["cpu"])
    quiet = 0
    while quiet < 3 and time.monotonic() - began < QUIET_LIMIT:
        Event().wait(QUIET_INTERVAL)
        cpu = sum(http(info, "/v1/bench-cpu")["cpu"])
        now = time.monotonic()
        cores = (cpu - previous_cpu) / (now - previous_at)
        quiet = quiet + 1 if cores <= QUIET_CORES else 0
        previous_cpu, previous_at = cpu, now
    state = "settled" if quiet == 3 else "quiet limit reached"
    print(f"Daemon warm-up {state} after {time.monotonic() - began:.1f}s waiting for low CPU", flush=True)


async def replay(info, repo_root, session_tree, env, seconds):
    ready = asyncio.Event()
    feed = asyncio.create_task(events(info, EVENTS - 1, ready))
    gate = asyncio.create_task(ready.wait())
    query = urlencode({"repo": repo_root})
    expected = {f"ws-{i}" for i in range(LIVE_SESSION_WORKSPACES.stop)}

    async def request(name, path, cursor):
        scoped = f"{path}{'&' if '?' in path else '?'}{query}"
        target = f"{scoped}&after={cursor}" if name == "transcript" else scoped
        result = await asyncio.to_thread(http, info, target)
        if name == "transcript":
            return result["cursor"]
        if name == "snapshot":
            check_snapshot(result, expected)
        if name in ("goal", "permission asks") and not result:
            raise RuntimeError(f"{name} fixture returned no data")
        return cursor

    latest = 0

    async def request_route(name, path, slots):
        nonlocal latest
        cursor = cursors[name]
        for at in slots:
            await pause_until(at)
            latest = max(latest, time.monotonic() - started - at)
            cursor = await request(name, path, cursor)

    async def pause_until(at):
        delay = started + at - time.monotonic()
        if delay > 0:
            with suppress(TimeoutError):
                await asyncio.wait_for(asyncio.Event().wait(), delay)

    async def change(at, index):
        await pause_until(at)
        await asyncio.to_thread(mutate, session_tree, env, index)

    try:
        done, _ = await asyncio.wait((gate, feed), timeout=START_LIMIT, return_when=asyncio.FIRST_COMPLETED)
        if feed in done:
            feed.result()
        if gate not in done:
            raise RuntimeError("events client received no initial message")
        warming = time.monotonic()
        cursors = {}
        for name, path, _, _, _ in ROUTES:
            cursors[name] = await request(name, path, "0")
        print(f"Warm-up route pass took {time.monotonic() - warming:.1f}s", flush=True)
        await asyncio.to_thread(wait_for_quiet, info)
        settled = await asyncio.to_thread(http, info, "/v1/bench-cpu")
        await request("snapshot", "/v1/snapshot", "0")
        before = await asyncio.to_thread(http, info, "/v1/bench-cpu")
        old_snapshot = settled["routes"].get("read snapshot", {})
        warm_snapshot = before["routes"].get("read snapshot", {})
        if warm_snapshot.get("runs", 0) > old_snapshot.get("runs", 0):
            warm_cpu = warm_snapshot["cpu_ms"] - old_snapshot.get("cpu_ms", 0)
            print(f"Warm snapshot {warm_cpu:.1f} thread ms (install 326 ms)", flush=True)
        routes = {}
        for at, name, path in schedule(seconds):
            routes.setdefault((name, path), []).append(at)
        started = time.monotonic()
        async with asyncio.TaskGroup() as group:
            for (name, path), slots in routes.items():
                group.create_task(request_route(name, path, slots))
            group.create_task(change(seconds / 3, 0))
            group.create_task(change(seconds * 2 / 3, 1))
            await pause_until(seconds)
        if feed.done():
            feed.result()
        after = await asyncio.to_thread(http, info, "/v1/bench-cpu")
        return before, after, check_window(time.monotonic() - started, seconds, latest)
    finally:
        gate.cancel()
        feed.cancel()
        await asyncio.gather(gate, feed, return_exceptions=True)


def check_window(elapsed, seconds, latest):
    """A late finish spreads the same work over more time, which would flatter a slow version.
    A request held up by a slow reply changes the bursts that version is measured on."""
    print(f"Latest request started {latest:.2f}s behind schedule", flush=True)
    if latest > LATE_LIMIT:
        raise RuntimeError(f"a request started {latest:.1f}s late, so this run saw a different load")
    if elapsed > seconds + DRAIN_LIMIT:
        raise RuntimeError(f"replay took {elapsed:.1f}s for a {seconds}s workload, so its rate can't be compared")
    return elapsed


def check_snapshot(rows, expected):
    missing = expected.difference(row["id"] for row in rows)
    if missing:
        raise RuntimeError(f"snapshot returned {len(rows)} workspaces, missing {len(missing)} live workspaces")


def tmux(env, *args, check=True):
    result = subprocess.run(["tmux", "-f", os.devnull, "-L", env["BRINDLE_TMUX_SOCKET"], *args],
                            env=env, capture_output=True, text=True)
    if check and result.returncode:
        raise RuntimeError(f"private tmux {args[0]} failed: {result.stderr.strip()}")
    return result.stdout.strip()


def start_panes(folder, env):
    panes = {}
    live = [(ROOT_ID, 0), *((f"{i:04x}{WORKERS - 1:04x}-worker", i) for i in range(GOAL_WORKSPACES)),
            *((f"{i:08x}-root", i) for i in LIVE_SESSION_WORKSPACES)]
    for agent, workspace in live:
        target = ("new-session", "-s", "load") if not panes else ("new-window", "-t", "=load:")
        pane = tmux(env, *target, "-d", "-P", "-F", "#{pane_id}", "-c", str(folder / "trees" / str(workspace)),
                    "--", env["BRINDLE_CLAUDE_BIN"], "benchmark")
        if not pane.startswith("%"):
            raise RuntimeError(f"tmux did not return a pane ID for {agent}")
        panes[agent] = pane
    return panes


def run(source, folder, repo_root, fixture, env, number, seconds, initial_head):
    home = folder / f"run-{number}"
    shutil.copytree(fixture, home)
    # Model an install that has already run both sweeps. The hourly sweep's
    # normal cadence would otherwise remove finished PR reviews on fresh homes.
    (home / ".disk-swept").touch()
    (home / ".retained").touch()
    env = dict(env, BRINDLE_HOME=str(home), PYTHONPATH=str(source / "src"))
    session_tree = folder / "trees" / "0"
    git(session_tree, env, "reset", "--hard", initial_head)
    review_trees = list((folder / "reviews").glob("*/tree"))
    # tmux places the Unix socket under this directory, and the worktree path
    # can be longer than sockaddr_un permits. Keep this private and short.
    with tempfile.TemporaryDirectory(prefix="bd-", dir="/tmp") as sockets:
        env["TMUX_TMPDIR"] = sockets
        try:
            panes = start_panes(folder, env)
            result = run_daemon(source, home, repo_root, session_tree, env, seconds, panes)
        finally:
            tmux(env, "kill-server", check=False)
    if any(not tree.is_dir() for tree in review_trees):
        raise RuntimeError("daemon removed finished PR review worktrees during the run")
    return result


def run_daemon(source, home, repo_root, session_tree, env, seconds, panes):
    log = home / "daemon.log"
    with log.open("wb") as stream:
        proc = subprocess.Popen([sys.executable, __file__, "_daemon", str(source), json.dumps(panes)],
                                env=env, cwd=session_tree,
                                stdin=subprocess.DEVNULL, stdout=stream, stderr=subprocess.STDOUT,
                                start_new_session=True)
    try:
        deadline = time.monotonic() + START_LIMIT
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                raise RuntimeError(f"daemon exited during startup ({proc.returncode})")
            with suppress(FileNotFoundError, json.JSONDecodeError):
                info = json.loads((home / "daemon.json").read_text())
                if info.get("pid") == proc.pid and info.get("listening"):
                    break
            Event().wait(.05)
        else:
            raise RuntimeError("daemon failed to publish a listening connection")
        samples = asyncio.run(replay(info, repo_root, session_tree, env, seconds))
        if proc.poll() is not None:
            raise RuntimeError(f"daemon exited during replay ({proc.returncode})")
        return samples
    except BaseException:
        print(log.read_text(errors="replace")[-5000:], file=sys.stderr)
        raise
    finally:
        if proc.poll() is None:
            with suppress(ProcessLookupError):
                proc.terminate()
            try:
                proc.wait(START_LIMIT)
            except subprocess.TimeoutExpired:
                # Only before the daemon is reaped: afterwards its group ID can be another's.
                with suppress(ProcessLookupError):
                    os.killpg(proc.pid, signal.SIGKILL)
                proc.wait()


def report(label, before, after, elapsed):
    total = sum(after["cpu"]) - sum(before["cpu"])
    own = after["cpu"][0] - before["cpu"][0]
    cores = total / elapsed
    print(f"{label}: {elapsed:.2f}s, {total:.3f} CPU-s ({own:.3f} daemon + {total - own:.3f} children), "
          f"{cores:.4f} cores", flush=True)
    work = total
    if after["cycles"] is not None:
        cycles = after["cycles"] - before["cycles"]
        # macOS reports no cycles for reaped children: count their CPU time at the daemon's clock.
        work = cycles * total / own
        print(f"  {cycles / 1e9:.2f}G daemon cycles at {cycles / own / 1e9:.2f} GHz, "
              f"{work / 1e9:.2f}G with children", flush=True)
    for name, _, _, key, real in ROUTES:
        start, end = (sample["routes"].get(key, {}) for sample in (before, after))
        n = end.get("runs", 0) - start.get("runs", 0)
        if n <= 0:
            raise RuntimeError(f"no daemon timing samples for {name} ({key})")
        thread, process = ((end[field] - start.get(field, 0)) / n for field in ("cpu_ms", "process_cpu_ms"))
        children = (end["subprocesses"] - start.get("subprocesses", 0)) / n
        print(f"  {name:16} {n:3}  {thread:8.1f} thread ms  {process:8.1f} process ms"
              f"  {children:5.1f} subprocesses/request, install {real} ms", flush=True)
    return cores, work


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", help="compare against this revision in a temporary detached checkout")
    parser.add_argument("--check", action="store_true", help=f"compare with {BASE}, alternating two runs per revision")
    parser.add_argument("--seconds", type=int, help="scheduled seconds per run (default: 60, or 35 with --check)")
    parser.add_argument("--leftover-reviews", type=int, default=LEFTOVER_REVIEWS,
                        help="finished detached PR review worktrees to seed (default: %(default)s)")
    args = parser.parse_args()
    if args.check and args.base:
        parser.error("--check specifies its own base")
    if args.seconds is not None and (args.check or not 5 <= args.seconds <= 120):
        parser.error("--seconds accepts 5–120 and is only for exploratory runs")
    if args.leftover_reviews < 0:
        parser.error("--leftover-reviews must be nonnegative")
    seconds = args.seconds or (35 if args.check else 60)
    ref = BASE if args.check else args.base

    def stop(signum, _frame):
        raise SystemExit(128 + signum)

    for signum in (signal.SIGHUP, signal.SIGTERM):
        signal.signal(signum, stop)

    with tempfile.TemporaryDirectory(prefix="brindle-daemon-load-") as temp:
        folder = Path(temp).resolve()
        env = environment(folder)
        current = git(ROOT, env, "rev-parse", "--short", "HEAD")
        versions = [(f"current ({current}, working tree)", ROOT)]
        if ref:
            sha = git(ROOT, env, "rev-parse", "--verify", f"{ref}^{{commit}}")
            source = folder / "base"
            git(folder, env, "clone", "-q", "--shared", "--no-checkout", str(ROOT), str(source))
            git(source, env, "checkout", "-q", "--detach", sha)
            versions.insert(0, (f"base ({sha[:10]})", source))
        repo = folder / "repo"
        git(folder, env, "init", "-q", "-b", "main", str(repo))
        (repo / "README.md").write_text("# Synthetic benchmark repository\n")
        git(repo, env, "add", "README.md")
        git(repo, env, "commit", "-qm", "Initial fixture")
        review_base = git(repo, env, "rev-parse", "HEAD")
        git(repo, env, "update-ref", "refs/remotes/origin/main", review_base)
        (folder / "trees").mkdir()
        heads = []
        for i in range(ORDINARY_WORKSPACES):
            tree = folder / "trees" / str(i)
            git(repo, env, "worktree", "add", "-q", "-b", f"bench-{i}", str(tree))
            git(tree, env, "commit", "--allow-empty", "-qm", f"Work on component {i}")
            heads.append(git(tree, env, "rev-parse", "HEAD"))
        (folder / "reviews").mkdir()
        review_heads = []
        for i in range(args.leftover_reviews):
            scratch = review_scratch(folder, i)
            scratch.mkdir()
            (scratch / "no-hooks").mkdir()
            (scratch / "probes").mkdir()
            head = heads[i % len(heads)]
            git(repo, env, "worktree", "add", "-q", "--detach", str(scratch / "tree"),
                head)
            review_heads.append(head)
        fixture = folder / "fixture"
        fixture.mkdir()
        # Start both versions with the oldest schema. New indexes and schema
        # migrations are installed only when the newer daemon opens its copy.
        seed_env = dict(env, BRINDLE_HOME=str(fixture), PYTHONPATH=str(versions[0][1] / "src"))
        subprocess.run([sys.executable, __file__, "_seed", str(folder), str(repo),
                        json.dumps(review_heads), review_base],
                       cwd=repo, env=seed_env, check=True)
        core_sums = {label: 0.0 for label, _ in versions}
        work_sums = dict(core_sums)
        runs = versions + versions if args.check else versions
        for i, (label, source) in enumerate(runs):
            print(f"Starting {label} run {i + 1} of {len(runs)}", flush=True)
            cores, work = report(label, *run(source, folder, repo, fixture, env, i, seconds, heads[0]))
            core_sums[label] += cores
            work_sums[label] += work
        if ref:
            base, current = core_sums.values()
            print(f"Current/base daemon CPU ratio (mean cores) {current / base:.3f}", flush=True)
            # macOS can run a lighter daemon at a lower clock, so the same code's CPU
            # time moved by a third between runs while its cycles moved by 2%. Every run
            # replays the same requests, so compare totals: a rate would flatter a late finish.
            base, current = work_sums.values()
            ratio = current / base
            unit = "cycles" if sys.platform == "darwin" else "CPU time"
            print(f"Current/base daemon work ratio ({unit}) {ratio:.3f}", flush=True)
            if args.check and ratio > .5:
                return 1
    return 0


if __name__ == "__main__":
    if sys.argv[1:2] == ["_seed"]:
        seed(Path(sys.argv[2]), Path(sys.argv[3]), json.loads(sys.argv[4]), sys.argv[5])
    elif sys.argv[1:2] == ["_daemon"]:
        daemon(Path(sys.argv[2]), json.loads(sys.argv[3]))
    elif sys.argv[1:2] == ["_status"]:
        from brindle.db import DB

        db = DB()
        try:
            db.set_status(f"0000{WORKERS - 1:04x}-worker", "idle")
        finally:
            db.conn.close()
    else:
        sys.exit(main())
