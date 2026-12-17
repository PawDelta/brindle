"""Release an automatic overlap wait without changing the abandoned assignment."""

import time

from brindle import tasks
from brindle.db import DB, Agent
from brindle.service.errors import ServiceError


def resolve_orphan_assignment(db: DB, caller: Agent, task_id: str, blocker_id: str) -> dict:
    holder = f"task:{blocker_id}"
    # Take the write lock before reading either side of the wait. The normal
    # queue sweep will check all remaining dependencies and launch gates.
    with db.tx() as c:
        task = db.get_task(task_id)
        if not task or task.caller_id != caller.id or task.state != "pending" or task.agent_id is not None:
            raise ServiceError("conflict", "Choose a pending task you assigned.", 409)
        deps = tasks._loads(task.depends_on)
        if (holder not in deps or tasks._cross_note(db, task.id, f"cross-wait:{holder}") is None
                or tasks._cross_release(db, task.id, holder) is not None):
            raise ServiceError("conflict", "This task has no automatic wait on that assignment.", 409)
        blocker = db.get_task(blocker_id)
        if not blocker or not tasks.orphan_assignment(db, blocker, task.repo_root):
            raise ServiceError("conflict", "The blocking assignment cannot be confirmed abandoned.", 409)
        remaining = [dep for dep in deps if dep != holder]
        c.execute("UPDATE tasks SET depends_on=? WHERE id=?", (tasks._dumps(remaining), task.id))
        c.execute("INSERT INTO task_notes (task_id, kind, noted) VALUES (?,?,?)",
                  (task.id, f"{tasks._released_prefix(holder)}stalled\n{tasks.ORPHAN_REASON}", time.time()))
    return {"task_id": task.id, "released": holder, "depends_on": remaining}
