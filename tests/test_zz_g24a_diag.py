"""TEMPORARY diagnostics for group g24a on the Windows runner; removed before the branch is reported."""

import logging
import uuid

import pytest
import test_session_sync as T
from test_session_sync import sync_resolver_session, told  # noqa: F401 (fixtures)

from brindle import session_sync, tmux
from brindle.service import inbox


def _spy(monkeypatch, mod, name, calls):
    real = getattr(mod, name)

    def wrapper(*a, **k):
        try:
            got = real(*a, **k)
        except BaseException as e:
            calls.append(f"{name} raised {e!r}"[:400])
            raise
        calls.append(f"{name} -> {got!r}"[:400])
        return got

    monkeypatch.setattr(mod, name, wrapper)


def _report(calls, caplog):
    fmt = logging.Formatter()
    logs = [f"{r.name}: {r.getMessage()} {fmt.formatException(r.exc_info) if r.exc_info else ''}"
            for r in caplog.records]
    pytest.fail("\n".join(["CALLS:", *calls, "LOGS:", *logs]))


def test_diag_idle(db, told, monkeypatch, caplog):  # noqa: F811
    caplog.set_level(logging.DEBUG)
    calls = []
    for n in ("sync", "_quiet", "_refs", "_land_merged_prs", "_awaiting_landing", "_sync_locked", "supervisors"):
        _spy(monkeypatch, session_sync, n, calls)
    try:
        T.test_idle_sync_worker_goes_live_before_merge(db, told, monkeypatch)
        calls.append("test passed")
    except BaseException as e:
        calls.append(f"test: {e!r}"[:400])
    _report(calls, caplog)


def test_diag_resolver(db, sync_resolver_session, monkeypatch, caplog):  # noqa: F811
    caplog.set_level(logging.DEBUG)
    calls = []
    for n in ("needs_you", "conflict", "_resolving"):
        _spy(monkeypatch, session_sync, n, calls)
    try:
        T.test_sync_resolver_inbox_after_failure(db, sync_resolver_session, monkeypatch)
        calls.append("test passed")
    except BaseException as e:
        calls.append(f"test: {e!r}"[:400])
        ws = sync_resolver_session
        calls.append(repr(inbox.items(db, ws.repo_root, panes={}))[:1500])
        calls.append(repr([dict(r) for r in db.conn.execute("SELECT * FROM agents")])[:1500])
    _report(calls, caplog)


def test_diag_psmux_next_pane(tmp_path):
    name = f"diag-{uuid.uuid4().hex[:6]}"
    tmux.ensure_session(name, str(tmp_path), {})
    out = []
    try:
        chat = tmux.new_window(name, "chat", str(tmp_path), ["ping", "-n", "60", "127.0.0.1"], {})
        side = tmux.split_left(chat, str(tmp_path), ["ping", "-n", "60", "127.0.0.1"], {})
        window = tmux.pane_window(side)
        out.append(f"chat={chat} side={side} window={window}")

        def active():
            return tmux._tmux("display-message", "-p", "-t", window, "#{pane_id}", check=False).stdout.strip()

        out.append(tmux._tmux("list-panes", "-t", window, "-F", "#{pane_id} #{pane_index} #{pane_active}",
                              check=False).stdout)
        for target in (f"{window}.+", f"{window}.{{next}}", chat):
            tmux._tmux("select-pane", "-t", side, check=False)
            r = tmux._tmux("select-pane", "-t", target, check=False)
            out.append(f"select-pane -t {target}: rc={r.returncode} err={r.stderr.strip()!r} active={active()}")
    finally:
        tmux.kill_session(name)
    pytest.fail("\n".join(out))
