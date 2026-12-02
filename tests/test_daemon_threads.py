"""What keeps the daemon's threads off one another's GIL: no collector
walking the start-up heap during reads, a bound on the app's local renders
running at once, and a snapshot render that doesn't re-read every Codex
rollout."""

import gc
import json
import threading
import time

import anyio
import anyio.to_thread
import pytest
from starlette.applications import Starlette
from starlette.responses import PlainTextResponse
from starlette.routing import Route

from brindle import usage
from brindle.daemon import lifecycle, routes_read


@pytest.fixture
def gc_state():
    threshold = gc.get_threshold()
    yield
    gc.unfreeze()
    gc.set_threshold(*threshold)


def test_tuned_collector_leaves_start_up_objects_and_allocation_churn_alone(gc_state):
    start_up = [[i] for i in range(1000)]
    lifecycle.tune_gc()
    assert gc.get_freeze_count() >= len(start_up)     # out of every later collection
    before = gc.get_stats()[0]["collections"]
    churn = [[i] for i in range(5000)]  # a render's worth of short-lived rows
    assert gc.get_stats()[0]["collections"] == before
    del churn


def test_local_reads_past_the_lane_queue_and_leave_other_reads_alone():
    """The app's render reads, through Starlette's real dispatch: past the
    lane's bound they wait their turn instead of all running and convoying on
    the GIL, and a read left on Starlette's pool (one waiting on a server)
    never waits for the lane."""
    release = threading.Event()
    lane = routes_read.LocalReadLane()
    renders = lane.workers.total_tokens + 2

    def render(request):
        release.wait()
        return PlainTextResponse("ok")

    def server_read(request):
        release.wait()
        return PlainTextResponse("ok")

    app = Starlette(routes=[Route("/v1/render", routes_read._local_read(render)), Route("/v1/server", server_read)])
    app.state.local_read_lane = lane

    async def get(path):
        scope = {"type": "http", "method": "GET", "path": path, "query_string": b"", "headers": [],
                 "http_version": "1.1", "scheme": "http", "server": ("t", 80), "root_path": ""}

        async def receive():
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(_message):
            pass

        await app(scope, receive, send)

    async def main():
        default = anyio.to_thread.current_default_thread_limiter()
        async with anyio.create_task_group() as tg:
            for _ in range(renders):
                tg.start_soon(get, "/v1/render")
            tg.start_soon(get, "/v1/server")
            await anyio.wait_all_tasks_blocked()
            seen = (lane.workers.borrowed_tokens, lane.workers.statistics().tasks_waiting,
                    default.borrowed_tokens)
            release.set()
        assert seen == (lane.workers.total_tokens, 2, 1)

    anyio.run(main)


def _rollout(sessions, cwd, started, name):
    day = sessions / time.strftime("%Y/%m/%d", time.localtime(started))
    day.mkdir(parents=True, exist_ok=True)
    path = day / f"rollout-{name}.jsonl"
    stamp = time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime(started))
    path.write_text(json.dumps({"type": "session_meta", "payload": {"cwd": str(cwd), "timestamp": stamp}}) + "\n")
    return path


@pytest.mark.parametrize("found", [True, False])
def test_finding_a_codex_rollout_again_reads_no_rollout(tmp_path, monkeypatch, found):
    """Each render looks up every Codex agent's rollout: found or still
    missing, the second look opens no rollout file."""
    now = time.time()
    sessions, cwd = tmp_path / "codex" / "sessions", tmp_path / "wt"
    cwd.mkdir()
    for n in range(20):     # other sessions' rollouts in the same days
        _rollout(sessions, tmp_path / f"other{n}", now - 3600, f"other-{n}")
    mine = _rollout(sessions, cwd, now - 60, "mine") if found else None
    reads = []
    real = usage._rollout_meta
    monkeypatch.setattr(usage, "_rollout_meta", lambda p: reads.append(p) or real(p))

    assert usage.find_codex_rollout(None, str(cwd), now - 120, tmp_path / "codex", now) == mine
    first = len(reads)
    assert usage.find_codex_rollout(None, str(cwd), now - 120, tmp_path / "codex", now) == mine
    assert (first, len(reads)) == (20 + found, 20 + found)


def test_a_rollout_not_yet_readable_is_found_once_written(tmp_path):
    """Its first line not written yet isn't remembered as "not a rollout"."""
    now = time.time()
    sessions, cwd = tmp_path / "codex" / "sessions", tmp_path / "wt"
    cwd.mkdir()
    mine = _rollout(sessions, cwd, now - 60, "mine")
    written = mine.read_text()
    mine.write_text("")
    assert usage.find_codex_rollout(None, str(cwd), now - 120, tmp_path / "codex", now) is None
    mine.write_text(written)
    assert usage.find_codex_rollout(None, str(cwd), now - 120, tmp_path / "codex", now) == mine
