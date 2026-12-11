import pytest

from brindle import agents, chat, tmux, wake, workspaces
from brindle.service.dto import ChatMessageDTO
from git_snapshots import fast_host_tools, repo  # noqa: F401
from test_sessions import _NoClientTmux, add

REAL_SILENT = wake.silent       # conftest's typed_supervisors replaces it per test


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


@pytest.mark.parametrize("pause_written", [
    pytest.param(True, id="paused", marks=pytest.mark.variant(
        "PR 642 review: Stop records idle before the follow-up's first look, the order the kept-id test missed")),
    pytest.param(False, id="pause-unwritten", marks=pytest.mark.variant(
        "the update cut the pause short before it recorded 'paused': the kept pane keeps its busy status, "
        "and its CLI never stopped all the same")),
])
def test_kept_chat_one_item_per_turn_end_when_its_stop_lands_before_the_follow_up_looks(
        db, repo, monkeypatch, pause_written):
    # The resume keeps the chat's live pane ('unknown', or still 'processing' when the pause
    # never recorded itself), and its turn ends before the resume's follow-up first reads the
    # chat: the Stop releases the head and leaves the chat idle. The follow-up then finds an
    # idle chat at its prompt, typed into but not yet marked busy (UserPromptSubmit comes
    # later): that is the same turn end, so it types nothing more.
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
    if pause_written:
        db.set_status("chat", "paused")     # the pause recorded it, cut short before closing its pane
    recovery = lifecycle.Recovery()

    assert agents.settle_panes(db, [db.get_agent("chat")]) == {"chat"}     # the resume keeps its pane
    assert agents.kept_unread(db.get_agent("chat")) is pause_written
    agents.handle_hook(db, "chat", "stop", {"session_id": "sess-chat"})
    for argv in helpers:
        chat.on_turn_end(db, "chat", argv[-1])      # what the detached _chat-turn-end runs
    assert typed == ["FIRST"]

    lifecycle._after_prompt("chat", recovery).join(5)
    assert typed == ["FIRST"]
    assert [item.text for item in chat.queue_snapshot(db, "chat")] == ["SECOND"]


@pytest.mark.variant("the screen read, not the Stop hook, sees the kept chat's turn end: the same mail check "
                     "must hold on that path, which reverting the shared check would break")
def test_kept_chat_screen_read_turn_end_leaves_queued_chat_for_the_mail_turn_its_poke_starts(db, repo, monkeypatch):
    # A kept chat ('unknown') is read idle by its screen: the end of a turn no hook reported.
    # Mail waits for it too, and the read's flush only pokes its waiter (a person's chat is
    # never typed into), which wakes it with the mail. As on its Stop, the queued chat message
    # waits for the end of that turn rather than going in as it starts.
    root = workspaces.adopt_root(db, str(repo))
    monkeypatch.setattr(wake, "silent", REAL_SILENT)
    monkeypatch.setattr(tmux, "capture", lambda *a, **kw: "❯ \n? for shortcuts")
    monkeypatch.setattr(tmux, "pane_input", lambda *a, **kw: None)
    typed = []
    monkeypatch.setattr(tmux, "paste", lambda target, text, submit=True, **kw: typed.append(text))
    add(db, root, "chat", status="processing")
    db.update_agent("chat", tmux_window="%7", tmux_server=tmux.current_server())
    chat.enqueue(db, "chat", ChatMessageDTO(text="queued chat"))
    db.enqueue("chat", "a worker's report", None)
    wake.arm_poke("chat")
    db.set_status("chat", "unknown")

    assert agents.screen_status(db, db.get_agent("chat"), samples=2, gap=0) == "idle"     # read_kept's read
    assert wake.poke_path("chat").read_text()       # poked: its waiter takes the mail
    assert typed == []
    chat.on_turn_end(db, "chat", "turn-1")          # the woken turn's end
    assert typed == ["queued chat"]
