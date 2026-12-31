"""Brindle's pinned llama.cpp build, verified downloads and user-selected files."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import platform
import re
import shutil
import stat
import sys
import tarfile
import time
import urllib.error
import urllib.request
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from brindle import filelock, private_file

log = logging.getLogger(__name__)

PORT = 11535  # llama-server, loopback only
PREFERRED_MODEL = "qwen3.8-27b"
PICK_ID = "local-brindle"
DEVELOPER_PROFILE = "dev.qwen3.8-27b"
REVIEWER_PROFILE = "review.qwen3.8-27b"
SMALL_MODEL = "qwen3.5-4b"
SMALL_PICK_ID = "local-brindle-4b"
LARGE_MODEL = "qwen4-35b"
LARGE_PICK_ID = "local-brindle-35b"
CUSTOM_MODEL = "custom-gguf"
CUSTOM_PICK_ID = "local-brindle-custom"
MODEL_PORTS = {PREFERRED_MODEL: PORT, SMALL_MODEL: PORT + 1, LARGE_MODEL: PORT + 2, CUSTOM_MODEL: PORT + 3}
REVIEW_PROFILES = frozenset((REVIEWER_PROFILE, f"review.{SMALL_MODEL}", f"review.{CUSTOM_MODEL}"))
PROFILES = frozenset(f"dev.{model}" for model in MODEL_PORTS) | REVIEW_PROFILES
_ENGINE_RELEASE = "b13368"
_ENGINE_ARCHIVE = f"llama-{_ENGINE_RELEASE}-bin-macos-arm64.tar.gz"
_ENGINE_URL = f"https://github.com/ggml-org/llama.cpp/releases/download/{_ENGINE_RELEASE}/{_ENGINE_ARCHIVE}"
_ENGINE_SHA256 = "615d610946ca893197d29d6fe4fced29db4a65aafc06c6883617902cdf8b066c"
_CHUNK_SIZE = 1024 * 1024
_NETWORK_TIMEOUT = 60
_EXTRA_FLAGS = {
    "threads": 1,
    "threads-batch": 1,
    "batch-size": 1,
    "ubatch-size": 1,
    "n-gpu-layers": 0,
}


@dataclass(frozen=True)
class ModelFile:
    name: str
    sha256: str
    size: int  # bytes


@dataclass(frozen=True)
class ModelSpec:
    name: str                       # "qwen3.8-27b"
    repo: str                       # Hugging Face repo
    revision: str                   # pinned commit
    files: tuple[ModelFile, ...]    # the first is what llama-server is given
    min_memory_gb: float

    @property
    def size(self) -> int:
        return sum(f.size for f in self.files)


MODELS: dict[str, ModelSpec] = {
    SMALL_MODEL: ModelSpec(
        SMALL_MODEL, "ggml-org/Qwen3.5-4B-GGUF",
        "8d43d974efc48399cb58957ad49c8b26bf5a109c",
        (ModelFile(
            "Qwen3.5-4B-Q4_K_M.gguf",
            "217002fa8008ef4fc6d548353a3aebef055a96e6ff8e0e2c0953ef8254a89c14",
            3_032_091_584,
        ),),
        16,
    ),
    "qwen3.8-27b": ModelSpec(
        "qwen3.8-27b", "ggml-org/Qwen3.8-27B-GGUF",
        "04022f64f79dd60cc01a1916a0021683f6bf5a06",
        (ModelFile(
            "Qwen3.8-27B-Q4_K_M.gguf",
            "53c76c79094c8f908c185c12a7b341454be014f18bf43f140c4589890657c8cb",
            19_403_678_976,
        ),),
        32,
    ),
    LARGE_MODEL: ModelSpec(
        LARGE_MODEL, "ggml-org/Qwen4-35B-A3B-GGUF",
        "06c1bf24df22f0045948928730f4ac8169a81f30",
        (
            ModelFile(
                "Qwen4-35B-A3B-Q4_K_M-00001-of-00003.gguf",
                "3541f3a49fa532033534566924d059f408365636fb0bb7e43743e3a1868e972c",
                10_948_032,
            ),
            ModelFile(
                "Qwen4-35B-A3B-Q4_K_M-00002-of-00003.gguf",
                "5adee87dac6970b651dae0221d822f8ffbe99f3dbd49b9f654c750ae091a0634",
                27_989_660_224,
            ),
            ModelFile(
                "Qwen4-35B-A3B-Q4_K_M-00003-of-00003.gguf",
                "70d8ede707bb6c36bdd91c3d728b76378e61a991177cdcc7b65bee70dde5f5e7",
                4_897_230_240,
            ),
        ),
        48,
    ),
}


def best_model(memory_gb: float) -> ModelSpec | None:
    return max((spec for spec in MODELS.values() if spec.min_memory_gb <= memory_gb),
               key=lambda spec: (spec.name == PREFERRED_MODEL, spec.min_memory_gb), default=None)


def setup_model(memory_gb: float, name: str | None = None) -> ModelSpec | None:
    """Choose an explicit model, or the default for this machine's setup."""
    from brindle.config import user_settings

    if name in (None, CUSTOM_MODEL):
        user = user_settings()
        if user.get("local_runtime_model_path") is not None:
            return ModelSpec(CUSTOM_MODEL, "", "", (), 0)
    if name is None:
        return best_model(memory_gb)
    spec = MODELS.get(name)
    return spec if spec is not None and spec.min_memory_gb <= memory_gb else None


@dataclass(frozen=True)
class Selection:
    alias: str
    weights: Path | None
    lora: Path | None
    extra: tuple[str, ...]
    size: int | None
    file_id: str | None = None

    @property
    def unverified(self) -> bool:
        return self.weights is not None or self.lora is not None


def _resolved_file(value: str | Path) -> Path:
    path = Path(value).expanduser()
    if not path.is_absolute():
        raise ValueError("Choose a file by absolute path")
    return path.resolve(strict=True)


def _custom_file(value: object, setting: str) -> tuple[Path | None, os.stat_result | None]:
    if value is None:
        return None, None
    try:
        if not isinstance(value, str):
            raise ValueError
        path = _resolved_file(value)
        info = path.stat()
        if (path.suffix.lower() != ".gguf" or not stat.S_ISREG(info.st_mode) or info.st_size <= 0
                or re.search(r"-\d{5}-of-\d{5}\.gguf$", path.name, re.IGNORECASE)):
            raise ValueError
    except (OSError, ValueError, RuntimeError):
        raise ValueError(f"{setting} must name an existing, nonempty, single-file GGUF by absolute path") from None
    return path, info


def selection(model: str, user: dict | None = None) -> Selection:
    """Resolve the user's launch choice and identify exactly what the server should serve.
    ``user``: settings to check before they are saved, in place of the saved ones."""
    from brindle.config import user_settings

    if user is None:
        user = user_settings()
    weights, weights_info = _custom_file(
        user.get("local_runtime_model_path") if model == CUSTOM_MODEL else None, "local_runtime_model_path")
    if model == CUSTOM_MODEL and weights is None:
        raise ValueError("Choose a GGUF file for the custom local model")
    lora, lora_info = _custom_file(
        user.get("local_runtime_lora_path") if model == CUSTOM_MODEL or
        user.get("local_runtime_model_path") is None else None,
        "local_runtime_lora_path")
    extra = user.get("local_runtime_extra")
    if extra is None:
        extra = {}
    if not isinstance(extra, dict):
        raise ValueError("local_runtime_extra must be an object of supported llama-server settings")
    args = []
    for flag, minimum in _EXTRA_FLAGS.items():
        if flag in extra:
            value = extra[flag]
            if type(value) is not int or not minimum <= value <= 2**31 - 1:
                raise ValueError(f"local_runtime_extra has an invalid integer value for {flag}")
            args.extend((f"--{flag}", str(value)))
    if extra.keys() - _EXTRA_FLAGS.keys():
        raise ValueError("local_runtime_extra contains an unsupported llama-server setting")

    spec = MODELS.get(model)
    size = weights_info.st_size if weights_info else (spec.size if spec else None)
    if size is not None and lora_info is not None:
        size += lora_info.st_size
    alias = model
    if weights is not None or lora is not None or args:
        # Include filesystem identity so replacement at the same path invalidates reuse.
        identity = json.dumps([model, str(weights), _fingerprint(weights_info) if weights_info else None,
                               str(lora), _fingerprint(lora_info) if lora_info else None, args])
        alias = "brindle-" + hashlib.sha256(identity.encode()).hexdigest()
    file_id = model_file_id(weights) if weights else None
    if weights:
        try:
            current = weights.lstat()
        except (FileNotFoundError, NotADirectoryError):
            raise ValueError("The selected model changed") from None
        if _fingerprint(current) != _fingerprint(weights_info):
            raise ValueError("The selected model changed")
    return Selection(alias, weights, lora, tuple(args), size, file_id)


def supported() -> bool:
    return platform.system() == "Darwin" and platform.machine() == "arm64"


def active_profiles(repo_root: str | None) -> frozenset[str]:
    """Profiles for the models configured on the managed servers. None while the
    settings can't be read: listing profiles must still work."""
    try:
        return _configured_profiles(repo_root)
    except (OSError, ValueError):
        return frozenset()


def _configured_profiles(repo_root: str | None) -> frozenset[str]:
    from brindle.config import load_repo_config, user_config_path, user_settings
    from brindle.local_setup import machine_memory_gb
    from brindle.worker_models import RUNTIME, TIERS, find

    if not supported():
        return frozenset()
    cfg = load_repo_config(repo_root or ".", user_only=repo_root is None)
    if not cfg.local_models or cfg.local_runtime is False:
        return frozenset()
    user = user_settings()
    sources = ("DEFAULT_ROUTING", str(user_config_path()))
    models = set()
    for tier in TIERS:
        if cfg.routing_sources[tier] in sources:
            pick = find(user.get(f"routing_{tier}"))
            if (pick is not None and pick.how == RUNTIME and tier in pick.tiers
                    and (pick.model != CUSTOM_MODEL or user.get("local_runtime_model_path") is not None)):
                models.add(pick.model)
    if cfg.review_profile in REVIEW_PROFILES:
        models.add(cfg.review_profile.removeprefix("review."))
    if not models and cfg.local_runtime is True:
        spec = setup_model(machine_memory_gb())
        if spec is not None:
            models.add(spec.name)
    return PROFILES & {f"{role}.{model}" for model in models for role in ("dev", "review")}


def _require_platform() -> None:
    if not supported():
        raise RuntimeError("The local runtime requires macOS on Apple Silicon")


def _root() -> Path:
    from brindle.config import brindle_home

    return brindle_home() / "runtime"


def _model_dir(spec: ModelSpec) -> Path:
    return _root() / "models" / spec.name / spec.revision


def _fingerprint(info: os.stat_result) -> list[int]:
    return [info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns]


def _read_record(path: Path):  # posix-only: managed runtime verification runs on Apple Silicon macOS
    try:
        if not stat.S_ISREG(path.lstat().st_mode):
            return None
        with os.fdopen(private_file.open_no_link(path, os.O_RDONLY), encoding="utf-8") as source:
            info = os.fstat(source.fileno())
            if info.st_uid == os.getuid() and not info.st_mode & 0o077:
                return json.load(source)
    except (OSError, ValueError, RecursionError):
        pass
    return None


def _write_record(path: Path, record: dict) -> None:
    try:
        private_file.write_text(path, json.dumps(record))
    except OSError:
        pass  # Verification still succeeded. The next lookup can hash again.


def _matches(path: Path, sha256: str, size: int | None = None, *, cached: bool = False) -> bool:
    try:
        if path.is_symlink() or not path.is_file():
            return False
        with os.fdopen(private_file.open_no_link(path, os.O_RDONLY), "rb") as source:
            before = os.fstat(source.fileno())
            if not stat.S_ISREG(before.st_mode) or (size is not None and before.st_size != size):
                return False
            record = {"sha256": sha256, "file": _fingerprint(before)}
            if cached:
                record_path = path.with_name(f".{path.name}.verified")
                if _read_record(record_path) == record and _fingerprint(path.lstat()) == record["file"]:
                    return True
            digest = hashlib.file_digest(source, "sha256").hexdigest()
            if digest != sha256 or _fingerprint(path.lstat()) != record["file"]:
                return False
            if cached:
                _write_record(record_path, record)
            return True
    except OSError:
        return False


def _display_size(size: int) -> str:
    for unit, scale in (("GB", 10**9), ("MB", 10**6), ("KB", 10**3)):
        if size >= scale:
            return f"{size / scale:.1f} {unit}"
    return f"{size} B"


@dataclass(frozen=True)
class Progress:
    """Where setup is, for a caller that draws it. ``total`` is None when the size
    is unknown or the phase isn't a download. ``install`` and ``launch`` are
    reported before what they name is done: a caller can still stop it there."""
    phase: str                  # prepare | download | verify | install | launch
    file: str | None = None
    received: int = 0           # bytes of ``file`` on disk, a resumed part included
    total: int | None = None


OnProgress = Callable[[Progress], None]
_PROGRESS_SECONDS = 0.5


class DownloadError(RuntimeError):
    """A download that stopped. ``cause``: interrupted (the part is kept), checksum
    (the part is discarded), disk_full or airgap, with the bytes ``free`` and ``needed``."""

    def __init__(self, message: str, cause: str, *, free: int | None = None, needed: int | None = None):
        super().__init__(message)
        self.cause, self.free, self.needed = cause, free, needed


def _unreported(progress: Progress) -> None:
    pass


def _held(part: Path) -> int:
    try:
        return part.stat().st_size
    except FileNotFoundError:
        return 0


def _require_free(folder: Path, needed: int, what: str) -> None:
    from brindle import disk

    if needed > 0 and needed > (free := disk.free_bytes(folder)):
        raise DownloadError(f"Not enough free disk space for {what}: {_display_size(needed)} to download, "
                            f"{_display_size(free)} free", "disk_full", free=free, needed=needed)


def _require_room(part: Path, total: int, name: str) -> None:
    """Room for the rest of a file of ``total`` bytes, what ``part`` holds counted:
    it is appended to, or emptied first."""
    _require_free(part.parent, total - _held(part), name)


def _receive(url: str, part: Path, offset: int, size: int | None, say: Callable[[str], None],
             name: str, progress: OnProgress = _unreported) -> None:
    headers = {"Range": f"bytes={offset}-"} if offset else {}
    request = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(request, timeout=_NETWORK_TIMEOUT) as response:
        expected = size
        if response.status == 206 and offset:
            span = re.fullmatch(r"bytes (\d+)-(\d+)/(\d+)", response.headers.get("Content-Range", ""))
            if span is None:
                raise RuntimeError(f"Invalid download range for {part.name}")
            start, end, total = map(int, span.groups())
            if start != offset or end != total - 1 or end < start or (size is not None and total != size):
                raise RuntimeError(f"Unexpected download range for {part.name}")
            expected = total
        elif response.status == 200:
            offset = 0
            length = response.headers.get("Content-Length")
            if expected is None and length is not None:
                expected = int(length)
        else:
            raise RuntimeError(f"Unexpected download status for {part.name}")

        if expected is None:    # no room can be checked for a transfer with no end
            raise RuntimeError(f"Unknown download size for {name}")
        _require_room(part, expected, name)
        progress(Progress("download", name, offset, expected))     # before the part is written over
        flags = os.O_WRONLY | os.O_CREAT
        if offset:
            flags |= os.O_APPEND
        with os.fdopen(private_file.open_no_link(part, flags), "wb") as dest:
            if not offset:
                dest.truncate(0)
            received = offset
            last_report = last_progress = time.monotonic()
            while chunk := response.read(_CHUNK_SIZE):
                received += len(chunk)
                if received > expected:
                    raise RuntimeError(f"Oversized download for {part.name}")
                dest.write(chunk)
                now = time.monotonic()
                if now - last_progress >= _PROGRESS_SECONDS:
                    progress(Progress("download", name, received, expected))
                    last_progress = now
                if now - last_report >= 2 and received != expected:
                    shown = (f"{received * 100 // expected}% ({_display_size(received)} / "
                             f"{_display_size(expected)})")
                    say(f"Downloading {name}: {shown}")
                    last_report = now
        if received != expected:
            raise DownloadError(f"Incomplete download for {part.name}", "interrupted")
        progress(Progress("download", name, received, expected))
        say(f"Downloading {name}: 100% ({_display_size(received)})")


def _download(url: str, dest: Path, sha256: str, say: Callable[[str], None],
              size: int | None = None, progress: OnProgress = _unreported) -> None:
    # The caller holds the install lock for this destination and its resumable file.
    part = dest.with_name(f"{dest.name}.{sha256}.part")
    if dest.exists() or part.exists():
        progress(Progress("verify", dest.name))     # hashing what an earlier setup left can take a while
    if _matches(dest, sha256, size, cached=True):
        progress(Progress("install", dest.name))
        return
    if _matches(part, sha256, size):
        progress(Progress("install", dest.name))
        private_file.replace(part, dest)
        return
    from brindle import airgap

    try:
        airgap.guard(url, f"runtime download for {dest.name}")
    except airgap.AirGapError as exc:
        raise DownloadError(str(exc), "airgap") from None
    offset = part.stat().st_size if part.exists() else 0
    stale = size is not None and offset >= size
    offset = 0 if stale else offset
    progress(Progress("download", dest.name, offset, size))     # before a stale part is discarded
    if stale:
        part.unlink(missing_ok=True)
    say(f"Downloading {dest.name}")
    try:
        try:
            _receive(url, part, offset, size, say, dest.name, progress)
        except urllib.error.HTTPError as exc:
            if exc.code != 416 or not offset:
                raise
            exc.close()
            progress(Progress("download", dest.name, 0, size))     # before the part is discarded
            part.unlink()
            _receive(url, part, 0, size, say, dest.name, progress)
    except urllib.error.URLError:
        raise DownloadError(f"Download failed for {dest.name}", "interrupted") from None

    progress(Progress("verify", dest.name))
    verified = _matches(part, sha256, size)
    progress(Progress("install", dest.name))    # the last chance to stop, whichever way it went
    if not verified:
        part.unlink()
        raise DownloadError(f"Checksum mismatch for {dest.name}", "checksum")
    private_file.replace(part, dest)


def _engine_filter(member: tarfile.TarInfo, folder: str) -> tarfile.TarInfo | None:
    if Path(member.name).is_absolute() or ".." in Path(member.name).parts:
        raise tarfile.OutsideDestinationError(member, member.name)
    return tarfile.data_filter(member, folder)


def _installed_engine(archive: Path, folder: Path) -> Path | None:
    if not folder.is_dir() or folder.is_symlink():
        return None
    record_path = archive.with_name(f".{archive.name}.installed")

    def unchanged(files: dict, root: Path) -> bool:
        return all((folder / name).resolve().is_relative_to(root)
                   and _fingerprint((folder / name).lstat()) == info for name, info in files.items())

    try:
        archive_file = _fingerprint(archive.lstat())
        root = folder.resolve()
        record = _read_record(record_path)
        if isinstance(record, dict) and record.get("archive") == [_ENGINE_SHA256, archive_file]:
            files, name = record.get("files"), record.get("binary")
            if (isinstance(files, dict) and isinstance(name, str) and name in files
                    and unchanged(files, root) and os.access(folder / name, os.X_OK)
                    and archive_file == _fingerprint(archive.lstat())):
                return folder / name
    except (OSError, ValueError, RuntimeError):
        pass

    binary = None
    verified_files = set()
    files = {}
    try:
        archive_file = _fingerprint(archive.lstat())
        if not _matches(archive, _ENGINE_SHA256, cached=True):
            return None
        root = folder.resolve()
        with (os.fdopen(private_file.open_no_link(archive, os.O_RDONLY), "rb") as archive_source,
              tarfile.open(fileobj=archive_source, mode="r:gz") as bundle):
            if _fingerprint(os.fstat(archive_source.fileno())) != archive_file:
                return None
            for member in bundle:
                path = folder / member.name
                if not path.resolve().is_relative_to(root):
                    return None
                # The staging directory itself is renamed when installed.
                if path != folder:
                    files[path.relative_to(folder).as_posix()] = _fingerprint(path.lstat())
                if member.issym():
                    if not path.is_symlink() or os.readlink(path) != member.linkname:
                        return None
                elif member.isfile() or member.islnk():
                    source = bundle.extractfile(member)
                    if source is None:
                        return None
                    with source:
                        digest = hashlib.file_digest(source, "sha256").hexdigest()
                    if not _matches(path, digest):
                        return None
                    verified_files.add(path.resolve())
                elif not member.isdir() or not path.is_dir():
                    return None
                if path.name == "llama-server":
                    binary = path
        if (binary is not None and binary.resolve() in verified_files and os.access(binary, os.X_OK)
                and unchanged(files, root) and archive_file == _fingerprint(archive.lstat())):
            _write_record(record_path, {"archive": [_ENGINE_SHA256, archive_file], "files": files,
                                        "binary": binary.relative_to(folder).as_posix()})
            return binary
    except (OSError, tarfile.TarError, RuntimeError):
        return None
    return None


def engine_path() -> Path | None:
    """The verified ``llama-server`` binary, or None."""
    if not supported():
        return None
    root = _root()
    return _installed_engine(root / _ENGINE_ARCHIVE, root / _ENGINE_RELEASE)


def hash_model_file(path: Path, progress: OnProgress | None = None) -> tuple[str, list[int]]:
    """Read a resolved regular file and return its digest and opening fingerprint."""
    if not stat.S_ISREG(path.lstat().st_mode):
        raise ValueError("Choose a regular model file")
    digest = hashlib.sha256()
    with os.fdopen(private_file.open_no_link(path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0)), "rb") as source:
        before = os.fstat(source.fileno())
        if not stat.S_ISREG(before.st_mode):
            raise ValueError("Choose a regular model file")
        last = 0.0
        while chunk := source.read(1024 * 1024):
            digest.update(chunk)
            now = time.monotonic()
            if progress and now - last >= _PROGRESS_SECONDS:
                progress(Progress("verify", path.name, source.tell(), before.st_size))
                last = now
        if progress:
            progress(Progress("verify", path.name, source.tell(), before.st_size))
    return digest.hexdigest(), _fingerprint(before)


@contextmanager
def model_hash_priority():
    """Give the verifier's hash background CPU and I/O priority on macOS."""
    if sys.platform != "darwin":
        yield
        return
    import ctypes

    libc = ctypes.CDLL(None)
    original = libc.qos_class_self() or 0x15  # QOS_CLASS_DEFAULT for an unspecified thread.
    libc.pthread_set_qos_class_self_np(0x09, 0)  # QOS_CLASS_BACKGROUND
    try:
        yield
    finally:
        libc.pthread_set_qos_class_self_np(original, 0)


def model_fingerprint(path: Path) -> list[int] | None:
    try:
        info = path.lstat()
    except OSError:
        return None
    return _fingerprint(info) if stat.S_ISREG(info.st_mode) else None


def _model_identity_path() -> Path:
    return _root() / "custom-gguf.json"


def reconcile_model_identity(path: Path, fingerprint: list[int] | None, digest: str | None) -> bool:
    """Publish a stable verification result without overwriting another selection's identity."""
    record_path = _model_identity_path()
    with filelock.locked(record_path.with_suffix(".lock")):
        if model_fingerprint(path) != fingerprint:
            return False
        record = _read_record(record_path)
        if isinstance(record, dict) and record.get("path") == str(path):
            verified = {} if digest is None else {"path": str(path), "fingerprint": fingerprint, "sha256": digest}
            if verified == record:
                return True
            if digest is not None and digest == record.get("sha256"):
                _write_record(record_path, verified)
            else:
                try:
                    private_file.write_text(record_path, json.dumps(verified))
                except OSError:
                    try:
                        record_path.unlink(missing_ok=True)
                    except OSError:
                        # With no separate revocation record, the old approval remains on disk.
                        # The verifier hashes a relaunched server's file on its first sweep.
                        log.warning("Could not update or remove the invalid custom model identity record")
    return True


def register_model_file(path: Path, progress: OnProgress | None = None, *,
                        commit: Callable[[Callable[[], None]], None] | None = None) -> str:
    """Hash the person's own GGUF at ``path`` and record its sha256 with the file's
    fingerprint, so :func:`model_file_id` can name it; returns that id. Reads the
    file only: no grant is needed to identify it. A settings caller can wrap
    the record write to recheck its selection under the settings writer lock."""
    _require_platform()
    configured = path
    path = _resolved_file(path)
    digest, fingerprint = hash_model_file(path, progress)
    private_file.make_dir(_root())
    if progress:
        progress(Progress("install", path.name))

    def write() -> None:
        record_path = _model_identity_path()
        with filelock.locked(record_path.with_suffix(".lock")):
            try:
                unchanged = _resolved_file(configured) == path and model_fingerprint(path) == fingerprint
            except (OSError, ValueError, RuntimeError):
                unchanged = False
            if not unchanged:
                raise ValueError("The model changed while it was being identified")
            _write_record(record_path, {"path": str(path), "fingerprint": fingerprint, "sha256": digest})

    if commit is None:
        write()
    else:
        commit(write)
    file_id = "gguf-" + digest
    if model_file_id(configured) != file_id:
        raise OSError("Could not record the model's identity")
    return file_id


def model_file_id(path: Path) -> str | None:
    """The stable id an org admin allows the person's own GGUF by: ``gguf-`` and
    its sha256, from :func:`register_model_file`'s record while the file's
    fingerprint still matches it; None otherwise (never a hash of the whole
    file on a policy check)."""
    if not supported():
        return None
    try:
        path = _resolved_file(path)
    except (OSError, ValueError, RuntimeError):
        return None
    record = _read_record(_model_identity_path())
    if not isinstance(record, dict) or record.get("path") != str(path):
        return None
    digest = record.get("sha256")
    try:
        info = path.lstat()
    except OSError:
        return None
    if (stat.S_ISREG(info.st_mode) and record.get("fingerprint") == _fingerprint(info)
            and isinstance(digest, str) and re.fullmatch("[0-9a-f]{64}", digest)):
        return "gguf-" + digest
    return None


def model_path(name: str) -> Path | None:
    """The verified first file of model ``name``, or None."""
    spec = MODELS.get(name)
    if spec is None or not supported():
        return None
    folder = _model_dir(spec)
    if all(_matches(folder / item.name, item.sha256, item.size, cached=True) for item in spec.files):
        return folder / spec.files[0].name
    return None


def ensure_engine(say: Callable[[str], None] = print, progress: OnProgress = _unreported) -> Path:
    """Download and verify the pinned engine if needed. Raises on failure."""
    _require_platform()
    if not hasattr(tarfile, "data_filter"):
        raise RuntimeError("Installing the local runtime requires Python with tar extraction filters")
    root = _root()
    private_file.make_dir(root)
    archive = root / _ENGINE_ARCHIVE
    folder = root / _ENGINE_RELEASE
    with filelock.locked(root / f"{_ENGINE_RELEASE}.lock"):
        binary = _installed_engine(archive, folder)
        if binary is not None:
            return binary
        _download(_ENGINE_URL, archive, _ENGINE_SHA256, say, progress=progress)
        progress(Progress("install", archive.name))
        staging = Path(private_file.make_temp_dir(root, prefix=f".{_ENGINE_RELEASE}-"))
        try:
            with tarfile.open(archive, "r:gz") as bundle:
                bundle.extractall(staging, filter=_engine_filter)
            binary = _installed_engine(archive, staging)
            if binary is None:
                raise RuntimeError("The runtime archive did not install a usable llama-server")
            if folder.is_symlink() or folder.is_file():
                folder.unlink()
            elif folder.is_dir():
                shutil.rmtree(folder)
            private_file.replace(staging, folder)
        finally:
            if staging.exists():
                shutil.rmtree(staging)
        return folder / binary.relative_to(staging)


def _missing(path: Path, item: ModelFile) -> int:
    """Bytes the disk still has to take for ``item``: none once verified, else what
    its part doesn't hold already."""
    if _matches(path, item.sha256, item.size, cached=True):
        return 0
    return max(0, item.size - _held(path.with_name(f"{path.name}.{item.sha256}.part")))


def ensure_model(name: str, say: Callable[[str], None] = print, progress: OnProgress = _unreported,
                 *, check: Callable[[], object] | None = None) -> Path:
    """Download (resuming) and verify model ``name`` if needed. Raises on failure,
    before fetching anything when the disk has no room for the rest of it."""
    _require_platform()
    spec = MODELS[name]
    folder = _model_dir(spec)
    private_file.make_dir(folder)
    with filelock.locked(folder / ".install.lock"):
        if check is not None:
            check()     # the wait for the lock may have been long
        for item in spec.files:
            if (folder / item.name).exists():
                progress(Progress("verify", item.name))     # hashing it can take a while
        _require_free(folder, sum(_missing(folder / item.name, item) for item in spec.files), name)
        for item in spec.files:
            url = f"https://huggingface.co/{spec.repo}/resolve/{spec.revision}/{item.name}"
            path = folder / item.name
            _download(url, path, item.sha256, say, item.size, progress)
            if not _matches(path, item.sha256, item.size, cached=True):
                raise RuntimeError(f"Checksum mismatch for {item.name}")
    return folder / spec.files[0].name
