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


def slashed(path: str) -> str:
    """``path`` with forward slashes on Windows, for text that goes by
    prefixes and names split on ``/``; elsewhere unchanged."""
    return path.replace("\\", "/") if windows() else path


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
