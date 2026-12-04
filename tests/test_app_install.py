"""A macOS app being replaced in Finder is never started from: a program run
from a half-copied bundle is killed, and Finder then abandons the copy and
deletes it, leaving no app (2026-12-03, 0.6.13 and 0.6.14).

Only the launcher script needs macOS (its stat(1) and codesign); the rest runs
anywhere, with the stand-in app below taken as this engine's own."""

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
    return app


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
    monkeypatch.setattr(app_install, "LAUNCHER_WAIT", 1)
    home, app = tmp_path / "home", _bundle(tmp_path)
    script = tmp_path / "launcher"
    script.write_text(app_install.launcher_text(str(app), home))
    script.chmod(0o755)
    stamp = app_install.stamp_path(str(app), home)
    stamp.parent.mkdir(parents=True)
    stamp.write_text(app_install.fingerprint(str(app)) + "\n")

    def run():
        return subprocess.run([str(script), "_hook", "stop"], capture_output=True, text=True, timeout=120)

    assert run().stdout == "engine ran: -P -m brindle _hook stop\n"

    _replace(app)                               # being replaced: not the copy vouched for, and not whole
    skipped = run()
    # A failure, not a quiet success: the permission hooks (`... || exit 2`) must still block.
    assert (skipped.returncode, skipped.stdout) == (app_install.UNAVAILABLE, "")
    assert "_hook stop" in (home / "bin" / "launcher.log").read_text()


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


def test_a_changed_app_still_starts_through_its_launcher(own_app, monkeypatch):
    """The launcher waits for a settled copy itself: refusing it on the first
    look dropped the daemon's exit-time cull after every update."""
    monkeypatch.setattr(upgrade.install, "_changed", True)
    started = []
    monkeypatch.setattr(subprocess, "Popen", lambda argv, **popen: started.append(argv))

    sessions.cull_detached()
    script = app_install.launcher()
    assert started == [[script, "_cull"]]
    with pytest.raises(app_install.BeingReplaced):      # the engine itself, named directly, still waits
        spawn.start([os.path.join(own_app, app_install.PYTHON), "-P", "-m", "brindle", "_cull"])

    os.unlink(script)                           # removed since this process wrote it: written again
    assert app_install.launcher() == script and os.access(script, os.X_OK)
