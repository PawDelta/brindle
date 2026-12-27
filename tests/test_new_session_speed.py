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
import asyncio
import base64
import json
import threading
import time
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from brindle import agents, attachments, bus, debuglog, git
from brindle.daemon import routes_actions
from brindle.daemon.app import build_app
from brindle.service import sessions as svc
from brindle.service.errors import ServiceError

TOKEN = "t" * 43


@pytest.fixture(autouse=True)
def nothing_starting(monkeypatch):
    monkeypatch.setattr(svc, "_readying", {}, raising=False)


def _start(db, repo, monkeypatch, *, private_at_launch=None, launched=None, **extra) -> str:
    """POST /v1/sessions as the app sends it, its CLI's launch faked: the window it opens is recorded."""

    def launch(own, agent, ws, **kw):
        if launched is not None:
            launched.update(kw, ws=ws)
        if private_at_launch is not None:
            from brindle.pro import session_log

            private_at_launch.append(bool((session_log.row(own, agent.id) or {}).get("private")))
        with agents._launch_step("window_s"):
            own.update_agent(agent.id, tmux_window="%7", tmux_server="brindle-x")

    monkeypatch.setattr(routes_actions, "session_blockers", lambda *a: None)
    monkeypatch.setattr(git, "missing_user_identity", lambda path: [])
    monkeypatch.setattr(svc, "supervisor_provider", lambda root, provider=None: "claude")
    monkeypatch.setattr(svc, "preflight", lambda *a: [])
    monkeypatch.setattr(agents, "_launch", launch)
    monkeypatch.setattr(svc, "cull_detached", lambda root=None: None)
    body = {"repo": str(repo), **extra}
    if private_at_launch is not None:
        body["chat_private"] = True
    got = routes_actions.start_session(db, {}, body)
    for t in threading.enumerate():
        if t.name.startswith("brindle-launch-"):
            t.join(5)
    return got["id"]


def test_private_launch_is_private_before_the_pane_exists(db, repo, monkeypatch):
    observed = []
    _start(db, repo, monkeypatch, private_at_launch=observed)
    assert observed == [True]


@pytest.mark.variant("the bytes given are the ones saved, and the first message names that very file")
def test_a_new_session_starts_with_its_attached_files_in_its_checkout(db, repo, monkeypatch):
    launched = {}
    _start(db, repo, monkeypatch, launched=launched, prompt="Build the spec",
           attachments=[{"name": "../the spec.pdf", "data_base64": base64.b64encode(b"%PDF").decode()}])
    [saved] = (Path(launched["ws"].path) / ".brindle" / "attachments").iterdir()
    assert saved.read_bytes() == b"%PDF"
    assert launched["prompt"] == "Build the spec\n@" + json.dumps(str(saved.resolve()))     # a Windows path's \\ escaped


def test_a_refused_launch_leaves_no_files(db, repo, monkeypatch):
    folder = Path(repo) / ".brindle" / "attachments"
    folder.mkdir(parents=True)
    existing = folder / "existing.txt"
    existing.write_text("keep")
    refusal = ServiceError("unavailable", "refused", 503)

    def refuse(*args, **kwargs):
        assert len(list(folder.iterdir())) == 2
        raise refusal

    monkeypatch.setattr(agents, "spawn", refuse)
    with pytest.raises(ServiceError) as caught:
        _start(db, repo, monkeypatch, attachments=[{"name": "a.txt", "data_base64": base64.b64encode(b"x").decode()}])
    assert caught.value is refusal
    assert list(folder.iterdir()) == [existing]
    assert existing.read_text() == "keep"


def test_files_remain_when_a_session_row_was_created(db, repo, monkeypatch):
    from brindle.pro import session_log

    def fail(*args):
        raise RuntimeError("row setup failed")

    monkeypatch.setattr(session_log, "set_private", fail)
    with pytest.raises(RuntimeError):
        _start(db, repo, monkeypatch, private_at_launch=[],
               attachments=[{"name": "a.txt", "data_base64": base64.b64encode(b"x").decode()}])
    [agent] = db.list_agents()
    assert agent.status == "failed"
    [saved] = (Path(repo) / ".brindle" / "attachments").iterdir()
    assert saved.read_bytes() == b"x"


def test_a_file_that_cannot_be_saved_leaves_the_session_started_and_says_so(db, repo, monkeypatch):
    exclude = git.exclude
    broken = [git.GitError("fatal: /private/place is not a repository")]

    def failing_once(*a, **kw):
        if broken:
            raise broken.pop()
        return exclude(*a, **kw)

    monkeypatch.setattr(git, "exclude", failing_once)
    launched = {}
    data = base64.b64encode(b"x").decode()
    root = _start(db, repo, monkeypatch, launched=launched, prompt="Build it",
                  attachments=[{"name": "big\nfile.pdf", "data_base64": data}, {"name": "ok.md", "data_base64": data}])
    assert db.get_agent(root).status != "failed"
    assert "ok.md" in launched["prompt"].splitlines()[1] and "big_file.pdf" in launched["prompt"].splitlines()[2]


@pytest.mark.variant("this route's own limit, and nothing read past it")
def test_a_start_over_the_size_limit_is_refused_before_it_is_read_whole(db, monkeypatch):
    monkeypatch.setattr(attachments, "MAX_START_BYTES", 1)
    limit = attachments.start_limit()
    requested = []

    class Request:
        async def stream(self):
            for chunk in (b"x" * limit, b"x", b"must not be read"):
                requested.append(chunk)
                yield chunk

    [route] = [r for r in routes_actions.ROUTES if r.path == "/v1/sessions" and "POST" in r.methods]
    response = asyncio.run(route.endpoint(Request()))
    assert response.status_code == 413
    assert len(requested) == 2


def test_a_malformed_attachment_is_refused_without_quoting_it(db):
    app = TestClient(build_app(TOKEN), headers={"Authorization": f"Bearer {TOKEN}"})
    got = app.post("/v1/sessions", json={"repo": "/x", "attachments": [{"data_base64": "cHJpdmF0ZQ=="}]})
    assert got.status_code == 400 and "name" in got.text
    assert "cHJpdmF0ZQ" not in got.text


@pytest.mark.parametrize("data", ["not base64", pytest.param(
    base64.b64encode(b"12345").decode(), marks=pytest.mark.variant("each file fits, and the request does, but not together")), pytest.param(
    None, marks=pytest.mark.variant("too many files, even when one item is malformed"))])
def test_files_that_cannot_be_attached_start_nothing(db, repo, monkeypatch, data):
    monkeypatch.setattr(attachments, "MAX_START_BYTES", 8)
    monkeypatch.setattr(attachments, "MAX_START_FILES", 2)
    files = [{"name": "a.pdf", "data_base64": data or "eA=="}] * 2
    if data is None:
        files.insert(0, {})
    with pytest.raises(ServiceError) as error:
        _start(db, repo, monkeypatch, attachments=files)
    if data is None:
        assert (error.value.http_status, error.value.code) == (413, "too_large")
    assert db.list_agents() == []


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
