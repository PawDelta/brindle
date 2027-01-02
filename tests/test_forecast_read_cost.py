"""Exercise the forecast reads with an isolated library and provider history."""

import cProfile
import io
import json
import os
import pstats
import time
from collections import Counter
from pathlib import Path

import pytest
from starlette.requests import Request

from brindle import config, opencode, profiles, quota, subscription_usage
from brindle.daemon import routes_actions, routes_read
from brindle.db import Agent, DB, Workspace
from brindle.web import chat


def _read_settings(path):
    with config.reading_repo_config():
        return config._read_json(path)


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs a named pipe")
@pytest.mark.parametrize("read, empty", [
    pytest.param(_read_settings, {}, id="settings"),
    pytest.param(lambda path: chat._read_claude(str(path)).count, 0, id="chat"),
])
def test_file_replaced_by_a_pipe_before_opening_cannot_block(tmp_path, monkeypatch, read, empty):   # posix-only: named pipes
    settings = tmp_path / "config.json"
    settings.write_text("{}")
    open_file = os.open
    swapped = []

    def swap_then_open(path, flags, *args, **kwargs):
        if Path(path) == settings:
            settings.unlink()
            os.mkfifo(settings)
            swapped.append(path)
            assert flags & os.O_NONBLOCK   # a blocking open would hang here
        return open_file(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", swap_then_open)
    assert read(settings) == empty
    assert swapped


@pytest.mark.parametrize("read", [
    pytest.param(profiles._profile_text, id="profile"),
    pytest.param(quota._read_store, id="quota"),
])
def test_file_swapped_only_while_opening_is_not_cached(tmp_path, monkeypatch, read):
    path, other = tmp_path / "wanted", tmp_path / "other"
    path.write_text('{"from": "wanted"}')
    other.write_text('{"from": "other"}')
    revision = config.file_revision(path)
    open_file = io.open
    with monkeypatch.context() as swapped:
        swapped.setattr(io, "open", lambda file, *args, **kwargs: open_file(
            other if Path(file) == path else file, *args, **kwargs))
        with pytest.raises(OSError):
            read(path, revision)
    assert "wanted" in str(read(path, revision))


def test_forecast_read_cost(repo, monkeypatch):
    profiling = bool(os.environ.get("BRINDLE_PROFILE_FORECAST_READ"))
    if not profiling:
        monkeypatch.setattr(opencode, "configured_model", lambda *args, **kwargs: None)
    now = 1_800_000_000.0
    clock = [now]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    root = str(repo)
    db = DB(":memory:")
    ws = Workspace("forecast", root, "forecast", "main", "HEAD", None, root, None, "", now)
    db.add_workspace(ws)
    db.add_agent(Agent("root", ws.id, "supervisor", "claude", None,
                       "interactive", "idle", "", None, now))
    library = config.user_profiles_dir()
    library.mkdir(parents=True, exist_ok=True)
    settings = repo / ".brindle" / "config.json"
    settings.parent.mkdir(exist_ok=True)
    settings.write_text('{"exclude_providers": []}', encoding="utf-8")
    for index in range(40):
        (library / f"forecast-{index}.md").write_text(
            "---\nprovider: codex\nmodel: gpt-5.4\nrole: developer\n---\nWork on the task.\n",
            encoding="utf-8",
        )
    history = {"codex": {"updated_at": now - 600, "windows": [
        {"name": "gpt-5.4", "used": 50, "minutes": 300, "resets_at": now + 3600},
        {"used": 40, "minutes": 10080, "resets_at": now + 86400},
    ]}}
    # The quota store keeps old account entries and observed rollout events.
    for index in range(50):
        history[subscription_usage.cache_key("claude", who=f"account-{index}")] = {
            "updated_at": now - 600, "windows": history["codex"]["windows"],
            "event_seen": {f"{event:016x}": now - event for event in range(100)},
        }
    path = quota.path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(history), encoding="utf-8")
    sessions = quota.codex_home() / "sessions" / "2027" / "01" / "15"
    sessions.mkdir(parents=True)
    # The newest transcript has messages but no quota event yet.
    transcript = (json.dumps({"type": "response_item", "payload": {"text": "message " * 500}}) + "\n") * 200
    for index in range(24):
        (sessions / f"rollout-{index:02}.jsonl").write_text(transcript, encoding="utf-8")
    counts = Counter()
    read_rollout = quota._codex_rollout_state
    open_file = io.open

    def rollout(*args, **kwargs):
        counts["rollout"] += 1
        return read_rollout(*args, **kwargs)

    def counted_open(file, *args, **kwargs):
        mode = args[0] if args else kwargs.get("mode", "r")
        if isinstance(file, Path) and mode.startswith("r"):
            if file == path:
                counts["store_reads"] += 1
            elif file.parent == sessions:
                counts["transcript_reads"] += 1
            elif file == settings:
                counts["settings_reads"] += 1
            elif file == library / "forecast-0.md":
                counts["profile_reads"] += 1
        return open_file(file, *args, **kwargs)

    monkeypatch.setattr(quota, "_codex_rollout_state", rollout)
    monkeypatch.setattr(io, "open", counted_open)
    request = Request({"type": "http", "path": "/v1/routing",
                       "query_string": f"repo={root}&learned=0".encode()})

    def routing():
        return routes_read.get_routing.__wrapped__(db, request)

    def token_saving():
        return routes_actions.session_token_saving(db, {"root": "root"}, {})

    if profiling:
        for read in (routing, token_saving):
            started = time.thread_time()
            for _ in range(4):
                read()
            print(f"{read.__name__}: {(time.thread_time() - started) * 250:.1f} ms thread CPU/read")
            profiler = cProfile.Profile()
            profiler.runcall(read)
            pstats.Stats(profiler).sort_stats("cumulative").print_stats(25)

    # Start the work counters with a cold input revision after optional profiling.
    newest = quota.newest_rollout()
    assert newest is not None
    with newest.open("a", encoding="utf-8") as handle:
        handle.write("{}\n")
    path.write_text(path.read_text(encoding="utf-8") + "\n", encoding="utf-8")
    settings.write_text(settings.read_text(encoding="utf-8") + "\n", encoding="utf-8")
    profile_file = library / "forecast-0.md"
    profile_file.write_text(profile_file.read_text(encoding="utf-8") + "\n", encoding="utf-8")
    counts.clear()
    assert routing()["forecast"]
    assert "low" in token_saving()
    assert counts == {"rollout": 2, "store_reads": 1, "transcript_reads": 1,
                      "settings_reads": 1, "profile_reads": 1}

    # A new quota event in the same transcript is visible on the very next
    # read, and the forecast still expires at its actual reset.
    with newest.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps({"timestamp": now, "payload": {"rate_limits": {
            "primary": {"used_percent": 85, "resets_at": now + 120, "window_minutes": 300},
        }}}) + "\n")
    assert any(window["used"] == 85 for forecast in routing()["forecast"] for window in forecast["windows"])
    clock[0] += 121
    assert all(window["used"] != 85 for forecast in routing()["forecast"] for window in forecast["windows"])

    settings.write_text('{"exclude_providers": ["codex"]}', encoding="utf-8")
    profile_file.write_text(profile_file.read_text(encoding="utf-8").replace("gpt-5.4", "gpt-5.3"),
                            encoding="utf-8")
    changed = next(row for row in routing()["profiles"] if row["name"] == "forecast-0")
    assert changed["excluded"] and changed["model"] == "gpt-5.3"
