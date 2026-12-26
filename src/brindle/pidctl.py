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
import struct
import sys
from collections.abc import Callable, Collection

WINDOWS = sys.platform == "win32"
# What a message to the person calls the machine brindle runs on (the app's own: app/src/lib/platform.ts).
THIS_MACHINE = "this Mac" if sys.platform == "darwin" else "this computer"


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
_NO_MORE_FILES = 18                           # winerror: how Process32NextW says the walk is over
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
    k.Thread32First.argtypes = k.Thread32Next.argtypes = [wintypes.HANDLE, ctypes.c_void_p]
    k.OpenThread.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k.OpenThread.restype = wintypes.HANDLE
    k.ResumeThread.argtypes = [wintypes.HANDLE]
    k.ResumeThread.restype = wintypes.DWORD
    k.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    k.CreateJobObjectW.restype = wintypes.HANDLE
    k.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    k.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    k.GetSystemTimeAsFileTime.argtypes = [ctypes.POINTER(wintypes.FILETIME)]
    return k


def _ntdll():
    import ctypes
    from ctypes import wintypes

    nt = ctypes.WinDLL("ntdll")  # type: ignore[attr-defined]
    nt.NtQueryInformationProcess.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.ULONG,
                                             ctypes.POINTER(wintypes.ULONG)]
    nt.NtQueryInformationProcess.restype = ctypes.c_long
    return nt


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


_COMMAND_LINE = 60      # NtQueryInformationProcess: ProcessCommandLineInformation (Windows 8.1 and later)


def windows_command_line(pid: int) -> tuple[int, str]:
    """When the running process ``pid`` began (as ``windows_began``) and its
    command line, both read through one handle, so they are one process's:
    what Windows' process list (``procs.windows_table``) gives for it, without
    listing every process. Windows only; fails as ``probe`` does."""
    k = _kernel32()
    handle = k.OpenProcess(_QUERY, False, pid)
    if not handle:
        raise _windows_error(pid)
    try:
        _windows_running(k, handle, pid)
        began = _windows_times(k, handle)
        if began is None:
            raise _windows_error(pid)
        return began, _windows_line(handle, pid)
    finally:
        k.CloseHandle(handle)


def windows_program(pid: int) -> tuple[int, str]:
    """When the running process ``pid`` began (as ``windows_began``) and the
    full path of its program, both read through one handle, so they are one
    process's. Windows only; fails as ``probe`` does."""
    import ctypes
    from ctypes import wintypes

    k = _kernel32()
    handle = k.OpenProcess(_QUERY, False, pid)
    if not handle:
        raise _windows_error(pid)
    try:
        _windows_running(k, handle, pid)
        began = _windows_times(k, handle)
        if began is None:
            raise _windows_error(pid)
        size = wintypes.DWORD(32768)
        path = ctypes.create_unicode_buffer(size.value)
        query = k.QueryFullProcessImageNameW
        query.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)]
        if not query(handle, 0, path, ctypes.byref(size)):
            raise _windows_error(pid)
        return began, path.value
    finally:
        k.CloseHandle(handle)


TCP_LISTEN = 2                  # MIB_TCP_STATE_LISTEN
_TCP_OWNER_PID_ALL = 5          # GetExtendedTcpTable: TCP_TABLE_OWNER_PID_ALL, listening rows too
_INSUFFICIENT_BUFFER = 122      # winerror
# MIB_TCPROW_OWNER_PID: state, local address, local port, remote address, remote port, owning pid;
# MIB_TCP6ROW_OWNER_PID: local address and scope, local port, remote address and scope, remote port,
# state, owning pid. A port is in network order in its DWORD's low bytes. Rows follow dwNumEntries.
_PID_ROW4 = struct.Struct("<I4x2s2x4x2s2xI")
_PID_ROW6 = struct.Struct("<16x4x2s2x16x4x2s2xII")
_PID_ROWS_AT = 4


def _tcp_rows(raw: bytes, version: int, pid: int) -> list[tuple[int, int, int]]:
    """``pid``'s rows of a TCP_TABLE_OWNER_PID_ALL table as GetExtendedTcpTable fills
    it for IP ``version`` 4 or 6: (local port, remote port, state) each."""
    count = struct.unpack_from("<I", raw)[0]
    row = _PID_ROW4 if version == 4 else _PID_ROW6
    if _PID_ROWS_AT + count * row.size > len(raw):
        raise OSError(errno.EIO, "the TCP table is shorter than it says")
    found = []
    for at in range(_PID_ROWS_AT, _PID_ROWS_AT + count * row.size, row.size):
        if version == 4:
            state, local, remote, owner = row.unpack_from(raw, at)
        else:
            local, remote, state, owner = row.unpack_from(raw, at)
        if owner == pid:
            found.append((int.from_bytes(local, "big"), int.from_bytes(remote, "big"), state))
    return found


def windows_tcp(pid: int) -> list[tuple[int, int, int]]:
    """Each IPv4 and IPv6 TCP connection process ``pid`` owns, listening ones
    too, as (local port, remote port, state: a MIB_TCP_STATE, ``TCP_LISTEN`` for
    a listening one), from Windows' own TCP table (iphlpapi's
    GetExtendedTcpTable). Windows only; OSError when a table can't be read."""
    import ctypes
    from ctypes import wintypes

    ip = ctypes.WinDLL("iphlpapi", use_last_error=True)  # type: ignore[attr-defined]
    ip.GetExtendedTcpTable.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.DWORD), wintypes.BOOL,
                                       wintypes.ULONG, ctypes.c_int, wintypes.ULONG]
    ip.GetExtendedTcpTable.restype = wintypes.DWORD
    found = []
    for version, family in ((4, 2), (6, 23)):       # AF_INET, AF_INET6
        size = wintypes.DWORD(0)
        for _ in range(4):      # the table can grow between asking its size and filling it
            buf = ctypes.create_string_buffer(size.value + 4096)
            size.value = len(buf)
            code = ip.GetExtendedTcpTable(buf, ctypes.byref(size), False, family, _TCP_OWNER_PID_ALL, 0)
            if code == 0:
                found += _tcp_rows(buf.raw, version, pid)
                break
            if code != _INSUFFICIENT_BUFFER:
                raise ctypes.WinError(code)  # type: ignore[attr-defined]
        else:
            raise OSError(errno.EIO, "the TCP table kept growing")
    return found


def _windows_times(k, handle) -> int | None:
    """When the process of ``handle`` began, in Windows' ticks; None when that can't be read."""
    import ctypes
    from ctypes import wintypes

    times = [wintypes.FILETIME() for _ in range(4)]     # creation, exit, kernel, user
    if not k.GetProcessTimes(handle, *map(ctypes.byref, times)):
        return None
    return times[0].dwHighDateTime << 32 | times[0].dwLowDateTime


def _windows_line(handle, pid: int) -> str:
    """The command line of the process of ``handle`` (NtQueryInformationProcess,
    which needs only the right to query a little: _QUERY). OSError when it can't be read."""
    import ctypes
    from ctypes import wintypes

    class Text(ctypes.Structure):       # UNICODE_STRING, at the start of what the query writes
        _fields_ = [("length", wintypes.USHORT), ("maximum", wintypes.USHORT), ("buffer", ctypes.c_void_p)]

    nt = _ntdll()
    size = wintypes.ULONG(0)
    nt.NtQueryInformationProcess(handle, _COMMAND_LINE, None, 0, ctypes.byref(size))     # asks how much
    buf = ctypes.create_string_buffer(max(size.value, ctypes.sizeof(Text)))
    status = nt.NtQueryInformationProcess(handle, _COMMAND_LINE, buf, len(buf), ctypes.byref(size))
    if status != 0:
        raise OSError(errno.EIO, f"process {pid}: its command line can't be read (0x{status & 0xFFFFFFFF:08x})")
    text = Text.from_buffer(buf)
    return ctypes.wstring_at(text.buffer, text.length // 2) if text.buffer and text.length else ""


def windows_processes() -> tuple[int, dict[int, tuple[int, int | None, str]]]:
    """Every process now, from one Toolhelp32 snapshot (no PowerShell, no WMI,
    no process started): pid -> (the pid of its parent as the snapshot gives
    it, which Windows never updates; when it began, in Windows' ticks, None
    when that can't be read; its command line, "" when that can't be read: a
    protected or system process, or one gone since the snapshot). Each is
    read through a handle of its own after the snapshot, so a process may
    have begun since with the pid of one in it: the first value returned is
    the moment just before the snapshot began (ticks, as a birth). One born
    by then ran all through the snapshot, so its pid was its own there; one
    born later may have the pid, and the parent, of a process the snapshot
    saw. OSError when there is no snapshot, or only part of one."""
    import ctypes
    from ctypes import wintypes

    k = _kernel32()
    over = wintypes.FILETIME()
    k.GetSystemTimeAsFileTime(ctypes.byref(over))       # before the snapshot: see above
    parents = _windows_parents(k)
    out: dict[int, tuple[int, int | None, str]] = {}
    for pid, parent in parents.items():
        if not pid:     # the System Idle Process: no process at all
            continue
        began, line = None, ""
        handle = k.OpenProcess(_QUERY, False, pid)
        if handle:
            try:
                began = _windows_times(k, handle)
                try:
                    line = _windows_line(handle, pid)
                except OSError:
                    line = ""
            finally:
                k.CloseHandle(handle)
        out[pid] = (parent, began, line)
    return over.dwHighDateTime << 32 | over.dwLowDateTime, out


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


def _windows_parents(k, without: frozenset[str] = frozenset()) -> dict[int, int]:
    """Every process now, and the pid of the one that started it. ``without``:
    the programs (``psmux.exe``) left out."""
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
            if entry.exe.lower() not in without:
                found[entry.pid] = entry.parent
            more = k.Process32NextW(snapshot, ctypes.byref(entry))
        code = ctypes.get_last_error()  # type: ignore[attr-defined]
        if code != _NO_MORE_FILES:      # the walk stopped short: never a partial list
            raise OSError(errno.EIO, f"the process list stopped part way: Windows error {code}")
        return found
    finally:
        k.CloseHandle(snapshot)


class _Held:
    """Processes by handles that stay open till the end, so that no pid looked
    at is anyone else's meanwhile."""

    def __init__(self, k) -> None:
        self.k = k
        self.handles: dict[int, int | None] = {}

    def __enter__(self) -> _Held:
        return self

    def __exit__(self, *exc) -> None:
        for handle in self.handles.values():
            if handle:
                self.k.CloseHandle(handle)

    def born(self, pid: int) -> int | None:
        """When ``pid`` began, None when it can't be told."""
        import ctypes
        from ctypes import wintypes

        if pid not in self.handles:
            self.handles[pid] = self.k.OpenProcess(_QUERY | _TERMINATE | _SYNCHRONIZE, False, pid)
        times = [wintypes.FILETIME() for _ in range(4)]     # creation, exit, kernel, user
        if not self.handles[pid] or not self.k.GetProcessTimes(self.handles[pid], *map(ctypes.byref, times)):
            return None
        return times[0].dwHighDateTime << 32 | times[0].dwLowDateTime

    def end(self, tree: dict[int, int], join: Callable[[], list[int]]) -> tuple[int, OSError | None]:
        """End ``tree`` (pid: when it began, parents first) and what ``join``
        adds to it, then look again until nothing new has joined (one may start
        a child as it is ended). Returns how many it ended, and a refusal."""
        # The whole tree is read before any of it ends: a child that goes with its parent (a
        # launcher's job object, as a venv's python.exe has) leaves the list, and what it
        # started could no longer be found.
        new = [*tree]
        new += join()
        ended, refused = 0, None
        while new:
            for p in new:
                try:
                    _windows_end(self.k, self.handles[p], p)
                    ended += 1
                except OSError as e:
                    if not isinstance(e, ProcessLookupError):
                        refused = e
            for p in new:
                self.k.WaitForSingleObject(self.handles[p], _END_MS)     # until then it may still start one
            new = join()
        return ended, refused


def _windows_kill_tree(pid: int) -> None:
    """End ``pid`` and its descendants. Like ``killpg``, it raises only when
    it ended nothing."""
    k = _kernel32()
    with _Held(k) as held:
        began = held.born(pid)
        if began is None:
            raise _windows_error(pid)
        tree = {pid: began}
        ended, refused = held.end(tree, lambda: _join_tree(tree, _windows_parents(k), held.born))
        if not ended:
            raise refused or ProcessLookupError(errno.ESRCH, f"process {pid} has exited")


CREATE_SUSPENDED = 0x4        # CreateProcess: start with the main thread held, for windows_job
_SET_QUOTA, _RESUME = 0x0100, 0x0002          # OpenProcess (to join a job) and OpenThread rights
_SNAP_THREADS = 0x4
_EXTENDED_LIMITS, _KILL_ON_JOB_CLOSE = 9, 0x2000


def windows_job(pid: int) -> Callable[[], None]:
    """Windows' stand-in for a process group: put ``pid``, started with
    CREATE_SUSPENDED so that it has started nothing yet, in a job object of its
    own, then let it run. Returns the call (make it once) that ends it and all
    it started, which ``kill_tree`` can't promise there: one whose parent has
    gone stays in the job. The system ends them too if this process dies first."""
    import ctypes
    from ctypes import wintypes

    class Basic(ctypes.Structure):      # JOBOBJECT_BASIC_LIMIT_INFORMATION
        _fields_ = [("process_time", ctypes.c_int64), ("job_time", ctypes.c_int64), ("flags", wintypes.DWORD),
                    ("min_set", ctypes.c_size_t), ("max_set", ctypes.c_size_t), ("processes", wintypes.DWORD),
                    ("affinity", ctypes.c_size_t), ("priority", wintypes.DWORD), ("scheduling", wintypes.DWORD)]

    class Extended(ctypes.Structure):   # JOBOBJECT_EXTENDED_LIMIT_INFORMATION
        _fields_ = [("basic", Basic), ("io", ctypes.c_uint64 * 6), ("memory", ctypes.c_size_t * 4)]

    k = _kernel32()
    job = k.CreateJobObjectW(None, None)
    if not job:
        raise _windows_error(pid)
    try:
        limits = Extended(basic=Basic(flags=_KILL_ON_JOB_CLOSE))
        if not k.SetInformationJobObject(job, _EXTENDED_LIMITS, ctypes.byref(limits), ctypes.sizeof(limits)):
            raise _windows_error(pid)
        process = k.OpenProcess(_SET_QUOTA | _TERMINATE, False, pid)
        if not process:
            raise _windows_error(pid)
        try:
            if not k.AssignProcessToJobObject(job, process):
                raise _windows_error(pid)
        finally:
            k.CloseHandle(process)
        _windows_resume(k, pid)
    except BaseException:
        k.CloseHandle(job)
        raise
    return lambda: k.CloseHandle(job)


def _windows_resume(k, pid: int) -> None:
    """Let the threads of ``pid``, started suspended, run."""
    import ctypes
    from ctypes import wintypes

    class Entry(ctypes.Structure):      # THREADENTRY32
        _fields_ = [("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD), ("tid", wintypes.DWORD),
                    ("pid", wintypes.DWORD), ("priority", wintypes.LONG), ("delta", wintypes.LONG),
                    ("flags", wintypes.DWORD)]

    snapshot = k.CreateToolhelp32Snapshot(_SNAP_THREADS, 0)
    if snapshot == ctypes.c_void_p(-1).value:     # INVALID_HANDLE_VALUE
        raise _windows_error(pid)
    resumed = False
    try:
        entry = Entry(dwSize=ctypes.sizeof(Entry))
        more = k.Thread32First(snapshot, ctypes.byref(entry))
        while more:
            if entry.pid == pid and (thread := k.OpenThread(_RESUME, False, entry.tid)):
                try:
                    resumed = k.ResumeThread(thread) != 0xFFFFFFFF or resumed
                finally:
                    k.CloseHandle(thread)
            more = k.Thread32Next(snapshot, ctypes.byref(entry))
    finally:
        k.CloseHandle(snapshot)
    if not resumed:
        raise OSError(errno.EIO, f"process {pid} could not be resumed")


def windows_end(owned: dict[int, int], listed: Collection[int] | None = None,
                without: frozenset[str] = frozenset(), still: Callable[[], bool] | None = None) -> int:
    """End the processes ``owned`` (pid: when it began, in microseconds, as
    Windows' process list has it) that are still those: each is identified by
    the handle it is then ended by, so a pid that came round again is left
    alone, as is one that can't be asked. Returns how many it ended.

    ``listed``: every pid in the list ``owned`` was chosen from. What the owned
    ones have started since that list goes too, except the programs
    ``without``; whatever was in the list and wasn't chosen stays, with all it
    started. Without ``listed``, only ``owned`` go.

    ``still``: asked once every owned process is suspended, so that none can
    change what it answers (a psmux spare can't be claimed meanwhile): unless
    it answers True, or if any can't be suspended, nothing is ended and each
    runs on as it was."""
    k = _kernel32()
    with _Held(k) as held:
        born = {pid: held.born(pid) for pid in owned}
        tree = {pid: began for pid, began in sorted(born.items(), key=lambda one: one[1] or 0)
                if began is not None and began // 10 == owned[pid]}

        def since(pid: int) -> int | None:
            return None if listed is None or pid in listed else held.born(pid)

        def join() -> list[int]:
            return _join_tree(tree, _windows_parents(k, without), since) if listed is not None else []

        if not tree:
            return 0
        if still is None:
            return held.end(tree, join)[0]
        # While ``held`` keeps its handles open no pid in ``tree`` is handed on: opened again
        # by its pid to be suspended, it is still the process found.
        suspended = _windows_suspend(k, list(tree))
        try:
            if suspended is None or not still():
                return 0
            return held.end(tree, join)[0]
        finally:
            _windows_unsuspend(k, suspended or [])


_SUSPEND_RESUME = 0x0800      # OpenProcess right: NtSuspendProcess, NtResumeProcess


def _windows_suspend(k, pids: list[int]) -> list[int] | None:
    """Suspend each of ``pids`` (whose handles the caller holds open); the handles
    that suspended them, or None, having resumed them all, if any couldn't be."""
    import ctypes
    from ctypes import wintypes

    nt = _ntdll()
    nt.NtSuspendProcess.argtypes = [wintypes.HANDLE]
    nt.NtSuspendProcess.restype = ctypes.c_long
    done = []
    for pid in pids:
        handle = k.OpenProcess(_SUSPEND_RESUME, False, pid)
        if not handle:
            break
        if nt.NtSuspendProcess(handle) != 0:
            k.CloseHandle(handle)
            break
        done.append(handle)
    else:
        return done
    _windows_unsuspend(k, done)
    return None


def _windows_unsuspend(k, handles: list[int]) -> None:
    """Resume what _windows_suspend suspended (an ended process too: that changes
    nothing) and close its handles."""
    import ctypes
    from ctypes import wintypes

    nt = _ntdll()
    nt.NtResumeProcess.argtypes = [wintypes.HANDLE]
    nt.NtResumeProcess.restype = ctypes.c_long
    for handle in handles:
        try:
            nt.NtResumeProcess(handle)
        finally:
            k.CloseHandle(handle)
