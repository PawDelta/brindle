"""Share a running PR review across processes and retain only approvals."""
from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from contextlib import ExitStack, suppress
from dataclasses import asdict
from pathlib import Path
from typing import BinaryIO
from uuid import UUID, uuid4

from brindle import filelock
from brindle.build_caches import repo_cache_dir
from brindle.pr_review import Target, Verdict


def _read_approval(path: Path) -> Verdict | None:
    try:
        summary = json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        return None
    return Verdict(True, summary) if isinstance(summary, str) else None


def _approve(path: Path, verdict: Verdict) -> None:
    temp = path.with_suffix(f".{uuid4().hex}.tmp")
    try:
        temp.write_text(json.dumps(verdict.summary), encoding="utf-8")
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)


def _remove(path: Path) -> None:
    # Windows leaves removal to the last open handle.
    with suppress(PermissionError):
        path.unlink(missing_ok=True)


def _join(active: Path) -> BinaryIO | None:
    """Under the gate, pin a live run or discard a dead owner's marker."""
    try:
        path = active.parent / UUID(active.read_text(encoding="ascii")).hex
        flight = path.open("rb")
    except (FileNotFoundError, ValueError):
        return None
    try:
        filelock.acquire(flight, shared=True, blocking=False)
    except BlockingIOError:
        return flight
    else:
        flight.close()
        _remove(path)
        return None


def review(target: Target, run_reviewer: Callable[[Target], Verdict]) -> Verdict:
    """Join the current run, or start one if this exact diff lacks approval."""
    key = hashlib.sha256(json.dumps([target.base_sha, target.head_sha]).encode()).hexdigest()
    root = repo_cache_dir(target.repo_root) / "pr-reviews" / key
    gate, active, approved = root / "lock", root / "active", root / "approved.json"

    # The gate serializes registration and retirement only. Each joiner opens
    # its own handle before retirement so a later run cannot replace its result.
    with ExitStack() as resources:
        with filelock.locked(gate):
            if cached := _read_approval(approved):
                return cached
            reader = _join(active)
            if reader is None:
                path = root / uuid4().hex
                resources.callback(_remove, path)
                writer = resources.enter_context(path.open("xb"))
                filelock.acquire(writer)
                active.write_text(path.name, encoding="ascii")

        if reader is not None:
            with reader:
                filelock.acquire(reader, shared=True)
                data = reader.read()
            _remove(Path(reader.name))
            if not data:
                raise RuntimeError("The running PR review failed")
            return Verdict(**json.loads(data))

        verdict = None
        try:
            verdict = run_reviewer(target)
        finally:
            # Even a launch failure must retire the run and wake its waiters.
            with filelock.locked(gate):
                active.unlink(missing_ok=True)
                if verdict is not None:
                    if verdict.approved:
                        _approve(approved, verdict)
                    writer.write(json.dumps(asdict(verdict)).encode())
        return verdict
