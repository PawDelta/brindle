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

    Raises NotImplementedError on Windows for now: it has no process groups
    to signal, and a tree there needs a job object made when ``pid`` starts."""
    if WINDOWS:
        raise NotImplementedError("ending a process tree on Windows")
    os.killpg(pid, signal.SIGTERM)


def kill_tree(pid: int) -> None:
    """``terminate_tree`` with SIGKILL; on Windows NotImplementedError too."""
    if WINDOWS:
        raise NotImplementedError("ending a process tree on Windows")
    os.killpg(pid, signal.SIGKILL)


# -- Windows ---------------------------------------------------------------------------

_TERMINATE, _QUERY = 0x0001, 0x1000           # OpenProcess access rights
_ACCESS_DENIED, _INVALID_PARAMETER = 5, 87    # winerror
_STILL_ACTIVE = 259                           # GetExitCodeProcess; a process that exits with 259 looks alive


def _kernel32():
    import ctypes
    from ctypes import wintypes

    k = ctypes.WinDLL("kernel32", use_last_error=True)  # type: ignore[attr-defined]
    k.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k.OpenProcess.restype = wintypes.HANDLE
    k.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    k.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
    k.CloseHandle.argtypes = [wintypes.HANDLE]
    return k


def _windows_error(pid: int) -> OSError:
    import ctypes

    code = ctypes.get_last_error()  # type: ignore[attr-defined]
    if code == _INVALID_PARAMETER:     # what OpenProcess says of a pid nothing has
        return ProcessLookupError(errno.ESRCH, f"no process {pid}")
    if code == _ACCESS_DENIED:
        return PermissionError(errno.EPERM, f"process {pid} may not be touched")
    return OSError(errno.EIO, f"process {pid}: Windows error {code}")


def _windows_probe(pid: int) -> None:
    import ctypes
    from ctypes import wintypes

    k = _kernel32()
    handle = k.OpenProcess(_QUERY, False, pid)
    if not handle:
        raise _windows_error(pid)
    try:
        code = wintypes.DWORD()
        if not k.GetExitCodeProcess(handle, ctypes.byref(code)):
            raise _windows_error(pid)
    finally:
        k.CloseHandle(handle)
    if code.value != _STILL_ACTIVE:    # exited, its record kept by someone's open handle
        raise ProcessLookupError(errno.ESRCH, f"process {pid} has exited")


def _windows_kill(pid: int) -> None:
    _windows_probe(pid)     # TerminateProcess says "access denied" of one that has exited
    k = _kernel32()
    handle = k.OpenProcess(_TERMINATE, False, pid)
    if not handle:
        raise _windows_error(pid)
    try:
        if not k.TerminateProcess(handle, 1):
            raise _windows_error(pid)
    finally:
        k.CloseHandle(handle)
