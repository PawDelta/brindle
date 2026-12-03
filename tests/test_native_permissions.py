"""A native agent's permission request answered in the app: through the
daemon's route, falling back to the Inbox card when no answer comes, and
taking only the first answer."""

from __future__ import annotations

import json
import secrets
import time

import pytest
from starlette.testclient import TestClient

from brindle.daemon import holds
from brindle.daemon.app import build_app
from brindle.db import Agent, Workspace
from brindle.native import asks
from brindle.native.client import Reply, ToolCall
from brindle.native.loop import NativeAgent
from brindle.native.permissions import Permissions
from brindle.native.tools import Tool, Toolbox, ToolResult

TOKEN = "t" * 43
AUTH = {"Authorization": f"Bearer {TOKEN}"}


class _Scripted:
    def __init__(self, replies):
        self.replies = list(replies)

    def complete(self, system, messages, tools, **kw):
        return self.replies.pop(0)


class _InProcessHold:
    """The daemon's hold, in this process: the route answers the same HOLDS.
    ``on_wait`` runs at the loop's first wait, as the person answering."""

    def __init__(self, agent_id, request_id, digest, on_wait):
        self.agent_id, self.request_id, self.digest = agent_id, request_id, digest
        self.nonce, self.on_wait = secrets.token_urlsafe(16), on_wait

    def register(self, seconds):
        return holds.HOLDS.register(self.agent_id, self.request_id, self.digest, self.nonce, time.time() + seconds)

    def wait(self, seconds):
        if self.on_wait is not None:
            on_wait, self.on_wait = self.on_wait, None
            on_wait(self.request_id)
        return holds.HOLDS.take(self.request_id, self.nonce)

    def end(self):
        holds.HOLDS.end(self.request_id, self.nonce)


@pytest.fixture
def native(db, tmp_path, monkeypatch):
    monkeypatch.setattr(holds, "HOLDS", holds.Holds())
    transcript = tmp_path / "native" / "n1.jsonl"
    db.add_workspace(Workspace("ws", "/repo", "ws", "worktree", "ws", "main", "/repo", None, "ws", 1))
    db.add_agent(Agent("n1", "ws", "dev", "native", None, "handoff", "idle", "", None, 1.0))
    db.update_agent("n1", transcript_path=str(transcript))
    return transcript


def _loop(transcript, commands, ran, app, ask):
    bash = Tool("Bash", "run", {}, lambda args: ran.append(args["command"]) or ToolResult("ok"))
    calls = [Reply("", [ToolCall(f"t{i}", "Bash", {"command": c})], "tool_calls") for i, c in enumerate(commands)]
    return NativeAgent(_Scripted([*calls, Reply("done", [], "stop")]), Toolbox().add(bash),
                       Permissions("default", []), "sys", transcript=transcript, ask=ask, app=app,
                       allowed=lambda: asks.allowed("/repo", "dev"))


def _requests(transcript):
    return [e for e in map(json.loads, transcript.read_text().splitlines()) if e["type"] == "permission_request"]


def test_an_answer_through_the_route_unblocks_the_loop(native):
    ran, replies, fallback = [], [], []
    with TestClient(build_app(TOKEN)) as client:
        def answer(request_id):
            replies.append(client.post("/v1/agents/n1/permission", headers=AUTH, json={
                "request": request_id, "answer": "allow_pattern", "pattern": "Bash(git status:*)"}).json())

        def app(request_id, tool, args):
            return asks.open_request(_InProcessHold("n1", request_id, asks.digest(tool, args), answer), 60)

        loop = _loop(native, ["git status --short", "git status"], ran, app,
                     lambda tool, args: fallback.append(tool) or False)
        assert loop.run("go") == "done"
    assert ran == ["git status --short", "git status"]   # the kept pattern covers the second call
    assert fallback == []
    assert replies[0]["delivered"] and replies[0]["rule"] == "Bash(git status:*)"
    assert asks.allowed("/repo", "dev") == ["Bash(git status:*)"]
    [request] = _requests(native)
    assert (request["tool"], request["command"], request["via"]) == ("Bash", "git status --short", "app")


def test_no_answer_in_the_wait_falls_back_to_the_inbox(native):
    now = [0.0]

    class Silent:
        def register(self, seconds):
            return True

        def wait(self, seconds):
            now[0] += seconds    # the fake clock: as long as the daemon held the wait
            return True, None

        def end(self):
            pass

    told, asked, ran = [], [], []

    def app(request_id, tool, args):
        return asks.open_request(Silent(), 300, clock=lambda: now[0], on_fallback=lambda: told.append(tool))

    loop = _loop(native, ["make deploy"], ran, app, lambda tool, args: asked.append(args["command"]) or True)
    assert loop.run("go") == "done"
    assert now[0] >= 300
    assert (told, asked, ran) == (["Bash"], ["make deploy"], ["make deploy"])


def test_a_second_answer_is_ignored(native):
    ran, replies = [], []
    with TestClient(build_app(TOKEN)) as client:
        def post(request_id, answer):
            replies.append(client.post("/v1/agents/n1/permission", headers=AUTH,
                                       json={"request": request_id, "answer": answer}).json())

        def both(request_id):
            post(request_id, "allow_once")
            post(request_id, "deny")         # before the loop took the first

        def app(request_id, tool, args):
            return asks.open_request(_InProcessHold("n1", request_id, asks.digest(tool, args), both), 60)

        loop = _loop(native, ["pytest"], ran, app, lambda tool, args: False)
        assert loop.run("go") == "done"
        [request] = _requests(native)
        post(request["id"], "deny")          # after it ran
    assert ran == ["pytest"]
    assert replies[0]["delivered"]
    assert [r.get("ignored") for r in replies[1:]] == [True, True]
    assert asks.allowed("/repo", "dev") == []
