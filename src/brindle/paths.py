"""One spelling for a folder.

On Windows one folder has several spellings: git answers ``C:/Users/me/proj``,
Python's own paths read ``C:\\Users\\me\\proj``, the drive letter's case
varies, and a short (8.3) name such as ``RUNNER~1`` stands for a long one.
brindle stores and compares folders as text, so it puts what git answers into
``native`` spelling before keeping it, and compares two folders by ``key``.
Rows written before this keep their spelling: lookups go by ``key``, so they
still match without rewriting them.

Elsewhere both are the text as given: POSIX paths are case-sensitive and a
backslash is an ordinary character in a name.

Whether this is Windows is asked at each call (``sys.platform``), so a test
can say it is.
"""

from __future__ import annotations

import ntpath
import os
import re
import sys


# A \\?\ or \\.\ prefix before a drive or UNC\ only says how to reach the
# same folder (\\?\UNC\host\share is \\host\share).
_PREFIXED_DRIVE = re.compile(r"^[\\/]{2}[?.][\\/](?=[A-Za-z]:(?:[\\/]|$))")
_PREFIXED_UNC = re.compile(r"^[\\/]{2}[?.][\\/]unc[\\/]", re.IGNORECASE)


def windows() -> bool:
    return sys.platform == "win32"


def native(path: str | os.PathLike[str]) -> str:
    """``path`` as brindle stores it: on Windows with backslashes, an
    upper-case drive letter, long names and no ``\\\\?\\`` or ``\\\\.\\``
    prefix before a drive or ``UNC\\`` (a device path keeps its own);
    elsewhere unchanged."""
    text = os.fspath(path)
    if not text or not windows():
        return text
    text = _PREFIXED_UNC.sub(r"\\\\", text)
    text = _PREFIXED_DRIVE.sub("", text)
    text = ntpath.normpath(text)
    if len(text) >= 2 and text[1] == ":":
        text = text[0].upper() + text[1:]
    if "~" in text:
        text = _long(text)
    return text


def key(path: str | os.PathLike[str]) -> str:
    """What two spellings of one folder share: ``native``, and on Windows
    with its case folded too (its file system ignores case)."""
    text = native(path)
    return ntpath.normcase(text) if windows() else text


def same(a: str | os.PathLike[str] | None, b: str | os.PathLike[str] | None) -> bool:
    """Whether ``a`` and ``b`` spell the same folder (None is no folder)."""
    return a is not None and b is not None and key(a) == key(b)


def sql_same(column: str) -> str:
    """SQL that compares a folder ``column`` with a ``?`` given as
    ``sql_arg``: on Windows by ``key`` on both sides (``path_key``, which
    every brindle database connection has), so a row stored in another
    spelling of the folder still matches; elsewhere as text, which can use
    an index."""
    return f"path_key({column})=?" if windows() else f"{column}=?"


def sql_arg(path: str | os.PathLike[str]) -> str:
    """The value for a ``sql_same`` comparison."""
    return key(path)


def slashed(path: str) -> str:
    """``path`` with forward slashes on Windows, for text that goes by
    prefixes and names split on ``/``; elsewhere unchanged."""
    return path.replace("\\", "/") if windows() else path


# Windows' prefixes that only say how to read the rest: Win32's \\?\ and \\.\, and the
# NT object manager's \??\, before a drive or UNC\ (a UNC path's \\). Before anything
# else (\\?\GLOBALROOT\...) they name a device, and stay: its key never looks relative.
_PREFIX = re.compile(r"^(?:[\\/]{2}[?.]|[\\/]\?\?)[\\/](?:(unc)[\\/]|(?=[A-Za-z]:(?:[\\/]|$)))", re.IGNORECASE)


def unprefixed(path: str) -> str:
    """On Windows ``path`` without a ``\\\\?\\``, ``\\\\.\\`` or ``\\??\\``
    prefix before its drive or ``UNC\\`` (``\\\\?\\UNC\\server`` is
    ``\\\\server``); a device path keeps its own. Elsewhere unchanged."""
    if not windows():
        return path
    return _PREFIX.sub(lambda m: "\\\\" if m.group(1) else "", path)


def extended(path: str | os.PathLike[str]) -> str:
    """``path`` as brindle opens a file that may lie past Windows' 260-character
    limit (MAX_PATH): an absolute path as an extended-length one
    (``\\\\?\\C:\\...``, ``\\\\?\\UNC\\host\\share\\...``), which Windows opens
    at any length even with long paths off, as most people's are. Node, and so
    Claude Code, always opens files that way, so it writes files there that
    Python reaches only like this. Normalized first: the prefix turns Windows'
    own normalizing off. A relative path, one already prefixed, and any path
    elsewhere stay as they are."""
    text = os.fspath(path)
    if not text or not windows() or re.match(r"^(?:[\\/]{2}[?.]|[\\/]\?\?)[\\/]", text):
        return text
    text = ntpath.normpath(text)
    if re.match(r"^[A-Za-z]:\\", text):
        return "\\\\?\\" + text
    if re.match(r"^\\\\[^\\]", text):
        return "\\\\?\\UNC\\" + text[2:]
    return text


def match_key(path: str, pattern: bool = False) -> str:
    """``path``, or a pattern of paths (``pattern``: a glob), as path rules
    compare it. On Windows one file has many spellings, and each must meet
    the same rule: either slash, any case, a prefix (``unprefixed``), a
    doubled slash, a dot or space at a name's end and the file's default
    stream (``::$DATA``) change nothing, so the key has forward slashes,
    folded case and none of those. A UNC path keeps its leading ``//``. A
    stream (``x.py:s``) is its file's. A glob's drive may itself be a
    wildcard or a class (``?:\\x``, ``[cd]:\\x``), and its colons are its own:
    a glob names no stream. Elsewhere it is the text as given.

    This normalizes for path rules and does not match: pass ``pattern=True``
    only for a glob rule, as ``permissions.py`` does. Whether two folders are
    the same is ``same`` or ``key``."""
    if not windows():
        return path
    text = unprefixed(path).replace("\\", "/")
    found = re.match(r"(?:[A-Za-z?*]|\[[^\]/]*\]):" if pattern else r"[A-Za-z]:", text)
    drive = found.group() if found else ""
    text = text[len(drive):] if pattern else re.sub(r":[^/]*", "", text[len(drive):])
    lead = "//" if text.startswith("//") and not drive else ""
    text = lead + re.sub(r"/{2,}", "/", text[len(lead):])
    text = re.sub(r"(?<=[^./])[. ]+(?=/|$)", "", text)
    return (drive + text).casefold()


def below(path: str, root: str) -> str | None:
    """``path`` relative to the folder ``root`` (as os.path.relpath gives it)
    when it lies inside it, else None (also when it is ``root``). A file
    system's root (``/``, ``C:\\``) holds every other path on it. Inside is
    decided by match_key, and the relative path taken from both unprefixed:
    to relpath ``\\\\?\\C:\\x`` and ``C:\\`` are on two drives."""
    if not windows():
        base = root.rstrip(os.sep)
        inside = path.startswith(base + os.sep) and path.rstrip(os.sep) != base
        return os.path.relpath(path, root) if inside else None
    key, root_key = match_key(path).rstrip("/"), match_key(root).rstrip("/")
    if not key.startswith(root_key + "/"):
        return None
    try:
        return ntpath.relpath(unprefixed(path), unprefixed(root))
    except ValueError:    # one folder to the key, two to relpath (C:\x and \\localhost\c$\x...)
        return key[len(root_key) + 1:]


def drive_form(path: str) -> str | None:
    """On Windows, the drive path another spelling of one may stand for:
    Git Bash's ``/c/x``, Cygwin's ``/cygdrive/c/x`` and WSL's ``/mnt/c/x``
    are ``c:/x``, and so is a drive's administrative share,
    ``\\\\host\\c$\\x`` (this machine's C: when the host is this one). None
    for any other path, and anywhere but Windows."""
    if not windows():
        return None
    path = unprefixed(path)
    found = (re.match(r"^[\\/]{2}(?![?.][\\/])[^\\/]+[\\/]+([A-Za-z])\$(?=[\\/]|$)", path)
             or re.match(r"^[\\/]+(?:cygdrive[\\/]+|mnt[\\/]+)?([A-Za-z])(?=[\\/]|$)", path))
    if not found:
        return None
    return f"{found.group(1)}:/" + path[found.end():].lstrip("\\/")


def placeable(path: str) -> bool:
    """Whether brindle can tell which file ``path`` names. On Windows a
    device path (``\\\\?\\GLOBALROOT\\...``, ``\\\\.\\PhysicalDrive0``,
    ``\\??\\Volume{...}``) can't be placed on a drive or share, so no rule
    about one can be checked; a prefix (``unprefixed``) before a drive or
    ``UNC\\`` is only a prefix. Elsewhere every path can."""
    if not windows():
        return True
    device = re.match(r"^(?:[\\/]{2}[?.]|[\\/]\?\?)[\\/](.*)", path)
    return device is None or bool(re.match(r"[A-Za-z]:(?:[\\/]|$)|unc[\\/]", device.group(1), re.IGNORECASE))


def _long(text: str) -> str:
    """A short (8.3) name made long, where Windows can tell (the folder exists)."""
    if sys.platform != "win32":
        return text
    import ctypes

    size = ctypes.windll.kernel32.GetLongPathNameW(text, None, 0)
    if not size:
        return text
    buf = ctypes.create_unicode_buffer(size)
    if not ctypes.windll.kernel32.GetLongPathNameW(text, buf, size):
        return text
    return buf.value
