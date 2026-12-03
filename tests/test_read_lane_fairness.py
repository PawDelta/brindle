"""The local read lane is fair: a burst of snapshot renders never holds up the
quick reads the app makes beside them, and no read waits for a slot past its
request's deadline."""

import functools
import json
import threading
from types import SimpleNamespace

import anyio
import anyio.to_thread
import pytest
from starlette.responses import JSONResponse

from brindle import spawn
from brindle.daemon import routes_read
from brindle.daemon.app import build_app


@pytest.fixture
def held_renders(db, monkeypatch):
    """The daemon's app with every snapshot rendering blocked until released."""
    release = threading.Event()

    def rows(*args, **kwargs):
        release.wait()
        return []

    monkeypatch.setattr(routes_read, "_snapshot_rows", rows)
    daemon = build_app("x" * 43)
    yield daemon.app, daemon.state.local_read_lane, release     # past the token guard
    release.set()


async def _get(app, path, statuses, gone=None):
    """GET ``path``; with ``gone``, the client disconnects once it is set."""
    scope = {"type": "http", "method": "GET", "path": path, "query_string": b"", "headers": [],
             "http_version": "1.1", "scheme": "http", "server": ("t", 80), "root_path": ""}
    asked = False

    async def receive():
        nonlocal asked
        if asked and gone is not None:
            await gone.wait()
            return {"type": "http.disconnect"}
        asked = True
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        if message["type"] == "http.response.start":
            statuses.append(message["status"])

    await app(scope, receive, send)


def test_the_open_session_is_read_while_renders_hold_every_lane_slot(held_renders):
    app, lane, release = held_renders
    renders, viewed = [], []

    async def view(done):
        await _get(app, "/v1/sessions/nope/view", viewed)
        done.set()

    async def main():
        done = anyio.Event()
        async with anyio.create_task_group() as tg:
            try:
                for _ in range(lane.workers.total_tokens + 2):
                    tg.start_soon(_get, app, "/v1/snapshot", renders)
                tg.start_soon(view, done)
                await anyio.wait_all_tasks_blocked()
                assert lane.workers.statistics().tasks_waiting == 0     # the view isn't queued behind them
                await done.wait()
                assert (viewed, renders) == ([404], [])     # answered while every render is still held
            finally:
                release.set()

    anyio.run(main)


def _asked(name, repo=None):
    """A request named ``name`` for ``repo``'s session list (its own repo by default)."""
    return SimpleNamespace(name=name, url=SimpleNamespace(path="/v1/sessions", query=f"repo={repo or name}"))


def test_a_freed_slot_goes_to_the_open_sessions_read_before_queued_session_lists():
    """A burst of windows asks for every repo's session list at once: the
    session on screen, asked for after them, takes the next slot that frees."""
    lane = routes_read.LocalReadLane(capacity=3)
    gates = {name: threading.Event() for name in ("list1", "list2", "list3", "list4", "view")}
    started, changed = [], threading.Condition()

    def handler(request):
        name = request.name
        with changed:
            started.append(name)
            changed.notify_all()
        gates[name].wait()

    def until_started(n):
        with changed:
            changed.wait_for(lambda: len(started) >= n)

    async def main():
        async with anyio.create_task_group() as tg:
            try:
                for name in ("list1", "list2", "list3", "list4"):
                    tg.start_soon(functools.partial(lane.run, handler, _asked(name), kind=lane.LIST))
                await anyio.wait_all_tasks_blocked()
                tg.start_soon(functools.partial(lane.run, handler, _asked("view"), kind=lane.ONE))
                await anyio.wait_all_tasks_blocked()
                gates["list1"].set()
                await anyio.to_thread.run_sync(until_started, 4)
                assert started[3] == "view"
            finally:
                for gate in gates.values():
                    gate.set()

    anyio.run(main)


def test_windows_waiting_for_the_same_session_list_share_one_read():
    """Windows asking for the same repo's list while it waits share its read;
    one asked after that read began reads again, so it sees newer rows."""
    lane = routes_read.LocalReadLane(capacity=1)
    gates = {name: threading.Event() for name in ("hold", "a1", "a2", "b1", "a3")}
    started, answers, changed = [], {}, threading.Condition()

    def handler(request):
        with changed:
            started.append(request.name)
            changed.notify_all()
        gates[request.name].wait()
        return JSONResponse({"read": request.name})

    def until_started(n):
        with changed:
            changed.wait_for(lambda: len(started) >= n)

    async def ask(name, repo, kind):
        response = await lane.run(handler, _asked(name, repo), kind=kind)
        answers[name] = json.loads(response.body)["read"]

    async def main():
        async with anyio.create_task_group() as tg:
            try:
                tg.start_soon(ask, "hold", "-", lane.ONE)
                await anyio.wait_all_tasks_blocked()
                for name, repo in (("a1", "A"), ("a2", "A"), ("b1", "B")):
                    tg.start_soon(ask, name, repo, lane.LIST)
                await anyio.wait_all_tasks_blocked()
                gates["hold"].set()
                await anyio.to_thread.run_sync(until_started, 2)     # a1 is being read
                tg.start_soon(ask, "a3", "A", lane.LIST)
                await anyio.wait_all_tasks_blocked()
            finally:
                for gate in gates.values():
                    gate.set()

    anyio.run(main)
    assert (started, answers["a2"], answers["a3"]) == (["hold", "a1", "b1", "a3"], "a1", "a3")


def test_a_queued_read_whose_deadline_passes_is_answered_busy_and_leaves_the_queue(held_renders):
    app, lane, release = held_renders
    held, late = [], []

    async def due_soon(done):
        with spawn.deadline(0.3):       # live when it joins the queue
            await _get(app, "/v1/snapshot", late)
        done.set()

    async def main():
        done = anyio.Event()
        async with anyio.create_task_group() as tg:
            try:
                for _ in range(lane.renders.total_tokens):
                    tg.start_soon(_get, app, "/v1/snapshot", held)
                await anyio.wait_all_tasks_blocked()
                tg.start_soon(due_soon, done)
                await done.wait()       # not left waiting for a slot past its deadline
                assert (late, held, lane.renders.statistics().tasks_waiting) == ([503], [], 0)
            finally:
                release.set()

    anyio.run(main)


def test_a_queued_read_whose_client_goes_away_is_answered_at_once(held_renders):
    app, lane, release = held_renders
    held, left = [], []

    async def main():
        gone = anyio.Event()
        async with anyio.create_task_group() as tg:
            try:
                for _ in range(lane.renders.total_tokens):
                    tg.start_soon(_get, app, "/v1/snapshot", held)
                await anyio.wait_all_tasks_blocked()
                tg.start_soon(_get, app, "/v1/snapshot", left, gone)
                await anyio.wait_all_tasks_blocked()
                assert lane.renders.statistics().tasks_waiting == 1
                gone.set()
                await anyio.wait_all_tasks_blocked()
                assert (left, held, lane.renders.statistics().tasks_waiting) == ([503], [], 0)
            finally:
                release.set()

    anyio.run(main)
