"""The person's Stop for a native agent's turn: the daemon's route sends the
pane its Ctrl-C only while a turn runs, and the runner takes one Ctrl-C per
turn as the stop, ignoring the rest."""

from __future__ import annotations

import shlex
import signal
import sys
import threading

import pytest
from starlette.testclient import TestClient

from brindle import agents, paths, tmux, wake_event
from brindle.daemon.app import build_app
from brindle.daemon.routes_actions import stop_agent_turn
from brindle.db import DB, NATIVE_STOP_EVENT, Agent, Workspace
from brindle.native import events, runner
from brindle.native.runner import Stop
from brindle.profiles import Profile

TOKEN = "t" * 43
AUTH = {"Authorization": f"Bearer {TOKEN}"}


@pytest.mark.parametrize("status, tag", [
    pytest.param("idle", "n1",
                 marks=pytest.mark.variant("an idle pane must not receive Ctrl-C even when its owner matches")),
    # Stale rows after a tmux restart: the pane id now belongs to another agent, or to an untagged
    # shell no row names. Only the pane's own tag vouches for it, never the DB's word alone.
    pytest.param("processing", "n2",
                 marks=pytest.mark.variant("a reused pane ID belonging to another agent must not receive Ctrl-C")),
    pytest.param("processing", None,
                 marks=pytest.mark.variant("a reused pane ID without an owner tag must not receive Ctrl-C")),
])
def test_stop_route_sends_ctrl_c_only_to_a_running_turn_in_its_own_pane(db, monkeypatch, status, tag):
    monkeypatch.setattr(tmux, "current_server", lambda: None)    # before the rows: add_agent records it
    db.add_workspace(Workspace("ws", "/repo", "ws", "worktree", "ws", "main", "/repo", None, "ws", 1))
    db.add_agent(Agent("n1", "ws", "dev", "native", None, "handoff", status, "%3", None, 1.0))
    panes = tmux.PaneSnapshot(None)
    panes["%3"] = True
    if tag:
        panes.tags["%3"] = {tmux.AGENT_TAG: tag}
    monkeypatch.setattr(tmux, "list_panes", lambda *a, **kw: panes)
    monkeypatch.setattr(tmux, "send_keys_to_agent", lambda *a, **kw: pytest.fail("sent Ctrl-C to an ineligible pane"))
    with TestClient(build_app(TOKEN)) as client:
        got = client.post("/v1/agents/n1/stop", headers=AUTH, json={})
    assert got.status_code == 200 and got.json()["stopped"] is False


@pytest.mark.variant("a pane changing owners between the route check and send must report stopped=false")
@pytest.mark.skipif(sys.platform == "win32", reason="the byte probe uses a POSIX raw tty and blocking tmux wait-for")
def test_stop_route_on_a_real_pane_reports_what_tmux_sent(db, monkeypatch, tmp_path):
    tmux.ensure_session("s", str(tmp_path), {})
    received = tmp_path / "pane-input"
    tmux_command = shlex.join(tmux._base())
    # Read the literal input byte, including Ctrl-C, rather than letting the tty turn it into SIGINT.
    probe = ('stty raw -echo || exit 1\n'
             f'{tmux_command} wait-for -S stop-input-ready\n'
             'od -An -N1 -tu1 > "$1"\n'
             f'{tmux_command} wait-for -S stop-input-read')
    pane = tmux.new_window("s", "w", str(tmp_path), ["/bin/sh", "-c", probe, "stop-input", str(received)], {},
                           tag=(tmux.AGENT_TAG, "n1"))
    tmux._tmux("wait-for", "stop-input-ready")
    db.add_workspace(Workspace("ws", str(tmp_path), "ws", "worktree", "ws", "main", str(tmp_path), None, "ws", 1))
    db.add_agent(Agent("n1", "ws", "dev", "native", None, "handoff", "processing", str(pane), None, 1.0))
    look = tmux.list_panes

    def look_then_lose(*a, **kw):
        snapshot = look(*a, **kw)
        tmux.set_pane_tag(pane, tmux.AGENT_TAG, "n2")
        return snapshot

    with TestClient(build_app(TOKEN)) as client:
        with monkeypatch.context() as race:
            race.setattr(tmux, "list_panes", look_then_lose)
            refused = client.post("/v1/agents/n1/stop", headers=AUTH, json={})
        assert refused.status_code == 200 and refused.json()["stopped"] is False

        tmux.set_pane_tag(pane, tmux.AGENT_TAG, "n1")
        stopped = client.post("/v1/agents/n1/stop", headers=AUTH, json={})
        assert stopped.status_code == 200 and stopped.json()["stopped"] is True
    tmux._tmux("wait-for", "stop-input-read")
    assert received.read_text().strip() == "3"  # Ctrl-C is byte 0x03.


def test_runner_takes_one_ctrl_c_per_turn_and_none_between_turns():
    stop = Stop()
    stop.handle(2, None)                # between turns: ignored
    with stop.turn():
        with pytest.raises(KeyboardInterrupt):
            stop.handle(2, None)        # the Stop
        stop.handle(2, None)            # a second one while the first is taken: ignored
    with stop.turn(), pytest.raises(KeyboardInterrupt):
        stop.handle(2, None)            # the next turn can be stopped again


@pytest.mark.variant("a Windows Stop in flight must stay bound to the turn it started against")
def test_windows_stop_refuses_a_turn_replaced_during_delivery(db, monkeypatch, tmp_path):
    monkeypatch.setattr(tmux, "DIALECT", tmux.Psmux())
    monkeypatch.setattr(tmux, "current_server", lambda: None)
    db.add_workspace(Workspace("ws", str(tmp_path), "ws", "worktree", "ws", "main", str(tmp_path), None, "ws", 1))
    pane = "%300002"
    db.add_agent(Agent("n1", "ws", "dev", "native", None, "handoff", "processing", pane, None, 1.0))
    db.set_mark("n1", NATIVE_STOP_EVENT, "original")
    panes = tmux.PaneSnapshot(None)
    panes[pane] = True
    panes.tags[pane] = {tmux.AGENT_TAG: "n1"}

    def change_turn(*args, **kwargs):
        db.set_mark("n1", NATIVE_STOP_EVENT, "replacement")
        return panes

    pending = {"replacement"}

    read_mark = DB.mark
    switched = False

    def mark_after_turn_change(reader, agent_id, kind):
        nonlocal switched
        if not switched and agent_id == "n1" and kind == NATIVE_STOP_EVENT:
            switched = True
            db.set_status("n1", "idle")
            db.set_mark("n1", NATIVE_STOP_EVENT, "replacement")
            db.set_status("n1", "processing")
        return read_mark(reader, agent_id, kind)

    def signal_turn(token):
        if token not in pending:
            return False
        pending.remove(token)
        return True

    def replace_at_signal(token):
        db.set_mark("n1", NATIVE_STOP_EVENT, "later")
        pending.remove("replacement")
        pending.add("later")
        return signal_turn(token)

    keys = []
    monkeypatch.setattr(wake_event, "set_event", signal_turn)
    monkeypatch.setattr(tmux, "send_keys_to_agent", lambda *args, **kwargs: keys.append(args) or True)
    with TestClient(build_app(TOKEN)) as client:
        monkeypatch.setattr(tmux, "list_panes", lambda *args, **kwargs: panes)
        with monkeypatch.context() as race:
            race.setattr(DB, "mark", mark_after_turn_change)
            refused = client.post("/v1/agents/n1/stop", headers=AUTH, json={})
        assert refused.status_code == 200 and refused.json()["stopped"] is False
        assert switched and pending == {"replacement"}

        db.set_mark("n1", NATIVE_STOP_EVENT, "original")
        monkeypatch.setattr(tmux, "list_panes", change_turn)
        refused = client.post("/v1/agents/n1/stop", headers=AUTH, json={})
        assert refused.status_code == 200 and refused.json()["stopped"] is False
        assert pending == {"replacement"}

        monkeypatch.setattr(tmux, "list_panes", lambda *args, **kwargs: panes)
        monkeypatch.setattr(wake_event, "set_event", replace_at_signal)
        refused = client.post("/v1/agents/n1/stop", headers=AUTH, json={})
        assert refused.status_code == 200 and refused.json()["stopped"] is False
        assert pending == {"later"}

        monkeypatch.setattr(wake_event, "set_event", signal_turn)
        stopped = client.post("/v1/agents/n1/stop", headers=AUTH, json={})
        assert stopped.status_code == 200 and stopped.json()["stopped"] is True
        assert not pending and not keys


@pytest.fixture
def windows_stop_events(monkeypatch):
    if sys.platform != "win32":
        events = {}

        def create(name):
            events[name] = threading.Event()
            return name

        def set_event(name):
            event = events.get(name)
            if event is None:
                return False
            event.set()
            return True

        monkeypatch.setattr(wake_event, "create", create)
        monkeypatch.setattr(wake_event, "set_event", set_event)
        monkeypatch.setattr(wake_event, "wait", lambda name, seconds: events[name].wait(seconds))
        monkeypatch.setattr(wake_event, "close", events.pop)
        monkeypatch.setattr(paths, "windows", lambda: True)


@pytest.mark.variant("retiring an unrequested Windows Stop event must not interrupt its turn or the next turn")
def test_windows_runner_retires_the_turns_stop_event(db, monkeypatch, windows_stop_events):
    db.add_workspace(Workspace("ws", "/repo", "ws", "worktree", "ws", "main", "/repo", None, "ws", 1))
    db.add_agent(Agent("n1", "ws", "dev", "native", None, "handoff", "processing", "%3", None, 1.0))
    interrupted = threading.Event()
    raised = threading.Event()
    raise_signal = signal.raise_signal
    stop = Stop()
    set_mark = db.set_mark

    def publish_armed_turn(agent_id, kind, value):
        assert stop.running
        set_mark(agent_id, kind, value)

    def raise_and_notify(signum):
        raise_signal(signum)
        raised.set()

    monkeypatch.setattr(signal, "raise_signal", raise_and_notify)
    monkeypatch.setattr(db, "set_mark", publish_armed_turn)
    previous = signal.signal(signal.SIGINT, lambda *_: interrupted.set())
    try:
        with stop.agent_turn(db, "n1") as publish:
            publish()
            old = db.mark("n1", NATIVE_STOP_EVENT)
            assert old and wake_event.set_event(old)
            assert raised.wait(3) and interrupted.is_set()
        assert db.mark("n1", NATIVE_STOP_EVENT) is None

        interrupted.clear()
        with stop.agent_turn(db, "n1") as publish:
            publish()
            assert not wake_event.set_event(old)
        assert not interrupted.is_set()
    finally:
        signal.signal(signal.SIGINT, previous)


@pytest.mark.variant("a Stop delivered at publication still records the claimed input and returns the runner to idle")
def test_windows_stop_at_publication_accounts_for_the_claimed_input(db, monkeypatch, tmp_path, windows_stop_events):
    monkeypatch.setattr(tmux, "DIALECT", tmux.Psmux())
    monkeypatch.setattr(tmux, "current_server", lambda: None)
    db.add_workspace(Workspace("ws", str(tmp_path), "ws", "worktree", "ws", "main", str(tmp_path), None, "ws", 1))
    pane = "%300002"
    db.add_agent(Agent("n1", "ws", "dev", "native", None, "handoff", "processing", pane, None, 1.0))
    prompt = "Check the build"
    db.enqueue("n1", prompt, None)
    panes = tmux.PaneSnapshot(None)
    panes[pane] = True
    panes.tags[pane] = {tmux.AGENT_TAG: "n1"}
    monkeypatch.setattr(tmux, "list_panes", lambda *args, **kwargs: panes)
    monkeypatch.setattr(agents, "_profile_for", lambda *args: Profile(
        "dev", "", "native", "", api="openai", base_url="https://model.example/v1", model="tiny"))
    monkeypatch.setattr(runner.Client, "complete", lambda *args, **kwargs: pytest.fail("Stop reached the model"))

    set_mark = db.set_mark

    def publish_and_stop(agent_id, kind, value):
        set_mark(agent_id, kind, value)
        if kind == NATIVE_STOP_EVENT:
            assert db.get_agent(agent_id).status == "processing"
            # Deliver the route's signal at this exact point on the runner thread.
            with monkeypatch.context() as delivery:
                delivery.setattr(wake_event, "set_event", lambda name: name == value)
                assert stop_agent_turn(db, {"id": agent_id}, {})["stopped"] is True
            signal.raise_signal(signal.SIGINT)

    monkeypatch.setattr(db, "set_mark", publish_and_stop)
    previous = signal.getsignal(signal.SIGINT)
    try:
        assert runner.run_native(db, "n1", exit_when_idle=True) == 0
    finally:
        signal.signal(signal.SIGINT, previous)

    agent = db.get_agent("n1")
    assert agent.status == "idle" and db.pending_count("n1") == 0
    log = events.read(agent.transcript_path)["events"]
    assert [event["content"] for event in log if event["type"] == "turn_start"] == [prompt]
    assert [event["reason"] for event in log if event["type"] == "turn_end"] == ["stopped"]
