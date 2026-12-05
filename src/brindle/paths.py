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


def windows() -> bool:
    return sys.platform == "win32"


def native(path: str | os.PathLike[str]) -> str:
    """``path`` as brindle stores it: on Windows with backslashes, an
    upper-case drive letter and long names; elsewhere unchanged."""
    text = os.fspath(path)
    if not text or not windows():
        return text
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


def slashed(path: str) -> str:
    """``path`` with forward slashes on Windows, for text that goes by
    prefixes and names split on ``/``; elsewhere unchanged."""
    return path.replace("\\", "/") if windows() else path


def match_key(path: str) -> str:
    """``path``, or a pattern of paths, as path rules compare it. On Windows
    one file has many spellings, and each must meet the same rule: either
    slash, any case, a ``\\\\?\\`` or ``\\\\.\\`` prefix (``\\\\?\\UNC\\`` is a
    UNC path's ``//``), a doubled slash, a dot or space at a name's end and
    the file's default stream (``::$DATA``) change nothing, so the key has
    forward slashes, folded case and none of those. A UNC path keeps its
    leading ``//``. A stream (``x.py:s``) is its file's. Elsewhere it is the
    text as given."""
    if not windows():
        return path
    text = path.replace("\\", "/")
    text = re.sub(r"^//[?.]/(?:(unc)/)?", lambda m: "//" if m.group(1) else "", text, flags=re.IGNORECASE)
    drive = text[:2] if re.match(r"[A-Za-z]:", text) else ""
    text = re.sub(r":[^/]*", "", text[len(drive):])
    lead = "//" if text.startswith("//") and not drive else ""
    text = lead + re.sub(r"/{2,}", "/", text[len(lead):])
    text = re.sub(r"(?<=[^./])[. ]+(?=/|$)", "", text)
    return (drive + text).casefold()


def drive_form(path: str) -> str | None:
    """On Windows, the drive path another spelling of one may stand for:
    Git Bash's ``/c/x``, Cygwin's ``/cygdrive/c/x`` and WSL's ``/mnt/c/x``
    are ``c:/x``, and so is a drive's administrative share,
    ``\\\\host\\c$\\x`` (this machine's C: when the host is this one). None
    for any other path, and anywhere but Windows."""
    if not windows():
        return None
    path = re.sub(r"^[\\/]{2}\?[\\/]unc[\\/]", "//", path, flags=re.IGNORECASE)
    found = (re.match(r"^[\\/]{2}(?![?.][\\/])[^\\/]+[\\/]+([A-Za-z])\$(?=[\\/]|$)", path)
             or re.match(r"^[\\/]+(?:cygdrive[\\/]+|mnt[\\/]+)?([A-Za-z])(?=[\\/]|$)", path))
    if not found:
        return None
    return f"{found.group(1)}:/" + path[found.end():].lstrip("\\/")


def placeable(path: str) -> bool:
    """Whether brindle can tell which file ``path`` names. On Windows a
    device path (``\\\\?\\GLOBALROOT\\...``, ``\\\\.\\PhysicalDrive0``) can't be
    placed on a drive or share, so no rule about one can be checked; a
    ``\\\\?\\`` or ``\\\\.\\`` prefix before a drive or ``UNC\\`` is only a
    prefix. Elsewhere every path can."""
    if not windows():
        return True
    device = re.match(r"^[\\/]{2}[?.][\\/](.*)", path)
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
