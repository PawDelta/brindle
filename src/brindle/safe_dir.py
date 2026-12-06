"""Folders and files reached from a root without leaving it through a link or ``..``.

Where the OS has directory descriptors (macOS, Linux) a :class:`Dir` is one: each
folder is opened from its parent with O_NOFOLLOW, so nothing swapped in later
can redirect a read or write. Windows has no ``dir_fd``: there a :class:`Dir` is
the folder's real path, built from the root's real path one checked name at a
time. Each component is refused if it is a symlink or junction (any name-
surrogate reparse point) or a name Windows would rewrite (``a.``, ``a:s``,
``CON``), the folder's real path is checked against the one built immediately
before every operation, and a file is opened only after ``lstat`` shows it is
not a link, then checked by the final path of the handle itself: anything that
doesn't name exactly the expected file inside the root is closed and refused.
Nothing ever falls back to a plain open of the joined path.
"""

from __future__ import annotations

import contextlib
import errno
import os
import re
import stat
import sys

# The reparse tags of symlinks, junctions and other links have this bit (winnt.h).
_NAME_SURROGATE = 0x20000000
# Windows device names (with any extension) and characters a file name can't hold.
_RESERVED = re.compile(r"con|prn|aux|nul|conin\$|conout\$|(com|lpt)[0-9¹²³]", re.IGNORECASE)
_BAD_CHARS = re.compile(r'[\x00-\x1f<>:"/\\|?*]')


class LinkError(OSError):
    """A component is a link, or the path would leave the root."""

    def __init__(self, what: str = "a link or a path outside the root") -> None:
        super().__init__(errno.ELOOP, what)


def has_dir_fd() -> bool:
    """Whether this OS opens a file relative to a directory descriptor."""
    return hasattr(os, "O_DIRECTORY") and hasattr(os, "O_NOFOLLOW") and os.open in os.supports_dir_fd


def open_root(path: str | os.PathLike) -> Dir:
    """The folder at ``path`` (which may itself be reached through links)."""
    return _FdDir.root(path) if has_dir_fd() else _PathDir.root(path)


class Dir:
    """An open folder under a root. Names are single components; the caller closes it."""

    def child(self, name: str) -> Dir:
        """The folder ``name`` in this one, refused if it is a link (:class:`LinkError`)."""
        raise NotImplementedError

    def open(self, name: str, flags: int, mode: int = 0o777) -> int:
        """``os.open`` of ``name`` here, never following it if it is a link."""
        raise NotImplementedError

    def create_private(self, name: str) -> int:
        """A descriptor to write the new file ``name`` here, private to this user
        (0600; on Windows an ACL of its own: see private_file). FileExistsError if
        there is one, or a link, in its place."""
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
        return self.open(name, flags, 0o600)  # mode-ok: Windows has its own (_PathDir.create_private)

    def lstat(self, name: str) -> os.stat_result:
        raise NotImplementedError

    def mkdir(self, name: str, mode: int = 0o777) -> None:
        raise NotImplementedError

    def unlink(self, name: str) -> None:
        raise NotImplementedError

    def rmdir(self, name: str) -> None:
        raise NotImplementedError

    def replace(self, src: str, dst: str) -> None:
        """Rename ``src`` over ``dst``, both in this folder."""
        raise NotImplementedError

    def place(self, src: str, dst: str) -> None:
        """Give ``src`` the name ``dst``, failing (FileExistsError) if ``dst`` exists.
        ``src`` may be left behind: the caller removes it."""
        raise NotImplementedError

    def close(self) -> None:
        raise NotImplementedError

    def __enter__(self) -> Dir:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


def _classify(name: str, parent: int, exc: OSError) -> OSError:
    # O_DIRECTORY reports ENOTDIR for a link on macOS and Linux, O_NOFOLLOW ELOOP.
    # Inspect only to classify the refusal; never open through that link.
    try:
        linked = stat.S_ISLNK(os.stat(name, dir_fd=parent, follow_symlinks=False).st_mode)
    except OSError:
        return exc
    return LinkError() if linked else exc


class _FdDir(Dir):  # posix-only: open_root makes one only where has_dir_fd() finds O_DIRECTORY, O_NOFOLLOW and dir_fd
    def __init__(self, fd: int) -> None:
        self.fd = fd

    @classmethod
    def root(cls, path: str | os.PathLike) -> _FdDir:
        return cls(os.open(path, os.O_RDONLY | os.O_DIRECTORY))

    def child(self, name: str) -> _FdDir:
        return _FdDir(self.open(name, os.O_RDONLY | os.O_DIRECTORY))

    def open(self, name: str, flags: int, mode: int = 0o777) -> int:
        try:
            return os.open(name, flags | os.O_NOFOLLOW, mode, dir_fd=self.fd)
        except OSError as exc:
            classified = _classify(name, self.fd, exc)
            if classified is exc:
                raise
            raise classified from None

    def lstat(self, name: str) -> os.stat_result:
        return os.stat(name, dir_fd=self.fd, follow_symlinks=False)

    def mkdir(self, name: str, mode: int = 0o777) -> None:
        os.mkdir(name, mode, dir_fd=self.fd)

    def unlink(self, name: str) -> None:
        os.unlink(name, dir_fd=self.fd)

    def rmdir(self, name: str) -> None:
        os.rmdir(name, dir_fd=self.fd)

    def replace(self, src: str, dst: str) -> None:
        os.replace(src, dst, src_dir_fd=self.fd, dst_dir_fd=self.fd)

    def place(self, src: str, dst: str) -> None:
        # link is atomic and fails if the destination exists; replace would overwrite.
        os.link(src, dst, src_dir_fd=self.fd, dst_dir_fd=self.fd, follow_symlinks=False)

    def close(self) -> None:
        os.close(self.fd)


def _is_link(st: os.stat_result) -> bool:
    """A symlink, a junction or another redirecting reparse point (or one we can't tell)."""
    if stat.S_ISLNK(st.st_mode):
        return True
    if not getattr(st, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        return False
    tag = getattr(st, "st_reparse_tag", 0)
    return not tag or bool(tag & _NAME_SURROGATE)


def _check_name(name: str) -> str:
    # One plain component that Windows keeps as written: no separator, stream,
    # device, or trailing dot or space it would strip (".git." is ".git").
    if (name in ("", ".", "..") or _BAD_CHARS.search(name) or name[-1] in ". "
            or _RESERVED.fullmatch(name.split(".")[0].rstrip(" "))):
        raise LinkError(f"{name!r} isn't a plain file name")
    return name


def _key(path: str) -> str:
    return os.path.normcase(os.path.normpath(path))


def final_path(fd: int) -> str | None:
    """Where the file open at ``fd`` really is (links resolved), or None if unknown."""
    if sys.platform == "win32":
        import ctypes
        import msvcrt
        from ctypes import wintypes

        get = ctypes.WinDLL("kernel32", use_last_error=True).GetFinalPathNameByHandleW
        get.argtypes = [wintypes.HANDLE, wintypes.LPWSTR, wintypes.DWORD, wintypes.DWORD]
        get.restype = wintypes.DWORD
        buffer = ctypes.create_unicode_buffer(32768)
        size = get(msvcrt.get_osfhandle(fd), buffer, len(buffer), 0)     # normalized, with a drive letter
        if not size or size >= len(buffer):
            return None
        path = buffer.value
        if path.startswith("\\\\?\\UNC\\"):
            return "\\\\" + path[8:]
        return path[4:] if path.startswith("\\\\?\\") else path
    if sys.platform == "darwin":
        import fcntl

        with contextlib.suppress(OSError):
            return os.fsdecode(fcntl.fcntl(fd, fcntl.F_GETPATH, bytes(1024)).split(b"\0", 1)[0])
        return None
    with contextlib.suppress(OSError):
        return os.readlink(f"/proc/self/fd/{fd}")
    return None


class _PathDir(Dir):
    def __init__(self, path: str, root: str) -> None:
        self.path, self.root = path, root

    @classmethod
    def root(cls, path: str | os.PathLike) -> _PathDir:
        real = os.path.realpath(path, strict=True)
        if not stat.S_ISDIR(os.stat(real).st_mode):
            raise NotADirectoryError(errno.ENOTDIR, "not a folder")
        return cls(real, real)

    def _here(self) -> str:
        """This folder's path, checked again: it must still really be where it was built."""
        try:
            real = os.path.realpath(self.path, strict=True)
        except OSError:
            raise LinkError() from None
        inside = _key(self.root).rstrip(os.sep) + os.sep
        if _key(real) != _key(self.path) or not (_key(real) + os.sep).startswith(inside):
            raise LinkError()
        return self.path

    def _name(self, name: str) -> str:
        return os.path.join(self._here(), _check_name(name))

    def child(self, name: str) -> _PathDir:
        path = self._name(name)
        st = os.lstat(path)
        if _is_link(st):
            raise LinkError()
        if not stat.S_ISDIR(st.st_mode):
            raise NotADirectoryError(errno.ENOTDIR, "not a folder")
        child = _PathDir(path, self.root)
        child._here()
        return child

    def open(self, name: str, flags: int, mode: int = 0o777) -> int:
        return self._checked(name, flags, lambda path: os.open(
            path, flags | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOINHERIT", 0), mode))

    def create_private(self, name: str) -> int:
        # The platform itself decides, not pidctl.WINDOWS, which tests set to act out Windows.
        if sys.platform != "win32":
            return super().create_private(name)
        from brindle import private_file

        return self._checked(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, private_file.create)

    def _checked(self, name: str, flags: int, opener) -> int:
        """``opener(path)`` for ``name`` here, its handle checked to be the file named."""
        path = self._name(name)
        try:
            linked, existed = _is_link(os.lstat(path)), True
        except FileNotFoundError:
            linked = existed = False
        if linked:
            raise LinkError()
        fd = opener(path)
        try:
            # The handle itself must be the file named here: a link or a folder
            # swapped in between the check and the open shows up as another path.
            final = final_path(fd)
            if final is None or _key(final) != _key(path) or _key(self._here()) != _key(os.path.dirname(path)):
                if final is not None and not existed and flags & os.O_CREAT and flags & os.O_EXCL:
                    with contextlib.suppress(OSError):
                        os.unlink(final)     # the file this call just made, wherever it landed
                raise LinkError()
        except BaseException:
            os.close(fd)
            raise
        return fd

    def lstat(self, name: str) -> os.stat_result:
        return os.lstat(self._name(name))

    def mkdir(self, name: str, mode: int = 0o777) -> None:
        os.mkdir(self._name(name), mode)

    def unlink(self, name: str) -> None:
        os.unlink(self._name(name))

    def rmdir(self, name: str) -> None:
        os.rmdir(self._name(name))

    def replace(self, src: str, dst: str) -> None:
        os.replace(self._name(src), self._name(dst))

    def place(self, src: str, dst: str) -> None:
        source, target = self._name(src), self._name(dst)
        if sys.platform == "win32":
            os.rename(source, target)     # refuses an existing target on Windows
        else:
            os.link(source, target, follow_symlinks=False)

    def close(self) -> None:
        pass
