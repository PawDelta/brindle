"""The seven overhead fixes: tools loaded up front, auto mode, shared
checks, reviews carried over a sync, supervisor sizing, inbox delivery,
and `brindle doctor`."""
import asyncio
import json
import socket
import threading
import time

import pytest

from conftest import sh
from brindle import agents, autopilot, doctor, gates, inbox, mcp_server, workspaces
from brindle.db import Agent


def add(db, ws, agent_id, mode="interactive", profile="supervisor", **kw):
    fields = dict(provider="claude", parent_id=None, status="idle", tmux_window="@0",
                  result=None, created_at=time.time())
    fields.update(kw)
    db.add_agent(Agent(agent_id, ws.id, profile, fields.pop("provider"), fields.pop("parent_id"),
                       mode, fields.pop("status"), fields.pop("tmux_window"), fields.pop("result"),
                       fields.pop("created_at"), **fields))


# -- 1. tools loaded up front --------------------------------------------------


def test_profile_can_force_tool_search(db, repo):
    (repo / ".brindle" / "agents").mkdir(parents=True)
    (repo / ".brindle" / "agents" / "developer.md").write_text(
        "---\nname: developer\nprovider: claude\ntool_search: true\n---\nYou develop.\n")
    ws = workspaces.adopt_root(db, str(repo))
    add(db, ws, "w1", mode="assign", profile="developer")
    assert "ENABLE_TOOL_SEARCH" not in agents.agent_env(ws, "w1", db.get_agent("w1"))


# -- 3. checks run once and are shared -------------------------------------------

@pytest.fixture
def branch(db, repo, tmp_path):
    (repo / ".brindle").mkdir()
    log = tmp_path / "check.log"   # outside the worktree, so the check doesn't dirty it
    (repo / ".brindle" / "config.json").write_text(json.dumps({"checks": [f"echo checked >> {log}"]}))
    ws = workspaces.create(db, str(repo), "feat").workspace
    (workspaces.Path(ws.path) / "new.py").write_text("x = 1\n")
    sh("git add new.py && git commit -qm work", workspaces.Path(ws.path))
    return ws


@pytest.mark.variant("e67a8d8c: shared check cache")
def test_check_result_is_cached_by_commit_and_reused(db, branch, repo, tmp_path):
    from brindle.config import load_repo_config

    cfg = load_repo_config(str(repo))
    gates.check_summary(db, branch, cfg)          # warmed when the worker reported
    gates.check_summary(db, branch, cfg)          # the reviewer's summary
    assert gates.run(db, branch, cfg, review_required=False).ok   # the merge gate
    assert (tmp_path / "check.log").read_text().count("checked") == 1


@pytest.mark.variant("e67a8d8c: report warms checks")
def test_report_warms_the_checks(db, branch, monkeypatch):
    started = []
    monkeypatch.setattr(agents, "_detach", started.append)
    add(db, branch, "w1", mode="assign", profile="developer", status="processing")
    agents.report_result(db, "w1", "done")
    assert any("_warm-checks" in argv for argv in started)


def test_milestone_check_runs_in_the_background_and_holds_the_nudge(db, repo, monkeypatch):
    ws = workspaces.adopt_root(db, str(repo))
    add(db, ws, "boss", status="processing")
    db.add_autopilot("boss")
    autopilot.set_goal(db, "boss", "Goal", [("M1", "false", None)])
    monkeypatch.setattr(autopilot, "_detach", lambda argv: None)
    autopilot.check_in_background(db, "boss", ws, None)
    assert "already running" in autopilot.check_in_background(db, "boss", ws, None)
    monkeypatch.setattr(autopilot, "split_workers", lambda db, rid, screen=False: ([], []))
    assert autopilot.on_stop(db, db.get_agent("boss"), {}) is None   # result is on its way
    db.update_autopilot("boss", checking_since=None)
    assert autopilot.on_stop(db, db.get_agent("boss"), {}) is not None


# -- 4. a review carries over a clean sync --------------------------------------

@pytest.mark.variant("e67a8d8c: clean sync keeps approval")
def test_approval_carries_over_a_clean_sync(db, repo, monkeypatch):
    (repo / ".brindle").mkdir()
    (repo / ".brindle" / "config.json").write_text(json.dumps({"review": True}))
    root = workspaces.adopt_root(db, str(repo))
    add(db, root, "boss")
    ws = workspaces.create(db, str(repo), "feat").workspace
    (workspaces.Path(ws.path) / "new.py").write_text("x = 1\n")
    sh("git add new.py && git commit -qm work", workspaces.Path(ws.path))
    db.add_review(ws.id, gates.head(ws), "rev", True, "lgtm")
    # main moves on meanwhile
    (repo / "other.py").write_text("y = 2\n")
    sh("git add other.py && git commit -qm main-moved", repo)
    monkeypatch.setenv("BRINDLE_AGENT_ID", "boss")
    out = asyncio.run(mcp_server.merge_workspace(ws.id))
    assert out.startswith("Merged feat into main"), out
    carried = db.latest_review(ws.id, sh("git rev-parse HEAD", workspaces.Path(ws.path)))
    assert carried and carried.approved and "Carried over" in carried.summary


@pytest.mark.variant("e67a8d8c: unreviewed sync stays blocked")
def test_unreviewed_sync_still_needs_a_review(db, repo, monkeypatch):
    (repo / ".brindle").mkdir()
    (repo / ".brindle" / "config.json").write_text(json.dumps({"review": True}))
    root = workspaces.adopt_root(db, str(repo))
    add(db, root, "boss")
    ws = workspaces.create(db, str(repo), "feat").workspace
    (workspaces.Path(ws.path) / "new.py").write_text("x = 1\n")
    sh("git add new.py && git commit -qm work", workspaces.Path(ws.path))
    (repo / "other.py").write_text("y = 2\n")
    sh("git add other.py && git commit -qm main-moved", repo)
    monkeypatch.setenv("BRINDLE_AGENT_ID", "boss")
    out = asyncio.run(mcp_server.merge_workspace(ws.id))
    assert "request_review again" in out


# -- 6. inbox delivery ------------------------------------------------------------

@pytest.fixture
def fake_inbox():
    """A stand-in for Claude Code's inbox socket that records what arrives.
    Unix socket paths are short by necessity, so not under tmp_path."""
    import shutil
    import tempfile

    folder = tempfile.mkdtemp(prefix="brindle-inbox-", dir="/tmp")
    path = f"{folder}/inbox.sock"
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(path)
    server.listen()
    received = []

    def serve():
        while True:
            try:
                conn, _ = server.accept()
            except OSError:
                return
            data = b""
            while chunk := conn.recv(65536):
                data += chunk
            received.append([json.loads(l) for l in data.decode().splitlines() if l])
            conn.close()

    threading.Thread(target=serve, daemon=True).start()
    yield path, received
    server.close()
    shutil.rmtree(folder, ignore_errors=True)


@pytest.mark.skipif(not hasattr(socket, "AF_UNIX"), reason="Windows' Python has no Unix sockets, so Claude Code's inbox "
                    "isn't used there: its messages go to the pane (inbox.deliverable)")
def test_messages_go_through_the_inbox_without_waiting_for_idle(db, repo, fake_inbox, monkeypatch):
    path, received = fake_inbox
    ws = workspaces.adopt_root(db, str(repo))
    add(db, ws, "w1", mode="assign", profile="developer", status="processing",
        inbox_socket=path, inbox_token="tok")
    add(db, ws, "boss")
    monkeypatch.setattr(agents, "is_alive", lambda a, panes=None: True)
    assert agents.send_message(db, "w1", "please add a test", sender_id="boss") == "delivered"
    time.sleep(0.3)
    assert received[0][0] == {"type": "auth", "token": "tok"}
    frame = received[0][1]
    assert frame["type"] == "user" and "please add a test" in frame["message"]["content"]
    assert frame["from"] == "brindle supervisor boss"
    assert db.pending_count("w1") == 0          # nothing left for the pane


def test_session_start_records_the_inbox(db, repo, monkeypatch):
    ws = workspaces.adopt_root(db, str(repo))
    add(db, ws, "w1", mode="assign", profile="developer", status="starting")
    monkeypatch.setenv(inbox.SOCKET_VAR, "/tmp/x.sock")
    monkeypatch.setenv(inbox.TOKEN_VAR, "t")
    agents.handle_hook(db, "w1", "session-start", {})
    a = db.get_agent("w1")
    assert (a.inbox_socket, a.inbox_token) == ("/tmp/x.sock", "t")


# -- 7. brindle doctor ------------------------------------------------------------------

def _without_machine_probes(monkeypatch):
    """doctor.checks without the probes these tests don't assert on: the
    sign-in, credential, cloud, native, routing and reap lines and the process
    table read the whole machine, which a loaded host makes take seconds."""
    from brindle import procs

    for name in ("signin_checks", "credential_checks", "cloud_checks", "native_checks",
                 "routing_checks", "reap_checks"):
        monkeypatch.setattr(doctor, name, lambda *a, **kw: [])
    monkeypatch.setattr(procs, "table", lambda *a, **kw: {})


@pytest.mark.variant("e67a8d8c: doctor detects missing tmux")
def test_doctor_reports_what_is_missing(repo, monkeypatch):
    _without_machine_probes(monkeypatch)
    mux = doctor.mux_name()     # psmux on Windows
    monkeypatch.setattr(doctor.shutil, "which", lambda name: None if name == mux else f"/bin/{name}")
    results = doctor.checks(str(repo))
    by_name = {c.name: c for c in results}
    assert by_name[mux].level == doctor.FAIL
    assert by_name["checks"].level == doctor.WARN
    assert by_name[mux].detail in doctor.render(results)


def test_doctor_reports_a_missing_add_dir(repo, monkeypatch):
    _without_machine_probes(monkeypatch)
    (repo / ".brindle").mkdir(exist_ok=True)
    missing = str(repo.parent / "no" / "such" / "cache")     # in the spelling the platform reports it
    (repo / ".brindle" / "config.json").write_text(json.dumps({"add_dirs": [missing, "."]}))
    by_name = {c.name: c for c in doctor.checks(str(repo))}
    assert by_name["add_dirs"].level == doctor.WARN
    assert missing in by_name["add_dirs"].detail
    assert str(repo) not in by_name["add_dirs"].detail
