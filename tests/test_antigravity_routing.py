"""Issue #49: an Antigravity worker's instructions, task and messages must reach
its own pane, never the Claude Code inbox of the session that launched it;
and assign/handoff say why a worker couldn't be started."""

import asyncio
import re
import subprocess
import time
from types import SimpleNamespace

import pytest

from brindle import agents, antigravity, inbox, mcp_server, redact, session_switch, workspaces
from brindle.db import DB, RELAUNCH_WAIT_NOTICE, Agent
from brindle.providers import Antigravity

IDLE_SCREEN = "Accept-edits mode\n> \n? for shortcuts\n"
PROFILE = "---\nname: developer-antigravity\nprovider: antigravity\npermission_mode: acceptEdits\n---\nYou are a developer agent.\n"


@pytest.fixture
def ws(db, repo):
    (repo / ".brindle").mkdir(exist_ok=True)
    (repo / ".brindle" / "config.json").write_text('{"pipeline": false}')
    return workspaces.adopt_root(db, str(repo))


@pytest.fixture
def launcher_inbox(tmp_path, monkeypatch):
    """The launcher is a Claude Code session: its inbox is in the environment
    of everything it runs (the brindle CLI, brindle's MCP server). Returns what
    was sent to any inbox."""
    sock = tmp_path / "supervisor.sock"
    sock.write_text("")
    monkeypatch.setenv(inbox.SOCKET_VAR, str(sock))
    monkeypatch.setenv(inbox.TOKEN_VAR, "supervisor-token")
    sent = []
    monkeypatch.setattr(inbox, "send",
                        lambda agent, text, sender="brindle", timeout=3.0: sent.append((agent.id, text)) or True)
    return sent


@pytest.fixture
def fake_tmux(monkeypatch):
    """No real panes: records what's pasted where; every pane shows idle agy."""
    pasted = []
    monkeypatch.setattr(agents.tmux, "ensure_session", lambda *a: None)
    monkeypatch.setattr(agents.tmux, "new_window", lambda *a, **k: "@9")
    monkeypatch.setattr(agents.tmux, "apply_theme", lambda *a: None)
    monkeypatch.setattr(agents.tmux, "capture", lambda *a, **k: IDLE_SCREEN)
    monkeypatch.setattr(agents.tmux, "paste", lambda target, text, **k: pasted.append((target, text)))
    monkeypatch.setattr(agents, "is_alive", lambda agent, panes=None: True)
    return pasted


@pytest.fixture
def helpers(monkeypatch):
    """brindle's detached helpers (_flush, _after-launch, _launch-health) aren't started; git
    and everything else runs as usual. Returns their command lines."""
    started = []
    real = subprocess.Popen

    def popen(argv, *a, **k):
        if isinstance(argv, list) and any(x in argv for x in ("_flush", "_after-launch", "_launch-health")):
            started.append(argv)
            # What a started process has: spawn.start looks at its stdin on Windows.
            return SimpleNamespace(pid=0, returncode=None, stdin=None, stdout=None, stderr=None)
        return real(argv, *a, **k)

    monkeypatch.setattr(subprocess, "Popen", popen)
    return started


def add_agy(db, ws, agent_id="g1", status="idle", window="@9"):
    db.add_agent(Agent(agent_id, ws.id, "developer", "antigravity", "boss", "assign", status, window,
                       None, time.time()))
    return db.get_agent(agent_id)


def test_promptless_interactive_start_keeps_profile_tools_and_autopilot_context(
        db, ws, repo, launcher_inbox, fake_tmux, helpers, monkeypatch):
    from brindle import autopilot, cli, model_access
    from brindle.service import sessions as svc
    monkeypatch.chdir(repo)
    # Antigravity counts as usable here whatever this machine has installed (CI has no agy).
    monkeypatch.setattr(svc, "supervisor_problem", lambda *a, **k: None)
    monkeypatch.setattr(Antigravity, "command", lambda self, ctx: ["agy"])
    monkeypatch.setattr(Antigravity, "after_launch", lambda *a: True)
    monkeypatch.setattr(model_access, "probe", lambda *a, **k: pytest.fail("availability generation probe"))
    monkeypatch.setattr(autopilot, "guide", lambda *a: "\nAutopilot context must survive initialization.")
    monkeypatch.setattr(cli, "_preflight", lambda *a: None)
    monkeypatch.setattr(cli.git, "require_user_identity", lambda path: None)
    monkeypatch.setattr(cli, "_trust_codex_hook", lambda *a: None)
    monkeypatch.setattr(cli, "_cull_detached", lambda *a: None)
    monkeypatch.setattr(cli, "_local_models_detached", lambda *a: None)
    monkeypatch.setattr(cli, "_settings_sync_detached", lambda *a: None)
    cli.start(prompt=None, provider="antigravity", attach=False,
              watch=False, autopilot=True, branch=None, worktree=None)
    a, = db.list_agents(ws.id)
    assert a.mode == "interactive" and a.task is None
    # Delivery masks secret-named env values as words (a CI runner has one set to "root").
    expected = redact.mask(agents._profile_for(db, a, ws).prompt)
    assert expected and db.pending_count(a.id) == 1
    agents.ready(db, a.id)   # delivers the warm-up itself
    delivered = fake_tmux[0][1]
    assert expected in delivered and antigravity.TOOLS_NOTE in delivered
    assert "Delegation rule:" in delivered
    assert "Autopilot context must survive initialization." in delivered
    assert antigravity.WARMUP_END in delivered
    assert db.conn.execute("SELECT * FROM launch_health WHERE agent_id=?", (a.id,)).fetchone() is None
    assert not any("_launch-health" in argv for argv in helpers)
    assert db.pending_count(a.id) == 0
    db.set_status(a.id, "idle")
    assert not agents.flush(db, a.id) and len(fake_tmux) == 1 and launcher_inbox == []


def test_an_inbox_recorded_by_an_older_brindle_is_ignored(db, ws, launcher_inbox, fake_tmux, tmp_path,
                                                        monkeypatch):
    add_agy(db, ws)
    db.update_agent("g1", inbox_socket=str(tmp_path / "supervisor.sock"), inbox_token="supervisor-token")
    assert not inbox.usable(db.get_agent("g1"))
    assert agents.send_message(db, "g1", "hello") == "delivered"
    assert [t for t, _ in fake_tmux] == ["@9"]
    # A busy agy agent keeps it queued for its Stop hook rather than using the inbox.
    db.set_status("g1", "processing")
    monkeypatch.setattr(agents.tmux, "capture", lambda *a, **k: "Working\nesc to cancel\n")
    assert agents.send_message(db, "g1", "later") == "queued"
    assert db.pending_count("g1") == 1 and launcher_inbox == []


def test_the_sweep_forgets_a_launchers_inbox(db, ws, tmp_path):
    from brindle import cull

    for aid, provider in (("g1", "antigravity"), ("x1", "codex"), ("c1", "claude")):
        db.add_agent(Agent(aid, ws.id, "developer", provider, "boss", "assign", "done", "@9", "ok",
                           time.time()))
        db.update_agent(aid, inbox_socket=str(tmp_path / "supervisor.sock"), inbox_token="t")
    assert any("inbox" in line for line in cull.sweep(db))
    assert not db.get_agent("g1").inbox_socket and not db.get_agent("g1").inbox_token
    assert not db.get_agent("x1").inbox_socket
    assert db.get_agent("c1").inbox_token == "t"   # a Claude Code agent's inbox is its own
    assert not any("inbox" in line for line in cull.sweep(db))


# -- assign over MCP ------------------------------------------------------------------


@pytest.fixture
def boss(db, ws, repo, monkeypatch, tmp_path):
    agents_dir = repo / ".brindle" / "agents"
    agents_dir.mkdir(parents=True, exist_ok=True)
    (agents_dir / "developer-antigravity.md").write_text(PROFILE)
    agy = tmp_path / "agy"
    agy.write_text("#!/bin/sh\n")
    agy.chmod(0o755)
    monkeypatch.setenv("BRINDLE_AGY_BIN", str(agy))
    db.add_agent(Agent("boss", ws.id, "supervisor", "claude", None, "interactive", "processing",
                       "@0", None, time.time()))
    monkeypatch.setenv("BRINDLE_AGENT_ID", "boss")
    return ws


def test_provider_latency_agy_warmup_queued_before_task(db, boss, launcher_inbox, fake_tmux, helpers, monkeypatch):
    # agy has no MCP tools in its first turn, so the task must be the second.
    out = asyncio.run(mcp_server.assign("developer-antigravity", "write the readme", branch="docs/readme"))
    m = re.search(r"Started worker (\S+) \(developer-antigravity\)", out)
    assert m, out
    worker = db.get_agent(m.group(1))
    assert worker.provider == "antigravity" and worker.tmux_window == "@9" and not worker.inbox_socket
    assert any("_after-launch" in argv and worker.id in argv for argv in helpers)
    assert db.pending_count(worker.id) == 2
    # What the detached _after-launch helper does once agy shows its prompt:
    # the warm-up goes in at once.
    agents.ready(db, worker.id)
    assert len(fake_tmux) == 1 and not any("_flush" in argv for argv in helpers)
    assert not db.get_agent(worker.id).inbox_socket
    assert db.pending_count(worker.id) == 1
    from brindle import launch_health
    monkeypatch.setattr(launch_health.time, "sleep", lambda _: pytest.fail("flush waited for delivery"))
    agents.handle_hook(db, worker.id, "prompt-submit", {})
    row = db.conn.execute("SELECT * FROM launch_health WHERE agent_id=?", (worker.id,)).fetchone()
    assert not row["verifying"] and row["delivered_at"] is None and not row["submitted_prompt"]
    db.set_status(worker.id, "idle")   # agy's Stop hook after the warm-up turn
    assert agents.flush(db, worker.id)
    assert [t for t, _ in fake_tmux] == ["@9", "@9"]
    warmup, task = (text for _, text in fake_tmux)
    assert "You are a developer agent" in warmup
    assert "When you run under brindle" in warmup and "call_mcp_tool" in warmup
    assert antigravity.WARMUP_END in warmup and "write the readme" not in warmup
    assert task.count("write the readme") == 1 and antigravity.WARMUP_END not in task
    assert db.pending_count(worker.id) == 0
    db.set_status(worker.id, "idle")
    assert not agents.flush(db, worker.id)
    assert len(fake_tmux) == 2
    assert launcher_inbox == []


@pytest.mark.variant("SQL backfill must distinguish generated startup and continuation rows from genuine follow-ups")
@pytest.mark.parametrize("move_before_read", [False, pytest.param(True, marks=pytest.mark.variant(
    "Switching an unread launch discards its startup rows and restores the wait notice before the next launch"))])
def test_moved_agy_worker_omits_generated_startup_and_legacy_continuations(db, boss, fake_tmux, helpers, monkeypatch,
                                                                      move_before_read):
    from dataclasses import replace

    monkeypatch.setattr("brindle.prompt_answer.finish_launch", lambda *args: None)
    worker = agents.spawn(db, boss, "developer-antigravity", mode="assign", parent_id="boss",
                          prompt="write the readme")
    assert antigravity.WARMUP_END in db.pop_pending(worker.id).body
    assert "write the readme" in db.pop_pending(worker.id).body
    db.set_mark(worker.id, session_switch.MOVED_WORKER, "boss")
    instruction = "When you write the readme, include an example for an empty file."
    old_mail = db.enqueue(worker.id, instruction, None)
    db.mark_delivered(old_mail)
    ws = db.get_workspace(worker.workspace_id)
    fresh = agents._fresh_start_prompt(db, worker, ws, Antigravity(), agents.RESUME_NOTE)
    assert fresh.count("write the readme") == 2 and antigravity.WARMUP_END not in fresh
    fix_note = agents._fix_round_note(db, replace(worker, pipeline="resolving", result="Needs a merge"))
    for body in (agents.HEADLESS_CONTINUE, agents.HEADLESS_CONTINUE + fix_note):
        db.mark_delivered(db.enqueue(worker.id, body, None))
    # Simulate reopening a database written before launch provenance was recorded.
    db.conn.execute("DROP TABLE inbox_startup")
    DB(db.path).conn.close()
    db.set_status(worker.id, "paused")
    worker = db.get_agent(worker.id)
    fresh = agents._fresh_start_prompt(db, worker, ws, Antigravity(), agents.RESUME_NOTE)
    pending = db.enqueue(worker.id, "Check the rendered guide", "boss")
    notice = "The saved wait ended while this worker was paused."
    db.set_mark(worker.id, RELAUNCH_WAIT_NOTICE, notice)
    agents._launch(db, worker, ws, prompt=fresh, resume=None, watch_pane=False)
    assert db.mark(worker.id, RELAUNCH_WAIT_NOTICE) is None
    if move_before_read:
        newer_notice = "Another declared wait ended before the switch."
        db.set_mark(worker.id, RELAUNCH_WAIT_NOTICE, newer_notice)
        db.set_status("boss", "paused")
        db.set_status(worker.id, "paused")
        worker = db.get_agent(worker.id)
        successor = replace(db.get_agent("boss"), id="next-boss", provider="codex")
        db.add_agent(successor)
        approved = session_switch.ApprovedBilling("codex", "developer-codex", False)
        with db.tx() as c:
            c.execute("INSERT INTO session_switches (root_id, to_provider, new_root_id, state, created_at) "
                      "VALUES (?, ?, ?, 'handed_over', ?)", ("boss", "codex", successor.id, time.time()))
            session_switch.move_paused_workers(db, "boss", "codex", ([worker], [(worker, approved, None)]))
        assert db.get_agent(worker.id).provider == "codex"
        assert db.pending_count(worker.id) == 1 and not db.message_delivered(pending)
        assert db.mark(worker.id, RELAUNCH_WAIT_NOTICE) == f"{notice}\n\n{newer_notice}"
        return
    assert antigravity.WARMUP_END in db.pop_pending(worker.id).body
    restarted_task = db.pop_pending(worker.id).body
    assert restarted_task.count("write the readme") == 2
    assert restarted_task.count(instruction) == 1
    assert notice in restarted_task
    assert agents.HEADLESS_CONTINUE not in restarted_task
    assert antigravity.WARMUP_END not in restarted_task and "read_messages(history_through=" not in restarted_task
    assert db.pop_pending(worker.id).id == pending
    assert db.pop_pending(worker.id) is None


@pytest.mark.parametrize("tool", ["assign", pytest.param("handoff", marks=pytest.mark.variant(
    "a failed handoff launch must return its error and remove the unstarted worker"))])
def test_a_failed_start_says_why(db, boss, monkeypatch, tool):
    def tracked(*a, **k):
        raise antigravity.AntigravityError(".agents/hooks.json is committed in this repo")

    monkeypatch.setattr(Antigravity, "command", tracked)
    out = asyncio.run(getattr(mcp_server, tool)("developer-antigravity", "write the readme"))
    assert out.startswith("Not started") and "developer-antigravity" in out
    assert "AntigravityError: .agents/hooks.json is committed" in out
    assert [a.id for a in db.list_agents()] == ["boss"]


