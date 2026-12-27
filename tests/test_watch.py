import sqlite3
import sys

import pytest

from brindle import watch
from brindle.db import DB


def test_background_cull_keeps_one_sweep_in_flight(monkeypatch):
    """One sweep at a time in a sidebar, and one a minute between all the
    sidebars: each used to sweep on its own clock."""
    import threading
    from types import SimpleNamespace
    from unittest.mock import Mock

    clock = [2_000_000_000.0]
    monkeypatch.setattr(watch, "time", SimpleNamespace(time=lambda: clock[0]))
    thread = Mock()
    thread.is_alive.return_value = True
    monkeypatch.setattr(threading, "Thread", lambda **kwargs: thread)
    monkeypatch.setattr(watch, "_cull_thread", None, raising=False)
    watch._cull_in_background()
    watch._cull_in_background()
    assert thread.start.call_count == 1
    thread.is_alive.return_value = False
    clock[0] += 30                        # another sidebar's minute is up: this one's sweep counts
    monkeypatch.setattr(watch, "_cull_thread", None)
    watch._cull_in_background()
    assert thread.start.call_count == 1
    clock[0] += watch.CULL_SECONDS - 30
    watch._cull_in_background()
    assert thread.start.call_count == 2


@pytest.fixture(scope="module")
def four_sessions(tmp_path_factory):
    """A repo's main checkout and three session worktrees, each with a
    tracked file below its root; built once, with its own git identity.
    s1 has a build tree a tracked src/.gitignore ignores and empty nested
    folders, s2 a commit its upstream (``upstream/review``, on another
    remote) lacks and a log file ignored by the excludes file (a symlink)
    that a config included by an escaped path names, s3 a v4 index."""
    from brindle import git

    base = tmp_path_factory.mktemp("sessions")
    with pytest.MonkeyPatch.context() as mp:
        for role in ("AUTHOR", "COMMITTER"):
            mp.setenv(f"GIT_{role}_NAME", "t")
            mp.setenv(f"GIT_{role}_EMAIL", "t@example.com")
        for k in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"):
            mp.delenv(k, raising=False)
        main = base / "proj"
        (main / "src").mkdir(parents=True)
        (main / "src" / "mod.py").write_text("x = 1\n")
        (main / "src" / ".gitignore").write_text("build/\n")
        git.run(["init", "-q", "-b", "main"], main)
        git.run(["add", "-A"], main)
        git.run(["commit", "-qm", "init"], main)
        (base / "excludes.target").write_text("*.log\n")
        (base / "excludes").symlink_to(base / "excludes.target")
        # git writes a path with a quote in it escaped; Windows file names can't hold one
        included = base / ('extra q.gitconfig' if sys.platform == "win32" else 'extra "q".gitconfig')
        included.write_text(f"[core]\n\texcludesFile = {(base / 'excludes').as_posix()}\n")
        git.run(["config", "include.path", str(included)], main)
        for i in (1, 2, 3):
            git.run(["worktree", "add", "-q", "-b", f"brindle/session-{i}", str(base / f"s{i}")], main)
        (base / "s1" / "src" / "build" / "out").mkdir(parents=True)
        (base / "s1" / "src" / "build" / "out" / "app.bin").write_text("built\n")
        (base / "s1" / "empty" / "nested" / "deep").mkdir(parents=True)
        s2 = base / "s2"
        (s2 / "src" / "two.py").write_text("y = 1\n")
        (s2 / "src" / "logs").mkdir()
        (s2 / "src" / "logs" / "debug.log").write_text("log\n")
        git.run(["add", "-A"], s2)
        git.run(["commit", "-qm", "two"], s2)
        for key, value in (("remote.upstream.url", str(base / "elsewhere.git")),
                           ("remote.upstream.fetch", "+refs/heads/*:refs/remotes/upstream/*"),
                           ("branch.brindle/session-2.remote", "upstream"),
                           ("branch.brindle/session-2.merge", "refs/heads/review")):
            git.run(["config", key, value], s2)
        git.run(["update-ref", "refs/remotes/upstream/review", "HEAD~1"], s2)
        git.run(["update-index", "--index-version", "4"], base / "s3")
    return [main, *(base / f"s{i}" for i in (1, 2, 3))]


def _sidebar(db, paths, monkeypatch):
    """The sessions in ``db``, a fake clock for the view, and a list every
    process brindle starts is recorded in."""
    from types import SimpleNamespace

    from brindle import agents, spawn, status_cache, tmux, view
    from brindle.db import Agent, Workspace

    root = str(paths[0])
    for i, path in enumerate(paths):
        kind, base = ("main", None) if i == 0 else ("worktree", "main")
        db.add_workspace(Workspace(f"w{i}", root, f"w{i}", kind, f"b{i}", base, str(path), None, "", 0))
        db.add_agent(Agent(f"lead{i}", f"w{i}", "supervisor", "claude", None, "interactive", "idle",
                           f"%{i}", None, 0))
    panes = tmux.PaneSnapshot(tmux.current_server())
    panes.update({f"%{i}": True for i in range(len(paths))})
    monkeypatch.setattr(agents, "is_alive", lambda a, panes=None: True)
    monkeypatch.setattr(agents, "reconcile", lambda db, a, samples=1: a)
    clock = [2_000_000_000.0]
    monkeypatch.setattr(view, "time", SimpleNamespace(time=lambda: clock[0]))
    status_cache.clear()
    started: list = []
    guard = spawn._guard
    monkeypatch.setattr(spawn, "_guard", lambda argv: (started.append(argv), guard(argv))[1])

    def refresh():
        clock[0] += watch.IDLE_SECONDS
        return {ws["id"]: ws for ws in view.snapshot(db, root, panes=panes)}
    return refresh, started


@pytest.mark.slow("checks index, ignore, and upstream state with real Git across four sessions")
def test_an_idle_sidebar_starts_no_git_until_something_changes(db, four_sessions, monkeypatch):
    """Forty idle minutes of refreshes (eight safety looks) of four quiet
    sessions, counted from just after the sidebar's first look, start no
    process: the safety look used to run git status and rev-list in every
    worktree, in every sidebar. What git would see still shows: an upstream
    on another remote moving at once; at the next safety look, a file new in
    an old empty folder deep down, an edit below the root in a v4 index
    (which compresses its paths), a folder no longer ignored and a file new
    in it afterwards, and a file no longer ignored once the excludes file is
    edited through its symlink, though the first look couldn't learn which
    files those are (git busy). The global config is /dev/null, which
    every process writing to it touches: still nothing to ask git."""
    import os
    from pathlib import Path

    from brindle import git, status_cache

    s1, s2, s3 = four_sessions[1:]
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    refresh, started = _sidebar(db, four_sessions, monkeypatch)
    first = refresh()
    started.clear()
    for _ in range(int(2400 / watch.IDLE_SECONDS)):
        Path(os.devnull).write_text("noise\n")     # another process's output, thrown away
        shown = refresh()
    assert started == []
    assert shown == first
    assert status_cache.cached_status(s2, "main", now=0).unpushed == 1

    def safety_look():
        for _ in range(int(status_cache.TTL / watch.IDLE_SECONDS)):
            shown = refresh()
        return [shown[f"w{i}"]["dirty"] for i in (1, 2, 3)]

    new, edited = s1 / "empty" / "nested" / "deep" / "new.txt", s3 / "src" / "mod.py"
    rules, built = s1 / "src" / ".gitignore", s1 / "src" / "build" / "out" / "two.bin"
    excludes = s1.parent / "excludes"
    try:
        git.run(["update-ref", "refs/remotes/upstream/review", "HEAD"], s2)   # a fetch, say
        refresh()
        assert status_cache.cached_status(s2, "main", now=0).unpushed == 0
        new.write_text("new\n")
        edited.write_text("x = 2\n")                 # the roots and their entries are untouched
        assert safety_look() == [1, 0, 1]
        rules.write_text("")                         # src/build/ is no longer ignored ...
        assert safety_look()[0] == 3                 # ... (.gitignore, build/out/app.bin)
        built.write_text("built\n")                  # ... and a file new in it shows too
        assert safety_look()[0] == 4
        status_cache.clear()                         # a sidebar opening while git is busy for s2's config
        busy, run = [True], git.run

        def busy_once(args, cwd, *a, **k):
            if args[:2] == ["config", "--list"] and str(cwd) == str(s2) and busy[0]:
                busy[0] = False
                raise git.GitBusy("no room")
            return run(args, cwd, *a, **k)
        monkeypatch.setattr(git, "run", busy_once)
        refresh()
        excludes.write_text("")
        assert safety_look()[1] == 1                 # src/logs/debug.log: git looked, no list being known
        started.clear()
        assert safety_look()[1] == 1 and started == []   # the list known again: a quiet look asks nothing
    finally:
        for gone in (new, built):
            gone.unlink(missing_ok=True)
        edited.write_text("x = 1\n")
        rules.write_text("build/\n")
        excludes.write_text("*.log\n")
        git.run(["update-ref", "refs/remotes/upstream/review", "HEAD~1"], s2)


@pytest.mark.parametrize("newer_schema", [pytest.param(False, marks=pytest.mark.variant(
    "a legacy agents table must migrate without losing rows and remain writable after reopening")), True],
    ids=["older", "newer"])
def test_old_databases_are_migrated(tmp_path, newer_schema):
    path = tmp_path / "old.db"
    con = sqlite3.connect(path)
    if newer_schema:
        con.execute("PRAGMA user_version=2147483647")
        with pytest.raises(RuntimeError):
            DB(str(path))
        assert con.execute("PRAGMA user_version").fetchone()[0] == 2147483647
        assert con.execute("SELECT name FROM sqlite_master").fetchall() == []
        con.close()
        return
    con.executescript("""
        CREATE TABLE agents (id TEXT PRIMARY KEY, workspace_id TEXT NOT NULL, profile TEXT NOT NULL,
          provider TEXT NOT NULL, parent_id TEXT, mode TEXT NOT NULL, status TEXT NOT NULL,
          tmux_window TEXT NOT NULL, result TEXT, created_at REAL NOT NULL);
        INSERT INTO agents VALUES ('a','w','p','claude',NULL,'assign','idle','@1',NULL,7.0);
    """)
    con.commit(); con.close()
    db = DB(str(path))
    a = db.get_agent("a")
    assert a.status_since is None and a.status == "idle"
    db.set_status("a", "processing")
    assert db.get_agent("a").status_since is not None
    db.conn.close()
    reopened = DB(str(path))
    assert reopened.conn.execute("PRAGMA user_version").fetchone()[0] > 0
    assert reopened.get_agent("a").status == "processing"
    reopened.conn.close()


class _Screen:
    """Records what the header draws; like curses, refuses to write past the right edge."""

    def __init__(self, w: int):
        self.w, self.cells = w, {}

    def addstr(self, y, x, s, attr=0):
        assert x + len(s) <= self.w, (x, s, self.w)
        for i, ch in enumerate(s):
            self.cells[(y, x + i)] = (ch, attr)

    def addnstr(self, y, x, s, n, attr=0):
        self.addstr(y, x, s[:max(0, n)], attr)

    def row(self, y):
        return "".join(self.cells.get((y, x), (" ", 0))[0] for x in range(self.w)).rstrip()


STYLES = {"accent": 1, "bold": 2, "dim": 3, "strand_o": 4, "strand_p": 5,
          "strand_g": 6, "strand_b": 7}


def test_header_leaves_the_braid_cells_to_the_image_or_draws_the_lens():
    # No sixel (braid=0), or too narrow for the name beside the image: the lens,
    # in the same three rows, with the name beside it.
    for w, braid in ((30, 0), (14, 8)):
        screen = _Screen(w)
        assert watch._draw_logo(screen, w, STYLES, braid) == watch._header_rows(18, w, braid) == 4
        assert "╭" in screen.row(0) and "┿" in screen.row(1) and "╰" in screen.row(2)
    screen = _Screen(30)
    watch._draw_logo(screen, 30, STYLES, 0)
    assert screen.row(1).index("brindle") == screen.row(2).index("v") == 10
    screen = _Screen(30)
    assert watch._draw_logo(screen, 30, STYLES, braid=8) == watch._header_rows(18, 30, 8) == 4
    assert not [cell for cell in screen.cells if cell[0] < 3 and cell[1] <= 8]
    assert screen.row(1).index("brindle") == screen.row(2).index("v") == 10
    assert screen.row(3).lstrip().startswith("─")


def test_errors_go_to_a_log_file_not_over_the_screen(brindle_home, capsys):
    import logging

    root = logging.getLogger()
    handlers, level = list(root.handlers), root.level
    try:
        watch._log_to_file()
        try:
            raise TypeError("boom")
        except TypeError:
            logging.getLogger("brindle.view").exception("brindle: couldn't read usage")
        for h in root.handlers:
            h.flush()
    finally:
        for h in root.handlers[len(handlers):]:
            h.close()
        root.handlers[:], root.level = handlers, level
    assert "TypeError: boom" in (brindle_home / "watch.log").read_text()
    assert "boom" not in capsys.readouterr().err


@pytest.mark.skipif(sys.platform != "win32", reason="drives the dashboard through a Windows console and PDCurses")
@pytest.mark.slow("runs the dashboard in a console of its own, fed real console input")
@pytest.mark.variant("the real PDCurses dashboard and its wheel mask: only Windows runs it")
def test_the_dashboard_draws_and_answers_in_a_windows_console(db, tmp_path):
    """With windows-curses the real dashboard draws in a console, and answers
    keys, the mouse wheel, a click, a resize and the keypad's Enter, whose
    attach leaves curses and comes back; inside a psmux pane the attach says
    why not (tests/watch_console.py)."""
    import json
    from pathlib import Path

    import watch_console

    from brindle import spawn
    from brindle.db import Agent, Workspace

    db.add_workspace(Workspace("w", str(tmp_path), "w", "main", "main", None, str(tmp_path), "s", "", 0))
    for i in range(40):     # more rows than the console has, so there is something to scroll
        db.add_agent(Agent(f"agent{i:02}", "w", "developer", "claude", None, "interactive", "idle",
                           f"%{i}", None, 0))
    out = tmp_path / "console.json"
    child = spawn.start([sys.executable, str(Path(watch_console.__file__)), "drive", str(out)],
                        creationflags=0x10)     # CREATE_NEW_CONSOLE
    try:
        code = child.wait(60)
    finally:
        child.kill()
    assert out.exists(), f"the console child ended with {code} and reported nothing"
    result = json.loads(out.read_text(encoding="utf-8"))
    stacks = out.with_suffix(".stacks")
    seen = "\n".join([f"exit {code}, passed {result['passed']}", *result["screen"], *result["waited"],
                      str(result["error"]),
                      result["log"], stacks.read_text() if stacks.exists() else ""])
    assert result["passed"] == watch_console.STEPS, seen
    assert result["error"] is None and result["started"] is True and "Traceback" not in result["log"], seen


def test_idle_sidebar_ticks_do_no_work(brindle_home, monkeypatch):
    """An idle minute (30 ticks 2 s apart, a minute rollover, one outside commit) skips quiet ticks."""
    import collections
    import time as t
    from types import SimpleNamespace

    from brindle import watch_costs
    n, now, seen, db = collections.Counter(), [1_700_000_000 - 1_700_000_000 % 60 + 31.0], [], DB()
    hit = lambda name, result=None: lambda *a, **k: (n.update([name]), result and result())[1]  # noqa: E731
    class Scr:
        timeout = clear = lambda *a: None
        getmaxyx = lambda self: (30, 60)  # noqa: E731

        def getch(self):
            seen.append(n["snapshot"])
            now[0] += watch.REFRESH_SECONDS
            if len(seen) == 3:  # another process commits
                with sqlite3.connect(db.path) as other:
                    other.execute("CREATE TABLE poke (x)")
            return ord("q") if len(seen) > 30 else -1

    for target, value in {
        "curses.curs_set": hit("x"), "curses.mousemask": hit("x"), "brindle.watch._styles": lambda bg=None: {},
        "brindle.watch._start_status": lambda: None, "brindle.watch._cull_in_background": hit("x"),
        "brindle.watch.DB": hit("db", lambda: db), "brindle.watch.render": hit("render", list),
        "brindle.watch_costs.local": hit("spend", watch_costs.Local),
        "brindle.upgrade.InstallWatch": lambda since=None: SimpleNamespace(changed=lambda: False),
        "brindle.tmux.list_panes": hit("panes", dict), "brindle.view.snapshot": hit("snapshot", list),
        "brindle.view.autopilot_entry": hit("x"), "brindle.sidebar_logo.viewer": hit("viewer", str),
        "brindle.watch._paint": hit("paint"),
        "brindle.watch.time": SimpleNamespace(time=lambda: now[0], localtime=t.localtime,
                                              strftime=lambda f, s=None: t.strftime(f, s or t.localtime(now[0]))),
    }.items():
        monkeypatch.setattr(target, value)
    watch._loop(Scr(), None)
    assert n["db"] == 1 and n["paint"] == 2  # one open; first frame + minute rollover
    assert max(n["snapshot"], n["spend"], n["render"], n["viewer"]) <= 8  # each was 31 before
    assert seen[2] == seen[1] and seen[3] == seen[2] + 1  # idle: nothing; the commit: a refresh


@pytest.mark.skipif(sys.platform == "win32", reason="who is viewing a sidebar is tmux's to say: on psmux (Windows) it is never asked, and never counts as unseen")
def test_nobody_viewing_commits_bring_no_read_until_a_viewer_appears(brindle_home, monkeypatch):
    """A sidebar no client shows, with a commit every tick: no view read and no
    drawing, while its notices, come-home check and org poll pace go on; a
    client appearing reads at once, also one coming back with nothing committed."""
    import collections
    import time as t
    from types import SimpleNamespace

    from brindle import tmux, watch_costs
    from brindle.db import Agent, Workspace
    start = 1_700_000_000.0
    n, now, db, ticks, reads, shown_at = collections.Counter(), [start], DB(), [0], [], []
    viewing, back, stale_touches = [""], [], []

    def panes(server=None):
        if server == "hung":
            n["hung"] += 1
            raise tmux.TmuxTimeout("tmux list-panes didn't answer")
        n["listed"] += 1
        found = tmux.PaneSnapshot(tmux.current_server())
        found.update({"%5": True} if ticks[0] < 32 else {})
        return found
    hit = lambda name: lambda *a, **k: n.update([name])  # noqa: E731
    # Another session of the repo at work, outside this sidebar's own tree.
    db.add_workspace(Workspace("w", "/repo", "w", "main", "main", None, "/repo", None, "", 0))
    for i in (1, 2):   # busy rows on a hung server, asked about first
        db.add_agent(Agent(f"stuck{i}", "w", "supervisor", "claude", None, "interactive", "processing", f"%{i}",
                           None, 0, tmux_server="hung"))
    db.add_agent(Agent("other", "w", "supervisor", "claude", None, "interactive", "processing", "%5", None, 0,
                       tmux_server=tmux.current_server()))
    # An idle agent of another repo on another tmux server: not this sidebar's to ask about.
    db.add_workspace(Workspace("x", "/else", "x", "main", "main", None, "/else", None, "", 0))
    db.add_agent(Agent("far", "x", "supervisor", "claude", None, "interactive", "idle", "%7", None, 0,
                       tmux_server="elsewhere"))

    class Scr:
        timeout = clear = lambda *a: None
        getmaxyx = lambda self: (30, 60)  # noqa: E731

        def getch(self):
            ticks[0] += 1
            now[0] += watch.REFRESH_SECONDS
            if ticks[0] <= 30:
                with sqlite3.connect(db.path) as other:   # an agent at work
                    other.execute("INSERT INTO events (ts, kind) VALUES (?, 'test')", (now[0],))
            if ticks[0] == 30:   # a client attaches
                viewing[0] = "tty"
                shown_at.append((now[0], len(reads), n.copy()))
            if ticks[0] == 32:   # and leaves; nothing is committed from here on
                viewing[0] = ""
            if ticks[0] in (65, 125):   # the other agent's pane is long gone, its row still "processing"
                stale_touches.append(n["touch"])
            if ticks[0] == 126:
                viewing[0] = "tty"
                back.append((now[0], len(reads)))
            return ord("q") if ticks[0] > 128 else -1

    for target, value in {
        "curses.curs_set": lambda *a: None, "curses.mousemask": lambda *a: None,
        "brindle.watch._styles": lambda bg=None: {},
        "brindle.watch._start_status": lambda: SimpleNamespace(saved=None),
        "brindle.pro.status.deliver_ended": lambda *a: None, "brindle.pro.status.touch": hit("touch"),
        "brindle.tmux.window_alive": lambda *a, **k: n.update(["remote"]) or False,
        "brindle.watch._cull_in_background": lambda: None, "brindle.watch.DB": lambda: db,
        "brindle.watch_costs.local": lambda *a: watch_costs.Local(), "brindle.watch.render": lambda *a, **k: [],
        "brindle.upgrade.InstallWatch": lambda since=None: SimpleNamespace(changed=lambda: False),
        "brindle.tmux.list_panes": panes, "brindle.tmux.shared_panes": panes,
        "brindle.agents.sidebar_root": lambda pane: "lead", "brindle.agents.sidebar_come_home": hit("home"),
        "brindle.agents.quit_later": lambda root: None, "brindle.check_scope.deliver_notice": hit("notice"),
        "brindle.view.snapshot": lambda *a, **k: reads.append(now[0]) or [],
        "brindle.view.autopilot_entry": lambda *a, **k: None,
        "brindle.sidebar_logo.viewer": lambda: viewing[0], "brindle.watch._paint": hit("paint"),
        "brindle.watch.time": SimpleNamespace(time=lambda: now[0], localtime=t.localtime,
                                              strftime=lambda f, s=None: t.strftime(f, s or t.localtime(now[0]))),
    }.items():
        monkeypatch.setattr(target, value)
    watch._loop(Scr(), "/repo", sidebar=True)
    appeared, unseen_reads, unseen = shown_at[0]
    assert unseen_reads == 0 and unseen["paint"] == 0
    assert unseen["notice"] >= 2 and unseen["home"] >= 10 and unseen["touch"] >= 1
    assert unseen["listed"] <= 2 and unseen["hung"] == 1 and n["remote"] == 0
    assert reads[0] == appeared and n["paint"] >= 1
    returned, before = back[0]
    assert reads[before] == returned
    assert stale_touches[0] == stale_touches[1]


@pytest.mark.parametrize("answer, seen", [
    pytest.param("1|0||/dev/ttys004", True, id="the app's view of a linked window"),
    pytest.param("0|0||", False, id="no client"),
])
def test_nobody_viewing_is_only_what_tmux_says_it_is(monkeypatch, answer, seen):
    from brindle import sidebar_logo

    monkeypatch.setenv("TMUX_PANE", "%1")
    monkeypatch.setattr(sidebar_logo, "_tmux_format", lambda fmt: answer if "window_active_clients_list" in fmt else "")
    viewer = sidebar_logo.viewer()
    assert viewer is not None
    assert bool(viewer) is seen


def test_nothing_changed_means_no_full_read_until_an_event_or_a_git_change(brindle_home, tmp_path, monkeypatch):
    """A quiet sidebar reads the view once, not on every 10 s tick, and the tmux look
    is out of reach here, so only what can change reads. Over a minute of ticks
    with a minute rollover, and a first idle check before the event: a new event
    brings a read at once; a file staged in a shown worktree (git's own files move)
    within an idle check; an unstaged edit deep in a tracked folder, which no
    stamp shows, within the status cache's safety look (TTL after its last count).
    Losing and restoring the .git pointer each brings one read."""
    import time as t
    from types import SimpleNamespace

    from brindle import git, status_cache, watch_costs
    for role in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{role}_NAME", "t")
        monkeypatch.setenv(f"GIT_{role}_EMAIL", "t@example.com")
    repo = tmp_path / "wt"
    repo.mkdir()
    git.run(["init", "-q", "-b", "main", "--separate-git-dir", str(tmp_path / "gitdir")], repo)
    (repo / "a.txt").write_text("a\n")
    (repo / "sub" / "deep").mkdir(parents=True)
    (repo / "sub" / "deep" / "x.txt").write_text("x\n")
    git.run(["add", "-A"], repo)
    git.run(["commit", "-qm", "init"], repo)
    dotgit = repo / ".git"
    pointer = dotgit.read_text()
    shown = [{"path": str(repo), "base_branch": "main", "agents": []}]
    start = 1_700_000_000 - 1_700_000_000 % 60 + 29.0
    now, reads, marks, db = [start], [], {}, DB()
    ticks = [0]

    class Scr:
        timeout = clear = lambda *a: None
        getmaxyx = lambda self: (30, 60)  # noqa: E731

        def getch(self):
            ticks[0] += 1
            now[0] += watch.REFRESH_SECONDS
            if ticks[0] == 8:  # another process records an event, after the first idle check
                with sqlite3.connect(db.path) as other:
                    other.execute("INSERT INTO events (ts, kind) VALUES (?, 'test')", (now[0],))
                marks["event"] = now[0]
            if ticks[0] == 20:  # the person stages a file in the shown worktree
                (repo / "b.txt").write_text("b\n")
                git.run(["add", "b.txt"], repo)
                marks["git"] = now[0]
            if ticks[0] == 100:  # an unstaged edit two folders down: the stamps don't move
                (repo / "sub" / "deep" / "x.txt").write_text("changed\n")
                marks["nested"] = now[0]
            if ticks[0] == 185:
                dotgit.unlink()
                marks["unreadable"] = now[0]
            if ticks[0] == 210:
                dotgit.write_text(pointer)
                marks["restored"] = now[0]
            return ord("q") if ticks[0] > 235 else -1

    def snapshot(*a, **k):
        try:
            dirty = len(status_cache.cached_status(repo, "main", now=now[0]).dirty_files)
        except git.GitError:
            dirty = None
        reads.append((now[0], dirty))
        if len(reads) == 2:
            with sqlite3.connect(db.path) as other:
                other.execute("INSERT INTO events (ts, kind) VALUES (?, 'test')", (now[0],))
        return shown

    for target, value in {
        "curses.curs_set": lambda *a: None, "curses.mousemask": lambda *a: None,
        "brindle.watch._styles": lambda bg=None: {}, "brindle.watch._start_status": lambda: None,
        "brindle.watch._cull_in_background": lambda: None, "brindle.watch.DB": lambda: db,
        "brindle.watch_costs.local": lambda *a: watch_costs.Local(), "brindle.watch.render": lambda *a, **k: [],
        "brindle.upgrade.InstallWatch": lambda since=None: SimpleNamespace(changed=lambda: False),
        "brindle.tmux.list_panes": dict, "brindle.tmux.shared_panes": dict,
        "brindle.watch.TMUX_LOOK_SECONDS": 10 ** 9,
        "brindle.view.snapshot": snapshot,
        "brindle.view.autopilot_entry": lambda *a, **k: None,
        "brindle.sidebar_logo.viewer": lambda: "tty", "brindle.watch._paint": lambda *a: None,
        "brindle.status_cache.time": SimpleNamespace(time=lambda: now[0], time_ns=lambda: int(now[0] * 1e9),
                                                     monotonic=t.monotonic),
        "brindle.watch.time": SimpleNamespace(time=lambda: now[0], localtime=t.localtime,
                                              strftime=lambda f, s=None: t.strftime(f, s or t.localtime(now[0]))),
    }.items():
        monkeypatch.setattr(target, value)
    watch._loop(Scr(), None)
    # The commit made during the second read is not in its rows: read at the next tick.
    assert reads.pop(2)[0] - marks["event"] <= watch.REFRESH_SECONDS
    times = [at for at, _ in reads]
    assert len([at for at in times if at < marks["unreadable"]]) == 4
    assert times[0] == start and times[1] == marks["event"]          # no read at the first idle check
    assert 0 <= times[2] - marks["git"] <= watch.IDLE_SECONDS + watch.REFRESH_SECONDS
    assert status_cache.TTL <= times[3] - times[2] <= status_cache.TTL + watch.IDLE_SECONDS + watch.REFRESH_SECONDS
    assert reads[3][1] == reads[2][1] + 1        # the unstaged edit is in the count it reads
    assert [dirty for at, dirty in reads if marks["unreadable"] <= at < marks["restored"]] == [None]
    assert [dirty for at, dirty in reads if at >= marks["restored"]] == [reads[3][1]]


@pytest.mark.variant("a stage that lands between git's count and the fingerprint taken after it")
def test_a_change_between_a_count_and_its_baseline_is_pending(brindle_home, tmp_path, monkeypatch):
    """A file staged after the view counted its worktree, but before the sidebar
    takes its baseline, is a change the view did not show: the first idle check
    reads it, rather than taking the count's stamp for the current one."""
    import time as t
    from types import SimpleNamespace

    from brindle import git, status_cache, watch_costs
    for role in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{role}_NAME", "t")
        monkeypatch.setenv(f"GIT_{role}_EMAIL", "t@example.com")
    repo = tmp_path / "wt"
    repo.mkdir()
    git.run(["init", "-q", "-b", "main"], repo)
    (repo / "a.txt").write_text("a\n")
    git.run(["add", "-A"], repo)
    git.run(["commit", "-qm", "init"], repo)
    shown = [{"path": str(repo), "base_branch": "main", "agents": []}]
    start = 1_700_000_000 - 1_700_000_000 % 60 + 29.0
    now, reads, db, ticks = [start], [], DB(), [0]

    real_compute = status_cache._compute_status
    staged = []

    def compute(*a, **k):                        # a stage right after git counted, before the fingerprint
        st = real_compute(*a, **k)
        if not staged:
            staged.append(True)
            (repo / "b.txt").write_text("b\n")
            git.run(["add", "b.txt"], repo)
        return st

    monkeypatch.setattr(status_cache, "_compute_status", compute)

    def snapshot(*a, **k):
        dirty = len(status_cache.cached_status(repo, "main", now=now[0]).dirty_files)
        reads.append((now[0], dirty))
        return shown

    class Scr:
        timeout = clear = lambda *a: None
        getmaxyx = lambda self: (30, 60)  # noqa: E731

        def getch(self):
            ticks[0] += 1
            now[0] += watch.REFRESH_SECONDS
            return ord("q") if ticks[0] > 8 else -1

    for target, value in {
        "curses.curs_set": lambda *a: None, "curses.mousemask": lambda *a: None,
        "brindle.watch._styles": lambda bg=None: {}, "brindle.watch._start_status": lambda: None,
        "brindle.watch._cull_in_background": lambda: None, "brindle.watch.DB": lambda: db,
        "brindle.watch_costs.local": lambda *a: watch_costs.Local(), "brindle.watch.render": lambda *a, **k: [],
        "brindle.upgrade.InstallWatch": lambda since=None: SimpleNamespace(changed=lambda: False),
        "brindle.tmux.list_panes": dict, "brindle.tmux.shared_panes": dict,
        "brindle.watch.TMUX_LOOK_SECONDS": 10 ** 9,
        "brindle.view.snapshot": snapshot,
        "brindle.view.autopilot_entry": lambda *a, **k: None,
        "brindle.sidebar_logo.viewer": lambda: "tty", "brindle.watch._paint": lambda *a: None,
        "brindle.status_cache.time": SimpleNamespace(time=lambda: now[0], time_ns=lambda: int(now[0] * 1e9),
                                                     monotonic=t.monotonic),
        "brindle.watch.time": SimpleNamespace(time=lambda: now[0], localtime=t.localtime,
                                              strftime=lambda f, s=None: t.strftime(f, s or t.localtime(now[0]))),
    }.items():
        monkeypatch.setattr(target, value)
    watch._loop(Scr(), None)
    assert len(reads) == 2                       # the count the stage raced with is unbaselined: read at the first idle check
    assert reads[1][0] - reads[0][0] <= watch.IDLE_SECONDS + watch.REFRESH_SECONDS
    assert reads[1][1] == reads[0][1] + 1        # the first count had nothing staged; the next read has it


def _repo_on_main(tmp_path, monkeypatch):
    from brindle import git
    for role in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{role}_NAME", "t")
        monkeypatch.setenv(f"GIT_{role}_EMAIL", "t@example.com")
    repo = tmp_path / "wt"
    repo.mkdir()
    git.run(["init", "-q", "-b", "main"], repo)
    (repo / "a.txt").write_text("a\n")
    git.run(["add", "-A"], repo)
    git.run(["commit", "-qm", "init"], repo)
    return repo


@pytest.mark.variant("a base that is missing, or comes back while git is failing on it")
def test_a_deleted_base_baseline_is_the_stamp_the_view_read(brindle_home, tmp_path, monkeypatch):
    """A worktree whose base names no commit fails without git: the baseline its
    read showed is the live stamp, so the next idle check (same stamp) stays quiet
    and a ref move (a new stamp) reads again. A base restored while git was failing
    on it is not what the read showed: that baseline differs from the live stamp.
    So does a checkout removed right after its count, until a read shows it gone."""
    from brindle import git, status_cache, view
    from brindle.db import Workspace
    repo = _repo_on_main(tmp_path, monkeypatch)
    real_compute = status_cache._compute_status

    def restored_while_failing(*a, **k):
        try:
            return real_compute(*a, **k)
        finally:
            git.run(["branch", "back", "main"], repo)

    monkeypatch.setattr(status_cache, "_compute_status", restored_while_failing)
    with pytest.raises(git.GitError):
        status_cache.cached_status(repo, "back", now=1_700_000_000.0)
    assert status_cache.observed(repo) != status_cache.stamp(repo, "back", now=1_700_000_000.0)

    monkeypatch.setattr(status_cache, "_compute_status", real_compute)
    try:
        status_cache.cached_status(repo, "gone", now=1_700_000_000.0)
    except git.GitError:
        pass
    assert status_cache.observed(repo) == status_cache.stamp(repo, "gone", now=1_700_000_000.0)

    ws = Workspace("w", str(repo), "w", "worktree", "main", "main", str(repo), None, "", 0)
    shown = [{"path": ws.path, "base_branch": ws.base_branch}]
    assert view.git_counts(ws).dirty == 0
    repo.rename(tmp_path / "removed")   # not rmtree: Windows won't delete git's read-only objects
    assert watch._git_observed(shown) != watch._git_stamp(shown)
    assert view.git_counts(ws).dirty is None
    assert watch._git_observed(shown) == watch._git_stamp(shown)


@pytest.mark.variant("a count that comes due between the view's read and the idle check")
def test_a_safety_look_due_after_the_view_read_is_a_change(brindle_home, tmp_path, monkeypatch):
    """A count that was fresh when the view read it, and came due before the idle
    check, differs from that read's baseline: the nested edit is read then."""
    from brindle import status_cache
    repo = _repo_on_main(tmp_path, monkeypatch)
    t0 = 1_700_000_000.0
    status_cache.cached_status(repo, "main", now=t0)
    status_cache.cached_status(repo, "main", now=t0 + 1)     # a fresh entry, read by the view
    assert status_cache.observed(repo) == status_cache.stamp(repo, "main", now=t0 + 1)
    assert status_cache.stamp(repo, "main", now=t0 + status_cache.TTL + 1) != status_cache.observed(repo)
