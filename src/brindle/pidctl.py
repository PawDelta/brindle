"""Look at and end a process by its pid, on POSIX and Windows.

``os.kill(pid, 0)`` must never run on Windows: signal 0 is CTRL_C_EVENT there,
and any other signal ends the process. These are the only functions to call
instead; they import nothing of brindle's, so any module may use them.
Failures are the same on both: ProcessLookupError when no process has the
pid, PermissionError when it is one this user may not touch.
"""

from __future__ import annotations

import errno
import os
import signal
import sys
from collections.abc import Callable

WINDOWS = sys.platform == "win32"


def probe(pid: int) -> None:
    """Return if ``pid`` is a process this user may signal, else raise. A
    POSIX process that exited but isn't reaped still counts (``procs.alive``
    leaves it out where it can tell)."""
    if WINDOWS:
        _windows_probe(pid)
    else:
        os.kill(pid, 0)


def exists(pid: int) -> bool:
    """Whether any process has ``pid``, this user's or not."""
    try:
        probe(pid)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def terminate(pid: int) -> None:
    """Ask ``pid`` to end (SIGTERM). Windows has no such request for another
    process: it ends at once, as with ``kill``."""
    if WINDOWS:
        _windows_kill(pid)
    else:
        os.kill(pid, signal.SIGTERM)


def kill(pid: int) -> None:
    """End ``pid`` at once (SIGKILL)."""
    if WINDOWS:
        _windows_kill(pid)
    else:
        os.kill(pid, signal.SIGKILL)


def terminate_tree(pid: int) -> None:
    """Ask ``pid`` and what it started to end. On POSIX, its process group:
    ``pid`` must lead one (``start_new_session``), and a child that left for
    a session of its own isn't reached.

    Windows has no such group, and no such request: ``pid`` and its
    descendants end at once, as with ``kill_tree``. A descendant whose own
    parent has gone can't be told from anyone else's process, so it isn't
    reached. ``pid`` itself may have exited, while someone (its Popen) still
    holds it open."""
    if WINDOWS:
        _windows_kill_tree(pid)
    else:
        os.killpg(pid, signal.SIGTERM)


def kill_tree(pid: int) -> None:
    """``terminate_tree`` with SIGKILL."""
    if WINDOWS:
        _windows_kill_tree(pid)
    else:
        os.killpg(pid, signal.SIGKILL)


# -- Windows ---------------------------------------------------------------------------

_TERMINATE, _QUERY, _SYNCHRONIZE = 0x0001, 0x1000, 0x100000     # OpenProcess access rights
_ACCESS_DENIED, _INVALID_PARAMETER = 5, 87    # winerror
_STILL_ACTIVE = 259                           # GetExitCodeProcess; a process that exits with 259 looks alive
_SNAP_PROCESSES = 0x2                         # CreateToolhelp32Snapshot
_END_MS = 1000                                # how long one ended process has to be gone


def _kernel32():
    import ctypes
    from ctypes import wintypes

    k = ctypes.WinDLL("kernel32", use_last_error=True)  # type: ignore[attr-defined]
    k.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k.OpenProcess.restype = wintypes.HANDLE
    k.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    k.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
    k.CloseHandle.argtypes = [wintypes.HANDLE]
    k.GetProcessTimes.argtypes = [wintypes.HANDLE, *[ctypes.POINTER(wintypes.FILETIME)] * 4]
    k.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    k.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    k.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    k.Process32FirstW.argtypes = k.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.c_void_p]
    return k


def _windows_error(pid: int) -> OSError:
    import ctypes

    code = ctypes.get_last_error()  # type: ignore[attr-defined]
    if code == _INVALID_PARAMETER:     # what OpenProcess says of a pid nothing has
        return ProcessLookupError(errno.ESRCH, f"no process {pid}")
    if code == _ACCESS_DENIED:
        return PermissionError(errno.EPERM, f"process {pid} may not be touched")
    return OSError(errno.EIO, f"process {pid}: Windows error {code}")


def _windows_running(k, handle, pid: int) -> None:
    """Raise ProcessLookupError if the process has exited, its record kept by
    someone's open handle."""
    import ctypes
    from ctypes import wintypes

    code = wintypes.DWORD()
    if not k.GetExitCodeProcess(handle, ctypes.byref(code)):
        raise _windows_error(pid)
    if code.value != _STILL_ACTIVE:
        raise ProcessLookupError(errno.ESRCH, f"process {pid} has exited")


def _windows_end(k, handle, pid: int) -> None:
    _windows_running(k, handle, pid)
    if not k.TerminateProcess(handle, 1):
        refused = _windows_error(pid)
        _windows_running(k, handle, pid)     # one that ended meanwhile is refused as access denied
        raise refused


def _windows_probe(pid: int, end: bool = False) -> None:
    """Raise unless ``pid`` runs; with ``end``, end it. One handle does both,
    so the process ended is the one found running, whoever gets the pid next."""
    k = _kernel32()
    handle = k.OpenProcess(_QUERY | (_TERMINATE if end else 0), False, pid)
    if not handle:
        raise _windows_error(pid)
    try:
        (_windows_end if end else _windows_running)(k, handle, pid)
    finally:
        k.CloseHandle(handle)


def _windows_kill(pid: int) -> None:
    _windows_probe(pid, end=True)


def windows_began(pid: int) -> int:
    """When the running process ``pid`` began, in Windows' own ticks: with the
    pid, which process it is, as a pid comes round again. Windows only (POSIX
    has ``procs.birth_of``); fails as ``probe`` does."""
    import ctypes
    from ctypes import wintypes

    k = _kernel32()
    handle = k.OpenProcess(_QUERY, False, pid)
    if not handle:
        raise _windows_error(pid)
    try:
        _windows_running(k, handle, pid)
        times = [wintypes.FILETIME() for _ in range(4)]     # creation, exit, kernel, user
        if not k.GetProcessTimes(handle, *map(ctypes.byref, times)):
            raise _windows_error(pid)
        return times[0].dwHighDateTime << 32 | times[0].dwLowDateTime
    finally:
        k.CloseHandle(handle)


def _join_tree(tree: dict[int, int], parents: dict[int, int], born: Callable[[int], int | None]) -> list[int]:
    """Add to ``tree`` (pid: when it began) its descendants among ``parents``
    (pid: its parent's pid), and return those added, parents first. Windows
    never updates a parent's pid, so a process older than its parent is
    someone else's, whose real parent had that pid before. ``born`` gives
    None for one that can't be told: neither it nor what it started joins."""
    children: dict[int, list[int]] = {}
    for pid, parent in parents.items():
        children.setdefault(parent, []).append(pid)
    added, look = [], list(tree)
    for parent in look:     # grows as it goes
        for pid in children.get(parent, ()):
            if pid in tree:
                continue
            began = born(pid)
            if began is not None and began >= tree[parent]:
                tree[pid] = began
                added.append(pid)
                look.append(pid)
    return added


def _windows_parents(k) -> dict[int, int]:
    """Every process now, and the pid of the one that started it."""
    import ctypes
    from ctypes import wintypes

    class Entry(ctypes.Structure):     # PROCESSENTRY32W
        _fields_ = [("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD), ("pid", wintypes.DWORD),
                    ("heap", ctypes.c_size_t), ("module", wintypes.DWORD), ("threads", wintypes.DWORD),
                    ("parent", wintypes.DWORD), ("priority", wintypes.LONG), ("flags", wintypes.DWORD),
                    ("exe", wintypes.WCHAR * 260)]

    snapshot = k.CreateToolhelp32Snapshot(_SNAP_PROCESSES, 0)
    if snapshot == ctypes.c_void_p(-1).value:     # INVALID_HANDLE_VALUE
        raise OSError(errno.EIO, f"no process list: Windows error {ctypes.get_last_error()}")  # type: ignore[attr-defined]
    try:
        entry, found = Entry(dwSize=ctypes.sizeof(Entry)), {}
        more = k.Process32FirstW(snapshot, ctypes.byref(entry))
        while more:
            found[entry.pid] = entry.parent
            more = k.Process32NextW(snapshot, ctypes.byref(entry))
        return found
    finally:
        k.CloseHandle(snapshot)


def _windows_kill_tree(pid: int) -> None:
    """End ``pid`` and its descendants, parents first, then look again until
    nothing new has joined (one may start a child as it is ended). Every
    handle stays open till the end, so no pid of the tree is anyone else's
    meanwhile. Like ``killpg``, it raises only when it ended nothing."""
    import ctypes
    from ctypes import wintypes

    k = _kernel32()
    handles: dict[int, int | None] = {}

    def born(p: int) -> int | None:
        if p not in handles:
            handles[p] = k.OpenProcess(_QUERY | _TERMINATE | _SYNCHRONIZE, False, p)
        times = [wintypes.FILETIME() for _ in range(4)]     # creation, exit, kernel, user
        if not handles[p] or not k.GetProcessTimes(handles[p], *map(ctypes.byref, times)):
            return None
        return times[0].dwHighDateTime << 32 | times[0].dwLowDateTime

    try:
        began = born(pid)
        if began is None:
            raise _windows_error(pid)
        tree = {pid: began}
        # The whole tree is read before any of it ends: a child that goes with its parent (a
        # launcher's job object, as a venv's python.exe has) leaves the list, and what it
        # started could no longer be found.
        new = [pid, *_join_tree(tree, _windows_parents(k), born)]
        ended, refused = False, None
        while new:
            for p in new:
                try:
                    _windows_end(k, handles[p], p)
                    ended = True
                except OSError as e:
                    if not isinstance(e, ProcessLookupError):
                        refused = e
            for p in new:
                k.WaitForSingleObject(handles[p], _END_MS)     # until then it may still start one
            new = _join_tree(tree, _windows_parents(k), born)
        if not ended:
            raise refused or ProcessLookupError(errno.ESRCH, f"process {pid} has exited")
    finally:
        for handle in handles.values():
            if handle:
                k.CloseHandle(handle)
