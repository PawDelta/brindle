"""A native agent's permission request answered in the app: through the
daemon's route, falling back to the Inbox card when no answer comes, and
taking only the first answer."""

from __future__ import annotations

import asyncio
import json
import secrets
import time

import pytest
from starlette.routing import Router
from starlette.testclient import TestClient

from brindle.daemon import holds, peer
from brindle.daemon.app import build_app
from brindle.db import Agent, Workspace
from brindle.native import asks, permissions
from brindle.native.client import Reply, ToolCall
from brindle.native.loop import NativeAgent
from brindle.native.permissions import Permissions
from brindle.native.tools import Tool, Toolbox, ToolResult
from brindle.permissions import Rule
from workspace_template import copy_workspace, workspace_template  # noqa: F401 (a fixture)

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

    def __init__(self, agent_id, request_id, digest, on_wait, keepable=True):
        self.agent_id, self.request_id, self.digest = agent_id, request_id, digest
        self.nonce, self.on_wait, self.keepable = secrets.token_urlsafe(16), on_wait, keepable

    def register(self, seconds):
        return holds.HOLDS.register(self.agent_id, self.request_id, self.digest, self.nonce,
                                    holds.HOLDS.clock() + seconds, keepable=self.keepable)

    def wait(self, seconds):
        if self.on_wait is not None:
            on_wait, self.on_wait = self.on_wait, None
            on_wait(self.request_id)
        held, answer = holds.HOLDS.take(self.request_id, self.nonce)
        if answer is not None:
            self.receipt = holds.HOLDS.receipt(self.request_id, self.nonce)
        return held, answer

    def ack(self):
        return holds.HOLDS.ack(self.request_id, self.nonce, self.receipt or "")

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
    """``commands``: Bash commands, or (tool, arguments) for a Write."""
    bash = Tool("Bash", "run", {}, lambda args: ran.append(args["command"]) or ToolResult("ok"))
    write = Tool("Write", "write", {}, lambda args: ran.append(args["path"]) or ToolResult("ok"))
    calls = [Reply("", [ToolCall(f"t{i}", *(c if isinstance(c, tuple) else ("Bash", {"command": c})))],
                   "tool_calls") for i, c in enumerate(commands)]
    return NativeAgent(_Scripted([*calls, Reply("done", [], "stop")]), Toolbox().add(bash, write),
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

        def app(request_id, tool, args, keepable):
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

    def app(request_id, tool, args, keepable):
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

        def app(request_id, tool, args, keepable):
            return asks.open_request(_InProcessHold("n1", request_id, asks.digest(tool, args), both), 60)

        loop = _loop(native, ["pytest"], ran, app, lambda tool, args: False)
        assert loop.run("go") == "done"
        [request] = _requests(native)
        post(request["id"], "deny")          # after it ran
    assert ran == ["pytest"]
    assert replies[0]["delivered"]
    assert [r.get("ignored") for r in replies[1:]] == [True, True]
    assert asks.allowed("/repo", "dev") == []


def _answering(client, first, then="deny"):
    """The person's answers at the loop's first wait: ``first`` (a body), and
    ``then`` when the route refused it, so the loop isn't left waiting."""
    statuses = []

    def on_wait(request_id):
        r = client.post("/v1/agents/n1/permission", headers=AUTH, json={"request": request_id, **first})
        statuses.append(r.status_code)
        if r.status_code != 200:
            client.post("/v1/agents/n1/permission", headers=AUTH, json={"request": request_id, "answer": then})

    return on_wait, statuses


@pytest.mark.parametrize("expires, reached", [
    ("while the grant is written", True),
    # Settled, then gone before the loop took the answer: nothing may be kept for it.
    pytest.param("before the loop takes it", False,
                 marks=pytest.mark.variant("an answer that never reached the loop keeps no grant")),
])
def test_a_grant_is_kept_only_with_an_answer_the_loop_took(native, monkeypatch, expires, reached):
    now = [1000.0]
    monkeypatch.setattr(holds, "HOLDS", holds.Holds(clock=lambda: now[0]))
    keep = asks.add_allowed

    def expire():
        now[0] += 45         # past the hold's hold_until (30s), within its lease

    def slow_keep(*args):
        if expires == "while the grant is written":
            expire()
        keep(*args)

    monkeypatch.setattr(asks, "add_allowed", slow_keep)
    ran, fallback = [], []
    with TestClient(build_app(TOKEN)) as client:
        answer, statuses = _answering(client, {"answer": "allow_pattern", "pattern": "Bash(make:*)"})

        def on_wait(request_id):
            answer(request_id)
            if expires == "before the loop takes it":
                expire()

        def app(request_id, tool, args, keepable):
            return asks.open_request(_InProcessHold("n1", request_id, asks.digest(tool, args), on_wait), 30)

        _loop(native, ["make deploy"], ran, app, lambda tool, args: fallback.append(tool) or False).run("go")
    assert statuses == [200]
    assert (ran, fallback) == ((["make deploy"], []) if reached else ([], ["Bash"]))
    assert asks.allowed("/repo", "dev") == (["Bash(make:*)"] if reached else [])


def test_a_pattern_for_another_event_reusing_the_id_is_refused(native):
    ran = []
    with TestClient(build_app(TOKEN)) as client:
        on_wait, statuses = _answering(client, {"answer": "allow_pattern", "pattern": "Bash(git status:*)"})

        def forged_then_answer(request_id):
            seq = json.loads(native.read_text().splitlines()[-1])["seq"]
            with native.open("a") as f:     # the same id, another call
                f.write(json.dumps({"v": 1, "type": "permission_request", "seq": seq + 1, "id": request_id,
                                    "tool": "Bash", "command": "git status",
                                    "arguments": {"command": "git status"}}) + "\n")
            on_wait(request_id)

        def app(request_id, tool, args, keepable):
            return asks.open_request(_InProcessHold("n1", request_id, asks.digest(tool, args),
                                                    forged_then_answer), 60)

        _loop(native, ["make deploy"], ran, app, lambda tool, args: False).run("go")
    assert statuses == [409]
    assert ran == []
    assert asks.allowed("/repo", "dev") == []


@pytest.mark.parametrize("call, other", [
    (("Bash", {"command": "git status && make deploy"}), ("Bash", {"command": "make deploy"})),
    pytest.param(("Write", {"path": "src/*.py"}), ("Write", {"path": "src/a.py"}),
                 marks=pytest.mark.variant("a literal glob in a path must not be kept as a glob rule")),
])
def test_allowing_with_no_pattern_keeps_exactly_the_call(native, call, other):
    ran = []
    with TestClient(build_app(TOKEN)) as client:
        on_wait, statuses = _answering(client, {"answer": "allow_pattern"})

        def app(request_id, tool, args, keepable):
            return asks.open_request(_InProcessHold("n1", request_id, asks.digest(tool, args), on_wait), 60)

        _loop(native, [call], ran, app, lambda tool, args: False).run("go")
    assert statuses == [200] and len(ran) == 1
    kept = Permissions("default", asks.allowed("/repo", "dev"))
    assert (kept.decide(*call), kept.decide(*other)) == ("allow", "ask")


def _hold_route(path, body, lose_reply=False):
    """One request to the daemon's hook-facing hold routes as the runner's
    Holder sends it (over the socket, from a process of agent n1): (status,
    reply). ``lose_reply``: the reply never reaches the runner."""
    sent = []

    async def receive():
        return {"type": "http.request", "body": json.dumps(body).encode(), "more_body": False}

    async def send(message):
        if lose_reply:
            raise OSError("the runner went away")
        sent.append(message)

    scope = {"type": "http", "method": "POST", "path": path, "headers": [], "query_string": b"", "root_path": "",
             peer.PEER_PID: 1}
    asyncio.run(Router(routes=holds.ROUTES)(scope, receive, send))
    status = next(m["status"] for m in sent if m["type"] == "http.response.start")
    return status, json.loads(b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body"))


def _answered_hold(request_id="r1", nonce=None):
    """A hold of n1's ``make deploy``, answered allow_pattern in the app: its nonce."""
    nonce = nonce or secrets.token_urlsafe(16)
    assert holds.HOLDS.register("n1", request_id, asks.digest("Bash", {"command": "make deploy"}), nonce,
                                time.time() + 60)
    with TestClient(build_app(TOKEN)) as client:
        assert client.post("/v1/agents/n1/permission", headers=AUTH,
                           json={"request": request_id, "answer": "allow_pattern"}).status_code == 200
    return nonce


def test_an_answer_lost_on_the_wait_reply_keeps_no_grant(native):
    nonce = _answered_hold()
    with pytest.raises(OSError):
        _hold_route(f"{holds.PREFIX}/r1/wait", {"nonce": nonce, "seconds": 1}, lose_reply=True)
    holds.HOLDS.end("r1", nonce)     # the runner never got it: it stops holding, for the Inbox card
    assert asks.allowed("/repo", "dev") == []


def test_an_ack_keeps_the_grant_only_with_the_receipt_its_answer_came_with(native, monkeypatch):
    def socket_call(path, body, timeout):
        status, reply = _hold_route(path, body)
        return reply if status == 200 else None

    monkeypatch.setattr(holds, "call", socket_call)
    holder = holds.Holder("n1", "r1", asks.digest("Bash", {"command": "make deploy"}))
    nonce = _answered_hold(nonce=holder.nonce)
    assert _hold_route(f"{holds.PREFIX}/r1/ack", {"nonce": nonce}) == (200, {"kept": False})   # before any wait
    assert asks.allowed("/repo", "dev") == []
    assert holder.wait(1) == (True, "allow_pattern")
    for bad in ({"nonce": nonce, "receipt": "reçu"}, {"nonce": nonce, "receipt": "\ud800"},
                {"nonce": "\ud800", "receipt": "\ud800"}):    # any text a caller sends: refused, never a 500
        assert _hold_route(f"{holds.PREFIX}/r1/ack", bad) == (200, {"kept": False})
    with pytest.raises(OSError):        # the same wait asked again, its reply lost: the first one still counts
        _hold_route(f"{holds.PREFIX}/r1/wait", {"nonce": nonce, "seconds": 1}, lose_reply=True)
    assert [holder.ack(), holder.ack()] == [True, False]
    assert asks.allowed("/repo", "dev") == [permissions.exact_grant(asks.digest("Bash", {"command": "make deploy"}))]


def test_a_call_the_shared_policy_asks_about_keeps_no_pattern(db, workspace_template, tmp_path, monkeypatch):
    """Through the runner's own policy resolver and its app registration, to the daemon's hold routes."""
    from brindle import permissions as policy
    from brindle.config import set_local
    from brindle.daemon import events
    from brindle.native import runner

    monkeypatch.setattr("brindle.permissions.PRESET_RULES", ())
    monkeypatch.setattr(holds, "HOLDS", holds.Holds())
    monkeypatch.setattr(events, "connected", 1)                       # the app is open
    monkeypatch.setattr(peer, "caller_agents", lambda pid: ["n1"])    # the runner is n1's
    ws = copy_workspace(workspace_template, db, tmp_path)
    db.add_agent(Agent("n1", ws.id, "developer", "native", None, "handoff", "idle", "", None, 1.0))
    transcript = tmp_path / "native" / "n1.jsonl"
    db.update_agent("n1", transcript_path=str(transcript))
    set_local(ws.repo_root, "permission_policy", "on")
    with policy.editing() as store:
        store.rules = [Rule("bash", "make deploy", "exact", "ask", repo_root=ws.repo_root),
                       Rule("bash", "make clean", "exact", "deny", repo_root=ws.repo_root)]
    asks.add_allowed(ws.repo_root, "developer", "Bash(make:*)")      # kept for the profile earlier
    ran = []
    with TestClient(build_app(TOKEN)) as client:
        on_wait, statuses = _answering(client, {"answer": "allow_pattern", "pattern": "Bash(make deploy)"},
                                       then="allow_once")
        waited = set()

        def socket_call(path, body, timeout):
            if path.endswith("/wait") and path not in waited:
                waited.add(path)
                on_wait(path.split("/")[-2])          # the person answers while the runner waits
            status, reply = _hold_route(path, body)
            return reply if status == 200 else None

        monkeypatch.setattr(holds, "call", socket_call)
        bash = Tool("Bash", "run", {}, lambda args: ran.append(args["command"]) or ToolResult("ok"))
        calls = [Reply("", [ToolCall(f"t{i}", "Bash", {"command": c})], "tool_calls")
                 for i, c in enumerate(["make deploy", "make clean"])]
        NativeAgent(_Scripted([*calls, Reply("done", [], "stop")]), Toolbox().add(bash),
                    Permissions("default", asks.allowed(ws.repo_root, "developer")), "sys", transcript=transcript,
                    ask=lambda tool, args: False,
                    policy=lambda tool, args: runner.permission_decision(db, "n1", ws, tool, args),
                    app=lambda rid, tool, args, keepable: runner.ask_app(db, "n1", ws, rid, tool, args, keepable),
                    allowed=lambda: asks.allowed(ws.repo_root, "developer")).run("go")
    assert statuses == [409]            # the hold the runner registered can't keep a pattern
    assert ran == ["make deploy"]       # allowed once; the policy's deny wins over the kept pattern
    assert asks.allowed(ws.repo_root, "developer") == ["Bash(make:*)"]
