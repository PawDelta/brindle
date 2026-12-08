"""Where Claude Code keeps its sessions' scratchpads, as Claude Code itself
works it out (read from its own code, release 2.1.337):

* the temp root: ``CLAUDE_CODE_TMPDIR``, else ``/tmp`` on macOS and Linux, and
  Node's ``os.tmpdir()`` on Windows;
* in it, a folder of this person's: ``claude-<uid>`` on POSIX, ``claude`` on
  Windows, which has no uid;
* in that, a session's scratchpad at ``<project>/<session>/scratchpad``, the
  project being the folder the session started in, every other character a
  dash, and when that runs past 200 characters its first 200 then ``-`` and a
  hash of the folder; on Windows, unless the session is the desktop app's, the
  first 16 hex digits of that name's lowercased sha256 instead (Windows paths
  run long);
* or, behind Claude Code's ``tengu_rosy_mitten`` flag, at
  ``s/<12 digits from the session id's sha256>/scratchpad`` (session_folder),
  which names no project.
"""

from __future__ import annotations

import hashlib
import os
import re
import sys
from collections.abc import Iterable

MAX_NAME = 200       # Claude Code cuts a project name longer than this
SHORT = "s"          # the folder of the short layout's sessions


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


def _string_hash(text: str) -> str:
    """Claude Code's hash suffix of a long project name: the 32-bit
    ``h * 31 + unit`` over ``text``'s UTF-16 code units, made positive,
    in base 36."""
    data = text.encode("utf-16-le", "surrogatepass")
    h = 0
    for i in range(0, len(data), 2):
        h = (h * 31 + int.from_bytes(data[i:i + 2], "little")) & 0xFFFFFFFF
    n = abs(h - (1 << 32) if h >= 1 << 31 else h)
    digits = ""
    while True:
        n, d = divmod(n, 36)
        digits = "0123456789abcdefghijklmnopqrstuvwxyz"[d] + digits
        if not n:
            return digits


def dashed_name(start: str) -> str:
    """Claude Code's name for a folder of its own about the folder ``start``
    (its scratchpads', and its cache's, where its MCP logs are): every other
    character a dash, and when that runs past 200 characters its first 200
    then ``-`` and a hash of ``start``."""
    dashed = re.sub(r"[^A-Za-z0-9]", "-", start)
    if len(dashed) > MAX_NAME:
        dashed = f"{dashed[:MAX_NAME]}-{_string_hash(start)}"
    return dashed


def project_names(start: str) -> list[str]:
    """The names Claude Code may give the folder of the sessions started in ``start``."""
    dashed = dashed_name(start)
    if sys.platform == "win32":
        return [hashlib.sha256(dashed.lower().encode()).hexdigest()[:16], dashed]
    return [dashed]


def session_folder(session: str) -> str:
    """The folder in ``SHORT`` of Claude Code session ``session``'s scratchpad:
    the first 8 bytes of its lowercased id's sha256, as a number, mod 10**12,
    in 12 digits."""
    n = int.from_bytes(hashlib.sha256(session.lower().encode()).digest()[:8], "big")
    return f"{n % 10 ** 12:012d}"


def scratchpads(starts: Iterable[str], sessions: Iterable[str]) -> list[str]:
    """The scratchpads in ``base()``, in each layout, of every session started
    in one of ``starts`` and of each session in ``sessions`` (the short
    layout names no project): real folders, none a link. Empty when ``base()``
    is not this person's.

    Looked at through ``paths.extended``: a long project name (200 characters
    and its hash) puts a scratchpad past Windows' 260-character limit, where
    Claude Code (Node) still makes it, and Python reaches it only that way.
    Each is given as written, without that prefix."""
    from brindle import paths

    root = base()
    if root is None:
        return []    # none, or someone else's folder made to look like this person's
    found = []
    for start in dict.fromkeys(s for s in starts if s):
        for name in project_names(start):
            project = os.path.join(root, name)
            try:
                inside = os.listdir(paths.extended(project))
            except OSError:
                continue
            found += [os.path.join(project, s, "scratchpad") for s in sorted(inside) if not s.startswith(".")]
    for session in dict.fromkeys(s for s in sessions if s):
        found.append(os.path.join(root, SHORT, session_folder(session), "scratchpad"))
    return [p for p in dict.fromkeys(found)
            if os.path.isdir(paths.extended(p)) and not os.path.islink(paths.extended(p))]
