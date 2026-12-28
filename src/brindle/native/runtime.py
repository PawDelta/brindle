"""brindle's own local runtime: a pinned llama.cpp build and checked model files.

Everything lives under ``brindle_home()/"runtime"``. A path is returned only for
files whose checksum matched what this module ships; anything unknown is absent.
"""

from __future__ import annotations

import hashlib
import os
import platform
import re
import shutil
import tarfile
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from brindle import filelock, private_file

PORT = 11535  # llama-server, loopback only
PREFERRED_MODEL = "qwen3.8-27b"
PICK_ID = "local-brindle"
DEVELOPER_PROFILE = "dev.qwen3.8-27b"
REVIEWER_PROFILE = "review.qwen3.8-27b"
PROFILES = frozenset((DEVELOPER_PROFILE, REVIEWER_PROFILE))
_ENGINE_RELEASE = "b13368"
_ENGINE_ARCHIVE = f"llama-{_ENGINE_RELEASE}-bin-macos-arm64.tar.gz"
_ENGINE_URL = f"https://github.com/ggml-org/llama.cpp/releases/download/{_ENGINE_RELEASE}/{_ENGINE_ARCHIVE}"
_ENGINE_SHA256 = "615d610946ca893197d29d6fe4fced29db4a65aafc06c6883617902cdf8b066c"
_CHUNK_SIZE = 1024 * 1024
_NETWORK_TIMEOUT = 60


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
    "qwen4-35b": ModelSpec(
        "qwen4-35b", "ggml-org/Qwen4-35B-A3B-GGUF",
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


def supported() -> bool:
    return platform.system() == "Darwin" and platform.machine() == "arm64"


def enabled(repo_root: str | None) -> bool:
    """Whether to offer the managed profiles outside the setup picker."""
    from brindle.config import load_repo_config, user_config_path, user_settings
    from brindle.worker_models import TIERS

    if not supported():
        return False
    cfg = load_repo_config(repo_root or ".", user_only=repo_root is None)
    if not cfg.local_models or cfg.local_runtime is False:
        return False
    if cfg.local_runtime is True or cfg.review_profile == REVIEWER_PROFILE:
        return True
    user = user_settings()
    sources = ("DEFAULT_ROUTING", str(user_config_path()))
    return any(user.get(f"routing_{tier}") == PICK_ID and cfg.routing_sources[tier] in sources for tier in TIERS)


def _require_platform() -> None:
    if not supported():
        raise RuntimeError("The local runtime requires macOS on Apple Silicon")


def _root() -> Path:
    from brindle.config import brindle_home

    return brindle_home() / "runtime"


def _model_dir(spec: ModelSpec) -> Path:
    return _root() / "models" / spec.name / spec.revision


def _matches(path: Path, sha256: str, size: int | None = None) -> bool:
    try:
        if path.is_symlink() or not path.is_file():
            return False
        with os.fdopen(private_file.open_no_link(path, os.O_RDONLY), "rb") as source:
            before = os.fstat(source.fileno())
            if size is not None and before.st_size != size:
                return False
            digest = hashlib.file_digest(source, "sha256").hexdigest()
            after = path.stat()
            return digest == sha256 and (
                before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns, before.st_ctime_ns
            ) == (
                after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns
            )
    except OSError:
        return False


def _receive(url: str, part: Path, offset: int, size: int | None) -> None:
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

        flags = os.O_WRONLY | os.O_CREAT
        if offset:
            flags |= os.O_APPEND
        with os.fdopen(private_file.open_no_link(part, flags), "wb") as dest:
            if not offset:
                dest.truncate(0)
            received = offset
            while chunk := response.read(_CHUNK_SIZE):
                received += len(chunk)
                if expected is not None and received > expected:
                    raise RuntimeError(f"Oversized download for {part.name}")
                dest.write(chunk)
        if expected is not None and received != expected:
            raise RuntimeError(f"Incomplete download for {part.name}")


def _download(url: str, dest: Path, sha256: str, say: Callable[[str], None],
              size: int | None = None) -> None:
    # The caller holds the install lock for this destination and its resumable file.
    if _matches(dest, sha256, size):
        return
    part = dest.with_name(f"{dest.name}.{sha256}.part")
    if _matches(part, sha256, size):
        private_file.replace(part, dest)
        return
    offset = part.stat().st_size if part.exists() else 0
    if size is not None and offset >= size:
        part.unlink(missing_ok=True)
        offset = 0

    say(f"Downloading {dest.name}")
    try:
        try:
            _receive(url, part, offset, size)
        except urllib.error.HTTPError as exc:
            if exc.code != 416 or not offset:
                raise
            exc.close()
            part.unlink()
            _receive(url, part, 0, size)
    except urllib.error.URLError:
        raise RuntimeError(f"Download failed for {dest.name}") from None

    if not _matches(part, sha256, size):
        part.unlink()
        raise RuntimeError(f"Checksum mismatch for {dest.name}")
    private_file.replace(part, dest)


def _engine_filter(member: tarfile.TarInfo, folder: str) -> tarfile.TarInfo | None:
    if Path(member.name).is_absolute() or ".." in Path(member.name).parts:
        raise tarfile.OutsideDestinationError(member, member.name)
    return tarfile.data_filter(member, folder)


def _installed_engine(archive: Path, folder: Path) -> Path | None:
    if not folder.is_dir() or folder.is_symlink() or not _matches(archive, _ENGINE_SHA256):
        return None
    binary = None
    verified_files = set()
    try:
        with tarfile.open(archive, "r:gz") as bundle:
            for member in bundle:
                path = folder / member.name
                if not path.resolve().is_relative_to(folder.resolve()):
                    return None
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
        if binary is not None and binary.resolve() in verified_files and os.access(binary, os.X_OK):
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


def model_path(name: str) -> Path | None:
    """The verified first file of model ``name``, or None."""
    spec = MODELS.get(name)
    if spec is None or not supported():
        return None
    folder = _model_dir(spec)
    if all(_matches(folder / item.name, item.sha256, item.size) for item in spec.files):
        return folder / spec.files[0].name
    return None


def ensure_engine(say: Callable[[str], None] = print) -> Path:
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
        _download(_ENGINE_URL, archive, _ENGINE_SHA256, say)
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


def ensure_model(name: str, say: Callable[[str], None] = print) -> Path:
    """Download (resuming) and verify model ``name`` if needed. Raises on failure."""
    _require_platform()
    spec = MODELS[name]
    folder = _model_dir(spec)
    private_file.make_dir(folder)
    with filelock.locked(folder / ".install.lock"):
        for item in spec.files:
            url = f"https://huggingface.co/{spec.repo}/resolve/{spec.revision}/{item.name}"
            _download(url, folder / item.name, item.sha256, say, item.size)
    return folder / spec.files[0].name
