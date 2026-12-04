"""macOS helpers for tests/test_app_replace_scenarios.py's end-to-end case:
build a tiny app bundle signed ad hoc, mark a file as downloaded
(com.apple.quarantine), and run brindle's launcher script against it.

The repo allows starting processes only from scripts/, so the test calls
these instead of subprocess itself. The FIFO handshake and launcher exit
share a single LIMIT_SECONDS budget.
"""
from __future__ import annotations

import os
import plistlib
import select
import signal
import subprocess
import time
from collections.abc import Callable
from contextlib import suppress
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


def start(argv: list[str], *, stdin: int = subprocess.DEVNULL) -> subprocess.Popen:
    """Start ``argv`` (a launcher) and return at once, as a detached helper is."""
    return subprocess.Popen(argv, stdin=stdin, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True, start_new_session=True)


def send_stale_stamp(stamp: Path, plain: Path, stale: str, deadline: float, publish: Callable[[], None]) -> None:
    """Publish the new stamp after the launcher opens the FIFO and before it reads EOF."""
    # Only the launcher's cat opens the FIFO for reading. Keep the writer in a
    # child so the parent can stop it if the launcher never reaches that open.
    writer = start(["/bin/sh", "-c",
                    'exec 3>"$1" && /bin/mv -f "$2" "$1" && printf . && read -r go && printf "%s" "$3" >&3',
                    "stamp-writer", str(stamp), str(plain), stale], stdin=subprocess.PIPE)
    try:
        ready, _, _ = select.select([writer.stdout], [], [], max(0, deadline - time.monotonic()))
        if not ready or os.read(writer.stdout.fileno(), 1) != b".":
            raise RuntimeError("launcher did not reach the stamp handshake")
        publish()
        _, err = writer.communicate(input="go\n", timeout=deadline - time.monotonic())
        if writer.returncode:
            raise RuntimeError(f"stamp handshake failed: {err}")
    finally:
        reap(writer)


def finish(proc: subprocess.Popen, deadline: float) -> tuple[int, str]:
    """Read the child's exit status and output within the remaining time."""
    out, _ = proc.communicate(timeout=deadline - time.monotonic())
    return proc.returncode, out


def reap(proc: subprocess.Popen) -> None:
    """Stop an unfinished child and its group, then reap it and close its pipes."""
    with proc:
        if proc.returncode is None:
            # The launcher may still have a cat blocked inside the FIFO open.
            with suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)
