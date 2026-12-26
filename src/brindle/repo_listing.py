"""Eligibility for the app's project list."""

from __future__ import annotations

import os
import time
from collections.abc import Callable

from brindle import agents, paths, scratch, tmux
from brindle.config import brindle_home
from brindle.db import DB

# A repo in a system temporary folder is listed only while a session runs in it.
TEMP_ROOTS = ("/tmp/", "/private/tmp/", "/var/folders/", "/private/var/folders/")
REPO_SEEN_TTL = 60.0
_repo_seen: dict[str, float] = {}


def _still_a_repo(root: str, now: float) -> bool:
    """Stat the checkout. Cache only positive results, so a repo cloned back shows at once."""
    seen = _repo_seen.get(root)
    if seen is not None and now - seen <= REPO_SEEN_TTL:
        return True
    there = os.path.exists(os.path.join(root, ".git"))
    if there:
        _repo_seen[root] = now
    return there


def listed_repos(
    db: DB, *, pane_view: Callable[[DB], tuple[tmux.PaneSnapshot, dict[str, str]]] | None = None,
) -> dict[str, float]:
    """Return listed roots and when each was last used. Scratch and temporary
    projects need a live chat, except that practice repos under brindle's home
    are listed like ordinary repos. Take a pane view only if a chat could qualify.
    """
    now = time.monotonic()
    home = paths.slashed(str(brindle_home())).rstrip("/") + "/"
    scratch_root = paths.slashed(str(scratch.scratch_dir())).rstrip("/") + "/"
    temp_roots = tuple(paths.slashed(t) for t in TEMP_ROOTS)
    look: tuple[tmux.PaneSnapshot, dict[str, str]] | None = None

    def running(chats: list[str]) -> bool:
        nonlocal look
        if not chats:
            return False
        if look is None:
            if pane_view is None:
                panes = tmux.list_panes()
                look = panes, agents.pane_owners(db, panes)
            else:
                look = pane_view(db)
        panes, owners = look
        return any(a is not None and agents.is_alive(a, panes) and agents.owns_pane(db, a, owners)
                   for a in map(db.get_agent, chats))

    listed = {}
    for root, (used, chats) in db.repo_activity().items():
        slashed = paths.slashed(root)
        if slashed.startswith(scratch_root):
            keep = running(chats)
        elif not _still_a_repo(root, now):
            keep = False
        else:
            keep = slashed.startswith(home) or not slashed.startswith(temp_roots) or running(chats)
        if keep:
            listed[root] = used
    return listed
