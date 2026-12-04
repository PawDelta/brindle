"""A macOS app being replaced in Finder is never started from: a program run
from a half-copied bundle is killed, and Finder then abandons the copy and
deletes it, leaving no app (2026-12-03, 0.6.13 and 0.6.14)."""

import os
import subprocess
import sys

import pytest

from brindle import app_install, upgrade

pytestmark = pytest.mark.skipif(sys.platform != "darwin", reason="app bundles are macOS's")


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
    app = _bundle(tmp_path)
    python = str(app / app_install.PYTHON)
    execed = []
    monkeypatch.setattr(os, "execv", lambda path, argv: execed.append(path))
    monkeypatch.setattr(app_install, "_codesign", lambda _: False)     # the copy isn't complete

    for _ in range(3):
        assert upgrade._exec([python, "-P", "-m", "brindle", "watch"], None) is False
        monkeypatch.setattr(app_install, "QUIET_SECONDS", 0.0)
    assert execed == []
