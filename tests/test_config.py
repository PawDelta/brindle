from __future__ import annotations

import json

import pytest

from conftest import sh

from brindle import config, spawn


def test_setup_deps_review_runs_checks_sol_builds_off_by_default_and_brindle_next_enables(tmp_path, brindle_home):
    settings = ("setup_deps", "review_runs_checks", "sol_builds")
    cfg = config.load_repo_config(tmp_path)
    assert all(getattr(cfg, name) is False for name in settings)

    path = tmp_path / ".brindle" / "config.json"
    path.parent.mkdir()
    for enabled in settings:
        path.write_text(json.dumps({enabled: True}))
        cfg = config.load_repo_config(tmp_path)
        assert all(getattr(cfg, name) is (name == enabled) for name in settings)

    path.write_text(json.dumps({"brindle_next": True, **dict.fromkeys(settings, False)}))
    cfg = config.load_repo_config(tmp_path)
    assert all(getattr(cfg, name) is True for name in settings)


def _count_shows(monkeypatch) -> list[list[str]]:
    shows: list[list[str]] = []
    real = spawn.read

    def counting(argv, **kw):
        if argv[:2] == ["git", "show"]:
            shows.append(argv)
        return real(argv, **kw)

    monkeypatch.setattr(spawn, "read", counting)
    return shows


@pytest.mark.variant("a race: a reader during forget_user's write, which ended MCP connections in 0.6.3")
def test_forget_user_never_shows_a_reader_half_a_config(monkeypatch):
    """Every MCP server reads ~/.brindle/config.json every few seconds. A
    truncate-then-write in forget_user let one read an empty file, which
    raised in the server's visuals watch. A reader looking while the file is
    being written must see the old file whole."""
    import io
    import json

    path = config.user_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"keep": 1, "stale": 2}))
    real_open, seen = io.open, []

    def open_watched(file, mode="r", *args, **kwargs):
        f = real_open(file, mode, *args, **kwargs)
        if "w" in mode:     # a write has begun: what does a reader see now?
            seen.append(path.read_text())
        return f

    monkeypatch.setattr(io, "open", open_watched)
    assert config.forget_user("stale")
    monkeypatch.undo()
    assert [json.loads(text) for text in seen] == [{"keep": 1, "stale": 2}]
    assert json.loads(path.read_text()) == {"keep": 1}


@pytest.mark.slow("spawns a second process that holds the settings file between its read and its write")
def test_an_opt_out_survives_another_process_saving_a_stale_copy(brindle_home, monkeypatch):
    """Final privacy review, finding 1 (probes/p5_lost_optout.py): another
    process (the daemon saving a theme) read config.json, then this one wrote
    ``active_ping: false``, then the other replaced the file with its copy,
    and the ping came back on. Every process's writer lock keeps both."""
    import json
    import multiprocessing

    import config_lock_procs
    from brindle import filelock

    path = config.user_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"active_ping": True}))
    ctx = multiprocessing.get_context("spawn")
    have_read, go, done = ctx.Event(), ctx.Event(), ctx.Event()
    other = ctx.Process(target=config_lock_procs.stale_setting_write, args=(have_read, go, done))
    real_acquire = filelock.acquire

    def acquire(file, *, shared=False, blocking=True):
        # This process found the other holding the file: let it finish its write.
        try:
            real_acquire(file, shared=shared, blocking=False)
        except BlockingIOError:
            go.set()
            real_acquire(file, shared=shared, blocking=blocking)

    monkeypatch.setattr(filelock, "acquire", acquire)
    other.start()
    try:
        assert have_read.wait(30), "the other process never read the settings"
        config.update_user("active_ping", lambda _: False, opt_out=True)
    finally:
        go.set()
        other.join(30)
    assert done.is_set() and other.exitcode == 0
    assert json.loads(path.read_text()) == {"active_ping": False, "visuals": "on"}


@pytest.mark.parametrize("reader", [
    "closes the file a moment later",
    pytest.param("keeps it open", marks=pytest.mark.variant(
        "a reader that never lets go must not hold the write up for good, nor cost the file")),
])
def test_a_setting_is_written_on_windows_while_a_reader_has_the_file_open(brindle_home, monkeypatch, reader):
    """PUT /v1/app/theme failed with WinError 5: Windows refuses to replace
    a file someone has open, and readers of config.json open it all the time.
    The replace waits for the reader by the clock, and when it gives up the
    file is as it was, with no temp file left."""
    import json
    import os
    from pathlib import Path

    path = config.user_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"theme": "light"}))
    monkeypatch.setattr(config.pidctl, "WINDOWS", True)
    if reader == "keeps it open":
        monkeypatch.setattr(config, "REPLACE_WAIT", 0.0)
    opened, real_replace = [open(path, encoding="utf-8")], os.replace

    def replace(src, dst):      # as Windows does it
        if Path(dst) == path and opened:
            if reader == "closes the file a moment later":
                opened.pop().close()
            raise PermissionError(13, "Access is denied", str(dst))
        return real_replace(src, dst)

    monkeypatch.setattr(config.os, "replace", replace)
    try:
        if reader == "keeps it open":
            with pytest.raises(PermissionError):
                config.set_user("theme", "dark")
        else:
            config.set_user("theme", "dark")
    finally:
        for f in opened:
            f.close()
    assert json.loads(path.read_text())["theme"] == ("dark" if reader == "closes the file a moment later" else "light")
    assert [p.name for p in path.parent.iterdir() if p.name.endswith(".tmp")] == []


@pytest.mark.parametrize("stopped", [
    "between its read and its write",
    # Re-review 2, blocker 1: the opt-out must not depend on either lock.
    pytest.param("right before its replace", marks=pytest.mark.variant(
        "another process's writer resumed past its last check and replaced the opt-out with its stale copy")),
    pytest.param("in this process", marks=pytest.mark.variant(
        "a writer of this process holding the in-process lock held an opt-out up for good")),
])
def test_an_opt_out_never_waits_for_good_on_a_held_settings_lock(brindle_home, monkeypatch, stopped):
    """Re-review, minor 2 (p_lock_hold.py, l1_lock.py): a writer that holds
    the settings lock and stops (Ctrl-Z) held an opt-out up for as long as
    it stayed stopped. The opt-out goes within FILE_LOCK_WAIT and is kept in
    a file of its own, so it stands however the stopped writer ends: one
    stopped between its read and its write reads the file again; one past
    that (right before os.replace), or one in this process holding its
    writer lock, writes its stale copy, and every read still says off."""
    import json
    import os
    import threading
    from pathlib import Path

    path = config.user_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"active_ping": True}))
    monkeypatch.setattr(config, "FILE_LOCK_WAIT", 0.05)
    have_read, resume, reads = threading.Event(), threading.Event(), []

    def stop():
        have_read.set()
        resume.wait(30)     # stopped, holding the lock, its read in hand

    def stopped_writer(data):
        reads.append(dict(data))
        data["visuals"] = "on"
        if len(reads) == 1 and stopped == "between its read and its write":
            stop()

    if stopped == "in this process":
        holder = threading.Thread(target=config.update_user, args=("visuals", lambda _: stop() or "on"),
                                  daemon=True)
    else:
        holder = threading.Thread(target=config._change_json, args=(path, stopped_writer),
                                  kwargs={"lock": threading.Lock()}, daemon=True)
    if stopped == "right before its replace":
        replace = os.replace

        def replace_after_stopping(src, dst, **kwargs):
            if threading.current_thread() is holder and Path(dst) == path:
                stop()
            return replace(src, dst, **kwargs)

        monkeypatch.setattr(os, "replace", replace_after_stopping)
    holder.start()
    assert have_read.wait(30)
    opt_out = threading.Thread(target=config.update_user, args=("active_ping", lambda _: False),
                               kwargs={"opt_out": True}, daemon=True)
    opt_out.start()
    opt_out.join(5)
    stuck = opt_out.is_alive()
    resume.set()
    holder.join(30)
    assert not stuck, "the opt-out waited on the held settings lock"
    assert (config.user_settings()["active_ping"], config.active_ping_setting()) == (False, False)
    if stopped == "between its read and its write":
        assert json.loads(path.read_text()) == {"active_ping": False, "visuals": "on"}
        assert reads[-1] == {"active_ping": False}


@pytest.mark.variant("the only assertion that repeated reads of one commit run `git show` once; other tests run these lines without counting git calls")
def test_branch_config_read_is_cached(tmp_path, monkeypatch):
    sh("git init -q -b main && git config user.email a@b.c && git config user.name n", tmp_path)
    (tmp_path / ".brindle").mkdir()
    cfg = tmp_path / ".brindle" / "config.json"
    cfg.write_text('{"checks": ["one"]}')
    sh("git add -f .brindle/config.json && git commit -qm one", tmp_path)
    shows = _count_shows(monkeypatch)

    assert config._read_shared(tmp_path, "main") == {"checks": ["one"]}
    assert config._read_shared(tmp_path, "main") == {"checks": ["one"]}
    assert len(shows) == 1

    cfg.write_text('{"checks": ["two"]}')
    sh("git commit -qam two", tmp_path)
    assert config._read_shared(tmp_path, "main") == {"checks": ["two"]}
    assert len(shows) == 2
