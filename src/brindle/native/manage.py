"""Report and remove the pinned llama.cpp downloads."""

from __future__ import annotations

import hashlib
import os
import stat
import subprocess
import tarfile
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from brindle import check_share, config, filelock, procs, safe_dir
from brindle.native import runtime, serve

_FILES = dict[Path, os.stat_result]
_NONBLOCK = getattr(os, "O_NONBLOCK", 0)


@contextmanager
def _folder(root: safe_dir.Dir, path: Path) -> Iterator[safe_dir.Dir]:
    with ExitStack() as stack:
        folder = root
        for part in path.parts:
            folder = stack.enter_context(folder.child(part))
        yield folder


def _info(root: safe_dir.Dir, path: Path) -> os.stat_result | None:
    try:
        with _folder(root, path.parent) as folder:
            return folder.lstat(path.name)
    except FileNotFoundError:
        return None


def _servers() -> list[int]:
    """The pids of the recorded llama-servers that run, or may: one whose birth
    can't be told counts."""
    found = []
    for host, (pid, birth) in serve._records(strict=True).items():
        if serve.is_llama(host) and procs.alive(pid):
            actual = procs.birth_of(pid, steady=True) if birth else None
            if actual is None or actual == birth:
                found.append(pid)
    return found


def _served(pids: list[int]) -> frozenset[str] | None:
    """The models whose downloads these servers were started on, by their own
    command lines: settings may have changed since. None when one can't be told."""
    served = set()
    for pid in pids:
        try:
            command = serve._command_line(pid)
        except (OSError, RuntimeError, subprocess.SubprocessError):
            return None
        if " --model " not in command:
            return None
        if f" --port {runtime.MODEL_PORTS[runtime.CUSTOM_MODEL]} " in command:
            served.add(runtime.CUSTOM_MODEL)
        for name, spec in runtime.MODELS.items():
            folder = runtime._model_dir(spec)
            if any(f"{path}{os.sep}" in command for path in (folder, folder.resolve())):
                served.add(name)
    return frozenset(served)


def _memory(pids: list[int]) -> int | None:
    """The resident bytes of these servers, the weights they loaded included."""
    if not pids:
        return 0
    processes = check_share.process_memory()
    if any(pid not in processes for pid in pids):
        return None
    return sum(processes[pid][2] for pid in pids)


def _model_dirs() -> dict[str, Path]:
    return {name: runtime._model_dir(spec).relative_to(runtime._root())
            for name, spec in runtime.MODELS.items()}


def _engine_members(root: safe_dir.Dir, archive: Path) -> tuple[list[tuple[Path, tarfile.TarInfo, bool]], os.stat_result | None]:
    info = _info(root, archive)
    if info is None or not stat.S_ISREG(info.st_mode):
        return [], None
    fd = root.open(archive.name, os.O_RDONLY | _NONBLOCK)
    with os.fdopen(fd, "rb") as source:
        if runtime._fingerprint(os.fstat(fd)) != runtime._fingerprint(info):
            raise OSError("Runtime archive changed")
        if hashlib.file_digest(source, "sha256").hexdigest() != runtime._ENGINE_SHA256:
            return [], None
        source.seek(0)
        with tarfile.open(fileobj=source, mode="r:gz") as bundle:
            members = [(Path(runtime._ENGINE_RELEASE) / member.name, member)
                       for member in bundle if (member.isfile() or member.issym() or member.islnk())
                       and not Path(member.name).is_absolute() and ".." not in Path(member.name).parts
                       and member.name not in ("", ".")]
            by_path = {path: member for path, member in members}
            matched = {path: _matches_engine_member(root, bundle, path, member)
                       for path, member in members}

            def verified(path: Path, trail: frozenset[Path] = frozenset()) -> bool:
                if path in trail or path not in by_path or not matched.get(path, False):
                    return False
                member = by_path[path]
                if member.issym():
                    target = _symlink_target(path, member.linkname)
                    return target is not None and verified(target, trail | {path})
                if member.islnk():
                    target = Path(runtime._ENGINE_RELEASE, *PurePosixPath(member.linkname).parts)
                    return verified(target, trail | {path})
                return member.isfile()

            checked = [(path, member, verified(path)) for path, member in members]
        if runtime._fingerprint(os.fstat(fd)) != runtime._fingerprint(info):
            raise OSError("Runtime archive changed")
        return checked, info


def _symlink_target(path: Path, linkname: str) -> Path | None:
    target = PurePosixPath(linkname)
    if target.is_absolute():
        return None
    parts = list(path.relative_to(runtime._ENGINE_RELEASE).parent.parts)
    for part in target.parts:
        if part in ("", "."):
            continue
        if part == "..":
            if not parts:
                return None
            parts.pop()
        else:
            parts.append(part)
    return Path(runtime._ENGINE_RELEASE, *parts)


def _matches_engine_member(root: safe_dir.Dir, bundle: tarfile.TarFile,
                           path: Path, member: tarfile.TarInfo) -> bool:
    """Only count an extracted path that still matches its pinned archive entry."""
    try:
        info = _info(root, path)
        if info is None:
            return False
        if member.issym():
            if not stat.S_ISLNK(info.st_mode):
                return False
            target = _symlink_target(path, member.linkname)
            if target is None:
                return False
            bundle.getmember(target.relative_to(runtime._ENGINE_RELEASE).as_posix())
            return os.readlink(runtime._root() / path) == member.linkname
        if member.islnk():
            target = Path(runtime._ENGINE_RELEASE) / member.linkname
            target_member = bundle.getmember(member.linkname)
            target_info = _info(root, target)
            if target_info is None or not stat.S_ISREG(target_info.st_mode) or not target_member.isfile():
                return False
            path_info = _info(root, path)
            return (path_info is not None and stat.S_ISREG(path_info.st_mode)
                    and (path_info.st_dev, path_info.st_ino) == (target_info.st_dev, target_info.st_ino))
        if not member.isfile() or not stat.S_ISREG(info.st_mode) or info.st_size != member.size:
            return False
        extracted = bundle.extractfile(member)
        if extracted is None:
            return False
        with extracted, _folder(root, path.parent) as folder:
            fd = folder.open(path.name, os.O_RDONLY | _NONBLOCK)
            with os.fdopen(fd, "rb") as installed:
                if runtime._fingerprint(os.fstat(fd)) != runtime._fingerprint(info):
                    raise OSError("Runtime file changed")
                return hashlib.file_digest(installed, "sha256").digest() == hashlib.file_digest(extracted, "sha256").digest()
    except (FileNotFoundError, KeyError):
        return False


def _inventory(root: safe_dir.Dir, models: dict[str, Path]) -> tuple[_FILES, bool, dict[str, bool]]:
    files: _FILES = {}

    def add(path: Path, *, link: bool = False) -> os.stat_result | None:
        info = _info(root, path)
        if info is not None and (stat.S_ISREG(info.st_mode) or (link and stat.S_ISLNK(info.st_mode))):
            files[path] = info
            return info
        return None

    def download(path: Path, digest: str) -> os.stat_result | None:
        add(path.with_name(f"{path.name}.{digest}.part"))
        add(path.with_name(f".{path.name}.verified"))
        return add(path)

    archive = Path(runtime._ENGINE_ARCHIVE)
    members, archive_info = _engine_members(root, archive)
    present = {}
    for path, member, valid in members:
        info = add(path, link=member.issym()) if valid else None
        present[path] = info is not None
    engine = all(present.values()) and any(
        path.name == "llama-server" and files[path].st_mode & 0o111 for path in present if present[path]
    )
    add(archive.with_name(f".{archive.name}.installed"))
    # Keep the archive until last. It identifies extracted files on a subsequent removal.
    installed = {}
    for name, folder in models.items():
        shards = runtime.MODELS[name].files
        sizes = [download(folder / shard.name, shard.sha256) for shard in shards]
        installed[name] = all(info is not None and info.st_size == shard.size
                              for info, shard in zip(sizes, shards))
    if archive_info is not None:
        with os.fdopen(root.open(archive.name, os.O_RDONLY | _NONBLOCK), "rb") as source:
            if runtime._fingerprint(os.fstat(source.fileno())) != runtime._fingerprint(archive_info):
                raise OSError("Runtime archive changed")
            files[archive] = archive_info
    add(archive.with_name(f"{archive.name}.{runtime._ENGINE_SHA256}.part"))
    add(archive.with_name(f".{archive.name}.verified"))
    return files, engine, installed


@contextmanager
def _root() -> Iterator[safe_dir.Dir | None]:
    path = runtime._root()
    with ExitStack() as stack:
        try:
            home = stack.enter_context(safe_dir.open_root(path.parent))
            root = stack.enter_context(home.child(path.name))
        except FileNotFoundError:
            root = None
        yield root


@contextmanager
def _locked(root: safe_dir.Dir) -> Iterator[dict[str, Path]]:
    with ExitStack() as stack:
        def lock(folder: safe_dir.Dir, name: str) -> None:
            fd = folder.open(name, os.O_CREAT | os.O_RDWR | _NONBLOCK, 0o600)  # mode-ok: private lock
            stack.callback(os.close, fd)
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise OSError("Invalid runtime lock")
            filelock.acquire(fd, blocking=False)

        lock(root, serve.llama_setup_lock().name)
        server_lock = serve._server_lock()
        with safe_dir.open_root(server_lock.parent) as home:
            lock(home, server_lock.name)
        lock(root, f"{runtime._ENGINE_RELEASE}.lock")
        models = {}
        for name, path in _model_dirs().items():
            try:
                with _folder(root, path) as folder:
                    lock(folder, ".install.lock")
            except FileNotFoundError:
                continue
            models[name] = path
        yield models


def _removable(files: _FILES) -> _FILES:
    user = config.user_settings()
    selected = set()
    identities = set()
    for key in ("local_runtime_model_path", "local_runtime_lora_path"):
        value = user.get(key)
        if isinstance(value, str):
            path = Path(value).expanduser()
            if path.is_absolute():
                selected.add(Path(os.path.abspath(path)))
                path = path.resolve()
                selected.add(path)
                try:
                    info = path.stat()
                except FileNotFoundError:
                    continue
                identities.add((info.st_dev, info.st_ino))
    base = runtime._root().parent.resolve() / runtime._root().name
    return {path: info for path, info in files.items()
            if base / path not in selected and (info.st_dev, info.st_ino) not in identities}


def _verified_downloads(root: safe_dir.Dir, models: dict[str, Path], files: _FILES) -> _FILES:
    """A user can put their own weights at a pinned path without configuring it."""
    downloads = files.copy()
    for name, folder in models.items():
        for shard in runtime.MODELS[name].files:
            path = folder / shard.name
            info = downloads.get(path)
            if info is None:
                continue
            if info.st_size != shard.size:
                del downloads[path]
                continue
            with _folder(root, folder) as directory:
                with os.fdopen(directory.open(shard.name, os.O_RDONLY | _NONBLOCK), "rb") as source:
                    if runtime._fingerprint(os.fstat(source.fileno())) != runtime._fingerprint(info):
                        raise OSError("Runtime file changed")
                    if hashlib.file_digest(source, "sha256").hexdigest() != shard.sha256:
                        del downloads[path]
    return downloads


class RuntimeFilesError(Exception):
    """Why the downloads couldn't be read or removed. ``code``: unreadable, busy,
    running, changed or incomplete (some files may be gone: read the inventory again)."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


_FAILURES = (OSError, ValueError, RuntimeError, subprocess.SubprocessError, tarfile.TarError)


def _size(files: _FILES) -> int:
    return sum(info.st_size for info in files.values())


def _only(files: _FILES, model: str | None) -> _FILES:
    """The files of one model's download; all of them, the engine's too, for None."""
    if model is None:
        return files
    folder = _model_dirs()[model]
    return {path: info for path, info in files.items() if path.is_relative_to(folder)}


@dataclass(frozen=True)
class Inventory:
    files: _FILES
    engine: bool
    models: dict[str, bool]
    running: bool               # the llama-server brindle recorded starting
    in_use: frozenset[str] | None = frozenset()     # the models it runs on; None: can't be told
    memory: int | None = 0      # resident bytes of what runs; None: can't be told

    @property
    def size(self) -> int:
        return _size(self.files)

    def model_size(self, name: str) -> int:
        """Bytes on disk for one model, an unfinished download included."""
        return _size(_only(self.files, name))


def inventory() -> Inventory:
    """What is downloaded and whether the recorded server runs. Raises RuntimeFilesError."""
    try:
        with _root() as root:
            if root is None:
                files, engine, models = {}, False, dict.fromkeys(runtime.MODELS, False)
            else:
                files, engine, models = _inventory(root, _model_dirs())
        servers = _servers()
        return Inventory(files, engine, models, bool(servers), _served(servers), _memory(servers))
    except _FAILURES:
        raise RuntimeFilesError("unreadable", "Could not read local runtime status.") from None


def status(say: Callable[[str], None] = print) -> bool:
    """Print managed file presence, logical bytes and the recorded server state."""
    try:
        found = inventory()
    except RuntimeFilesError as e:
        say(str(e))
        return False
    say(f"llama.cpp engine: {'installed' if found.engine else 'missing or incomplete'}")
    for name, installed in found.models.items():
        say(f"{name}: {'installed' if installed else 'missing or incomplete'}")
    say(f"Managed runtime files: {runtime._display_size(found.size)}")
    say(f"Brindle llama-server: {'running' if found.running else 'stopped'}")
    return True


@dataclass(frozen=True)
class Removal:
    """The verified downloads a person is asked about, as they were when asked."""
    files: _FILES
    candidates: _FILES          # ``files`` and what looked like a download but isn't one
    model: str | None = None    # only this model's download; None: everything

    @property
    def size(self) -> int:
        return _size(self.files)


@contextmanager
def _stopped(failure: RuntimeFilesError,
             model: str | None) -> Iterator[tuple[safe_dir.Dir | None, dict[str, Path]]]:
    """The runtime folder with every lock held and no server running (for one
    ``model``: none that runs on it, or may). Any other error inside is ``failure``."""
    try:
        with _root() as root, ExitStack() as stack:
            models = {} if root is None else stack.enter_context(_locked(root))
            if root is not None and (servers := _servers()):
                served = _served(servers)
                if model is None or served is None or model in served:
                    raise RuntimeFilesError("running", "Stop the Brindle llama-server before removing its downloads.")
            yield root, models
    except BlockingIOError:
        raise RuntimeFilesError("busy", "The local runtime is busy.") from None
    except _FAILURES:
        raise failure from None


def plan_removal(model: str | None = None) -> Removal:
    """The downloads :func:`apply_removal` would delete: all of them, or only
    ``model``'s. Raises RuntimeFilesError."""
    with _stopped(RuntimeFilesError("unreadable", "Could not inspect the local runtime downloads safely."),
                  model) as (root, models):
        if root is None:
            return Removal({}, {}, model)
        candidates = _only(_removable(_inventory(root, models)[0]), model)
        return Removal(_verified_downloads(root, models, candidates), candidates, model)


def apply_removal(plan: Removal) -> None:
    """Delete exactly what ``plan`` names, if nothing changed since it was made and
    no server runs on it. Raises RuntimeFilesError."""
    with _stopped(RuntimeFilesError("incomplete", "Could not finish removing the local runtime downloads."),
                  plan.model) as (root, models):
        current = {} if root is None else _only(_removable(_inventory(root, models)[0]), plan.model)
        if root is None or {p: runtime._fingerprint(s) for p, s in current.items()} != {
            p: runtime._fingerprint(s) for p, s in plan.candidates.items()
        }:
            raise RuntimeFilesError("changed", "Local runtime files changed during confirmation.")
        for path, info in plan.files.items():
            with _folder(root, path.parent) as folder:
                if runtime._fingerprint(folder.lstat(path.name)) != runtime._fingerprint(info):
                    raise OSError("Runtime file changed")
                folder.unlink(path.name)


def remove(say: Callable[[str], None], confirm: Callable[[str], bool]) -> bool:
    """Remove confirmed downloads. Return False on cancellation, contention or failure."""
    try:
        plan = plan_removal()
        if not plan.files:
            say("No local runtime downloads to remove.")
            return True
        if not confirm(f"Remove {runtime._display_size(plan.size)} of Brindle runtime downloads?"):
            return False
        apply_removal(plan)
    except RuntimeFilesError as e:
        say(str(e))
        return False
    say("Removed Brindle runtime downloads.")
    return True
