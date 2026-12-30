"""Starting Ollama for the native profiles when brindle opens (brindle.native.serve)."""

from __future__ import annotations

from pathlib import Path

import pytest

from brindle.config import RepoConfig
from brindle.native import serve


def _profile(root: Path, name: str, base_url: str, model: str = "qwen3-coder:30b",
             context_tokens: str = "32k") -> None:
    (root / ".brindle" / "agents").mkdir(parents=True, exist_ok=True)
    (root / ".brindle" / "agents" / f"{name}.md").write_text(
        f"---\nname: {name}\ndescription: d\nprovider: native\napi: openai\n"
        f"base_url: {base_url}\nmodel: {model}\ncontext_tokens: {context_tokens}\n---\nbody\n"
    )


@pytest.fixture
def repo(tmp_path, monkeypatch):
    monkeypatch.setenv("BRINDLE_HOME", str(tmp_path / "home"))
    monkeypatch.delenv("OLLAMA_CONTEXT_LENGTH", raising=False)
    monkeypatch.delenv("OLLAMA_HOST", raising=False)
    root = tmp_path / "proj"
    root.mkdir()
    return root


@pytest.fixture
def fake_ollama(monkeypatch):
    """`ollama` on PATH, nothing reachable, and a Popen that records instead of
    spawning. Yields the recorder; tests flip `up` to make the server answer."""
    state = {"popen": [], "warmed": [], "up": False}

    def probe(endpoint, timeout=3.0):
        return (True, f"reachable; {endpoint.model} is available") if state["up"] else (False, "not reachable")

    class FakePopen:
        pid = 4242
        stdin = stdout = stderr = None     # as a real Popen with no pipes (spawn.start reads stdin on Windows)

        def __init__(self, argv, env=None, **kw):
            state["popen"].append((argv, env))
            state["up"] = True  # the server comes up as soon as it's started

    monkeypatch.setattr("brindle.native.runner.probe", probe)
    monkeypatch.setattr(serve.shutil, "which", lambda name: "/opt/homebrew/bin/ollama" if name == "ollama" else None)
    monkeypatch.setattr(serve.subprocess, "Popen", FakePopen)
    # Popen is patched process-wide, so knowledge.repo_key's `git config` would hit FakePopen.
    monkeypatch.setattr("brindle.knowledge.repo_key", lambda root: str(root))
    monkeypatch.setattr(serve, "warm", lambda server, model, timeout=0: state["warmed"].append((server.host, model)) or True)
    monkeypatch.setattr(serve.time, "sleep", lambda s: None)
    monkeypatch.setattr("brindle.procs.birth_of", lambda pid, **kw: "born" if pid == FakePopen.pid else None)
    return state






# -- Stopping the server brindle started once no session uses it.

SERVE = "import subprocess, sys, time; subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']); time.sleep(60)"


@pytest.fixture
def fake_serve():
    """A process whose command line reads like `ollama serve`, leading its own
    process group with a child standing in for the model runner. The machine's
    process list stays faked (conftest's process_table): telling and stopping
    the server brindle started reads that one process, never the list."""
    import subprocess
    import sys
    import time

    from brindle import pidctl

    started = []

    def launch():
        p = subprocess.Popen([sys.executable, "-c", SERVE, "ollama", "serve"], start_new_session=True)
        started.append(p)
        # Until the child execs, ps shows the parent's command line (Linux
        # especially), and brindle rightly won't stop a process that isn't ollama.
        deadline = time.monotonic() + 5
        while not serve._is_ollama_serve(p.pid) and time.monotonic() < deadline:
            time.sleep(0.05)
        return p

    yield launch
    for p in started:
        try:
            pidctl.kill_tree(p.pid)
        except ProcessLookupError:
            pass


def _group_gone(pgid: int, timeout: float = 5.0) -> bool:
    import subprocess
    import time

    from brindle import pidctl

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pidctl.WINDOWS:
            # No process group there: the server's tree, as the server and what it started
            # (a child keeps its parent's id after the parent ends), from Windows' own snapshot.
            parents = pidctl._windows_parents(pidctl._kernel32())
            if not any(pid == pgid or ppid == pgid for pid, ppid in parents.items()):
                return True
        else:
            out = subprocess.run(["ps", "-A", "-o", "pgid=,stat="], capture_output=True, text=True).stdout
            if not any(line.split()[0] == str(pgid) and not line.split()[1].startswith("Z")
                       for line in out.splitlines() if line.strip()):
                return True
        time.sleep(0.1)
    return False


def test_stop_unused_stops_the_server_and_its_runner_when_no_session_uses_it(db, monkeypatch, fake_serve):
    p = fake_serve()
    serve.record_started("http://localhost:11434", p.pid)
    monkeypatch.setattr(serve, "hosts_in_use", lambda db: set())
    lines = serve.stop_unused(db, grace=2.0)
    assert len(lines) == 1 and f"pid {p.pid}" in lines[0]
    p.wait(timeout=5)
    assert _group_gone(p.pid)
    assert serve.started_servers() == {}
    assert not serve.pids_path().exists()


def test_stop_unused_on_windows_stops_the_server_when_the_process_list_does_not_answer(db, monkeypatch):
    # CI run 48308559836: PowerShell's list of every process (procs.windows_table) didn't answer in
    # 30 s on a loaded runner, so the server brindle started could never be told, nor stopped. Windows'
    # own calls for that one process tell it by its command line and birth, and end it and its runners.
    from brindle import pidctl, procs

    began = 134_000_000_000_000_000     # Windows' ticks
    monkeypatch.setattr(pidctl, "WINDOWS", True)
    monkeypatch.setattr(pidctl, "windows_began", lambda pid: began)
    monkeypatch.setattr(pidctl, "windows_command_line",
                        lambda pid: (began, '"C:\\Ollama\\ollama.exe" serve'), raising=False)

    def unlisted():
        raise procs.Unlisted("Windows' process list can't be read: timed out after 30.0 seconds")

    monkeypatch.setattr(procs, "windows_table", unlisted)
    monkeypatch.setattr(procs, "table", unlisted)
    ended = []
    monkeypatch.setattr(pidctl, "windows_end",
                        lambda owned, listed=None, without=frozenset(): ended.append((owned, listed)) or 2)
    serve.record_started("http://localhost:11434", 4242)
    monkeypatch.setattr(serve, "hosts_in_use", lambda db: set())
    assert len(serve.stop_unused(db)) == 1
    # By its birth (microseconds, as birth_of records it), with all it has started.
    assert ended == [({4242: began // 10}, ())]
    assert serve.started_servers() == {}


@pytest.mark.parametrize("is_ollama", [
    True,
    pytest.param(False, marks=pytest.mark.variant("cancellation: a request ending during a negative process probe must preserve the server and record")),
])
def test_stop_unused_stops_nothing_once_its_request_stopped_after_the_probe(db, monkeypatch, fake_serve,
                                                                            is_ollama):
    # POST pause_session reaches stop_unused: an app that left after the ps probe
    # answered (yes, or no longer ollama) gets busy, with the server and its record untouched.
    from brindle import spawn

    p = fake_serve()
    serve.record_started("http://localhost:11434", p.pid)
    monkeypatch.setattr(serve, "hosts_in_use", lambda db: set())
    real = serve._is_ollama_serve
    with spawn.deadline(30) as dl:
        monkeypatch.setattr(serve, "_is_ollama_serve", lambda pid: (real(pid) and is_ollama, dl.stop())[0])
        with pytest.raises(spawn.Busy):
            serve.stop_unused(db, grace=2.0)
    assert p.poll() is None
    assert serve.started_servers() == {"http://localhost:11434": p.pid}


def test_stop_unused_keeps_a_server_a_running_session_uses(db, monkeypatch, fake_serve):
    p = fake_serve()
    serve.record_started("http://localhost:11434", p.pid)
    monkeypatch.setattr(serve, "hosts_in_use", lambda db: {"http://localhost:11434"})
    assert serve.stop_unused(db) == []
    assert p.poll() is None
    assert serve.started_servers() == {"http://localhost:11434": p.pid}


@pytest.mark.variant("pid reuse: another `ollama serve` has the recorded pid, so only the birth keeps it from being stopped")
def test_stop_unused_leaves_a_process_that_reused_the_recorded_pid(db, monkeypatch, fake_serve):
    p = fake_serve()
    with monkeypatch.context() as earlier:
        earlier.setattr("brindle.procs.birth_of", lambda pid, **kw: "the server brindle started")
        serve.record_started("http://localhost:11434", p.pid)
    monkeypatch.setattr(serve, "hosts_in_use", lambda db: set())
    assert serve.stop_unused(db) == []
    assert p.poll() is None
    assert serve.started_servers() == {}


@pytest.mark.variant("the recorder (a terminal) and the stopper (the daemon) differ in TZ, which ps formats a birth by")
def test_stop_unused_knows_its_server_from_another_timezone(db, monkeypatch, fake_serve):
    p = fake_serve()
    monkeypatch.setenv("TZ", "Asia/Tokyo")
    serve.record_started("http://localhost:11434", p.pid)
    monkeypatch.setenv("TZ", "America/New_York")
    monkeypatch.setattr(serve, "hosts_in_use", lambda db: set())
    assert len(serve.stop_unused(db, grace=2.0)) == 1
    p.wait()     # reaps it, for the fixture's teardown


def _root_ws(db, repo):
    import time

    from brindle.db import Workspace

    ws = Workspace("ws000001", str(repo), "proj", "root", "main", None, str(repo), None,
                   "brindle-test-proj", time.time())
    db.add_workspace(ws)
    return ws


def test_hosts_in_use_counts_only_live_or_just_started_session_roots(db, repo, monkeypatch):
    import time

    from brindle.db import Agent

    ws = _root_ws(db, repo)
    old = time.time() - 3600

    def root(agent_id, status, created):
        db.add_agent(Agent(agent_id, ws.id, "supervisor", "claude", None, "interactive",
                           status, "", None, created))

    root("paused01", "paused", old)
    root("gone0001", "idle", old)          # its window is gone
    assert serve.hosts_in_use(db) == set()
    root("fresh001", "idle", time.time())  # its window isn't recorded yet
    assert serve.hosts_in_use(db) == {"http://localhost:11434"}
    db.add_agent(Agent("local001", ws.id, serve.runtime.DEVELOPER_PROFILE, "native",
                       "fresh001", "assign", "starting", "", None, time.time()))
    assert serve.hosts_in_use(db) == {"http://localhost:11434", serve._host(serve.llama_base_url())}
    db.add_agent(Agent("small001", ws.id, f"dev.{serve.runtime.SMALL_MODEL}", "native",
                       "fresh001", "assign", "starting", "", None, time.time()))
    assert serve.hosts_in_use(db) == {
        "http://localhost:11434", serve._host(serve.llama_base_url()),
        serve._host(serve.llama_base_url(serve.runtime.SMALL_MODEL))}


def test_closing_the_chat_stops_the_server_brindle_started(db, repo, fake_ollama, monkeypatch):
    """Start with default config, then `_ended` (the chat's CLI exited) with no
    other session running: the server brindle started is stopped."""
    import time

    from brindle import agents
    from brindle.config import load_repo_config
    from brindle.db import Agent

    serve.ensure(str(repo), load_repo_config(str(repo)), log=repo / "ollama.log")
    assert serve.started_servers() == {"http://localhost:11434": 4242}
    ws = _root_ws(db, repo)
    db.add_agent(Agent("root0002", ws.id, "supervisor", "claude", None, "interactive",
                       "idle", "", None, time.time() - 3600))
    monkeypatch.setattr(serve, "_is_ollama_serve", lambda pid: True)
    stopped = []
    monkeypatch.setattr(serve, "_stop_group", lambda pid, birth, grace: stopped.append(pid))
    monkeypatch.setattr("brindle.procs.stop", lambda *a, **k: None)
    monkeypatch.setattr(agents.tmux, "kill_session", lambda s: None)
    monkeypatch.setattr(agents.tmux, "windows", lambda s: [])
    agents.ended(db, "root0002")
    assert stopped == [4242]
    assert serve.started_servers() == {}
    assert db.get_agent("root0002").status == "paused"


def test_a_server_someone_else_started_survives_the_last_session_closing(db, repo, fake_ollama, monkeypatch):
    import time

    from brindle import agents
    from brindle.config import load_repo_config
    from brindle.db import Agent

    fake_ollama["up"] = True   # already running: not ours
    serve.ensure(str(repo), load_repo_config(str(repo)), log=repo / "ollama.log")
    assert serve.started_servers() == {}
    ws = _root_ws(db, repo)
    db.add_agent(Agent("root0003", ws.id, "supervisor", "claude", None, "interactive",
                       "idle", "", None, time.time() - 3600))
    stopped = []
    monkeypatch.setattr(serve, "_stop_group", lambda pid, birth, grace: stopped.append(pid))
    monkeypatch.setattr("brindle.procs.stop", lambda *a, **k: None)
    monkeypatch.setattr(agents.tmux, "kill_session", lambda s: None)
    monkeypatch.setattr(agents.tmux, "windows", lambda s: [])
    agents.ended(db, "root0003")
    assert stopped == []


def test_stop_unused_forgets_a_pid_that_is_no_longer_ollama(db, monkeypatch):
    import os

    serve.record_started("http://localhost:11434", os.getpid())  # this test run, not ollama
    monkeypatch.setattr(serve, "hosts_in_use", lambda db: set())
    assert serve.stop_unused(db) == []
    assert serve.started_servers() == {}


@pytest.mark.variant("Regression: a model started from Settings was shut down within a minute, before any task used it")
def test_a_server_no_session_has_used_survives_a_pause_and_the_sweep(db, repo, monkeypatch):
    """Started from Settings, before any task is routed to it: it has no user yet."""
    import time

    from brindle import agents, cull
    from brindle.db import Agent

    host = serve._host(serve.llama_base_url())
    monkeypatch.setattr("brindle.procs.birth_of", lambda pid, **kw: "born")
    monkeypatch.setattr("brindle.procs.alive", lambda pid: False)
    monkeypatch.setattr("brindle.procs.stop", lambda *a, **k: None)
    monkeypatch.setattr(serve, "_is_llama_server", lambda pid: True)
    stopped = []
    monkeypatch.setattr(serve, "_stop_group", lambda pid, birth, grace: stopped.append(pid) or True)
    monkeypatch.setattr(agents.tmux, "kill_session", lambda s: None)
    monkeypatch.setattr(agents.tmux, "windows", lambda s: [])
    monkeypatch.setattr(agents.tmux, "list_panes", lambda *a, **k: agents.tmux.PaneSnapshot())
    serve.record_started(host, 4242)
    ws = _root_ws(db, repo)
    db.add_agent(Agent("root0004", ws.id, "supervisor", "claude", None, "interactive",
                       "idle", "", None, time.time() - 3600))
    agents.ended(db, "root0004")
    cull.sweep(db)
    from brindle import cli
    monkeypatch.setattr(cli.tmux, "has_session", lambda s: False)
    cli._after_detach(ws)                       # the terminal chat's way out
    assert stopped == []
    assert serve.started_servers() == {host: 4242}


def test_a_large_model_left_running_is_listed_once_old_and_unused(db, monkeypatch):
    import time

    from brindle.service import inbox

    host = serve._host(serve.llama_base_url())
    monkeypatch.setattr("brindle.procs.birth_of", lambda pid, **kw: "born")
    used = set()
    monkeypatch.setattr(serve, "hosts_in_use", lambda db: used)
    serve._record_started(host, 4242, memory=6 * 1024**3, alias="a")
    later = time.time() + serve.NOTICE_SECONDS + 1
    assert serve.long_running(db) == []             # just started
    used.add(host)
    assert serve.long_running(db, later) == []      # in use
    used.clear()
    monkeypatch.setattr(serve.time, "time", lambda: later)
    first, = inbox._local_model_items(db)
    used.add(host)                                  # used again: the same row, not a new one
    assert inbox._local_model_items(db) == [first]

    serve._record_started(host, 4343, memory=6 * 1024**3, alias="a")

    def stopped_meanwhile(db):
        serve.pids_path().unlink()
        return set()

    monkeypatch.setattr(serve, "hosts_in_use", stopped_meanwhile)
    monkeypatch.setattr(serve.time, "time", lambda: later + serve.NOTICE_SECONDS)
    assert serve.long_running(db) == []             # gone between the read and the mark
