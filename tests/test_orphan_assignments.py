import json
from dataclasses import replace

import pytest

from brindle import tasks
from brindle.supervisor_recovery import resolve_orphan_assignment
from test_plans import session  # noqa: F401 - fixture


@pytest.mark.xfail(strict=True, raises=ModuleNotFoundError, reason="orphan_assignments pending")
def test_orphan_assignment(db, session):
    boss, _ = session
    ws = db.get_workspace(boss.workspace_id)
    task = tasks.enqueue(db, boss, ws, "developer", "Build UI", "assign", isolate=True, branch=None,
                         done_when=None, files=["ui.py"], depends_on=["task:gone", "task:schema"])
    db.add_task(replace(task, id="gone", caller_id="former", caller_ws_id="removed", depends_on=None))
    db.add_task(replace(task, id="schema", files=None, depends_on=None))
    tasks.note_cross_wait(db, task.id, "task:gone")
    resolve_orphan_assignment(task.id, "gone")
    remaining = db.get_task(task.id)
    assert remaining.state == "pending" and json.loads(remaining.depends_on) == ["task:schema"]
