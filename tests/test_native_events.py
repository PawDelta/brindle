"""A native agent's transcript as versioned events, read back from a seq and followed live."""

from __future__ import annotations

import json
import os
from contextlib import nullcontext
from io import BytesIO
from types import SimpleNamespace
from urllib.error import HTTPError

import pytest
from starlette.testclient import TestClient

from brindle import private_file, usage
from brindle.daemon import holds, peer
from brindle.daemon.app import build_app
from brindle.db import Agent, Workspace
from brindle.native import client as native_client, events
from brindle.native.client import Client, Endpoint, Reply, ToolCall, Usage
from brindle.native.loop import NativeAgent
from brindle.native.permissions import Permissions
from brindle.native.tools import Toolbox, core_tools

TOKEN = "t" * 43
AUTH = {"Authorization": f"Bearer {TOKEN}"}
SECRET = "sk-ant-api03-" + "Ab1Cd2Ef3Gh4" * 3


class _Scripted:
    """Replies in order; each reply's ``chunks`` are streamed first."""

    def __init__(self, replies, chunks=(), seen=None):
        self.replies, self.chunks, self.seen = list(replies), list(chunks), seen

    def complete(self, system, messages, tools, on_text=None, **kw):
        if on_text is not None:
            for chunk in self.chunks:
                on_text(chunk)
            if self.seen is not None:
                self.seen.append(self.seen_path.read_text() if self.seen_path.exists() else "")
        return self.replies.pop(0)


def _agent(db, path):
    db.add_workspace(Workspace("ws", "/repo", "ws", "worktree", "ws", "main", "/repo", None, "ws", 1))
    db.add_agent(Agent("n1", "ws", "dev", "native", None, "handoff", "idle", "", None, 1.0))
    db.update_agent("n1", transcript_path=str(path))


def _run_turn(tmp_path):
    (tmp_path / "a.txt").write_text("hello\n")
    client = _Scripted([Reply("reading", [ToolCall("t1", "Read", {"path": "a.txt"})], "tool_calls",
                              usage=Usage(10, 2, 1), model="m"),
                        Reply("done", [], "stop", usage=Usage(20, 3, 0), model="m")])
    path = tmp_path / "native" / "n1.jsonl"
    a = NativeAgent(client, Toolbox().add(*core_tools(str(tmp_path))), Permissions("acceptEdits", []),
                    "sys", transcript=path)
    assert a.run("go") == "done"
    return path


def _limited_client(monkeypatch, pause, before_reply):
    responses = iter(["limited", "ready"])

    class Opener:
        def open(self, request, **kwargs):
            if next(responses) == "limited":
                raise HTTPError(request.full_url, 429, "limited", {}, BytesIO(SECRET.encode()))
            before_reply()
            reply = {"choices": [{"message": {"content": "done"}, "finish_reason": "stop"}]}
            return nullcontext(BytesIO(json.dumps(reply).encode()))

    monkeypatch.setattr(native_client, "_opener", Opener)
    return Client(Endpoint("https://example.test/v1", "m", retries=4), pause)


def test_rate_limit_records_backoff_before_the_reply(tmp_path, monkeypatch):
    path = tmp_path / "n1.jsonl"
    now = 0.0

    def advance(seconds):
        nonlocal now
        now += seconds

    def before_reply():
        entry = events.read(path)["events"][-1]
        assert entry["type"] == "backoff"
        assert (entry["attempt"], entry["of"]) == (2, 5)
        assert entry["reason"] == "HTTP 429"
        assert entry["wait_seconds"] == now > 0
        assert SECRET not in path.read_text()

    client = _limited_client(monkeypatch, advance, before_reply)
    agent = NativeAgent(client, Toolbox(), Permissions("acceptEdits", []), "sys", transcript=path)
    assert agent.run("go") == "done"
    types = [entry["type"] for entry in events.read(path)["events"]]
    assert types[:3] == ["turn_start", "backoff", "assistant"]


def test_resend_action_releases_only_the_current_wait(db, tmp_path, monkeypatch):
    path = tmp_path / "n1.jsonl"
    _agent(db, path)
    now = 0.0

    def advance(seconds):
        nonlocal now
        now += seconds

    resend_store = holds.Holds(clock=lambda: now)
    monkeypatch.setattr(holds, "RESENDS", resend_store)
    monkeypatch.setattr(holds, "time", SimpleNamespace(time=lambda: now, monotonic=lambda: now))
    monkeypatch.setattr("brindle.native.loop.monotonic", lambda: now)
    monkeypatch.setattr(peer, "caller_agents", lambda pid: {"n1"})
    app = build_app(TOKEN)

    async def worker_app(scope, receive, send):
        scope[peer.PEER_PID] = 1
        await app(scope, receive, send)

    with TestClient(app) as person, TestClient(worker_app) as worker:
        def call(pathname, body, timeout):
            if pathname.endswith("/wait"):
                entry = events.read(path)["events"][-1]
                assert entry["type"] == "backoff"
                url = "/v1/agents/n1/resend"
                advance(body["seconds"] / 2)
                stale = person.post(url, headers=AUTH, json={"request": entry["id"] + "-old"})
                assert not stale.json()["delivered"]
                current = person.post(url, headers=AUTH, json={"request": entry["id"]})
                assert current.json()["delivered"]
            response = worker.post(pathname, json=body)
            return response.json() if response.is_success else None

        def before_reply():
            entry = events.read(path)["events"][-1]
            assert 0 < now < entry["wait_seconds"]
            repeated = person.post("/v1/agents/n1/resend", headers=AUTH, json={"request": entry["id"]})
            assert not repeated.json()["delivered"]

        monkeypatch.setattr(holds, "call", call)
        client = _limited_client(monkeypatch, advance, before_reply)
        agent = NativeAgent(client, Toolbox(), Permissions("acceptEdits", []), "sys",
                            transcript=path, agent_id="n1")
        assert agent.run("go") == "done"


def test_replay_from_an_offset_through_the_daemon_route(db, tmp_path):
    path = _run_turn(tmp_path)
    _agent(db, path)
    with TestClient(build_app(TOKEN)) as client:
        everything = client.get("/v1/agents/n1/events", headers=AUTH).json()
        types = [e["type"] for e in everything["events"]]
        assert types == ["turn_start", "assistant", "usage", "tool_call", "tool_result",
                         "assistant", "usage", "turn_end"]
        assert [e["seq"] for e in everything["events"]] == list(range(1, 9))
        assert all(e["v"] == events.VERSION and e["ts"] for e in everything["events"])

        page = client.get("/v1/agents/n1/events?since=3&limit=2", headers=AUTH).json()
        assert [e["seq"] for e in page["events"]] == [4, 5] and page["more"] and page["next"] == 5
        rest = client.get(f"/v1/agents/n1/events?since={page['next']}", headers=AUTH).json()
        assert [e["seq"] for e in rest["events"]] == [6, 7, 8] and not rest["more"]

    # A resumed worker carries on the numbering; brindle.usage still reads the assistant shape.
    log = events.EventLog(path)
    assert log.record("note", kind="message", text="later")["seq"] == 9
    got = usage._parse_new(path, 0, None)[0]
    assert (got.input_tokens, got.output_tokens, got.cache_read_tokens) == (30, 5, 1)


def _agent_frames(ws, until):
    """``agent_events`` messages received until ``until(frames)`` holds."""
    frames = []
    while not until(frames):
        message = ws.receive_json()
        if message["type"] == "agent_events":
            frames.append(message)
    return frames


def _text(frames):
    return "".join(d["text"] for f in frames for d in f["deltas"])


def test_the_event_stream_pages_a_backlog_then_follows_live_appends_and_streamed_text(db, tmp_path, monkeypatch):
    monkeypatch.setattr(events, "PAGE", 3)
    path = _run_turn(tmp_path)                  # events 1-8
    _agent(db, path)
    log = events.EventLog(path)
    log.record("turn_start", content="more")    # 9
    log.deltas.write("Working on ")
    log.deltas.write("it now")                  # "now" waits for what follows it
    with TestClient(build_app(TOKEN)) as client, \
            client.websocket_connect("/v1/events?agent=n1&agent_since=0") as ws:
        ws.send_text(TOKEN)
        backlog = _agent_frames(ws, lambda fs: fs and fs[-1]["events"] and fs[-1]["events"][-1]["seq"] == 9)
        assert [[e["seq"] for e in f["events"]] for f in backlog] == [[1, 2, 3], [4, 5, 6], [7, 8, 9]]
        # Streamed text only once caught up: it follows event 9.
        assert [f["deltas"] for f in backlog[:-1]] == [[], []] and _text(backlog[-1:]) == "Working on it "

        log.deltas.write(", nearly\n")
        more = _agent_frames(ws, lambda fs: _text(fs).endswith("\n"))
        assert _text(more) == "now, nearly\n" and all(f["events"] == [] for f in more)

        log.record("assistant", content="Working on it now, nearly")
        [done] = _agent_frames(ws, lambda fs: fs)
        assert [e["seq"] for e in done["events"]] == [10] and done["deltas"] == []
    assert not events.deltas_path(path).exists()


def test_streamed_deltas_are_masked_even_when_a_secret_is_split_across_them(tmp_path):
    path = tmp_path / "n1.jsonl"
    seen: list[str] = []
    # Split inside a token, before and after the separator of labels longer
    # than redact's own look-back, and inside a key block's BEGIN line.
    body = "MIIEow" + "IBAAKCAQEA" * 3
    key, password = "API_KEY_" + "x" * 1100, "PASSWORD_" + "y" * 1100
    chunks = ["Here is the key ", SECRET[:9], SECRET[9:] + f" and {key} ", "= Zq8Wx7Vu6Ts5Rq4Po3 ",
              f"{password}: ", "Yt5Rd4Es3Wq2Az1Sx then -----BEGIN RSA ",
              f"PRIVATE KEY-----\n{body}\n-----END RSA PRIVATE KEY-----\n", "ok\n"]
    client = _Scripted([Reply("".join(chunks), [], "stop")], chunks, seen)
    client.seen_path = events.deltas_path(path)
    a = NativeAgent(client, Toolbox(), Permissions("acceptEdits", []), "sys", transcript=path,
                    on_text=lambda d: None)
    a.run("go")

    [sidecar] = seen
    assert not any(s in sidecar for s in (SECRET[:9], SECRET[9:], "Zq8Wx7Vu6Ts5Rq4Po3", "Yt5Rd4Es3Wq2Az1Sx", body))
    streamed = "".join(json.loads(line)["text"] for line in sidecar.splitlines())
    assert streamed == (f"Here is the key [redacted] and {key} = [redacted] {password}: [redacted] "
                        "then [redacted]\nok\n")
    assert not events.deltas_path(path).exists()     # emptied once the reply landed


def _held_open(monkeypatch, path):
    """``path`` open elsewhere without sharing delete (a virus scanner, a reader's plain
    open), as Windows treats it: removing or replacing it is refused."""
    unlink, replace, safe_replace = os.unlink, os.replace, private_file.replace

    def refused(target):
        if os.path.abspath(target) == os.path.abspath(path):
            raise PermissionError(13, "The process cannot access the file", os.fspath(target))

    monkeypatch.setattr(os, "unlink", lambda target, **kw: refused(target) or unlink(target, **kw))
    monkeypatch.setattr(os, "replace", lambda src, dst, **kw: refused(dst) or replace(src, dst, **kw))
    monkeypatch.setattr(private_file, "replace", lambda src, dst: refused(dst) or safe_replace(src, dst))


@pytest.mark.parametrize("max_bytes", [
    pytest.param(events.DELTA_MAX_BYTES, id="emptied-when-the-reply-lands", marks=pytest.mark.variant(
        "the held sidecar emptied when the reply lands, not cut on size: the turn must still finish; the other row "
        "reaches the same lines through the size cut")),
    pytest.param(300, id="cut-to-its-newest-half"),
])
def test_a_turn_goes_on_while_its_streamed_text_is_held_open(tmp_path, monkeypatch, max_bytes):
    # The daemon follows the sidecar while the agent writes it: on Windows, removing or
    # replacing it then failed the agent's turn.
    path = tmp_path / "n1.jsonl"
    log = events.EventLog(path)
    log.deltas.max_bytes = max_bytes
    log.record("turn_start", content="go")
    _held_open(monkeypatch, events.deltas_path(path))
    for _ in range(10):
        log.deltas.write("Working on it ")
    follower = events.Follower(path)
    follower.events()
    assert "".join(d["text"] for d in follower.deltas()).startswith("Working on it ")

    log.record("assistant", content="Working on it")
    log.deltas.write("Next reply ")
    assert follower.events()[-1]["type"] == "assistant"
    assert [d["text"] for d in follower.deltas()] == ["Next reply "]
