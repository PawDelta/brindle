from pathlib import Path

import pytest

from brindle import agents, autopilot, bus, ci_client, git, workspaces
from brindle.daemon import session_review
from test_daemon_actions import _commit, _send, lead, session_pr_forge
from test_autopilot import add_agent


BRANCH_CHECK = "echo %BRINDLE_PUSHED_SHA%" if autopilot.pidctl.WINDOWS else "echo $BRINDLE_PUSHED_SHA"


@pytest.mark.variant("An OPEN refresh must reopen a passed goal and yield to a newer Brindle push")
def test_after_push_outside_push_invalidates(db, session_pr_forge, monkeypatch):
    forge = session_pr_forge
    db.add_autopilot("lead")
    autopilot.set_goal(db, "lead", "Publish", [("CI", "gh pr checks 42", None, None, None, None, "42")])
    row, = db.milestones("lead")
    db.record_check(row.id, True, "", "head")
    db.update_autopilot("lead", state="done")
    forge.payload.update(headRefOid="outside", statusCheckRollup=[])
    session_review.refresh_pr_states(db)
    observed, = db.milestones("lead")
    assert observed.status == "pending" and not autopilot.ready_to_publish(db, observed)
    assert db.get_autopilot("lead").state == "running"

    def push_during_read():
        with db.tx():
            session_review.record_push(db, "lead", "sess", forge.url, "sess", "newer")
        db.record_check(row.id, True, "", "newer")

    forge.read_hook = push_during_read
    monkeypatch.setattr(session_review, "PR_STATE_TTL", 0)
    session_review.refresh_pr_states(db)
    observed, = db.milestones("lead")
    assert (observed.status, observed.checked_sha) == ("passed", "newer")


@pytest.mark.parametrize("terminal", [
    "CLOSED",
    pytest.param("MERGED", marks=pytest.mark.variant(
        "The merge poll can retire the PR before any refresh sees its changed head, leaving the old pass publishable")),
])
def test_after_push_terminal_head_invalidates(db, session_pr_forge, monkeypatch, terminal):
    forge = session_pr_forge
    db.add_autopilot("lead")
    autopilot.set_goal(db, "lead", "Publish", [("CI", "gh pr checks 42", None, None, None, None, "42")])
    row, = db.milestones("lead")
    db.record_check(row.id, True, "", "head")
    db.update_autopilot("lead", state="done")
    forge.payload.update(state=terminal, headRefOid="outside")
    monkeypatch.setattr(session_review, "_head_cache", {})
    monkeypatch.setattr(session_review, "_pr_closed", set())
    monkeypatch.setattr(session_review, "_pr_observed", {})
    if terminal == "MERGED":
        monkeypatch.setattr(session_review, "_sync_after_merge", lambda *args: None)
        session_review.poll_merged(db)
    else:
        session_review.refresh_pr_states(db)
    assert not db.conn.execute("SELECT 1 FROM session_prs WHERE url IS NOT NULL AND merged_at IS NULL").fetchone()
    assert not autopilot.ready_to_publish(db, db.milestones("lead")[0])


@pytest.mark.variant("A forge read can finish between CI's final head read and its verdict write")
def test_after_push_refresh_during_verdict_write(db, session_pr_forge, monkeypatch):
    forge = session_pr_forge
    db.add_autopilot("lead")
    autopilot.set_goal(db, "lead", "Publish", [("CI", "gh pr checks 42", None, None, None, None, "42")])
    row, = db.milestones("lead")
    autopilot.wait_for_push(db, row, "42", "head", "base")
    monkeypatch.setattr(autopilot, "_push_contains_merges", lambda *args: True)
    monkeypatch.setattr(autopilot, "remote_head", lambda *args: "head")
    monkeypatch.setattr(ci_client, "remote_gh_env", lambda *args: {})
    monkeypatch.setattr(autopilot, "run_check", lambda *args, **kw: (True, "green", True))
    monkeypatch.setattr(session_review, "_pr_observed", {})
    clock = [1.0]
    monkeypatch.setattr(session_review.time, "time", lambda: clock[0])

    def green(*args):
        clock[0] = 2.0
        return "success"

    def pr_head(*args):
        if clock[0] == 2.0:
            # A's final head read is returning. Cache B before A's verdict is written.
            clock[0] = 3.0
            forge.payload.update(headRefOid="outside", statusCheckRollup=[])
            session_review._read_pr_state(forge.url, forge.ws.path)
            clock[0] = 4.0
        return "head"

    monkeypatch.setattr(ci_client, "commit_ci_state", green)
    monkeypatch.setattr(ci_client, "pr_head_sha", pr_head)
    cfg = autopilot.workspace_config(forge.ws, session=True)
    autopilot._verify_push(db, row, forge.ws, cfg, "42")
    assert db.milestones("lead")[0].checked_sha == "head"
    session_review.refresh_pr_states(db)
    assert not autopilot.ready_to_publish(db, db.milestones("lead")[0])

    # In the opposite order, the newer verification must survive a delayed sweep.
    clock[0] = 5.0
    session_review._read_pr_state(forge.url, forge.ws.path)
    clock[0] = 6.0
    monkeypatch.setattr(ci_client, "commit_ci_state", lambda *args: "success")
    autopilot._verify_push(db, db.milestones("lead")[0], forge.ws, cfg, "42")
    session_review.refresh_pr_states(db)
    observed, = db.milestones("lead")
    assert (observed.status, observed.checked_sha) == ("passed", "head")


def test_after_push_compare_url_push_invalidates(db, lead, monkeypatch):
    base = git.head(lead.path)
    head = _commit(Path(lead.path), "work.txt", "ready")
    autopilot.set_goal(db, "lead", "Publish", [
        ("CI", BRANCH_CHECK, None, None, None, None, f"origin/{lead.branch}")])
    row, = db.milestones("lead")
    db.record_check(row.id, True, "", base)
    db.update_autopilot("lead", state="done", audit_sha=head, audit_ok=1)
    which = workspaces.shutil.which
    monkeypatch.setattr(workspaces.shutil, "which", lambda name, **kw: None if name == "gh" else which(name, **kw))
    monkeypatch.setattr(git, "remote_web_url", lambda *args: "https://github.com/o/r")
    assert _send("POST", "/v1/sessions/lead/pr", {"title": "Ship it"})[0] == 202
    job = bus.tail(db, kinds=("job.done", "job.failed"))[-1]
    assert "/compare/" in job["payload"]["result"]["url"]
    assert git.out(["ls-remote", "origin", lead.branch], lead.path).split()[0] == head
    observed, = db.milestones("lead")
    assert observed.status == "pending" and not autopilot.ready_to_publish(db, observed)


def test_after_push_remote_alias_invalidates(db, lead):
    for remote, url in [("origin", "git@github.com:o/r.git"), ("mirror", "https://github.com/o/r"),
                        ("fork", "https://github.com/fork/r")]:
        git.run(["remote", "set-url" if remote == "origin" else "add", remote, url], lead.path)
    autopilot.set_goal(db, "lead", "Publish", [
        (remote, BRANCH_CHECK, None, None, None, None, f"{remote}/topic/fix")
        for remote in ("mirror", "fork")])
    for m in db.milestones("lead"):
        db.record_check(m.id, True, "", "old")
    with db.tx():
        autopilot.invalidate_pushed_checks(db, "lead", "https://github.com/o/r/pull/7", "topic/fix", "new")
    alias, fork = db.milestones("lead")
    assert alias.status == "pending" and not autopilot.ready_to_publish(db, alias)
    assert (fork.status, fork.checked_sha) == ("passed", "old")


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

    # Someone resets the PR to the verified head. Brindle still has next_head on record.
    git.run(["push", "--force", "origin", f"{head}:refs/heads/{lead.branch}"], lead.path)
    db.record_check(remote.id, True, "green", head)
    db.update_autopilot("lead", state="done")
    remote = db.milestones("lead")[1]

    def branch_head(*args):
        return git.out(["ls-remote", "origin", lead.branch], lead.path).split()[0]

    monkeypatch.setattr(autopilot, "remote_head", branch_head)
    monkeypatch.setattr(ci_client, "remote_gh_env", lambda *args: {})
    monkeypatch.setattr(autopilot, "run_check", lambda *args, **kw: (True, "green", True))
    confirmed = False

    def green(*args):
        nonlocal confirmed
        confirmed = True
        return "success"

    def pr_head(*args):
        observed = branch_head()
        if confirmed:
            # Push after the final head observation, before its CI result is committed.
            code, body = _send("POST", route)
            assert code == 202, body
            assert branch_head() == next_head
            assert db.milestones("lead")[1].status == "pending"
            assert db.get_autopilot("lead").state == "running"
        return observed

    monkeypatch.setattr(ci_client, "commit_ci_state", green)
    monkeypatch.setattr(ci_client, "pr_head_sha", pr_head)
    autopilot._verify_push(db, remote, lead, autopilot.workspace_config(lead, session=True), "7")
    assert confirmed
    assert db.milestones("lead")[1].status == "pending"
