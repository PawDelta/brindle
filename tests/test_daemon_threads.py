"""What keeps the daemon's threads off one another's GIL: no collector
walking the start-up heap during reads, a bound on the app's local renders
running at once, and a snapshot render that doesn't re-read every Codex
rollout."""

import gc
import json
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import anyio
import anyio.to_thread
import pytest

from brindle import usage
from brindle.daemon import lifecycle, routes_read
from brindle.daemon.app import build_app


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


@pytest.mark.variant("snapshot renders above the lane capacity must queue while a settings read can still run")
def test_local_reads_past_the_lane_queue_and_leave_other_reads_alone(db, monkeypatch):
    """The daemon's own app and routes: snapshot reads past the lane's bound
    wait their turn instead of all running and convoying on the GIL, and a
    read left on Starlette's pool still runs while the lane is full."""
    release = threading.Event()

    def rows(*args, **kwargs):
        release.wait()
        return []

    def setting():
        release.wait()
        return "on"

    monkeypatch.setattr(routes_read, "_snapshot_rows", rows)
    monkeypatch.setattr(routes_read.config, "visuals_setting", setting)
    daemon = build_app("x" * 43)
    app, lane = daemon.app, daemon.state.local_read_lane      # past the token guard
    renders = lane.renders.total_tokens + 2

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
                tg.start_soon(get, "/v1/snapshot")
            tg.start_soon(get, "/v1/user-settings")
            await anyio.wait_all_tasks_blocked()
            seen = (lane.renders.borrowed_tokens, lane.renders.statistics().tasks_waiting,
                    default.borrowed_tokens)
            release.set()
        assert seen == (lane.renders.total_tokens, 2, 1)

    anyio.run(main)


def _rollout(sessions, cwd, started, name):
    day = sessions / time.strftime("%Y/%m/%d", time.localtime(started))
    day.mkdir(parents=True, exist_ok=True)
    path = day / f"rollout-{name}.jsonl"
    stamp = time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime(started))
    path.write_text(json.dumps({"type": "session_meta", "payload": {"cwd": str(cwd), "timestamp": stamp}}) + "\n")
    return path


@pytest.mark.variant("stepping by 24 hours skips the 23-hour day the clocks go forward")
def test_rollout_is_found_on_the_day_the_clocks_go_forward(tmp_path, monkeypatch):
    clocks_change = 1772964000   # Sunday 8 March 2026, 02:00 in Los Angeles

    def localtime(at):
        return time.gmtime(at - (7 if at >= clocks_change else 8) * 3600)

    monkeypatch.setattr(usage, "time", SimpleNamespace(time=time.time, localtime=localtime, strftime=time.strftime))
    since = clocks_change + 21 * 3600 + 2   # Monday 00:00:02, so 24 hours earlier is still Saturday
    day = tmp_path / "codex" / "sessions" / "2026" / "03" / "08"
    day.mkdir(parents=True)
    sunday = day / "rollout-sunday.jsonl"
    stamp = time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime(since - 3))
    sunday.write_text(json.dumps({"type": "session_meta", "payload": {"cwd": str(tmp_path), "timestamp": stamp}}) + "\n")

    assert usage.find_codex_rollout(None, str(tmp_path), since, tmp_path / "codex", since + 60) == sunday


@pytest.mark.variant("rechecking a missing rollout must not reopen metadata from known unrelated rollouts")
def test_looking_for_a_codex_rollout_again_reads_no_rollout(tmp_path, monkeypatch):
    """Each render looks up every Codex agent's rollout: one still missing is
    looked for again without opening the rollouts already seen."""
    now = time.time()
    sessions, cwd = tmp_path / "codex" / "sessions", tmp_path / "wt"
    cwd.mkdir()
    for n in range(20):     # other sessions' rollouts in the same days
        _rollout(sessions, tmp_path / f"other{n}", now - 3600, f"other-{n}")
    reads = []
    real = usage._rollout_meta
    monkeypatch.setattr(usage, "_rollout_meta", lambda p: reads.append(p) or real(p))

    assert usage.find_codex_rollout(None, str(cwd), now - 120, tmp_path / "codex", now) is None
    assert usage.find_codex_rollout(None, str(cwd), now - 120, tmp_path / "codex", now) is None
    assert len(reads) == 20


@pytest.mark.variant("a previously matched session ID must resolve without another filesystem glob")
def test_a_sessions_own_rollout_is_found_again_without_a_search(tmp_path, monkeypatch):
    now = time.time()
    mine = _rollout(tmp_path / "codex" / "sessions", tmp_path, now - 60, "x-0199-abcd")
    # Listed first, but not named rollout-<when>-<session>: not this session's.
    _rollout(tmp_path / "codex" / "sessions", tmp_path, now - 60, "0199-abcd")
    assert usage.find_codex_rollout("0199-abcd", None, now - 120, tmp_path / "codex", now) == mine
    searches = []
    real = Path.glob
    monkeypatch.setattr(Path, "glob", lambda self, pattern: searches.append(pattern) or real(self, pattern))
    assert usage.find_codex_rollout("0199-abcd", None, now - 120, tmp_path / "codex", now) == mine
    assert searches == []


@pytest.mark.variant("a cached cwd match must not hide the exact session rollout when it appears")
def test_a_sessions_own_rollout_wins_over_a_guess_made_before_it_appeared(tmp_path):
    """A session whose rollout isn't there yet is matched by cwd and time to
    another session's; once its own appears, that is the one."""
    now = time.time()
    sessions, cwd = tmp_path / "codex" / "sessions", tmp_path / "wt"
    cwd.mkdir()
    other = _rollout(sessions, cwd, now - 60, "x-0199-other")
    assert usage.find_codex_rollout("0199-mine", str(cwd), now - 120, tmp_path / "codex", now) == other
    mine = _rollout(sessions, cwd, now - 30, "x-0199-mine")
    assert usage.find_codex_rollout("0199-mine", str(cwd), now - 120, tmp_path / "codex", now) == mine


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
