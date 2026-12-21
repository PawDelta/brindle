"""Preserve after-push marks when milestone rows are recreated."""

from __future__ import annotations

import json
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


def archive_landing_intents(db: DB, root: str) -> dict:
    from brindle import session_sync
    from brindle.milestone_gate import LandingIntent, push_milestones

    saved = {}
    for wid, value in db.conn.execute(
            "SELECT agent_id, value FROM agent_marks WHERE kind='landing_intent' "
            "AND json_extract(value, '$.root_id')=?", (root,)):
        claim = json.loads(value)
        intent = LandingIntent(**claim)
        ws = db.get_workspace(wid)
        if ws is None:
            continue
        entry = saved[wid] = {"intent": claim, "followers": []}
        if intent.recorded:
            entry["landed"] = intent.landed_sha
        elif not intent.already_merged:
            baselines = {(repo, target): base for _, repo, target, base in intent.followers}
            entry["followers"] = [
                (m.position, target, baselines.get((m.repo, target)))
                for m, target in push_milestones(db, root, intent.source, ws)]
        if checkout := session_sync.session_checkout(db, ws):
            entry["checkout"] = checkout.id
            entry["home_checkout"] = checkout.id == db.get_agent(root).workspace_id
    return saved


def settle_archived_landing(db: DB, root: str, wid: str, *, landed: str | None = None, discarded: bool = False) -> None:
    """Git finished while the owner was archived. Mirror the decision in its saved claim."""
    row = db.conn.execute("SELECT goal FROM goal_archives WHERE root_id=? AND restored_by IS NULL",
                          (root,)).fetchone()
    if row:
        goal = json.loads(row[0])
        entry = goal.get("landing_intents", {}).get(wid)
        if entry is not None:
            if discarded:
                del goal["landing_intents"][wid]
            else:
                entry["landed"] = landed
            db.conn.execute("UPDATE goal_archives SET goal=? WHERE root_id=?", (json.dumps(goal), root))


def restore_landing_intents(db: DB, old: str, new: str, saved: dict) -> None:
    from brindle import autopilot
    from brindle.milestone_gate import LandingIntent

    transfer_landing_intents(db, old, new)
    milestones = {m.position: m for m in db.milestones(new)}
    queued = json.loads(db.mark(new, autopilot.CHECK_QUEUED) or "[]")
    for wid, entry in saved.items():
        intent = LandingIntent(**entry["intent"])
        live = db.mark(wid, "landing_intent")
        if "landed" not in entry and live and json.loads(live).get("intent_id") == intent.intent_id:
            continue  # the transferred claim will record its range when Git is reconciled
        if "landed" not in entry and not live and db.get_workspace(wid):
            db.conn.execute("INSERT INTO agent_marks(agent_id, kind, value) "
                            "VALUES(?, 'landing_intent', json_set(?, '$.root_id', ?))",
                            (wid, json.dumps(entry["intent"]), new))
            continue
        landed = entry.get("landed")
        if "landed" in entry:
            # The owner could not receive checks while deleted. Append both steps
            # to its successor's durable queue in the same transaction as restore.
            source = next((m for m in milestones.values() if m.title == intent.source), None)
            if (source and source.check_cmd and not autopilot.push_target(db, source)
                    and (not intent.gate_finished or source.status != "passed") and source.position not in queued):
                queued.append(source.position)
            checkout = db.get_agent(new).workspace_id if entry.get("home_checkout") else entry.get("checkout")
            diff = [checkout, intent.parent, landed or f"refs/heads/{intent.branch}"]
            # A touched check might still have been in the deleted owner's queue.
            stale = any(m.status == "passed" and m.check_cmd and m.checked_sha != landed
                        and not autopilot.push_target(db, m) for m in milestones.values())
            if checkout and stale and intent.parent != landed and diff not in queued:
                queued.append(diff)
            if live and json.loads(live).get("intent_id") == intent.intent_id:
                db.conn.execute("UPDATE agent_marks SET value=json_set(value, '$.gate_finished', 1, "
                                "'$.rechecks_finished', 1) WHERE agent_id=? AND kind='landing_intent'", (wid,))
        for position, target, baseline in entry["followers"]:
            autopilot.wait_for_push(db, milestones[position], target, landed or intent.worker, baseline,
                                    parent=intent.parent, source=intent.source, squash=intent.squash,
                                    unresolved_ref=None if landed else intent.branch)
    if queued:
        db.conn.execute("INSERT OR REPLACE INTO agent_marks(agent_id, kind, value) VALUES(?,?,?)",
                        (new, autopilot.CHECK_QUEUED, json.dumps(queued)))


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
