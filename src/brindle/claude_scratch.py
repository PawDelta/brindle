"""Where Claude Code keeps its sessions' scratchpads, as Claude Code itself
works it out (read from its own code, release 2.1.337):

* the temp root: ``CLAUDE_CODE_TMPDIR``, else ``/tmp`` on macOS and Linux, and
  Node's ``os.tmpdir()`` on Windows;
* in it, a folder of this person's: ``claude-<uid>`` on POSIX, ``claude`` on
  Windows, which has no uid;
* in that, a session's scratchpad at ``<project>/<session>/scratchpad``, the
  project being the folder the session started in, every other character a
  dash; on Windows, unless the session is the desktop app's, the first 16 hex
  digits of that name's lowercased sha256 instead (Windows paths run long).
"""

from __future__ import annotations

import hashlib
import os
import re
import sys


def tmp_root() -> str:
    """The temp root Claude Code puts its own folder in, as written (not resolved)."""
    if os.environ.get("CLAUDE_CODE_TMPDIR"):
        return os.environ["CLAUDE_CODE_TMPDIR"]
    if sys.platform != "win32":
        return "/tmp"
    # Node's os.tmpdir() on Windows: %TEMP%, %TMP%, else the system's own temp folder,
    # without a trailing backslash unless it is a drive's root.
    root = (os.environ.get("TEMP") or os.environ.get("TMP")
            or (os.environ.get("SystemRoot") or os.environ.get("windir") or "") + "\\temp")
    if len(root) > 1 and root.endswith("\\") and not root.endswith(":\\"):
        root = root[:-1]
    return root


def folder_name() -> str:
    """The name of this person's folder in ``tmp_root()``."""
    if sys.platform == "win32":
        return "claude"
    return f"claude-{os.getuid()}"


def base() -> str | None:
    """``<tmp_root>/<folder_name>``, as written, when it is this person's: on POSIX
    owned by their uid, on Windows changeable by nobody but them (its owner one of
    theirs, SYSTEM's or Administrators', and nobody else in its ACL with a right to
    change it). None otherwise, or when it isn't there."""
    path = os.path.join(tmp_root(), folder_name())
    if sys.platform == "win32":
        from brindle import private_file

        try:
            if not os.path.isdir(path) or private_file.other_writers(path):
                return None    # someone else's folder, made to look like this person's
        except (OSError, private_file.NotPrivate):
            return None
        return path
    try:
        if os.stat(path).st_uid != os.getuid():
            return None    # someone else's folder, made to look like this person's
    except OSError:
        return None
    return path


def project_names(start: str) -> list[str]:
    """The names Claude Code may give the folder of the sessions started in ``start``."""
    dashed = re.sub(r"[^A-Za-z0-9]", "-", start)
    if sys.platform == "win32":
        return [hashlib.sha256(dashed.lower().encode()).hexdigest()[:16], dashed]
    return [dashed]
