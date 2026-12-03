"""Make a file only this user can read, on POSIX (mode 0600) and Windows (its ACL).

Windows has no file modes: ``chmod`` there only sets the read-only flag, and a
new file takes its folder's ACL, whatever that allows. So the file is made with
an ACL of its own that names this user alone and takes nothing from the folder.
It is there from the file's first moment: no one can open it in between.
"""

from __future__ import annotations

import os

from brindle import pidctl


def create(path: str | os.PathLike[str]) -> int:
    """A descriptor to write the new file ``path``, private to this user.
    FileExistsError if there is one already: it keeps whoever could read it,
    or has it open. OSError if it can't be made private."""
    if pidctl.WINDOWS:
        return _windows_create(os.fspath(path))
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    os.fchmod(fd, 0o600)     # whatever the umask
    return fd


# -- Windows ---------------------------------------------------------------------------

_TOKEN_QUERY, _TOKEN_USER = 0x8, 1                # OpenProcessToken, GetTokenInformation
_GENERIC_WRITE, _CREATE_NEW, _NORMAL = 0x40000000, 1, 0x80     # CreateFileW
_SDDL_REVISION = 1


def _windows_user_sid(kernel32, advapi32) -> str:
    """This process's user, as an SID string (S-1-5-21-...)."""
    import ctypes
    from ctypes import wintypes

    token = wintypes.HANDLE()
    if not advapi32.OpenProcessToken(kernel32.GetCurrentProcess(), _TOKEN_QUERY, ctypes.byref(token)):
        raise ctypes.WinError(ctypes.get_last_error())  # type: ignore[attr-defined]
    try:
        size = wintypes.DWORD()
        advapi32.GetTokenInformation(token, _TOKEN_USER, None, 0, ctypes.byref(size))     # says how much it needs
        user = ctypes.create_string_buffer(size.value)
        if not advapi32.GetTokenInformation(token, _TOKEN_USER, user, size, ctypes.byref(size)):
            raise ctypes.WinError(ctypes.get_last_error())  # type: ignore[attr-defined]
        sid = ctypes.c_void_p.from_buffer(user)     # TOKEN_USER begins with the SID's address
        text = wintypes.LPWSTR()
        if not advapi32.ConvertSidToStringSidW(sid, ctypes.byref(text)):
            raise ctypes.WinError(ctypes.get_last_error())  # type: ignore[attr-defined]
        try:
            return text.value or ""
        finally:
            kernel32.LocalFree(text)
    finally:
        kernel32.CloseHandle(token)


def _windows_create(path: str) -> int:
    import ctypes
    import msvcrt
    from ctypes import wintypes

    class SecurityAttributes(ctypes.Structure):
        _fields_ = [("nLength", wintypes.DWORD), ("descriptor", ctypes.c_void_p), ("inherit", wintypes.BOOL)]

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)  # type: ignore[attr-defined]
    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)  # type: ignore[attr-defined]
    kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                                     ctypes.POINTER(SecurityAttributes), wintypes.DWORD, wintypes.DWORD,
                                     wintypes.HANDLE]
    kernel32.CreateFileW.restype = wintypes.HANDLE
    advapi32.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]
    advapi32.GetTokenInformation.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD,
                                             ctypes.POINTER(wintypes.DWORD)]
    advapi32.ConvertSidToStringSidW.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.LPWSTR)]
    convert = advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW
    convert.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p), ctypes.c_void_p]

    sid = _windows_user_sid(kernel32, advapi32)
    descriptor = ctypes.c_void_p()
    # Owned by the user (an elevated process would leave it to Administrators);
    # D:P, a protected list: nothing is inherited; full access (FA) for the user alone.
    if not convert(f"O:{sid}D:P(A;;FA;;;{sid})", _SDDL_REVISION, ctypes.byref(descriptor), None):
        raise ctypes.WinError(ctypes.get_last_error())  # type: ignore[attr-defined]
    try:
        security = SecurityAttributes(ctypes.sizeof(SecurityAttributes), descriptor, False)
        # Shared with nobody while it is written. CREATE_NEW: an existing file would keep its own ACL.
        handle = kernel32.CreateFileW(path, _GENERIC_WRITE, 0, ctypes.byref(security), _CREATE_NEW, _NORMAL, None)
        if handle == ctypes.c_void_p(-1).value:     # INVALID_HANDLE_VALUE
            raise ctypes.WinError(ctypes.get_last_error())  # type: ignore[attr-defined]
    finally:
        kernel32.LocalFree(descriptor)
    return msvcrt.open_osfhandle(handle, os.O_WRONLY)  # type: ignore[attr-defined]
