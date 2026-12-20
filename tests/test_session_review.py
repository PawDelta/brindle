from pathlib import Path

from brindle import agents, autopilot, git
from test_daemon_actions import _commit, _send, lead
from test_autopilot import add_agent


def test_after_push_brindle_push_invalidates(db, lead, monkeypatch):
    base = git.head(lead.path)
    head = _commit(Path(lead.path), "work.txt", "ready")
    autopilot.set_goal(db, "lead", "Publish", [
        ("Work", "git status", None), ("CI", "gh pr checks 7", None, None, None, None, "7")])
    local, remote = db.milestones("lead")
    db.record_check(local.id, True, "", head)
    autopilot.wait_for_push(db, remote, "7", head, base)
    db.conn.execute("INSERT INTO session_prs (root_id, branch, url, pushed_sha, opened_at) VALUES (?,?,?,?,0)",
                    ("lead", lead.branch, "https://github.com/o/r/pull/7", base))
    route = "/v1/sessions/lead/pr/push"
    assert _send("POST", route)[0] == 409
    autopilot.settle_checked(db, "lead", autopilot.workspace_config(lead, session=True), head, newly_passed=True)
    assert db.get_autopilot("lead").state == "auditing"
    monkeypatch.setattr(agents, "spawn", lambda *args, **kw: add_agent(db, lead, "audit", parent="lead", status="done"))
    auditor = autopilot.start_audit(db, "lead", lead)
    autopilot.record_audit(db, "lead", True, "local work ready", auditor_id=auditor.id)
    assert db.get_autopilot("lead").state == "running"
    code, body = _send("POST", route)
    assert code == 202, body
    assert git.out(["ls-remote", "origin", lead.branch], lead.path).split()[0] == head
    db.record_check(remote.id, False, "red", head)
    assert _send("POST", route)[0] == 409
    db.record_check(remote.id, True, "green", head)
    next_head = _commit(Path(lead.path), "work.txt", "updated")
    db.update_autopilot("lead", state="done", audit_sha=next_head)
    code, body = _send("POST", route)
    assert code == 202, body
    assert git.out(["ls-remote", "origin", lead.branch], lead.path).split()[0] == next_head
    remote = db.milestones("lead")[1]
    assert remote.status == "pending" and remote.checked_sha is None
    assert not autopilot.ready_to_publish(db, remote)
    assert db.get_autopilot("lead").state == "running"
