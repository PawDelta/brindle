"""Make files and folders only this user can read, on POSIX (modes 0600 and 0700) and
Windows (their ACLs), and on Windows check that they still are.

Windows has no file modes: ``chmod`` there only sets the read-only flag, ``stat``
reports 0o666 or 0o777 whoever may read, and a new file takes its folder's ACL,
whatever that allows. So a file or folder is made with an ACL of its own that names
this user alone and takes nothing from the folder above. It is there from the first
moment: no one can open it in between.
"""

from __future__ import annotations

import contextlib
import os
import stat
import sys
import tempfile
import uuid
from pathlib import Path
from typing import NamedTuple, TextIO

# Whether this is Windows, read once as the module loads: its ACL calls work only there.
# Not pidctl.WINDOWS, nor sys.platform read later: tests set those to act out Windows on
# other hosts, and their files are then made private as the host makes them. A test that
# fakes the calls below to act out Windows' ACLs sets this.
WINDOWS = sys.platform == "win32"


class NotPrivate(Exception):
    """Someone else may read it, or who may can't be told. Never holds contents."""


def create(path: str | os.PathLike[str]) -> int:
    """A descriptor to write the new file ``path``, private to this user.
    FileExistsError if there is one already: it keeps whoever could read it,
    or has it open. OSError if it can't be made private."""
    if WINDOWS:
        return _windows_create(os.fspath(path))
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    os.fchmod(fd, 0o600)     # whatever the umask
    return fd


def create_temp(folder: str | os.PathLike[str], prefix: str) -> tuple[int, str]:
    """``tempfile.mkstemp`` in ``folder``, private to this user: a descriptor and its path."""
    if not WINDOWS:
        return tempfile.mkstemp(dir=folder, prefix=prefix, suffix=".tmp")
    path = os.path.join(folder, f"{prefix}{uuid.uuid4().hex}.tmp")
    return _windows_create(path), path


def make_temp_dir(folder: str | os.PathLike[str] | None = None, prefix: str = "tmp") -> str:
    """``tempfile.mkdtemp`` in ``folder`` (the temp folder by default), private to this
    user, whatever the interpreter: its absolute path. (CPython's mkdtemp gives the folder
    an ACL of the owner's on Windows only from 3.12.4; older ones leave it the parent's.)"""
    if not WINDOWS:
        return os.path.abspath(tempfile.mkdtemp(dir=folder, prefix=prefix))
    parent = tempfile.gettempdir() if folder is None else os.fspath(folder)
    path = os.path.abspath(os.path.join(parent, f"{prefix}{uuid.uuid4().hex}"))
    _windows_make_dir(path)     # FileExistsError for one there already: never someone else's
    return path


def write_text(path: str | os.PathLike[str], text: str) -> None:
    """Put ``text`` at ``path``, private to this user: written whole to a new file of
    ``create_temp``'s beside it, then put in place of any old one, which stays as it was
    until then. A link at ``path`` is replaced, never followed."""
    folder, name = os.path.split(os.path.abspath(path))
    fd, tmp = create_temp(folder, f".{name}.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def open_no_link(path: str | os.PathLike[str], flags: int, mode: int = 0o600) -> int:
    """``os.open(path, flags, mode)`` that never follows a link in place of ``path``'s last
    part: OSError (ELOOP) for one, as O_NOFOLLOW gives on POSIX. Windows has no O_NOFOLLOW:
    there the link itself is opened, so nothing it points at is read or made, and refused.
    A file it makes there takes its folder's ACL (``create`` makes one of this user's alone)."""
    if WINDOWS:
        return _windows_open_no_link(os.fspath(path), flags)
    return os.open(path, flags | os.O_NOFOLLOW, mode)


def open_shared(path: str | os.PathLike[str]) -> TextIO:
    """``path`` opened to read as text, for a file another process replaces while it may
    be open here (the daemon's ``daemon.json``). Windows refuses to replace or remove a
    file that someone opened without sharing delete, as ``open`` does; this shares read,
    write and delete, so the replace goes ahead and this keeps reading what it opened."""
    if WINDOWS:
        return os.fdopen(_windows_open_shared(os.fspath(path)), encoding="utf-8")
    return open(path, encoding="utf-8")


def read_bytes_shared(path: str | os.PathLike[str]) -> bytes:
    """``path``'s bytes, read as ``open_shared`` opens it: for a file another process
    removes or replaces while this may be reading it (a native agent's streamed-text
    sidecar, which the agent empties while the daemon follows it)."""
    if WINDOWS:
        with os.fdopen(_windows_open_shared(os.fspath(path)), "rb") as f:
            return f.read()
    return Path(path).read_bytes()


def replace(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
    """``os.replace(src, dst)``, which on Windows also replaces a ``dst`` that readers have
    open through ``open_shared``. ``os.replace`` there (MoveFileExW) refuses a target that
    anyone has open, whatever it shares; a rename with POSIX semantics replaces one whose
    openers all share delete, and they go on reading what they opened. Where the volume
    can't rename so (FAT, some shares), it is ``os.replace``."""
    if WINDOWS:
        _windows_replace(os.fspath(src), os.path.abspath(dst))
    else:
        os.replace(src, dst)


def restrict_file(path: str | os.PathLike[str]) -> None:
    """Make the file ``path`` that is there already private to this user, whoever could
    read it before: mode 0600 on POSIX, a protected ACL naming this user alone on Windows.
    OSError when that can't be done."""
    if WINDOWS:
        _windows_protect(os.fspath(path), folder=False)
    else:
        os.chmod(path, 0o600)


def make_dir(path: str | os.PathLike[str]) -> None:
    """Make the folder ``path``, private to this user, and any missing above it. One that
    is there already is left as it is: ``check_dir`` (Windows) or its mode (POSIX) tells
    whether it is private."""
    if WINDOWS:
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        try:
            _windows_make_dir(os.fspath(path))
        except FileExistsError:
            if not os.path.isdir(path):
                raise
        return
    _make_dirs_0700(Path(path))


def _make_dirs_0700(folder: Path) -> None:
    """``folder`` and any missing above it, each made 0700. The process's umask is never
    changed: it is every thread's, and two threads that each set it and put back what they
    found can leave it narrowed for good. Each folder is made with mode 0700, which a umask
    can only narrow, then given exactly that."""
    try:
        folder.mkdir(mode=0o700)
    except FileNotFoundError:
        if folder.parent == folder:
            raise
        _make_dirs_0700(folder.parent)
        _make_dirs_0700(folder)
        return
    except FileExistsError:
        if not folder.is_dir():
            raise
        return
    os.chmod(folder, 0o700)


# -- Windows ---------------------------------------------------------------------------

# Who may be in an ACL, or own it, beside the user: both can read any file there whatever it
# says. What an elevated process of an administrator's makes is owned by Administrators.
_SYSTEM, _ADMINISTRATORS = "S-1-5-18", "S-1-5-32-544"
_OWNER_RIGHTS = "S-1-3-4"     # the owner, who is checked to be one of those: Python's mkdir(mode=0o700) names it


class Entry(NamedTuple):
    sid: str             # who it allows something
    inherited: bool      # from the folder above, not given to this one itself
    mask: int = 0        # what it allows (the access rights)
    inherit_only: bool = False      # it applies only to what is made in the folder, not to the folder


class Acl(NamedTuple):
    owner: str
    user: str                       # this process's user
    protected: bool                 # nothing is inherited, now or later
    entries: tuple[Entry, ...]      # those that allow something


def _strangers(acl: Acl) -> list[Entry]:
    return [e for e in acl.entries if e.sid not in (acl.user, _SYSTEM, _ADMINISTRATORS, _OWNER_RIGHTS)]


def _read_acl(target: str | int) -> Acl:
    """``target``'s ACL, once its owner is known to be this user, Administrators or SYSTEM."""
    try:
        acl = _windows_acl(target)
    except NotPrivate:
        raise
    except Exception as e:  # noqa: BLE001 - whatever went wrong, who may read it is unknown: refuse
        raise NotPrivate(f"its access list can't be read ({type(e).__name__})") from None
    if not acl.user or acl.owner not in (acl.user, _SYSTEM, _ADMINISTRATORS):
        raise NotPrivate("it is not owned by the current user")
    return acl


def check_dir(path: str | os.PathLike[str]) -> None:
    """Windows: NotPrivate unless the folder ``path`` is this user's (or Administrators' or
    SYSTEM's) and nobody else is in its ACL but those two. One that only inherits its ACL
    (made by a brindle that didn't set one) gets its own, and one of Administrators' becomes
    the user's where the user may take it; access given to someone on the folder itself was
    someone's decision, so that is refused, never taken back."""
    path = os.fspath(path)
    if _is_link(os.lstat(path)):
        raise NotPrivate("it is a link")
    acl = _read_acl(path)
    strangers = _strangers(acl)
    if acl.owner == _ADMINISTRATORS and (not strangers or (not acl.protected and all(e.inherited for e in strangers))):
        with contextlib.suppress(Exception):     # not the user's to take: the checks below still decide
            _windows_protect(path, own=True)
        acl = _read_acl(path)
    if not acl.protected and all(e.inherited for e in _strangers(acl)):
        try:
            _windows_protect(path)
        except Exception as e:  # noqa: BLE001 - left as wide as it was: refuse
            raise NotPrivate(f"its access list can't be changed ({type(e).__name__})") from None
        acl = _read_acl(path)
        if not acl.protected:
            raise NotPrivate("it still inherits access from the folder above")
    if _strangers(acl):
        raise NotPrivate("other accounts have access to it")


def is_private(path: str | os.PathLike[str]) -> bool:
    """Windows: whether the file ``path`` is private as ``check_file`` means it, False when
    that can't be told; what a replacement of it keeps, where POSIX would keep its mode."""
    try:
        return not _strangers(_read_acl(os.fspath(path)))
    except NotPrivate:
        return False


def windows_owned(path: str) -> bool:
    """Whether the Windows owner SID is the current user's. Never changes the ACL."""
    import ctypes

    kernel32, advapi32 = _windows_libraries()
    handle = _windows_open(kernel32, path, _READ_CONTROL)
    descriptor, owner = ctypes.c_void_p(), ctypes.c_void_p()
    try:
        error = advapi32.GetSecurityInfo(handle, _FILE_OBJECT, _OWNER_INFO, ctypes.byref(owner), None, None, None,
                                         ctypes.byref(descriptor))
        if error:
            raise ctypes.WinError(error)  # type: ignore[attr-defined]
        user = _windows_user_sid(kernel32, advapi32)
        return bool(user and owner and _windows_sid_text(kernel32, advapi32, owner) == user)
    finally:
        if descriptor:
            kernel32.LocalFree(descriptor)
        kernel32.CloseHandle(handle)


def check_file(fd: int) -> None:
    """Windows: NotPrivate unless the open file ``fd`` is this user's (or Administrators' or
    SYSTEM's) and nobody else is in its ACL but those two."""
    if _strangers(_read_acl(fd)):
        raise NotPrivate("other accounts have access to it")


# Rights that change a file or folder: its data (or what is in a folder), what it may hold,
# itself (delete), its ACL or its owner; and the generic forms of those.
_CHANGES = 0x2 | 0x4 | 0x40 | 0x10000 | 0x40000 | 0x80000 | 0x40000000 | 0x10000000
_TRUSTED_INSTALLER = "S-1-5-80-956008885-3418522649-1831038044-1853292631-2271478464"
_OWNER_RIGHTS = "S-1-3-4"     # whoever owns it now: the owner by another name (%TEMP% grants it)
# Names for the accounts a default ACL grants, to say who else may change a file.
_WELL_KNOWN = {"S-1-1-0": "Everyone", "S-1-5-11": "Authenticated Users", "S-1-5-32-545": "Users",
               "S-1-5-32-546": "Guests", "S-1-5-4": "INTERACTIVE", "S-1-3-4": "OWNER RIGHTS",
               "S-1-3-0": "CREATOR OWNER"}


def account(sid: str) -> str:
    """How to name the account ``sid`` to a person."""
    return f"{_WELL_KNOWN[sid]} ({sid})" if sid in _WELL_KNOWN else sid


def other_writers(path: str | os.PathLike[str]) -> list[str]:
    """Windows: the SIDs of whoever besides this user, SYSTEM, Administrators and
    TrustedInstaller may change the file or folder ``path``: by its ACL's allow entries
    (a deny entry makes none of them safe), and its owner when it is anyone else, who may
    rewrite that ACL at will. NotPrivate when that can't be told: an ACL that can't be
    read, or none at all (everyone may)."""
    try:
        acl = _windows_acl(os.fspath(path))
    except NotPrivate:
        raise
    except Exception as e:  # noqa: BLE001 - whatever went wrong, who may change it is unknown: refuse
        raise NotPrivate(f"its access list can't be read ({type(e).__name__})") from None
    trusted = {acl.user, _SYSTEM, _ADMINISTRATORS, _TRUSTED_INSTALLER}
    if acl.owner in trusted:
        writers: set[str] = set()
        trusted.add(_OWNER_RIGHTS)
    else:
        writers = {acl.owner}
    return sorted(writers | {e.sid for e in acl.entries
                             if not e.inherit_only and e.mask & _CHANGES and e.sid not in trusted})


def _is_link(st: os.stat_result) -> bool:
    """A symlink or a junction (which ``lstat`` calls a directory): its tag is a name surrogate."""
    return stat.S_ISLNK(st.st_mode) or bool(getattr(st, "st_reparse_tag", 0) & 0x20000000)


_TOKEN_QUERY, _TOKEN_USER = 0x8, 1                # OpenProcessToken, GetTokenInformation
_GENERIC_WRITE, _CREATE_NEW, _NORMAL = 0x40000000, 1, 0x80     # CreateFileW
_GENERIC_READ, _SHARE_READ_WRITE, _OPEN_ALWAYS, _REPARSE_ITSELF = 0x80000000, 0x3, 4, 0x00200000
_ATTRIBUTE_TAG_INFO, _REPARSE_POINT, _NAME_SURROGATE = 9, 0x400, 0x20000000     # GetFileInformationByHandleEx
_READ_CONTROL, _WRITE_DAC, _WRITE_OWNER, _SHARE_ALL, _OPEN_EXISTING = 0x20000, 0x40000, 0x80000, 0x7, 3
_OPEN_ITSELF = 0x02000000 | 0x00200000            # BACKUP_SEMANTICS (a folder), OPEN_REPARSE_POINT (no link followed)
_SDDL_REVISION = 1
_FILE_OBJECT, _OWNER_INFO, _DACL_INFO, _PROTECTED_DACL = 1, 0x1, 0x4, 0x80000000     # Get/SetSecurityInfo
_DACL_PROTECTED = 0x1000                          # a descriptor's control bit
_ALLOWED, _DENIED, _INHERITED = 0, 1, 0x10        # an entry's types and flag
_INHERIT_ONLY = 0x08                              # an entry's flag: for what is made in a folder, not the folder


def _error() -> OSError:
    import ctypes

    return ctypes.WinError(ctypes.get_last_error())  # type: ignore[attr-defined]


def _windows_libraries():
    """kernel32 and advapi32, their calls used here declared."""
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)  # type: ignore[attr-defined]
    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)  # type: ignore[attr-defined]
    pointer, void, dword, handle = ctypes.POINTER, ctypes.c_void_p, wintypes.DWORD, wintypes.HANDLE
    kernel32.GetCurrentProcess.restype = handle
    kernel32.CloseHandle.argtypes = [handle]
    kernel32.LocalFree.argtypes = [void]
    kernel32.CreateFileW.argtypes = [wintypes.LPCWSTR, dword, dword, void, dword, dword, handle]
    kernel32.CreateFileW.restype = handle
    kernel32.CreateDirectoryW.argtypes = [wintypes.LPCWSTR, void]
    kernel32.GetFileInformationByHandleEx.argtypes = [handle, ctypes.c_int, void, dword]
    advapi32.OpenProcessToken.argtypes = [handle, dword, pointer(handle)]
    advapi32.GetTokenInformation.argtypes = [handle, ctypes.c_int, void, dword, pointer(dword)]
    advapi32.ConvertSidToStringSidW.argtypes = [void, pointer(wintypes.LPWSTR)]
    advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [
        wintypes.LPCWSTR, dword, pointer(void), void]
    advapi32.GetSecurityDescriptorDacl.argtypes = [void, pointer(wintypes.BOOL), pointer(void), pointer(wintypes.BOOL)]
    advapi32.GetSecurityDescriptorOwner.argtypes = [void, pointer(void), pointer(wintypes.BOOL)]
    advapi32.GetSecurityDescriptorControl.argtypes =[void, pointer(wintypes.WORD), pointer(dword)]
    advapi32.GetAce.argtypes = [void, dword, pointer(void)]
    advapi32.GetSecurityInfo.argtypes = [handle, ctypes.c_int, dword, pointer(void), void, pointer(void), void,
                                         pointer(void)]
    advapi32.SetSecurityInfo.argtypes = [handle, ctypes.c_int, dword, void, void, void, void]
    for returns_error in (advapi32.GetSecurityInfo, advapi32.SetSecurityInfo):
        returns_error.restype = dword
    return kernel32, advapi32


def _windows_sid_text(kernel32, advapi32, sid) -> str:
    import ctypes
    from ctypes import wintypes

    text = wintypes.LPWSTR()
    if not advapi32.ConvertSidToStringSidW(sid, ctypes.byref(text)):
        raise _error()
    try:
        return text.value or ""
    finally:
        kernel32.LocalFree(text)


def _windows_user_sid(kernel32, advapi32) -> str:
    """This process's user, as an SID string (S-1-5-21-...)."""
    import ctypes
    from ctypes import wintypes

    token = wintypes.HANDLE()
    if not advapi32.OpenProcessToken(kernel32.GetCurrentProcess(), _TOKEN_QUERY, ctypes.byref(token)):
        raise _error()
    try:
        size = wintypes.DWORD()
        advapi32.GetTokenInformation(token, _TOKEN_USER, None, 0, ctypes.byref(size))     # says how much it needs
        user = ctypes.create_string_buffer(size.value)
        if not advapi32.GetTokenInformation(token, _TOKEN_USER, user, size, ctypes.byref(size)):
            raise _error()
        # TOKEN_USER begins with the SID's address
        return _windows_sid_text(kernel32, advapi32, ctypes.c_void_p.from_buffer(user))
    finally:
        kernel32.CloseHandle(token)


def _windows_descriptor(kernel32, advapi32, *, folder: bool):
    """A security descriptor for this user alone; the caller frees it (LocalFree)."""
    import ctypes

    sid = _windows_user_sid(kernel32, advapi32)
    # Owned by the user (an elevated process would leave it to Administrators);
    # D:P, a protected list: nothing is inherited; full access (FA) for the user alone,
    # passed on (OICI) to what is made in a folder.
    sddl = f"O:{sid}D:P(A;{'OICI' if folder else ''};FA;;;{sid})"
    descriptor = ctypes.c_void_p()
    if not advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW(
            sddl, _SDDL_REVISION, ctypes.byref(descriptor), None):
        raise _error()
    return descriptor


def _windows_attributes(descriptor):
    """The SECURITY_ATTRIBUTES that make something with ``descriptor``."""
    import ctypes
    from ctypes import wintypes

    class SecurityAttributes(ctypes.Structure):
        _fields_ = [("nLength", wintypes.DWORD), ("descriptor", ctypes.c_void_p), ("inherit", wintypes.BOOL)]

    return SecurityAttributes(ctypes.sizeof(SecurityAttributes), descriptor, False)


def _windows_create(path: str) -> int:
    import ctypes
    import msvcrt

    kernel32, advapi32 = _windows_libraries()
    descriptor = _windows_descriptor(kernel32, advapi32, folder=False)
    try:
        security = _windows_attributes(descriptor)
        # Shared with nobody while it is written. CREATE_NEW: an existing file would keep its own ACL.
        # OPEN_REPARSE_POINT: a link in its place, dangling or not, is the file that exists (so it
        # fails), never one to make where it points; it changes nothing when the file is made.
        handle = kernel32.CreateFileW(path, _GENERIC_WRITE, 0, ctypes.byref(security), _CREATE_NEW,
                                      _NORMAL | _REPARSE_ITSELF, None)
        if handle == ctypes.c_void_p(-1).value:     # INVALID_HANDLE_VALUE
            raise _error()
    finally:
        kernel32.LocalFree(descriptor)
    return msvcrt.open_osfhandle(handle, os.O_WRONLY)  # type: ignore[attr-defined]


def _windows_make_dir(path: str) -> None:
    import ctypes

    kernel32, advapi32 = _windows_libraries()
    descriptor = _windows_descriptor(kernel32, advapi32, folder=True)
    try:
        security = _windows_attributes(descriptor)
        if not kernel32.CreateDirectoryW(path, ctypes.byref(security)):
            raise _error()
    finally:
        kernel32.LocalFree(descriptor)


def _windows_open(kernel32, path: str, access: int) -> int:
    """A handle on ``path`` itself, for its ACL alone; the caller closes it."""
    import ctypes

    handle = kernel32.CreateFileW(path, access, _SHARE_ALL, None, _OPEN_EXISTING, _OPEN_ITSELF, None)
    if handle == ctypes.c_void_p(-1).value:
        raise _error()
    return handle


@contextlib.contextmanager
def windows_pin_directory(path: str):
    """Keep a plain directory in place while its children are accessed by path."""
    import ctypes
    import errno
    from ctypes import wintypes

    kernel32, _ = _windows_libraries()
    # Open the entry itself and omit share-delete so it cannot be renamed away.
    handle = kernel32.CreateFileW(path, _GENERIC_READ, _SHARE_READ_WRITE, None, _OPEN_EXISTING, _OPEN_ITSELF, None)
    if handle == ctypes.c_void_p(-1).value:
        raise _error()
    try:
        info = (wintypes.DWORD * 2)()
        if not kernel32.GetFileInformationByHandleEx(handle, _ATTRIBUTE_TAG_INFO, ctypes.byref(info),
                                                     ctypes.sizeof(info)):
            raise _error()
        if not info[0] & stat.FILE_ATTRIBUTE_DIRECTORY or info[0] & _REPARSE_POINT:
            raise OSError(errno.ENOTDIR, os.strerror(errno.ENOTDIR), path)
        yield
    finally:
        kernel32.CloseHandle(handle)


def _windows_open_shared(path: str) -> int:
    """A descriptor to read ``path``, opened sharing read, write and delete."""
    import ctypes
    import msvcrt

    kernel32, _ = _windows_libraries()
    handle = kernel32.CreateFileW(path, _GENERIC_READ, _SHARE_ALL, None, _OPEN_EXISTING, _NORMAL, None)
    if handle == ctypes.c_void_p(-1).value:     # INVALID_HANDLE_VALUE
        raise _error()
    try:
        return msvcrt.open_osfhandle(handle, os.O_RDONLY)  # type: ignore[attr-defined]
    except BaseException:
        kernel32.CloseHandle(handle)
        raise


_DELETE, _RENAME_INFO_EX = 0x10000, 22               # an access right; FileRenameInfoEx
_REPLACE_IF_EXISTS, _POSIX_SEMANTICS = 0x1, 0x2      # FILE_RENAME_INFO's flags
_NO_POSIX_RENAME = (1, 50, 87)     # ERROR_INVALID_FUNCTION, _NOT_SUPPORTED, _INVALID_PARAMETER


def _windows_replace(src: str, dst: str) -> None:
    """``replace`` on Windows: SetFileInformationByHandle(FileRenameInfoEx) on ``src``."""
    import ctypes
    from ctypes import wintypes

    kernel32, _ = _windows_libraries()
    kernel32.SetFileInformationByHandle.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]

    class RenameInfo(ctypes.Structure):     # FILE_RENAME_INFO, its name ended by a NUL
        _fields_ = [("flags", wintypes.DWORD), ("root", wintypes.HANDLE), ("length", wintypes.DWORD),
                    ("name", ctypes.c_wchar * (len(dst) + 1))]

    handle = kernel32.CreateFileW(src, _DELETE, _SHARE_ALL, None, _OPEN_EXISTING, _NORMAL | _REPARSE_ITSELF, None)
    if handle == ctypes.c_void_p(-1).value:     # INVALID_HANDLE_VALUE
        raise _error()
    try:
        info = RenameInfo(_REPLACE_IF_EXISTS | _POSIX_SEMANTICS, None, len(dst) * 2, dst)
        renamed = kernel32.SetFileInformationByHandle(handle, _RENAME_INFO_EX, ctypes.byref(info), ctypes.sizeof(info))
        code = ctypes.get_last_error()  # type: ignore[attr-defined]
    finally:
        kernel32.CloseHandle(handle)
    if renamed:
        return
    if code in _NO_POSIX_RENAME:
        os.replace(src, dst)
        return
    raise ctypes.WinError(code)  # type: ignore[attr-defined]


def _windows_open_no_link(path: str, flags: int) -> int:
    """``open_no_link`` on Windows: CreateFileW opens a link itself (OPEN_REPARSE_POINT),
    and one whose tag is a name surrogate (a symlink or a junction) is refused."""
    import ctypes
    import errno
    import msvcrt
    from ctypes import wintypes

    if flags & os.O_TRUNC:
        raise ValueError("open_no_link doesn't truncate")
    access = {os.O_RDONLY: _GENERIC_READ, os.O_WRONLY: _GENERIC_WRITE,
              os.O_RDWR: _GENERIC_READ | _GENERIC_WRITE}[flags & (os.O_RDONLY | os.O_WRONLY | os.O_RDWR)]
    if flags & os.O_CREAT:
        disposition = _CREATE_NEW if flags & os.O_EXCL else _OPEN_ALWAYS
    else:
        disposition = _OPEN_EXISTING
    kernel32, _ = _windows_libraries()
    # A reader shares delete too, as POSIX has it: a file replaced (``replace``) or removed
    # while it is read goes, and the reader keeps what it opened. Without it the writer of a
    # file read all the time (Pro's credentials, the entitlement cache) is refused at random.
    share = _SHARE_ALL if access == _GENERIC_READ else _SHARE_READ_WRITE
    handle = kernel32.CreateFileW(path, access, share, None, disposition, _NORMAL | _REPARSE_ITSELF, None)
    if handle == ctypes.c_void_p(-1).value:     # INVALID_HANDLE_VALUE
        raise _error()

    class TagInfo(ctypes.Structure):
        _fields_ = [("attributes", wintypes.DWORD), ("tag", wintypes.DWORD)]

    try:
        info = TagInfo()
        if not kernel32.GetFileInformationByHandleEx(handle, _ATTRIBUTE_TAG_INFO, ctypes.byref(info),
                                                     ctypes.sizeof(info)):
            raise _error()
        if info.attributes & _REPARSE_POINT and info.tag & _NAME_SURROGATE:
            raise OSError(errno.ELOOP, os.strerror(errno.ELOOP))
        return msvcrt.open_osfhandle(handle, flags & (os.O_WRONLY | os.O_RDWR | os.O_APPEND))  # type: ignore[attr-defined]
    except BaseException:
        kernel32.CloseHandle(handle)
        raise


def _windows_acl(target: str | int) -> Acl:
    """The ACL of a path, or of an open file's descriptor. An exception when any of it
    can't be read; NotPrivate when it has none, or an entry whose meaning isn't known."""
    import ctypes
    import msvcrt
    from ctypes import wintypes

    kernel32, advapi32 = _windows_libraries()
    if isinstance(target, int):
        handle = msvcrt.get_osfhandle(target)  # type: ignore[attr-defined]
    else:
        handle = _windows_open(kernel32, target, _READ_CONTROL)
    descriptor, owner, dacl = ctypes.c_void_p(), ctypes.c_void_p(), ctypes.c_void_p()
    try:
        error = advapi32.GetSecurityInfo(handle, _FILE_OBJECT, _OWNER_INFO | _DACL_INFO, ctypes.byref(owner), None,
                                         ctypes.byref(dacl), None, ctypes.byref(descriptor))
        if error:
            raise ctypes.WinError(error)  # type: ignore[attr-defined]
    finally:
        if not isinstance(target, int):
            kernel32.CloseHandle(handle)
    try:
        if not dacl:
            raise NotPrivate("it has no access list, so everyone has access to it")
        control, revision = wintypes.WORD(), wintypes.DWORD()
        if not advapi32.GetSecurityDescriptorControl(descriptor, ctypes.byref(control), ctypes.byref(revision)):
            raise _error()
        entries = []
        # An ACL is: revision and padding (a byte each), its size, its count of entries (a word each).
        for index in range(wintypes.WORD.from_address(dacl.value + 4).value):
            ace = ctypes.c_void_p()
            if not advapi32.GetAce(dacl, index, ctypes.byref(ace)):
                raise _error()
            # An entry is: type and flags (a byte each), its size (a word), what it allows (a dword), the SID.
            kind, flags = ctypes.string_at(ace.value, 2)
            if kind == _DENIED:
                continue
            if kind != _ALLOWED:
                raise NotPrivate("its access list has an entry of an unknown kind")
            sid = _windows_sid_text(kernel32, advapi32, ctypes.c_void_p(ace.value + 8))
            mask = wintypes.DWORD.from_address(ace.value + 4).value
            entries.append(Entry(sid, bool(flags & _INHERITED), mask, bool(flags & _INHERIT_ONLY)))
        return Acl(_windows_sid_text(kernel32, advapi32, owner), _windows_user_sid(kernel32, advapi32),
                   bool(control.value & _DACL_PROTECTED), tuple(entries))
    finally:
        kernel32.LocalFree(descriptor)


def _windows_protect(path: str, *, own: bool = False, folder: bool = True) -> None:
    """Give the folder ``path``, and what inherits from it, to this user alone; ``own``:
    make the user the folder's owner too; ``folder`` false: ``path`` is a file."""
    import ctypes
    from ctypes import wintypes

    kernel32, advapi32 = _windows_libraries()
    descriptor = _windows_descriptor(kernel32, advapi32, folder=folder)
    try:
        present, defaulted, dacl = wintypes.BOOL(), wintypes.BOOL(), ctypes.c_void_p()
        if not advapi32.GetSecurityDescriptorDacl(descriptor, ctypes.byref(present), ctypes.byref(dacl),
                                                  ctypes.byref(defaulted)) or not dacl:
            raise _error()
        owner, access, change = ctypes.c_void_p(), _READ_CONTROL | _WRITE_DAC, _DACL_INFO | _PROTECTED_DACL
        if own:
            if not advapi32.GetSecurityDescriptorOwner(descriptor, ctypes.byref(owner), ctypes.byref(defaulted)):
                raise _error()
            access, change = access | _WRITE_OWNER, change | _OWNER_INFO
        handle = _windows_open(kernel32, path, access)
        try:
            error = advapi32.SetSecurityInfo(handle, _FILE_OBJECT, change, owner, None, dacl, None)
            if error:
                raise ctypes.WinError(error)  # type: ignore[attr-defined]
        finally:
            kernel32.CloseHandle(handle)
    finally:
        kernel32.LocalFree(descriptor)
