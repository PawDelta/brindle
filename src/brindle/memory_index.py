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

log = logging.getLogger(__name__)

_LINE_LIMIT = 200
_BYTE_LIMIT = 25_000
_LINE_TRIGGER = _LINE_LIMIT * 9 // 10
_BYTE_TRIGGER = _BYTE_LIMIT * 9 // 10
_COOLDOWN = 24 * 60 * 60
_MAX_SETTINGS_BYTES = 1024 * 1024
_GIT_PROBE_BUDGET = 0.25
_LONGEST_SLUG = 200   # Claude cuts a longer project folder name here and adds a hash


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


def _memory_folder(project: Path, root: Path) -> Path | None:
    """The auto-memory folder by the person's own settings, or None when they turned it off.

    Claude also reads managed, project and local settings. Those aren't worked out here: a
    repository can write some of them, and the reminder tells Claude to ignore it when
    auto memory is off in the session.
    """
    config = project.parent.parent
    try:
        with open(config / "settings.json", "rb", opener=_open_nonblocking) as file:
            settings = json.loads(file.read(_MAX_SETTINGS_BYTES))
    except (OSError, ValueError):
        settings = None
    if not isinstance(settings, dict):
        settings = {}
    if settings.get("autoMemoryEnabled") is False:
        return None
    directory = settings.get("autoMemoryDirectory")
    if isinstance(directory, str) and (Path(directory).is_absolute() or directory.startswith("~/")):
        return Path(directory).expanduser()
    if os.environ.get("CLAUDE_CODE_PROJECT_DIR_NAME"):
        return project / "memory"   # one named folder, whichever repository it runs in
    projects = config / "projects"
    slug = re.sub(r"[^a-zA-Z0-9]", "-", str(root))
    if len(slug) <= _LONGEST_SLUG:
        return projects / slug / "memory"
    # The hash isn't ours to compute; two folders alike up to the cut can't be told apart.
    found = [index.parent for index in projects.glob(f"{slug[:_LONGEST_SLUG]}-*/memory/MEMORY.md")]
    return found[0] if len(found) == 1 else None


def hook_context(db: DB, agent: Agent, payload: dict) -> str | None:
    if agent.provider != "claude" or agent.parent_id is not None or agent.mode != "interactive" or agent.headless:
        return None
    if os.environ.get("CLAUDE_CODE_DISABLE_AUTO_MEMORY", "").lower() in {"1", "true", "yes", "on"}:
        return None

    try:
        transcript = payload.get("transcript_path")
        if not isinstance(transcript, str):
            return None
        project = Path(transcript).parent
        if not project.is_absolute() or project.parent.name != "projects":
            return None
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
        folder = _memory_folder(project, root)
        if folder is None:
            return None
        index = folder / "MEMORY.md"
        size = _index_size(index)
        if size is None:
            return None
        context = (
            "If auto memory is off in this session, ignore this note. "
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
