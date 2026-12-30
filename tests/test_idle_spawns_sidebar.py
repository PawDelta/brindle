import os
import subprocess
import sys
from types import SimpleNamespace

from brindle import watch


class _Done(BaseException):
    """Ends the sidebar loop (it carries on past any Exception)."""


def test_an_unchanged_sidebar_refresh_starts_no_process(db, tmp_path, monkeypatch):
    """The sidebar loop itself, with nothing changing between refreshes: a
    session root, a worker waiting on the person in a worktree whose base
    branch was deleted, and a terminal that can't show the braid. Each idle
    refresh used to list the panes, read the waiting worker's screen, ask
    which terminal shows the sidebar and whether it is home (three tmux
    calls), recheck the braid, and run git status and a failing rev-list
    three times over: about 60 processes a minute per sidebar."""
    from brindle import agents, autopilot, git, sidebar_logo, tmux, view
    from brindle.db import Agent, Workspace

    for role in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{role}_NAME", "t")
        monkeypatch.setenv(f"GIT_{role}_EMAIL", "t@example.com")
    main, wt = tmp_path / "proj", tmp_path / "wt"
    main.mkdir()
    (main / "a.txt").write_text("a\n")
    git.run(["init", "-q", "-b", "main"], main)
    git.run(["add", "-A"], main)
    git.run(["commit", "-qm", "init"], main)
    git.run(["worktree", "add", "-q", "-b", "feat", str(wt)], main)
    server = tmux.current_server()
    db.add_workspace(Workspace("w0", str(main), "w0", "main", "main", None, str(main), None, "", 0))
    db.add_workspace(Workspace("w1", str(main), "w1", "worktree", "feat", "gone", str(wt), None, "", 0))
    db.add_agent(Agent("lead", "w0", "supervisor", "claude", None, "interactive", "idle", "%1", None, 0,
                       tmux_server=server))
    db.add_agent(Agent("work", "w1", "developer", "claude", "lead", "assign", "waiting", "%2", None, 0,
                       tmux_server=server))
    autopilot.set_goal(db, "lead", "Ship it", [("Tests pass", "false", None)])
    db.record_check(db.milestones("lead")[0].id, False, "nope")   # the goal line asks what's in flight

    # A tmux that answers what the sidebar asks, as a real process each time (each one counts):
    # a Python script, which runs on Windows too.
    fake = tmp_path / "bin" / "fake_tmux.py"
    fake.parent.mkdir()
    fake.write_text("import sys\nargs = ' '.join(sys.argv[1:])\n"
                    "for has, out in (('list-panes', '@1\\t%1\\t0\\t\\t\\t\\t\\t\\n@2\\t%2\\t0\\t\\t\\t\\t\\t\\n"
                    "@1\\t%9\\t0\\t\\t\\t\\t\\t\\n'),\n"
                    "                 ('client_tty', '/dev/ttys001\\n'), ('session_name', 'brindle_s\\n'),\n"
                    "                 ('#{session_attached}', '1\\n'),\n"
                    "                 ('capture-pane', 'Do you want to proceed?\\n'), ('#{pane_dead}', '0\\n')):\n"
                    "    if has in args:\n        sys.stdout.write(out)\n        break\n")
    # The braid asks `tmux` on PATH by name (POSIX only: Windows runs no file without an extension).
    (fake.parent / "tmux").write_text(f'#!/bin/sh\nexec "{sys.executable}" "{fake}" "$@"\n')
    (fake.parent / "tmux").chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake.parent}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("BRINDLE_TMUX_BIN", sys.executable)    # what _tmux finds installed
    argv = tmux._argv
    monkeypatch.setattr(tmux, "_argv", lambda server: [sys.executable, str(fake), *argv(server)[1:]])
    # The loop as tmux's hooks leave it (on psmux it also keeps the sidebar's place), on every platform.
    monkeypatch.setattr(tmux, "DIALECT", tmux.Dialect())
    monkeypatch.setenv("TMUX_PANE", "%9")
    monkeypatch.setattr(agents, "sidebar_root", lambda pane: "lead")
    monkeypatch.setattr(watch, "_cull_in_background", lambda: None)   # one a minute between sidebars
    monkeypatch.setattr(watch, "_start_status", lambda: None)
    monkeypatch.setattr(watch.watch_costs, "Feed", lambda root: SimpleNamespace(get=lambda: None))
    # What the loop asks of curses besides the screen: a stand-in, so it runs where Python has
    # no curses (Windows) as it does elsewhere.
    monkeypatch.setattr(watch, "curses", SimpleNamespace(
        curs_set=lambda *a: None, mousemask=lambda *a: None, has_colors=lambda: False,
        error=type("error", (Exception,), {}), A_NORMAL=0, A_BOLD=1 << 21, A_DIM=1 << 20, A_REVERSE=1 << 18,
        BUTTON1_CLICKED=1 << 2, BUTTON4_PRESSED=1 << 16, BUTTON5_PRESSED=1 << 22,
        REPORT_MOUSE_POSITION=1 << 27, KEY_MOUSE=409, KEY_RESIZE=410))
    clock = [2_000_000_000.0]
    monkeypatch.setattr(watch, "time", SimpleNamespace(time=lambda: clock[0], strftime=lambda f: "12:00"))
    monkeypatch.setattr(sidebar_logo, "time", SimpleNamespace(monotonic=lambda: clock[0]))

    refreshes, started, third, idle = [], [], [], []
    snapshot = view.snapshot
    monkeypatch.setattr(view, "snapshot", lambda *a, **k: refreshes.append(1) or snapshot(*a, **k))
    pilots, entry = [], view.autopilot_entry
    monkeypatch.setattr(view, "autopilot_entry", lambda *a, **k: pilots.append(entry(*a, **k)) or pilots[-1])
    popen = subprocess.Popen.__init__
    monkeypatch.setattr(subprocess.Popen, "__init__",
                        lambda self, args, *a, **k: started.append(args) or popen(self, args, *a, **k))

    def failed(what):
        raise AssertionError(what)     # a failed pass reads tmux again: it mustn't hide
    monkeypatch.setattr(watch, "_log_error", failed)

    def no_key():
        if len(refreshes) == 3 and not third:
            third.append(clock[0])
        clock[0] += watch.REFRESH_SECONDS
        if third and clock[0] - third[0] == 2 * watch.IDLE_SECONDS:
            started.clear()           # counted once the look's own follow-ups (home, viewer) are done ...
        if third and clock[0] - third[0] == 4 * watch.IDLE_SECONDS:
            idle.extend(started)      # ... across two git checks. Then a stage: its read keeps the panes,
            (wt / "b.txt").write_text("b\n")
            git.run(["add", "b.txt"], wt)
        if third and clock[0] - third[0] > watch.TMUX_LOOK_SECONDS + watch.REFRESH_SECONDS:
            raise _Done               # and the next look is still due a minute after the last one
        return -1

    class Screen:
        getch = staticmethod(no_key)

        def getmaxyx(self):
            return 24, 40

        def __getattr__(self, name):   # drawing: nothing to see
            return lambda *a: None

    try:
        watch._loop(Screen(), str(main), sidebar=True, logo=sidebar_logo.Braid((0, 0, 0), (8, 16)))
    except _Done:
        pass
    assert len(refreshes) == 5     # the stage's, then the look's
    assert pilots[-1]["milestones"][0]["status"] == "waiting"   # the worker is in flight
    assert idle == []
    assert any("capture-pane" in args for args in started)     # only a fresh look reads a screen
