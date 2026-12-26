"""Private files under ``$BRINDLE_HOME/pro``: 0600 files in a 0700 directory,
refused when group/world accessible, not the user's, or a symlink. On Windows
their ACLs say that, not their modes (brindle.private_file)."""

from __future__ import annotations

import os
import stat
import uuid
from pathlib import Path

from brindle import private_file
from brindle.pro.credentials import CredentialError, FileStore


def private_dir(create: bool = True) -> Path | None:
    """The private directory, made if missing. A read passes ``create=False``
    and gets None instead, so a lookup never creates brindle's home."""
    from brindle.config import brindle_home

    d = brindle_home() / "pro"
    if not create and not os.path.lexists(d):
        return None
    if create:
        private_file.make_dir(d)
    st = os.lstat(d)
    if not stat.S_ISDIR(st.st_mode):
        raise CredentialError(f"{d} is not a directory")
    FileStore._check(st, "brindle Pro directory", 0o700, d)
    return d


def read_private(path: Path, limit: int) -> bytes | None:
    """The file's bytes (at most ``limit``), or None if it doesn't exist."""
    try:
        fd = private_file.open_no_link(path, os.O_RDONLY)
    except FileNotFoundError:
        return None
    except OSError as e:
        raise CredentialError(f"cannot open {path.name}") from e
    with os.fdopen(fd, "rb") as fh:
        st = os.fstat(fh.fileno())
        if not stat.S_ISREG(st.st_mode):
            raise CredentialError(f"{path.name} is not a regular file")
        FileStore._check(st, path.name, 0o600, fh.fileno())
        return fh.read(limit)


def write_private(path: Path, data: bytes) -> None:
    """Atomically replace ``path`` with ``data``, created 0600. Each write has a temp
    file of its own beside ``path``: the daemon's threads write the same file at once.
    Its name ends in the writer's pid, so what a dead writer left can be removed
    (credentials._remove_entitlements)."""
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.{os.getpid()}.tmp")
    fd = private_file.create(tmp)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        private_file.replace(tmp, path)   # Windows: also while read_private has it open
    except BaseException:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise
