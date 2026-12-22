import anyio
import mcp_types as types
import pytest
from mcp.shared.message import SessionMessage

from brindle import config, knowledge, mcp_server, repos, upgrade
from brindle.db import Agent, Task, Workspace


def test_switch_provider_leaves_the_calling_supervisor_up_for_its_reply(db, repo, monkeypatch):
    from dataclasses import replace

    from brindle import cli, mcp_stdio, session_switch, spawn, workspaces

    ws = workspaces.adopt_root(db, str(repo))
    db.add_agent(Agent("boss", ws.id, "supervisor", "claude", None, "interactive",
                       "processing", "", None, 0))
    monkeypatch.setenv("BRINDLE_AGENT_ID", "boss")

    def move(db, root_id, provider, now, *, billing_revision):
        old = db.get_agent(root_id)
        db.add_agent(replace(old, id="replacement", provider=provider))
        db.set_status(root_id, "paused")
        return {"root_id": "replacement", "workers_moved": 0}

    monkeypatch.setattr(session_switch, "switch", move)
    monkeypatch.setattr(session_switch, "targets", lambda *_: [
        {"provider": "codex", "available": True, "billing_revision": "free", "per_token": False}])
    monkeypatch.setattr(cli, "_outlive_terminal", lambda: None)
    monkeypatch.setattr(spawn, "orphan", lambda argv: cli.switch_session_cmd(*argv[-3:]) or 0)
    monkeypatch.setattr(mcp_stdio, "_serving", 1)
    threads = []
    spawn = mcp_stdio.spawn_settlement
    monkeypatch.setattr(mcp_stdio, "spawn_settlement", lambda *a, **kw: threads.append(spawn(*a, **kw)))
    token = mcp_server._reply_to.set(1)
    try:
        anyio.run(mcp_server.switch_provider, "codex")
        assert db.get_agent("boss").status == "processing"
        assert db.get_agent("replacement") is None
        mcp_stdio._settle(1, True)
        for thread in threads:
            thread.join()
        assert db.get_agent("boss").status == "paused"
        assert db.get_agent("replacement").provider == "codex"
    finally:
        mcp_server._reply_to.reset(token)


class _FakeConnection:
    """What ``mcp_server._serve`` drives of an mcp_stdio.Connection: the MCP
    server runs on memory streams the test is the client of."""

    def __init__(self):
        self.to_server, self._read = anyio.create_memory_object_stream(16)
        self._write, self.from_server = anyio.create_memory_object_stream(16)

    def wake(self) -> None:
        pass

    async def serve(self, run) -> None:
        await run(self._read, self._write)

    async def send(self, **message) -> None:
        await self.to_server.send(SessionMessage(types.jsonrpc_message_adapter.validate_python(
            {"jsonrpc": "2.0", **message})))

    async def answer(self, request_id) -> dict:
        while True:
            message = (await self.from_server.receive()).message.model_dump(by_alias=True, exclude_none=True)
            if message.get("id") == request_id:
                return message

    def notices(self) -> list[str]:
        out = []
        while True:
            try:
                out.append(self.from_server.receive_nowait().message.method)
            except anyio.WouldBlock:
                return out


@pytest.mark.parametrize("trouble", ["config.json mid-write", "notice raised"])
def test_a_tools_changed_watch_that_fails_never_stops_the_server(monkeypatch, trouble):
    """0.6.3's visuals watch shares _serve's task group with the connection:
    a look at the setting that raised (config.json caught mid-write, as a
    truncate-then-write left it for a reader), or a
    tools/list_changed that raised, cancelled the connection, so the next
    tools/call was never answered. Now the call is answered, and a notice
    that failed is sent on the next look."""
    monkeypatch.setattr(upgrade, "install", type("Install", (), {"changed": staticmethod(lambda: False)}))
    monkeypatch.setattr(upgrade, "stamp", lambda: "same")
    monkeypatch.delenv("BRINDLE_VISUALS", raising=False)
    monkeypatch.setattr(mcp_server.mcp, "client_session", None, raising=False)
    real_notify, failed = mcp_server.mcp.notify_tools_changed, []

    async def notify():
        if not failed:
            failed.append(1)
            raise RuntimeError("the SDK's send failed")
        return await real_notify()

    monkeypatch.setattr(mcp_server.mcp, "notify_tools_changed", notify)
    pending: list[anyio.Event] = []

    async def wait(seconds):    # the fake clock: time passes only at tick()
        pending.append(event := anyio.Event())
        await event.wait()

    async def tick():
        await anyio.wait_all_tasks_blocked()
        while pending:
            pending.pop().set()
        await anyio.wait_all_tasks_blocked()

    conn = _FakeConnection()

    async def client():
        await conn.send(id=0, method="initialize", params={
            "protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}})
        await conn.answer(0)
        await conn.send(method="notifications/initialized")
        await conn.send(id=1, method="tools/list")
        await conn.answer(1)
        if trouble == "config.json mid-write":
            config.user_config_path().parent.mkdir(parents=True, exist_ok=True)
            config.user_config_path().write_text('{\n  "visuals_enabled": "o')    # cut off mid-write
            await tick()
        else:
            config.set_user("visuals_enabled", "off")
            await tick()        # the look sees the flip; its notice raises
            await tick()        # the next look sends it again
            assert "notifications/tools/list_changed" in conn.notices()
        await conn.send(id=2, method="tools/call", params={"name": "no_such_tool", "arguments": {}})
        with anyio.fail_after(10):      # reached only when the call isn't answered
            assert "result" in await conn.answer(2)
        conn.to_server.close()

    async def scenario():
        async with anyio.create_task_group() as tg:
            tg.start_soon(client)
            await mcp_server._serve(conn, wait=wait)

    anyio.run(scenario)


def test_worker_wait_on_and_list_agents_display(db, tmp_path, monkeypatch):
    import time

    now = [time.time()]
    monkeypatch.setattr(mcp_server.time, "time", lambda: now[0])
    ws = Workspace("ws", str(tmp_path), "work", "main", "main", None, str(tmp_path), None, "", now[0])
    db.add_workspace(ws)
    boss = Agent("boss", ws.id, "supervisor", "claude", None, "interactive", "idle", "", None, now[0])
    worker = Agent("w1", ws.id, "developer", "claude", "boss", "assign", "processing", "", None, now[0])
    db.add_agent(boss)
    db.add_agent(worker)

    monkeypatch.setenv("BRINDLE_AGENT_ID", "w1")
    out = mcp_server.wait_on(path="build.done", note="artifact build")
    assert "waiting on artifact build" in out and "build.done" in out
    w = db.get_agent_wait("w1")
    assert w is not None and w.kind == "declared" and w.path == str((tmp_path / "build.done").resolve())
    now[0] += 7 * 60
    listing = mcp_server.list_agents()
    assert "w1 (you) developer/claude waiting" in listing
    assert "waiting on artifact build (7 min)" in listing


@pytest.mark.variant("Making an offered session private must revoke both MCP discovery and an already built native toolbox")
def test_s2_each_of_the_seven_verbs_is_in_the_mcp_server_and_the_native_tool_list(db, tmp_path, monkeypatch):
    """docs/design/team-chat/spec.md, 5.10: registered twice, written once; an offered session's lead only."""
    import asyncio

    from test_chat_link import ORG, FakeApi, FakeTransport
    from test_routes_chat import link_repo

    from brindle import chat_verbs, plan_outbox
    from brindle.native.tools import Toolbox, chat_tools
    from brindle.pro import chat_link, session_log

    conv = "c" * 32
    ws = Workspace("ws", str(tmp_path), "work", "main", "main", None, str(tmp_path), None, "", 0)
    db.add_workspace(ws)
    db.add_agent(Agent("boss", ws.id, "supervisor", "native", None, "interactive", "idle", "", None, 0))
    db.add_agent(Agent("w1", ws.id, "developer", "claude", "boss", "assign", "processing", "", None, 0))
    link = chat_link.ChatLink(FakeApi(convs={conv: []}), FakeTransport())
    asyncio.run(link.refresh())                                  # signed in, the channel cached
    monkeypatch.setattr(chat_link, "_active", link)
    monkeypatch.setattr(chat_link, "signed_in_account", lambda: (ORG, "usr_me"))
    link_repo(db, monkeypatch, conv)
    session_log.note_offered(db, "boss", ORG, conv)              # the uploader found the session offered

    def listed(agent_id: str) -> set[str]:
        monkeypatch.setenv("BRINDLE_AGENT_ID", agent_id)
        return {t.name for t in anyio.run(mcp_server.mcp.list_tools)}

    native = Toolbox().add(*chat_tools("boss"))
    assert set(chat_verbs.VERBS) <= listed("boss")
    assert {s.name for s in native.specs()} == set(chat_verbs.VERBS)
    assert not set(chat_verbs.VERBS) & listed("w1")              # never a worker

    # The daemon's side of one verb: posted as the session, typed, through the outbox.
    chat_verbs.run(db, "boss", "team_post_message", {"channel": conv, "text": "Index rebuilt", "kind": "update"})
    [row] = plan_outbox.chat_rows(db, "usr_me", f"{ORG}/{conv}")
    assert row["body"]["as"] == {"session": "boss", "kind": "update"}
    with pytest.raises(chat_verbs.VerbError):
        chat_verbs.run(db, "w1", "team_list", {"area": "chat"})

    session_log.set_private(db, "boss", True)                   # private: the verbs go
    assert not set(chat_verbs.VERBS) & listed("boss")
    assert native.specs() == [] and native.call("team_list", {"area": "chat"}).is_error


@pytest.fixture
def decision_repos(db, tmp_path, monkeypatch):
    def workspace(name, branch):
        path = tmp_path / name
        path.mkdir()
        ws = Workspace(name, str(path.resolve()), name, "main", branch, None,
                       str(path.resolve()), None, "", 0)
        db.add_workspace(ws)
        return ws

    home = workspace("home", "main")
    target = workspace("website", "session-web")
    db.add_agent(Agent("boss", home.id, "supervisor", "claude", None, "interactive",
                       "idle", "", None, 0))
    db.add_session_repo("boss", "web", target.repo_root, branch=target.branch)
    monkeypatch.setattr(repos, "entitled", lambda: True)
    monkeypatch.setenv("BRINDLE_AGENT_ID", "boss")
    return home, target


def test_record_decision_and_supersede_in_attached_repo(db, decision_repos):
    home, target = decision_repos
    for ws in (home, target):
        reader, worker = f"{ws.id}-reader", f"{ws.id}-worker"
        db.add_agent(Agent(reader, ws.id, "supervisor", "claude", None, "interactive",
                           "processing", "", None, 0))
        db.add_agent(Agent(worker, ws.id, "developer", "claude", reader, "assign",
                           "processing", "", None, 0))
        db.add_task(Task(worker, ws.repo_root, worker, reader, ws.id, "developer", "build",
                         "assign", True, f"feat-{ws.id}", None, None, None, "started", 0, 0))

    key = knowledge.repo_key(target.repo_root)
    mcp_server.record_decision("Runtime", "Python", "Available locally", repo="web")
    [first] = knowledge.decisions(db, key)
    assert db.pop_pending(f"{target.id}-reader") is not None
    assert db.pop_pending(f"{home.id}-reader") is None

    mcp_server.record_decision("Runtime", "Node", "Use the existing toolchain",
                               supersedes=first["id"][:8], repo=target.repo_root)
    [current] = knowledge.decisions(db, key)
    assert current["body"] == "Node"
    assert current["supersedes"] == first["id"]
    assert knowledge.get_decision(db, first["id"])["status"] == "superseded"
    assert knowledge.decisions(db, knowledge.repo_key(home.repo_root)) == []


@pytest.mark.variant("naming an attached repo must not let a worker or sub-supervisor past the root-supervisor guard")
def test_record_decision_in_attached_repo_refuses_worker(db, decision_repos, monkeypatch):
    home, target = decision_repos
    for agent_id, profile, parent, mode, repo in (
        ("worker", "developer", "boss", "assign", "web"),
        ("sub-supervisor", "supervisor", "boss", "interactive", "web"),
        ("detached-worker", "developer", None, "assign", "home"),
    ):
        db.add_agent(Agent(agent_id, home.id, profile, "claude", parent, mode, "processing",
                           "", None, 0))
        monkeypatch.setenv("BRINDLE_AGENT_ID", agent_id)
        mcp_server.record_decision("Runtime", "Python", "", repo=repo)
        assert knowledge.decisions(db, knowledge.repo_key(target.repo_root)) == []
        assert knowledge.decisions(db, knowledge.repo_key(home.repo_root)) == []


def test_decision_tools_refuse_unattached_repo(db, decision_repos):
    home, target = decision_repos
    with pytest.raises(repos.RepoError) as error:
        repos.resolve(db, "boss", home.repo_root, "unknown")

    assert mcp_server.record_decision("Runtime", "Python", "", repo="unknown") == str(error.value)
    assert mcp_server.decisions(repo="unknown") == str(error.value)
    assert knowledge.decisions(db, knowledge.repo_key(home.repo_root)) == []
    assert knowledge.decisions(db, knowledge.repo_key(target.repo_root)) == []


def test_decisions_filters_by_attached_repo(db, decision_repos):
    home, target = decision_repos
    own, _ = knowledge.record_decision(db, knowledge.repo_key(home.repo_root), "Runtime", "Python")
    selected, _ = knowledge.record_decision(db, knowledge.repo_key(target.repo_root), "Runtime", "Node")
    reply = mcp_server.decisions(query="Runtime", repo="web")
    assert selected["id"][:8] in reply
    assert own["id"][:8] not in reply


def test_attachment_approval_files_given_to_the_mcp_tool_reach_the_daemons_permission_ask(db, tmp_path, monkeypatch):
    """Spec 5.16: a CLI lead's ``team_post_message`` takes ``files`` through the MCP tool itself (the
    tests of the verb alone call ``chat_verbs.run`` and never see the tool's own parameter list)."""
    from pathlib import Path

    from test_chat_library import CONV, LibraryApi
    from test_chat_link import ORG
    from test_routes_chat import link_repo, signed_in, synced

    from brindle import agents, chat_verbs, plan_outbox
    from brindle.daemon import holds
    from brindle.pro import session_log

    signed_in(monkeypatch, LibraryApi(convs={CONV: []}))
    synced(db, CONV, [])
    (tmp_path / "plan.md").write_bytes(b"the plan\n")
    ws = Workspace("ws", str(tmp_path), "work", "main", "main", None, str(tmp_path), None, "", 0)
    db.add_workspace(ws)
    db.add_agent(Agent("boss", ws.id, "supervisor", "claude", None, "interactive", "idle", "", None, 0))
    link_repo(db, monkeypatch, CONV)
    session_log.note_offered(db, "boss", ORG, CONV)
    started = []
    monkeypatch.setattr(chat_verbs, "_background", started.append)
    monkeypatch.setattr(agents, "_hold_for_app", lambda *a, **kw: "allow_once")

    def daemon(path, body, timeout=None):      # the agent's call, answered by the daemon's own verb
        return 200, {"text": chat_verbs.run(db, body["agent_id"], path.rsplit("/", 1)[-1], body["args"])}

    monkeypatch.setattr(holds, "post", daemon)
    monkeypatch.setenv("BRINDLE_AGENT_ID", "boss")
    anyio.run(mcp_server.mcp.call_tool, "team_post_message",
              {"channel": CONV, "kind": "update", "text": "the plan", "files": ["plan.md"]})
    assert len(started) == 1                                     # the owner is asked first
    assert plan_outbox.chat_rows(db, "usr_me", f"{ORG}/{CONV}") == []
    started[0]()                                                 # the owner allows it
    file_row, message = plan_outbox.chat_rows(db, "usr_me", f"{ORG}/{CONV}")
    assert Path(file_row["body"]["path"]).read_bytes() == b"the plan\n"
    assert message["body"]["files"] == [file_row["client_id"]]
