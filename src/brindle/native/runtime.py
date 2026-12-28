"""brindle's own local runtime: a pinned llama.cpp build and checked model files.

Everything lives under ``brindle_home()/"runtime"``. A path is returned only for
files whose checksum matched what this module ships; anything unknown is absent.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Callable

PORT = 11535  # llama-server, loopback only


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


MODELS: dict[str, ModelSpec] = {}


def engine_path() -> Path | None:
    """The verified ``llama-server`` binary, or None."""
    raise NotImplementedError


def model_path(name: str) -> Path | None:
    """The verified first file of model ``name``, or None."""
    raise NotImplementedError


def ensure_engine(say: Callable[[str], None] = print) -> Path:
    """Download and verify the pinned engine if needed. Raises on failure."""
    raise NotImplementedError


def ensure_model(name: str, say: Callable[[str], None] = print) -> Path:
    """Download (resuming) and verify model ``name`` if needed. Raises on failure."""
    raise NotImplementedError
