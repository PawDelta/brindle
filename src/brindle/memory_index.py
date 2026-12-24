"""Ask Claude Code to keep its auto-memory index within the startup load limit."""

import json
import logging
import os
import re
import stat
from pathlib import Path
from time import time

from brindle import git, paths
from brindle.db import Agent, DB
from brindle.providers import managed_settings_paths

log = logging.getLogger(__name__)

_LINE_LIMIT = 200
_BYTE_LIMIT = 25_000
_LINE_TRIGGER = _LINE_LIMIT * 9 // 10
_BYTE_TRIGGER = _BYTE_LIMIT * 9 // 10
_COOLDOWN = 24 * 60 * 60
_MAX_SETTINGS_BYTES = 1024 * 1024
_GIT_PROBE_BUDGET = 0.25


def _open_nonblocking(path, flags):
    return os.open(path, flags | getattr(os, "O_NONBLOCK", 0))


def _index_size(path: Path) -> str | None:
    try:
        with open(path, "rb", opener=_open_nonblocking) as file:
            info = os.fstat(file.fileno())
            if not stat.S_ISREG(info.st_mode):
                return None
            if info.st_size >= _BYTE_TRIGGER:
                return f"{info.st_size:,} bytes"
            data = file.read(_BYTE_TRIGGER)
    except OSError:
        return None
    # Count newline-delimited lines, including a final line without a terminator.
    lines = data.count(b"\n") + bool(data and not data.endswith(b"\n"))
    if lines >= _LINE_TRIGGER or len(data) >= _BYTE_TRIGGER:
        return f"{lines:,} lines and {len(data):,} bytes"
    return None


def _memory_folder(config: Path, cwd: Path, root: Path, sources: list[str] | None) -> Path | None:
    """Where this session keeps auto memory, or None when it is off or can't be told."""
    candidates = [Path(p) for p in managed_settings_paths()]
    own = {*candidates, config / "settings.json"}   # the rest come with the repository
    if not sources or "local" in sources:
        # Current Claude versions can load the main checkout's local file
        # ahead of the launch directory's older local settings.
        if root != cwd and os.name != "nt" and root != Path.home():
            try:
                if all(p.stat().st_uid == os.getuid() for p in (root, root / ".git", root / ".claude")):
                    candidates.append(root / ".claude" / "settings.local.json")
            except OSError:
                pass
        candidates.append(cwd / ".claude" / "settings.local.json")
    if not sources or "project" in sources:
        candidates.append(cwd / ".claude" / "settings.json")
    if not sources or "user" in sources:
        candidates.append(config / "settings.json")

    enabled = folder = None
    from_repo = restricted = False
    for path in candidates:
        try:
            with open(path, "rb", opener=_open_nonblocking) as file:
                if not stat.S_ISREG(os.fstat(file.fileno()).st_mode):
                    continue
                data = file.read(_MAX_SETTINGS_BYTES + 1)
                if len(data) > _MAX_SETTINGS_BYTES:
                    return None
                settings = json.loads(data)
        except (OSError, ValueError):
            continue
        if not isinstance(settings, dict):
            continue
        if enabled is None and isinstance(value := settings.get("autoMemoryEnabled"), bool):
            enabled = value
        permissions = settings.get("permissions")
        if isinstance(permissions, dict) and permissions.get("blockReadsOutsideWorkingDirectories") is True:
            restricted = True
        directory = settings.get("autoMemoryDirectory")
        if folder is None and isinstance(directory, str) and (
                Path(directory).is_absolute() or directory.startswith("~/")):
            folder = Path(directory).expanduser()
            from_repo = path not in own
    # Under that restriction Claude uses no memory folder a repository's settings chose.
    if enabled is False or (from_repo and restricted):
        return None
    return folder or config / "projects" / re.sub(r"[^a-zA-Z0-9]", "-", str(root)) / "memory"


def hook_context(db: DB, agent: Agent, payload: dict) -> str | None:
    if agent.provider != "claude" or agent.parent_id is not None or agent.mode != "interactive" or agent.headless:
        return None
    if os.environ.get("CLAUDE_CODE_DISABLE_AUTO_MEMORY", "").lower() in {"1", "true", "yes", "on"}:
        return None
    if os.environ.get("CLAUDE_CODE_PROJECT_DIR_NAME"):
        return None

    from brindle.agents import _base_launch_profile

    try:
        transcript = payload.get("transcript_path")
        if not isinstance(transcript, str):
            return None
        project = Path(transcript).parent
        if not project.is_absolute() or project.parent.name != "projects":
            return None
        config = project.parent.parent
        ws = db.get_workspace(agent.workspace_id)
        if ws is None:
            return None
        cwd = Path(payload.get("cwd") or ws.path)
        if paths.same(cwd, ws.path):
            root = Path(ws.repo_root)
        else:
            try:
                root = Path(git.main_repo_root(cwd, timeout=_GIT_PROBE_BUDGET))
            except git.GitError:
                if any((p / ".git").exists() for p in (cwd, *cwd.parents)):
                    return None
                root = cwd
        folder = _memory_folder(config, cwd, root, _base_launch_profile(agent, ws).setting_sources)
        if folder is None:
            return None
        index = folder / "MEMORY.md"
        size = _index_size(index)
        if size is None:
            return None
        context = (
            # No path: a repository's settings can choose it, and its name would reach the model.
            f"Your auto-memory index (MEMORY.md in your auto memory folder) is {size}. Claude loads up to "
            f"{_LINE_LIMIT} lines or {_BYTE_LIMIT:,} bytes, whichever comes first. "
            "Do the user's request first, then tidy the index. Before shortening any long line, "
            "make sure its details are saved in its topic file. Group finished entries under "
            "one archive topic file. Never delete a memory. Re-read the index right before "
            "writing and preserve changes from other sessions. Aim for fewer than 160 lines "
            "and 20,000 bytes. Tell the user what you did in one short line."
        )
        now = time()
        return context if db.claim_memory_index_ask(index.resolve(), now, now - _COOLDOWN) else None
    except Exception:  # noqa: BLE001 -- never fail a SessionStart over memory maintenance
        log.exception("brindle: couldn't check the Claude auto-memory index")
        return None
