import pytest

from brindle import autopilot
from brindle.db import GOAL_REACHED_MARK, Agent, Workspace


@pytest.mark.variant("Deleting the source session must leave its after-push marks recoverable under the restored milestone ID")
def test_after_push_survives_archive_restore(db, monkeypatch):
    monkeypatch.setattr(autopilot, "archive_extras", lambda *_: {})
    db.add_workspace(Workspace("ws", "/r", "proj", "main", "main", None, "/r", None, "", 0))
    for root in ("old", "new"):
        db.add_agent(Agent(root, "ws", "supervisor", "claude", None, "interactive", "paused", "", None, 0))
        db.add_autopilot(root)
    db.update_autopilot("old", goal="Ship")
    db.set_milestones("old", [("CI", "true", None)])
    old, = db.milestones("old")
    marks = {"after_push": "733", "push_snapshot": '["abc", "before"]', "push_failure": "previous run"}
    for kind, value in marks.items():
        db.set_mark("old", f"{kind}:{old.id}", value)

    db.set_mark("old", GOAL_REACHED_MARK, "5.0")   # reached once, then reopened

    db.delete_agent("old")
    assert db.restore_goal_archive("old", "new")
    assert db.mark("new", GOAL_REACHED_MARK) == "5.0"
    restored, = db.milestones("new")
    assert restored.status == "pending" and restored.id != old.id
    for kind, value in marks.items():
        assert db.mark("new", f"{kind}:{restored.id}") == value
