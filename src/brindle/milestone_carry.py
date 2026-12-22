"""Preserve after-push marks when milestone rows are recreated."""

from __future__ import annotations

from collections import defaultdict, deque
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from brindle.db import DB, Milestone


AFTER_PUSH_KINDS = ("after_push", "push_snapshot", "push_failure", "push_follows",
                    # a fix changed after it merged, and the person's answers (autopilot.PUSH_CONFIRM_KINDS)
                    "push_changed", "push_confirmed", "push_lost")
_KINDS = AFTER_PUSH_KINDS


def after_push_marks(db: DB, milestone: Milestone) -> dict[str, str]:
    return {kind: value for kind in _KINDS
            if (value := db.mark(milestone.root_id, f"{kind}:{milestone.id}")) is not None}


def restore_after_push_marks(db: DB, milestone: Milestone, marks: dict[str, str]) -> None:
    """Bind saved values to the recreated row inside the caller's transaction."""
    db.conn.executemany("INSERT OR REPLACE INTO agent_marks(agent_id, kind, value) VALUES(?,?,?)",
                        [(milestone.root_id, f"{kind}:{milestone.id}", marks[kind])
                         for kind in _KINDS if kind in marks])


def carry_after_push(db: DB, source: list[tuple[Milestone, dict[str, str]]], new_root: str) -> None:
    """Bind marks and their check result inside the handover transaction."""
    old_rows = defaultdict(deque)
    for old, marks in source:
        old_rows[old.title].append((old, marks))
    for new in db.milestones(new_root):
        if not (matches := old_rows.get(new.title)):
            continue
        old, marks = matches.popleft()
        if marks:
            restore_after_push_marks(db, new, marks)
            db.conn.execute(
                "UPDATE milestones SET status=?, checked_at=?, output=?, checked_sha=?, passed_sha=?, "
                "state=?, state_why=?, ever_passed=? WHERE id=?",
                (old.status, old.checked_at, old.output, old.checked_sha, old.passed_sha,
                 old.state, old.state_why, old.ever_passed, new.id))
