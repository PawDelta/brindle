"""A wake-up that another process of the same user can send, on Windows.

Windows has no FIFOs, so a waiting send's wake-up (active_ping's waiter) is
a named kernel event of its own. The waiter makes it, auto-resetting and not
yet set, and waits on it. A waker opens the event by its name and sets it.

Only the same user can set it. The event is made with a security
descriptor that the kernel checks on every open: owned by the user's SID,
and with a protected access list (D:P, nothing inherited) that grants all
access to that SID and to no one else. Another user's process can't open
the event to set it, whatever its name. The name lives in the
``Global\\`` namespace, so a command in another logon session of the same
user (an SSH shell, say) still reaches a daemon's waiter. Each name ends in
a random token and an event that already exists is refused, never joined:
a name another user made first can't take a waiter's place.

When the waiter's process ends, the kernel frees the event with its last
handle, and opening it by name then fails with ERROR_FILE_NOT_FOUND. That
is positive evidence that the waiter is gone (``set_event`` returns False),
unlike access denied or any other failure, which raise.
"""

from __future__ import annotations

import ctypes
import math

from brindle import private_file

PREFIX = "Global\\brindle-wake-"

_ERROR_FILE_NOT_FOUND = 2
_ERROR_ALREADY_EXISTS = 183
_EVENT_MODIFY_STATE = 0x0002
_WAIT_OBJECT_0 = 0x0
_WAIT_TIMEOUT = 0x102
_INFINITE = 0xFFFFFFFF
_LONGEST_WAIT_MS = _INFINITE - 1
_SDDL_REVISION = 1


def _libraries():
    """kernel32 and advapi32 with the event calls declared (private_file's,
    which declares its own: SIDs, descriptors, LocalFree, CloseHandle)."""
    from ctypes import wintypes

    kernel32, advapi32 = private_file._windows_libraries()
    handle, dword, boolean, name = wintypes.HANDLE, wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR
    kernel32.CreateEventW.argtypes = [ctypes.c_void_p, boolean, boolean, name]
    kernel32.CreateEventW.restype = handle
    kernel32.OpenEventW.argtypes = [dword, boolean, name]
    kernel32.OpenEventW.restype = handle
    kernel32.SetEvent.argtypes = [handle]
    kernel32.SetEvent.restype = boolean
    kernel32.WaitForSingleObject.argtypes = [handle, dword]
    kernel32.WaitForSingleObject.restype = dword
    return kernel32, advapi32


def _error(code: int | None = None) -> OSError:
    return ctypes.WinError(ctypes.get_last_error() if code is None else code)  # type: ignore[attr-defined]


def create(name: str) -> int:
    """A new event named ``PREFIX + name`` that only this user can open, not
    set; the caller closes it (``close``). OSError if it can't be made or
    the name is taken."""
    kernel32, advapi32 = _libraries()
    sid = private_file._windows_user_sid(kernel32, advapi32)
    descriptor = ctypes.c_void_p()
    # Owned by the user; D:P, a protected list: all access (GA) for the user alone.
    if not advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW(
            f"O:{sid}D:P(A;;GA;;;{sid})", _SDDL_REVISION, ctypes.byref(descriptor), None):
        raise _error()
    try:
        security = private_file._windows_attributes(descriptor)
        ctypes.set_last_error(0)
        event = kernel32.CreateEventW(ctypes.byref(security), False, False, PREFIX + name)
        made = ctypes.get_last_error()
    finally:
        kernel32.LocalFree(descriptor)
    if not event:
        raise _error(made)
    if made == _ERROR_ALREADY_EXISTS:      # someone's own: never joined
        kernel32.CloseHandle(event)
        raise _error(made)
    return event


def set_event(name: str) -> bool:
    """Set the event named ``PREFIX + name``: True once set, False when there
    is no such event (its process has ended). OSError otherwise (access
    denied: not this user's)."""
    kernel32, _ = _libraries()
    event = kernel32.OpenEventW(_EVENT_MODIFY_STATE, False, PREFIX + name)
    if not event:
        failed = ctypes.get_last_error()
        if failed == _ERROR_FILE_NOT_FOUND:
            return False
        raise _error(failed)
    try:
        if not kernel32.SetEvent(event):
            raise _error()
        return True
    finally:
        kernel32.CloseHandle(event)


def wait(event: int, seconds: float | None) -> bool:
    """Until the event is set (True; it resets) or ``seconds`` pass (False).
    ``None`` means wait for the event without a deadline."""
    kernel32, _ = _libraries()
    ms = _INFINITE if seconds is None else min(math.ceil(max(0.0, seconds) * 1000), _LONGEST_WAIT_MS)
    ended = kernel32.WaitForSingleObject(event, ms)
    if ended == _WAIT_OBJECT_0:
        return True
    if ended == _WAIT_TIMEOUT:
        return False
    raise _error()


def close(event: int) -> None:
    kernel32, _ = _libraries()
    kernel32.CloseHandle(event)
