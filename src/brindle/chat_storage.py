"""Agent boundary for Team chat. Trusted CLI and daemon connections keep using DB directly.

The database and its journals mix accounts, chat, the outbox and unrelated state.
Even a live policy allow can authorize only a scoped daemon read, never raw paths.
"""

from __future__ import annotations

import os
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import TYPE_CHECKING

from brindle import config, paths
from brindle.service.errors import ServiceError

if TYPE_CHECKING:
    from brindle.db import DB
    from brindle.pro.chat_link import ChatLink


def denied_paths() -> tuple[str, ...]:
    """Absolute sandbox denies, including sidecars that SQLite may create after launch."""
    db = os.path.abspath(config.db_path())
    files = os.path.abspath(config.brindle_home() / "chat" / "files")
    # SQLite can create journals beside the resolved database even if the
    # configured database itself is a symlink.
    roots = [base + suffix for base in dict.fromkeys((db, os.path.realpath(db)))
             for suffix in ("", "-wal", "-shm", "-journal")]
    roots.append(files)
    return tuple(dict.fromkeys((*roots, *(os.path.realpath(p) for p in roots))))


def protected(path: str | os.PathLike[str]) -> bool:
    """Check a file tool's absolute target, both as named and through symlinks."""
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
    except (OSError, ValueError):
        return True
    return False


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
