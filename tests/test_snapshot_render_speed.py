"""The daemon's snapshot rendering took 0.7-2 s where the same database
rendered standalone in 0.1 s. It loaded the whole ``usage_cache`` table (a
row for every transcript ever summed: 10k+ on a long-lived install) to look
up the few transcripts its shown agents have. The sqlite module lets go of the
GIL at each row it steps through, and in the daemon, beside its busy sweep and
poll threads, getting it back each time turned a 15 ms load into seconds."""

import json
import sys
import time
from datetime import datetime, timezone

from brindle import git, status_cache, tmux, view
from brindle.db import Agent, Workspace


def _vm_steps(db, render) -> int:
    """How many SQLite VM instructions ``render`` runs on ``db``'s connection:
    a scan of a table runs some for each of its rows, a keyed lookup a fixed few."""
    steps = [0]

    def count() -> int:
        steps[0] += 1
        return 0

    db.conn.set_progress_handler(count, 1)
    try:
        render()
    finally:
        db.conn.set_progress_handler(None, 1)
    return steps[0]


def test_rendering_reads_no_usage_of_transcripts_it_does_not_show(db, tmp_path, monkeypatch):
    monkeypatch.setattr(tmux, "list_panes", lambda *a, **k: tmux.PaneSnapshot(None))
    monkeypatch.setattr(git, "base_ref", lambda path, base: base)
    monkeypatch.setattr(view, "warm_later", lambda pending: None)
    status_cache.clear()
    path = tmp_path / "one"
    (path / ".git" / "refs" / "heads").mkdir(parents=True)
    (path / ".git" / "HEAD").write_text("ref: refs/heads/feat\n")
    (path / ".git" / "refs" / "heads" / "feat").write_text("a" * 40 + "\n")
    (path / ".git" / "refs" / "heads" / "main").write_text("b" * 40 + "\n")
    ws = Workspace(id="ws-one", repo_root=str(tmp_path), name="one", kind="worktree", branch="feat",
                   base_branch="main", path=str(path), port_base=None, tmux_session="s",
                   created_at=time.time() - 3600)
    db.add_workspace(ws)
    transcript = tmp_path / "shown.jsonl"
    transcript.write_text(json.dumps({"type": "assistant", "message": {
        "id": "m1", "model": "claude-x", "usage": {"input_tokens": 1200, "output_tokens": 300}}}) + "\n")
    db.add_agent(Agent(id="ag-one", workspace_id=ws.id, profile="developer", provider="claude",
                       parent_id=None, mode="assign", status="done", tmux_window="", result="done",
                       created_at=time.time() - 3600, transcript_path=str(transcript)))

    # Closed workers the sidebar no longer shows, each with a transcript of its own.
    hidden = [str(tmp_path / f"closed-{i}.jsonl") for i in range(300)]
    for i, path in enumerate(hidden):
        db.add_agent(Agent(id=f"ag-closed-{i}", workspace_id=ws.id, profile="developer", provider="claude",
                           parent_id=None, mode="assign", status="done", tmux_window="", result="done",
                           created_at=time.time() - 7200, transcript_path=path))
        db.update_agent(f"ag-closed-{i}", dismissed_at=time.time() - 3600)

    def render():
        rows = view.snapshot(db, str(tmp_path), read_screens=False, known_git=view.KnownGit(db))
        [agent] = [a for w in rows for a in w["agents"]]
        assert agent["tokens"]     # the shown agent's usage is still read
        return rows

    render()        # its transcript summed and cached, as on every rendering after the first
    before = _vm_steps(db, render)
    with db.tx():
        db.conn.executemany(
            "INSERT INTO usage_cache (path, size, input_tokens, output_tokens, updated_at) VALUES (?, 1, 1, 1, 0)",
            [(str(tmp_path / f"gone-{i}.jsonl"),) for i in range(500)] + [(path,) for path in hidden])
    after = _vm_steps(db, render)

    # Transcripts no shown agent has (no agent's, or a hidden agent's) add nothing to the rendering's reads.
    assert after - before < 500, (before, after)
    status_cache.clear()


def _reads(db, render) -> tuple[int, int]:
    """(SQL statements, files opened and folders listed) that ``render`` runs."""
    statements, files = [], [0]

    def count(frame, event, arg) -> None:
        if event == "c_call" and arg.__name__ in ("open", "scandir", "listdir"):
            files[0] += 1

    db.conn.set_trace_callback(statements.append)
    sys.setprofile(count)
    try:
        render()
    finally:
        sys.setprofile(None)
        db.conn.set_trace_callback(None)
    return len(statements), files[0]


def test_rendering_many_sessions_reads_shared_files_once(db, tmp_path, monkeypatch):
    """~110 finished reviewers made a rendering take 2 s at the median: each one's row read the
    sign-in state, the entitlement and its profile again, listed every Codex folder since it
    began, and asked the database for its own usage and permission rows."""
    monkeypatch.setattr(tmux, "list_panes", lambda *a, **k: tmux.PaneSnapshot(None))
    monkeypatch.setattr(view, "warm_later", lambda pending: None)
    status_cache.clear()
    began = time.time() - 5 * 86400
    sessions = tmp_path / "codex-home" / "sessions"

    def rollout(name: str, cwd: str, at: float) -> None:
        day = sessions / time.strftime("%Y/%m/%d", time.localtime(at))
        day.mkdir(parents=True, exist_ok=True)
        lines = [{"type": "session_meta", "payload": {
                      "timestamp": datetime.fromtimestamp(at, timezone.utc).isoformat(), "cwd": cwd}},
                 {"type": "event_msg", "payload": {"type": "token_count", "info": {
                     "total_token_usage": {"input_tokens": 3000, "output_tokens": 100}}}}]
        (day / f"rollout-{name}.jsonl").write_text("".join(json.dumps(line) + "\n" for line in lines))

    for day in range(6):
        rollout(f"other-{day}", "/elsewhere", began + day * 86400)

    def finished(numbers) -> None:
        for i in numbers:
            path = tmp_path / f"pr-review-{i}"
            heads = path / ".git" / "refs" / "heads"
            heads.mkdir(parents=True)
            (path / ".git" / "HEAD").write_text("ref: refs/heads/feat\n")
            (heads / "feat").write_text("a" * 40 + "\n")
            (heads / "main").write_text("b" * 40 + "\n")
            db.add_workspace(Workspace(id=f"ws-{i}", repo_root=str(tmp_path), name=path.name, kind="worktree",
                                       branch="feat", base_branch="main", path=str(path), port_base=None,
                                       tmux_session="s", created_at=began))
            codex = i % 2 == 0
            if codex:
                rollout(f"own-{i}", str(path), began + 60)
            # Paused with no report: its state still asks for a pending permission.
            db.add_agent(Agent(id=f"ag-{i}", workspace_id=f"ws-{i}", profile="reviewer",
                               provider="codex" if codex else "claude", parent_id=None, mode="review",
                               status="paused", tmux_window="", result=None, created_at=began))

    def render():
        rows = view.snapshot(db, str(tmp_path), read_screens=False, known_git=view.KnownGit(db))
        agents = [a for w in rows for a in w["agents"]]
        assert all(a.get("tokens") for a in agents if a["provider"] == "codex")   # its own rollout is found
        return agents

    finished(range(4))
    assert len(render()) == 4     # rollouts summed and cached, as on every rendering after the first
    queries, files = _reads(db, render)
    finished(range(4, 24))
    assert len(render()) == 24
    more_queries, more_files = _reads(db, render)

    assert more_queries == queries
    # Each workspace's own git files (.git's HEAD and refs) are still looked at, and nothing else.
    assert more_files - files <= 20 * 6, (files, more_files)
    status_cache.clear()
