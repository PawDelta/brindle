"""Preserve after-push marks when milestone rows are recreated."""

from __future__ import annotations

from collections import defaultdict, deque
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from brindle.db import DB, Milestone


_KINDS = ("after_push", "push_snapshot", "push_failure")


def after_push_marks(db: DB, milestone: Milestone) -> dict[str, str]:
    return {kind: value for kind in _KINDS
            if (value := db.mark(milestone.root_id, f"{kind}:{milestone.id}")) is not None}


def restore_after_push_marks(db: DB, milestone: Milestone, marks: dict[str, str]) -> None:
    """Bind saved values to the recreated row inside the caller's transaction."""
    db.conn.executemany("INSERT OR REPLACE INTO agent_marks(agent_id, kind, value) VALUES(?,?,?)",
                        [(milestone.root_id, f"{kind}:{milestone.id}", marks[kind])
                         for kind in _KINDS if kind in marks])


def carry_after_push(db: DB, old_root: str, new_root: str) -> None:
    with db.tx():
        old_rows = defaultdict(deque)
        for old in db.milestones(old_root):
            old_rows[old.title].append(old)
        for new in db.milestones(new_root):
            if matches := old_rows.get(new.title):
                restore_after_push_marks(db, new, after_push_marks(db, matches.popleft()))
