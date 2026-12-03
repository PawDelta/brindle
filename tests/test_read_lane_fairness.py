"""The local read lane is fair: a burst of snapshot renders never holds up the
quick reads the app makes beside them, and no read waits for a slot past its
request's deadline."""

import asyncio
import functools
import json
import threading
from types import SimpleNamespace

import anyio
import anyio.lowlevel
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


@pytest.mark.parametrize("asked, freed, then", [
    # A render and a burst of windows' session lists never take the last slot, so the session on
    # screen, asked for after them, is read at once.
    ([("render", "RENDER"), ("list1", "LIST"), ("list2", "LIST"), ("view", "ONE")], None, "view"),
    # With one-row reads and a list in the other slots, a freed slot goes to the session on screen,
    # not to the render that waited longer.
    ([("view1", "ONE"), ("goal", "ONE"), ("list1", "LIST"), ("render", "RENDER"), ("view2", "ONE")], "view1", "view2"),
])
def test_the_open_sessions_read_never_waits_behind_renders_or_session_lists(asked, freed, then):
    lane = routes_read.LocalReadLane(capacity=3)
    gates = {name: threading.Event() for name, _ in asked}
    started, changed = [], threading.Condition()

    def handler(request):
        with changed:
            started.append(request.name)
            changed.notify_all()
        gates[request.name].wait()
        return JSONResponse({})

    def until_started(n):
        with changed:
            changed.wait_for(lambda: len(started) >= n)

    async def main():
        async with anyio.create_task_group() as tg:
            try:
                for name, kind in asked:
                    tg.start_soon(functools.partial(lane.run, handler, _asked(name), kind=getattr(lane, kind)))
                    await anyio.wait_all_tasks_blocked()
                if freed is not None:
                    gates[freed].set()
                await anyio.to_thread.run_sync(until_started, lane.workers.total_tokens + (freed is not None))
                assert started[-1] == then
            finally:
                for gate in gates.values():
                    gate.set()

    anyio.run(main)


def test_a_refreshs_session_lists_are_read_on_one_slot_each_with_its_own_answer():
    """A refresh asks for every repo's list at once: those asked while one is
    being read are read after it on its slot, not each queued for a slot."""
    lane = routes_read.LocalReadLane(capacity=3)
    gates = {name: threading.Event() for name in ("a", "b", "c", "d")}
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

    async def ask(name, kind):
        answers[name] = json.loads((await lane.run(handler, _asked(name), kind=kind)).body)["read"]

    async def main():
        async with anyio.create_task_group() as tg:
            try:
                tg.start_soon(ask, "a", lane.LIST)
                await anyio.to_thread.run_sync(until_started, 1)
                for name in ("b", "c", "d"):
                    tg.start_soon(ask, name, lane.LIST)
                await anyio.wait_all_tasks_blocked()
                assert (started, lane.workers.statistics().borrowed_tokens) == (["a"], 1)
            finally:
                for gate in gates.values():
                    gate.set()

    anyio.run(main)
    assert (started, answers) == (["a", "b", "c", "d"], {name: name for name in "abcd"})


def test_lists_waiting_on_a_read_whose_client_goes_away_are_still_read():
    """The list read others joined gives up (its client went away) before its
    slot: they are read anyway, not left waiting for an answer that never comes."""
    lane = routes_read.LocalReadLane(capacity=1)
    gate = threading.Event()
    answers, stops = {}, []

    def handler(request):
        if request.name == "hold":
            gate.wait()
        return JSONResponse({"read": request.name})

    async def ask(name, kind, done):
        with spawn.deadline(30):
            stops.append(spawn.current())
            response = await lane.run(handler, _asked(name), kind=kind)
        answers[name] = json.loads(response.body).get("read", response.status_code)
        done.set()

    async def main():
        done = {name: anyio.Event() for name in ("hold", "x", "y")}
        async with anyio.create_task_group() as tg:
            try:
                for name, kind in (("hold", lane.ONE), ("x", lane.LIST), ("y", lane.LIST)):
                    tg.start_soon(ask, name, kind, done[name])
                    await anyio.wait_all_tasks_blocked()
                stops[1].stop()     # x's client goes; y waited on x's read
                await done["x"].wait()
                await anyio.wait_all_tasks_blocked()
                assert (answers, lane.workers.statistics().tasks_waiting) == ({"x": 503}, 1)     # y waits for the slot itself
                gate.set()
                await done["y"].wait()
                assert answers == {"x": 503, "hold": "hold", "y": "y"}
            finally:
                gate.set()
                tg.cancel_scope.cancel()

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


class _JumpClock(asyncio.SelectorEventLoop):
    """An event loop whose clock the test can move forward at once."""
    ahead = 0.0

    def time(self):
        return super().time() + self.ahead


def test_a_queued_read_whose_deadline_passes_is_answered_busy_and_the_app_told_once_reads_free(held_renders):
    app, lane, release = held_renders
    held, late = [], []

    async def due():
        with spawn.deadline(30):
            await _get(app, "/v1/snapshot", late)

    async def main():
        loop = asyncio.get_running_loop()
        async with anyio.create_task_group() as tg:
            try:
                for _ in range(lane.renders.total_tokens):
                    tg.start_soon(_get, app, "/v1/snapshot", held)
                await anyio.wait_all_tasks_blocked()
                tg.start_soon(due)
                await anyio.wait_all_tasks_blocked()
                assert (late, lane.renders.statistics().tasks_waiting) == ([], 1)     # queued, live
                loop.ahead += 60    # past its deadline
                await anyio.lowlevel.checkpoint()   # the loop's next pass runs the timers now due
                await anyio.wait_all_tasks_blocked()
                assert (late, held, lane.renders.statistics().tasks_waiting) == ([503], [], 0)
                assert lane.freed_since((0, 0, 0)) is None      # the renders still hold the lane
            finally:
                release.set()
        mark = lane.turned_away()
        assert (lane.freed_since((0, 0, 0)), lane.freed_since(mark)) == (mark, None)

    anyio.run(main, backend_options={"loop_factory": _JumpClock})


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


def test_the_events_feed_says_reads_are_free_once_a_turned_away_kind_has_room_while_renders_stay_full(db, monkeypatch):
    """A one-row read answered busy is read again as soon as a slot frees for
    it, not once every render ends: the events feed sends ``reads_free``."""
    daemon = build_app("x" * 43)
    lane = daemon.state.local_read_lane
    gates = {name: threading.Event() for name in ("render", "list", "view")}
    ticks, sent = [], []
    tick = threading.Condition()
    told = anyio.Event()

    def handler(request):
        gates[request.name].wait()

    checked = lane.freed_since

    def freed_since(seen):
        freed = checked(seen)
        with tick:
            ticks.append(freed)
            tick.notify_all()
        return freed

    monkeypatch.setattr(lane, "freed_since", freed_since)

    def ticked(n):
        with tick:
            tick.wait_for(lambda: len(ticks) >= n)

    async def feed(closed):
        scope = {"type": "websocket", "path": "/v1/events", "query_string": b"", "headers": [],
                 "scheme": "ws", "server": ("t", 80), "root_path": "", "subprotocols": []}
        connected = False

        async def receive():
            nonlocal connected
            if not connected:
                connected = True
                return {"type": "websocket.connect"}
            await closed.wait()
            return {"type": "websocket.disconnect", "code": 1000}

        async def send(message):
            if message["type"] == "websocket.send":
                sent.append(json.loads(message["text"]))
                if sent[-1].get("reason") == "reads_free":
                    told.set()

        await daemon.app(scope, receive, send)

    async def late(answered):
        with spawn.deadline(30):
            answered.append(spawn.current())
            answered.append(await lane.run(handler, _asked("late"), kind=lane.ONE))

    async def main():
        closed = anyio.Event()
        answered = []
        async with anyio.create_task_group() as tg:
            try:
                for name, kind in (("render", "RENDER"),) * lane.renders.total_tokens + (("list", "LIST"), ("view", "ONE")):
                    tg.start_soon(functools.partial(lane.run, handler, _asked(name), kind=getattr(lane, kind)))
                await anyio.wait_all_tasks_blocked()
                tg.start_soon(feed, closed)
                tg.start_soon(late, answered)
                await anyio.wait_all_tasks_blocked()
                assert lane.workers.statistics().tasks_waiting == 1     # every slot is held
                answered[0].stop()
                await anyio.wait_all_tasks_blocked()
                assert (answered[1].status_code, json.loads(answered[1].body)["error"]["lane"]) == (503, "one")
                seen = len(ticks)
                await anyio.to_thread.run_sync(ticked, seen + 1)
                assert not told.is_set()        # no room for it yet
                gates["view"].set()             # a slot frees; every render still holds its own
                await anyio.to_thread.run_sync(ticked, len(ticks) + 2)
                assert told.is_set()
                assert [m for m in sent if m.get("reason") == "reads_free"] == [
                    {"type": "resnapshot", "reason": "reads_free", "lanes": ["one"]}]   # once, and not the renders'
                assert lane.renders.statistics().borrowed_tokens == lane.renders.total_tokens
            finally:
                for gate in gates.values():
                    gate.set()
                closed.set()

    anyio.run(main)
