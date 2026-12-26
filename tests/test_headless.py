"""Headless workers: `claude -p` turn by turn, under brindle's runner."""

import json
import shutil
import sys
import time

import pytest

from brindle import agents, cloud_login, tmux, workspaces
from brindle.cloud_login import LoginStatus
from brindle.db import Agent

FAKE_CLAUDE = """#!/bin/sh
# Stands in for `claude -p`: logs its argv, reports like Claude Code's hooks.
"{py}" -c 'import json, sys; print(json.dumps(sys.argv[1:]))' "$@" >> "{log}"
sid=""
prev=""
for a in "$@"; do
  case "$prev" in --session-id|--resume) sid="$a";; esac
  prev="$a"
done
for a in "$@"; do last="$a"; done
echo "{{\\"session_id\\": \\"$sid\\"}}" | "{py}" -m brindle _hook session-start
echo "{{\\"session_id\\": \\"$sid\\"}}" | "{py}" -m brindle _hook prompt-submit
case "$last" in
  *FAIL*) echo "API Error: overloaded" >&2; exit 3;;
esac
echo "did: $last"
echo "{{\\"session_id\\": \\"$sid\\"}}" | "{py}" -m brindle _hook stop > /dev/null
"""


# The same stand-in as a Python program, for Windows (no sh there, and brindle runs the
# program for its version before a launch: conftest's _windows_program answers that).
FAKE_CLAUDE_PY = """
import json, subprocess
args = sys.argv[1:]
with open(LOG, "a") as f:
    f.write(json.dumps(args) + "\\n")
sid = ""
for prev, a in zip(args, args[1:]):
    if prev in ("--session-id", "--resume"):
        sid = a
last = args[-1] if args else ""

def hook(name, quiet=False):
    subprocess.run([PY, "-m", "brindle", "_hook", name], input=json.dumps({"session_id": sid}), text=True,
                   stdout=subprocess.DEVNULL if quiet else None)

hook("session-start")
hook("prompt-submit")
if "FAIL" in last:
    print("API Error: overloaded", file=sys.stderr)
    sys.exit(3)
print("did: " + last, flush=True)
hook("stop", quiet=True)
"""


@pytest.fixture
def ws(db, repo):
    return workspaces.create(db, str(repo), "feature").workspace


@pytest.fixture
def fake_claude(tmp_path, monkeypatch):
    log = tmp_path / "claude-argv.log"
    script = tmp_path / "fake-claude"
    if sys.platform == "win32":
        from conftest import _ANSWER_VERSION, _windows_program

        script = _windows_program(script, f"{_ANSWER_VERSION}LOG, PY = {str(log)!r}, {sys.executable!r}\n"
                                          f"{FAKE_CLAUDE_PY}")
    else:
        script.write_text(FAKE_CLAUDE.format(py=sys.executable, log=log))
        script.chmod(0o755)
    monkeypatch.setenv("BRINDLE_CLAUDE_BIN", str(script))

    def calls() -> list[list[str]]:
        if not log.exists():
            return []
        # A long line reaches the file in several writes: one without its newline is still being written.
        return [json.loads(line) for line in log.read_text().splitlines(keepends=True) if line.endswith("\n")]

    return calls


@pytest.fixture
def claude_turns(fake_claude, monkeypatch):
    """FAKE_CLAUDE in-process: each ``claude -p`` argv (past the binary) is
    recorded and its hooks run as handle_hook calls, without a process per
    turn and three more per hook. Starting the real script is
    test_headless_worker_lifecycle_in_tmux's job."""
    import os

    from brindle.db import DB

    binary = os.environ["BRINDLE_CLAUDE_BIN"]
    calls: list[list[str]] = []

    def call(argv, **kw):
        args = list(argv[argv.index(binary) + 1:])
        calls.append(args)
        sid = next((args[i + 1] for i, a in enumerate(args[:-1]) if a in ("--session-id", "--resume")), "")
        hook_db, agent_id = DB(), os.environ["BRINDLE_AGENT_ID"]
        agents.handle_hook(hook_db, agent_id, "session-start", {"session_id": sid})
        agents.handle_hook(hook_db, agent_id, "prompt-submit", {"session_id": sid})
        if "FAIL" in args[-1]:
            return 3
        agents.handle_hook(hook_db, agent_id, "stop", {"session_id": sid})
        return 0

    monkeypatch.setattr(agents.subprocess, "call", call)
    # Git work a turn's hooks do that the runner tests don't look at.
    monkeypatch.setattr(agents, "mark_baseline", lambda db_, a: None)
    monkeypatch.setattr(agents, "snapshot_turn", lambda db_, a: None)
    return lambda: calls


@pytest.fixture
def cheap_profile(repo):
    d = repo / ".brindle" / "agents"
    d.mkdir(parents=True)
    (d / "cheap.md").write_text(
        "---\nname: cheap\ndescription: cheap worker\nprovider: claude\n"
        "headless: true  # claude -p\nstrict_mcp: true\nsetting_sources: project,local\n"
        "effort: low\npermission_mode: acceptEdits\n---\nYou are cheap.\n"
    )
    return "cheap"


def headless_agent(db, ws, *, status="idle", mode="assign", agent_id="h1", window="@0"):
    a = Agent(agent_id, ws.id, "developer", "claude", None, mode, status, window, None,
              time.time(), headless=1)
    db.add_agent(a)
    return a


@pytest.mark.variant("a second headless turn must resume the first session instead of allocating a new one")
def test_runner_starts_a_session_then_resumes_it(db, ws, claude_turns, monkeypatch):
    headless_agent(db, ws, status="processing")
    monkeypatch.setenv("BRINDLE_AGENT_ID", "h1")
    db.enqueue("h1", "first task", None)
    assert agents.run_headless(db, "h1", exit_when_idle=True) == 0
    sid = db.get_agent("h1").session_ref
    db.enqueue("h1", "and the tests", None)
    assert agents.run_headless(db, "h1", resume=sid, exit_when_idle=True) == 0

    first, second = claude_turns()
    assert first[0] == "-p" and first[-1] == "first task"
    sid = first[first.index("--session-id") + 1]
    assert second[-3:] == ["--resume", sid, "and the tests"]
    assert "--session-id" not in second
    a = db.get_agent("h1")
    assert a.session_ref == sid and a.status == "idle"


@pytest.mark.parametrize("lapsed", [
    False,      # any failure: the worker stops
    True,       # its cloud login lapsed: it waits for the sign-in, then retries the turn
])
def test_runner_stops_when_claude_fails(db, ws, claude_turns, monkeypatch, capfd, lapsed):
    headless_agent(db, ws)
    monkeypatch.setenv("BRINDLE_AGENT_ID", "h1")
    monkeypatch.setenv("CLAUDE_CODE_USE_VERTEX", "1")
    login = iter([False, True])         # still lapsed at the first look, then renewed
    monkeypatch.setattr(cloud_login, "refresh",
                        lambda **kw: LoginStatus(False, None, "gcloud", "", expired=lapsed))
    monkeypatch.setattr(cloud_login, "sign_in", lambda **kw: "opened")
    monkeypatch.setattr(cloud_login, "status", lambda **kw: LoginStatus(next(login), None, "", ""))
    monkeypatch.setattr(tmux, "last_input", lambda: None)
    monkeypatch.setattr(time, "sleep", lambda s: None)
    # The failed turn's task was too long for Windows' command line (providers._task_file): its
    # resumed turn says only to continue, so the file stays until a turn succeeds.
    from brindle.config import brindle_home

    task = brindle_home() / "tasks" / "h1-0123456789ab.md"
    task.parent.mkdir()
    task.write_text("please FAIL", encoding="utf-8")
    seen, turn = [], agents.subprocess.call
    monkeypatch.setattr(agents.subprocess, "call", lambda argv, **kw: seen.append(task.exists()) or turn(argv, **kw))
    db.enqueue("h1", "please FAIL", None)
    db.enqueue("h1", "next", None)
    assert agents.run_headless(db, "h1", exit_when_idle=True) == (0 if lapsed else 3)
    calls = claude_turns()
    assert len(calls) == (2 if lapsed else 1)
    assert all(seen) and task.exists() is not lapsed
    if lapsed:
        assert calls[1][-1] == agents.HEADLESS_CONTINUE    # the failed turn, resumed first
    else:
        assert "exited with code 3" in capfd.readouterr().out


@pytest.mark.variant("idle and busy headless workers must receive queued messages without pane typing")
def test_messages_to_a_headless_worker_go_through_its_inbox(db, ws, monkeypatch):
    headless_agent(db, ws, status="idle")
    monkeypatch.setattr(agents, "is_alive", lambda a: True)

    def no_typing(*a, **k):
        raise AssertionError("nothing is typed into a headless worker's pane")

    monkeypatch.setattr(tmux, "paste", no_typing)
    monkeypatch.setattr(tmux, "capture", no_typing)
    # Idle: the runner starts the next turn with it.
    assert agents.send_message(db, "h1", "one more thing") == "delivered"
    assert db.pending_count("h1") == 1
    assert agents.flush(db, "h1") is False and db.pending_count("h1") == 1
    db.pop_pending("h1")
    # Mid-turn: it waits, and the Stop hook hands it over like for any Claude.
    db.set_status("h1", "processing")
    assert agents.send_message(db, "h1", "also this") == "queued"
    out = agents.handle_hook(db, "h1", "stop", {})
    assert out and out["decision"] == "block" and "also this" in out["reason"]


def test_session_start_does_not_schedule_typing_for_headless(db, ws, monkeypatch):
    headless_agent(db, ws, status="processing")
    db.enqueue("h1", "queued", None)
    started = []
    monkeypatch.setattr(agents.subprocess, "Popen", lambda *a, **k: started.append(a))
    agents.handle_hook(db, "h1", "session-start", {"session_id": "s1"})
    # No detached `brindle _flush` (the hook's own git calls for the turn
    # baseline, brindle.rewind, go through the same Popen).
    assert [a for a in started if "_flush" in a[0]] == []
    assert db.get_agent("h1").session_ref == "s1"


def test_resumed_headless_worker_gets_a_turn_to_continue(db, ws, monkeypatch):
    a = headless_agent(db, ws, status="paused", window="")
    opened = []
    monkeypatch.setattr(agents, "_open_window",
                        lambda db, agent, ws, name, argv, watch: opened.append(argv) or "@9")
    agents._launch(db, a, ws, prompt=None, resume="sid-1", watch_pane=False)
    assert opened[0][-4:] == ["_headless", "h1", "--resume", "sid-1"]
    msg = db.pop_pending("h1")
    assert msg and msg.body == agents.HEADLESS_CONTINUE
    assert db.get_agent("h1").status == "processing"


@pytest.mark.skipif(not shutil.which("tmux"), reason="tmux not installed")
@pytest.mark.slow("the one end-to-end run of a headless worker: its runner in a real tmux pane, "
                  "two claude -p turns, and the hook processes each turn starts")
def test_headless_worker_lifecycle_in_tmux(db, ws, fake_claude, cheap_profile):
    a = agents.spawn(db, ws, cheap_profile, prompt="build it", mode="assign")
    try:
        deadline = time.time() + 20
        while time.time() < deadline and not (fake_claude() and db.get_agent(a.id).status == "idle"):
            time.sleep(0.2)
        first = fake_claude()[0]
        assert first[0] == "-p" and "--strict-mcp-config" in first
        assert first[first.index("--setting-sources") + 1] == "project,local"
        assert first[first.index("--effort") + 1] == "low"
        assert "build it" in first[-1]
        assert agents.is_alive(db.get_agent(a.id))  # the runner waits between turns

        # The next turn resumes the session, and fails (one turn, not a
        # resume and then a failure: each turn starts several processes).
        assert agents.send_message(db, a.id, "now the docs, then FAIL") == "delivered"
        deadline = time.time() + 20
        while time.time() < deadline and len(fake_claude()) < 2:
            time.sleep(0.2)
        second = fake_claude()[1]
        assert "--resume" in second and second[-1] == "now the docs, then FAIL"
        assert second[second.index("--resume") + 1] == db.get_agent(a.id).session_ref

        # A turn that fails ends the worker, and waiting on it says why.
        with pytest.raises(agents.AgentError) as err:
            agents.wait_for_result(db, a.id, timeout=20, poll=0.2)
        assert "exited without reporting" in str(err.value)
        assert "API Error: overloaded" in str(err.value)
        with pytest.raises(agents.AgentError, match="not running"):
            agents.send_message(db, a.id, "hello?")
    finally:
        tmux.kill_session(ws.tmux_session)
