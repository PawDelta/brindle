"""A macOS app being replaced in Finder is never started from: a program run
from a half-copied bundle is killed, and Finder then abandons the copy and
deletes it, leaving no app (2026-12-03, 0.6.13 and 0.6.14).

The launcher script itself, and quarantine and seal cases, against a stand-in
app. Settling, no exec into a copy being written, and helpers through the
launcher are covered scenario by scenario in test_app_replace_scenarios.py.
Only the launcher script needs macOS (its stat(1) and codesign); the rest runs
anywhere, with the stand-in app below taken as this engine's own."""

import contextlib
import ctypes
import os
import select
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest

from brindle import app_install, spawn, upgrade
from brindle.service import sessions
from platform_marks import no_macos_app


def _bundle(tmp_path):
    """A stand-in app whose engine prints its arguments."""
    app = tmp_path / "Applications" / "brindle.app"
    for rel in app_install.KEY_FILES:
        (app / rel).parent.mkdir(parents=True, exist_ok=True)
        (app / rel).write_text("x")
    python = app / app_install.PYTHON
    python.write_text('#!/bin/sh\necho "engine ran: $*"\n')
    python.chmod(0o755)
    for rel in (f"{app_install.ENGINE}/bin/brindle", f"{app_install.ENGINE}/lib/brindle.py",
                f"{app_install.HELPER}/Contents/MacOS/brindle"):
        (app / rel).parent.mkdir(parents=True, exist_ok=True)
        (app / rel).write_text("x")
    return app


def _tree(app):
    """Every file and folder of ``app``'s engine and helper, as a download marks them."""
    found = []
    for rel in (app_install.ENGINE, app_install.HELPER):
        for folder, dirs, files in os.walk(os.path.join(app, rel)):
            found += [folder] + [os.path.join(folder, name) for name in files]
    return found


def _key(entry):
    st = os.fstat(entry) if isinstance(entry, int) else os.lstat(entry)
    return st.st_dev, st.st_ino


class _Marks:
    """A fake of the quarantine mark: which files (by identity) carry it."""

    def __init__(self):
        self.on, self.stuck = set(), set()      # marked; can't be taken off
        self.before_read = lambda: None

    def mark(self, *paths):
        self.on |= {_key(p) for p in paths}

    def marked(self, path):
        return _key(path) in self.on

    def read(self, entry):
        self.before_read()
        return _key(entry) in self.on

    def take_off(self, entry):
        if _key(entry) in self.stuck:
            raise PermissionError("the mark can't be taken off")
        self.on.discard(_key(entry))


@pytest.fixture
def marks(monkeypatch):
    fake = _Marks()
    monkeypatch.setattr(app_install, "_quarantined", fake.read)
    monkeypatch.setattr(app_install, "_unquarantine", fake.take_off)
    monkeypatch.setattr(app_install, "MACOS", True)
    monkeypatch.setattr(app_install, "QUIET_SECONDS", 0.0)
    return fake


def _replace(app):
    """What Finder's copy does to a file: a new one under the same name."""
    plist = app / app_install.KEY_FILES[0]
    plist.unlink()
    plist.write_text("a newer app")


@pytest.fixture
def own_app(tmp_path, monkeypatch):
    """The stand-in app, as the one this engine runs from; nothing is vouched
    for in the background unless the test does it."""
    monkeypatch.setenv("BRINDLE_HOME", str(tmp_path / "home"))
    app = str(_bundle(tmp_path))
    monkeypatch.setattr(app_install, "own_bundle", lambda: app)
    monkeypatch.setattr(app_install, "vouch_soon", lambda bundle: None)
    return app


@pytest.mark.variant("runs the real launcher script, whose stat(1) and codesign are macOS's: "
                     "the Linux coverage run can't measure it")
@pytest.mark.skipif(sys.platform != "darwin", reason="the launcher script is macOS's")
def test_the_launcher_starts_only_the_copy_vouched_for(tmp_path, monkeypatch):
    monkeypatch.setattr(app_install, "LAUNCHER_WAIT", 0)       # no stamp: its own check at once
    home, app = tmp_path / "home", _bundle(tmp_path)
    script = tmp_path / "launcher"

    def write_launcher():
        script.write_text(app_install.launcher_text(str(app), home))
        script.chmod(0o755)

    write_launcher()
    stamp = app_install.stamp_path(str(app), home)
    stamp.parent.mkdir(parents=True)
    stamp.write_text(app_install.fingerprint(str(app)) + "\n")

    def run():
        return subprocess.run([str(script), "_hook", "stop"], capture_output=True, text=True, timeout=120)

    assert run().stdout == "engine ran: -I -B -m brindle _hook stop\n"

    # Marked as a download is, after it was vouched for: its fingerprint is as it was.
    libc, tool = ctypes.CDLL(None), os.fsencode(app / app_install.ENGINE / "bin" / "brindle")
    assert libc.setxattr(tool, app_install.QUARANTINE.encode(), b"0081;0;Safari;", 14, 0, 0) == 0
    assert run().returncode == app_install.UNAVAILABLE
    assert libc.removexattr(tool, app_install.QUARANTINE.encode(), 0) == 0
    assert run().returncode == 0

    _replace(app)                             # being replaced: not the copy vouched for, and not whole
    skipped = run()
    # A failure, not a quiet success: the permission hooks (`... || exit 2`) must still block.
    assert (skipped.returncode, skipped.stdout) == (app_install.UNAVAILABLE, "")
    assert "_hook stop" in (home / "bin" / "launcher.log").read_text()

    # Its own check of a copy nothing vouched for, with a signature that
    # passes: `during` runs inside the signature check, `after` at the first
    # listing after it.
    fakes = tmp_path / "fakes"
    fakes.mkdir()
    (fakes / "codesign").write_text(f'#!/bin/sh\ntouch {fakes}/verified\n[ -f {fakes}/during ] && . {fakes}/during\nexit 0\n')
    (fakes / "ls").write_text(f'#!/bin/sh\nif [ -f {fakes}/verified ] && [ -f {fakes}/after ]; then\n'
                              f'  . {fakes}/after; rm -f {fakes}/after\nfi\nexec /bin/ls "$@"\n')
    for fake in ("codesign", "ls"):
        (fakes / fake).chmod(0o755)
    monkeypatch.setattr(app_install, "CODESIGN", str(fakes / "codesign"))
    monkeypatch.setattr(app_install, "LS", str(fakes / "ls"))
    write_launcher()

    def checked_run(during="", after=""):
        for old in (stamp, stamp.with_name(stamp.name + ".lock"), fakes / "verified"):  # and a failure it kept
            old.unlink(missing_ok=True)
        for name, text in (("during", during), ("after", after)):
            (fakes / name).unlink(missing_ok=True)
            if text:
                (fakes / name).write_text(text + "\n")
        return run()

    assert checked_run().stdout == "engine ran: -I -B -m brindle _hook stop\n"
    assert stamp.read_text().rstrip("\n") == app_install.fingerprint(str(app))

    # Marked as a download is: the engine folder itself, a link in it (its own
    # mark), a file deep in it. The launcher neither checks nor starts it, and
    # never takes a mark off, not even for a moment (that would change each
    # entry's ctime): the engine releases a marked copy, through its open files.
    engine, deep = app / app_install.ENGINE, app / app_install.ENGINE / "lib" / "brindle.py"
    link = app / app_install.ENGINE / "lib" / "link"
    link.symlink_to("brindle.py")
    for marked, nofollow in ((engine, 0), (link, 1), (deep, 0)):
        assert libc.setxattr(os.fsencode(marked), app_install.QUARANTINE.encode(), b"0081;0;Safari;", 14, 0,
                             nofollow) == 0
    marks = [os.lstat(path).st_ctime_ns for path in (engine, link, deep)]
    left = checked_run()
    assert (left.returncode, left.stdout, stamp.exists(), (fakes / "verified").exists()) == (
        app_install.UNAVAILABLE, "", False, False)
    assert [os.lstat(path).st_ctime_ns for path in (engine, link, deep)] == marks
    for marked, nofollow in ((engine, 0), (link, 1), (deep, 0)):
        assert libc.removexattr(os.fsencode(marked), app_install.QUARANTINE.encode(), nofollow) == 0

    # Marked while its signature was checked: not stamped, not started, the mark left on.
    arrived = checked_run(during=f"/usr/bin/xattr -w {app_install.QUARANTINE} 0081 {deep}")
    assert (arrived.returncode, arrived.stdout, stamp.exists()) == (app_install.UNAVAILABLE, "", False)
    assert libc.getxattr(os.fsencode(deep), app_install.QUARANTINE.encode(), None, 0, 0, 0) == 4
    assert libc.removexattr(os.fsencode(deep), app_install.QUARANTINE.encode(), 0) == 0

    plist = app / app_install.KEY_FILES[0]
    replaced = checked_run(after=f"rm {plist}; echo newer > {plist}")                       # replaced during the last scan
    assert (replaced.returncode, replaced.stdout, stamp.exists()) == (app_install.UNAVAILABLE, "", False)


@pytest.mark.variant("runs the real launcher script and a real interpreter, macOS's stat(1) among them: "
                     "the Linux coverage run can't measure it")
@pytest.mark.skipif(sys.platform != "darwin", reason="the launcher script is macOS's")
def test_a_launcher_start_ignores_the_callers_python_settings(tmp_path):
    """Helpers that ran the engine with -I -B (the active-ping send) now start
    through the launcher, which ran it with -P alone: a PYTHONPATH in the
    caller's environment put its own sitecustomize, and even its own brindle,
    ahead of the app's. The engine starts as the app starts it."""
    import venv

    home, app = tmp_path / "home", _bundle(tmp_path)
    interpreter = tmp_path / "interpreter"
    venv.create(interpreter, with_pip=False, symlinks=True)
    # Some Python distributions ship their own sitecustomize even in isolated mode.
    (interpreter / "lib" / f"python{sys.version_info.major}.{sys.version_info.minor}" / "site-packages"
     / "brindle.py").write_text('import sys\nprint("the app\'s brindle:",'
                                ' getattr(sys.modules.get("sitecustomize"), "from_caller", False),'
                                ' sys.flags.isolated, sys.dont_write_bytecode)\n')
    (app / app_install.PYTHON).write_text(f'#!/bin/sh\nexec {interpreter}/bin/python "$@"\n')
    theirs = tmp_path / "theirs"
    theirs.mkdir()
    (theirs / "sitecustomize.py").write_text('from_caller = True\nprint("their sitecustomize")\n')
    (theirs / "brindle.py").write_text('print("their brindle")\n')
    script = tmp_path / "launcher"
    script.write_text(app_install.launcher_text(str(app), home))
    script.chmod(0o755)
    stamp = app_install.stamp_path(str(app), home)
    stamp.parent.mkdir(parents=True)
    stamp.write_text(app_install.fingerprint(str(app)) + "\n")

    ran = subprocess.run([str(script), "_hook", "stop"], capture_output=True, text=True,
                         env={**os.environ, "PYTHONPATH": str(theirs)})
    assert (ran.stdout, ran.stderr, ran.returncode) == ("the app's brindle: False 1 True\n", "", 0)


def _launcher_with(tmp_path, monkeypatch, app, home, fakes):
    """The launcher of ``app``, starting at its last try at once, with the
    ``ls`` and ``codesign`` in ``fakes``."""
    for fake in ("codesign", "ls"):
        (fakes / fake).chmod(0o755)
    monkeypatch.setattr(app_install, "LAUNCHER_WAIT", 0)
    monkeypatch.setattr(app_install, "CODESIGN", str(fakes / "codesign"))
    monkeypatch.setattr(app_install, "LS", str(fakes / "ls"))
    script = tmp_path / "launcher"
    script.write_text(app_install.launcher_text(str(app), home))
    script.chmod(0o755)
    app_install.stamp_path(str(app), home).parent.mkdir(parents=True)
    return script


@pytest.mark.variant("a race in the real launcher script, whose stat(1) and lockf are macOS's: "
                     "the Linux coverage run can't measure it")
@pytest.mark.skipif(sys.platform != "darwin", reason="the launcher script is macOS's")
def test_the_launcher_never_starts_a_copy_that_arrived_during_its_scan(tmp_path, monkeypatch):
    """A start from the copy vouched for read its fingerprint, then scanned
    its executables for marks, then started the engine: a copy that arrived
    during that scan was started, unchecked (#605's audit)."""
    home, app, fakes = tmp_path / "home", _bundle(tmp_path), tmp_path / "fakes"
    fakes.mkdir()
    python = app / app_install.PYTHON
    (fakes / "newer").write_text('#!/bin/sh\necho "newer engine ran"\n')
    (fakes / "newer").chmod(0o755)
    # The scan of the executables, a new engine arriving as it runs (once).
    (fakes / "ls").write_text(f'#!/bin/sh\nif [ "$1" = -lA@ ] && rm {fakes}/swap 2>/dev/null; then\n'
                              f'  rm {python}; cp -p {fakes}/newer {python}\nfi\nexec /bin/ls "$@"\n')
    (fakes / "codesign").write_text("#!/bin/sh\nexit 1\n")         # the newcomer isn't whole yet
    script = _launcher_with(tmp_path, monkeypatch, app, home, fakes)
    app_install.stamp_path(str(app), home).write_text(app_install.fingerprint(str(app)) + "\n")
    (fakes / "swap").touch()

    ran = subprocess.run([str(script), "_hook", "stop"], capture_output=True, text=True)
    assert ((fakes / "swap").exists(), ran.stdout, ran.returncode) == (False, "", app_install.UNAVAILABLE)


@pytest.mark.variant("runs the real launcher script, whose stat(1), lockf and codesign are macOS's: "
                     "the Linux coverage run can't measure it")
@pytest.mark.skipif(sys.platform != "darwin", reason="the launcher script is macOS's")
def test_hooks_after_an_update_verify_once_without_waiting(tmp_path, monkeypatch):
    """After an update nothing has vouched for the new copy until the engine
    does: every hook polled 20 s for that and then ran its own deep codesign,
    all at once. The first to find the copy quiet checks it at once, and a
    second hook arriving meanwhile waits for its stamp instead of its own.
    A check that failed is final for the hooks that waited for it, even as
    their clock runs past its moment and they reach their last try; a new
    copy is checked again."""
    home, app = tmp_path / "home", _bundle(tmp_path)
    fakes = tmp_path / "fakes"
    fakes.mkdir()
    # The clock, long after the copy was written; each reading moves it on by
    # "step" seconds.
    written = max(int(os.stat(app / rel).st_ctime) for rel in app_install.KEY_FILES)
    (fakes / "now").write_text(f"{written + 60}\n")
    (fakes / "step").write_text("0\n")
    (fakes / "date").write_text(f'#!/bin/sh\nt=$(cat {fakes}/now)\necho $((t + $(cat {fakes}/step))) > {fakes}/now.$$ '
                                f'&& mv {fakes}/now.$$ {fakes}/now\necho $t\n')
    # A signature that passes (unless told to fail), the first check of each
    # round telling the test and holding until it is let go.
    log = fakes / "codesign.log"
    (fakes / "codesign").write_text(f'#!/bin/sh\necho checked >> {log}\n'
                                    f'mkdir {fakes}/held 2>/dev/null && echo checking >&$FAKE_SAY && '
                                    f'read line <&$FAKE_HOLD\n[ -f {fakes}/fail ] && exit 1\nexit 0\n')
    # The lock, saying when it is taken already: a second check waits on the first's.
    (fakes / "lockf").write_text('#!/bin/sh\n/usr/bin/lockf -s -t 0 9 && exit 0\necho waiting >&$FAKE_SAY\n'
                                 'exec /usr/bin/lockf "$@"\n')
    # The trees' listing, replacing the copy as it lists them when told to (once).
    plist = app / app_install.KEY_FILES[0]
    (fakes / "ls").write_text(f'#!/bin/sh\nif [ "$1" = -liRAT ] && rm {fakes}/swap 2>/dev/null; then\n'
                              f'  rm {plist}; echo newer > {plist}\nfi\nexec /bin/ls "$@"\n')
    for fake in ("date", "codesign", "lockf", "ls"):
        (fakes / fake).chmod(0o755)
    monkeypatch.setattr(app_install, "CLOCK", str(fakes / "date"), raising=False)     # seams the
    monkeypatch.setattr(app_install, "LOCKF", str(fakes / "lockf"), raising=False)    # old one lacked
    monkeypatch.setattr(app_install, "CODESIGN", str(fakes / "codesign"))
    monkeypatch.setattr(app_install, "LS", str(fakes / "ls"))
    script = tmp_path / "launcher"

    def write_launcher():
        script.write_text(app_install.launcher_text(str(app), home))
        script.chmod(0o755)

    write_launcher()
    app_install.stamp_path(str(app), home).parent.mkdir(parents=True)
    limit = app_install.LAUNCHER_WAIT / 2       # well short of the polls a hook used to wait out

    def two_hooks():
        """Two hooks at once: the first checks the copy, holding the lock, and
        is let go once the second is seen waiting for that lock. The fakes
        tell the test what they reach on one pipe and hold on the other."""
        said, say = os.pipe()
        hold, let_go = os.pipe()
        env = {**os.environ, "FAKE_SAY": str(say), "FAKE_HOLD": str(hold)}
        hooks = []

        def heard():
            if not select.select([said], [], [], limit)[0]:
                return "nothing"
            return os.read(said, 64).decode()

        def launch():
            hooks.append(subprocess.Popen([str(script), "_hook", "stop"], stdout=subprocess.PIPE, text=True,
                                          env=env, pass_fds=(say, hold)))

        try:
            launch()
            assert heard() == "checking\n"      # the first hook checks the copy at once
            launch()
            for mine in (say, hold):            # the hooks alone keep them open now: a hook gone is heard as ""
                os.close(mine)
            assert heard() == "waiting\n"       # the second waits for that lock, not checking it itself
            os.write(let_go, b"go\n")
            return [(hook.communicate(None, limit)[0], hook.returncode) for hook in hooks]
        finally:
            for hook in hooks:
                if hook.poll() is None:
                    hook.kill()
            for mine in (say, hold, said, let_go):
                with contextlib.suppress(OSError):
                    os.close(mine)

    started = time.monotonic()
    assert two_hooks() == [("engine ran: -I -B -m brindle _hook stop\n", 0)] * 2
    assert log.read_text() == "checked\n"
    assert time.monotonic() - started < app_install.LAUNCHER_WAIT

    # A new copy whose signature fails, the clock running past each check's
    # moment while both hooks keep polling to their last try: checked once.
    _replace(app)
    (fakes / "fail").touch()
    (fakes / "held").rmdir()
    (fakes / "step").write_text(f"{app_install.QUIET_SECONDS + 1:.0f}\n")
    monkeypatch.setattr(app_install, "LAUNCHER_WAIT", 1)
    write_launcher()
    assert two_hooks() == [("", app_install.UNAVAILABLE)] * 2
    assert log.read_text() == "checked\n" * 2

    # One hook at a time, at its last try at once, the clock still: a failed
    # copy isn't checked again; a new copy is.
    (fakes / "step").write_text("0\n")
    monkeypatch.setattr(app_install, "LAUNCHER_WAIT", 0)
    write_launcher()
    for change in (True, False, True):
        if change:
            _replace(app)
        assert subprocess.run([str(script), "_hook", "stop"], capture_output=True).returncode == app_install.UNAVAILABLE
    assert log.read_text() == "checked\n" * 4

    # Replaced while its trees were listed, before the signature check: the
    # new copy, not yet seen quiet, isn't checked then, and the copy looked at
    # isn't held to have failed. The next hook checks the new one.
    _replace(app)
    (fakes / "swap").touch()
    for checks in (4, 5):
        assert subprocess.run([str(script), "_hook", "stop"], capture_output=True).returncode == app_install.UNAVAILABLE
        assert (log.read_text(), (fakes / "swap").exists()) == ("checked\n" * checks, False)


@no_macos_app
def test_a_downloaded_copy_runs_only_once_its_quarantine_is_cleared(own_app, tmp_path, marks, monkeypatch):
    """A copy fresh from the website's disk image is signed but quarantined:
    macOS judged each hook's start from it again and offered the app to the
    Trash (2026-12-04). Its own engine clears all of it once the signature
    passes; nothing starts from it before that, nor from anyone else's."""
    other = str(_bundle(tmp_path / "elsewhere"))
    python, nested = os.path.join(own_app, app_install.PYTHON), os.path.join(own_app, app_install.ENGINE, "lib")
    marks.mark(*_tree(own_app))
    handed, at_verify = [], []
    monkeypatch.setattr(app_install, "vouch_soon", handed.append)

    def whole(bundle):
        at_verify.append(marks.marked(python))
        return True

    assert not app_install.runnable(python)                 # first look

    marks.stuck.add(_key(nested))                           # a mark deep in the engine that can't come off yet
    for bundle in set(handed):
        assert not app_install.settled(bundle, verify=whole)
    assert not app_install.runnable(python) and marks.marked(python)

    marks.stuck.clear()
    for bundle in set(handed):                              # the vouching thread's next check
        assert app_install.settled(bundle, verify=whole)
    assert at_verify[-1] and not any(marks.marked(p) for p in _tree(own_app))   # cleared after the signature passed
    assert app_install.runnable(python)

    deep = os.path.join(own_app, app_install.ENGINE, "lib", "brindle.py")
    marks.mark(deep)        # marked again, only deep in it: the fingerprint, and the copy vouched for, are as they were
    assert not app_install.runnable(python)

    # One file replaced just after the signature passed, the rest of the copy
    # as it was: its mark stays, and the copy isn't vouched for.
    replaced = []

    def a_file_is_replaced():
        if replaced == ["verified"]:
            replaced.append("replaced")
            os.unlink(deep)
            with open(deep, "w") as new:
                new.write("not what was signed")
            marks.mark(deep)

    marks.before_read = a_file_is_replaced
    assert not app_install.settled(own_app, verify=lambda _: replaced.append("verified") or True)
    assert replaced == ["verified", "replaced"] and marks.marked(deep)

    # Finder replaces it all just after its signature passed: the mark comes
    # off only the copy that passed, and the new one isn't vouched for.
    replaced = []

    def finder_replaces_it():
        if replaced == ["verified"]:
            replaced.append("replaced")
            os.rename(os.path.dirname(own_app), tmp_path / "Trash")
            marks.mark(*_tree(str(_bundle(tmp_path))))

    marks.before_read = finder_replaces_it
    assert not app_install.settled(own_app, verify=lambda _: replaced.append("verified") or True)
    assert replaced == ["verified", "replaced"] and marks.marked(python)

    # Not this engine's app, with a mark only deep in it (first look, then its check): left as it is.
    deep = os.path.join(other, app_install.ENGINE, "lib", "brindle.py")
    marks.mark(deep)
    assert [app_install.settled(other, verify=whole) for _ in range(2)] == [False, False]
    assert marks.marked(deep)


@pytest.mark.variant("a launcher start on a changed app must not be refused (the dropped cull); "
                     "off macOS its lines overlap the downloaded-copy scenario, which catches a different gate")
@no_macos_app
def test_a_changed_app_still_starts_through_its_launcher(own_app, monkeypatch):
    """The launcher waits for a settled copy itself: refusing it on the first
    look dropped the daemon's exit-time cull after every update."""
    monkeypatch.setattr(upgrade.install, "_changed", True)
    started = []
    monkeypatch.setattr(subprocess, "Popen", lambda argv, **popen: started.append(argv))

    script = app_install.launcher()
    os.unlink(os.path.join(own_app, app_install.SEAL))      # Finder has deleted the old copy's seal
    sessions.cull_detached()
    assert started == [[script, "_cull"]]
    with pytest.raises(app_install.BeingReplaced):      # the engine itself, named directly, still waits
        spawn.start([os.path.join(own_app, app_install.PYTHON), "-P", "-m", "brindle", "_cull"])

    os.unlink(script)                           # removed since this process wrote it: written again
    assert app_install.launcher() == script and os.access(script, os.X_OK)


def test_a_copy_that_arrives_as_its_vouch_ends_is_still_checked(monkeypatch):
    """The vouching thread's last look found the copy before settled; the
    next copy arrived before it had let go of the bundle. The engine's ask
    for that copy was dropped as a duplicate, and no later look asked again:
    the new copy stayed marked, and every hook waiting on it gave up."""
    threads, looked = [], []
    monkeypatch.setattr(app_install, "threading", SimpleNamespace(
        Thread=lambda target, **_: SimpleNamespace(start=lambda: threads.append(target))))
    monkeypatch.setattr(app_install, "_vouching", set())
    monkeypatch.setattr(app_install, "_again", set())
    monkeypatch.setattr(app_install, "time", _Clock())

    def settled(bundle):
        looked.append(bundle)
        if len(looked) == 1:
            app_install.vouch_soon(bundle, again=True)      # the new copy, seen just as the old one settled
        return True

    monkeypatch.setattr(app_install, "settled", settled)
    app_install.vouch_soon("/Applications/brindle.app")
    threads.pop()()
    assert (looked, threads, app_install._vouching) == (["/Applications/brindle.app"] * 2, [], set())

    # The copy after that, seen just after a thread let go of the bundle: a
    # new thread takes it, and keeps it while it checks. The old thread's
    # cleanup used to take it from the new one too, so the daemon, finding
    # nothing settling, restarted before the new copy's mark came off.
    bundle = "/Applications/brindle.app"
    lock = app_install._lock

    class Handing:
        """_lock, which hands the bundle on as the old thread lets it go."""
        handed = False

        def __enter__(self):
            lock.acquire()
            return self

        def __exit__(self, *_):
            lock.release()
            if not Handing.handed and bundle not in app_install._vouching:
                Handing.handed = True
                app_install.vouch_soon(bundle, again=True)
            return False

    app_install.vouch_soon(bundle)
    monkeypatch.setattr(app_install, "_lock", Handing())
    threads.pop()()
    assert (len(threads), app_install._vouching) == (1, {bundle})


class _Clock:
    """The vouching thread's clock: its pause between looks moves it on."""

    def __init__(self):
        self.now = 0.0

    def monotonic(self):
        return self.now

    def __getattr__(self, name):
        if name.startswith("_"):
            raise AttributeError(name)
        return lambda seconds: setattr(self, "now", self.now + seconds)


@pytest.mark.variant("repeated requests about the same unsettled copy must not extend the vouching deadline")
def test_a_copy_that_never_settles_is_given_up_on_however_often_it_is_asked_about(monkeypatch):
    """Every start held back asks whether the copy is ready, and that asks the
    vouching thread to look. Counted as a new copy, each ask gave the thread a
    fresh patience: a copy that never passed kept it, and a daemon waiting
    for it to end before its restart, running forever."""
    threads, looked, clock = [], [], _Clock()
    monkeypatch.setattr(app_install, "threading", SimpleNamespace(
        Thread=lambda target, **_: SimpleNamespace(start=lambda: threads.append(target))))
    monkeypatch.setattr(app_install, "_vouching", set())
    monkeypatch.setattr(app_install, "_again", set())
    monkeypatch.setattr(app_install, "time", clock)

    def settled(bundle):
        looked.append(clock.now)
        assert len(looked) < 100, "never gave up"
        app_install.vouch_soon(bundle)          # a held-back start asks about it (ready)
        return False

    monkeypatch.setattr(app_install, "settled", settled)
    app_install.vouch_soon("/Applications/brindle.app", patience=10)
    threads.pop()()
    assert (len(looked), threads, app_install._vouching) == (10, [], set())


@pytest.mark.variant("the daemon must restart at its deadline even if the install check remains in progress")
def test_a_replaced_daemon_restarts_by_its_deadline_though_its_check_never_ends(monkeypatch):
    """The daemon waits for its check of the new copy before it restarts,
    from the first time either its watch or a refused launch saw the change,
    but not for ever: a check that never ends kept it on the old code."""
    from brindle.daemon import lifecycle

    monkeypatch.setattr(app_install, "settling", lambda: True)
    daemon = SimpleNamespace(should_exit=False)
    seen = []
    for now in (100.0, 100.0 + lifecycle.UPDATE_SETTLE_SECONDS - 1, 100.0 + lifecycle.UPDATE_SETTLE_SECONDS):
        lifecycle._restart_on_update(daemon, now)
        seen.append(daemon.should_exit)
    assert seen == [False, False, True]


@pytest.mark.variant("the watch must finish a restart requested by a refused launch even if the original stamp returns")
def test_a_restart_a_refused_launch_asked_for_is_finished_by_the_watch(monkeypatch):
    """An agent launch saw the install replaced while the daemon was starting,
    and was refused while the new copy was checked. The install then looked
    as the daemon started on again before its watch first looked: the watch,
    seeing no change, never finished the restart, and every launch after was
    refused for good (the process's own watch stays changed)."""
    import asyncio

    from brindle.daemon import lifecycle, session_review

    stamps, checking, passes = ["the copy started on"], [True], []
    daemon = SimpleNamespace(should_exit=False)
    monkeypatch.setattr(upgrade, "_stamp", lambda: (stamps[-1],))
    monkeypatch.setattr(upgrade, "install", upgrade.InstallWatch())
    monkeypatch.setattr(upgrade, "on_stale_launch", lambda: lifecycle._restart_on_update(daemon, 0))
    monkeypatch.setattr(app_install, "replaced", lambda: None)
    monkeypatch.setattr(app_install, "settling", lambda: checking[0])
    # The watch's other checks are not this test's.
    monkeypatch.setattr(session_review.ReadinessWatch, "sweep_safely", lambda self: None)
    for check in ("_purge_typed_words", "_sync_shared_docs", "_send_share_invites"):
        monkeypatch.setattr(lifecycle, check, lambda: None)

    stamps.append("a new copy")
    with pytest.raises(upgrade.StaleInstall):
        upgrade.check_launch()
    stamps.append("the copy started on")

    async def tick(_seconds):
        passes.append(daemon.should_exit)
        checking[0] = False                     # its check of the new copy ends
        if len(passes) > 3:
            daemon.should_exit = "never restarted"

    asyncio.run(lifecycle._watch(daemon, None, False, wait=tick, clock=lambda: 0))
    assert (passes, daemon.should_exit) == ([False], True)
