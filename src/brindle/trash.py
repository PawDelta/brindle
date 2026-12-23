"""Recoverable worktree removal. Cross-device moves fail closed here
(TrashUnavailable); git.remove_worktree then removes the checkout in place.

The checkout and its Git administration directory (including its
index) travel together. A private ref protects its commit while it is here.
"""

from __future__ import annotations

import ctypes
import errno
import json
import logging
import os
import shutil
import stat
import sys
import tempfile
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

from brindle import config, filelock, git, private_file

log = logging.getLogger(__name__)

RETENTION = 30 * 86400
SIZE_CAP = 10 * 1024 ** 3


class TrashError(OSError):
    pass


class TrashUnavailable(TrashError):
    """The trash can't take this checkout at all (another volume or mount, or
    no exclusive rename): nothing was moved."""


class TrashInUse(TrashError):
    """Windows: a process holds the folder or a file in it open (an editor, a
    shell whose location is in it, a server), so it can't be moved or deleted.
    Nothing was moved or deleted: the folder is kept whole for a later try."""


# Errors of an exclusive rename that mean "not possible here", not "refused".
_UNSUPPORTED = {errno.EXDEV, errno.ENOTSUP, errno.EOPNOTSUPP, errno.EINVAL, errno.ENOSYS}
# Windows errors of a move or delete that mean a process holds something open:
# ERROR_ACCESS_DENIED (a folder in use, or a file in it open), ERROR_SHARING_VIOLATION,
# ERROR_LOCK_VIOLATION. ERROR_NOT_SAME_DEVICE is another volume.
_HELD = {5, 32, 33}
_NOT_SAME_DEVICE = 17
_ONEXC = sys.version_info >= (3, 12)     # shutil.rmtree's onerror is deprecated from 3.12


def _windows() -> bool:
    return sys.platform == "win32"


def _in_use(path: Path, e: OSError) -> TrashInUse:
    return TrashInUse(e.errno, f"{path} is in use: a process has it, or a file in it, open (an editor, a "
                      f"shell whose location is in it, a server it left running), so it is kept whole. "
                      f"Close that, then remove it again. "
                      f"Windows said: {e.strerror}", str(path))


def _remove_readonly(func, name, error, *, protect_links: bool) -> None:
    if not (_windows() and isinstance(error, PermissionError)):
        raise error
    mode = stat.S_IREAD | stat.S_IWRITE
    if protect_links:
        if func is not os.unlink or getattr(error, "winerror", None) not in (None, 5):
            raise error
        st = os.lstat(name)
        if (not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or st.st_mode & stat.S_IWRITE
                or getattr(st, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
            raise error
    elif os.path.isdir(name):
        mode |= stat.S_IEXEC
    os.chmod(name, mode)
    func(name)


def unlink(path: str) -> None:
    """Unlink a file, also removing the Windows read-only bit on plain, unshared files."""
    try:
        os.unlink(path)
    except PermissionError as error:
        _remove_readonly(os.unlink, path, error, protect_links=True)


def rmtree(path: str | Path, *, protect_links: bool = False) -> None:
    """``shutil.rmtree``, which on Windows clears a file's read-only bit when
    deleting it is refused for that (git keeps its objects read-only) and
    deletes it then. ``protect_links`` limits permission changes to regular
    files with a single name. Elsewhere exactly ``shutil.rmtree``."""
    def writable(func, name, info):
        error = info if isinstance(info, BaseException) else info[1]
        _remove_readonly(func, name, error, protect_links=protect_links)

    if _ONEXC:
        shutil.rmtree(path, onexc=writable)
    else:
        shutil.rmtree(path, onerror=writable)


def delete_whole(path: str | Path) -> None:
    """Delete a checkout the trash can't take (another volume), on Windows:
    not recoverable. It is first renamed beside itself, which Windows refuses
    while anything holds the folder or a file in it open, so a folder in use
    is kept whole (TrashInUse) instead of half deleted; the renamed folder is
    then deleted, read-only files included. A repository's own checkout (a
    ``.git`` folder, not a worktree's ``.git`` file) is never deleted here."""
    source = Path(path).absolute()
    if source.is_symlink() or not source.is_dir():
        raise TrashError(f"not a worktree directory: {source}")
    if (source / ".git").is_dir():
        raise TrashError(f"{source} is a repository's own checkout, not a worktree: kept")
    doomed = source.with_name(f".{source.name}.brindle-removing-{uuid.uuid4().hex[:8]}")
    try:
        os.rename(source, doomed)
    except OSError as e:
        if getattr(e, "winerror", None) in _HELD or isinstance(e, PermissionError):
            raise _in_use(source, e) from e
        raise TrashError(e.errno, f"could not remove {source}: {e.strerror}", str(source)) from e
    try:
        rmtree(doomed)
    except OSError as e:
        raise TrashError(e.errno, f"{source} was moved aside to {doomed} for deletion, which stopped part way "
                         f"({e.strerror}); delete that folder by hand", str(doomed)) from e


def directory() -> Path:
    return config.brindle_home() / "trash"


@contextmanager
def _locked():
    root = directory()
    private_file.make_dir(root)     # removed worktrees, their uncommitted files with them
    with (root / ".lock").open("a") as lock, filelock.held(lock):
        yield


def _valid_metadata(data: object, ident: str) -> bool:
    """Validate the fields shared by listing, retention and restoration.

    Corrupt entries stay on disk for manual recovery. They must not break
    processing of intact entries, or supply invalid sizes to the cap.
    Missing required fields are handled by entries() alongside bad JSON.
    """
    if not isinstance(data, dict) or data["id"] != ident:
        return False
    for key in ("repo_root", "path"):
        if not isinstance(data[key], str) or not data[key]:
            return False
    for key in ("branch", "sha"):
        if data[key] is not None and not isinstance(data[key], str):
            return False
    removed_at = data["removed_at"]
    # Comparisons also reject NaN/infinity and huge JSON integers without
    # converting them to float (which can itself overflow).
    if type(removed_at) not in (int, float) or not 0 <= removed_at <= sys.float_info.max:
        return False
    size = data.get("size", 0)  # older entries are measured on read
    return type(size) is int and size >= 0


def entries() -> list[dict]:
    from brindle.disk import size_of

    result = []
    for p in directory().glob("*/entry.json"):
        if p.parent.is_symlink() or p.is_symlink():
            continue
        try:
            data = json.loads(p.read_text())
            if not _valid_metadata(data, p.parent.name) or not (p.parent / "tree").is_dir():
                continue
            # Entries trashed before sizes were stored are measured here.
            result.append({**data, "size": data["size"] if "size" in data else size_of(p.parent)})
        except (OSError, ValueError, KeyError):
            continue
    return sorted(result, key=lambda e: e["removed_at"])


def _move_windows(source: Path, dest: Path) -> None:
    """os.rename on Windows is MoveFileExW without MOVEFILE_REPLACE_EXISTING:
    exclusive (an existing ``dest``, even an empty folder, is refused) and
    refused across volumes. A folder held open is refused whole."""
    try:
        os.rename(source, dest)
    except OSError as e:
        winerror = getattr(e, "winerror", None)
        if winerror == _NOT_SAME_DEVICE or e.errno == errno.EXDEV:
            raise TrashUnavailable(e.errno, e.strerror, str(dest)) from e
        if winerror in _HELD or isinstance(e, PermissionError):
            raise _in_use(source, e) from e
        raise TrashError(e.errno, e.strerror, str(dest)) from e


def _move(source: Path, dest: Path) -> None:
    # Checking existence before rename is insufficient: even an empty directory
    # created after the check must survive. Unsupported filesystems fail closed.
    if _windows():
        _move_windows(source, dest)
        return
    libc = ctypes.CDLL(None, use_errno=True) if sys.platform in ("darwin", "linux") else None
    if sys.platform == "darwin" and hasattr(libc, "renamex_np"):
        rename = libc.renamex_np
        rename.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint]
        args = (os.fsencode(source), os.fsencode(dest), 4)  # RENAME_EXCL
    elif sys.platform == "linux" and hasattr(libc, "renameat2"):
        rename = libc.renameat2
        rename.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
        args = (-100, os.fsencode(source), -100, os.fsencode(dest), 1)  # AT_FDCWD, RENAME_NOREPLACE
    else:
        raise TrashUnavailable(errno.ENOTSUP, "atomic exclusive rename unavailable", str(dest))
    rename.restype = ctypes.c_int
    if rename(*args):
        error = ctypes.get_errno()
        kind = TrashUnavailable if error in _UNSUPPORTED else TrashError
        raise kind(error, os.strerror(error), str(dest))


def _plain_path(root: Path, path: Path) -> bool:
    """A path under root with no symlinks in any component below root."""
    if not path.is_relative_to(root):
        return False
    current = root
    for part in path.relative_to(root).parts:
        if part in {".", ".."}:
            return False
        current /= part
        if current.is_symlink():
            return False
    return True


def _repair_modules(tree: Path, original: Path, old_admin: Path, admin: Path, checkout: Path) -> None:
    """Relink initialized submodules, including nested ones, in the staged copy."""
    from brindle.disk import _replace

    pending = [(tree, admin)]
    while pending:
        parent, repository = pending.pop()
        args = ["--git-dir", str(repository), "--work-tree", str(parent)]
        index = git.out([*args, "ls-files", "--stage", "-z"], tree)
        head = git.out([*args, "ls-tree", "-r", "-z", "HEAD"], tree)
        # HEAD and saved submodule paths still identify initialized modules
        # after a staged removal. Unrelated nested repositories stay untouched.
        modules = {record.split("\t", 1)[1] for record in (index + head).split("\0")
                   if record.startswith("160000 ")}
        metadata = parent / ".gitmodules"
        if _plain_path(tree, metadata) and metadata.is_file():
            paths = git.run(["config", "--null", "--file", str(metadata), "--get-regexp",
                             r"^submodule\..*\.path$"], tree, check=False)
            if paths.returncode not in {0, 1}:
                raise TrashError(f"cannot read saved submodule paths: {metadata}")
            modules.update(record.split("\n", 1)[1] for record in paths.stdout.split("\0") if "\n" in record)
        for name in sorted(modules):
            folder = parent / name
            pointer = folder / ".git"
            if folder == parent or Path(name).is_absolute() or not _plain_path(tree, folder) or not pointer.exists():
                continue  # Uninitialized or replaced submodule.
            if pointer.is_symlink():
                raise TrashError(f"unsupported submodule Git pointer: {pointer}")
            relative = folder.relative_to(tree)
            if pointer.is_dir():
                target = pointer  # Older, embedded submodule administration.
                if not target.resolve().is_relative_to(tree.resolve()):
                    raise TrashError(f"submodule metadata is outside the staged worktree: {pointer}")
            else:
                text = pointer.read_text()
                if not text.startswith("gitdir: "):
                    raise TrashError(f"unsupported submodule Git pointer: {pointer}")
                target = (original / relative / text[8:].strip()).resolve()
                if not target.is_relative_to(admin):
                    if not target.is_relative_to(old_admin):
                        raise TrashError(f"submodule metadata is outside the saved worktree: {pointer}")
                    target = admin / target.relative_to(old_admin)
                _replace(pointer, lambda out: out.write(f"gitdir: {target}\n".encode()))
            boundary = tree if target.is_relative_to(tree) else admin
            if not _plain_path(boundary, target / "config"):
                raise TrashError(f"submodule configuration is outside staged administration: {target}")
            git.run(["config", "--file", str(target / "config"), "core.worktree", str(checkout / relative)], tree)
            pending.append((folder, target))


def _unpin(root: str | Path, ident: str) -> None:
    git.run(["update-ref", "--stdin"], root, check=False,
            input=f"delete refs/brindle-trash/{ident}\ndelete refs/brindle-trash-index/{ident}\n")


def put(root: str | Path, path: str | Path, *, force: bool = False) -> str:
    """Move the worktree at ``path`` into the trash; returns its entry's id (what ``restore`` takes)."""
    from brindle.disk import _replace, size_of

    source = Path(path).absolute()
    with _locked():
        if source.is_symlink() or not source.is_dir():
            raise TrashError(f"not a worktree directory: {source}")
        if source.stat().st_dev != directory().stat().st_dev:
            raise TrashUnavailable(f"trash is on another volume; original kept at {source}")
        original = source.stat()
        registered = next((w for w in git.list_worktrees(root)
                           if Path(w["worktree"]).resolve() == source.resolve()), None)
        if registered and "locked" in registered and not force:
            raise TrashError(f"worktree is locked: {source}")
        if registered and not force and git.dirty_files(source):
            raise TrashError(f"uncommitted changes at {source}")
        ident = uuid.uuid4().hex
        dest = directory() / ident
        dest.mkdir(mode=0o700)
        ref = f"refs/brindle-trash/{ident}"
        data = {"id": ident, "repo_root": str(root), "path": str(source),
                "branch": registered.get("branch") if registered else None,
                "sha": registered.get("HEAD") if registered else None,
                "removed_at": time.time()}
        admin = None
        try:
            if registered:
                admin = Path(git.out(["rev-parse", "--absolute-git-dir"], source))
                common = Path(git.out(["rev-parse", "--path-format=absolute", "--git-common-dir"], source))
                if admin == common:
                    raise TrashError("the main checkout cannot be trashed")
                if admin.stat().st_dev != directory().stat().st_dev:
                    raise TrashUnavailable("Git metadata and trash are on different volumes; original kept")
                data["common"] = str(common)
                git.run(["update-ref", ref, data["sha"]], root)
                # The index is no longer in a registered checkout, so GC will
                # not see it. Protect every staged blob, even conflict stages.
                staged = git.out(["ls-files", "--stage", "-z"], source)
                records = []
                for i, record in enumerate(staged.split("\0")):
                    if not record:
                        continue
                    mode, oid, _stage = record.split("\t", 1)[0].split()
                    kind = "commit" if mode == "160000" else "tree" if mode == "040000" else "blob"
                    records.append(f"{mode} {kind} {oid}\t{i}\n")
                tree = git.run(["mktree", "--missing"], source, input="".join(records)).stdout.strip()
                git.run(["update-ref", f"refs/brindle-trash-index/{ident}", tree], root)
            # Measured once here, so retention never walks the saved checkouts.
            data["size"] = size_of(source) + (size_of(admin) if admin is not None else 0)
            _replace(dest / "entry.json", lambda out: out.write(json.dumps(data).encode()))
            current = source.stat()
            if (current.st_dev, current.st_ino) != (original.st_dev, original.st_ino):
                raise TrashError(f"worktree changed during removal: {source}")
            if registered and not force and git.dirty_files(source):
                raise TrashError(f"uncommitted changes at {source}")
            if registered and not any(w.get("HEAD") == data["sha"] and w.get("branch") == data["branch"]
                                      and Path(w["worktree"]).resolve() == source.resolve()
                                      and (force or "locked" not in w)
                                      for w in git.list_worktrees(root)):
                raise TrashError(f"worktree changed during removal: {source}")
            _move(source, dest / "tree")
            if admin is not None:
                try:
                    if os.path.lexists(source):
                        raise TrashError(f"worktree path was reused during removal: {source}")
                    # Moving this one registration never touches another checkout,
                    # including one created at the original path during removal.
                    _move(admin, dest / "admin")
                except BaseException:
                    if not os.path.lexists(source):
                        _move(dest / "tree", source)
                    raise
        except BaseException:
            if not (dest / "tree").exists():
                rmtree(dest)
                _unpin(root, ident)
            raise
    return ident


def _check_restored_registration(admin: Path, dest: Path, entry: dict, registered: list[dict]) -> None:
    if (admin / "gitdir").read_text().strip() != (dest / ".git").as_posix() or not any(
        Path(w["worktree"]).resolve() == dest.resolve() and w.get("HEAD") == entry["sha"]
        and w.get("branch") == entry["branch"] and "locked" in w for w in registered
    ):
        raise TrashError("restore registration changed during preparation")


def restore(ident: str) -> str:
    from brindle.disk import _replace

    with _locked():
        entry = next((e for e in entries() if e["id"] == ident), None)
        if entry is None:
            raise TrashError(f"unknown trash entry: {ident}")
        dest = Path(entry["path"])
        root, branch = entry["repo_root"], entry["branch"]
        if os.path.lexists(dest):
            raise TrashError(f"restore path already exists: {dest}")
        registered = git.list_worktrees(root)
        if any(Path(w["worktree"]).resolve() == dest.resolve() or
               (branch and w.get("branch") == branch) for w in registered):
            raise TrashError("restore branch or path is in use")
        if branch:
            tip = git.run(["rev-parse", "--verify", branch], root, check=False)
            if tip.returncode == 0 and tip.stdout.strip() != entry["sha"]:
                raise TrashError("restore branch has moved")
            if tip.returncode:
                git.run(["update-ref", branch, entry["sha"], "0" * len(entry["sha"])], root)
        folder = directory() / ident
        admin = None
        admin_created = False
        temporary_lock = False
        published = False
        dest.parent.mkdir(parents=True, exist_ok=True)
        try:
            # Keep the saved checkout untouched until its repaired copy has
            # been validated and published on the destination's volume.
            with tempfile.TemporaryDirectory(prefix=".brindle-restore-", dir=dest.parent) as staging:
                tree = Path(staging) / "tree"
                shutil.copytree(folder / "tree", tree, symlinks=True)
                if "common" in entry:
                    old_admin = (dest / (tree / ".git").read_text()[8:].strip()).resolve()
                    admin = Path(entry["common"]) / "worktrees" / f"trash-{ident}"
                    admin.parent.mkdir(parents=True, exist_ok=True)
                    # Prune must never see partial or unlocked administration
                    # pointing at the still-absent destination.
                    with tempfile.TemporaryDirectory(prefix=".brindle-admin-", dir=entry["common"]) as metadata:
                        prepared = Path(metadata) / "admin"
                        shutil.copytree(folder / "admin", prepared, symlinks=True)
                        temporary_lock = not (prepared / "locked").exists()
                        if temporary_lock:
                            _replace(prepared / "locked", lambda out: out.write(b"brindle restore in progress\n"))
                        # In git's own spelling: on Windows git takes a gitdir written with
                        # backslashes for a worktree named ...\.git.
                        _replace(prepared / "gitdir", lambda out: out.write(((dest / ".git").as_posix() + "\n").encode()))
                        _move(prepared, admin)
                        admin_created = True
                    _replace(tree / ".git", lambda out: out.write(f"gitdir: {admin}\n".encode()))
                    _repair_modules(tree, dest, old_admin, admin, tree)
                    git.run(["--git-dir", str(admin), "--work-tree", str(tree), "status", "--porcelain"], root)
                    _repair_modules(tree, dest, old_admin, admin, dest)
                # Re-read after copying, excluding only our own registration.
                registered = git.list_worktrees(root)
                if admin is not None:
                    _check_restored_registration(admin, dest, entry, registered)
                if any(branch and w.get("branch") == branch and Path(w["worktree"]).resolve() != dest.resolve()
                       for w in registered):
                    raise TrashError("restore branch is now in use")
                if branch and git.out(["rev-parse", "--verify", branch], root) != entry["sha"]:
                    raise TrashError("restore branch has moved")
                _move(tree, dest)
                published = True
                if admin is not None:
                    _check_restored_registration(admin, dest, entry, git.list_worktrees(root))
                    git.run(["status", "--porcelain"], dest)
                    if temporary_lock:
                        (admin / "locked").unlink()
        except BaseException:
            if admin_created and not published:
                rmtree(admin)
            raise
        rmtree(folder)
        _unpin(root, ident)
        return str(dest)


_DELETING = ".deleting"   # an entry renamed for deletion: nothing held it then, so it goes


def _occupied(folder: Path) -> bool:
    """Whether a process this user can see is in ``folder`` (a trash entry),
    read now (``procs.cwds``). Only positive evidence keeps an entry here:
    a process whose folder can't be read, or a process list that can't be
    read, doesn't, as before entries were looked at at all. On Windows the
    rename that comes first (``_delete``) is refused for a folder any
    process holds, whoever it is; elsewhere an entry was already checked
    when its worktree was removed (unless that was forced)."""
    from brindle import disk, procs

    try:
        found = procs.cwds()
    except OSError as e:
        log.info("brindle: can't see which processes are in the trash, so only Windows' own refusal keeps an "
                 "entry: %s", e)
        return False
    real = os.path.realpath(folder)
    pid = next((pid for pid, c in found.items() if disk._inside(os.path.realpath(c), real)), None)
    if pid is not None:
        log.info("brindle: kept trash entry %s: process %s is in it", folder.name, pid)
    return pid is not None


def _held(current: list[dict]) -> set[str]:
    """The ids of the entries in ``current`` that a process this user can
    see is in, from one look (``procs.cwds``); none when that can't be read,
    as in ``_occupied``. One Windows only refuses to rename isn't among
    them: that is known only once its rename is tried."""
    from brindle import disk, procs

    try:
        found = [os.path.realpath(c) for c in procs.cwds().values()]
    except OSError:
        return set()
    return {e["id"] for e in current
            if any(disk._inside(c, os.path.realpath(directory() / e["id"])) for c in found)}


def _delete(folder: Path, entry: dict | None) -> bool:
    """Delete trash entry ``folder`` (``entry`` its record, None for one
    renamed already). Renamed first, which Windows refuses while a process
    holds it or anything in it: such an entry is kept whole, for a later
    sweep, instead of half deleted. Whether it is out of the entries now."""
    doomed = folder if entry is None else folder.with_name(folder.name + _DELETING)
    if entry is not None:
        try:
            os.rename(folder, doomed)
        except OSError as e:
            log.info("brindle: kept trash entry %s: it can't be moved aside for deletion, so something may "
                     "hold it (%s)", folder.name, e)
            return False
        _unpin(entry["repo_root"], entry["id"])
    try:
        rmtree(doomed)
    except OSError as e:
        log.warning("brindle: deleting trash entry %s stopped part way (%s); the rest goes at a later sweep",
                    folder.name, e)
    return True


def retain(*, now: float | None = None, cap: int = SIZE_CAP, empty: bool = False) -> list[str]:
    """Delete the entries past ``RETENTION``, then the oldest while the
    trash is over ``cap`` (every one when ``empty``); the ids deleted. One a
    process is in (``_occupied``), or that can't be renamed (``_delete``),
    is kept, and the rest are still looked at; its size no longer counts
    toward ``cap``, as deleting the others can't free it, and every other
    entry, down to one trashed moments ago, would go for it. What a deletion
    stopped part way left (``_DELETING``) goes too."""
    removed = []
    now = time.time() if now is None else now
    with _locked():
        # Read once: put, restore and retention all hold this lock, so the
        # entries can't change under us. Oldest first, until under the cap.
        current = entries()
        total = sum(e["size"] for e in current)
        held: set[str] = set()
        if empty or total > cap or any(now - e["removed_at"] > RETENTION for e in current):   # one could go
            held = _held(current)   # out of the total from the start: a newer one would have older ones go for it
            total -= sum(e["size"] for e in current if e["id"] in held)
        for entry in current:
            if not (empty or now - entry["removed_at"] > RETENTION or total > cap):
                continue
            folder = directory() / entry["id"]
            kept = _occupied(folder) or not _delete(folder, entry)   # read afresh, right before it goes
            if entry["id"] not in held:
                total -= entry["size"]
            if not kept:
                removed.append(entry["id"])
        for left in directory().glob(f"*{_DELETING}"):
            if left.is_dir() and not left.is_symlink() and not _occupied(left):
                _delete(left, None)
    return removed


def empty() -> list[str]:
    return retain(empty=True)
