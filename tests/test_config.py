from __future__ import annotations

import pytest

from conftest import sh

from brindle import config, spawn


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
    import fcntl
    import json
    import multiprocessing

    import config_lock_procs

    path = config.user_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"active_ping": True}))
    ctx = multiprocessing.get_context("spawn")
    have_read, go, done = ctx.Event(), ctx.Event(), ctx.Event()
    other = ctx.Process(target=config_lock_procs.stale_setting_write, args=(have_read, go, done))
    real_flock = fcntl.flock

    def flock(fd, op):
        # This process found the other holding the file: let it finish its write.
        try:
            real_flock(fd, op | fcntl.LOCK_NB)
        except BlockingIOError:
            go.set()
            real_flock(fd, op)

    monkeypatch.setattr(fcntl, "flock", flock)
    other.start()
    try:
        assert have_read.wait(30), "the other process never read the settings"
        config.update_user("active_ping", lambda _: False, opt_out=True)
    finally:
        go.set()
        other.join(30)
    assert done.is_set() and other.exitcode == 0
    assert json.loads(path.read_text()) == {"active_ping": False, "visuals": "on"}


def test_an_opt_out_never_waits_for_good_on_a_held_settings_lock(brindle_home, monkeypatch):
    """Re-review, minor 2 (p_lock_hold.py, l1_lock.py): a writer that holds
    the settings lock and stops between its read and its write (Ctrl-Z) held
    an opt-out up for as long as it stayed stopped. The opt-out waits
    FILE_LOCK_WAIT, then is written, and the stopped writer, once resumed,
    reads the file again rather than replacing the opt-out with its copy."""
    import json
    import threading

    path = config.user_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"active_ping": True}))
    monkeypatch.setattr(config, "FILE_LOCK_WAIT", 0.05)
    have_read, resume, reads = threading.Event(), threading.Event(), []

    def stopped_writer(data):
        reads.append(dict(data))
        data["visuals"] = "on"
        if len(reads) == 1:
            have_read.set()
            resume.wait(30)     # stopped, holding the lock, its read in hand

    holder = threading.Thread(target=config._change_json, args=(path, stopped_writer),
                              kwargs={"lock": threading.Lock()}, daemon=True)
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
