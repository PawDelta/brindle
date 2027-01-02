import json
import sqlite3
from contextlib import nullcontext
from types import SimpleNamespace

import pytest

from brindle import inbox_waiting, plan_outbox
from brindle.db import Agent, DB, Task, Workspace
from brindle.pro import license, review_queue, shared_reader
from brindle.service import inbox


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


@pytest.mark.variant("a locked session, a refused share and another owner must each stay out")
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
    damaged, _ = add_plan(4)
    db.conn.execute("UPDATE plan_shares SET unconfirmed='offline' WHERE plan_id=?", (offline,))
    db.conn.execute("UPDATE plan_shares SET review='{}' WHERE plan_id=?", (unknown,))
    db.conn.execute("UPDATE plan_shares SET review='{' WHERE plan_id=?", (damaged,))

    rows = {r.plan: r for r in inbox_waiting.items(db, "me", can_open_session=lambda _: True)}

    assert rows.keys() == {healthy, offline}
    assert [p.sub for p in rows[offline].waiting_on] == ["lee"]


def test_waiting_plan_read_failure_is_distinct_from_no_account(db, add_plan):
    add_plan(1)
    assert inbox_waiting.items(db, None, can_open_session=lambda _: True) == []
    db.conn.execute("DROP TABLE plan_history_events")
    with pytest.raises(sqlite3.OperationalError):
        inbox_waiting.items(db, "me", can_open_session=lambda _: True)


@pytest.mark.variant("matching account IDs across organizations must still isolate approval rows")
def test_waiting_plans_follow_the_active_organization(db, add_plan, monkeypatch):
    first, _ = add_plan(1)
    second, _ = add_plan(2)
    legacy, _ = add_plan(3)
    db.conn.executemany("UPDATE plan_shares SET org_id=? WHERE plan_id=?", [("a", first), ("b", second)])
    ent = SimpleNamespace(sub="me", org_id="a")
    monkeypatch.setattr(license, "current", lambda **_: ent)

    def shelf(**scope):
        return {i.waiting_approval.plan for i in inbox.items(db, None, snapshot_rows=[], **scope)
                if i.waiting_approval is not None}

    assert shelf(expected_org="a", expected_sub="me") == {first, legacy}
    ent.org_id = "b"
    assert shelf() == {second, legacy}
    ent.org_id = None
    assert shelf() == {legacy}


@pytest.mark.variant("a lapse still in its grace period looks like one that has ended")
def test_recorded_lapse_in_grace_does_not_hide_a_wait(db, add_plan, monkeypatch):
    plan, _ = add_plan(1)
    monkeypatch.setattr(inbox_waiting.shared_docs, "time", SimpleNamespace(time=lambda: 100))
    monkeypatch.setattr(license, "current", lambda **_: SimpleNamespace(in_grace=True))
    db.conn.execute("UPDATE plan_shares SET lapsed_at=99 WHERE plan_id=?", (plan,))

    assert [r.plan for r in inbox_waiting.items(db, "me", can_open_session=lambda _: True)] == [plan]


@pytest.mark.variant("a plan reopened and asked again keeps its old freeze event")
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


@pytest.fixture
def revision_wait(db, monkeypatch):
    monkeypatch.setattr(inbox_waiting.visuals, "enabled", lambda: True)
    monkeypatch.setattr(review_queue, "_seen", {})
    monkeypatch.setattr(plan_outbox, "time", SimpleNamespace(time=lambda: 30))
    doc = "ad_review"
    note = "Cover the rollback."
    thread = {"id": 12, "rev": 7, "author": "me", "at": 30, "status": "open", "request": True,
              "kind": "comment", "text": note, "anchor": {"kind": "diagram"}}
    version = {"rev": 7, "version": 2, "state": "frozen"}
    view = {"rev": 7, "author": "ana", "title": "Audit log", "threads": [thread],
            "active_change_requests": [12], "versions": [version], "latest_version": 2}

    def send(tail, body):
        assert tail == "/comments" and body["request_changes"]
        return view

    plan_outbox.deliver(db, "me", doc, send, lambda: {**view, "threads": []},
                        item=("client-id", "/comments",
                              {"rev": 7, "anchor": thread["anchor"], "text": note, "request_changes": True}, None))
    return doc, view


def test_revision_wait_survives_restart_until_newer_version_is_asked(db, revision_wait, monkeypatch):
    doc, view = revision_wait
    reopened = DB(db.path)
    try:
        def shelf():
            return inbox._waiting_approval_items(reopened, None, "me")

        [item] = shelf()
        wait = item.waiting_approval
        assert (item.doc, wait.version, wait.asked_at, wait.requested) == (doc, 2, 30, "Cover the rollback.")
        assert wait.needs == "revision" and [p.sub for p in wait.waiting_on] == ["ana"]

        draft = {**view, "rev": 8, "draft": {"frozen": None}, "active_change_requests": []}
        # An older Library supplied only revision 7 when the request was recorded.
        reopened.conn.execute("UPDATE inbox_revision_waits SET version=rev WHERE doc_id=?", (doc,))
        client = SimpleNamespace(call=lambda *_args, **_kw: (200, draft))
        inbox_waiting.refresh(reopened, (client, "me", "token"), changed=True, now=100)
        assert [i.waiting_approval.version for i in shelf()] == [2]

        review_queue._seen["me"] = [{"doc_id": doc, "title": view["title"]}]
        assert shelf() == []
        with monkeypatch.context() as context:
            # The new version arrives after the shelf read, before the review queue read.
            snapshots = iter([[], review_queue._seen["me"]])
            context.setattr(inbox, "_my_identity", lambda *_: ("me", None))
            context.setattr(review_queue, "waiting", lambda _: next(snapshots))
            assert [i.kind for i in inbox.items(reopened, None, snapshot_rows=[]) if i.doc == doc] == [
                "review_requested",
            ]
        asked = {**draft, "draft": {"frozen": 8}, "latest_version": 3,
                 "versions": [*view["versions"], {"rev": 8, "version": 3, "state": "frozen"}]}
        client.call = lambda *_args, **_kw: (200, asked)
        inbox_waiting.refresh(reopened, (client, "me", "token"), changed=True, now=101)
        review_queue._seen["me"] = []
        assert shelf() == []
    finally:
        reopened.conn.close()


def test_revision_wait_keeps_offline_state_and_clears_after_not_found(db, revision_wait):
    from brindle.pro.auth import TransportError

    def offline(*_args, **_kw):
        raise TransportError("offline")

    client = SimpleNamespace(call=offline)
    inbox_waiting.refresh(db, (client, "me", "token"), changed=True, now=100)
    assert len(inbox._waiting_approval_items(db, None, "me")) == 1

    client.call = lambda *_args, **_kw: (403, {})
    inbox_waiting.refresh(db, (client, "me", "token"), changed=True, now=101)
    assert len(inbox._waiting_approval_items(db, None, "me")) == 1

    client.call = lambda *_args, **_kw: (404, {})
    inbox_waiting.refresh(db, (client, "me", "token"), changed=False, now=102)
    assert len(inbox._waiting_approval_items(db, None, "me")) == 1
    inbox_waiting.refresh(db, (client, "me", "token"), changed=False, now=402)
    assert inbox._waiting_approval_items(db, None, "me") == []


@pytest.mark.parametrize("source", [
    pytest.param("refresh", marks=pytest.mark.variant("the newest request settling in the background must reveal the older one")),
    "signoff",
])
def test_revision_wait_falls_back_to_my_older_open_request(db, revision_wait, source):
    doc, view = revision_wait
    [older] = view["threads"]
    newer = {**older, "id": 13, "at": 31, "text": "Add a second example."}
    teammate = {**older, "id": 14, "at": 32, "text": "Update the diagrams.", "author": "another-reviewer"}
    both = {**view, "threads": [older, newer], "active_change_requests": [12, 13]}
    plan_outbox.deliver(db, "me", doc, lambda *_: both, lambda: view,
                        item=("another-comment", "/comments",
                              {"rev": 7, "anchor": newer["anchor"], "text": newer["text"], "request_changes": True}, None))

    def shelf():
        return inbox._waiting_approval_items(db, None, "me")

    assert shelf()[0].waiting_approval.requested == newer["text"]
    remaining = {**view, "threads": [older, {**newer, "status": "resolved"}, teammate],
                 "active_change_requests": [12, 14]}
    client = SimpleNamespace(call=lambda *_args, **_kw: (200, remaining))
    if source == "refresh":
        inbox_waiting.refresh(db, (client, "me", "token"), changed=True, now=100)
    else:
        plan_outbox.deliver(db, "me", doc, lambda *_: remaining, lambda: both,
                            item=("sign-off", "/sign-offs", {"rev": 7}, None))
    [item] = shelf()
    assert (item.waiting_approval.asked_at, item.waiting_approval.requested) == (30, older["text"])

    incomplete = {**remaining, "threads": None, "active_change_requests": [14]}
    client.call = lambda *_args, **_kw: (200, incomplete)
    inbox_waiting.refresh(db, (client, "me", "token"), changed=True, now=101)
    assert len(shelf()) == 1

    teammate_only = {**remaining, "active_change_requests": [14]}
    client.call = lambda *_args, **_kw: (200, teammate_only)
    inbox_waiting.refresh(db, (client, "me", "token"), changed=True, now=102)
    assert shelf() == []


@pytest.mark.variant("a different account cannot read or display the sender's remembered document")
def test_revision_wait_is_private_to_the_account_that_requested_changes(db, revision_wait):
    def unexpected(*_args, **_kw):
        pytest.fail("another account's plan was read")

    inbox_waiting.refresh(db, (SimpleNamespace(call=unexpected), "other", "token"), changed=True, now=100)
    assert inbox._waiting_approval_items(db, None, "other") == []
    assert len(inbox._waiting_approval_items(db, None, "me")) == 1


@pytest.mark.variant("an organization switch during delivery and a later 404 must preserve the other org's wait")
def test_revision_waits_follow_the_organization_of_the_library_request(db, monkeypatch):
    monkeypatch.setattr(inbox_waiting.visuals, "enabled", lambda: True)
    ent = SimpleNamespace(sub="me", org_id="a")
    monkeypatch.setattr(license, "current", lambda **_: ent)
    monkeypatch.setattr(shared_reader.ad, "require_entitlement", lambda _: ent)
    monkeypatch.setattr(shared_reader.ad, "_session", lambda client, store: (client, store))
    thread = {"id": 12, "rev": 7, "author": "me", "at": 30, "status": "open", "request": True,
              "kind": "comment", "text": "Cover the rollback.", "anchor": {"kind": "diagram"}}
    view = {"rev": 7, "author": "ana", "title": "Audit log", "threads": [thread],
            "active_change_requests": [12], "versions": [{"rev": 7, "version": 2, "state": "frozen"}]}
    def posted(*_):
        nonlocal ent
        ent = SimpleNamespace(sub="me", org_id="b")
        return view

    monkeypatch.setattr(shared_reader, "_call_design", posted)
    monkeypatch.setattr(shared_reader.ad, "api", lambda *_, **_kwargs: {**view, "threads": []})
    monkeypatch.setattr(shared_reader, "_write_view", lambda *_: {})

    for org in ("a", "b"):
        monkeypatch.setattr(plan_outbox, "destination", lambda org=org: nullcontext((db, org, None, False)))
        shared_reader.comment(f"ad_{org}", 7, thread["anchor"], thread["text"], request_changes=True)

    def shelf():
        return {i.doc for i in inbox.items(db, None, snapshot_rows=[]) if i.waiting_approval is not None}

    assert shelf() == {"ad_b"}
    reads = []

    def not_found(method, path, body, *, token):
        reads.append(path)
        return 404, {}

    client = SimpleNamespace(call=not_found)
    inbox_waiting.refresh(db, (client, "me", "token-b"), org_id="b", changed=True)
    assert reads == [shared_reader.sd._path("ad_b")]
    assert shelf() == set()

    # Even a successful sign-off response can settle only waits in its request's organization.
    monkeypatch.setattr(shared_reader, "_call_design", lambda *_: {**view, "active_change_requests": []})
    shared_reader.sign_off("ad_a", 7)
    ent.org_id = "a"
    assert shelf() == {"ad_a"}
    ent.org_id = None
    assert shelf() == set()


def test_revision_waits_upgrade_a_table_from_before_organizations(tmp_path):
    path = str(tmp_path / "brindle.db")
    old = DB(path)
    old.conn.execute("ALTER TABLE inbox_revision_waits DROP COLUMN org_id")
    old.conn.execute("INSERT INTO inbox_revision_waits (owner, doc_id, title, author, rev, version, thread_id, sent_at,"
                     " checked_at) VALUES ('me', 'doc', 'Plan', 'ana', 1, 1, 1, 1, 1)")
    old.conn.close()
    reopened = DB(path)
    try:
        # Its organization is unknown, so it is let go rather than shown in one it may not belong to.
        assert reopened.conn.execute("SELECT org_id FROM inbox_revision_waits").fetchall() == []
    finally:
        reopened.conn.close()
