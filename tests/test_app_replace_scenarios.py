"""Replacing brindle.app while brindle runs: one scenario per way it broke.

Finder replaces an app by deleting it and writing the new copy file by file;
anything started from the bundle in that window is killed by macOS, and Finder
then abandons the copy and deletes it, leaving no app (2026-12-03 and 12-04,
app/docs/rca-2026-12-03-app-replaced-while-running.md). A copy fresh from the
website carries a quarantine mark, and macOS offered to move it to the Trash
when brindle's hooks started from it. Each test below is named for what the
person would see, and fails if the guard that prevents it is taken out.

Only the last test needs macOS (codesign, real quarantine marks, the
launcher's stat(1)); the rest stand in a fake app as this engine's own, with
a clock run ahead by hand in place of waiting.
"""

import ast
import asyncio
import importlib.util
import json
import os
import shutil
import signal
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest

import brindle
from brindle import (antigravity, app_install, codex_hook, debuglog, login_shell_env, procs, providers, spawn, tmux,
                     upgrade, watch, workspaces)
from brindle import providers_install
from brindle.daemon import app as daemon_app
from brindle.daemon import events, lifecycle, session_review
from brindle.pro import warm_token
from brindle.profiles import load_profile
from brindle.service import sessions
from git_snapshots import repo  # noqa: F401  (fixture)
from test_sessions import _NoClientTmux, add

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src" / "brindle"
ENGINE, HELPER, PYTHON, SEAL = app_install.ENGINE, app_install.HELPER, app_install.PYTHON, app_install.SEAL
MAC = sys.platform == "darwin"
REAL_UNQUARANTINE = app_install._unquarantine     # before the app fixture stands in for it
PLIST = app_install.KEY_FILES[0]
VOUCH_SOON = app_install.vouch_soon


def _version(n: int) -> dict[str, str]:
    """Every file of release ``n`` of the stand-in app, with its content."""
    files = {rel: f"{rel} {n}\n" for rel in (
        PLIST, SEAL, "Contents/MacOS/brindle-desktop", f"{ENGINE}/bin/brindle",
        f"{ENGINE}/lib/brindle/__init__.py", f"{ENGINE}/licenses/LICENSE", f"{HELPER}/Contents/MacOS/brindle")}
    files[PYTHON] = f'#!/bin/sh\n# release {n}\necho "engine ran: $*"\n'
    return files


def _write(bundle: str, rel: str, text: str) -> None:
    path = Path(bundle) / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        path.unlink()           # a new file under the old name, as a copy writes it
    path.write_text(text)
    path.chmod(0o755)


def _install(bundle: str, files: dict[str, str]) -> None:
    """A whole copy, renamed into place in one step (the in-app updater)."""
    staging = bundle + ".new"
    for rel, text in files.items():
        _write(staging, rel, text)
    os.rename(staging, bundle)


class _Clock:
    """The monotonic clock, run ahead by hand. The `app` fixture gives it to
    app_install as its time module, so every look reads it. It starts an hour
    behind: code reading the real clock instead finds every quiet period long
    over, and goes on to check the whole bundle."""

    def __init__(self):
        self.ahead = -3600.0

    def __call__(self):
        return time.monotonic() + self.ahead

    def monotonic(self):
        return self()

    def wait(self, seconds):
        self.ahead += seconds

    def __getattr__(self, name):
        # As app_install's time module: its one other call, the vouching
        # thread's pause between looks, moves this clock on instead.
        if name.startswith("_"):
            raise AttributeError(name)
        return self.wait


@dataclass
class App:
    path: str
    home: Path
    files: dict[str, str]
    clock: _Clock = field(default_factory=_Clock)
    marks: set[str] = field(default_factory=set)   # files carrying the quarantine mark
    stuck: set[str] = field(default_factory=set)   # marks that can't be taken off yet
    handed: list[str] = field(default_factory=list)  # bundles handed to the vouching thread
    execed: list[list[str]] = field(default_factory=list)
    pending: list = field(default_factory=list)    # threads app_install started, run by run_pending

    def run_pending(self) -> None:
        """Run the threads app_install started, one after another, now."""
        while self.pending:
            self.pending.pop(0)()

    @property
    def python(self) -> str:
        return os.path.join(self.path, PYTHON)

    def whole(self, bundle: str) -> bool:
        """codesign's answer: every file of the release there, in full."""
        return all((Path(bundle) / rel).is_file() and (Path(bundle) / rel).read_text() == text
                   for rel, text in self.files.items())

    def vouch(self, verify=None, bundle=None) -> bool:
        """The vouching thread's next look, a quiet period after its last."""
        self.clock.ahead += app_install.QUIET_SECONDS
        return app_install.settled(bundle or self.path, clock=self.clock, verify=verify or self.whole)

    def launcher_would_start(self) -> bool:
        """Whether the launcher would start the engine without checking the
        copy itself: the fingerprint it compares is the one vouched for."""
        stamp = app_install.stamp_path(self.path)
        return stamp.is_file() and stamp.read_text().rstrip("\n") == app_install.fingerprint(self.path)

    def refuses_to_start(self) -> bool:
        """Nothing brindle runs starts the engine of this copy: a sidebar's
        re-exec, a helper named by its engine, or a hook's launcher."""
        argv = [self.python, "-P", "-m", "brindle", "sidebar"]
        before = list(self.execed)
        if upgrade._exec(argv, None) is not False or self.execed != before:
            return False
        try:
            with mock.patch.object(subprocess, "Popen", side_effect=AssertionError("started from the copy")):
                spawn.start(argv)
        except app_install.BeingReplaced:
            return not self.launcher_would_start()
        return False


@pytest.fixture
def app(tmp_path, monkeypatch):
    """brindle running from a complete stand-in app it has vouched for."""
    if sys.platform == "win32":
        pytest.skip("app bundles are macOS's: app_install walks a bundle's folders by descriptor (os.fwalk, "
                    "dir_fd), which Windows lacks, and it guards nothing there (runnable is true when not MACOS)")
    home = tmp_path / "home"
    monkeypatch.setenv("BRINDLE_HOME", str(home))
    path = str(tmp_path / "Applications" / "brindle.app")
    running = App(path, home, _version(1))
    _install(path, running.files)
    for state in ("_verified", "_watching", "_launchers"):
        monkeypatch.setattr(app_install, state, {})
    monkeypatch.setattr(app_install, "MACOS", True)
    monkeypatch.setattr(app_install, "own_bundle", lambda: path)

    # app_install reads and takes off marks on open files: matched to the
    # marked paths by identity, so a file replaced since it was marked isn't.
    def same(fd, paths):
        st = os.fstat(fd)
        return {p for p in paths if os.path.lexists(p) and
                (os.lstat(p).st_dev, os.lstat(p).st_ino) == (st.st_dev, st.st_ino)}

    def unquarantine(fd):
        if same(fd, running.stuck):
            raise PermissionError("the mark can't be taken off")
        running.marks -= same(fd, running.marks)

    monkeypatch.setattr(app_install, "_quarantined", lambda fd: bool(same(fd, running.marks)))
    monkeypatch.setattr(app_install, "_unquarantine", unquarantine)
    monkeypatch.setattr(app_install, "vouch_soon", lambda bundle, **_: running.handed.append(bundle))
    # The whole-bundle check takes up to minutes: only the vouching thread
    # (App.vouch, which passes its own) may run it, never a thread about to start.
    monkeypatch.setattr(app_install, "_codesign", mock.Mock(side_effect=AssertionError("checked on the caller")))
    monkeypatch.setattr(app_install, "time", running.clock)
    monkeypatch.setitem(app_install.settled.__kwdefaults__, "clock", running.clock)
    monkeypatch.setattr(app_install, "threading", SimpleNamespace(
        Thread=lambda target, **_: SimpleNamespace(start=lambda: running.pending.append(target))))
    monkeypatch.setattr(app_install, "_vouching", set())
    monkeypatch.setattr(os, "execv", lambda program, argv: running.execed.append(argv))
    assert [running.vouch(), running.vouch()] == [False, True]      # first seen, then quiet and whole
    monkeypatch.setattr(upgrade.install, "_changed", True)          # what follows replaces it
    return running


def _replace_with(app: App, files: dict[str, str]) -> None:
    app.files = files
    _install(app.path + ".dl", files)
    shutil.rmtree(app.path)
    os.rename(app.path + ".dl", app.path)


@pytest.mark.variant("the quarantine gate: a complete, signed copy still marked downloaded must not start; "
                     "off macOS its lines overlap the changed-app launcher test, but that one catches a refused launcher")
def test_a_downloaded_copy_dropped_in_is_not_started_until_its_mark_is_cleared(app, tmp_path):
    """A copy from the website's disk image, dragged over the running app:
    complete and signed, but quarantined. Starting from it made macOS judge
    every hook again and offer the app to the Trash (2026-12-04)."""
    _replace_with(app, _version(2))
    downloaded = {str(p) for p in Path(app.path).rglob("*") if p.is_file()}
    app.marks |= downloaded
    assert app.refuses_to_start()

    # Its signature isn't checked yet: no mark comes off, nothing starts.
    assert [app.vouch(verify=lambda _: False) for _ in range(2)] == [False, False]
    assert app.marks == downloaded and app.refuses_to_start()

    # Signature passed, but a mark can't be taken off yet: still nothing.
    app.stuck.add(app.python)
    assert not app.vouch()
    assert app.python in app.marks and app.refuses_to_start()

    app.stuck.clear()
    assert app.vouch()
    assert not any(m.startswith(os.path.join(app.path, ENGINE)) or m.startswith(os.path.join(app.path, HELPER))
                   for m in app.marks)
    argv = [app.python, "-P", "-m", "brindle", "sidebar"]
    assert upgrade._exec(argv, None) and app.execed == [argv]
    assert app.launcher_would_start()

    # A copy that isn't this engine's own (the one in Downloads): never cleared.
    other = str(tmp_path / "Downloads" / "brindle.app")
    _install(other, app.files)
    theirs = {str(p) for p in Path(other).rglob("*") if p.is_file()}
    app.marks |= theirs
    assert [app.vouch(bundle=other) for _ in range(3)] == [False, False, False]
    assert theirs <= app.marks and not app_install.runnable(os.path.join(other, PYTHON))


class _DrawnOnStaleCode(BaseException):
    """A sidebar went on to draw on code its install no longer holds. Not an
    Exception, so the sidebar's own per-pass guard can't swallow it."""


class _Screen:
    """A sidebar's screen it may set up but never draw on: one whose install
    changed must restart before its first frame."""

    def timeout(self, _ms):
        pass

    def __getattr__(self, name):
        raise _DrawnOnStaleCode(name)


class _Server:
    """The app's daemon's server, started at once, serving until its watch
    tells it to stop (should_exit), as uvicorn's does, and saying it is
    stopping as it shuts down (serve's ``stopping``)."""

    started = False
    stopping = None

    def __init__(self):
        self._exit = False
        self._stopped = None

    @property
    def should_exit(self):
        return self._exit

    @should_exit.setter
    def should_exit(self, value):
        self._exit = value
        if value and self._stopped is not None:
            self._stopped.set()

    async def serve(self, sockets=None):
        self._stopped = asyncio.Event()
        self.started = True
        if not self._exit:
            await self._stopped.wait()
        if self.stopping is not None:
            self.stopping()


class _Pausing:
    """upgrade's time module for a re-exec that waits for an install: each
    pause between its tries runs ``between`` instead."""

    def __init__(self, between):
        self.between = between

    def __getattr__(self, name):
        if name.startswith("_"):
            raise AttributeError(name)
        return self.between


def test_a_half_copied_or_marked_app_is_never_started_by_the_engine_left_on_the_old_one(
        app, db, repo, tmp_path, monkeypatch):
    """Finder's drag-and-replace of a download: the old app deleted, the new
    one written a file at a time, each file marked downloaded. A program
    started from it then is killed, and Finder deletes the whole copy (3 runs
    in 5 in the reproduction). The engine still running the old code finds
    its install changed: the daemon's watch stops it, and its pause on the
    way out culls through the launcher; the sidebar restarts and re-execs
    onto the install as it is now, through the launcher or the CLI link on
    PATH into the app, until it can. Nothing may run from the copy while it
    is half written or still marked; then the new copy is what they reach."""
    monkeypatch.setattr(sys, "executable", app.python)          # the old copy's engine, still running
    monkeypatch.setattr(app_install, "LAUNCHER_WAIT", 0)        # a refused launch says so at once
    script = app_install.launcher()
    cull = [script, "_cull"]
    link = tmp_path / "bin" / "brindle"                         # the CLI link in ~/.local/bin, into the app
    link.parent.mkdir()
    link.symlink_to(os.path.join(app.path, ENGINE, "bin", "brindle"))
    e2e = _e2e() if MAC else None
    sentinel = tmp_path / "engine-ran"      # the new engine, even half written, adds a line to it whenever it runs

    def launched(argv: list[str]) -> str:
        """What the launcher ``argv`` ran, for real (macOS's stat and ls)."""
        done = e2e.run(Path(argv[0]), *argv[1:])
        assert done.returncode == 0, done.stderr
        return done.stdout

    def refused(argv: list[str], where: str) -> None:
        """The launcher ``argv``, run for real, said it started nothing, and nothing ran."""
        done = e2e.run(Path(argv[0]), *argv[1:])
        assert (done.returncode, done.stdout) == (app_install.UNAVAILABLE, ""), f"the launcher didn't refuse {where}"
        assert not sentinel.exists(), f"the launcher ran the engine {where}"

    # On macOS the marks are real too, and come off with the stand-in's.
    stand_in = app_install._unquarantine

    def unquarantine(fd):
        stand_in(fd)                    # refused while the mark is stuck
        REAL_UNQUARANTINE(fd)
    monkeypatch.setattr(app_install, "_unquarantine", unquarantine)

    # Every process of the engine started on the old copy: one InstallWatch of it.
    monkeypatch.setattr(brindle, "__file__", os.path.join(app.path, ENGINE, "lib", "brindle", "__init__.py"))
    stale = upgrade.InstallWatch()
    assert not stale.changed()
    monkeypatch.setattr(upgrade, "install", stale)
    # A watch made later (the daemon's, since=its process's) has that baseline too.
    install_watch = upgrade.InstallWatch
    monkeypatch.setattr(upgrade, "InstallWatch",
                        lambda since=None: stale if since is None else install_watch(since=since))

    # A session it runs, which the daemon pauses on its way out.
    server = _NoClientTmux()
    monkeypatch.setattr(tmux, "_tmux", server)
    root = workspaces.adopt_root(db, str(repo))
    add(db, root, "chat", status="idle")
    server.open(root.tmux_session, "shell", (80, 24))
    pane = server.open(root.tmux_session, "chat", (171, 54), agent="chat")
    db.update_agent("chat", tmux_window=pane, tmux_server=tmux.current_server())

    # The new release, each file half then whole. The engine first, before the
    # signature's seal, which a signed copy is never started without; then the
    # seal, so every key file is there long before the rest of the copy is.
    # The engine's first half is a working script too: its first lines note
    # the run in the sentinel, before a comment that pads it past the half.
    engine = f'#!/bin/sh\necho "$*" >> "{sentinel}"\n#{"-" * 300}\necho "engine 2 ran: $*"\n'
    assert f'>> "{sentinel}"\n' in engine[: len(engine) // 2]
    release = {**_version(2), PYTHON: engine}
    order = [PYTHON, PLIST, SEAL, *[rel for rel in release if rel not in app_install.KEY_FILES]]
    copy = iter([(rel, part) for rel in order for part in (release[rel][: len(release[rel]) // 2], release[rel])])
    engine_argv = [app.python, "-P", "-m", "brindle", "sidebar"]

    def write_next() -> str:
        rel, text = next(copy)
        _write(app.path, rel, text)
        app.marks.add(os.path.join(app.path, rel))         # a download: every file comes marked
        if MAC:
            e2e.mark_downloaded(Path(app.path, rel))
        return rel

    def still_half_copied(rel: str) -> None:
        assert app.refuses_to_start(), f"started with only part of the copy, at {rel}"
        # Quiet since a sidebar last looked, so the whole-bundle check is
        # due: the sidebar about to exec hands it on (the fixture's
        # _codesign fails if run here) and doesn't exec.
        app.clock.wait(app_install.QUIET_SECONDS)
        app.handed.clear()
        assert upgrade._exec(engine_argv, None) is False and app.execed == [], f"execed at {rel}"
        assert app.handed == [app.path]
        assert [app.vouch(), app.vouch()] == [False, False], f"settled before the copy was whole, at {rel}"
        assert not app.launcher_would_start(), f"the launcher would start a half-copied app, at {rel}"
        if MAC:
            refused(cull, f"with only part of the copy, at {rel}")

    # The app's daemon (serve, idle_exit as the app starts it) on a server that
    # serves until the daemon's own watch stops it. The copy is replaced during
    # the watch's wait; the daemon's way out pauses the session and culls.
    monkeypatch.setattr(procs, "table", lambda: {})
    monkeypatch.setattr(session_review.ReadinessWatch, "sweep_safely", lambda self: None)
    monkeypatch.delenv(lifecycle.APP_PID_ENV, raising=False)
    ticks = []

    async def tick(_seconds):
        assert not ticks, "the daemon went on running on the old copy's code"
        ticks.append(app.path)
        shutil.rmtree(app.path)
        app.files = release
        write_next()

    real_watch, watch_ended = lifecycle._watch, []

    async def watching(*args, **kw):
        """The daemon's own watch, with ``tick`` for its wait. However it ends,
        the server stops then, so a watch that failed fails the test below."""
        try:
            await real_watch(*args, wait=tick, **kw)
            watch_ended.append(daemon.should_exit)
        except BaseException as e:
            watch_ended.append(e)
            daemon.should_exit = True
            raise
    monkeypatch.setattr(lifecycle, "_watch", watching)
    daemon = _Server()
    monkeypatch.setattr(lifecycle, "make_server", lambda activity: daemon)
    # What serve starts beside its watch, and its process-wide settings: not this test's.
    monkeypatch.setattr(lifecycle, "prepare", lambda token, **_: ([], {"port": None}))
    monkeypatch.setattr(lifecycle, "cleanup", lambda info: None)
    monkeypatch.setattr(lifecycle, "_raise_file_limit", lambda: None)
    monkeypatch.setattr(lifecycle, "tune_gc", lambda: None)
    monkeypatch.setattr(lifecycle.signal, "signal", lambda *_: None)
    monkeypatch.setattr(spawn, "enable", lambda: None)
    monkeypatch.setattr(lifecycle.sweep_timing, "enable", lambda: None)
    monkeypatch.setattr(upgrade, "on_stale_launch", upgrade.on_stale_launch)
    monkeypatch.setattr(login_shell_env, "load_in_background", lambda: None)
    monkeypatch.setattr(events, "start_poller", lambda: None)
    monkeypatch.setattr(debuglog.Uploader, "start", lambda self: None)
    monkeypatch.setattr(daemon_app, "build_app", lambda token, **_: SimpleNamespace(state=SimpleNamespace()))
    monkeypatch.setattr(warm_token, "start", lambda: None)
    monkeypatch.setattr(warm_token, "stop", lambda holder: None)

    async def nothing(*_args, **_kw):
        return None
    for name in ("_recover_after_start", "_report_sweeps", "stop_live_docs"):
        monkeypatch.setattr(lifecycle, name, nothing)
    for name in ("start_live_docs", "_reset_window_sizes", "_upgrade_sweep", "_keep_codex_hook", "_retheme_sessions"):
        monkeypatch.setattr(lifecycle, name, lambda *_args, **_kw: None)

    started, popen, executors, new_loop = [], subprocess.Popen, [], asyncio.new_event_loop

    def start(argv, **kw):
        """Records what starts brindle (the launcher, or a program in the app); the rest (git, xattr) runs."""
        if argv[0] != script and not str(argv[0]).startswith(app.path):
            return popen(argv, **kw)
        started.append(argv)
        return None

    def new_event_loop():
        """serve leaves the threads its watch started to finish by themselves: kept, to drain."""
        loop = new_loop()
        executors.append(ThreadPoolExecutor(thread_name_prefix="daemon-to-thread"))
        loop.set_default_executor(executors[-1])
        return loop
    with monkeypatch.context() as m:
        m.setattr(subprocess, "Popen", start)
        m.setattr(lifecycle.asyncio, "new_event_loop", new_event_loop)
        try:
            lifecycle.serve(unix=False, idle_exit=True)
        finally:
            for pool in executors:
                pool.shutdown(wait=True)
    if watch_ended and isinstance(watch_ended[0], BaseException):
        raise watch_ended[0]
    assert watch_ended == [True] and ticks and daemon.started, "the daemon's watch didn't stop it"
    assert db.get_agent("chat").status == "paused", "the daemon didn't pause its session on its way out"
    assert started == [cull], "the daemon's exit-time cull didn't go through the launcher"
    still_half_copied(PYTHON)

    # The sidebar: it restarts, and re-execs once there is a copy it may run.
    # Between its tries the copy goes on being written, then its engine's mark
    # can't come off for a while, then it can.
    def between_tries(_seconds):
        if not app.whole(app.path):
            rel = write_next()
            if not app.whole(app.path):
                return still_half_copied(rel)
            app.stuck.add(app.python)
            assert not (app.vouch() or app.vouch()) and app.python in app.marks
            assert not app.launcher_would_start()
            if MAC:
                refused(cull, "while the copy is still marked downloaded")
            return None
        assert app.stuck, "whole and unmarked, yet the sidebar didn't re-exec onto it"
        app.stuck.clear()
        assert app.vouch() or app.vouch()
        if MAC:
            # A mark put back by hand on the vouched copy: the launcher still refuses it.
            e2e.mark_downloaded(Path(app.python))
            refused(cull, "while the vouched copy's engine is marked again")
            fd = os.open(app.python, os.O_RDONLY)
            try:
                REAL_UNQUARANTINE(fd)
            finally:
                os.close(fd)
        return None

    def exec_(program, argv):
        assert app.whole(app.path), f"re-execed {argv} into a half-copied app"
        assert not any(m.startswith((os.path.join(app.path, ENGINE), os.path.join(app.path, HELPER)))
                       for m in app.marks), f"re-execed {argv} into a copy still marked downloaded"
        assert app.launcher_would_start()
        app.execed.append(argv)

    monkeypatch.setattr(os, "execv", exec_)
    monkeypatch.setattr(upgrade, "time", _Pausing(between_tries))
    monkeypatch.setattr(sys, "argv", ["brindle", "watch", "--sidebar"])
    monkeypatch.setenv("PATH", str(link.parent))                # brindle on PATH: only the link into the app
    monkeypatch.delenv("TMUX_PANE", raising=False)
    monkeypatch.delenv(watch.sidebar_follow.SIDEBAR_ROOT_ENV, raising=False)
    monkeypatch.setattr(watch, "_log_to_file", lambda: None)
    monkeypatch.setattr(spawn, "exit_on_hangup", lambda: None)
    monkeypatch.setattr(watch, "_styles", lambda *_: None)
    monkeypatch.setattr(watch.curses, "curs_set", lambda *_: None)
    monkeypatch.setattr(watch.curses, "mousemask", lambda *_: None)
    monkeypatch.setattr(watch.curses, "wrapper", lambda loop, *args: loop(_Screen(), *args))
    assert watch.run(None, sidebar=True)
    assert app.execed == [[script, "watch", "--sidebar"]]        # the new copy, through its launcher
    if MAC:
        assert launched(app.execed[0]) == "engine 2 ran: -I -B -m brindle watch --sidebar\n"
        assert launched(cull) == "engine 2 ran: -I -B -m brindle _cull\n"
        assert sentinel.read_text().splitlines() == ["-I -B -m brindle watch --sidebar", "-I -B -m brindle _cull"]


def _waits_then_reaches_the_new_engine(app: App, argv: list[str]) -> bool:
    """Run the launcher ``argv`` from before the new copy's stamp exists:
    learn that it reached its look at the stamp, let the vouching thread
    publish the stamp, and see that same run start the new engine. The stamp
    starts as a FIFO, so the launcher's first read of it is the signal; that
    read gets the old copy's stamp, and the stamp is a plain file from then on."""
    if sys.platform == "win32":
        pytest.skip("os.mkfifo: Windows has no FIFOs to watch the launcher's first look at the stamp through "
                    "(and its launcher is a /bin/sh script)")
    e2e = _e2e()
    stamp = app_install.stamp_path(app.path)
    stale = stamp.read_text()
    plain = stamp.with_name(stamp.name + ".plain")
    plain.write_text(stale)
    stamp.unlink()
    os.mkfifo(stamp)
    deadline = time.monotonic() + e2e.LIMIT_SECONDS
    proc = e2e.start(argv)
    try:
        e2e.send_stale_stamp(stamp, plain, stale, deadline, app.run_pending)
        return e2e.finish(proc, deadline) == (0, f"engine ran: -I -B -m brindle {' '.join(argv[1:])}\n")
    finally:
        e2e.reap(proc)


@pytest.mark.variant("exercises child cleanup when vouching fails while the launcher is reading the FIFO")
def test_a_failed_update_vouch_reaps_the_launcher(app, tmp_path, monkeypatch):
    if sys.platform == "win32":
        pytest.skip("os.mkfifo, /bin/cat and SIGKILL: Windows has no FIFOs, and its launcher is no /bin/sh script")
    e2e = _e2e()
    monkeypatch.setattr(sys.modules[__name__], "_e2e", lambda: e2e)
    start = e2e.start
    children = []

    # Read the stamp like the launcher, then block until the harness kills us.
    hold = tmp_path / "hold"
    os.mkfifo(hold)
    argv = ["/bin/cat", str(app_install.stamp_path(app.path)), str(hold)]

    def capture_start(command, **kwargs):
        proc = start(command, **kwargs)
        if command == argv:
            children.append(proc)
        return proc

    monkeypatch.setattr(e2e, "start", capture_start)
    failure = RuntimeError("vouching failed")
    app.pending.append(mock.Mock(side_effect=failure))

    try:
        with pytest.raises(RuntimeError) as exc:
            _waits_then_reaches_the_new_engine(app, argv)
        assert exc.value is failure
        child, = children
        assert child.returncode is not None
    finally:
        for child in children:
            if child.returncode is None:
                with child:
                    os.kill(child.pid, signal.SIGKILL)


def test_an_in_app_update_during_a_helper_start_still_starts_the_helper(app, monkeypatch):
    """The in-app updater renames a complete copy in. The daemon's exit-time
    cleanup and other helpers start just then; they used to be refused on the
    first look at the new copy (the cull dropped after every update) or to
    fail with a traceback when the app was gone."""
    # The real vouching thread here, started when app_install starts it and
    # run by hand (run_pending); its pauses move the fake clock on.
    monkeypatch.setattr(app_install, "vouch_soon", VOUCH_SOON)
    monkeypatch.setattr(app_install, "_codesign", app.whole)
    write_launcher = app_install.launcher
    script = write_launcher()
    app.run_pending()                           # the copy running now: vouched for already
    _install(app.path + ".v2", _version(2))
    os.rename(app.path, app.path + ".old")
    os.rename(app.path + ".v2", app.path)
    app.files = _version(2)

    started = []
    with monkeypatch.context() as m:
        m.setattr(subprocess, "Popen", lambda argv, **_: started.append(argv))
        sessions.cull_detached()
        spawn.detach([*providers.brindle_invocation(), "_warm-checks", "w1"])
    assert started == [[script, "_cull"], [script, "_warm-checks", "w1"]]
    # Started through the launcher, which waits for the new copy: a vouching
    # thread for it is started, though the copy before it was vouched for.
    assert len(app.pending) == 1 and not app.launcher_would_start()
    if sys.platform == "darwin":
        # The cull as started, run for real while its copy is still unvouched:
        # it must wait for the stamp, not give up on its first look.
        assert _waits_then_reaches_the_new_engine(app, started[0])
    else:
        app.run_pending()
    assert app.launcher_would_start()

    # With no launcher (an unsigned dev build, or none could be written) the
    # cull names the engine: refused while the next copy settles, without a traceback.
    _replace_with(app, _version(3))
    monkeypatch.setattr(app_install, "launcher", lambda: None)
    monkeypatch.setattr(sys, "executable", app.python)
    with monkeypatch.context() as m:
        m.setattr(subprocess, "Popen", lambda argv, **_: started.append(argv))
        sessions.cull_detached()
    assert len(started) == 2

    # A launcher removed since this process wrote it is written again.
    os.unlink(script)
    assert write_launcher() == script and os.access(script, os.X_OK)


# -- 4: every command handed to an agent names the launcher, never the bundle

def _agent_commands(checkout: Path) -> dict[str, object]:
    """What each provider hands its agent (argv, settings, hooks, MCP server),
    and the Codex hook's command, built by the real code. Some write theirs
    into files too (agy's hooks in the checkout, OpenCode's plugin)."""
    ctx = providers.LaunchContext("w1", load_profile("developer"), "the task", cwd=str(checkout))
    built: dict[str, object] = {"mcp": providers.mcp_server_spec("w1"), "codex hook": codex_hook.hook_command()}
    for name, provider in providers.PROVIDERS.items():
        launch = ctx
        if isinstance(provider, providers.DeclarativeCodingCLI):
            launch = replace(ctx, coding_mode="unattended", own_worktree=True, coding_env={
                "GEMINI_API_KEY": "fake", "COPILOT_GITHUB_TOKEN": "fake", "HOME": str(checkout / "user-home"),
                "ANTHROPIC_API_KEY": "fake", "OPENAI_API_KEY": "fake", "META_API_KEY": "fake",
                "GOOSE_PROVIDER": "anthropic",
                "GEMINI_CLI_SYSTEM_SETTINGS_PATH": str(checkout / "system.json"),
            })
        try:
            built[name] = provider.command(launch)
        except RuntimeError:
            pass        # no command line of its own (native runs in `brindle _native`, subagent in the caller)
    return built


# Files brindle writes for agents that still start the engine inside the app
# themselves, past its launcher: each is a bypass to route through the
# launcher, and this list shrinks as each one is.
KNOWN_BYPASS_FILES: dict[str, str] = {}     # written files that still start a path inside the app


@pytest.mark.variant("the incidents' hooks named the bundle's python; this checks every provider's real "
                     "launch at once, so a new hook or provider that names the bundle fails here")
def test_no_agent_hook_or_server_starts_brindle_from_inside_the_app(app, repo, tmp_path, monkeypatch):
    """Hooks, the status line and MCP servers are run by the agents' CLIs at
    any time, a replacement included: each must name the launcher, which
    waits for a complete copy, never a path inside the app."""
    monkeypatch.setattr(sys, "executable", app.python)
    monkeypatch.setattr(antigravity, "tool_names", lambda: ["report_result"])    # listing them takes seconds
    script = app_install.launcher()
    checkout = repo
    methods = {"copilot": "individual_pat", "crush": "api_key", "gemini": "api_key",
               "goose": "api_key", "kiro": "login"}
    (app.home / "coding-tools.json").write_text(json.dumps(
        {name: {"auth": auth, "trust_worktree": True} for name, auth in methods.items()}))
    found = providers_install.found
    monkeypatch.setattr(providers_install, "found",
                        lambda name: f"/vendor/bin/{name}" if name in methods else found(name))
    # Crush is refused past the releases brindle has checked.
    monkeypatch.setattr(providers_install, "probe_version",
                        lambda path: "1.2.1" if path.endswith("/crush") else "99.0.0")
    built = _agent_commands(checkout)
    text = json.dumps(built)
    assert app.path not in text
    for name in ("claude", "codex", "mcp"):
        assert script in json.dumps(built[name]), f"{name} doesn't start brindle through its launcher"
    claude = built["claude"]
    settings = json.loads(claude[claude.index("--settings") + 1])
    commands = [h["command"] for groups in settings["hooks"].values() for g in groups for h in g["hooks"]]
    commands.append(settings["statusLine"]["command"])
    assert all(script in c for c in commands)
    gemini = json.loads((checkout / ".gemini/settings.json").read_text())
    assert gemini["mcpServers"]["brindle"]["command"] == script
    assert all(script in hook["command"] for groups in gemini["hooks"].values()
               for group in groups for hook in group["hooks"])

    written = [p for root in (app.home, checkout) for p in root.rglob("*") if p.is_file() and str(p) != script]
    assert any(script in p.read_text(errors="replace") for p in checkout.rglob("*") if p.is_file())  # agy's hooks
    # A path inside the app, not the app itself: the codex-hook script names
    # the app only to skip its launcher's entry once the app is gone.
    inside = app.path + os.sep
    naming = {p.relative_to(tmp_path).as_posix() for p in written if inside in p.read_text(errors="replace")}
    assert naming == set(KNOWN_BYPASS_FILES)


INTERPRETER = {"executable", "_base_executable"}     # sys's names for this engine's interpreter
# app_install's names that lead into the bundle: a path built from one (own
# bundle joined with PYTHON) names the engine as surely as sys.executable.
IN_BUNDLE = {"PYTHON", "ENGINE", "own_bundle", "bundle_of"}


def _engine_starts() -> set[tuple[str, str]]:
    """Each (module, function) in src/brindle that reaches this engine's
    interpreter (sys.executable, however imported or aliased), a path into
    its app (app_install's IN_BUNDLE, outside app_install itself) or
    engine_invocation at all. Every reference counts, not only a command
    line that starts with one: an interpreter bound to a name first and put
    in argv later (cloud_credential.hook_argv) names the bundle just the same."""
    found = set()
    for path in SRC.rglob("*.py"):
        source = path.read_text(encoding="utf-8")
        if not any(word in source for word in ("executable", "engine_invocation", "app_install")):
            continue        # parsing every module takes seconds
        tree = ast.parse(source)
        rel = path.relative_to(SRC).as_posix()
        sys_names, interpreter_names, install_names, bundle_names = set(), set(), set(), set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                sys_names |= {a.asname or a.name for a in node.names if a.name == "sys"}
                install_names |= {a.asname or a.name for a in node.names if a.name == "brindle.app_install"}
            elif isinstance(node, ast.ImportFrom) and node.module == "sys":
                interpreter_names |= {a.asname or a.name for a in node.names if a.name in INTERPRETER}
            elif isinstance(node, ast.ImportFrom) and node.module == "brindle":
                install_names |= {a.asname or a.name for a in node.names if a.name == "app_install"}
            elif isinstance(node, ast.ImportFrom) and node.module == "brindle.app_install":
                bundle_names |= {a.asname or a.name for a in node.names if a.name in IN_BUNDLE}
        if rel == "app_install.py":
            bundle_names = set()

        def names_engine(node):
            if isinstance(node, ast.Attribute):
                owner = ast.unparse(node.value)
                if node.attr in INTERPRETER and owner in sys_names:
                    return True
                if node.attr in IN_BUNDLE and owner in install_names | {"brindle.app_install"}:
                    return True
                return node.attr == "engine_invocation"
            return isinstance(node, ast.Name) and (
                node.id in interpreter_names | bundle_names or node.id == "engine_invocation")

        def visit(node, where):
            for child in ast.iter_child_nodes(node):
                if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    if child.name == "engine_invocation":
                        found.add((rel, "engine_invocation"))
                    visit(child, child.name)
                    continue
                if names_engine(child):
                    found.add((rel, where))
                visit(child, where)

        visit(tree, "<module>")
    return found


# Where the engine is named directly on purpose.
EXEMPT = {
    ("providers.py", "brindle_invocation"): "the fallback when there is no launcher (not a signed app)",
    ("providers.py", "engine_invocation"): "builds that fallback",
    ("spawn.py", "start_job_wrapper"): "the engine's own job wrapper, started through spawn.start's _guard",
    ("app_install.py", "own_bundle"): "reads which app this engine is in; starts nothing",
    ("cli.py", "_app_bundle"): "finds the app for macOS's `open` to start; never runs the engine inside it",
    ("github_connect.py", "helper_installed"): "reads whether the app has its helper; starts nothing",
    ("providers.py", "app_launcher"): "the app's launcher, or BeingReplaced; never the bundle's interpreter",
    ("providers.py", "own_invocation"): "the launcher from an app; this interpreter only for an install with no app",
    ("codex_hook.py", "_write_launcher"): "writes the codex-hook script, matching old entries to this app to drop them",
    ("spawn.py", "orphaned"): "names this interpreter on Windows only, where there is no app bundle or launcher",
    ("tmux.py", "pane_argv"): "the psmux dialect's pane command, Windows only: no app bundle or launcher there",
    ("tmux.py", "_engine"): "reads which engine folder this brindle runs from, to tell its own spare; starts nothing",
}
# Commands and helpers still naming the bundle's python past the launcher
# (reported 2026-12-04); each comes off this list as it is routed through it.
KNOWN_BYPASSES: dict[tuple[str, str], str] = {}


@pytest.mark.variant("reads the source, not a run: any new use of sys.executable or engine_invocation, "
                     "aliased or not, instead of brindle_invocation() is the bypass it catches")
def test_no_new_helper_or_hook_names_the_engine_past_its_launcher():
    """Helpers outlive the process that starts them, and written commands
    run later still: built from sys.executable they name the bundle's python
    and start from a half-copied app. They must use brindle_invocation().
    The source is read rather than each helper run: there is no list of every
    helper to call, and a new one must be caught before anyone adds it to one."""
    found = _engine_starts()
    assert found - set(EXEMPT) - set(KNOWN_BYPASSES) == set(), "names the engine, not brindle_invocation()"
    assert set(KNOWN_BYPASSES) - found == set(), "routed through the launcher now: take it off KNOWN_BYPASSES"


# -- 5: the real thing, on macOS

def _e2e():
    spec = importlib.util.spec_from_file_location("app_replace_e2e", ROOT / "scripts" / "app_replace_e2e.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.variant("real codesign, quarantine xattrs and launcher script, which the stand-ins above "
                     "replace; the Linux coverage run can't measure it")
@pytest.mark.skipif(sys.platform != "darwin", reason="codesign, quarantine and the launcher are macOS's")
def test_a_real_quarantined_app_starts_only_once_brindle_clears_its_mark(tmp_path, monkeypatch):
    e2e = _e2e()
    home = tmp_path / "home"
    monkeypatch.setenv("BRINDLE_HOME", str(home))
    waiting = app_install.LAUNCHER_WAIT
    monkeypatch.setattr(app_install, "LAUNCHER_WAIT", 0)       # don't wait for a vouch that isn't coming
    for state in ("_verified", "_watching"):
        monkeypatch.setattr(app_install, state, {})
    app = e2e.make_signed_app(tmp_path / "Applications" / "brindle.app", PYTHON)
    engine = app / PYTHON
    e2e.mark_downloaded(engine)
    script = home / "bin" / "launcher"
    script.parent.mkdir(parents=True)
    script.write_text(app_install.launcher_text(str(app), home))
    script.chmod(0o755)

    # Nothing vouched for it, and it is marked: the launcher neither starts it
    # nor takes the mark off. That is the engine's own check.
    left = e2e.run(script, "_hook", "stop")
    assert (left.returncode, left.stdout) == (app_install.UNAVAILABLE, "")
    assert e2e.marked(engine) and not app_install.stamp_path(str(app), home).exists()

    clock = _Clock()

    def settle():
        clock.ahead += app_install.QUIET_SECONDS
        return app_install.settled(str(app), clock=clock)

    monkeypatch.setattr(app_install, "own_bundle", lambda: str(tmp_path / "elsewhere.app"))
    assert [settle(), settle()] == [False, False] and e2e.marked(engine)     # not ours: left marked
    # Ours, dropped over the copy this engine runs from while the daemon (alone
    # running) was still starting, before its watch first looked; a hook's
    # launcher waits for its stamp. An agent launch then is refused, and only
    # sets the check off: the daemon restarts once that check is done (the
    # mark cleared once the signature passed, the copy stamped), with no
    # second launch to remind it. The launcher that was waiting starts it.
    import asyncio

    from brindle.daemon import lifecycle, session_review

    monkeypatch.setattr(app_install, "own_bundle", lambda: str(app))
    app_install.stamp_path(str(app), home).write_text("the copy before\n")
    pending = []
    monkeypatch.setattr(app_install, "threading", SimpleNamespace(
        Thread=lambda target, **_: SimpleNamespace(start=lambda: pending.append(target))))
    monkeypatch.setattr(app_install, "_vouching", set())
    monkeypatch.setattr(app_install, "_again", set())
    monkeypatch.setattr(app_install, "time", clock)
    monkeypatch.setitem(app_install.settled.__kwdefaults__, "clock", clock)
    # The watch's other checks are not this test's.
    monkeypatch.setattr(session_review.ReadinessWatch, "sweep_safely", lambda self: None)
    for check in ("_purge_typed_words", "_sync_shared_docs", "_send_share_invites"):
        monkeypatch.setattr(lifecycle, check, lambda: None)
    stamps, ticks, daemon = ["the copy before"], [], SimpleNamespace(should_exit=False)
    monkeypatch.setattr(upgrade, "_stamp", lambda: (stamps[-1],))
    monkeypatch.setattr(upgrade, "install", upgrade.InstallWatch())     # the daemon, started on the copy before
    monkeypatch.setattr(upgrade, "on_stale_launch", lambda: lifecycle._restart_on_update(daemon, 0))

    async def tick(_seconds):
        # The vouching thread runs (to the end) between the watch's passes.
        ticks.append(len(pending))
        while pending:
            pending.pop(0)()
        if len(ticks) > 3:
            daemon.should_exit = "never restarted"

    def the_daemon_runs():
        stamps.append("the new copy")
        with pytest.raises(upgrade.StaleInstall):
            upgrade.check_launch()
        assert (daemon.should_exit, len(pending)) == (False, 1)
        asyncio.run(lifecycle._watch(daemon, None, False, wait=tick, clock=lambda: 0))

    monkeypatch.setattr(app_install, "LAUNCHER_WAIT", waiting)
    script.write_text(app_install.launcher_text(str(app), home))
    running = SimpleNamespace(path=str(app), run_pending=the_daemon_runs)
    assert _waits_then_reaches_the_new_engine(running, [str(script), "_hook", "stop"])
    # Its watch's own first sight of the change asks once more (answered from
    # the check already done), and it restarts on the pass after.
    assert (ticks, daemon.should_exit) == ([1, 1], True)
    assert not e2e.marked(engine)
