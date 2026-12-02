"""A new session's pane, from the start request to a pane the person can use.

The app shows a new session's pane once it knows the chat's window. Its launch
announces that (agent.pane_registered) and the event carries the window, so the
app needn't wait for a whole snapshot rendered after it (one to two renders of
seconds each on a busy machine): the session's row rides along, for an app
whose snapshot doesn't list it yet. The daemon logs each new session's way
there as one "ready detail" line, from the person's click to the app's terminal
attached (the app says so): answered, window up, CLI up (its start hook ran),
and what the launch behind the answer took, step by step."""

import ast
import threading
import time

import pytest
from starlette.testclient import TestClient

from brindle import agents, bus, debuglog, git
from brindle.daemon import routes_actions
from brindle.daemon.app import build_app
from brindle.service import sessions as svc

TOKEN = "t" * 43


@pytest.fixture(autouse=True)
def nothing_starting(monkeypatch):
    monkeypatch.setattr(svc, "_readying", {}, raising=False)


def _start(db, repo, monkeypatch) -> str:
    """POST /v1/sessions as the app sends it, its CLI's launch faked: the window it opens is recorded."""

    def launch(own, agent, ws, **kw):
        with agents._launch_step("window_s"):
            own.update_agent(agent.id, tmux_window="%7", tmux_server="brindle-x")

    monkeypatch.setattr(routes_actions, "session_blockers", lambda *a: None)
    monkeypatch.setattr(git, "missing_user_identity", lambda path: [])
    monkeypatch.setattr(svc, "supervisor_provider", lambda root, provider=None: "claude")
    monkeypatch.setattr(svc, "preflight", lambda *a: [])
    monkeypatch.setattr(agents, "_launch", launch)
    monkeypatch.setattr(svc, "cull_detached", lambda root=None: None)
    got = routes_actions.start_session(db, {}, {"repo": str(repo)})
    for t in threading.enumerate():
        if t.name.startswith("brindle-launch-"):
            t.join(5)
    return got["id"]


def test_a_new_sessions_launch_announces_its_pane_with_the_window_and_its_row(db, repo, monkeypatch):
    root = _start(db, repo, monkeypatch)
    [event] = bus.tail(db, kinds=("agent.pane_registered",), root_id=root)
    payload = event["payload"]
    assert (payload.get("window"), payload.get("tmux_server")) == ("%7", "brindle-x")
    # The row the app puts the session's tree in when no snapshot has listed it yet.
    [listed] = payload["row"]["agents"]
    assert (listed["id"], listed["window"], listed["status"]) == (root, "%7", db.get_agent(root).status)


def test_a_new_session_logs_its_ready_detail_once_the_app_has_attached(db, repo, monkeypatch, caplog):
    monkeypatch.setattr(debuglog, "staff", lambda: True)
    monkeypatch.setattr(debuglog, "_publish_timings", debuglog._write_timings)
    clicked = time.time()
    root = _start(db, repo, monkeypatch)
    agents.handle_hook(db, root, "session-start", {})
    svc.note_ready(db)
    assert "ready detail" not in caplog.text        # its CLI is up, the app's terminal not attached yet
    app = TestClient(build_app(TOKEN), headers={"Authorization": f"Bearer {TOKEN}"})
    # Not an object, or a time that isn't one: refused, and the session's line still waits for a real word.
    for bad in ("[1]", '{"root": "%s", "at": NaN}' % root, '{"root": "%s", "at": 1%s}' % (root, "0" * 400)):
        assert app.post("/v1/sessions/attached", content=bad, headers={"Content-Type": "application/json"}).status_code == 400
    word = {"root": root, "at": time.time(), "clicked": clicked}
    assert app.post("/v1/sessions/attached", json=word).json() == {"followed": True}
    assert app.post("/v1/sessions/attached", json=word).json() == {"followed": False}
    [line] = [r.getMessage() for r in caplog.records if "ready detail" in r.getMessage()]
    assert line.startswith(f"brindle: session {root} ready detail: ")
    detail = ast.literal_eval(line.split("ready detail: ", 1)[1])
    assert detail["from"] == "click"
    # The launch runs behind the answer, on its own thread: its window may open before the answer is out.
    assert 0 <= detail["request_s"] <= min(detail["answered_s"], detail["window_s"])
    assert detail["window_s"] <= detail["attached_s"]
    assert detail["ready_s"] == max(detail["attached_s"], detail["cli_started_s"])
    assert "window_s" in detail["launch_steps"]     # the launch behind the answer, step by step
