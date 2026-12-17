import json
from dataclasses import replace

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from brindle import tasks
from brindle.supervisor_recovery import resolve_orphan_assignment
from test_plans import session  # noqa: F401 - fixture


def test_orphan_assignment(db, session, monkeypatch):
    boss, started = session
    ws = db.get_workspace(boss.workspace_id)
    task = tasks.enqueue(db, boss, ws, "developer", "Build UI", "assign", isolate=True, branch=None,
                         done_when=None, files=["ui.py"], depends_on=["task:gone", "task:schema"])
    blocker = replace(task, id="gone", caller_id="former", caller_ws_id="removed", depends_on=None,
                      created_at=task.created_at - 1)
    db.add_task(blocker)
    db.add_task(replace(task, id="schema", files=None, depends_on=None))
    with pytest.raises(ToolError):  # An explicit dependency is not an automatic wait.
        resolve_orphan_assignment(task.id, "gone")
    tasks.note_cross_wait(db, task.id, "task:gone")
    # The workspace returns between the sweep's probe and its write.
    probe = tasks._cross_wait_over

    def restore_workspace(*args):
        result = probe(*args)
        db.update_task(blocker.id, caller_ws_id=ws.id)
        return result

    monkeypatch.setattr(tasks, "_cross_wait_over", restore_workspace)
    assert not tasks._start_if_ready(db, task, "task:gone", check_room=False)
    assert db.get_task(task.id).depends_on == task.depends_on
    with pytest.raises(ToolError):
        resolve_orphan_assignment(task.id, "gone")
    db.update_task(blocker.id, caller_ws_id=blocker.caller_ws_id)
    resolve_orphan_assignment(task.id, "gone")
    remaining = db.get_task(task.id)
    assert remaining.state == "pending" and json.loads(remaining.depends_on) == ["task:schema"]
    assert db.get_task(blocker.id) == blocker
    db.update_task("schema", state="merged")
    assert tasks._start_if_ready(db, remaining, "task:schema", check_room=False)
    assert started == [task.task_text]
