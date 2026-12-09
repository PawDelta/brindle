"""What Windows itself says of a loopback TCP connection and of a process.

Windows has no Unix socket and no /proc. The daemon names who is on the
other end of a loopback TCP connection from the kernel's own TCP table
(``GetExtendedTcpTable``, iphlpapi), which gives each connection's owning
pid and the time its socket was bound. It reads a process through a handle
(``OpenProcess``): while any handle to a process is open, Windows gives its
pid to no other process, so whatever is read through one handle is all of one
process. Only what ``PROCESS_QUERY_LIMITED_INFORMATION`` gives is read (its
token's user, its executable, its parent, its command line, when it began),
which Windows grants a process's own user across integrity levels; never
its memory, so never its environment.

The calls are behind ``Win32``, one method each, and ``API`` is set only on
Windows (``pidctl.WINDOWS``), so a test stands in for Windows by setting it;
:mod:`brindle.daemon.peer` and :mod:`brindle.daemon.process_probe` decide
what each answer means.
"""

from __future__ import annotations

import errno
import ipaddress
import struct
from dataclasses import dataclass
from functools import cache

from brindle import pidctl

ESTABLISHED = 5                  # MIB_TCP_STATE_ESTAB
_OWNER_MODULE_CONNECTIONS = 7    # TCP_TABLE_OWNER_MODULE_CONNECTIONS: rows carry the socket's bind time
_INSUFFICIENT_BUFFER = 122
_INVALID_PARAMETER = 87          # OpenProcess: no such process (any more)
_SYNCHRONIZE, _QUERY_LIMITED = 0x00100000, 0x1000
_STILL_RUNNING = 0x102           # what WaitForSingleObject(handle, 0) says of a process that runs
_TOKEN_QUERY, _TOKEN_USER = 0x8, 1
_LENGTH_MISMATCH = 0xC0000004    # STATUS_INFO_LENGTH_MISMATCH
# MIB_TCPROW_OWNER_MODULE / MIB_TCP6ROW_OWNER_MODULE: state, the two ends
# (address; port in network order in a DWORD's low bytes), owning pid, the
# socket's bind time (a FILETIME), and module info not read here.
_ROW4 = struct.Struct("<I4s2s2x4s2s2xIq128x")
_ROW6 = struct.Struct("<16s4x2s2x16s4x2s2xIIq128x")
_ROWS_AT = 8                     # dwNumEntries, then rows aligned for their 64-bit time


class Gone(Exception):
    """The process exited, or there was never one with that pid."""


@dataclass(frozen=True)
class TcpRow:
    local: tuple[str, int]
    remote: tuple[str, int]
    state: int
    pid: int
    created: int        # when its socket was bound, a FILETIME (100 ns since 1601); 0 when Windows doesn't say


def parse_tcp_table(raw: bytes, version: int) -> list[TcpRow]:
    """The rows of a TCP_TABLE_OWNER_MODULE_CONNECTIONS table as
    GetExtendedTcpTable fills it, for IP ``version`` 4 or 6."""
    count = struct.unpack_from("<I", raw)[0]
    size = (_ROW4 if version == 4 else _ROW6).size
    if _ROWS_AT + count * size > len(raw):
        raise OSError(errno.EIO, "the TCP table is shorter than it says")
    rows = []
    for at in range(_ROWS_AT, _ROWS_AT + count * size, size):
        if version == 4:
            state, local, local_port, remote, remote_port, pid, created = _ROW4.unpack_from(raw, at)
        else:
            local, local_port, remote, remote_port, state, pid, created = _ROW6.unpack_from(raw, at)
        rows.append(TcpRow((str(ipaddress.ip_address(local)), int.from_bytes(local_port, "big")),
                           (str(ipaddress.ip_address(remote)), int.from_bytes(remote_port, "big")),
                           state, pid, created))
    return rows


@cache
def _libraries():
    """kernel32, advapi32, shell32 and ntdll, the calls made here declared."""
    import ctypes
    from ctypes import wintypes

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)  # type: ignore[attr-defined]
    adv = ctypes.WinDLL("advapi32", use_last_error=True)  # type: ignore[attr-defined]
    shell = ctypes.WinDLL("shell32", use_last_error=True)  # type: ignore[attr-defined]
    nt = ctypes.WinDLL("ntdll")  # type: ignore[attr-defined]
    handle, dword, void = wintypes.HANDLE, wintypes.DWORD, ctypes.c_void_p
    k32.OpenProcess.argtypes = [dword, wintypes.BOOL, dword]
    k32.OpenProcess.restype = handle
    k32.CloseHandle.argtypes = [handle]
    k32.WaitForSingleObject.argtypes = [handle, dword]
    k32.WaitForSingleObject.restype = dword
    k32.GetProcessTimes.argtypes = [handle, *[ctypes.POINTER(wintypes.FILETIME)] * 4]
    k32.QueryFullProcessImageNameW.argtypes = [handle, dword, wintypes.LPWSTR, ctypes.POINTER(dword)]
    k32.LocalFree.argtypes = [void]
    adv.OpenProcessToken.argtypes = [handle, dword, ctypes.POINTER(handle)]
    adv.GetTokenInformation.argtypes = [handle, ctypes.c_int, void, dword, ctypes.POINTER(dword)]
    shell.CommandLineToArgvW.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(ctypes.c_int)]
    shell.CommandLineToArgvW.restype = ctypes.POINTER(wintypes.LPWSTR)
    nt.NtQueryInformationProcess.argtypes = [handle, ctypes.c_int, void, wintypes.ULONG,
                                             ctypes.POINTER(wintypes.ULONG)]
    nt.NtQueryInformationProcess.restype = ctypes.c_long
    return k32, adv, shell, nt


def split_command_line(command: str) -> list[str]:
    """Split a Windows command line without losing quoted argument boundaries."""
    import ctypes

    if not command:
        return []
    k32, _, shell, _ = _libraries()
    count = ctypes.c_int()
    argv = shell.CommandLineToArgvW(command, ctypes.byref(count))
    if not argv:
        raise ctypes.WinError(ctypes.get_last_error())  # type: ignore[attr-defined]
    try:
        return [argv[i] for i in range(count.value)]
    finally:
        k32.LocalFree(ctypes.cast(argv, ctypes.c_void_p))


def _query(handle, info_class: int, exact: int | None = None) -> bytes:
    """``NtQueryInformationProcess(handle, info_class)``: ``exact`` bytes for
    a structure of fixed size (Windows tells some apart by their length
    alone), else as large as it needs."""
    import ctypes
    from ctypes import wintypes

    nt = _libraries()[3]
    size, status = wintypes.ULONG(exact or 64), 0
    for _ in range(1 if exact else 4):
        buf = ctypes.create_string_buffer(exact or max(size.value, 64))
        status = nt.NtQueryInformationProcess(handle, info_class, buf, len(buf), ctypes.byref(size))
        if status == 0:
            return buf.raw
        if status & 0xFFFFFFFF != _LENGTH_MISMATCH:
            break
    raise OSError(errno.EIO, f"NtQueryInformationProcess({info_class}) failed (0x{status & 0xFFFFFFFF:08x})")


class Process:
    """One process, by an open handle: while it is open no other process can
    have its pid. Close it (or use it in ``with``)."""

    def __init__(self, pid: int, handle) -> None:
        self.pid, self._handle = pid, handle

    def __enter__(self) -> Process:
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def close(self) -> None:
        if self._handle:
            _libraries()[0].CloseHandle(self._handle)
            self._handle = None

    def running(self) -> bool:
        return _libraries()[0].WaitForSingleObject(self._handle, 0) == _STILL_RUNNING

    def created(self) -> int:
        """When it began, a FILETIME (100 ns since 1601)."""
        import ctypes
        from ctypes import wintypes

        times = [wintypes.FILETIME() for _ in range(4)]
        if not _libraries()[0].GetProcessTimes(self._handle, *map(ctypes.byref, times)):
            raise ctypes.WinError(ctypes.get_last_error())  # type: ignore[attr-defined]
        return (times[0].dwHighDateTime << 32) | times[0].dwLowDateTime

    def user(self) -> str | None:
        """Its token's user, as SID text, or None when that can't be read."""
        import ctypes
        from ctypes import wintypes

        from brindle import wincwd

        k32, adv = _libraries()[:2]
        token = wintypes.HANDLE()
        if not adv.OpenProcessToken(self._handle, _TOKEN_QUERY, ctypes.byref(token)):
            return None
        try:
            size = wintypes.DWORD()
            adv.GetTokenInformation(token, _TOKEN_USER, None, 0, ctypes.byref(size))
            buf = ctypes.create_string_buffer(max(size.value, 1))
            if not adv.GetTokenInformation(token, _TOKEN_USER, buf, size, ctypes.byref(size)):
                return None
            return wincwd._sid_text(ctypes.c_void_p.from_buffer(buf).value)     # TOKEN_USER begins with its SID
        finally:
            k32.CloseHandle(token)

    def image(self) -> str | None:
        """The file it runs, as the kernel has it (a Win32 path)."""
        import ctypes
        from ctypes import wintypes

        buf, size = ctypes.create_unicode_buffer(32768), wintypes.DWORD(32768)
        if not _libraries()[0].QueryFullProcessImageNameW(self._handle, 0, buf, ctypes.byref(size)):
            return None
        return buf.value or None

    def parent(self) -> int:
        """The pid Windows recorded as its parent when it began. That process
        may have exited since and its pid gone to another: compare when each
        began (:mod:`brindle.daemon.process_probe` does)."""
        import ctypes

        if ctypes.sizeof(ctypes.c_void_p) != 8:
            raise OSError(errno.ENOSYS, "a 32-bit Python can't read other processes")
        # PROCESS_BASIC_INFORMATION, 48 bytes on x64: asked with any other length, Windows answers
        # with another structure (64 bytes is the extended one) or refuses. Its parent pid is the last field.
        return struct.unpack_from("<40xQ", _query(self._handle, 0, 48))[0]

    def command_line(self) -> str:
        """Its command line, as one string."""
        import ctypes

        raw = _query(self._handle, 60)      # ProcessCommandLineInformation: a UNICODE_STRING, then its text
        length = struct.unpack_from("<H", raw)[0]
        start = 2 * ctypes.sizeof(ctypes.c_void_p)
        return raw[start:start + length].decode("utf-16-le", "surrogatepass")

    def arguments(self) -> list[str]:
        """Its command line split as Windows splits one (CommandLineToArgvW)."""
        return split_command_line(self.command_line())


class Win32:
    """The Windows calls the daemon makes to name a TCP peer and read a process."""

    def tcp_rows(self, version: int) -> list[TcpRow]:
        """Every TCP connection of IP ``version`` (4 or 6), with its owner and bind time."""
        import ctypes
        from ctypes import wintypes

        ip = ctypes.WinDLL("iphlpapi", use_last_error=True)  # type: ignore[attr-defined]
        ip.GetExtendedTcpTable.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.DWORD), wintypes.BOOL,
                                           wintypes.ULONG, ctypes.c_int, wintypes.ULONG]
        ip.GetExtendedTcpTable.restype = wintypes.DWORD
        family = 2 if version == 4 else 23      # AF_INET, AF_INET6
        size = wintypes.DWORD(0)
        for _ in range(4):      # the table can grow between asking its size and filling it
            buf = ctypes.create_string_buffer(size.value + 4096)
            size.value = len(buf)
            code = ip.GetExtendedTcpTable(buf, ctypes.byref(size), False, family, _OWNER_MODULE_CONNECTIONS, 0)
            if code == 0:
                return parse_tcp_table(buf.raw, version)
            if code != _INSUFFICIENT_BUFFER:
                raise ctypes.WinError(code)  # type: ignore[attr-defined]
        raise OSError(errno.EIO, "the TCP table kept growing")

    def open(self, pid: int) -> Process:
        """Process ``pid``, held open. Raises Gone when there is none,
        OSError (PermissionError) when this user may not open it."""
        import ctypes

        if pid <= 0:
            raise Gone(pid)
        handle = _libraries()[0].OpenProcess(_SYNCHRONIZE | _QUERY_LIMITED, False, pid)
        if not handle:
            code = ctypes.get_last_error()  # type: ignore[attr-defined]
            if code == _INVALID_PARAMETER:
                raise Gone(pid)
            raise ctypes.WinError(code)  # type: ignore[attr-defined]
        return Process(pid, handle)

    def me(self) -> str:
        """This process's user, as SID text."""
        return _me()

    def children(self, pid: int) -> list[int]:
        """The pids Windows records ``pid`` as the parent of (some may be
        older than it: a parent's pid can be reused)."""
        return [child for child, parent in pidctl._windows_parents(pidctl._kernel32()).items()
                if parent == pid and child != pid]


@cache
def _me() -> str:
    from brindle import wincwd

    return wincwd.Win32().me()


# The calls, on Windows; None elsewhere, where /proc, libproc and lsof answer instead.
API: Win32 | None = Win32() if pidctl.WINDOWS else None
