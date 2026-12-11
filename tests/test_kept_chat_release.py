import pytest

from brindle import agents, chat, tmux, workspaces
from brindle.service.dto import ChatMessageDTO
from git_snapshots import fast_host_tools, repo  # noqa: F401
from test_sessions import _NoClientTmux, add


@pytest.mark.parametrize(("provider", "event", "payload", "screen"), [
    pytest.param("claude", "stop", {"session_id": "sess-chat"}, "❯ \n? for shortcuts", id="claude-stop",
                 marks=pytest.mark.variant("Claude's Stop names its session, not its turn: its id must be the "
                                           "kept turn's, or the Stop and the screen read both release")),
    # Codex's turn-complete names its own turn: the kept turn's id must still win over it.
    pytest.param("codex", "codex-notify", {"type": "agent-turn-complete", "turn-id": "t1", "thread-id": "th"},
                 "› \n  100% context left", id="codex-turn-complete", marks=pytest.mark.variant(
                     "Codex's turn id must not take precedence over the kept turn's, or both release")),
])
def test_kept_chat_turn_end_releases_one_queued_message_from_hook_and_screen_read(
        db, repo, monkeypatch, provider, event, payload, screen):
    # A chat a daemon's recovery kept running ('unknown') ends its turn while the resume's
    # follow-up is reading its screen. Its Stop hook releases the queue's head; the reader,
    # holding the 'unknown' it read before the hook, then reads the idle prompt too and
    # releases under its own turn id. Both are the end of one turn: one item goes in, and the
    # second waits for the turn the first one starts.
    root = workspaces.adopt_root(db, str(repo))
    server = _NoClientTmux()
    monkeypatch.setattr(tmux, "_tmux", server)
    monkeypatch.setattr(tmux, "capture", lambda *a, **kw: screen)
    monkeypatch.setattr(tmux, "pane_input", lambda *a, **kw: None)
    typed, helpers = [], []
    monkeypatch.setattr(tmux, "paste", lambda target, text, submit=True, **kw: typed.append(text))
    monkeypatch.setattr(agents.processes, "detach", lambda argv, **kw: helpers.append(argv))
    add(db, root, "chat", status="processing")
    db.conn.execute("UPDATE agents SET provider = ? WHERE id = 'chat'", (provider,))
    pane = server.open(root.tmux_session, "chat", (160, 50), agent="chat")
    db.update_agent("chat", tmux_window=pane, tmux_server=tmux.current_server())
    for text in ("FIRST", "SECOND"):
        chat.enqueue(db, "chat", ChatMessageDTO(text=text))
    db.set_status("chat", "unknown")
    reading = db.get_agent("chat")      # the follow-up's read of it, before the hook
    assert agents.kept_unread(reading)

    agents.handle_hook(db, "chat", event, payload)
    for argv in helpers:
        chat.on_turn_end(db, "chat", argv[-1])      # what the detached _chat-turn-end runs
    assert typed == ["FIRST"]

    agents.screen_status(db, reading, samples=2, gap=0)     # read_kept's two-sample read
    chat.on_turn_end(db, "chat", agents.kept_turn(reading))     # the follow-up's own release
    assert typed == ["FIRST"]
    assert [item.text for item in chat.queue_snapshot(db, "chat")] == ["SECOND"]


@pytest.mark.variant("PR 642 review: Stop records idle before the follow-up's first look, the order the "
                     "kept-id test missed")
def test_kept_chat_one_item_per_turn_end_when_its_stop_lands_before_the_follow_up_looks(db, repo, monkeypatch):
    # The resume keeps the chat's live pane ('unknown'), and its turn ends before the resume's
    # follow-up first reads the chat: the Stop releases the head under the kept turn's id and
    # leaves the chat idle. The follow-up then finds an idle chat at its prompt, typed into
    # but not yet marked busy (UserPromptSubmit comes later): that is the same turn end, so
    # it types nothing more.
    from brindle.daemon import lifecycle

    root = workspaces.adopt_root(db, str(repo))
    monkeypatch.setattr(tmux, "capture", lambda *a, **kw: "❯ \n? for shortcuts")
    monkeypatch.setattr(tmux, "pane_input", lambda *a, **kw: None)
    typed, helpers = [], []
    monkeypatch.setattr(tmux, "paste", lambda target, text, submit=True, **kw: typed.append(text))
    monkeypatch.setattr(agents.processes, "detach", lambda argv, **kw: helpers.append(argv))
    add(db, root, "chat", status="processing")
    db.update_agent("chat", tmux_window="%7", tmux_server=tmux.current_server())
    monkeypatch.setattr(tmux, "agent_panes", lambda: [tmux.AgentPane("%7", "chat", True, True)])
    for text in ("FIRST", "SECOND"):
        chat.enqueue(db, "chat", ChatMessageDTO(text=text))
    db.set_status("chat", "paused")     # the pause recorded it, cut short before closing its pane
    recovery = lifecycle.Recovery()

    assert agents.settle_panes(db, [db.get_agent("chat")]) == {"chat"}     # the resume keeps its pane
    assert agents.kept_unread(db.get_agent("chat"))
    agents.handle_hook(db, "chat", "stop", {"session_id": "sess-chat"})
    for argv in helpers:
        chat.on_turn_end(db, "chat", argv[-1])      # what the detached _chat-turn-end runs
    assert typed == ["FIRST"]

    lifecycle._after_prompt("chat", recovery).join(5)
    assert typed == ["FIRST"]
    assert [item.text for item in chat.queue_snapshot(db, "chat")] == ["SECOND"]
