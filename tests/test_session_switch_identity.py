"""A manual switch retains the source supervisor's company boundary."""

from types import SimpleNamespace

import pytest

from brindle import agents, session_switch, sessions, signin_pause
from test_provider_switch import NOW, _session, world  # noqa: F401 - provider fakes
from test_session_switch import launch


@pytest.mark.parametrize("phase", [
    pytest.param("pause", marks=pytest.mark.variant(
        "On the first switch, a sign-in change during pause must block staging even with a warm identity cache")),
    "replay",
])
def test_switch_requires_source_identity(db, repo, world, monkeypatch, phase):
    ws = _session(db, repo)
    owner = "company-a"
    signed_in = owner
    monkeypatch.setattr(signin_pause, "recorded_identity", lambda aid: owner if aid == "root" else None)
    monkeypatch.setattr(signin_pause, "check", lambda provider, *, cache:
                        (SimpleNamespace(kind="ok", ident=owner if cache else signed_in), None))
    monkeypatch.setattr(agents, "model_problem", lambda *args, **kwargs: None)
    monkeypatch.setattr("brindle.procs.stop", lambda *args, **kwargs: None)
    real_launch = agents._launch
    monkeypatch.setattr(agents, "_launch", launch)
    if phase == "pause":
        pause = agents.pause

        def pause_then_change(db, root_id):
            nonlocal signed_in
            pause(db, root_id)
            signed_in = "company-b"

        monkeypatch.setattr(agents, "pause", pause_then_change)
    else:
        def unavailable(*args, **kwargs):
            raise agents.AgentError("provider unavailable")

        with monkeypatch.context() as m:
            m.setattr(agents, "_launch", unavailable)
            with pytest.raises(agents.AgentError):
                session_switch.switch(db, "root", "codex", NOW)
        [successor] = [a for a in db.list_agents(ws.id) if a.id != "root"]
        signed_in = "company-b"
        monkeypatch.setattr(signin_pause, "recorded_identity", lambda aid: None)

    with pytest.raises(agents.AgentError):
        session_switch.switch(db, "root", "codex", NOW)
    if phase == "pause":
        assert [a.id for a in db.list_agents(ws.id)] == ["root"]
    else:
        assert db.get_agent(successor.id).status == "paused"
        with monkeypatch.context() as m:
            m.setattr(agents, "_launch", real_launch)
            m.setattr(agents, "_gate_commit", lambda *_: pytest.fail("unauthorized prompt release"))
            with pytest.raises(agents.AgentError):
                agents.resume(db, successor.id)
        signed_in = owner
        assert session_switch.switch(db, "root", "codex", NOW)["root_id"] == successor.id


def test_owner_can_hand_over_after_failed_pause(db, repo, world, monkeypatch):
    ws = _session(db, repo)
    owner = "company-a"
    signed_in = owner
    monkeypatch.setattr(signin_pause, "recorded_identity", lambda aid: owner if aid == "root" else None)
    monkeypatch.setattr(signin_pause, "check", lambda provider, *, cache:
                        (SimpleNamespace(kind="ok", ident=owner if cache else signed_in), None))

    def failed_pause(db, root_id):
        raise agents.AgentError("could not pause")

    with monkeypatch.context() as m:
        m.setattr(agents, "pause", failed_pause)
        with pytest.raises(agents.AgentError):
            session_switch.switch(db, "root", "codex", NOW)
    assert db.get_agent("root").status == "running"
    monkeypatch.setattr(signin_pause, "recorded_identity", lambda aid: None)
    signed_in = "company-b"
    with pytest.raises(agents.AgentError):
        sessions.handover_to(db, "root", ws, provider="codex")
    assert [a.id for a in db.list_agents(ws.id)] == ["root"]
    signed_in = owner
    _session(db, repo, provider="codex", root_id="live")
    monkeypatch.setattr(sessions, "_live_supervisor", lambda *args: db.get_agent("live"))
    monkeypatch.setattr(agents, "model_problem", lambda *args, **kwargs: None)
    monkeypatch.setattr("brindle.procs.stop", lambda *args, **kwargs: None)

    def change_identity(*args, **kwargs):
        nonlocal signed_in
        signed_in = "company-b"
        return []

    with monkeypatch.context() as m:
        m.setattr(agents, "launch_blockers", change_identity)
        m.setattr(sessions, "_repoint_orphaned_tasks", change_identity)
        m.setattr(agents, "_gate_commit", lambda *_: pytest.fail("released the successor prompt"))
        m.setattr(agents, "send_message", lambda *args: pytest.fail("released the live handover prompt"))
        with pytest.raises(agents.AgentError):
            sessions.handover_to(db, "root", ws, provider="codex")
    assert signed_in == "company-b"
    assert db.mark("root", sessions.TRANSFERRED_TO) is None
    assert not db.conn.execute("SELECT 1 FROM inbox WHERE agent_id='live'").fetchone()
    assert {a.id for a in db.list_agents(ws.id)} == {"root", "live"}

    signed_in = owner
    monkeypatch.setattr(agents, "_launch", launch)
    note = "Continue the pending review"
    successor = sessions.handover_to(db, "root", ws, note, provider="codex").agent
    assert successor.id != "live"
    assert note in db.get_agent(successor.id).task
    assert db.get_agent(successor.id).status == "processing"
    assert db.mark("root", sessions.TRANSFERRED_TO) == successor.id
    assert db.get_agent("root").status == "paused"
    assert not db.conn.execute("SELECT 1 FROM session_switches WHERE root_id='root'").fetchone()
    with pytest.raises(agents.AgentError):
        sessions.handover_to(db, "root", ws, provider="codex")
    assert {a.id for a in db.list_agents(ws.id)} == {"root", "live", successor.id}
