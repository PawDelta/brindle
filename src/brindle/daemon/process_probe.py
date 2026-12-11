"""Per-PID process probes for daemon caller authentication.

On Windows (``pidctl.WINDOWS``) each probe reads one process through a
handle held while it reads (:mod:`brindle.daemon.winproc`), so all it says is
of one process. A process's parent counts only while it still runs and began
before it: Windows keeps the pid of a parent that exited, and may have given
it to another process since, so an orphan's walk ends there, as one adopted
by init does on Unix. Windows keeps a process's environment in its memory,
which is never read: there every environment reads as empty."""

from __future__ import annotations

import ctypes
import errno
import os
import struct
import sys
from functools import cache
from pathlib import Path

from brindle import pidctl
from brindle.procs import Proc


def _windows():
    from brindle.daemon import winproc

    if winproc.API is None:
        raise OSError(errno.ENOSYS, "no Windows process probe here")
    return winproc, winproc.API


def _windows_parent(api, process) -> int:
    """The parent Windows recorded for ``process`` while it still runs and
    began no later than ``process``, else 0 (gone, its pid perhaps another
    process's now, or it can't be opened to tell)."""
    ppid = process.parent()
    if ppid <= 0 or ppid == process.pid:
        return 0
    try:
        with api.open(ppid) as parent:
            return ppid if parent.running() and parent.created() <= process.created() else 0
    except Exception:  # noqa: BLE001 - a parent that can't be told is no parent
        return 0


def _windows_read(pid: int, *, command: bool) -> tuple[int, bytes, bytes] | None:
    """:func:`_read` on Windows: (parent, command line, no environment) of
    one of this user's processes, None when it is gone or another user's."""
    winproc, api = _windows()
    try:
        with api.open(pid) as p:
            if not p.running() or p.user() != api.me():
                return None
            return _windows_parent(api, p), p.command_line().encode(errors="surrogatepass") if command else b"", b""
    except winproc.Gone:
        return None
    except PermissionError:     # not even this user's to ask about
        return None


@cache
def _libproc():
    lib = ctypes.CDLL("/usr/lib/libproc.dylib", use_errno=True)
    lib.proc_pidinfo.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_uint64,
                                ctypes.c_void_p, ctypes.c_int]
    lib.proc_pidinfo.restype = ctypes.c_int
    lib.sysctl.argtypes = [ctypes.POINTER(ctypes.c_int), ctypes.c_uint,
                          ctypes.c_void_p, ctypes.POINTER(ctypes.c_size_t),
                          ctypes.c_void_p, ctypes.c_size_t]
    lib.sysctl.restype = ctypes.c_int
    return lib


def _procargs(pid: int) -> tuple[bytes, bytes]:
    """This process's arguments and environment, from macOS KERN_PROCARGS2."""
    lib = _libproc()
    mib = (ctypes.c_int * 2)(1, 8)  # CTL_KERN, KERN_ARGMAX
    argmax = ctypes.c_int()
    size = ctypes.c_size_t(ctypes.sizeof(argmax))
    if lib.sysctl(mib, 2, ctypes.byref(argmax), ctypes.byref(size), None, 0):
        raise OSError(ctypes.get_errno(), "process probe failed")
    buf = ctypes.create_string_buffer(argmax.value)
    size = ctypes.c_size_t(len(buf))
    mib = (ctypes.c_int * 3)(1, 49, pid)  # CTL_KERN, KERN_PROCARGS2
    if lib.sysctl(mib, 3, buf, ctypes.byref(size), None, 0):
        raise OSError(ctypes.get_errno(), "process probe failed")
    raw = buf.raw[:size.value]
    argc = struct.unpack_from("i", raw)[0]
    offset = raw.index(b"\0", 4) + 1  # executable path, then padding
    while offset < len(raw) and raw[offset] == 0:
        offset += 1
    start = offset
    for _ in range(argc):
        offset = raw.index(b"\0", offset) + 1
    return raw[start:offset], raw[offset:]


PROC = Path("/proc")


def _shortinfo(pid: int) -> tuple[int, int, tuple[int, ...]]:
    """macOS proc_bsdshortinfo (sys/proc_info.h) of ``pid``: (its pid as
    found, parent, (uid, ruid, svuid)); four uint32s, comm[16], flags, uid,
    gid, ruid, rgid, svuid, svgid and a reserved uint32. Raises OSError
    (ESRCH when it is gone)."""
    info = ctypes.create_string_buffer(64)
    if _libproc().proc_pidinfo(pid, 13, 0, info, len(info)) != len(info):
        raise OSError(ctypes.get_errno(), "process probe failed")
    found, ppid = struct.unpack_from("II", info.raw)
    uid, _, ruid, _, svuid = struct.unpack_from("5I", info.raw, 36)
    return found, ppid, (uid, ruid, svuid)


def identity(pid: int) -> tuple[int, tuple[int, ...]] | None:
    """(parent, credentials) of any process, this user's or not, as the
    kernel keeps them: its effective, real and saved uid (and Linux's
    filesystem uid), read from macOS's proc_bsdshortinfo or Linux's
    /proc/<pid>/status, which any user may read. None when it is gone.
    Anything that can't be read or parsed propagates (unverified)."""
    if pid <= 0:
        return None
    if pidctl.WINDOWS:
        winproc, api = _windows()
        try:
            with api.open(pid) as p:
                if not p.running():
                    return None
                user = p.user()
                return _windows_parent(api, p), (user,) if user else ()
        except winproc.Gone:
            return None
    try:
        if sys.platform == "darwin":
            found, ppid, uids = _shortinfo(pid)
            return (ppid, uids) if found == pid else None
        status = (PROC / str(pid) / "status").read_text()
        fields = dict(line.split(":", 1) for line in status.splitlines() if ":" in line)
        uids = tuple(int(uid) for uid in fields["Uid"].split())
        if len(uids) != 4:
            raise ValueError(f"unexpected Uid line: {fields['Uid']!r}")
        return int(fields["PPid"]), uids
    except OSError as exc:
        if exc.errno in (errno.ESRCH, errno.ENOENT):
            return None
        raise


def foreign(pid: int) -> bool | None:  # posix-only: identity() reads libproc or /proc, so on Windows it is None first
    """Whether process ``pid`` is wholly another user's: none of its
    credentials (effective, real and saved uid, and Linux's filesystem uid)
    is this user's. None when it is gone. The Linux /proc/<pid> entry's own
    owner can't tell: a nondumpable process of this user shows as root's
    there, so the credentials are read from its status. Anything that can't
    be read or parsed propagates (unverified)."""
    found = identity(pid)
    if found is None:
        return None
    return (_windows()[1].me() if pidctl.WINDOWS else os.getuid()) not in found[1]


def arguments(pid: int) -> list[str] | None:
    """The command line of one of this user's processes, split at the
    kernel's own field boundaries, or None when it is gone, another user's
    or can't be read (nondumpable, hardened)."""
    if pidctl.WINDOWS:
        winproc, api = _windows()
        try:
            with api.open(pid) as p:
                return p.arguments() if p.running() and p.user() == api.me() else None
        except (OSError, winproc.Gone):
            return None
    try:
        found = _read(pid, environment=False, command=True)
    except OSError:
        return None
    if found is None:
        return None
    return [field.decode(errors="replace") for field in found[1].split(b"\0") if field]


def _read(pid: int, *, environment: bool, command: bool) -> tuple[int, bytes, bytes] | None:
    """(parent, command line, environment) of one of this user's processes,
    the last two as the kernel keeps them (NUL-terminated fields), each
    empty unless asked for; None when it is gone or another user's. Other
    probe failures propagate."""
    if pid <= 0:
        return None
    if pidctl.WINDOWS:
        return _windows_read(pid, command=command)
    try:
        if sys.platform == "darwin":
            found, ppid, (uid, *_) = _shortinfo(pid)
            if found != pid or uid != os.getuid():
                return None
            args, env = _procargs(pid) if environment or command else (b"", b"")
            return ppid, args if command else b"", env if environment else b""
        if sys.platform == "win32":     # no /proc: what its missing entry answered (ENOENT), said outright
            return None
        path = Path("/proc") / str(pid)
        if path.stat().st_uid != os.getuid():
            return None
        stat = (path / "stat").read_text()
        ppid = int(stat.rsplit(")", 1)[1].split()[1])
        args = (path / "cmdline").read_bytes() if command else b""
        env = (path / "environ").read_bytes() if environment else b""
        return ppid, args, env
    except OSError as exc:
        if exc.errno in (errno.ESRCH, errno.ENOENT):
            return None
        raise


def process(pid: int, *, environment: bool = False, command: bool = False) -> Proc | None:
    """Read one of this user's processes, never enumerate other processes.

    ``command`` and ``environment`` add its command line and environment to
    ``text``, in that order, as :func:`brindle.procs.table` does; without
    them it carries only the parent and owner. No subprocess or full
    command/environment table is involved.
    None means the process is gone or belongs to another user. Other probe
    failures propagate so the guard does not cache them as identity refusals.
    """
    found = _read(pid, environment=environment, command=command)
    if found is None:
        return None
    ppid, args, env = found
    if pidctl.WINDOWS:
        from brindle.daemon.winproc import split_command_line

        cmd = args.decode(errors="surrogatepass")
        return Proc(pid, ppid, cmd, cmd, argv=tuple(split_command_line(cmd)))
    return Proc.from_posix(pid, ppid, args, env)


def environment(pid: int) -> tuple[int, dict[str, str]] | None:
    """(parent, environment) of one of this user's processes, each variable
    split at the kernel's own field boundaries (never at whitespace, which a
    value may hold), or None when it is gone or another user's."""
    found = _read(pid, environment=True, command=False)
    if found is None:
        return None
    ppid, _, raw = found
    variables: dict[str, str] = {}
    for field in raw.split(b"\0"):
        name, eq, value = field.decode(errors="replace").partition("=")
        if eq and name and name not in variables:
            variables[name] = value
    return ppid, variables


def executable(pid: int) -> str | None:
    """The file process ``pid`` runs, as the kernel has it (not its argv,
    which it can set to anything), or None when that can't be read."""
    if pidctl.WINDOWS:
        winproc, api = _windows()
        try:
            with api.open(pid) as p:
                return p.image() if p.running() else None
        except (OSError, winproc.Gone):
            return None
    try:
        if sys.platform == "darwin":
            lib = _libproc()
            lib.proc_pidpath.argtypes = [ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32]
            lib.proc_pidpath.restype = ctypes.c_int
            buf = ctypes.create_string_buffer(4096)   # PROC_PIDPATHINFO_MAXSIZE
            size = lib.proc_pidpath(pid, buf, len(buf))
            return buf.raw[:size].decode(errors="replace") if size > 0 else None
        return os.readlink(Path("/proc") / str(pid) / "exe")
    except OSError:
        return None


def name(pid: int) -> str | None:
    """The name of the file process ``pid`` runs (:func:`executable`'s
    base name), or for another user's process on Linux, whose file can't be
    read, the name the kernel keeps for it (/proc/<pid>/comm, at most 15
    characters); None when neither can be read."""
    exe = executable(pid)
    if exe:
        return os.path.basename(exe)
    if sys.platform == "darwin" or pidctl.WINDOWS:
        return None
    try:
        return (PROC / str(pid) / "comm").read_text().strip() or None
    except OSError:
        return None


def birth(pid: int) -> str | None:
    """Return the kernel's process birth stamp, without inspecting its command."""
    if pidctl.WINDOWS:
        winproc, api = _windows()
        try:
            with api.open(pid) as p:
                return str(p.created()) if p.running() else None
        except (OSError, winproc.Gone):
            return None
    if sys.platform != "darwin":
        from brindle.procs import birth_of

        return birth_of(pid)
    # sys/proc_info.h: proc_bsdinfo ends in two uint64 start-time fields.
    layout = struct.Struct("=120xQQ")
    info = ctypes.create_string_buffer(layout.size)
    if _libproc().proc_pidinfo(pid, 3, 0, info, len(info)) != len(info):
        return None
    seconds, micros = layout.unpack(info.raw)
    return f"{seconds}:{micros}" if seconds else None


def children(pid: int) -> list[int]:
    """The pids whose parent is ``pid``, without reading any of their details."""
    if pidctl.WINDOWS:
        return _windows()[1].children(pid)
    if sys.platform == "darwin":
        lib = _libproc()
        lib.proc_listchildpids.argtypes = [ctypes.c_int, ctypes.c_void_p, ctypes.c_int]
        lib.proc_listchildpids.restype = ctypes.c_int
        count = lib.proc_listchildpids(pid, None, 0)
        if count < 0:
            raise OSError(ctypes.get_errno(), "process probe failed")
        buf = (ctypes.c_int * (count + 64))()
        count = lib.proc_listchildpids(pid, buf, ctypes.sizeof(buf))
        if count < 0:
            raise OSError(ctypes.get_errno(), "process probe failed")
        return [p for p in buf[:count] if p > 0]
    task = Path("/proc") / str(pid) / "task"
    try:
        listed = [(t / "children").read_text().split() for t in task.iterdir()]
        return [int(p) for found in listed for p in found]
    except OSError:
        pass
    out = []
    for d in Path("/proc").iterdir():
        try:
            if d.name.isdigit() and int((d / "stat").read_text().rsplit(")", 1)[1].split()[1]) == pid:
                out.append(int(d.name))
        except (OSError, IndexError, ValueError):
            continue
    return out
