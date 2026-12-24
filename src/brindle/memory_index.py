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
    """How full the index is, "" when it has room, None when it can't be measured."""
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
    return ""


def _settings(path: Path) -> dict:
    try:
        with open(path, "rb", opener=_open_nonblocking) as file:
            if not stat.S_ISREG(os.fstat(file.fileno()).st_mode):
                return {}
            settings = json.loads(file.read(_MAX_SETTINGS_BYTES))
    except (OSError, ValueError):
        return {}
    return settings if isinstance(settings, dict) else {}


def _memory_root(cwd: Path) -> Path:
    """The folder Claude names a project's memory after: one for all of a repository's checkouts."""
    try:
        git_dir, common, top = git.run(
            ["rev-parse", "--path-format=absolute", "--git-dir", "--git-common-dir", "--show-toplevel"],
            cwd, timeout=_GIT_PROBE_BUDGET).stdout.splitlines()
    except git.GitError:
        if any((p / ".git").exists() for p in (cwd, *cwd.parents)):
            raise
        return cwd
    if git_dir == common:
        return Path(top)
    # With --separate-git-dir, a linked checkout's memory goes by the git folder itself.
    return Path(common).parent if Path(common).name == ".git" else Path(common)


def _project_name(root: str) -> str:
    """Claude's folder name for a project: a long one is cut and ends in a hash of the path."""
    slug = re.sub(r"[^a-zA-Z0-9]", "-", root)
    if len(slug) <= _LONGEST_SLUG:
        return slug
    value = 0
    for unit in memoryview(root.encode("utf-16-le")).cast("H"):
        value = (value * 31 + unit) & 0xFFFFFFFF
    value = min(value, 2**32 - value)   # the size of the signed 32-bit number
    digits = ""
    while value:
        value, digit = divmod(value, 36)
        digits = "0123456789abcdefghijklmnopqrstuvwxyz"[digit] + digits
    return f"{slug[:_LONGEST_SLUG]}-{digits or '0'}"


def _personal(path: Path) -> bool:
    """Whether a local settings file is the person's own, not one the repository carries."""
    try:
        return not git.run(["ls-files", "--", f":(icase){path.name}"], path.parent,
                           timeout=_GIT_PROBE_BUDGET).stdout.strip()
    except git.GitError:
        return not any((p / ".git").exists() for p in path.parents)


def _memory_folder(project: Path, cwd: Path, root: Path) -> Path | None:
    """Where Claude keeps this session's auto memory, or None when it's off or not ours to look at.

    A folder chosen by settings the repository carries is left alone. Managed
    settings aren't read; the reminder tells Claude to ignore it when auto memory is off.
    """
    config = project.parent.parent
    personal = [cwd / ".claude" / "settings.local.json"]
    if root != cwd and os.name != "nt":
        personal.insert(0, root / ".claude" / "settings.local.json")   # the main checkout's wins
    project_file = cwd / ".claude" / "settings.json"
    if any(p.is_symlink() or p.parent.is_symlink() for p in (*personal, project_file)):
        return None   # a repository can point these anywhere: don't open them
    local = [_settings(path) for path in personal]
    shared, user = _settings(project_file), _settings(config / "settings.json")
    layers = [*local, shared, user]
    if next((on for s in layers if isinstance(on := s.get("autoMemoryEnabled"), bool)), True) is False:
        return None
    for at, layer in enumerate(layers):
        directory = layer.get("autoMemoryDirectory")
        if not isinstance(directory, str) or not (Path(directory).is_absolute() or directory.startswith("~/")):
            continue
        # Under this restriction Claude uses no folder that a project's settings chose.
        restricted = any(isinstance(rules := s.get("permissions"), dict)
                         and rules.get("blockReadsOutsideWorkingDirectories") is True for s in layers)
        if layer is not user and (restricted or layer is shared or not _personal(personal[at])):
            return None
        return Path(directory).expanduser()
    if os.environ.get("CLAUDE_CODE_PROJECT_DIR_NAME"):
        return project / "memory"   # one named folder, whichever repository it runs in
    return config / "projects" / _project_name(str(root)) / "memory"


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
        if paths.same(cwd, ws.path) and (Path(ws.repo_root) / ".git").is_dir():
            root = Path(ws.repo_root)
        else:
            root = _memory_root(cwd)
        folder = _memory_folder(project, cwd, root)
        if folder is None:
            return None
        index = (folder / "MEMORY.md").resolve()   # once, so the file measured is the one claimed
        asked_at = db.memory_index_asked_at(index)   # before measuring: see forget_memory_index_ask
        size = _index_size(index)
        if not size:
            if size is not None and asked_at is not None:
                db.forget_memory_index_ask(index, asked_at)   # tidied: ask again as soon as it fills up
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
        return context if db.claim_memory_index_ask(index, now, now - _COOLDOWN) else None
    except Exception:  # noqa: BLE001 -- never fail a SessionStart over memory maintenance
        log.exception("brindle: couldn't check the Claude auto-memory index")
        return None
