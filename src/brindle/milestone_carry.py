"""Preserve after-push marks when milestone rows are recreated."""

from __future__ import annotations

import json
from collections import defaultdict, deque
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from brindle.db import DB, Milestone


AFTER_PUSH_KINDS = ("after_push", "push_snapshot", "push_failure", "push_follows",
                    # the person's answers about a fix that changed after landing (autopilot.PUSH_CONFIRM_KINDS)
                    "push_changed", "push_confirm_ask", "push_confirmed")
_KINDS = AFTER_PUSH_KINDS


def after_push_marks(db: DB, milestone: Milestone) -> dict[str, str]:
    return {kind: value for kind in _KINDS
            if (value := db.mark(milestone.root_id, f"{kind}:{milestone.id}")) is not None}


def _rebound(kind: str, value: str) -> str:
    """An open ask names an Inbox question of the old row's session: unbind it,
    so it is asked afresh. A head the person called lost stays answered."""
    if kind != "push_confirm_ask":
        return value
    head, occurrence = json.loads(value)
    return json.dumps([head, occurrence if occurrence == "lost" else None])


def restore_after_push_marks(db: DB, milestone: Milestone, marks: dict[str, str]) -> None:
    """Bind saved values to the recreated row inside the caller's transaction."""
    db.conn.executemany("INSERT OR REPLACE INTO agent_marks(agent_id, kind, value) VALUES(?,?,?)",
                        [(milestone.root_id, f"{kind}:{milestone.id}", _rebound(kind, marks[kind]))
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
