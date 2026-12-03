"""The local read lane is fair: a burst of snapshot renders never holds up the
quick reads the app makes beside them, and no read waits for a slot past its
request's deadline."""

import threading

import anyio
import pytest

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


async def _get(app, path, statuses):
    scope = {"type": "http", "method": "GET", "path": path, "query_string": b"", "headers": [],
             "http_version": "1.1", "scheme": "http", "server": ("t", 80), "root_path": ""}

    async def receive():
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


def test_a_lane_read_past_its_deadline_is_answered_busy_at_once(held_renders):
    app, lane, release = held_renders
    held, late = [], []

    async def past_deadline():
        with spawn.deadline(0):
            await _get(app, "/v1/snapshot", late)

    async def main():
        async with anyio.create_task_group() as tg:
            try:
                for _ in range(lane.workers.total_tokens):
                    tg.start_soon(_get, app, "/v1/snapshot", held)
                await anyio.wait_all_tasks_blocked()
                tg.start_soon(past_deadline)
                await anyio.wait_all_tasks_blocked()
                assert (late, held) == ([503], [])  # not left waiting for a slot
            finally:
                release.set()

    anyio.run(main)
