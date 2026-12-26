"""File locks between processes, on POSIX (``flock``) and Windows (``LockFileEx``).

Every function takes an open file or a descriptor, except ``locked``, which
opens a path. A lock belongs to the open file: closing it, or the holder's
death, lets it go, and a second open of the same file (in this process too)
is another holder. A lock that isn't free raises BlockingIOError when the
caller asked not to wait, the same exception ``flock`` raises.

Lock through this module, never ``fcntl.flock`` directly: Windows has no fcntl.

``acquire``/``release``   take and let go of a lock by hand
``held``                  the same as a context manager over an open file
``locked``                open a lock file, hold it, close it
``acquire_within``        wait for a bounded time

What Windows can't do, so a caller that runs there must not rely on it:

- change a lock it holds from shared to exclusive or back (``flock`` converts
  it; ``LockFileEx`` would wait on itself): release it first;
- pass a held lock to a child process with the descriptor: there a lock
  belongs to the process that took it as well;
- unlink or rename a lock file while anyone has it open;
- interrupt a blocking wait with Ctrl-C.

Windows locks are mandatory, so brindle normally locks a byte far past the
end of any file: the contents stay readable and writable by those who don't
hold it. ``acquire_cargo`` uses Cargo's whole-file range instead.
``msvcrt.locking`` isn't used: it has no shared locks and gives up a wait
after ten tries.
"""

from __future__ import annotations

import errno
import os
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import IO, Any

try:
    import fcntl
except ImportError:     # Windows
    fcntl = None  # type: ignore[assignment]

# Windows: seconds between two looks at a lock in acquire_within.
POLL = 0.05


def _fd(file: int | IO[Any]) -> int:
    return file if isinstance(file, int) else file.fileno()


def acquire(file: int | IO[Any], *, shared: bool = False, blocking: bool = True) -> None:
    """Lock ``file``, exclusively unless ``shared``. With ``blocking`` false, raise
    BlockingIOError rather than wait."""
    if fcntl is None:
        _windows_lock(_fd(file), shared, blocking)
        return
    fcntl.flock(_fd(file), (fcntl.LOCK_SH if shared else fcntl.LOCK_EX) | (0 if blocking else fcntl.LOCK_NB))


def acquire_cargo(file: IO[Any]) -> None:
    """Take Cargo's exclusive lock without waiting. Close the file to release it."""
    if fcntl is None:
        _windows_lock(_fd(file), shared=False, blocking=False, whole_file=True)
    else:
        acquire(file, blocking=False)


def release(file: int | IO[Any]) -> None:
    """Let go of ``file``'s lock; nothing happens if it has none. Closing
    the file does this too."""
    if fcntl is None:
        _windows_unlock(_fd(file))
        return
    fcntl.flock(_fd(file), fcntl.LOCK_UN)


@contextmanager
def held(file: int | IO[Any], *, shared: bool = False, blocking: bool = True) -> Iterator[None]:
    """Hold ``file``'s lock for the block; ``file`` stays open after it."""
    acquire(file, shared=shared, blocking=blocking)
    try:
        yield
    finally:
        release(file)


@contextmanager
def locked(path: str | os.PathLike[str], *, shared: bool = False, blocking: bool = True) -> Iterator[int]:
    """Hold the lock file ``path`` (made, private to this user, if missing)
    for the block, which gets its descriptor."""
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        acquire(fd, shared=shared, blocking=blocking)
        yield fd
    finally:
        os.close(fd)     # closing lets the lock go


def acquire_within(fd: int, seconds: float) -> bool:
    """Take ``fd``'s lock, exclusively, within ``seconds``: True once held,
    False past that. The wait is a thread's of its own, on a descriptor of
    its own that shares ``fd``'s open file (so the lock it takes is
    ``fd``'s); a lock it gets after the caller gave up is let go at once."""
    try:
        acquire(fd, blocking=False)
        return True
    except BlockingIOError:
        pass
    if fcntl is None:
        return _windows_poll(fd, seconds)
    mine = os.dup(fd)
    got, guard, late = threading.Event(), threading.Lock(), []

    def take() -> None:
        try:
            acquire(mine)
            with guard:
                if late:
                    release(mine)
                else:
                    got.set()
        except OSError:
            pass
        finally:
            os.close(mine)

    threading.Thread(target=take, daemon=True, name="brindle-lock-wait").start()
    if got.wait(seconds):
        return True
    with guard:
        if got.is_set():
            return True
        late.append(True)
    return False


# -- Windows ---------------------------------------------------------------------------

_FAIL_IMMEDIATELY, _EXCLUSIVE = 0x1, 0x2      # LockFileEx flags
_LOCK_VIOLATION, _NOT_LOCKED = 33, 158        # winerror
_OFFSET_HIGH = 0x40000000                     # the byte locked is at 2**62


def _windows_poll(fd: int, seconds: float) -> bool:
    # Not a waiting thread, as on POSIX: while one waited in LockFileEx, every
    # other use of the same open file would wait behind it.
    end, pause = time.monotonic() + seconds, threading.Event()
    while time.monotonic() < end:
        pause.wait(POLL)
        try:
            acquire(fd, blocking=False)
            return True
        except BlockingIOError:
            continue
    return False


def _windows_call(name: str, fd: int, *args: int, whole_file: bool = False) -> int:
    """Call LockFileEx or UnlockFileEx. Return 0 or the Windows error code."""
    import ctypes
    import msvcrt
    from ctypes import wintypes

    class Overlapped(ctypes.Structure):
        _fields_ = [("Internal", ctypes.c_size_t), ("InternalHigh", ctypes.c_size_t),
                    ("Offset", wintypes.DWORD), ("OffsetHigh", wintypes.DWORD), ("hEvent", wintypes.HANDLE)]

    call = getattr(ctypes.WinDLL("kernel32", use_last_error=True), name)  # type: ignore[attr-defined]
    call.argtypes = [wintypes.HANDLE, *[wintypes.DWORD] * (len(args) + 2), ctypes.POINTER(Overlapped)]
    call.restype = wintypes.BOOL
    where = Overlapped(OffsetHigh=0 if whole_file else _OFFSET_HIGH)
    low, high = (0xFFFFFFFF, 0xFFFFFFFF) if whole_file else (1, 0)
    handle = msvcrt.get_osfhandle(fd)  # type: ignore[attr-defined]
    if call(handle, *args, low, high, ctypes.byref(where)):
        return 0
    return ctypes.get_last_error()  # type: ignore[attr-defined]


def _windows_lock(fd: int, shared: bool, blocking: bool, *, whole_file: bool = False) -> None:
    flags = (0 if shared else _EXCLUSIVE) | (0 if blocking else _FAIL_IMMEDIATELY)
    error = _windows_call("LockFileEx", fd, flags, 0, whole_file=whole_file)
    if error == _LOCK_VIOLATION:
        raise BlockingIOError(errno.EAGAIN, "the file is locked")
    if error:
        raise OSError(errno.EIO, f"LockFileEx failed (Windows error {error})")


def _windows_unlock(fd: int) -> None:
    error = _windows_call("UnlockFileEx", fd, 0)          # reserved
    if error and error != _NOT_LOCKED:
        raise OSError(errno.EIO, f"UnlockFileEx failed (Windows error {error})")
