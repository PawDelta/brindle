"""macOS helpers for tests/test_app_replace_scenarios.py's end-to-end case:
build a tiny app bundle signed ad hoc, mark a file as downloaded
(com.apple.quarantine), and run brindle's launcher script against it.

The repo allows starting processes only from scripts/, so the test calls
these instead of subprocess itself. Each call is bounded by LIMIT_SECONDS.
"""
from __future__ import annotations

import plistlib
import subprocess
from pathlib import Path

LIMIT_SECONDS = 9
QUARANTINE = "com.apple.quarantine"
# What a browser writes on a download: flags;time;agent;event id.
DOWNLOADED = "0083;6750a1c0;Safari;"
ENGINE = 'echo "engine ran: $*"\n'


def _run(argv: list[str], **kw) -> subprocess.CompletedProcess:
    return subprocess.run(argv, capture_output=True, text=True, stdin=subprocess.DEVNULL,
                          timeout=LIMIT_SECONDS, **kw)


def make_signed_app(app: Path, python: str) -> Path:
    """A minimal ``app`` bundle whose engine interpreter (``python``, a path
    inside it) is a shell script printing its arguments, signed ad hoc so
    ``codesign --verify --deep --strict`` passes on it."""
    contents = app / "Contents"
    (contents / "MacOS").mkdir(parents=True, exist_ok=True)
    (contents / "Info.plist").write_bytes(plistlib.dumps({
        "CFBundleIdentifier": "test.brindle.replace-scenario",
        "CFBundleExecutable": "brindle",
        "CFBundleName": "brindle",
        "CFBundlePackageType": "APPL",
    }))
    main = contents / "MacOS" / "brindle"
    main.write_text("#!/bin/sh\nexit 0\n")
    main.chmod(0o755)
    engine = app / python
    engine.parent.mkdir(parents=True, exist_ok=True)
    engine.write_text("#!/bin/sh\n" + ENGINE)
    engine.chmod(0o755)
    signed = _run(["/usr/bin/codesign", "--force", "--deep", "-s", "-", str(app)])
    if signed.returncode != 0:
        raise RuntimeError(f"codesign failed: {signed.stderr}")
    return app


def mark_downloaded(path: Path) -> None:
    """Put a download's quarantine mark on ``path``, as a browser does."""
    done = _run(["/usr/bin/xattr", "-s", "-w", QUARANTINE, DOWNLOADED, str(path)])
    if done.returncode != 0:
        raise RuntimeError(f"xattr failed: {done.stderr}")


def marked(path: Path) -> bool:
    return _run(["/usr/bin/xattr", "-s", "-p", QUARANTINE, str(path)]).returncode == 0


def run(script: Path, *args: str) -> subprocess.CompletedProcess:
    """Run ``script`` (a launcher) with ``args``, as an agent's hook would."""
    return _run([str(script), *args])


def start(argv: list[str]) -> subprocess.Popen:
    """Start ``argv`` (a launcher) and return at once, as a detached helper is."""
    return subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True)


def finish(proc: subprocess.Popen) -> tuple[int, str]:
    """``proc``'s exit status and output, once it ends (killed past LIMIT_SECONDS)."""
    try:
        out, _ = proc.communicate(timeout=LIMIT_SECONDS)
    except subprocess.TimeoutExpired:
        proc.kill()
        out, _ = proc.communicate()
    return proc.returncode, out
