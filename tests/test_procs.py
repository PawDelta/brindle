"""brindle.procs and the stops that use it: nothing an ended agent started
outlives it."""

import base64
import json
import os
import subprocess
import time
from dataclasses import replace

import pytest

from brindle import agents, cull, procs, sidebar_follow, spawn, tmux
from brindle.daemon import process_probe
from brindle.db import Agent, Workspace


@pytest.fixture(autouse=True)
def posix_process_model(monkeypatch):
    """These tests model a POSIX process table (an orphan's parent is pid 1, a stop is
    SIGTERM then SIGKILL, a birth is a string). Windows takes its own path through
    procs (pidctl.windows_end, by pid and numeric birth), which test_pidctl.py covers."""
    monkeypatch.setattr(procs.pidctl, "WINDOWS", False)


@pytest.mark.variant("the suite's own default, in conftest.py: coverage doesn't see it")
def test_a_test_that_does_not_opt_out_never_reads_the_machines_processes(monkeypatch, tmp_path):
    """On a loaded Windows runner the real read ran past its limit: a worktree
    was kept, and a test that never meant to list processes failed."""
    monkeypatch.setattr(procs, "PROC", tmp_path)     # no /proc: every real read starts ps or PowerShell
    monkeypatch.setattr(spawn, "read", lambda argv, **kw: pytest.fail(f"listed the machine's processes: {argv[0]}"))
    procs.agent_pids(["a1"])     # how the product's stops and removals come to the table
    assert procs.table() == procs.lineage() == procs.windows_table() == {}


class _World:
    """A process table that a window's close changes the way the real one
    does: the CLI in the pane ends on the hangup, and the Bash tool's shell
    it started in a session of its own (with the test run under it) is left
    with launchd as its parent. Each process has a birth, as lineage reads it."""

    def __init__(self, agent_id: str):
        config = json.dumps({"mcpServers": {"brindle": {"env": {
            "BRINDLE_AGENT_ID": agent_id, "BRINDLE_HOME": os.environ.get("BRINDLE_HOME", "")}}}})
        self.rows: dict[int, procs.Proc] = {}
        self.stopped: set[int] = set()
        self.after_read = None     # what happens just after the next lineage read
        argv = ("/usr/local/bin/claude", "--mcp-config", config)
        self.start(5001, 900, " ".join(argv))
        self.rows[5001].argv = argv
        self.start(5002, 5001, "/bin/zsh -c source snapshot.sh && eval 'uv run pytest'")
        self.start(5003, 5002, "python -m pytest")

    def table(self) -> dict[int, procs.Proc]:
        return dict(self.rows)

    def lineage(self) -> dict[int, procs.Proc]:
        read = {pid: replace(p) for pid, p in self.rows.items()}
        if self.after_read:
            happen, self.after_read = self.after_read, None
            happen()
        return read

    def start(self, pid: int, ppid: int, cmd: str) -> None:
        again = pid in self.rows or any(p.birth.startswith(f"born {pid}") for p in self.rows.values())
        self.rows[pid] = procs.Proc(pid, ppid, cmd, cmd, f"born {pid} again" if again else f"born {pid}")

    def close_window(self, *targets, **batch) -> None:
        if targets or batch.get("windows") or batch.get("sessions"):
            self.rows.pop(5001, None)
            if 5002 in self.rows:
                self.rows[5002].ppid = 1

    def terminate(self, pids, grace: float = 3.0, owned=None) -> int:
        for pid in pids:
            self.rows.pop(pid, None)
        self.stopped.update(pids)
        return len(pids)


@pytest.mark.parametrize("platform", ["linux", pytest.param("macos", marks=pytest.mark.variant(
    "macOS must probe direct and npm-native OpenCode CLIs with no inline MCP configuration")),
    pytest.param("windows", marks=pytest.mark.variant(
        "Windows must distinguish a quoted prompt from the CLI options and the psmux launcher"))])
def test_reviewer_prompt_mentions_do_not_make_it_another_agents_process(monkeypatch, tmp_path, platform,
                                                                      real_process_table):
    windows = platform == "windows"
    home = r"C:\Users\Test User\.brindle" if windows else os.environ["BRINDLE_HOME"]
    monkeypatch.setenv("BRINDLE_HOME", home)
    # Discovery accepts hex IDs. Build them here so the diff itself cannot name a stray agent.
    claude, codex, mcp, opencode_id = (f"{value:08x}" for value in range(1, 5))
    mentioned = tuple(f"{value:08x}" for value in range(5, 8))

    def config(owner):
        return json.dumps({"mcpServers": {"brindle": {"env": {
            "BRINDLE_AGENT_ID": owner, "BRINDLE_HOME": home}}}})

    mention = (f"Review this --mcp-config {config(mentioned[0])} and "
               f"-c mcp_servers.brindle.env={{BRINDLE_AGENT_ID = {json.dumps(mentioned[1])}, "
               f"BRINDLE_HOME = {json.dumps(home)}}} or brindle mcp BRINDLE_AGENT_ID={mentioned[2]} BRINDLE_HOME={home}")
    rows = {
        5001: (["claude", "--mcp-config", config(claude), mention], []),
        5002: (["codex", "-c", f"mcp_servers.brindle.env={{BRINDLE_AGENT_ID = {json.dumps(codex)}, "
                               f"BRINDLE_HOME = {json.dumps(home)}}}", mention], []),
        5003: (["/app/bin/python3", "-I", "-B", "-m", "brindle", "mcp"],
               [f"BRINDLE_AGENT_ID={mcp}", f"BRINDLE_HOME={home}"]),
        5004: (["claude", mention], []),
    }
    owned = {claude: {5001}, codex: {5002}, mcp: {5003}}
    if windows:
        from brindle.daemon import winproc

        monkeypatch.setattr(procs.pidctl, "WINDOWS", True)
        launch_file = os.path.join(os.path.abspath(home), "launch", "launch-a.json")
        spec = base64.urlsafe_b64encode(launch_file.encode()).decode()
        launcher = ["python.exe", "-I", "-m", "brindle.tmux", "@brindle_agent", claude, "l1", spec]
        rows[5005] = (launcher, [])
        rows[5004][0][-1] += " " + " ".join(launcher)
        owned[claude].add(5005)
        commands = {subprocess.list2cmdline(argv): argv for argv, _ in rows.values()}
        listing = [{"ProcessId": pid, "ParentProcessId": 1, "CommandLine": subprocess.list2cmdline(argv)}
                   for pid, (argv, _) in rows.items()]
        listing.append({"ProcessId": os.getpid(), "ParentProcessId": 1, "CommandLine": "python"})
        monkeypatch.setattr(spawn, "read", lambda argv, **kw:
                            subprocess.CompletedProcess(argv, 0, json.dumps(listing)))
        if os.name != "nt":
            monkeypatch.setattr(winproc, "split_command_line", commands.__getitem__, raising=False)
        listed = procs.windows_table()
        del owned[mcp]  # Windows doesn't expose the MCP server's environment.
    else:
        def opencode_config(owner):
            config = {"mcp": {"brindle": {"type": "local", "environment": {
                "BRINDLE_AGENT_ID": owner, "BRINDLE_HOME": home}}}}
            return f"OPENCODE_CONFIG_CONTENT={json.dumps(config)}"

        opencode = opencode_config(opencode_id)
        rows[5005] = (["/opt/bin/opencode", "--prompt", "Review the branch"], [opencode])
        rows[5006] = (["/bin/sh", "-c", "echo inherited"], [opencode])
        owned[opencode_id] = {5005}
        native_id = f"{8:08x}"
        rows[5007] = (["/opt/lib/node_modules/opencode-ai/bin/.opencode"], [opencode_config(native_id)])
        owned[native_id] = {5007}
        raw = {pid: tuple(("\0".join(fields) + "\0").encode() for fields in row) for pid, row in rows.items()}
        monkeypatch.setattr(procs, "PROC", tmp_path)
        if platform == "linux":
            for pid, (argv, env) in raw.items():
                folder = tmp_path / str(pid)
                folder.mkdir()
                (folder / "stat").write_text(f"{pid} (process) S 1")
                (folder / "cmdline").write_bytes(argv)
                (folder / "environ").write_bytes(env)
            (tmp_path / "self").mkdir()
            (tmp_path / "self" / "stat").touch()
        else:
            monkeypatch.setattr(procs, "_ps", lambda flags: {
                pid: (1, " ".join(argv + (env if "e" in flags else []))) for pid, (argv, env) in rows.items()})
            monkeypatch.setattr(process_probe, "_read", lambda pid, **kw: (1, *raw[pid]))
        listed = procs._read_table()

    assert procs.agent_pids(set(owned).union(mentioned), procs=listed) == owned
    assert procs.all_agent_ids(listed) == set(owned)
    assert procs.root_agent(listed[5004]) is None


def _batched_pause(db):
    agents.close_paused(db, agents.record_pauses(db, ["a1"]))


CLOSES = {
    "session pause": lambda db: agents.pause(db, "a1", stop_local_models=False),
    "worker stop": lambda db: agents.pause_worker(db, db.get_agent("a1")),
}
LEFT_TO_A_CULL = {      # these close the window and leave the processes to the next cull
    "session pause left to a cull": lambda db: agents.pause(db, "a1", stop_procs=False, stop_local_models=False),
    "the daemon's batched pause on its way out": _batched_pause,
    "a stale pane settled": lambda db: agents.settle_panes(db, [db.get_agent("a1")], keep=False),
}


@pytest.mark.parametrize("how", [pytest.param(h, marks=pytest.mark.variant(
    "each stop path must stop the CLI's shells before its window closes (the 0.6.3 leak)"))
    for h in [*CLOSES, *LEFT_TO_A_CULL]])
def test_a_stop_leaves_nothing_the_agents_cli_started(db, monkeypatch, how):
    db.add_workspace(Workspace("w", "/repo", "w", "worktree", "main", "main", "/repo", None, "s", 1.0))
    db.add_agent(Agent("a1", "w", "developer", "claude", None, "interactive", "idle", "%7", None, time.time()))
    world = _World("a1")
    monkeypatch.setattr(procs, "table", world.table)
    monkeypatch.setattr(procs, "lineage", world.lineage)
    monkeypatch.setattr(procs, "terminate", world.terminate)
    monkeypatch.setattr(tmux, "kill_window", world.close_window)
    monkeypatch.setattr(tmux, "close", world.close_window)
    monkeypatch.setattr(tmux, "window_pids", lambda target, server=None: [5001])
    monkeypatch.setattr(tmux, "pane_pids", lambda: {"%7": 5001})
    monkeypatch.setattr(tmux, "pane_places", lambda: {"%7": tmux.Place("@1", "s", "agent")})
    monkeypatch.setattr(tmux, "windows", lambda session: [])
    shown = iter([[tmux.AgentPane("%7", "a1", True, True)]])
    monkeypatch.setattr(tmux, "agent_panes", lambda *a, **k: next(shown, []))
    monkeypatch.setattr(agents, "pane_owners", lambda db, panes=None: {"%7": "a1"})
    monkeypatch.setattr(agents, "same_server", lambda agent, panes=None: True)
    monkeypatch.setattr(agents, "owns_pane", lambda db, agent, owners=None: True)
    monkeypatch.setattr(sidebar_follow, "rescue_sidebar_from_window", lambda db, agent: None)
    if how in CLOSES:
        CLOSES[how](db)
    else:
        LEFT_TO_A_CULL[how](db)
        cull.sweep(db)
    assert world.stopped >= {5002, 5003}
    assert set(world.rows) <= {5001}


def _nothing(world):
    pass


def _closed(world):
    world.close_window("%7")


def _pid_reused(world):
    """The test run ended and its pid came round again, for the same command,
    to a process of the person's own that launchd adopted."""
    world.close_window("%7")
    world.start(5003, 1, "python -m pytest")


def _replaced_as_noted(world):
    """The test run's pid came round again just after the note's read."""
    world.after_read = lambda: world.start(5003, 1, "python -m pytest")


def _execed(world):
    """The shell exec'd the program it ran: the same process, another command."""
    world.close_window("%7")
    world.rows[5002].cmd = world.rows[5002].text = "uv run pytest"


def _child_since(world):
    """The shell started another command after the note, before the cull."""
    world.start(5004, 5002, "node dev-server")
    world.close_window("%7")


def _daemon_under_the_pane(world):
    """The pane's CLI had started Claude Code's daemon, which hosts another
    agent's session; the daemon outlives the close."""
    world.start(5005, 5001, "/usr/local/bin/claude daemon run")
    world.start(5006, 5005, "/usr/local/bin/claude --resume other-session")


def _daemon_adopted(world):
    world.close_window("%7")
    world.rows[5005].ppid = 1


NOTED = {   # (before the note, after it, why it's a variant, what is ended)
    "its parent still runs": (_nothing, _nothing, None, set()),
    "its pid came round again": (_nothing, _pid_reused, None, {5002}),
    "its pid came round again as the note was taken": (
        _replaced_as_noted, _closed, "a race: a pid reused between reading the tree and the births", {5002}),
    "it exec'd another program": (_nothing, _execed, "a process keeps its birth across exec", {5002, 5003}),
    "it started a child since the note": (_nothing, _child_since, None, {5002, 5003, 5004}),
    "the pane had started Claude's daemon": (_daemon_under_the_pane, _daemon_adopted, None, {5002, 5003}),
}


@pytest.mark.parametrize("case", [
    pytest.param(case, marks=pytest.mark.variant(why or "a close's leftovers: only what it left, never anything else"))
    for case, (_, _, why, _) in NOTED.items()])
def test_what_a_close_left_behind_is_ended_and_nothing_else(monkeypatch, case):
    """Only what a close left without its CLI is ended (procs.hand_off,
    handed_orphans): told by its birth, not its pid or command, with what it
    started since, and never Claude Code's daemon or what it hosts."""
    before, after, _, ended = NOTED[case]
    world = _World("a1")
    monkeypatch.setattr(procs, "lineage", world.lineage)
    before(world)
    procs.hand_off([5001])
    after(world)
    assert set(procs.handed_orphans()) == ended


TERM, KILL = "SIGTERM", "SIGKILL"
SIGNALS = {   # (what happens as a signal reaches a pid, the signals then sent)
    # Its pid came round again before anything was sent.
    "replaced before any signal": ("before", [(5003, TERM), (5003, KILL)]),
    # It ended on SIGTERM and its pid came round again before the SIGKILL.
    "replaced after its SIGTERM": ({(5002, TERM): 5002}, [(5002, TERM), (5003, TERM), (5003, KILL)]),
    # The first one's SIGTERM ended the second (its child, say), whose pid came round again.
    "the next replaced by the first's SIGTERM": ({(5002, TERM): 5003}, [(5002, TERM), (5002, KILL)]),
    # And the same at the SIGKILL.
    "the next replaced by the first's SIGKILL": ({(5002, KILL): 5003},
                                                 [(5002, TERM), (5003, TERM), (5002, KILL)]),
}


@pytest.mark.parametrize("case", [
    pytest.param(c, marks=pytest.mark.variant("a race: an earlier signal of the batch frees a later pid"
                                              if c.startswith("the next") else "a reused pid is never signalled"))
    for c in SIGNALS])
def test_a_pid_that_came_round_again_is_never_signalled(monkeypatch, case):
    """terminate with the births it was given reads each pid's birth again
    just before each of its signals: another's process on the pid gets
    neither SIGTERM nor SIGKILL, however the batch went before it."""
    replaces, expected = SIGNALS[case]
    world = _World("a1")
    owned = {pid: world.rows[pid].birth for pid in (5002, 5003)}
    if replaces == "before":
        world.start(5002, 1, world.rows[5002].cmd)
        replaces = {}
    sent = []

    def kill(pid, sig):
        if sig:
            sent.append((pid, sig))
            if (pid, sig) in replaces:
                world.start(replaces[pid, sig], 1, "another's process")

    monkeypatch.setattr(procs, "birth_of", lambda pid: world.rows[pid].birth if pid in world.rows else None)
    monkeypatch.setattr(procs, "alive", lambda pid: pid in world.rows)
    monkeypatch.setattr(procs.pidctl, "terminate", lambda pid: kill(pid, TERM))
    monkeypatch.setattr(procs.pidctl, "kill", lambda pid: kill(pid, KILL))
    procs.terminate([5002, 5003], grace=0, owned=owned)
    assert sent == expected
