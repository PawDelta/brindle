"""Which folder a process is in, and whether a folder is held, on Windows.

Windows has no /proc and no lsof: nothing lists the folder a process is in.
Each process keeps it in its own memory, in its process parameters
(``RTL_USER_PROCESS_PARAMETERS.CurrentDirectory``, reached from its PEB), so
this reads it there, with ctypes: ``NtQueryInformationProcess`` gives the PEB's
address and ``ReadProcessMemory`` the folder. It is how Process Explorer and
psutil read it too, and it needs no other package. A 32-bit process (WOW64)
keeps its own 32-bit copy, read from its 32-bit PEB. Only a process this user
may read the memory of can be read: one of this user's own at the same or a
lower integrity level.

Whose a process is comes from ``WTSEnumerateProcessesExW``, which lists every
process with the user of its token, but names no user for one the caller
can't open (csrss.exe to anyone but an administrator). Such a process is not
this user's (``Closed``); nor is a protected one (``Protected``), whatever
user it runs as.

``held`` is the last check before a removal: a folder that is some process's
current folder (or that anything has open without letting it be deleted) can't
be opened exclusively, while one nothing holds can.

The calls are behind ``Win32``, one method each, and ``API`` is set only on
Windows, so a test stands in for Windows by setting it; ``procs.cwds``
decides what each answer means.
"""

from __future__ import annotations

import os
import sys


class Gone(Exception):
    """The process exited while it was looked at: it holds no folder."""


class Protected(Exception):
    """A protected process (PPL): only a binary Windows or an antivirus
    vendor signed runs as one, and no one may read its memory. Windows'
    own helpers (DefenderSessionHelper.exe runs as each signed-in user),
    never anyone's work in a project folder."""


class Closed(Exception):
    """A process this user may not even open to ask about it
    (``PROCESS_QUERY_LIMITED_INFORMATION`` refused). A process gets its
    access list from its user's token, which lets that user open it, and
    Windows grants that right across integrity levels: so this is not a
    process of this user's (csrss.exe, dwm.exe, a service's WmiPrvSE.exe,
    all of whose users Windows won't name to someone who can't open them)."""


class Win32:
    """The Windows calls ``procs.cwds`` and ``disk.live_in`` make."""

    def processes(self) -> list[tuple[int, str, str | None]]:
        """Every process: (pid, image name, its user's SID as text or None
        when Windows doesn't say). Raises OSError when they can't be listed."""
        import ctypes
        from ctypes import wintypes

        class Info(ctypes.Structure):     # WTS_PROCESS_INFO_EXW
            _fields_ = [("SessionId", wintypes.DWORD), ("ProcessId", wintypes.DWORD),
                        ("pProcessName", wintypes.LPWSTR), ("pUserSid", ctypes.c_void_p),
                        ("NumberOfThreads", wintypes.DWORD), ("HandleCount", wintypes.DWORD),
                        ("PagefileUsage", wintypes.DWORD), ("PeakPagefileUsage", wintypes.DWORD),
                        ("WorkingSetSize", wintypes.DWORD), ("PeakWorkingSetSize", wintypes.DWORD),
                        ("UserTime", ctypes.c_longlong), ("KernelTime", ctypes.c_longlong)]

        wts = ctypes.WinDLL("wtsapi32", use_last_error=True)  # type: ignore[attr-defined]
        wts.WTSEnumerateProcessesExW.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD), wintypes.DWORD,
                                                 ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(wintypes.DWORD)]
        wts.WTSEnumerateProcessesExW.restype = wintypes.BOOL
        wts.WTSFreeMemoryExW.argtypes = [ctypes.c_int, ctypes.c_void_p, wintypes.ULONG]
        level, found, count = wintypes.DWORD(1), ctypes.c_void_p(), wintypes.DWORD()
        any_session = 0xFFFFFFFE      # WTS_ANY_SESSION
        if not wts.WTSEnumerateProcessesExW(None, ctypes.byref(level), any_session, ctypes.byref(found),
                                            ctypes.byref(count)):
            raise ctypes.WinError(ctypes.get_last_error())  # type: ignore[attr-defined]
        try:
            rows = ctypes.cast(found, ctypes.POINTER(Info * count.value)).contents
            return [(r.ProcessId, r.pProcessName or "?", _sid_text(r.pUserSid)) for r in rows]
        finally:
            wts.WTSFreeMemoryExW(1, found, count.value)   # WTSTypeProcessInfoLevel1

    def me(self) -> str:
        """This process's user, as SID text."""
        import ctypes
        from ctypes import wintypes

        k32, adv = _kernel32(), ctypes.WinDLL("advapi32", use_last_error=True)  # type: ignore[attr-defined]
        adv.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]
        adv.GetTokenInformation.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD,
                                            ctypes.POINTER(wintypes.DWORD)]
        token = wintypes.HANDLE()
        if not adv.OpenProcessToken(k32.GetCurrentProcess(), 0x0008, ctypes.byref(token)):   # TOKEN_QUERY
            raise ctypes.WinError(ctypes.get_last_error())  # type: ignore[attr-defined]
        try:
            buf, size = ctypes.create_string_buffer(256), wintypes.DWORD()
            if not adv.GetTokenInformation(token, 1, buf, 256, ctypes.byref(size)):   # TokenUser
                raise ctypes.WinError(ctypes.get_last_error())  # type: ignore[attr-defined]
            sid = _sid_text(ctypes.cast(buf, ctypes.POINTER(ctypes.c_void_p))[0])
        finally:
            k32.CloseHandle(token)
        if sid is None:
            raise OSError("this process's user can't be told")
        return sid

    def folder(self, pid: int) -> str:
        """The current folder of process ``pid``. Raises Gone when it has
        exited, Protected when it is a protected process whose memory is
        closed to everyone, Closed when this user may not open it at all,
        OSError when its folder can't be read."""
        import ctypes

        if ctypes.sizeof(ctypes.c_void_p) != 8:
            raise OSError("a 32-bit Python can't read other processes' folders")
        k32 = _kernel32()
        handle = k32.OpenProcess(0x1000 | 0x0010, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION | PROCESS_VM_READ
        if not handle:
            err = ctypes.get_last_error()  # type: ignore[attr-defined]
            if err == 87:   # ERROR_INVALID_PARAMETER: no such process (any more)
                raise Gone(pid)
            limited = k32.OpenProcess(0x1000, False, pid)
            if not limited:
                again = ctypes.get_last_error()  # type: ignore[attr-defined]
                if again == 87:
                    raise Gone(pid)
                if again == 5:     # ERROR_ACCESS_DENIED, even to a query-limited open
                    raise Closed(pid) from ctypes.WinError(err)  # type: ignore[attr-defined]
                raise ctypes.WinError(err)  # type: ignore[attr-defined]
            try:
                _unless_protected(limited, pid, ctypes.WinError(err))  # type: ignore[attr-defined]
            finally:
                k32.CloseHandle(limited)
            raise ctypes.WinError(err)  # type: ignore[attr-defined]
        try:
            return _read_folder(k32, handle, pid)
        except Gone:
            raise
        except OSError as e:
            _unless_protected(handle, pid, e)
            raise
        finally:
            k32.CloseHandle(handle)

    def held(self, path: str) -> bool:
        """Whether something holds the folder at ``path``: it can't be opened
        exclusively (a sharing violation). False when it is gone. Raises
        OSError when it can't be told."""
        import ctypes

        k32 = _kernel32()
        handle = k32.CreateFileW(path, 0x00010000, 0, None, 3, 0x02000000, None)   # DELETE, no sharing,
        if handle == ctypes.c_void_p(-1).value:                                    # OPEN_EXISTING, a folder
            err = ctypes.get_last_error()  # type: ignore[attr-defined]
            if err == 32:          # ERROR_SHARING_VIOLATION
                return True
            if err in (2, 3):      # not found
                return False
            raise ctypes.WinError(err)  # type: ignore[attr-defined]
        k32.CloseHandle(handle)
        return False


def _unless_protected(handle, pid: int, error: OSError) -> None:
    """Raises Protected (from ``error``) when the process behind ``handle``
    is a protected one, by what Windows says of it
    (ProcessProtectionInformation); otherwise returns, ``error`` standing."""
    try:
        level = _query(handle, 61, 1)[0]
    except OSError:
        return     # can't be told: the error stands
    if level & 0x7:   # PS_PROTECTION.Type: protected or protected light
        raise Protected(pid) from error


def _read_folder(k32, handle, pid: int) -> str:
    """The current folder in the memory of the process behind ``handle``."""
    import ctypes
    import struct

    code = ctypes.c_ulong()
    if k32.GetExitCodeProcess(handle, ctypes.byref(code)) and code.value != 259:   # STILL_ACTIVE
        raise Gone(pid)

    def read(address: int, size: int) -> bytes:
        buf, got = ctypes.create_string_buffer(size), ctypes.c_size_t()
        if not k32.ReadProcessMemory(handle, ctypes.c_void_p(address), buf, size, ctypes.byref(got)) \
                or got.value != size:
            raise ctypes.WinError(ctypes.get_last_error())  # type: ignore[attr-defined]
        return buf.raw

    peb32 = struct.unpack("<Q", _query(handle, 26, 8))[0]   # ProcessWow64Information: its 32-bit PEB, or 0
    if peb32:
        params = struct.unpack("<I", read(peb32 + 0x10, 4))[0]
        length, address = struct.unpack("<H2xI", read(params + 0x24, 8))
    else:
        peb = struct.unpack("<8xQ32x", _query(handle, 0, 48))[0]   # PROCESS_BASIC_INFORMATION
        params = struct.unpack("<Q", read(peb + 0x20, 8))[0]
        length, address = struct.unpack("<H6xQ", read(params + 0x38, 16))
    if not length or not address:
        raise OSError(f"process {pid} has no current folder in its parameters")
    return read(address, length).decode("utf-16-le", "surrogatepass")   # Windows names may hold unpaired surrogates


def _kernel32():
    import ctypes
    from ctypes import wintypes

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)  # type: ignore[attr-defined]
    k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k32.OpenProcess.restype = wintypes.HANDLE
    k32.GetCurrentProcess.restype = wintypes.HANDLE
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    k32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(ctypes.c_ulong)]
    k32.ReadProcessMemory.argtypes = [wintypes.HANDLE, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t,
                                      ctypes.POINTER(ctypes.c_size_t)]
    k32.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD,
                                wintypes.DWORD, wintypes.HANDLE]
    k32.CreateFileW.restype = ctypes.c_void_p
    return k32


def _query(handle, info_class: int, size: int) -> bytes:
    """``NtQueryInformationProcess(handle, info_class)``, ``size`` bytes."""
    import ctypes
    from ctypes import wintypes

    nt = ctypes.WinDLL("ntdll")  # type: ignore[attr-defined]
    nt.NtQueryInformationProcess.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.ULONG,
                                             ctypes.POINTER(wintypes.ULONG)]
    nt.NtQueryInformationProcess.restype = ctypes.c_long
    buf, got = ctypes.create_string_buffer(size), wintypes.ULONG()
    status = nt.NtQueryInformationProcess(handle, info_class, buf, size, ctypes.byref(got))
    if status != 0:
        raise OSError(f"NtQueryInformationProcess({info_class}) failed (0x{status & 0xFFFFFFFF:08x})")
    return buf.raw


def _sid_text(sid) -> str | None:
    """A SID pointer as text (``S-1-5-21-...``), or None."""
    import ctypes

    if not sid:
        return None
    adv = ctypes.WinDLL("advapi32", use_last_error=True)  # type: ignore[attr-defined]
    adv.ConvertSidToStringSidW.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_wchar_p)]
    k32 = ctypes.WinDLL("kernel32")  # type: ignore[attr-defined]
    k32.LocalFree.argtypes = [ctypes.c_void_p]
    text = ctypes.c_wchar_p()
    if not adv.ConvertSidToStringSidW(sid, ctypes.byref(text)):
        return None
    try:
        return text.value
    finally:
        k32.LocalFree(ctypes.cast(text, ctypes.c_void_p))


# The calls, on Windows; None elsewhere, where /proc or lsof answer instead.
API: Win32 | None = Win32() if sys.platform == "win32" else None


def image_names(name: str) -> set[str]:
    """What a ``live_check_ignore`` entry may call an image: ``node.exe`` or ``node``."""
    return {name, os.path.splitext(name)[0]}
