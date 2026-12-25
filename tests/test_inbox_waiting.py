import json
from types import SimpleNamespace

import pytest

from brindle import inbox_waiting
from brindle.db import Agent, Task, Workspace
from brindle.pro import license


@pytest.fixture
def add_plan(db, monkeypatch):
    monkeypatch.setattr(inbox_waiting.visuals, "enabled", lambda: True)
    db.add_workspace(Workspace("ws", "/repo", "main", "main", "main", None, "/repo", None, "brindle-ws", 1.0))

    def add(number, *, signers=(), asked=True, state="open", owner="me", doc_access=None, denied=False,
            policy_only=False):
        plan_id = f"v_{number:012x}"
        root = f"root{number}"
        db.add_agent(Agent(root, "ws", "supervisor", "claude", None, "interactive", "idle", "%1", None, 1.0))
        review = {
            "rev": 7,
            "reviewers": [{"sub": "maya", "required": True}, {"sub": "lee", "required": True},
                          {"sub": "oli", "required": False}],
            "policy_reviewers": [],
            "sign_offs": [{"sub": sub, "rev": rev, "at": 30.0} for sub, rev in signers],
        }
        if denied:
            review["policy_refused"] = {"code": "policy_denied"}
        if policy_only:
            review["reviewers"] = []
            review["policy_reviewers"] = [
                {"org_id": "org1", "policy": "ops", "approvals": 1, "on_list": [], "met_by": []},
            ]
        with db.tx() as c:
            c.execute("INSERT INTO visuals (id, root_id, repo_root, by_agent, kind, title, rev, created_at, updated_at)"
                      " VALUES (?, ?, '/repo', ?, 'plan', ?, 1, 1, 1)", (plan_id, root, root, f"Plan {number}"))
            c.execute("INSERT INTO plans (id, root_id, rev, markdown, decisions, split, state, created_at, updated_at)"
                      " VALUES (?, ?, 2, '', '[]', '[]', ?, 1, 10)", (plan_id, root, state))
            c.execute("INSERT INTO plan_shares (plan_id, doc_id, owner, local_rev, remote_rev, review, access_refused)"
                      " VALUES (?, ?, ?, 2, 7, ?, ?)", (plan_id, f"doc{number}", owner, json.dumps(review), doc_access))
            if asked:
                c.execute("INSERT INTO plan_versions (plan_id, version, rev, state, asked_by, asked_at, library_rev)"
                          " VALUES (?, 1, 2, 'asking', 'person', 20, 7)", (plan_id,))
            c.executemany("INSERT INTO plan_teammate_names (plan_id, sub, name) VALUES (?, ?, ?)",
                          ((plan_id, "maya", "Maya"), (plan_id, "lee", "Lee"), (plan_id, "oli", "Oli")))
        return plan_id, root

    return add


def test_waiting_plans_show_current_signoffs_and_include_zero_approvals(db, add_plan):
    partial, root = add_plan(1, signers=(("maya", 7), ("lee", 6), ("sam", 7)))
    empty, _ = add_plan(2)
    add_plan(3, asked=False)
    add_plan(4, state="redirected")
    add_plan(5, signers=(("maya", 7), ("lee", 7)))
    add_plan(6, denied=True)
    add_plan(7, policy_only=True)
    # The author approved before Lee withdrew the current sign-off. Build
    # checks the gate again, so this version is waiting on Lee.
    db.conn.execute("UPDATE plan_versions SET state='approved', approved_at=40 WHERE plan_id=?", (partial,))
    db.conn.execute("INSERT INTO plan_teammate_names (plan_id, sub, name) VALUES (?, 'sam', 'Sam')", (partial,))
    # An observed remote freeze has no action timestamp.
    db.conn.executemany(
        "INSERT INTO plan_history_events (plan_id, event_key, kind, actor, at, observed)"
        " VALUES (?, 'freeze:7', 'freeze', 'person', ?, ?)", ((partial, 20, 0), (empty, 25, 1)))
    db.add_task(Task("t1", "/repo", None, root, "ws", "developer", "Build the feature", "detached",
                     1, None, None, None, None, "pending", 1.0))
    db.conn.execute("INSERT INTO plan_tasks (plan_id, worker_id, task_id) VALUES (?, 'w1', 't1')", (partial,))

    rows = {r.plan: r for r in inbox_waiting.items(db, "me", can_open_session=lambda _: True)}

    assert rows.keys() == {partial, empty}
    assert (rows[partial].title, rows[partial].version, rows[partial].asked_at) == ("Plan 1", 1, 20)
    assert (rows[partial].doc_id, rows[partial].root_id) == ("doc1", root)
    assert [p.name for p in rows[partial].waiting_on] == ["Lee"]
    assert {p.name for p in rows[partial].approved_by} == {"Maya", "Sam"}
    assert rows[partial].holding_up
    assert {p.name for p in rows[empty].waiting_on} == {"Maya", "Lee"}
    assert rows[empty].approved_by == []
    assert rows[empty].asked_at is None
    assert rows[empty].holding_up is None


def test_waiting_plans_exclude_inaccessible_plans(db, add_plan):
    visible, _ = add_plan(1)
    _, locked = add_plan(2)
    add_plan(3, doc_access="403")
    add_plan(4, owner="someone-else")

    assert [r.plan for r in inbox_waiting.items(db, "me", can_open_session=lambda root: root != locked)] == [visible]


def test_per_plan_review_gaps_leave_other_rows_available(db, add_plan, monkeypatch):
    monkeypatch.setattr(inbox_waiting.shared_docs, "account", lambda: "me")
    healthy, _ = add_plan(1)
    offline, _ = add_plan(2, signers=(("maya", 7),))
    unknown, _ = add_plan(3)
    db.conn.execute("UPDATE plan_shares SET unconfirmed='offline' WHERE plan_id=?", (offline,))
    db.conn.execute("UPDATE plan_shares SET review='{}' WHERE plan_id=?", (unknown,))

    rows = {r.plan: r for r in inbox_waiting.items(db, "me", can_open_session=lambda _: True)}

    assert rows.keys() == {healthy, offline}
    assert [p.sub for p in rows[offline].waiting_on] == ["lee"]


def test_waiting_plan_read_failure_is_distinct_from_no_account(db, add_plan):
    add_plan(1)
    broken, _ = add_plan(2)
    db.conn.execute("UPDATE plan_shares SET review='{' WHERE plan_id=?", (broken,))
    assert inbox_waiting.items(db, None, can_open_session=lambda _: True) == []
    with pytest.raises(json.JSONDecodeError):
        inbox_waiting.items(db, "me", can_open_session=lambda _: True)


def test_recorded_lapse_in_grace_does_not_hide_a_wait(db, add_plan, monkeypatch):
    plan, _ = add_plan(1)
    monkeypatch.setattr(inbox_waiting.shared_docs, "time", SimpleNamespace(time=lambda: 100))
    monkeypatch.setattr(license, "current", lambda **_: SimpleNamespace(in_grace=True))
    db.conn.execute("UPDATE plan_shares SET lapsed_at=99 WHERE plan_id=?", (plan,))

    assert [r.plan for r in inbox_waiting.items(db, "me", can_open_session=lambda _: True)] == [plan]


def test_reasked_plan_does_not_use_the_earlier_freeze_time(db, add_plan):
    reasked, _ = add_plan(1)
    db.conn.execute("UPDATE plan_versions SET version=2, asked_at=40 WHERE plan_id=?", (reasked,))
    db.conn.executemany(
        "INSERT INTO plan_history_events (plan_id, event_key, kind, actor, at)"
        " VALUES (?, ?, ?, 'person', ?)",
        ((reasked, "freeze:7", "freeze", 20), (reasked, "reopen:7", "reopen", 30)),
    )

    rows = inbox_waiting.items(db, "me", can_open_session=lambda _: True)

    assert len(rows) == 1
    assert rows[0].asked_at is None
