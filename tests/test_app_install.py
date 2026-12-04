"""A macOS app being replaced in Finder is never started from: a program run
from a half-copied bundle is killed, and Finder then abandons the copy and
deletes it, leaving no app (2026-12-03, 0.6.13 and 0.6.14).

Only the launcher script needs macOS (its stat(1) and codesign); the rest runs
anywhere, with the stand-in app below taken as this engine's own."""

import ctypes
import os
import subprocess
import sys

import pytest

from brindle import app_install, spawn, upgrade
from brindle.service import sessions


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


class _Clock:
    now = 0.0

    def __call__(self):
        return self.now


def test_a_bundle_settles_only_once_quiet_and_whole(tmp_path, monkeypatch):
    monkeypatch.setenv("BRINDLE_HOME", str(tmp_path / "home"))
    app, clock, whole = str(_bundle(tmp_path)), _Clock(), [False]

    def look():
        return app_install.settled(app, clock=clock, verify=lambda _: whole[0])

    assert not look()                           # first seen: it may still be changing
    clock.now += app_install.QUIET_SECONDS
    assert not look()                           # quiet, but files are still missing from it
    whole[0] = True
    clock.now += app_install.QUIET_SECONDS
    assert look()
    assert app_install.stamp_path(app).read_text().rstrip("\n") == app_install.fingerprint(app)

    _replace(tmp_path / "Applications" / "brindle.app")
    whole[0] = False
    assert not look()                           # a new copy: what was vouched for is gone
    os.unlink(os.path.join(app, app_install.PYTHON))
    assert not look()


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

    assert run().stdout == "engine ran: -P -m brindle _hook stop\n"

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
    # look for marks after it.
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
        stamp.unlink(missing_ok=True)
        (fakes / "verified").unlink(missing_ok=True)
        for name, text in (("during", during), ("after", after)):
            (fakes / name).unlink(missing_ok=True)
            if text:
                (fakes / name).write_text(text + "\n")
        return run()

    assert checked_run().stdout == "engine ran: -P -m brindle _hook stop\n"
    assert stamp.read_text().rstrip("\n") == app_install.fingerprint(str(app))

    engine, deep = os.fsencode(app / app_install.ENGINE), app / app_install.ENGINE / "lib" / "brindle.py"
    assert libc.setxattr(engine, app_install.QUARANTINE.encode(), b"0081;0;Safari;", 14, 0, 0) == 0
    assert (checked_run().returncode, stamp.exists()) == (app_install.UNAVAILABLE, False)    # the engine folder itself
    assert libc.removexattr(engine, app_install.QUARANTINE.encode(), 0) == 0

    marked = checked_run(during=f"/usr/bin/xattr -w {app_install.QUARANTINE} 0081 {deep}")
    assert (marked.returncode, stamp.exists()) == (app_install.UNAVAILABLE, False)          # marked while it was checked
    assert libc.removexattr(os.fsencode(deep), app_install.QUARANTINE.encode(), 0) == 0

    plist = app / app_install.KEY_FILES[0]
    replaced = checked_run(after=f"rm {plist}; echo newer > {plist}")                       # replaced during the last scan
    assert (replaced.returncode, replaced.stdout, stamp.exists()) == (app_install.UNAVAILABLE, "", False)


def test_nothing_is_execed_into_a_bundle_being_replaced(tmp_path, monkeypatch):
    monkeypatch.setenv("BRINDLE_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(app_install, "MACOS", True)
    app = _bundle(tmp_path)
    python = str(app / app_install.PYTHON)
    execed, checked, handed = [], [], []
    monkeypatch.setattr(os, "execv", lambda path, argv: execed.append(path))
    # The whole-bundle check can take minutes: never on the thread about to exec.
    monkeypatch.setattr(app_install, "_codesign", lambda bundle: checked.append(bundle) or False)
    monkeypatch.setattr(app_install, "vouch_soon", handed.append)
    monkeypatch.setattr(app_install, "QUIET_SECONDS", 0.0)

    argv = [python, "-P", "-m", "brindle", "watch"]
    for _ in range(2):                          # first look, then quiet and only that check left
        assert upgrade._exec(argv, None) is False
    assert (execed, checked) == ([], [])

    for bundle in set(handed):                  # the vouching thread's check passes
        assert app_install.settled(bundle, verify=lambda _: True)
    assert upgrade._exec(argv, None) is True
    assert execed == [python]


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
