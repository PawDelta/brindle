"""A new session's pane, from the start request to a pane the person can use.

The app shows a new session's pane once it knows the chat's window. Its launch
announces that (agent.pane_registered) and the event carries the window, so the
app needn't wait for a whole snapshot rendered after it (one to two renders of
seconds each on a busy machine). The daemon logs each new session's way there
as one "ready detail" line: answered, window up, CLI up (its start hook ran),
and what the launch behind the answer took, step by step."""

import ast
import threading

import pytest

from brindle import agents, bus, debuglog, git
from brindle.daemon import routes_actions
from brindle.service import sessions as svc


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


def test_a_new_sessions_launch_announces_its_pane_with_the_window(db, repo, monkeypatch):
    root = _start(db, repo, monkeypatch)
    [event] = bus.tail(db, kinds=("agent.pane_registered",), root_id=root)
    assert (event["payload"].get("window"), event["payload"].get("tmux_server")) == ("%7", "brindle-x")


def test_a_new_session_logs_its_ready_detail_once_its_cli_is_up(db, repo, monkeypatch, caplog):
    monkeypatch.setattr(debuglog, "staff", lambda: True)
    monkeypatch.setattr(debuglog, "_publish_timings", debuglog._write_timings)
    root = _start(db, repo, monkeypatch)
    svc.note_ready(db)
    assert "ready detail" not in caplog.text        # its window is up, its CLI not yet
    agents.handle_hook(db, root, "session-start", {})
    svc.note_ready(db)
    svc.note_ready(db)
    [line] = [r.getMessage() for r in caplog.records if "ready detail" in r.getMessage()]
    assert line.startswith(f"brindle: session {root} ready detail: ")
    detail = ast.literal_eval(line.split("ready detail: ", 1)[1])
    assert 0 <= detail["answered_s"] <= detail["window_s"] <= detail["ready_s"]
    assert detail["ready_s"] == max(detail["window_s"], detail["booted_s"])
    assert "window_s" in detail["launch_steps"]     # the launch behind the answer, step by step
