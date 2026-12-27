"""brindle on psmux (native Windows), against a psmux that is only its answers.

Each test is one way psmux 3.4.0 differs from tmux that brindle has to work
around (tmux.Psmux; scripts/windows/conformance.json). NOT_IMPLEMENTED names the
tests whose workaround isn't written: they must fail, so writing one means
taking its name off. The list ends up empty, and nothing may be added to it.
"""

import ctypes
import importlib.util
import io
import os
import queue
import re
import sys
import threading
import time
from collections import Counter
from pathlib import Path
from subprocess import CompletedProcess
from types import SimpleNamespace

import pytest

from brindle import agents, cull, doctor, pidctl, sidebar_follow, spawn, tmux, view, workspaces
from brindle.config import set_local
from brindle.daemon import pty_view
from brindle.db import Agent, Workspace

PANE_INPUT = tmux.pane_input    # before conftest's nobody_typing

NOT_IMPLEMENTED: set[str] = set()

# How a test on the list may fail: its stub, what it asserts, or the view's refusal on Windows.
UNWRITTEN = (NotImplementedError, AssertionError, pty_view.ViewError)

LISTEN, ESTABLISHED = 2, 5      # MIB_TCP_STATE: what Windows' TCP table says of a connection


def workaround(test):
    if test.__name__ not in NOT_IMPLEMENTED:
        return test
    return pytest.mark.xfail(raises=UNWRITTEN, strict=True, reason="not written yet")(test)


class FakePsmux:
    """psmux as brindle's runner (tmux._start) sees it: a server process for each
    session, so ``%1`` is in both, and so are buffers kept."""

    def __init__(self):
        self.calls, self.buffers, self.answers, self.once, self.unanswering = [], {}, {}, {}, set()
        self.panes = [self.pane("$3", "brindle_a"), self.pane("$4", "brindle_b")]

    @staticmethod
    def pane(session, name, number=1, **more):
        return {"session_id": session, "session_name": name, "pane_id": f"%{number}", "window_id": f"@{number}",
                "pane_dead": "0", "pane_dead_status": "0", "pane_dead_signal": "0", "pane_pid": "1",
                "session_attached": "0", "session_created": "10", "session_activity": "10",
                "window_activity": "10", "pane_width": "10", "screen": "", **more}

    def find(self, args):
        """The pane ``-t`` names, as psmux's own target or as the id brindle keeps;
        the newest session's without one."""
        target = args[args.index("-t") + 1] if "-t" in args else ""
        if m := re.fullmatch(r"([%@])(\d+)", target):
            session, number = divmod(int(m[2]), tmux.Psmux.ID_SPAN)
            session, kind = f"${session}", m[1]
        elif m := re.fullmatch(r"(\$\d+):\.?([%@])(\d+)", target):
            session, kind, number = m[1], m[2], int(m[3])
        elif target:
            panes = [p for p in self.panes if target.strip("=:") in (p["session_name"], p["session_id"])]
            return next((p for p in panes if p.get("window_active") == "1"), None) or next(iter(panes))
        else:
            return self.panes[-1]
        key = "pane_id" if kind == "%" else "window_id"
        return next(p for p in self.panes if (p["session_id"], p[key]) == (session, f"{kind}{number}"))

    def window(self, pane):
        return [p for p in self.panes if (p["session_id"], p["window_id"]) == (pane["session_id"], pane["window_id"])]

    @staticmethod
    def render(fmt, pane):
        return re.sub(r"#\{([@\w]+)\}", lambda m: pane.get(m[1], ""), fmt)

    def start(self, base, args, input=None, **kwargs):
        self.calls.append(args)
        out, command = "", args[0]
        if command in self.once:        # an answer given one time, then psmux as usual
            return CompletedProcess(args, *self.once.pop(command))
        if command in self.answers:
            return CompletedProcess(args, *self.answers[command])
        if command == "list-panes" and "-a" in args:
            out = "".join(self.render(args[args.index("-F") + 1], {**p, "window_panes": str(len(self.window(p)))})
                          + "\n" for p in self.panes if p["session_id"] not in self.unanswering)
        elif command == "list-panes" and "-s" in args:
            session = self.find(args)["session_id"]
            out = "".join(self.render(args[args.index("-F") + 1], p) + "\n"
                          for p in self.panes if p["session_id"] == session)
        elif command in ("display-message", "list-panes"):
            try:
                pane = self.find(args)
            except StopIteration:       # one that has gone answers as the active pane
                pane = self.panes[0]
            out = self.render(next(a for a in args if "#{" in a),
                              {**pane, "window_panes": str(len(self.window(pane)))}) + "\n"
        elif command == "join-pane":    # -b puts it on the left; -l is ignored, so it takes half
            pane = self.find(("-t", args[args.index("-s") + 1]))
            beside = self.find(args)
            pane.update(window_id=beside["window_id"], window_active=beside.get("window_active", ""),
                        pane_width=str(int(beside.get("window_width", "0")) // 2), side="left" if "-b" in args else "right")
        elif command == "resize-pane" and "-x" in args:     # a percent of the window
            pane = self.find(args)
            pane["pane_width"] = str(int(pane["window_width"]) * int(args[args.index("-x") + 1]) // 100)
        elif command == "new-window":
            self.panes.append(new := {**self.find(args), "pane_id": "%9", "window_id": "@9",
                                      "pane_start_command": " ".join(args[args.index("--") + 1:])})
            out = self.render(args[args.index("-F") + 1], new) + "\n"
        elif command == "capture-pane":
            out = self.find(args)["screen"]
        elif command == "kill-pane":
            pane = self.find(args)
            if len(self.window(pane)) == 1:     # remain-on-exit, as every agent's: kept, dead
                pane["pane_dead"] = "1"
            else:
                self.panes.remove(pane)
        elif command == "kill-window":
            target = self.find(args)
            if ":.%" in args[args.index("-t") + 1]:     # a pane's target means the session's active window
                target = next(p for p in self.panes if p["session_id"] == target["session_id"])
            for pane in self.window(target):
                self.panes.remove(pane)
        elif command == "set-option" and args[-2].startswith("@"):
            self.find(args)[args[-2]] = args[-1]
        elif command == "show-options":
            out = self.find(args).get(args[-1], "") + "\n"
        elif command == "load-buffer":
            self.buffers[self.find(args)["session_id"], args[args.index("-b") + 1]] = input
        elif command == "paste-buffer":
            if (self.find(args)["session_id"], args[args.index("-b") + 1]) not in self.buffers:
                return CompletedProcess(args, 1, "", "psmux: no buffer")
        return CompletedProcess(args, 0, out, "")

    def sent(self, command):
        return [c for c in self.calls if c[0] == command]


@pytest.fixture
def psmux(monkeypatch, brindle_home):
    fake = FakePsmux()
    monkeypatch.setattr(tmux, "DIALECT", tmux.Psmux())
    monkeypatch.setattr(tmux, "_start", fake.start)
    monkeypatch.setenv("BRINDLE_TMUX_BIN", sys.executable)      # something _tmux finds installed
    monkeypatch.setattr(tmux, "_PANE_CACHES", {})
    monkeypatch.setenv("PSMUX_DATA_DIR", str(brindle_home / "psmux"))   # a view writes there: not the person's
    monkeypatch.setenv("PSMUX_NO_WARM", "1")    # as Psmux.run leaves it: restored after the test
    # Windows' TCP table: a spare listens on its port (the tests' ``.port`` files say 1), no client connected.
    monkeypatch.setattr(pidctl, "windows_tcp", lambda pid: [(1, 0, LISTEN)], raising=False)
    return fake


@pytest.fixture
def running_sessions(monkeypatch, tmp_path):
    """psmux's registry: both fake sessions' server processes run, since before any listing."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    (tmp_path / ".psmux").mkdir()
    for session in ("brindle_a", "brindle_b"):
        pid = tmp_path / ".psmux" / f"{tmux.current_server()}__{session}.pid"
        pid.write_text(f"{os.getpid()}:0")
        os.utime(pid, (time.time() - 60, time.time() - 60))


# ---- commands ----

@workaround
@pytest.mark.variant("psmux goes on past a rejected command and keeps the escape")
def test_a_chain_is_sent_one_command_at_a_time(psmux):
    psmux.answers["rename-window"] = (1, "", "no")
    chain = tmux._chain([["set-option", "-g", "@a", "x;"], ["rename-window", "y"], ["kill-server"]])
    assert tmux._tmux(*chain, check=False).returncode == 1
    assert psmux.calls == [("set-option", "-g", "@a", "x;"), ("rename-window", "y")]


@workaround
@pytest.mark.variant("a secret another session's server doesn't have")
def test_the_scrub_reads_the_environment_of_its_own_session(psmux):
    """-g alone is the newest session's, so a secret the pane inherits stayed."""
    tmux.inherited_names("brindle_a")
    assert all(psmux.find(call)["session_name"] == "brindle_a" for call in psmux.sent("show-environment"))


@workaround
@pytest.mark.variant("psmux's global scope has a target, which the fallback must still know")
def test_a_session_not_made_yet_inherits_this_processs_environment(psmux, monkeypatch):
    monkeypatch.setenv("ONLY_HERE", "1")
    psmux.answers["show-environment"] = (1, "", "psmux: no server running on session 'x__brindle_new'")
    assert tmux.inherited_env("brindle_new")["ONLY_HERE"] == "1"


@workaround
def test_no_one_sessions_process_stands_for_the_server(psmux):
    """A caller of another session's pane would be taken for one outside every pane."""
    psmux.answers["list-sessions"] = (0, "9852\n22512\n", "")
    assert tmux.server_pid() is None


@workaround
@pytest.mark.variant("a time that never moves")
def test_a_listing_says_nothing_of_activity(psmux):
    """The window's creation time, read as its last output, makes a busy pane look quiet."""
    assert tmux.list_panes().activity == {}


@workaround
@pytest.mark.variant("the launcher's placeholder for no agent")
def test_a_pane_started_for_no_agent_is_not_an_agents(psmux):
    for pane, agent in zip(psmux.panes, ("-", "agent-1")):
        pane["pane_start_command"] = f"C:\\py\\python.exe -I -m brindle.tmux {tmux.AGENT_TAG} {agent} 0123456789ab eA=="
    assert [p.agent for p in tmux.agent_panes()] == ["agent-1"]


@workaround
def test_a_paste_finds_its_buffer(psmux):
    tmux.paste("%300001", "hello", submit=False)
    assert psmux.sent("paste-buffer")


@workaround
@pytest.mark.variant("psmux prints the inherited value where tmux prints nothing")
def test_a_window_that_sets_no_size_says_so(psmux):
    psmux.answers["show-options"] = (0, "latest\n", "")
    assert tmux.window_size_option("%300001") is None


@workaround
@pytest.mark.variant("a shell only Windows has")
def test_a_powershell_prompt_is_an_idle_session(psmux):
    psmux.panes[0]["pane_current_command"] = "powershell"
    assert tmux.session_idle("brindle_a")


@workaround
@pytest.mark.parametrize("act, command", [
    pytest.param(lambda: tmux.kill_window("@300001"), "kill-window -t $3:@1",
                 marks=pytest.mark.variant("a window's target has another form")),
    pytest.param(lambda: tmux._set_for_launch("%300001", "0123456789ab", "@k", "v"), "set-option -p -t $3:.%1 @k v",
                 marks=pytest.mark.variant("a target inside if-shell's command string")),
])
def test_a_command_goes_to_the_session_its_target_is_in(psmux, act, command):
    act()
    assert any(command in " ".join(call) for call in psmux.calls)   # a later call may confirm it took effect


@workaround
def test_a_closed_pane_is_gone(psmux):
    """kill-pane keeps a window's only pane, dead. A pane beside another is closed alone."""
    psmux.panes.append(psmux.pane("$3", "brindle_a", 2, window_id="@1"))
    tmux.kill_pane("%300001")
    assert [(p["session_id"], p["pane_id"]) for p in psmux.panes] == [("$4", "%1"), ("$3", "%2")]
    tmux.kill_pane("%300002")       # now the only one in its window
    assert [(p["session_id"], p["pane_id"]) for p in psmux.panes] == [("$4", "%1")]
    assert psmux.sent("kill-pane") + psmux.sent("kill-window") == [
        ("kill-pane", "-t", "$3:.%1"), ("kill-window", "-t", "$3:@1")]


@workaround
def test_a_panes_window_is_closed_not_the_sessions_active_one(psmux):
    psmux.panes.append(psmux.pane("$3", "brindle_a", 2, window_id="@2"))
    tmux.kill_window("%300002")
    tmux.kill_window("%300002")     # gone: nothing else closes for it
    assert [(p["session_id"], p["pane_id"]) for p in psmux.panes] == [("$3", "%1"), ("$4", "%1")]


@workaround
def test_a_busy_session_does_not_stop_another_sessions_window_closing(psmux, running_sessions, monkeypatch):
    """The listing that left out a busy session is no listing to judge panes by,
    but a pane it did list is there: its window is still closed, and once its
    session lists without it, it is gone, without waiting on the busy one."""
    monkeypatch.setattr(tmux.Psmux, "GATE_POLL", 0)
    psmux.panes.append(psmux.pane("$3", "brindle_a", 2, window_id="@2"))
    psmux.unanswering.add("$4")
    tmux.kill_window("%300002")
    assert psmux.sent("kill-window") == [("kill-window", "-t", "$3:@2")]
    assert [(p["session_id"], p["pane_id"]) for p in psmux.panes] == [("$3", "%1"), ("$4", "%1")]
    assert len(psmux.sent("list-panes")) == 2       # the window's, then one look that it's gone


@workaround
@pytest.mark.variant("ids in a listing's output, not in a target")
def test_panes_of_two_sessions_stay_apart(psmux):
    psmux.panes[1].update({"pane_dead": "1", tmux.AGENT_TAG: "b"})
    panes = tmux.list_panes()
    assert panes == {"%300001": True, "@300001": True, "%400001": False, "@400001": False}
    assert panes.tags == {"%400001": {tmux.AGENT_TAG: "b"}}


@workaround
@pytest.mark.variant("psmux says 0 for every status and signal")
def test_an_exit_status_is_the_one_the_launcher_kept(psmux):
    psmux.panes[1].update({"pane_dead": "1", "@brindle_exit": "3"})
    assert list(tmux.list_panes().exits.values()) == [(3, None)]


@workaround
@pytest.mark.variant("list-panes -a exits 0 with no server")
def test_a_server_that_is_gone_is_not_one_without_panes(psmux):
    """A launch is confirmed gone only by a server that answered."""
    psmux.answers.update({"list-panes": (0, "", ""), "list-sessions": (1, "", "psmux: no server running on x")})
    assert tmux.launch_pane_gone("%300001", "", None) is False


@workaround
@pytest.mark.parametrize("unanswering, sessions", [
    pytest.param({"$3", "$4"}, None, marks=pytest.mark.variant(
        "the CI failure's path: list-sessions still answers, so the listing's own exit 1 must not read as no panes")),
    pytest.param({"$3", "$4"}, (1, "", "psmux: no server running on x"),
                 marks=pytest.mark.variant("list-sessions reached no session either, but their servers run")),
    pytest.param({"$3"}, None, marks=pytest.mark.variant("one session of two left out: the listing isn't empty")),
])
def test_a_listing_psmux_left_unanswered_is_no_verdict_on_any_agent(psmux, running_sessions, db, repo,
                                                                    unanswering, sessions):
    """psmux's list-panes -a leaves out, and still exits 0, every session that
    doesn't answer it within half a second. Once, on a Windows runner, the
    listing right after a new-window came back empty, and an empty listing read
    as "every pane is dead": a sweep would pause a live session's chat."""
    ws = workspaces.adopt_root(db, str(repo))
    db.add_agent(Agent("chat1", ws.id, "supervisor", "claude", None, "interactive", "processing", "%300001",
                       None, time.time() - 7200, tmux_server=tmux.current_server()))
    psmux.unanswering.update(unanswering)       # no answer in time from these
    if sessions:
        psmux.once["list-sessions"] = sessions
    with pytest.raises(tmux.TmuxTimeout):
        cull.sweep(db)
    assert db.get_agent("chat1").status == "processing"
    psmux.unanswering.clear()
    assert "chat1" in view.live_agents(db, tmux.list_panes())      # the next listing is answered


@workaround
@pytest.mark.variant("text psmux would drop as an option")
def test_typed_text_may_start_with_a_dash(psmux):
    tmux.send_keys("%300001", "-l", "-n x")
    assert psmux.calls[-1] == ("send-keys", "-t", "$3:.%1", "-l", "--", "-n x")     # and to its pane's session


@workaround
@pytest.mark.variant("psmux ignores default-size")
def test_a_new_window_starts_at_the_sessions_size(psmux):
    """Unless somebody is attached: then the window is that terminal's size."""
    tmux._default_size("brindle_a", (101, 31))
    psmux.panes[0]["@brindle_size"] = "101x31"
    open_window = ("new-window", "-d", "-P", "-F", "#{pane_id}", "-t", "=brindle_a:", "--", "x")
    assert tmux._tmux(*open_window).stdout == "%300009\n"
    assert [c[-4:] for c in psmux.sent("resize-window")] == [("-x", "101", "-y", "31")]
    psmux.panes.pop()
    psmux.panes[0]["session_attached"] = "1"
    tmux._tmux(*open_window)
    assert len(psmux.sent("resize-window")) == 1


@workaround
@pytest.mark.variant("a feature that is off on Windows")
def test_what_is_off_is_not_sent(psmux):
    assert tmux._tmux("set-hook", "-g", "window-resized", "resize-pane -x 30").returncode == 0
    assert psmux.calls == []


# ---- launch ----

ODD = ["prog", "", "x;y", "$HOME", "(p) & `t`", "two\nlines", 'q"q', "end\\"]


@workaround
def test_a_launch_survives_psmux_quoting(psmux, brindle_home, monkeypatch, tmp_path):
    """Nothing psmux would change (or anyone can read) is in the argv; the pane
    says whose it is; and its program gets everything as given."""
    pane = tmux.new_window("brindle_a", "w", str(tmp_path), ODD, {"NOTE": "s;$x"}, tag=(tmux.AGENT_TAG, "agent-1"))
    call, = psmux.sent("new-window")
    argv = call[call.index("--") + 1:]
    assert all(re.fullmatch(r"[\w.:/\\=@-]+", a) for a in argv)
    tmux.mark_launched(pane)
    psmux.panes[-1][tmux.LAUNCHED_TAG] = pane.launch
    assert [(p.agent, p.launched) for p in tmux.agent_panes() if p.agent] == [("agent-1", True)]

    ran = []
    monkeypatch.setattr(tmux.Psmux, "run_child", lambda self, *a: ran.append(a) or 7)
    monkeypatch.setattr(tmux.Psmux, "own_pane", lambda self: "%300009")
    assert tmux.DIALECT.pane_main(list(argv[4:])) == 7
    (command, cwd, env), = ran
    assert (command, cwd, env["NOTE"]) == (ODD, str(tmp_path), "s;$x")
    assert psmux.panes[-1]["@brindle_exit"] == "7"
    assert list((brindle_home / "launch").iterdir()) == []


@pytest.mark.variant("one more name kept out of the pane's environment: the line runs for every launch")
def test_psmux_no_warm_not_inherited_by_the_agent(psmux, monkeypatch, tmp_path):
    """Psmux.run sets PSMUX_NO_WARM for brindle's own psmux, and its panes inherit
    it from their server: the program a pane runs doesn't, so a person's psmux
    started from an agent's shell still keeps its spare."""
    tmux.new_window("brindle_a", "w", str(tmp_path), ["prog"], {"NOTE": "n"}, tag=(tmux.AGENT_TAG, "agent-1"))
    call, = psmux.sent("new-window")
    argv = call[call.index("--") + 1:]
    monkeypatch.setenv("PSMUX_NO_WARM", "1")      # the pane's environment, from the server Psmux.run started
    ran = []
    monkeypatch.setattr(tmux.Psmux, "run_child", lambda self, *a: ran.append(a) or 0)
    monkeypatch.setattr(tmux.Psmux, "own_pane", lambda self: "%300009")
    assert tmux.DIALECT.pane_main(list(argv[4:])) == 0
    (_, _, env), = ran
    assert env["NOTE"] == "n" and "PSMUX_NO_WARM" not in env


@workaround
def test_a_gated_launch_waits_for_its_gate(psmux, monkeypatch, tmp_path):
    command, gate = tmux.gated(["prog"])
    argv = tmux.DIALECT.pane_argv(command, str(tmp_path), {}, [], (tmux.AGENT_TAG, "agent-1"), "0123456789ab")
    tagged, ran, commands = threading.Event(), threading.Event(), []

    def start(base, args, input=None, **kwargs):
        if tmux.AGENT_TAG in args:
            tagged.set()
        return CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(tmux, "_start", start)
    monkeypatch.setattr(tmux.Psmux, "own_pane", lambda self: "%300001")
    monkeypatch.setattr(tmux.Psmux, "run_child", lambda self, argv, cwd, env: commands.append(argv) or ran.set() or 0)
    pane = threading.Thread(target=tmux.DIALECT.pane_main, args=(list(argv[4:]),), daemon=True)
    pane.start()
    assert tagged.wait(5)
    assert not ran.wait(0.2)
    tmux.open_gate(gate)
    assert ran.wait(5)
    pane.join(5)
    assert commands == [["prog"]] and not Path(gate).exists()


@workaround
@pytest.mark.parametrize("attached, launch, removed", [
    pytest.param("0", "0123456789ab", True, marks=pytest.mark.variant("the launch to remove")),
    pytest.param("1", "0123456789ab", False, marks=pytest.mark.variant("a person is looking at it")),
    pytest.param("0", "ba9876543210", False, marks=pytest.mark.variant("the id is another launch's pane now")),
])
def test_only_an_unattended_launch_of_ours_is_discarded(psmux, attached, launch, removed):
    psmux.panes[0].update({"session_attached": attached, "pane_start_command":
                           f"C:\\py\\python.exe -I -m brindle.tmux {tmux.AGENT_TAG} agent-1 {launch} eA=="})
    pane = tmux.NewPane("%300001")
    pane.launch = "0123456789ab"
    tmux.discard_gated_launch(pane)
    assert len(psmux.panes) == (1 if removed else 2)


@workaround
def test_a_panes_program_runs_to_its_exit_status(psmux, tmp_path):
    code = "import os, sys; sys.exit(5 if os.environ.get('K') == 'v' and os.path.exists('here') else 1)"
    (tmp_path / "here").touch()
    assert tmux.DIALECT.run_child([sys.executable, "-c", code], str(tmp_path), {**os.environ, "K": "v"}) == 5


@pytest.mark.variant("psmux's panes start out ignoring Ctrl-C")
def test_ctrl_c_is_on_only_while_the_program_runs(psmux, monkeypatch, tmp_path):
    done = []
    kernel32 = SimpleNamespace(SetConsoleCtrlHandler=lambda handler, ignore: done.append((handler, ignore)))
    monkeypatch.setattr(ctypes, "windll", SimpleNamespace(kernel32=kernel32), raising=False)
    monkeypatch.setattr(tmux, "sys", SimpleNamespace(platform="win32", stderr=sys.stderr))
    monkeypatch.setattr(tmux, "subprocess", SimpleNamespace(
        Popen=lambda *a, **k: done.append("started") or SimpleNamespace(wait=lambda: 0)))
    tmux.DIALECT.run_child([sys.executable], str(tmp_path), {})
    assert done == [(None, False), "started", (None, True)]


@pytest.mark.parametrize("argument, starts", [
    pytest.param("plain words", True, marks=pytest.mark.variant("a program of the same name in the worktree")),
    pytest.param("two\nlines", False, marks=pytest.mark.variant("cmd.exe would cut or run a batch file's argument")),
])
def test_a_program_is_the_one_on_path_and_gets_its_arguments_whole(psmux, monkeypatch, tmp_path, argument, starts):
    for folder in ("worktree", "bin"):
        (tmp_path / folder).mkdir()
        (tmp_path / folder / "claude.CMD").write_text("")
        (tmp_path / folder / "claude.CMD").chmod(0o755)
    started = []
    monkeypatch.chdir(tmp_path / "worktree")
    monkeypatch.setattr(ctypes, "windll", SimpleNamespace(
        kernel32=SimpleNamespace(SetConsoleCtrlHandler=lambda *a: None)), raising=False)
    for module in (tmux, spawn):
        monkeypatch.setattr(module, "sys", SimpleNamespace(platform="win32", stderr=sys.stderr))
    monkeypatch.setattr(tmux, "subprocess", SimpleNamespace(
        Popen=lambda argv, **k: started.append(argv) or SimpleNamespace(wait=lambda: 0)))
    env = {"Path": os.pathsep.join([".", str(tmp_path / "bin")]), "PATHEXT": ".CMD;"}
    tmux.DIALECT.run_child(["claude", argument], str(tmp_path / "worktree"), env)
    assert started == ([[str(tmp_path / "bin" / "claude.CMD"), argument]] if starts else [])


# ---- reading ----

@workaround
def test_wrapped_rows_are_joined(psmux):
    psmux.panes[0]["screen"] = "\n".join(["https://ab", "cd?x=1", "─" * 10, "> prompt", "\x1b[31mabcdefghij\x1b[0m", "kl", ""])
    assert tmux.capture("%300001", escapes=True).splitlines() == [
        "https://abcd?x=1", "─" * 10, "> prompt", "\x1b[31mabcdefghij\x1b[0mkl"]


@pytest.fixture
def clock(monkeypatch):
    now = SimpleNamespace(time=1000.0)
    monkeypatch.setattr(tmux, "time", SimpleNamespace(time=lambda: now.time, monotonic=lambda: now.time))
    return now


@workaround
def test_activity_is_when_the_screen_last_changed(psmux, clock):
    psmux.panes[0]["screen"] = "one"
    assert tmux.window_activity("%300001") == 1000
    clock.time = 2000.0
    assert tmux.window_activity("%300001") == 1000
    psmux.panes[0]["screen"] = "two"
    assert tmux.window_activity("%300001") == 2000


@workaround
def test_a_session_whose_clock_stands_still_is_not_quiet(psmux, clock):
    """Cleanup stops sessions by these times, and psmux's are their creation's."""
    psmux.answers["list-clients"] = (0, "900\n", "")
    session = next(s for s in tmux.session_infos() if s.name == "brindle_a")
    assert (session.activity, session.panes[0].activity) == (900, 1000)


@workaround
@pytest.mark.variant("psmux numbers panes per session: TMUX_PANE alone named a pane of session $0")
def test_a_process_knows_which_sessions_pane_it_is_in(psmux, monkeypatch):
    monkeypatch.setenv("TMUX_PANE", "%1")
    monkeypatch.setenv("PSMUX_SESSION", "brindle_a")
    assert tmux.DIALECT.own_pane() == "%300001"


@workaround
def test_servers_are_found_by_their_files(psmux, monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    files = tmp_path / ".psmux"
    files.mkdir()
    for name, pid in (("brindle-x__s", 2 ** 31 - 2), ("brindle-y__s", os.getpid()), ("brindle-z____warm__", 1)):
        (files / f"{name}.port").write_text("1")
        (files / f"{name}.pid").write_text(f"{pid}:1")
    assert tmux.other_servers() == ["brindle-x", "brindle-y"]
    assert tmux.abandoned("brindle-x")
    tmux.remove_socket("brindle-x")
    assert tmux.other_servers() == ["brindle-y"]


@pytest.mark.variant("the environment a server starts with, not a line of its own: psmux started able to "
                     "keep a spare is what held the old engine folder on a real update")
def test_a_session_starts_no_spare_server(psmux, monkeypatch):
    """A session's server started a spare (__warm__) from its own psmux.exe that
    outlived the update and kept the old engine folder: none is started."""
    monkeypatch.setenv("PSMUX_NO_WARM", "0")
    told = []
    start = psmux.start
    monkeypatch.setattr(tmux, "_start", lambda base, args, *a, **kw: told.append(os.environ.get("PSMUX_NO_WARM"))
                        or start(base, args, *a, **kw))
    tmux._tmux("new-session", "-d", "-s", "brindle_c")
    assert told == ["1"]


@pytest.mark.parametrize(("spare", "ends"), [
    pytest.param("own", True, marks=pytest.mark.variant("this daemon's own server's spare: the one that is ended")),
    # Once it ended, a psmux client started a new spare under the same names: its files stay.
    ("own, a new spare started once it ended", True),
    pytest.param("another servers", False, marks=pytest.mark.variant("only this daemon's server's spare")),
    pytest.param("start unknown", False, marks=pytest.mark.variant("no proof which process the pid is")),
    # The app runs on psmux's default server (no BRINDLE_TMUX_SOCKET): its files have no "<name>__".
    pytest.param("default, engine's", True, marks=pytest.mark.variant("the app's own server, the default one")),
    ("default, the person's", False),
    ("default, engine's, claimed while it was checked", False),
])
def test_a_spare_an_older_build_left_is_ended(psmux, monkeypatch, tmp_path, spare, ends):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    files = tmp_path / ".psmux"
    files.mkdir()
    engine = tmp_path / "brindle" / "engine"
    monkeypatch.setattr(sys, "executable", str(engine / "60e1" / "python" / "python.exe"))
    began = "0" if spare == "start unknown" else "134411769521092679"
    if spare.startswith("default"):
        monkeypatch.delenv("BRINDLE_TMUX_SOCKET", raising=False)
        prefix, session = "", "brindle_a.pid"
        program = engine / "dadd" / "bin" / "psmux.exe" if "engine" in spare else tmp_path / "scoop" / "psmux.exe"
    else:
        prefix = f"{'brindle-other' if spare == 'another servers' else tmux.current_server()}__"
        session = f"{tmux.current_server()}__brindle_a.pid"
        program = tmp_path / "anywhere" / "psmux.exe"
    for kind in ("pid", "port", "key"):
        (files / f"{prefix}__warm__.{kind}").write_text(f"5140:{began}" if kind == "pid" else "1")
    (files / session).write_text("5036:134411769507391822")
    def its_program(pid):
        if "claimed" in spare:      # a person's psmux took the spare and started a new one
            (files / "__warm__.pid").write_text("6200:134411769599999999")
        return int(began), str(program)

    monkeypatch.setattr(pidctl, "windows_program", its_program)
    ended = []
    new_spare = {}

    # What Windows' process list would name it by: its pid and start, in microseconds.
    def end(owned, listed=None, without=frozenset(), still=None):
        if still is not None and not still():
            return 0
        ended.append(owned)
        if "new spare" in spare:
            new_spare.update({f"{prefix}__warm__.pid": "7310:134411769600000001", f"{prefix}__warm__.port": "50211"})
            for name, text in new_spare.items():
                (files / name).write_text(text)
        return 3

    monkeypatch.setattr(pidctl, "windows_end", end)
    assert tmux.end_spares() == (3 if ends else 0)
    assert ended == ([{5140: 13441176952109267}] if ends else [])
    left = sorted(p.name for p in files.iterdir())
    warm = {n: (files / n).read_text() for n in left if "__warm__" in n}
    assert (warm == new_spare) if ends else warm
    assert session in left


@pytest.mark.parametrize("server", ["default", "named, its spare file not yet gone"])
def test_spare_claim_race_leaves_the_claimed_spare_running(psmux, monkeypatch, tmp_path, server):
    """A session claims the spare after its file was last read: the same process,
    with the same pid and start time, is now that session's server. It is asked
    once the spare can no longer change (windows_end's ``still``), and left.
    Suspended mid-claim, the session's file names it before the spare's has gone."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    files = tmp_path / ".psmux"
    files.mkdir()
    engine = tmp_path / "brindle" / "engine"
    monkeypatch.setattr(sys, "executable", str(engine / "60e1" / "python" / "python.exe"))
    began = "134411769521092679"
    if server == "default":
        monkeypatch.delenv("BRINDLE_TMUX_SOCKET", raising=False)
        prefix, claimer = "", "brindle_b.pid"
    else:
        prefix = f"{tmux.current_server()}__"
        claimer = f"{prefix}brindle_b.pid"
    for kind in ("pid", "port", "key"):
        (files / f"{prefix}__warm__.{kind}").write_text(f"5140:{began}" if kind == "pid" else "1")
    monkeypatch.setattr(pidctl, "windows_program",
                        lambda pid: (int(began), str(engine / "dadd" / "bin" / "psmux.exe")))
    ended = []

    def end(owned, listed=None, without=frozenset(), still=None):
        # The claim lands after the last read: the spare's files become the session's.
        if "not yet gone" not in server:
            for path in files.glob(f"{prefix}__warm__.*"):
                path.unlink()
        (files / claimer).write_text(f"5140:{began}")
        if still is not None and not still():
            return 0
        ended.append(owned)
        return 1

    monkeypatch.setattr(pidctl, "windows_end", end)
    assert tmux.end_spares() == 0
    assert ended == []
    assert (files / claimer).exists()




@pytest.mark.parametrize("seen", [
    "a client's connection accepted on its port",
    "no TCP table",
    pytest.param("no port file", marks=pytest.mark.variant("no port to look at is no proof either")),
])
def test_a_spare_a_client_connected_to_is_left_running(psmux, monkeypatch, tmp_path, seen):
    """``psmux new-session`` claims the spare over a connection to its port before it
    renames any file: suspended meanwhile, every file is still the spare's, and only
    the connection it accepted shows the claim. A TCP table or port file that can't be
    read is no proof it is unclaimed: it runs on, and its files stay."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    files = tmp_path / ".psmux"
    files.mkdir()
    prefix = f"{tmux.current_server()}__"
    (files / f"{prefix}__warm__.pid").write_text("5140:134411769521092679")
    (files / f"{prefix}__warm__.key").write_text("1")
    if seen != "no port file":
        (files / f"{prefix}__warm__.port").write_text("50211")
    (files / f"{prefix}brindle_a.pid").write_text("5036:134411769507391822")
    before = {p.name: p.read_text() for p in files.iterdir()}

    def table(pid):
        if seen == "no TCP table":
            raise OSError("GetExtendedTcpTable failed")
        rows = [(50211, 0, LISTEN)]
        if seen.startswith("a client"):
            rows.append((50211, 50377, ESTABLISHED))
        return rows

    monkeypatch.setattr(pidctl, "windows_tcp", table, raising=False)
    ended = []

    def end(owned, listed=None, without=frozenset(), still=None):
        if still is not None and not still():
            return 0
        ended.append(owned)
        return 1

    monkeypatch.setattr(pidctl, "windows_end", end)
    assert tmux.end_spares() == 0
    assert ended == []
    assert {p.name: p.read_text() for p in files.iterdir()} == before


# ---- views ----

@workaround
def test_a_terminal_already_in_the_chats_session_needs_no_move(psmux, monkeypatch):
    """Enter in the sidebar on a chat in its own session shows it: that is no refusal to report."""
    monkeypatch.setenv("TMUX_PANE", "%1")
    monkeypatch.setenv("PSMUX_SESSION", "brindle_a")
    assert tmux.switch_client("@300001") and tmux.switch_client("=brindle_a")
    with pytest.raises(tmux.TmuxError):
        tmux.switch_client("@400001")


@workaround
def test_attaching_selects_the_window_first(psmux):
    command = tmux.attach_command("brindle_a", "%300001")
    assert command[-1] == "=brindle_a" and psmux.sent("select-window")


@workaround
def test_a_views_output_is_decoded(psmux):
    output = tmux.DIALECT.view_output
    assert output(b"%output %2 a\\033[0m\\\\\\015\\012\xc3\xa9\n") == ("%2", b"a\x1b[0m\\\r\n\xc3\xa9")
    assert output(b"%window-close @1\n") is None


@workaround
@pytest.mark.variant("a long paste split over several commands loses or reorders bytes, or a command is too long")
def test_a_views_input_is_exact(psmux):
    data = b"\x1b[200~" + "é;\r\n".encode() * 2000 + b"\x1b[201~"
    commands = tmux.DIALECT.view_input("%300001", data)
    assert b"".join(bytes.fromhex("".join(c[c.index("-H") + 1:])) for c in commands) == data
    assert all(len(" ".join(c)) <= tmux.MAX_COMMAND for c in commands)


@workaround
def test_the_apps_view_is_a_control_client(psmux, monkeypatch):
    """It sizes its own window and types into its own pane, over pipes, and is
    killed to close: it outlives its stdin."""
    started, killed = [], []

    def start(argv, **kwargs):
        started.append(argv)
        return SimpleNamespace(pid=1, stdin=io.BytesIO(), stdout=io.BytesIO(), poll=lambda: None,
                               wait=lambda *a, **k: 0, kill=lambda: killed.append(True))

    monkeypatch.setattr(spawn, "start", start)
    monkeypatch.setattr(pty_view, "pty", None)
    monkeypatch.setattr(pty_view, "own_servers", lambda: {None, tmux.current_server()})
    view = pty_view.PtyView.open(tmux.current_server(), "%300001", 90, 25)
    assert "-C" in started[0]
    view.write(b"x\r")
    asked = view.proc.stdin.getvalue().decode() + "\n".join(" ".join(c) for c in psmux.calls)
    assert "@1:90x25" in asked and "-H 78 0d" in asked
    view.close()
    assert killed


def state(width=90, alternate=0, height=25, history=0):
    """A view's state reply (pty_view.STATE_FORMAT) for pane %1, its cursor at column 3, row 1."""
    return f"%1 {width} 3 1 {alternate} 0 0 0 0 {height} {history}\n"


@pytest.fixture
def control(psmux, monkeypatch):
    """A psmux control client that is only its answers: each command it is sent goes to
    ``asked`` and is answered from ``replies`` (by its first word); ``lines`` is its output.
    ``said`` is what it was sent, a write at a time."""
    lines, asked, said = queue.Queue(), queue.Queue(), queue.Queue()
    replies = {"display-message": state(), "capture-pane": "now\n"}

    class Stdin(io.BytesIO):
        sent = 0

        def write(self, data):
            said.put(data.decode())
            for command in data.decode().splitlines():
                self.sent += 1
                asked.put(command.split()[0])
                reply = f"%begin 5 {self.sent} 1\n{replies.get(command.split()[0], '')}%end 5 {self.sent} 1\n"
                for line in reply.encode().splitlines(True):
                    lines.put(line)

    monkeypatch.setattr(spawn, "start", lambda argv, **kwargs: SimpleNamespace(
        pid=1, stdin=Stdin(), stdout=iter(lines.get, None), wait=lambda: 0, kill=lambda: lines.put(None)))
    monkeypatch.setattr(pty_view, "own_servers", lambda: {tmux.current_server()})
    return SimpleNamespace(lines=lines, asked=asked, said=said, replies=replies,
                           open=lambda: pty_view.PtyView.open(tmux.current_server(), "%300001", 90, 25))


def seeded(posted):
    """The next seed posted, and what was posted before its history frame."""
    before = []
    while not isinstance(item := posted.get(True, 5), dict):
        before.append(item)
    return before, item, posted.get(True, 5)


def test_a_view_starts_from_the_screen_not_from_what_psmux_kept(control, brindle_home):
    """psmux sends a pane's old output with its next, and logs what a view types."""
    posted = queue.Queue()
    log = brindle_home / "psmux" / "cc_debug.log"
    log.parent.mkdir(parents=True)
    log.write_text("send-keys -H 70 77")
    view = control.open()
    assert log.is_dir()
    view.start_reading(posted.put)
    assert b"now" in seeded(posted)[2]
    control.lines.put(b"%output %1 old\\015\\012\n")
    before, _, again = seeded(posted)
    assert before == [] and b"now" in again and b"old" not in again
    control.lines.put(b"%output %2 another pane's\n")
    control.lines.put(b"%output %1 new\\033[c\n")       # a question psmux has answered: xterm.js mustn't
    assert posted.get(True, 5) == b"new"
    view.close()
    assert posted.get(True, 5) == 0


@pytest.mark.variant("the re-seed tests run the seed builder; only this one checks its bytes")
def test_a_seed_leaves_xterms_buffer_holding_the_history_and_the_screen():
    """capture-pane gives the history, then the screen; xterm.js shows the screen at its foot, from its top row
    even where the pane is shorter than the view (its output places the cursor from that row)."""
    history, screen = pty_view.split_capture([b"h1", b"\x1b[31mh2", b"s1"], 2, 2)
    assert (history, screen) == ([b"h1", b"\x1b[31mh2"], [b"s1", b""])
    assert pty_view.seed(history, screen, 3, (4, 0), {b"1049": b"l", b"2004": b"h"}) == (
        b"\x1b[?2026h\x1b[?1049l\x1b[m\x1b[H\x1b[2J\x1b[3J"
        b"h1\x1b[m\r\n\x1b[31mh2\x1b[m\r\ns1\x1b[m\r\n\x1b[m\r\n\x1b[m"
        b"\x1b[?2004h\x1b[1;5H\x1b[?2026l")


@pytest.mark.parametrize("drift, shown", [
    pytest.param(lambda c: c.lines.put(b"%output %1 " + b"x" * 65536 + b"\n"), [b"x" * 65536], id="a full read"),
    pytest.param(lambda c: (c.replies.update({"display-message": state(width=80)}),
                            c.lines.put(b"%layout-change @1 b25f,80x25,0,0,1\n")), [], id="resized",
                 marks=pytest.mark.variant("the pane changed size without this view asking (%layout-change): the view must seed again")),
    pytest.param(lambda c: (c.replies.update({"display-message": state(history=40)}),
                            c.lines.put(b"%output %1 x\\015\\012\n")), [b"x\r\n"], id="history grew past the line feeds"),
])
def test_a_view_is_seeded_again_once_its_scrollback_drifted(control, drift, shown):
    """xterm.js's scrollback stops being psmux's history: the output goes on, and once the
    pane is still the view is seeded again, once."""
    posted = queue.Queue()
    view = control.open()
    view.start_reading(posted.put)
    seeded(posted)
    control.lines.put(b"%output %1 old\n")      # what psmux kept: a seed in its place
    seeded(posted)
    while control.asked.qsize():
        control.asked.get()
    drift(control)
    before, frame, again = seeded(posted)
    assert before == shown and list(frame) == ["history"] and b"now" in again
    asked = [control.asked.get(True, 5) for _ in range(control.asked.qsize())]
    assert asked.count("capture-pane") == 1
    view.close()
    assert posted.get(True, 5) == 0


@pytest.mark.parametrize("redrawn, typed", [
    pytest.param("f1 f2 f3 f4 f5\nf6 f7 f8 f9 f10", b"", id="after",
                 marks=pytest.mark.variant("the redraw right after the copy: no row between, none of it said already")),
    # Its first row written over, after a row of the screen the narrower pane pushed up.
    pytest.param("f9 f10\nf2 f3 f4 f5\nf6 f7 f8 f9 f10", b"", id="cut-short"),
    # The view gaining the focus once the size stood: xterm.js reports it, no one typed.
    pytest.param("f1 f2 f3 f4 f5\nf6 f7 f8 f9 f10", b"\x1b[I", id="focus",
                 marks=pytest.mark.variant("a focus report after the size stood is not the person typing")),
])
def test_a_drag_leaves_the_view_each_line_once(control, monkeypatch, redrawn, typed):
    """A drag's sizes go to psmux as one, once the last has stood. psmux cuts the rows a narrower pane
    had printed, and Claude Code redraws its frame at the new width, the part already in the history
    again: the view shows each row as first printed, and that part once."""
    again, settled, asked = dragged(control, monkeypatch, ["intro", "f1 f2 f3 f4 f5 f6 f7 f8 f9 f10"],
                                    ["intro", "f1 f2 f3 f4 f5 f6", *redrawn.split("\n")], ["f11", ">"], typed)
    assert Counter(re.findall(rb"f\d+\b", again)) == {f"f{n}".encode(): 1 for n in range(1, 12)}
    assert settled == 1 and asked.count("refresh-client") == 1


@pytest.mark.parametrize("why", ["typed", "too late", "between"])
def test_a_resize_hides_no_output_its_program_did_not_redraw(control, monkeypatch, why):
    """Output that repeats earlier output after a resize is shown: the person asked for it, it came
    after the redraw was looked for, or a row that repeats nothing stands between the two."""
    run = "n1 n2 n3 n4 n5 n6 n7 n8 n9"
    if why == "too late":
        monkeypatch.setattr(pty_view, "REDRAW_WAIT", -2 * pty_view.STILL_MAX)
    before = ["PS> cat notes", run] if why != "between" else [run, "unique-important-line"]
    again, _, _ = dragged(control, monkeypatch, before, [*before, *before[:2 if why != "between" else 1]], ["PS>", ""],
                          b"cat notes\r" if why == "typed" else b"")
    rows = again.split(b"\r\n")
    assert sum(run.encode() in row for row in rows) == 2 and any(before[why == "between"].encode() in row for row in rows)


def dragged(control, monkeypatch, history, history_after, screen, typed=b""):
    """A view on a pane with ``history`` and ``screen`` dragged narrower, its size sent once it stood
    (and what xterm.js sends then, ``typed``), then psmux's ``history_after``: the seed that follows, how many
    sizes stood, and the commands sent since the drag."""
    waiting = []

    class Later:
        def __init__(self, seconds, function, args=()):
            self.run, self.daemon = lambda: function(*args), False

        def start(self):
            waiting.append(self)

        def cancel(self):
            waiting.remove(self)

    monkeypatch.setattr(pty_view, "later", Later, raising=False)
    rows = "\n".join(history + screen)
    control.replies.update({"display-message": state(height=len(screen), history=len(history)), "capture-pane": f"{rows}\n"})
    posted = queue.Queue()
    view = control.open()
    view.start_reading(posted.put)
    seeded(posted)
    control.lines.put(b"%output %1 old\n")      # what psmux kept: a seed in its place
    seeded(posted)
    while control.asked.qsize():
        control.asked.get()
    for cols in (80, 70, 60):
        view.resize(cols, len(screen))
    settled = list(waiting)
    for later in settled:
        later.run()
    if typed:
        view.write(typed)
    rows = "\n".join(history_after + screen)
    control.replies.update({"display-message": state(width=60, height=len(screen), history=len(history_after)),
                            "capture-pane": f"{rows}\n"})
    control.lines.put(b"%layout-change @1 b25f,60x2,0,0,1\n")
    again = seeded(posted)[2]
    asked = [control.asked.get(True, 5) for _ in range(control.asked.qsize())]
    view.close()
    return again, len(settled), asked


def beside(side=29, zoomed=0, wide=120):
    """What psmux says of a window ``wide`` columns across: a sidebar of ``side`` columns, and the chat."""
    return (f"$3:.%9 root 0 {side - 1} 0 39 {wide} 40 {zoomed} 0 0\n"
            f"$3:.%1  {side + 1} {wide - 1} 0 39 {wide} 40 {zoomed} 1 3\n")


def test_a_chat_beside_the_sidebar_has_the_views_columns(control, psmux, monkeypatch):
    """The app shows the chat's pane alone, so a sidebar beside it must not take columns from it."""
    monkeypatch.setattr(pty_view, "SETTLE", 0)

    def sized():
        """The chat's columns by the next size sent (psmux rounds a percent down), and whether the sidebar has one."""
        while "refresh-client" not in (sent := control.said.get(True, 5)):
            pass
        wide = int(re.search(r"@1:(\d+)x", sent)[1])
        percent = re.search(r"resize-pane -t \$3:\.%9 -x (\d+)", sent)
        return (wide - 1 - (wide - 1) * int(percent[1]) // 100 if percent else wide), bool(percent)

    def now(layout, line=b"%layout-change @1 b25f,120x40,0,0,1\n"):
        control.replies["list-panes"] = layout
        control.lines.put(line)

    psmux.answers["list-panes"] = (0, beside(), "")
    control.replies["list-panes"] = beside()
    view = control.open()
    assert sized() == (90, True)
    view.start_reading(lambda item: None)
    view.resize(150, 40)
    assert sized() == (150, True)
    now(beside(zoomed=1))
    assert sized() == (150, False)          # a resize of the sidebar would unzoom the chat
    control.replies["list-panes"] = beside()
    monkeypatch.setattr(pty_view, "CROP_SECONDS", 0)
    view.look()                             # psmux tells no one of a pane that was tagged
    assert sized() == (150, True)
    control.replies["display-message"] = state(width=160)
    now(beside(side=20))                    # its border dragged: the chat is wider than the view
    assert sized() == (150, True)
    alone = beside().splitlines(True)[1]
    now(alone, b"%window-close @1\n")
    assert sized() == (150, False)
    # The sidebar follows the person: it can come or go before psmux has said so.
    control.replies["list-panes"] = beside()
    view.take()
    assert sized() == (150, True)
    view.resize(1000, 40)                   # the widest view: the window is wider still
    assert sized() == (1000, True)
    control.replies["list-panes"] = alone
    view.resize(120, 40)
    assert sized() == (120, False)
    view.close()


@pytest.mark.parametrize("after, sized", [
    pytest.param({"side": 38}, True, marks=pytest.mark.variant("its border dragged: the chat stayed narrow until the next resize")),
    pytest.param({"wide": 90}, False, marks=pytest.mark.variant("a narrower view sized the window: the two resized it in turn")),
])
def test_a_wider_sidebar_gives_the_chat_its_columns_back_in_the_same_window(control, psmux, monkeypatch, after, sized):
    psmux.answers["list-panes"] = (0, beside(), "")
    view = control.open()
    resized = []
    monkeypatch.setattr(view, "_resize", lambda: resized.append(1))
    view._laid_out(beside().splitlines())      # the chat has the view's 90 columns
    view._laid_out(beside(**after).splitlines())
    assert bool(resized) is sized
    view.close()


@pytest.mark.variant("a percent is a whole one: at some widths the sidebar's own size left the chat 3 columns short")
def test_the_view_and_the_sidebar_agree_on_every_width(psmux):
    """Else the sidebar's own look would undo what the view set, and the view that."""
    for columns in range(20, 500):
        window, percent = tmux.DIALECT.beside_sidebar(columns, sidebar_follow.SIDEBAR_COLUMNS)
        side = (window - 1) * percent // 100
        assert window - 1 - side == columns
        psmux.answers["display-message"] = (0, f"0\t2\t{side}\t{window}\t$3%1\n", "")
        tmux.DIALECT.fit_sidebar("%300001", sidebar_follow.SIDEBAR_COLUMNS, "left")
        assert not psmux.sent("resize-pane"), (columns, side, window)


HINT = b" " * 90 + b"right-aligned hint"


@pytest.mark.parametrize("history, capture, rows, aligned", [
    # Trimmed at its limit: its rows have moved up.
    pytest.param([b"row0", b"row1", b"", b"row3", b""], [b"row1", b"", b"", b"", b"row5"], None, False, id="moved",
                 marks=pytest.mark.variant("rows that moved, where sampled rows (blank ones) still seem to line up")),
    # A blank row where text now is: not a cut.
    pytest.param([b"row0", b"", b"row2"], [b"row0", b"row1", b"row2"], None, False, id="blank",
                 marks=pytest.mark.variant("a blank row is a prefix of any text: blank against text is no cut")),
    # A row whose text starts past the narrower pane's width, cut to blank: kept whole, as the row before it.
    pytest.param([b"x" * 100, HINT], [b"x" * 72, b""], [b"x" * 100, HINT], True, id="cut-blank",
                 marks=pytest.mark.variant("blank against text that starts past the cut is the cut, not a move")),
    # A coloured blank row and its cut: both blank, kept whole.
    pytest.param([b"\x1b[41m" + b" " * 90 + b"\x1b[0m"], [b"\x1b[41m" + b" " * 72 + b"\x1b[0m"],
                 [b"\x1b[41m" + b" " * 90 + b"\x1b[0m"], True, id="blank-cut",
                 marks=pytest.mark.variant("two blank rows that differ in bytes line up")),
])
def test_kept_history_lines_up_only_where_psmux_cut_it(history, capture, rows, aligned):
    """The history as kept is each row as first captured, the longer of it and psmux's cut, unless the capture's
    rows no longer line up with it: then they are the capture's."""
    assert pty_view.kept(history, capture, 72) == (capture if rows is None else rows, aligned)


def test_a_full_screen_programs_view_is_seeded_when_it_leaves_the_alternate_screen(control):
    """capture-pane gives only the alternate screen while a program has it."""
    control.replies.update({"display-message": state(alternate=1, height=2, history=0), "capture-pane": "a1\na2\n"})
    posted = queue.Queue()
    view = control.open()
    view.start_reading(posted.put)
    drawn = posted.get(True, 5)
    assert b"\x1b[?1049h" in drawn and b"a2" in drawn and b"\x1b[3J" not in drawn
    control.replies.update({"display-message": state(height=2, history=1), "capture-pane": "h\ns1\ns2\n"})
    control.lines.put(b"%output %1 \\033[?1049l\n")
    before, frame, again = seeded(posted)
    assert before == [] and frame == pty_view.history_frame(1) and b"h\x1b[m\r\ns1\x1b[m\r\ns2" in again
    view.close()


def test_what_is_typed_in_a_view_is_the_panes_last_input(psmux):
    """A control client's client_activity stands still; another process asks (pane_input)."""
    psmux.answers["list-clients"] = (0, "", "")
    psmux.panes[0][tmux.Psmux.TYPED] = "1500"
    assert (PANE_INPUT("%300001"), PANE_INPUT("%400001")) == (1500, None)


# ---- the rest of brindle ----

@pytest.fixture
def chat(psmux, running_sessions, db, tmp_path):
    """A root's chat in the active window of a 120-column session, a worker's in window @2."""
    def window(number, active):
        return psmux.pane("$3", "brindle_a", number, window_active=active, window_width="120", window_height="40",
                          window_zoomed_flag="0", pane_width="120")

    psmux.panes[0:1] = [window(1, "1"), window(2, "0")]
    ws = Workspace("w", str(tmp_path), "w", "main", "main", None, str(tmp_path), None, "brindle_a", 0)
    db.add_workspace(ws)
    db.add_agent(Agent("root", "w", "supervisor", "claude", None, "interactive", "idle", "%300001", None, 0))
    db.add_agent(Agent("work", "w", "developer", "claude", "root", "assign", "idle", "%300002", None, 0))
    return ws


@pytest.mark.parametrize("terminal", [
    pytest.param(True, marks=pytest.mark.variant("a sidebar on the chat's right, too wide, or taking its keys")),
    pytest.param(False, marks=pytest.mark.variant("a chat the app launches keeps its whole window"))])
def test_a_chat_launched_from_a_terminal_opens_with_the_sidebar_on_its_left(psmux, chat, db, monkeypatch, terminal):
    set_local(chat.repo_root, "sidebar", "bottom")      # not on psmux: the app's view makes room beside a chat only
    monkeypatch.setattr(agents, "TERMINAL_LAUNCH", terminal)
    agents._ensure_sidebar(db, "root", chat, "%300001")
    if not terminal:
        assert db.get_sidebar_pane("root") is None and not psmux.sent("new-window")
        return
    side = psmux.panes[-1]
    assert db.get_sidebar_pane("root") == "%300009" and side[agents.SIDEBAR_TAG] == "root"
    assert (side["window_id"], side["side"], side["pane_width"]) == ("@1", "left", "30")
    assert all("-d" in call for call in psmux.sent("new-window") + psmux.sent("join-pane"))     # the chat keeps the keys


def test_the_sidebar_keeps_its_width_and_goes_where_the_person_goes(psmux, chat, db, monkeypatch):
    monkeypatch.setattr(agents, "TERMINAL_LAUNCH", True)
    agents._ensure_sidebar(db, "root", chat, "%300001")
    first, second, side = psmux.panes[0], psmux.panes[1], psmux.panes[-1]
    keeper = sidebar_follow.SidebarKeeper("root", "%300009")
    keeper.look(db)
    del psmux.calls[:]
    side["pane_width"] = "45"           # the person drags the border
    keeper.look(db)
    assert side["pane_width"] == "45" and len(psmux.calls) == 1     # one call while nothing changed

    for pane in (first, side):
        pane.update(window_width="200", window_zoomed_flag="1")
    keeper.look(db)
    assert side["pane_width"] == "45" and not psmux.sent("resize-pane")     # it would unzoom the chat
    for pane in (first, side):
        pane["window_zoomed_flag"] = "0"
    keeper.look(db)
    assert side["pane_width"] == "30"

    def go(to, away):
        to["window_active"] = "1"
        for pane in away:
            pane["window_active"] = "0"

    go(second, [first, side])
    keeper.look(db)
    assert side["window_id"] == "@2"
    db.set_sidebar_pane("root", agents.SIDEBAR_DISMISSED)       # quit meanwhile: it stays where it is
    go(first, [second, side])
    keeper.look(db)
    assert side["window_id"] == "@2" and len(psmux.sent("new-window")) == 0


@pytest.mark.parametrize("theirs", [
    pytest.param("gone", marks=pytest.mark.variant("a crashed one was opened again every look")),
    pytest.param("there", marks=pytest.mark.variant("one that is there was sent a redraw every look"))])
def test_a_sidebar_leaves_another_supervisors_alone(psmux, chat, db, monkeypatch, theirs):
    """Two supervisors in one session, the person in the other's window: a sidebar of theirs
    that crashed isn't opened again every look, and one that is there isn't typed into."""
    monkeypatch.setattr(agents, "TERMINAL_LAUNCH", True)
    agents._ensure_sidebar(db, "root", chat, "%300001")
    first, side = psmux.panes[0], psmux.panes[-1]
    other = psmux.pane("$3", "brindle_a", 3, window_active="1", window_width="120", window_height="40",
                       window_zoomed_flag="0", pane_width="90")
    psmux.panes.append(other)
    db.add_agent(Agent("rootb", "w", "supervisor", "claude", None, "interactive", "idle", "%300003", None, 0))
    db.set_sidebar_pane("rootb", "%300008")
    if theirs == "there":
        psmux.panes.append({**other, "pane_id": "%8", "pane_width": "29", agents.SIDEBAR_TAG: "rootb"})
    first["window_active"] = side["window_active"] = "0"
    del psmux.calls[:]
    keeper = sidebar_follow.SidebarKeeper("root", "%300009")
    for _ in range(3):
        keeper.look(db)
    assert [c[0] for c in psmux.calls] == ["list-panes"] * 3
    assert side["window_id"] == "@1" and db.get_sidebar_pane("rootb") == "%300008"


@pytest.mark.variant("a pane or target that is gone, or in another session, joined or sized all the same")
@pytest.mark.parametrize("pane, target", [("%300007", "%300002"), ("%300001", "%300007"), ("%400001", "%300001")])
def test_no_chat_is_moved_for_a_sidebar_that_has_gone(psmux, chat, pane, target):
    with pytest.raises(tmux.TmuxError):
        tmux.move_pane(pane, target)
    assert not psmux.sent("join-pane") and not psmux.sent("resize-pane")


def test_a_crashed_sidebar_closes_its_pane_and_leaves_its_error_in_the_log(psmux, chat, monkeypatch, tmp_path, brindle_home):
    pane = tmux.split_left("%300001", str(tmp_path), [sys.executable, "-c", "raise SystemExit('it broke')"], {**os.environ})
    call, = psmux.sent("new-window")
    monkeypatch.setattr(tmux.Psmux, "own_pane", lambda self: pane)
    assert tmux.DIALECT.pane_main(list(call[call.index("--") + 5:])) == 1
    assert [p["pane_id"] for p in psmux.panes if p["session_id"] == "$3"] == ["%1", "%2"]
    assert "it broke" in (brindle_home / "sidebar.log").read_text()


@workaround
@pytest.mark.variant("with no override, the check looks for tmux where only psmux is installed")
def test_the_first_run_check_looks_for_psmux(psmux, monkeypatch):
    monkeypatch.delenv("BRINDLE_TMUX_BIN")
    monkeypatch.setattr(doctor.shutil, "which", lambda name, *a, **k: name if name == "psmux" else None)
    assert doctor.preflight("native") == []


@pytest.mark.variant("the override binary is what runs, not the name on PATH")
def test_the_first_run_check_takes_the_binary_brindle_runs(psmux, monkeypatch, tmp_path):
    exe = tmp_path / "elsewhere" / "psmux.exe"
    exe.parent.mkdir()
    exe.write_text("")
    exe.chmod(0o755)
    monkeypatch.setenv("BRINDLE_TMUX_BIN", str(exe))     # not on PATH: the override is what runs
    assert doctor.preflight("native") == []


# ---- scripts/tmux_conformance.py ----

@pytest.mark.parametrize("system, binary, forgiven", [
    pytest.param("linux", "tmux", False,
                 marks=pytest.mark.variant("psmux's resolutions applied to tmux would hide its failures")),
    ("win32", "psmux", True),
])
def test_conformance_picks_the_multiplexer(monkeypatch, system, binary, forgiven):
    path = Path(__file__).parents[1] / "scripts" / "tmux_conformance.py"
    spec = importlib.util.spec_from_file_location("tmux_conformance", path)
    script = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(script)
    monkeypatch.delenv("BRINDLE_TMUX_BIN", raising=False)
    name, found, known = script.multiplexer(system, which=lambda n: f"/fake/{n}")
    assert (name, found) == (binary, f"/fake/{binary}")
    assert bool(known) is forgiven
    assert known <= {case for case, _group, _fn in script.CASES}    # a renamed case loses its resolution
