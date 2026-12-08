from dataclasses import replace

import pytest

from brindle import agents, chat, procs, providers, tmux, workspaces
from brindle.daemon import lifecycle, routes_actions
from brindle.service import sessions as service
from conftest import prompt_follow_ups_end_on_leaving
from git_snapshots import fast_host_tools, repo  # noqa: F401
from test_sessions import _NoClientTmux, add


def test_update_restores_the_open_session_with_its_live_worker_first(db, repo, monkeypatch):
    root = workspaces.adopt_root(db, str(repo))
    other = replace(root, id="other-workspace", name="other", tmux_session="other-session")
    db.add_workspace(other)
    server = _NoClientTmux()
    monkeypatch.setattr(tmux, "_tmux", server)
    monkeypatch.setattr(tmux, "agent_panes", lambda: [
        tmux.AgentPane(pane, row[f"#{{{tmux.AGENT_TAG}}}"], True, True)
        for pane, row in server.panes.items() if row[f"#{{{tmux.AGENT_TAG}}}"]
    ])
    monkeypatch.setattr(procs, "stop", lambda *a, **kw: 0)
    monkeypatch.setattr(service, "cull_detached", lambda: None)
    monkeypatch.setattr(lifecycle, "_after_prompt", lambda *a: None)
    monkeypatch.setattr(providers.ClaudeCode, "can_resume", staticmethod(lambda ref: True))
    launched = []

    def launch(db_, agent, ws, **kw):
        pane = server.open(ws.tmux_session, agent.id, (160, 50), agent=agent.id)
        db_.update_agent(agent.id, tmux_window=pane, tmux_server=tmux.current_server())
        db_.set_status(agent.id, "idle")
        launched.append(agent.id)

    monkeypatch.setattr(agents, "_launch", launch)
    # The open chat is older than the other session and has a worker at work.
    for aid, parent in (("open", None), ("worker", "open"), ("other", None)):
        ws = other if aid == "other" else root
        agent = add(db, ws, aid, mode="assign" if parent else "interactive",
                    parent=parent, status="processing")
        launch(db, agent, ws)
    db.set_status("worker", "processing")
    lifecycle.record_viewed("open")
    # A previous recovery left its attempt count behind, though the whole session
    # has since returned to work. An update must give that live session a fresh start.
    lifecycle._record_resume([{"id": "open", "server": tmux.current_server(),
                               "tries": lifecycle.RESUME_TRIES}])
    launched.clear()

    assert set(lifecycle.pause_for_exit()) == {"open", "other"}
    assert {db.get_agent(a).status for a in ("open", "worker", "other")} == {"paused"}
    assert set(lifecycle.resume_after_start()) == {"open", "other"}
    assert launched[0] == "open"
    assert set(launched) == {"open", "worker", "other"}
    assert all(db.get_agent(a).status != "paused" for a in launched)
    assert lifecycle._read_resume() is None


@pytest.mark.parametrize(("screen", "status"), [
    ("✻ Working…\n\n❯ \n  esc to interrupt", "processing"),
    pytest.param("❯ \n? for shortcuts", "idle", marks=pytest.mark.variant(
        "an idle chat has no turn end coming: its queue must go in at once, not wait for a Stop hook")),
    # The follow-up can't read the pane: the status stays 'unknown', and the turn's end releases the queue.
    (None, "unknown"),
])
def test_update_hand_over_cut_short_gives_the_live_chat_its_true_status_and_releases_its_queue(
        db, repo, monkeypatch, screen, status):
    # The old build's daemon recorded its sessions paused on its way out, but its windows'
    # close never finished (run 2 on Windows: no session.paused, its Claude Code went on with
    # its turn). The new daemon's reconcile kept the live pane and marked it 'unknown', which
    # nothing moved on: the resume's follow-up ignored it and so did the Stop hook's release,
    # so the message queued for the chat was never typed in.
    root = workspaces.adopt_root(db, str(repo))
    server = _NoClientTmux()
    monkeypatch.setattr(tmux, "_tmux", server)
    monkeypatch.setattr(tmux, "agent_panes", lambda: [
        tmux.AgentPane(pane, row[f"#{{{tmux.AGENT_TAG}}}"], True, True)
        for pane, row in server.panes.items() if row[f"#{{{tmux.AGENT_TAG}}}"]
    ])

    def capture(*a, **kw):
        if screen is None:
            raise tmux.TmuxError("can't read the pane")
        return screen

    monkeypatch.setattr(tmux, "capture", capture)
    if screen is None:
        monkeypatch.setattr(lifecycle, "RESUME_PROMPT_WAIT", 0.0)     # gives up reading at once
    monkeypatch.setattr(tmux, "pane_input", lambda *a, **kw: None)
    typed, helpers = [], []
    monkeypatch.setattr(tmux, "paste", lambda target, text, submit=True, **kw: typed.append((target, text)))
    monkeypatch.setattr(agents.processes, "detach", lambda argv, **kw: helpers.append(argv))
    monkeypatch.setattr(service, "cull_detached", lambda: None)
    launched = []
    monkeypatch.setattr(agents, "_launch", lambda db_, agent, ws, **kw: launched.append(agent.id))
    add(db, root, "chat", status="processing")
    pane = server.open(root.tmux_session, "chat", (160, 50), agent="chat")
    db.update_agent("chat", tmux_window=pane, tmux_server=tmux.current_server())
    routes_actions.chat_enqueue(db, {"id": "chat"}, {"text": "QUEUED-update"})

    def cut_short(db_, closings):
        raise tmux.TmuxError("the server stopped answering")

    monkeypatch.setattr(agents, "close_paused", cut_short)
    assert lifecycle.pause_for_exit() == []
    assert db.get_agent("chat").status == "paused"

    with prompt_follow_ups_end_on_leaving(monkeypatch) as follow_ups:
        assert lifecycle.resume_after_start() == ["chat"]
        for thread, _ in follow_ups:
            thread.join()
    assert launched == [] and pane in server.panes      # nothing restarted, the live pane left alone
    assert db.get_agent("chat").status == status
    if status != "idle":
        assert typed == []      # not into a turn under way: its end releases it
        agents.handle_hook(db, "chat", "stop", {"session_id": "sess-chat"})
        for argv in helpers:
            chat.on_turn_end(db, "chat", argv[-1])
    assert [text for _, text in typed] == ["QUEUED-update"]
    assert chat.queue_snapshot(db, "chat") == []
