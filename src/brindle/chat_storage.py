"""Agent boundary for Team chat. Trusted CLI and daemon connections keep using DB directly.

The database and its journals mix accounts, chat, the outbox and unrelated state.
Even a live policy allow can authorize only a scoped daemon read, never raw paths.
"""

from __future__ import annotations

import errno
import os
import re
import sqlite3
import stat
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from typing import TYPE_CHECKING

from brindle import config, paths

if TYPE_CHECKING:
    from brindle.db import DB
    from brindle.pro.chat_link import ChatLink


def denied_paths() -> tuple[str, ...]:
    """Absolute sandbox denies, including sidecars that SQLite may create after launch."""
    db = str(config.db_path())
    files = config.brindle_home() / "chat" / "files"
    # SQLite can create journals beside the resolved database even if the
    # configured database itself is a symlink.
    roots = [base + suffix for base in dict.fromkeys((db, os.path.realpath(db)))
             for suffix in ("", "-wal", "-shm", "-journal")]
    roots.append(str(files))
    # Resolve the original components: abspath collapses link/.. before
    # following link, which can select a different parent on disk.
    return tuple(dict.fromkeys(form(p) for p in roots for form in (os.path.abspath, os.path.realpath)))


# Where Team chat keeps something, as (table, the column that tells its rows apart, filter): its cache,
# files still to delete, and what outlives turning it off (unsent words, unsettled decisions, sessions'
# log positions). Not every outbox row is chat's ('plan' rows aren't, nor any in an outbox without
# kinds), and a session with no organization is only a local private switch.
WAS_ON = "was_on"       # chat_cache: the chat_person flag forgetting an organization leaves, no chat data
_ROWS = (*((table, "", "") for table in ("chat_convs", "chat_messages", "chat_files",
                                         "chat_file_cleanup", "chat_rereads", "chat_owed_mail",
                                         "chat_decision_intents", "chat_log_heads", "chat_log_attempts")),
         ("chat_person", "name", f" WHERE name!='{WAS_ON}'"),
         ("plan_outbox", "kind", " WHERE kind!='plan'"),
         ("chat_sessions", "org", " WHERE org!=''"))


def _holds_files(directory: str) -> bool:
    try:
        entries = os.scandir(directory)
    except FileNotFoundError:
        return False
    with entries:
        return any(not entry.is_dir(follow_symlinks=False) or _holds_files(entry.path) for entry in entries)


def in_use() -> bool:
    """Whether this machine holds Team chat state for any account. Without it there is nothing to
    keep from an agent, so live checks decide as if chat didn't exist; launch-time denies
    (:func:`denied_paths`) stay, to cover an agent still running when chat comes on. Antigravity has
    none: with the policy off, one started before chat came on is covered from its next launch
    (antigravity.install). Read afresh each time. What can't be read counts as in use."""
    try:
        if _holds_files(str(config.brindle_home() / "chat" / "files")):
            return True
        path = config.db_path()
        try:
            os.stat(path)
        except FileNotFoundError:
            return False
        with closing(sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)) as conn:
            for table, column, where in _ROWS:
                columns = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
                if (columns and column in columns | {""}
                        and conn.execute(f"SELECT 1 FROM {table}{where} LIMIT 1").fetchone()):
                    return True
        return False
    except (OSError, ValueError, RecursionError, sqlite3.Error):
        return True


def _linked_in_cache(info: os.stat_result, directory: str) -> bool:
    with os.scandir(directory) as entries:
        for entry in entries:
            if entry.is_dir(follow_symlinks=False):
                if _linked_in_cache(info, entry.path):
                    return True
            # DirEntry.stat can omit the file identity on Windows.
            elif os.path.samestat(info, os.stat(entry.path, follow_symlinks=False)):
                return True
    return False


def protected_link(info: os.stat_result) -> bool:
    """Only inspect the cache for multiply linked files, including opened attachments."""
    if not stat.S_ISREG(info.st_mode) or info.st_nlink == 1:
        return False
    try:
        for root in denied_paths():
            try:
                target = os.stat(root)
            except FileNotFoundError:
                continue
            if os.path.samestat(info, target):
                return True
            if stat.S_ISDIR(target.st_mode) and _linked_in_cache(info, root):
                return True
        return False
    except (OSError, ValueError, RecursionError):
        return True


def protected(path: str | os.PathLike[str]) -> bool:
    """Whether a file tool's absolute target is chat storage, while Team chat is in use."""
    return _is_storage(path) and in_use()


def _is_storage(path: str | os.PathLike[str]) -> bool:
    """Including symlinks and hard links; what can't be told apart from storage counts."""
    name = os.fspath(path)
    if not os.path.isabs(name) or not paths.placeable(name):
        return True
    try:
        candidates = (os.path.abspath(name), os.path.realpath(name), paths.drive_form(name))
        bases = [paths.match_key(root).casefold() for root in denied_paths()]
        for candidate in candidates:
            if candidate:
                key = paths.match_key(candidate).casefold()
                if any(key == base or key.startswith(base + "/") for base in bases):
                    return True
        # A name too long to stat is a long shell argument, or a padded path to a file: what it
        # resolves to tells the second, which may be a hard link to storage.
        for written in (name, candidates[1]):
            try:
                info = os.stat(written)
            except (FileNotFoundError, NotADirectoryError):
                # A missing component or a non-directory parent leaves no file to compare, but
                # Windows says the same of a name too long. Protected names were already denied above.
                continue
            except OSError as e:
                # Windows calls a path with too long a part invalid, as it does a wildcard, which
                # stays refused: only the length says which it is.
                if e.errno != errno.ENAMETOOLONG and all(len(part) <= 255 for part in re.split(r"[\\/]", written)):
                    raise
                continue
            return protected_link(info)
        return False
    except (OSError, ValueError):
        return True


@contextmanager
def agent_cache_read(db: DB, sub: str, link: ChatLink, *,
                     permitted: Callable[[str, str], bool] | None = None) -> Iterator[None]:
    """Guard one buffered read after the daemon has checked agent and conversation scope.

    The resolver must get a fresh effective decision for (org, sub). Recheck after
    reading, before releasing any bytes. No policy, stale login or failed lookup denies.
    """
    from brindle import chat_cache
    from brindle.daemon.routes_chat import _account
    from brindle.pro import auth, chat_link
    from brindle.service.errors import ServiceError

    org, signin = link.org, getattr(link.api, "pinned_signin", None)

    def check() -> None:
        try:
            if org and sub and signin and permitted is not None and permitted(org, sub) is True:
                current_org, owner, active = _account(db)
                if (active is link and (current_org, owner) == (org, sub)
                        and auth.signin_generation() == signin
                        and chat_cache.person(db, org, chat_link.SIGNIN) == chat_link.signin_key(signin)):
                    return
        except Exception:
            # Policy and identity lookups can fail with provider-specific errors.
            # Never surface credentials or fall back to an earlier decision.
            pass
        raise ServiceError("forbidden", "Agent access to cached Team chat is unavailable", 403)

    check()
    yield
    check()
