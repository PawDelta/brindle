"""Preserve after-push marks when milestone rows are recreated."""

from __future__ import annotations

from collections import defaultdict, deque
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from brindle.db import DB, Milestone


_KINDS = ("after_push", "push_snapshot", "push_failure", "push_follows")


def after_push_marks(db: DB, milestone: Milestone) -> dict[str, str]:
    return {kind: value for kind in _KINDS
            if (value := db.mark(milestone.root_id, f"{kind}:{milestone.id}")) is not None}


def restore_after_push_marks(db: DB, milestone: Milestone, marks: dict[str, str]) -> None:
    """Bind saved values to the recreated row inside the caller's transaction."""
    db.conn.executemany("INSERT OR REPLACE INTO agent_marks(agent_id, kind, value) VALUES(?,?,?)",
                        [(milestone.root_id, f"{kind}:{milestone.id}", marks[kind])
                         for kind in _KINDS if kind in marks])


def capture_milestones(db: DB, root_id: str) -> list[tuple[Milestone, dict[str, str]]]:
    """Read commands, verdicts and their row-bound marks from the same revision."""
    with db.snapshot():
        return [(m, after_push_marks(db, m)) for m in db.milestones(root_id)]


def transfer_landing_intents(db: DB, old_root: str, new_root: str) -> None:
    db.conn.execute("UPDATE agent_marks SET value=json_set(value, '$.root_id', ?) "
                    "WHERE kind='landing_intent' AND json_extract(value, '$.root_id')=?",
                    (new_root, old_root))


def carry_after_push(db: DB, source: str | list[tuple[Milestone, dict[str, str]]], new_root: str) -> None:
    """Bind marks and their check result inside the goal replacement transaction."""
    old_rows = defaultdict(deque)
    if isinstance(source, str):
        source = capture_milestones(db, source)
    if source:
        transfer_landing_intents(db, source[0][0].root_id, new_root)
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
