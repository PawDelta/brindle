"""The team half of the Inbox through the daemon: the watch polls the Library's
per-person feed (GET /me/inbox) next to the review queue, GET /v1/inbox shows
its rows, and POST /v1/inbox/read marks them read in the Library, so read
state is the person's on every machine. The Library here is a fake of the
contract in the web repo's docs/shared-designs-api.md."""

import asyncio
import hashlib
import io
import json
import re
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from urllib.response import addinfourl

import pytest
from starlette.testclient import TestClient

from brindle import autopilot, bus, git, inbox_team, plans, workspaces
from brindle.daemon import lifecycle
from brindle.daemon.app import build_app
from brindle.db import Agent
from brindle.pro import auth, review_queue
from brindle.service import inbox

ME = "u_me"
TOKEN = "t" * 43
AUTH = {"Authorization": f"Bearer {TOKEN}"}
ANA, BO, CHEN = ({"sub": s, "name": n} for s, n in (("u_ana", "Ana"), ("u_bo", None), ("u_chen", "Chen")))


class Library:
    """The Library for one account: its review queue, its Inbox feed, and the
    read state it keeps per person (whatever machine asks)."""

    def __init__(self):
        self.queue = [{"doc_id": "ad_2", "title": "Ana's plan", "rev": 1, "author": "u_ana"},
                      {"doc_id": "ad_3", "title": "Sam's plan", "rev": 1, "author": "u_sam", "decision_count": 0}]
        self.items = [
            {"item_key": "review:ad_2", "kind": "review_requested", "created_at": 30, "doc_id": "ad_2",
             "title": "Ana's plan", "sender": ANA},
            # Ana, then Chen, signed in the same second: the Library lists a tie by key, Ana's first.
            {"item_key": "signoff:ad_1:2:u_ana", "kind": "signed_off", "created_at": 20, "doc_id": "ad_1",
             "title": "Engine plan", "rev": 2, "signer": ANA, "signed": 1, "required": 3, "waiting": [BO, CHEN]},
            {"item_key": "signoff:ad_1:2:u_chen", "kind": "signed_off", "created_at": 20, "doc_id": "ad_1",
             "title": "Engine plan", "rev": 2, "signer": CHEN, "signed": 2, "required": 3, "waiting": [BO]},
            {"item_key": "thread:ad_1:7", "kind": "shared_doc_comment", "created_at": 15, "doc_id": "ad_1",
             "title": "Engine plan", "thread_id": 7, "suggestion": False, "author": CHEN,
             "excerpt": "Does a rented VM count?", "count": 2},
        ]
        self.read, self.asked = set(), []

    def call(self, method, path, body=None, token=None):
        assert token == "tok"
        if (method, path) == ("GET", review_queue.PATH):
            return 200, {"requests": self.queue}
        if (method, path) == ("GET", inbox_team.FEED):
            return 200, {"items": [{**i, "read": i["item_key"] in self.read} for i in self.items]}
        if (method, path) == ("POST", inbox_team.READ):
            self.asked.append(body["item_keys"])
            mine = [k for k in body["item_keys"] if any(i["item_key"] == k for i in self.items)]
            self.read.update(mine)
            return 200, {"read": mine}
        return 404, {}


@pytest.fixture
def library(db, monkeypatch):
    lib = Library()
    inbox_team.clear()
    review_queue.clear()
    monkeypatch.setattr(review_queue, "account",
                        lambda *_, include_org=False: (lib, ME, "tok", None) if include_org else (lib, ME, "tok"))
    monkeypatch.setattr(inbox, "_my_identity", lambda *_: (ME, None))
    monkeypatch.setattr(inbox, "_setup_items", lambda: [])
    monkeypatch.setattr(inbox, "_org_notices", lambda: [])
    yield lib
    inbox_team.clear()
    review_queue.clear()


@pytest.fixture
def daemon(library):
    with TestClient(build_app(TOKEN), headers=AUTH) as client:
        yield client


def _inbox(daemon, kind=None):
    r = daemon.get("/v1/inbox")
    assert r.status_code == 200, r.json()
    return [i for i in r.json() if kind is None or i["kind"] == kind]


@pytest.mark.variant("the feature's main path: each team row's sender, group, key, counts and sign-off progress")
def test_each_row_kind_carries_its_fields(db, repo, library, daemon):
    ws = workspaces.create(db, str(repo), "feat/review-plan").workspace
    db.add_agent(Agent("r1", ws.id, "supervisor", "claude", None, "interactive", "idle", "@1", None, time.time()))
    decisions = plans._decisions([
        {"id": did, "title": did, "options": [{"id": "a", "label": "A"}, {"id": "b", "label": "B"}]}
        for did in ("storage", "access", "retention")
    ])
    db.conn.execute("INSERT INTO plans (id, root_id, rev, markdown, decisions, split, state, created_at, updated_at)"
                    " VALUES ('v_000000000001', 'r1', 1, '# Plan', ?, '[]', 'open', 1, 1)", (json.dumps(decisions),))
    db.conn.execute("INSERT INTO plan_shares (plan_id, doc_id, owner, remote_rev, local_rev)"
                    " VALUES ('v_000000000001', 'ad_2', 'u_ana', 1, 1)")
    lifecycle._poll_review_queue()
    assert bus.tail(db, 0, kinds=(inbox_team.CHANGED,))

    asked, fallback = _inbox(daemon, "review_requested")
    assert (asked["doc"], asked["inbox_group"], asked["item_key"], asked["read"]) == (
        "ad_2", "needs_you", "review:ad_2", False)
    assert asked["from_person"] == {"sub": "u_ana", "name": "Ana"}
    assert asked["decision_count"] == 3
    assert asked["created_at"] == 30
    # A request the feed doesn't carry yet: the queue's author stands in for the sender.
    assert (fallback["doc"], fallback["from_person"]["sub"], fallback["item_key"]) == ("ad_3", "u_sam", None)
    assert fallback["decision_count"] == 0

    # Sign-offs come one per signer; the Inbox shows one row per design, as of the newest.
    [progress] = _inbox(daemon, "signoff_progress")
    assert (progress["doc"], progress["detail"], progress["item_key"], progress["inbox_group"]) == (
        "ad_1", "Engine plan", "signoffs:ad_1", "from_team")
    assert progress["from_person"] == {"sub": "u_chen", "name": "Chen"}
    assert progress["created_at"] == 20
    assert progress["signoff"] == {"rev": 2, "signed": 2, "required": 3, "waiting": [{"sub": "u_bo", "name": None}]}

    [comment] = _inbox(daemon, "shared_doc_comment")
    assert (comment["item_key"], comment["thread_id"], comment["excerpt"], comment["from_person"]["sub"]) == (
        "thread:ad_1:7", 7, "Does a rented VM count?", "u_chen")
    assert (comment["reason"], comment["read"]) == ("2 comments", False)
    assert comment["created_at"] == 15


def _kept(kind, owner, group):
    return pytest.param(kind, owner, group, marks=pytest.mark.variant(f"{kind} dropped from the feed's kinds or grouped wrong"))


@pytest.mark.parametrize("kind,owner,group", [
    _kept("plan_taken", ANA, "from_team"),
    _kept("plan_released", None, "from_team"),
    _kept("plan_assigned", {"sub": ME, "name": "Me"}, "needs_you"),
    _kept("plan_moved", CHEN, "from_team"),
    _kept("plan_as_built", None, "from_team"),
    _kept("plan_updated", None, "from_team"),
    ("plan_admin_released", None, "from_team"),
    _kept("part_ready", None, "needs_you"),
    _kept("part_moved", CHEN, "from_team"),
])
def test_each_plan_ownership_notice_is_an_item_that_marks_read(db, library, daemon, kind, owner, group):
    # As the Library's analysis_inbox._shown returns an ownership row: who did it, the owner now (None: unassigned).
    library.items = [{"item_key": "ownership:ad_9", "kind": kind, "created_at": 40, "doc_id": "ad_9",
                      "title": "Rate limits", "sender" if kind in ("plan_as_built", "plan_updated") else "by": ANA, "owner": owner,
                      **({"part": "schema"} if kind.startswith("part_") else {})}]
    # The plan's ownership block as synced to copies here: an admin release's reason lives in it, not in the
    # feed. Only this account's copy holding this release counts, not an older copy's earlier release or
    # another account's copy.
    for plan, owner_sub, at, reason in (("v_000000000010", ME, 5, "An earlier release"),
                                        ("v_000000000011", "u_other", 41, "Someone else's copy"),
                                        ("v_000000000009", ME, 40, "Left the team")):
        db.conn.execute("INSERT INTO plans (id, root_id, rev, markdown, decisions, split, state, created_at, updated_at)"
                        " VALUES (?, 'r1', 1, '# Plan', '[]', '[]', 'open', 1, 1)", (plan,))
        db.conn.execute("INSERT INTO plan_shares (plan_id, doc_id, owner, review) VALUES (?, 'ad_9', ?, ?)",
                        (plan, owner_sub, json.dumps({"last_release": {"by": {"id": "u_ana"}, "at": at, "reason": reason}})))
    lifecycle._poll_review_queue()

    [notice] = _inbox(daemon, kind)
    assert (notice["doc"], notice["detail"], notice["item_key"], notice["inbox_group"], notice["read"]) == (
        "ad_9", "Rate limits", "ownership:ad_9", group, False)
    assert notice["from_person"] == ANA and notice["to_person"] == owner
    assert notice.get("part") == ("schema" if kind.startswith("part_") else None)
    assert notice["excerpt"] == ("Left the team" if kind == "plan_admin_released" else None)
    if kind == "plan_admin_released":
        # A second release by the same admin reaches the feed before the plan copy catches up.
        library.items[0]["created_at"] = 75
        lifecycle._poll_review_queue()
        [later] = _inbox(daemon, kind)
        assert later["excerpt"] is None

    assert daemon.post("/v1/inbox/read", json={"item_keys": ["ownership:ad_9"]}).json() == {"read": ["ownership:ad_9"]}
    assert [i["read"] for i in _inbox(daemon, kind)] == [True]


@pytest.mark.variant("regression: a newer change on the one ownership row stayed hidden by the last one's dismissal")
def test_a_newer_ownership_change_comes_back_after_the_last_was_dismissed(library, daemon):
    # The Library replaces the plan's one ownership row: the same key, the same people, a later time.
    library.items = [{"item_key": "ownership:ad_9", "kind": "plan_assigned", "created_at": 40, "doc_id": "ad_9",
                      "title": "Rate limits", "by": ANA, "owner": {"sub": ME, "name": "Me"}}]
    lifecycle._poll_review_queue()
    [notice] = _inbox(daemon, "plan_assigned")
    assert daemon.post("/v1/inbox/x/dismiss", json={"item": notice}).status_code == 200
    assert _inbox(daemon, "plan_assigned") == []

    library.items[0]["created_at"] = 90
    lifecycle._poll_review_queue()
    assert [i["item_key"] for i in _inbox(daemon, "plan_assigned")] == ["ownership:ad_9"]


@pytest.mark.variant("a comment invitation arrives through the feed without a review queue entry")
def test_a_share_for_feedback_adds_one_waiting_item(library, daemon):
    library.queue = library.queue[:1]
    lifecycle._poll_review_queue()

    def waiting():
        return [i["doc"] for i in _inbox(daemon) if i["inbox_group"] == "needs_you"]

    assert waiting() == ["ad_2"]
    # pawdelta-web's GET /me/inbox emits the role beside the sender. A Comment
    # invite has only this share row. A sign-off invite also has the review row.
    for doc, role in (("ad_feedback", "comment"), ("ad_fyi", "view"), ("ad_editor", "edit"),
                      ("ad_2", "reviewer")):
        library.items.append({"item_key": f"shared:{doc}", "kind": "shared_with_you", "created_at": 40,
                              "doc_id": doc, "title": "A shared plan", "sender": ANA, "role": role})
    lifecycle._poll_review_queue()

    assert waiting() == ["ad_2", "ad_feedback"]
    assert {i["doc"]: i["inbox_group"] for i in _inbox(daemon, "shared_with_you")} == {
        "ad_feedback": "needs_you", "ad_fyi": "from_team", "ad_editor": "from_team",
    }
    library.read.add("shared:ad_feedback")
    inbox_team.clear()
    lifecycle._poll_review_queue()
    assert waiting() == ["ad_2"]
    [review] = _inbox(daemon, "review_requested")
    assert daemon.post("/v1/inbox/x/dismiss", json={"item": review}).status_code == 200
    assert not [i for i in _inbox(daemon) if i["doc"] == "ad_2"]


def test_share_regenerated_under_another_feed_key_keeps_its_dismissal(db, library):
    from brindle.db import DB

    invitation = {"item_key": "shared:feedback", "kind": "shared_with_you", "created_at": 40,
                  "doc_id": "ad_feedback", "title": "Release checklist", "sender": ANA, "role": "comment"}
    alias = {**invitation, "item_key": "shared:feedback:new-key"}
    library.items = [invitation, alias]
    inbox_team.poll(db)
    [card] = inbox.items(db, None, snapshot_rows=[])
    inbox.dismiss_item(db, card.to_json())

    library.items = [alias]
    restarted = DB(db.path)
    try:
        inbox_team.clear()
        for _ in range(2):
            inbox_team.poll(restarted)
            assert inbox.items(restarted, None, snapshot_rows=[]) == []

        library.items.append({**invitation, "item_key": "shared:feedback:reshared", "created_at": 60})
        inbox_team.poll(restarted)
        [reshared] = inbox.items(restarted, None, snapshot_rows=[])
        assert reshared.created_at == 60
    finally:
        restarted.conn.close()


@pytest.mark.variant("renaming a plan changes the share notification's title without creating a new share")
def test_dismissed_share_stays_gone_when_its_plan_is_renamed(library, daemon):
    share = {"item_key": "shared:ad_feedback", "kind": "shared_with_you", "created_at": 40,
             "doc_id": "ad_feedback", "title": "A shared plan", "sender": ANA, "role": "comment"}
    library.items.append(share)
    lifecycle._poll_review_queue()
    [card] = _inbox(daemon, "shared_with_you")
    assert daemon.post("/v1/inbox/x/dismiss", json={"item": card}).status_code == 200
    share["title"] = "Renamed plan"
    lifecycle._poll_review_queue()
    assert _inbox(daemon, "shared_with_you") == []


@pytest.mark.parametrize(("state", "kind", "checks", "opened"), [
    pytest.param("passed", "pr_ready", "passed", False, marks=pytest.mark.variant(
        "other tests check only the card's kind: passed prep shows passed checks, a newline name counts one file")),
    pytest.param("failed", "pr_failed", "failed", False, marks=pytest.mark.variant(
        "failed local preparation carries failed checks onto its card")),
    pytest.param("checking", None, None, False, marks=pytest.mark.variant(
        "the reported bug: preparation still running showed a card the person could approve")),
    pytest.param("failed", "pr_opened", "failed", True, marks=pytest.mark.variant(
        "an open PR's own failed CI overrides the passed local preparation")),
    pytest.param("ci", "pr_opened", "running", True,
                 marks=pytest.mark.variant("open PR CI in progress must override passed local preparation")),
    pytest.param("unknown", "pr_opened", None, True,
                 marks=pytest.mark.variant("unknown forge state must not fall back to passed preparation")),
])
def test_pr_rows_carry_preparation_results_and_changed_files(db, repo, library, monkeypatch, state, kind, checks, opened):
    from brindle.daemon import session_review

    ws = workspaces.create(db, str(repo), "feat/pr-facts").workspace
    # A filename with a newline still counts as one file (Windows names can't hold one: a space there).
    (Path(ws.path) / ("one file.txt" if sys.platform == "win32" else "one\nfile.txt")).write_text("change\n")
    git.run(["add", "."], ws.path)
    git.run(["commit", "-m", "change"], ws.path)
    sha = git.head(ws.path)
    pr = {"url": "https://github.com/org/repo/pull/1", "number": 1, "title": "Feature"} if opened else None
    monkeypatch.setattr(inbox, "_opened_pr", lambda *args, **kwargs: (sha, pr))
    monkeypatch.setattr(session_review, "session_pr_state", lambda *args: {"state": state})
    db.conn.execute("INSERT INTO session_pr_prep (root_id, branch, sha, state, title, prepared_at)"
                    " VALUES (?, ?, ?, ?, 'Feature', 1)", ("r1", ws.branch, sha, "passed" if opened else state))
    items = inbox._pr_items(db, "r1", ws.branch, ws, {})
    if kind is None:
        assert items == []  # Preparation must finish before the person can approve a PR.
        return
    [item] = items
    assert (item.kind, item.to_json()["checks_state"], item.to_json()["file_count"]) == (kind, checks, 1)


@pytest.mark.variant("a missed HEAD lookup must not drop the recorded open PR, or it re-announces as newly opened")
def test_recorded_open_pr_survives_a_commit_lookup_miss(db, tmp_path, monkeypatch):
    from brindle import status_cache
    from brindle.daemon import session_review
    from brindle.db import Workspace

    ws = Workspace("home", str(tmp_path), "session", "worktree", "session", "main",
                   str(tmp_path), None, "session", 0)
    db.add_workspace(ws)
    db.add_agent(Agent("root", ws.id, "supervisor", "claude", None, "interactive", "idle", "", None, 0))
    url = "https://github.com/o/r/pull/587"
    db.conn.execute("INSERT INTO session_prs (root_id, branch, url, pushed_sha, opened_at)"
                    " VALUES ('root', 'session', ?, 'previous-head', 1)", (url,))
    db.conn.execute("INSERT INTO session_pr_prep (root_id, branch, sha, state, prepared_at)"
                    " VALUES ('root', 'session', 'previous-head', 'passed', 1)")
    monkeypatch.setattr(git, "head", lambda path: "new-head")
    monkeypatch.setattr(status_cache, "read_head", lambda path: "new-head")
    monkeypatch.setattr(session_review, "_head_cache", {("new-head", ws.path): (time.monotonic(), {})})
    monkeypatch.setattr(session_review, "_pr_cache", {url: (time.monotonic(), {"state": "ci"})})
    monkeypatch.setattr(git, "resolve", lambda *args: None)

    [card] = inbox._pr_items(db, "root", ws.branch, ws, {})
    assert (card.kind, card.url, card.checks_state, session_review._pr_open_state(db, "root")) == (
        "pr_opened", url, "running", True,
    )


def test_merge_failure_keeps_its_pr_head_when_a_status_read_fails(db, tmp_path, monkeypatch):
    from brindle.daemon import session_review
    from brindle.db import Workspace

    ws = Workspace("home", str(tmp_path), "session", "worktree", "session", None,
                   str(tmp_path), None, "session", 0)
    db.add_workspace(ws)
    db.add_agent(Agent("root", ws.id, "supervisor", "claude", None, "interactive", "idle", "", None, 0))
    url = "https://github.com/o/r/pull/587"
    db.conn.execute("INSERT INTO session_prs (root_id, branch, url, pushed_sha, opened_at)"
                    " VALUES ('root', 'session', ?, 'recorded-head', 1)", (url,))
    db.conn.execute("INSERT INTO session_pr_merges (url, state, error) VALUES (?, 'failed', 'merge rejected')", (url,))
    # A plain push updates the forge head without updating brindle's recorded push.
    payload = {"state": "OPEN", "headRefOid": "pushed-head"}
    monkeypatch.setattr(git, "head", lambda path: "pushed-head")
    monkeypatch.setattr(workspaces, "pull_request_checks", lambda *args: payload)

    def card_after_read():
        session_review._read_pr_state(url, ws.repo_root)
        [card] = inbox._pr_items(db, "root", ws.branch, ws, {})
        assert card.kind == "pr_failed"
        return card.url, card.pr_head_sha, card.detail

    first = card_after_read()
    assert first[:2] == (url, "pushed-head")
    payload = None
    assert card_after_read() == first
    payload = {"state": "OPEN", "headRefOid": "pushed-head"}
    assert card_after_read() == first


def test_admin_notice_keeps_its_sender_through_status_parsing(db, monkeypatch):
    from brindle.pro import status

    parsed = status.parse({"notices": [{"id": "n1", "text": "Policy changed", "from_name": "Priya Nair"}]})
    monkeypatch.setattr(status, "load", lambda: status.Saved(status=parsed))
    [item] = inbox._org_notices()
    assert item.to_json()["from_name"] == "Priya Nair"


def test_republished_org_notice_has_one_row_and_reads_all_copies(db, monkeypatch):
    from brindle.daemon.routes_actions import inbox_action
    from brindle.pro import credentials, status
    from brindle.service.errors import ServiceError

    notice = {"id": "n1", "text": "Maintenance at 6 pm", "from_name": "Priya Nair", "scope": "org", "at": 50}
    saved = status.Saved(org_id="org", status=status.parse({"notices": [
        notice, {**notice, "id": "n2"}, {**notice, "id": "later", "at": 60},
        {**notice, "id": "member", "scope": "member"}, {**notice, "id": "other-admin", "from_name": "Ana"},
    ]}))
    monkeypatch.setattr(status, "load", lambda *_: saved)
    monkeypatch.setattr(status, "save", lambda *_: None)
    monkeypatch.setattr(credentials, "default_store", lambda: SimpleNamespace(load=lambda: {}))
    failing = {"n2"}
    monkeypatch.setattr(auth, "authed", lambda client, store, method, path:
                        (503 if path.split("/")[-2] in failing else 200, {}))

    def ids():
        return [i.notice_id for i in inbox.items(db, None, snapshot_rows=[]) if i.kind == "org_notice"]

    assert ids() == ["n1", "later", "member", "other-admin"]
    with pytest.raises(ServiceError) as error:
        inbox_action(db, {"id": ids()[0], "action": "read"}, {})
    assert error.value.http_status == 503
    assert ids() == ["n2", "later", "member", "other-admin"]
    failing.clear()
    saved.status.notices.insert(0, status.parse({"notices": [notice]}).notices[0])
    inbox_action(db, {"id": ids()[0], "action": "read"}, {})
    assert ids() == ["later", "member", "other-admin"]


@pytest.mark.variant("other tests reach the question card, none checks it now shows the question itself")
def test_a_question_card_carries_the_question(db, repo, library, daemon):
    ws = workspaces.create(db, str(repo), "feat/ask").workspace
    db.add_agent(Agent("r1", ws.id, "supervisor", "claude", None, "interactive", "idle", "@1", None, time.time()))
    db.add_autopilot("r1")
    autopilot.need_user(db, "r1", "Which deployment target should I use?", ask=True)

    [asked] = _inbox(daemon, "question")
    assert (asked["agent_id"], asked["detail"], asked["inbox_group"]) == (
        "r1", "Which deployment target should I use?", "needs_you")


def test_rows_marked_read_stay_read_on_another_machine(db, library, daemon):
    lifecycle._poll_review_queue()
    keys = ["signoffs:ad_1", "thread:ad_1:7", "review:ad_2"]
    r = daemon.post("/v1/inbox/read", json={"item_keys": keys})
    assert r.status_code == 200 and sorted(r.json()["read"]) == sorted(keys), r.json()
    # The Library is only ever sent its own keys: the progress row's stands for both sign-offs.
    assert sorted(library.asked[0]) == sorted(
        ["signoff:ad_1:2:u_chen", "signoff:ad_1:2:u_ana", "thread:ad_1:7", "review:ad_2"])

    inbox_team.clear()                       # another machine: nothing read here yet
    review_queue.clear()
    lifecycle._poll_review_queue()
    shown = {i["kind"]: i["read"] for i in _inbox(daemon) if i["item_key"] in keys}
    assert shown == {"signoff_progress": True, "shared_doc_comment": True, "review_requested": True}


@pytest.mark.variant("real HTTP serialization catches form-encoded Inbox reads that dict-only Library fakes accept")
def test_read_marks_use_the_library_json_contract(db, library, monkeypatch):
    inbox_team.poll(db)
    transport = auth.UrllibTransport()

    def respond(request, **kwargs):
        # Like InboxRead on the server: form data is not a JSON model,
        # even when the keys inside it would all pass the key validator.
        body = json.loads(request.data) if request.get_header("Content-type") == "application/json" else None
        keys = body.get("item_keys") if isinstance(body, dict) else None
        if (not isinstance(keys, list) or not 1 <= len(keys) <= 200
                or not all(isinstance(k, str) and re.fullmatch(r"[A-Za-z0-9_.:@+-]{1,300}", k) for k in keys)):
            status, result = 422, {"detail": "invalid InboxRead"}
        else:
            status, result = library.call(request.get_method(), inbox_team.READ, body, "tok")
        return addinfourl(io.BytesIO(json.dumps(result).encode()),
                         {"Content-Type": "application/json"}, request.full_url, status)

    monkeypatch.setattr(transport.opener, "open", respond)
    http_client = auth.Client(transport=transport)
    monkeypatch.setattr(review_queue, "account", lambda *_, include_org=False:
                        (http_client, ME, "tok", None) if include_org else (http_client, ME, "tok"))
    keys = [item.item_key for item in inbox_team.items(ME)]
    assert set(inbox_team.mark_read(db, keys)) == set(keys)
    assert library.read == {i["item_key"] for i in library.items if i["kind"] != "review_requested"}
    assert all(item.read for item in inbox_team.items(ME))


def test_mark_all_read_survives_an_in_flight_feed(db, library, daemon, monkeypatch):
    lifecycle._poll_review_queue()
    keys = [i["item_key"] for i in _inbox(daemon) if i["inbox_group"] == "from_team"]
    call = library.call

    def overlapping_read(method, path, body=None, token=None):
        response = call(method, path, body, token)
        if (method, path) == ("GET", inbox_team.FEED):
            # The feed has captured unread rows, but its answer arrives after the read acknowledgement.
            marked = daemon.post("/v1/inbox/read", json={"item_keys": keys})
            assert marked.status_code == 200
            assert set(marked.json()["read"]) == set(keys)
        return response

    with monkeypatch.context() as patch:
        patch.setattr(library, "call", overlapping_read)
        inbox_team.poll(db)
    shown = [i for i in _inbox(daemon) if i["item_key"] in keys]
    assert len(shown) == len(keys) and all(i["read"] for i in shown)
    inbox_team.clear()
    lifecycle._poll_review_queue()
    shown = [i for i in _inbox(daemon) if i["item_key"] in keys]
    assert len(shown) == len(keys) and all(i["read"] for i in shown)


@pytest.mark.variant("an older feed response that arrives after a newer one")
def test_inbox_supervisors_15_an_older_feed_read_answering_late_does_not_undo_a_newer_one(db, library, daemon, monkeypatch):
    """The chat link reads the feed on the server's `inbox` event while the watch's own poll may be in
    flight: a read begun before the second direct message, answering after the read that has it, must
    not put the first message back on the open Inbox."""
    def dm(excerpt: str, count: int) -> dict:
        return {"item_key": "chat-dm:c_dm", "kind": "direct", "created_at": 40 + count, "org": "o_acme",
                "conv": "c_dm", "seq": count, "count": count, "excerpt": excerpt, "from": {"kind": "person", "sub": "u_owner"}}

    library.items = [dm("I told your index supervisor", 1)]
    call = library.call

    def overtaken(method, path, body=None, token=None):
        response = call(method, path, body, token)      # the feed as it stood: one message
        if (method, path) == ("GET", inbox_team.FEED):
            library.items = [dm("about the version byte", 2)]
            patch.setattr(library, "call", call)
            inbox_team.poll(db)                         # the event's read, begun later, answers first
        return response

    with monkeypatch.context() as patch:
        patch.setattr(library, "call", overtaken)
        inbox_team.poll(db)
    [row] = _inbox(daemon, "chat_direct")
    assert (row["excerpt"], row["chat"]["count"]) == ("about the version byte", 2)


def _legacy_key(item: dict) -> str:
    """The dismissal key an Inbox card had before the team Inbox: its fields then, hashed."""
    before = ("kind", "reason", "agent_id", "workspace_id", "root_id", "detail", "notice_id", "request_id",
              "doc", "section", "fix", "permission", "action", "visual_id", "plan_offer", "url")
    return hashlib.sha256(json.dumps({k: item.get(k) for k in before}, sort_keys=True).encode()).hexdigest()


def test_a_dismissal_stored_before_the_team_inbox_still_hides_its_card(db, library, daemon):
    lifecycle._poll_review_queue()
    old = {"kind": "review_requested", "reason": "Review requested", "doc": "ad_2", "detail": "Ana's plan"}
    with db.tx() as c:
        c.execute("INSERT INTO inbox_dismissed (key) VALUES (?)", (_legacy_key(old),))
    assert [i["doc"] for i in _inbox(daemon, "review_requested")] == ["ad_3"]

    # A team row dismissed with related context stays dismissed when read and served without it.
    [comment] = _inbox(daemon, "shared_doc_comment")
    comment["related"] = [{"kind": "document", "title": "Privacy", "snippet": "Ask before adding members",
                           "target": {"kind": "document", "id": 12}}]
    assert daemon.post("/v1/inbox/x/dismiss", json={"item": comment}).status_code == 200
    daemon.post("/v1/inbox/read", json={"item_keys": [comment["item_key"]]})
    lifecycle._poll_review_queue()
    assert _inbox(daemon, "shared_doc_comment") == []


@pytest.mark.variant("a doc request's own section must not be overwritten by the Inbox group")
def test_the_inbox_group_and_a_doc_requests_section_are_independent(db, repo, library, daemon):
    ws = workspaces.create(db, str(repo), "feat/read").workspace
    db.add_agent(Agent("r1", ws.id, "supervisor", "claude", None, "interactive", "idle", "@1", None, time.time()))
    with db.tx() as c:
        c.execute("INSERT INTO doc_requests (id, agent_id, doc_id, title, section, why, created_at)"
                  " VALUES ('q1', 'r1', 'ad_1', 'Engine plan', 'Storage', 'Check the storage.', 1)")
    [doc] = _inbox(daemon, "doc")
    assert (doc["section"], doc["inbox_group"]) == ("Storage", "needs_you")


def _chat_item(key, kind, *, org="o_acme", waiting=False, **fields):
    """A Team chat row as the server's chat.inbox_item shows it in GET /me/inbox: no design."""
    return {"item_key": key, "key": key, "kind": kind, "type": kind, "created_at": 50, "org": org,
            "conv": "c_general", "conv_name": "general", "seq": 4, "root": None,
            "from": {"kind": "person", "sub": "u_jon", "handle": "jon", "tag": None}, "sender_kind": "person",
            "excerpt": "@david can you look?", "at": 50, "count": 1, "waiting": waiting,
            "request": None, "session": None, "id": None, **fields}


@pytest.mark.parametrize("action", [
    pytest.param("reject", marks=pytest.mark.variant("settled news from the sender survives a local receipt")),
    pytest.param("accept", marks=pytest.mark.variant("new activity after an accept survives the local receipt")),
])
def test_answered_work_request_only_returns_with_news(db, library, daemon, action):
    from brindle import plan_outbox

    request = "r_9"
    doc = "o_acme/c_general"
    key = f"chat-req:{request}"
    library.items = [_chat_item(key, "work_request", waiting=True, request=request, request_role="assignee")]
    lifecycle._poll_review_queue()
    assert next(i for i in _inbox(daemon) if i["item_key"] == key)["inbox_group"] == "needs_you"
    last_change = bus.tail(db, kinds=(inbox_team.CHANGED,))[-1]["id"]

    launch = {"request": request} if action == "accept" else None
    plan_outbox.queue_chat(db, ME, doc, (f"act-{action}-{request}", f"/requests/{request}/act", {"action": action}),
                           kind="request", launch=launch)
    state, entry = ("working", "accepted") if launch else ("rejected", "rejected")
    plan_outbox.deliver_chat(db, ME, doc, lambda tail, body: {
        "request": {"request": request, "state": state, "conv": "c_general", "to": {"sub": ME},
                    "exchange": [{"type": entry, "by": {"kind": "person", "sub": ME}, "at": 60}]},
    })
    assert bus.tail(db, last_change, kinds=(inbox_team.CHANGED,))
    if launch:      # its session has yet to start
        assert next(i for i in _inbox(daemon) if i["item_key"] == key)["inbox_group"] == "needs_you"
        db.conn.execute("UPDATE plan_outbox SET launch=NULL, payload=json_set(payload, '$.launch_finished', 1)")
    assert all(i["item_key"] != key for i in _inbox(daemon))

    # Asked in the very second it was answered, the feed not yet caught up: still the ask, not news.
    library.items[0]["created_at"] = 60
    lifecycle._poll_review_queue()
    assert all(i["item_key"] != key for i in _inbox(daemon))

    library.items[0].update(waiting=False, created_at=50)
    lifecycle._poll_review_queue()
    assert all(i["item_key"] != key for i in _inbox(daemon))

    library.items[0].update(waiting=action == "accept", created_at=61 if action == "accept" else 60)
    lifecycle._poll_review_queue()
    [news] = [i for i in _inbox(daemon) if i["item_key"] == key]
    assert (news["inbox_group"], news["read"], news["chat"]["waiting"]) == ("from_team", False, False)
    assert news["created_at"] == library.items[0]["created_at"]


@pytest.mark.variant("the sender's own receipt must not hide what the other person asked")
def test_deleting_a_work_request_preserves_the_other_persons_question(db, library, daemon):
    from brindle import plan_outbox

    key = "chat-req:r_9"
    library.items = [_chat_item(key, "work_request", request="r_9", request_role="sender", waiting=True)]
    lifecycle._poll_review_queue()
    doc = "o_acme/c_general"
    plan_outbox.queue_chat(db, ME, doc, ("act-delete-r_9", "/requests/r_9/act", {"action": "delete"}), kind="request")
    plan_outbox.deliver_chat(db, ME, doc, lambda tail, body: {})

    [row] = [i for i in _inbox(daemon) if i["item_key"] == key]
    assert (row["inbox_group"], row["read"], row["chat"]["waiting"]) == ("from_team", False, False)


@pytest.mark.parametrize("bootstrap", [
    pytest.param(False, marks=pytest.mark.variant("a live drop must evict excerpts before any reconnect")),
    pytest.param(True, marks=pytest.mark.variant("a missing conversation on reconnect bypasses the live drop path")),
])
def test_inbox_removal(db, library, daemon, monkeypatch, bootstrap):
    from test_chat_link import ChatLink, FakeApi, FakeTransport

    conv = "c_general"
    api = FakeApi(org="o_acme", convs={conv: []})
    api.sub = ME
    link = ChatLink(api, FakeTransport())
    link.expected_sub = ME
    library.items = [
        _chat_item("chat:c_general:4", "mention"),
        _chat_item("chat-req:r_9", "work_request", request="r_9", waiting=True),
        _chat_item("chat-perm:s_1:p_2", "permission", session="s_1", id="p_2", waiting=True),
        _chat_item("chat:c_other:5", "question", conv="c_other"),
        _chat_item("chat:c_general:6", "mention", org="o_other"),
    ]
    assert inbox_team.poll(db)
    before = bus.tail(db, kinds=(inbox_team.CHANGED,))[-1]["id"]
    call = library.call
    snapshots = []

    async def lose_membership():
        try:
            await link.refresh()
            api.members[conv] = False
            if bootstrap:
                await link.refresh()
            else:
                await link.drop(conv)
        finally:
            await link.stop()

    def held_feed(method, path, body, token):
        response = call(method, path, body, token)
        asyncio.run(lose_membership())
        monkeypatch.setattr(library, "call", lambda *a, **kw: (503, {}))
        inbox_team.poll(db)
        snapshots.append(_inbox(daemon))
        return response

    monkeypatch.setattr(library, "call", held_feed)
    inbox_team.poll(db)
    [offline] = snapshots
    for rows in (offline, _inbox(daemon)):
        assert {r["item_key"] for r in rows if r.get("chat")} == {
            "chat-req:r_9", "chat-perm:s_1:p_2", "chat:c_other:5", "chat:c_general:6"}
    assert bus.tail(db, before, kinds=(inbox_team.CHANGED,))
    assert any({"what": "conv", "org": api.org, "conv": conv, "removed": True}.items() <= e["payload"].items()
               for e in bus.tail(db, before, kinds=("chat.changed",)))


def test_inbox_delete_during_poll(db, library, daemon, monkeypatch):
    from test_chat_link import ChatLink, FakeApi, FakeClock, FakeTransport

    from brindle import plan_outbox

    conv = "c_general"
    api = FakeApi(org="o_acme", convs={conv: [{"t": "delete", "seq": 1, "root": 7, "target": 4}]})
    api.sub = ME
    link = ChatLink(api, FakeTransport(), clock=FakeClock())
    library.items = [
        _chat_item("reply", "mention", root=7),
        _chat_item("main", "mention"),
        _chat_item("other", "mention", root=8),
        _chat_item("work", "work_request", root=7, request="r_9"),
        _chat_item("perm", "permission", root=7, session="s_1", id="p_2"),
    ]
    assert inbox_team.poll(db)
    call = library.call

    async def delete():
        try:
            await link.refresh()
            await link.catch_up(conv)
        finally:
            await link.stop()

    offline = []

    def keys():
        return {r["item_key"] for r in _inbox(daemon) if r.get("chat")}

    def held_feed(method, path, body, token):
        response = call(method, path, body, token)
        asyncio.run(delete())
        monkeypatch.setattr(library, "call", lambda *a, **kw: (503, {}))
        inbox_team.poll(db)
        offline.append(keys())
        return response

    monkeypatch.setattr(library, "call", held_feed)
    inbox_team.poll(db)
    assert offline == [keys()] == [{"main", "other", "work", "perm"}]
    deleted = {"org": api.org, "conv": conv, "root": 7, "seq": 4, "sub": ME}
    assert any(e["payload"].get("deleted_message") == deleted for e in bus.tail(db, kinds=(inbox_team.CHANGED,)))

    # A local delete can be acknowledged before the conversation log catches up.
    doc = f"{api.org}/{conv}"
    plan_outbox.queue_chat(db, ME, doc, ("delete-main", "/messages/4", {"delete": True}))
    assert "main" in keys()
    plan_outbox.deliver_chat(db, ME, doc, lambda tail, body: {})
    assert keys() == {"other", "work", "perm"}


@pytest.mark.parametrize("reset", [
    pytest.param("off", marks=pytest.mark.variant("chat off purges the org while keeping the same link")),
    pytest.param("return", marks=pytest.mark.variant("a new sign-in replaces the link for the same account")),
])
def test_inbox_reset(db, library, daemon, monkeypatch, reset):
    from test_chat_link import ChatLink, FakeApi, FakeTransport

    from brindle.pro.chat_link import AccountLink

    api = FakeApi(org="o_acme", convs={"c_general": []})
    api.sub = ME
    account = AccountLink(make=lambda org: ChatLink(api, FakeTransport()))
    monkeypatch.setattr(ChatLink, "start", lambda self: None)
    library.items = [
        _chat_item("chat:c_general:4", "mention"),
        _chat_item("chat-req:r_9", "work_request", request="r_9", waiting=True),
        _chat_item("chat-perm:s_1:p_2", "permission", session="s_1", id="p_2", waiting=True),
        _chat_item("chat:c_general:6", "mention", org="o_other"),
    ]
    call = library.call
    snapshots = []

    async def restart():
        try:
            await account._switch((api.org, ME), "first")
            await account.link.refresh()
            api.members["c_general"] = False
            if reset == "off":
                await account.link.switched_off("chat_off")
            else:
                await account._switch((api.org, ME), "second")
            await account.link.refresh()
        finally:
            await account.stop()

    def held_feed(method, path, body, token):
        response = call(method, path, body, token)
        asyncio.run(restart())
        monkeypatch.setattr(library, "call", lambda *a, **kw: (503, {}))
        inbox_team.poll(db)
        snapshots.append(_inbox(daemon))
        return response

    assert inbox_team.poll(db)
    monkeypatch.setattr(library, "call", held_feed)
    inbox_team.poll(db)
    [offline] = snapshots
    for rows in (offline, _inbox(daemon)):
        assert {r["item_key"] for r in rows if r.get("chat")} == {
            "chat-req:r_9", "chat-perm:s_1:p_2", "chat:c_general:6"}


def test_read_actor_must_match_the_account_supplying_the_token(db, library, daemon, monkeypatch):
    key = "chat:c_general:4"
    library.items = [_chat_item(key, "mention")]
    # The app still shows ME's Inbox, but the daemon now has Bo's credentials.
    monkeypatch.setattr(review_queue, "account", lambda *_, include_org=False:
                        (library, BO["sub"], "tok", None) if include_org else (library, BO["sub"], "tok"))
    inbox_team.poll(db)

    stale = daemon.post("/v1/inbox/read", json={"item_keys": [key], "expected_sub": ME})
    assert stale.status_code == 409
    assert not library.asked
    assert inbox_team.items(BO["sub"])[0].read is False

    current = daemon.post("/v1/inbox/read", json={"item_keys": [key], "expected_sub": BO["sub"]})
    assert current.json() == {"read": [key]}
    assert library.read == {key}
    assert inbox_team.items(BO["sub"])[0].read is True


def test_c2_chat_rows_come_through_the_existing_inbox_feed(db, library, daemon):
    library.items = [
        _chat_item("chat:c_general:4", "mention", at=49),
        _chat_item("chat-req:r_9", "work_request", waiting=True, request="r_9", offer="plan"),
        _chat_item("chat-perm:s_1:p_2", "permission", waiting=True, session="s_1", id="p_2"),
        _chat_item("chat:c_general:5", "question", waiting=False, seq=5),   # answered: news, not waiting
        # A row naming no organization is never taken to be the current one's.
        _chat_item("chat:c_other:1", "mention", org=None),
        _chat_item("chat:c_general:6", "told", seq=6, via="brindle", root=2, thread_seq=3),   # what @brindle passed on, in a thread
        _chat_item("chat-rule:sg_1:c_general", "rule_suggestion", waiting=True, seq=7, suggestion="sg_1"),
        # The person's own request, waiting on their answer to a question.
        _chat_item("chat-req:r_8", "work_request", waiting=True, request="r_8", request_role="sender", offer="plan"),
    ]
    lifecycle._poll_review_queue()

    rows = {i["item_key"]: i for i in _inbox(daemon) if i.get("chat")}
    own = rows.pop("chat-req:r_8")
    assert own["chat"]["request_role"] == "sender" and own["reason"] != rows["chat-req:r_9"]["reason"]
    # A team rule suggestion is decided in the Library's Suggested group, so it is no Inbox row.
    assert "chat-rule:sg_1:c_general" not in rows
    assert sorted(rows) == ["chat-perm:s_1:p_2", "chat-req:r_9", "chat:c_general:4", "chat:c_general:5", "chat:c_general:6"]
    assert rows["chat:c_general:6"]["chat"]["via"] == "brindle"
    assert rows["chat:c_general:6"]["chat"]["thread_seq"] == 3
    mention = rows["chat:c_general:4"]
    assert mention["created_at"] == 49
    assert (mention["kind"], mention["inbox_group"], mention["read"], mention["excerpt"]) == (
        "chat_mention", "from_team", False, "@david can you look?")
    assert {k: mention["chat"][k] for k in ("org", "conv", "seq", "waiting")} == {
        "org": "o_acme", "conv": "c_general", "seq": 4, "waiting": False}
    assert mention["chat"]["sender"]["handle"] == "jon"
    assert (rows["chat-req:r_9"]["kind"], rows["chat-req:r_9"]["inbox_group"], rows["chat-req:r_9"]["chat"]["request"]) == (
        "chat_work_request", "needs_you", "r_9")
    perm = rows["chat-perm:s_1:p_2"]
    assert (perm["kind"], perm["inbox_group"], perm["chat"]["session"], perm["chat"]["id"]) == (
        "permission", "needs_you", "s_1", "p_2")
    assert rows["chat:c_general:5"]["inbox_group"] == "from_team"

    # Marked read through the Inbox's own route, in the Library, as any team row is.
    assert daemon.post("/v1/inbox/read", json={"item_keys": ["chat:c_general:4"]}).json() == {"read": ["chat:c_general:4"]}
    assert library.asked == [["chat:c_general:4"]]
    assert next(i for i in _inbox(daemon) if i["item_key"] == "chat:c_general:4")["read"] is True

    # Reading in chat clears unread mention and DM rows without an Inbox click, scoped to the signed-in account.
    from brindle import chat_cache, plan_outbox
    from test_chat_link import ChatLink, FakeApi, FakeTransport

    library.items = [
        _chat_item("chat:c_general:8", "mention", seq=8),
        _chat_item("chat-dm:c_dm", "direct", conv="c_dm", conv_name=None, seq=3),
        _chat_item("chat-dm:c_dm_noseq", "direct", conv="c_dm_noseq", conv_name=None, seq=None, at=50, excerpt="hi"),
        _chat_item("chat:c_general:9", "mention", seq=9, root=2, thread_seq=3),
        # Older-server thread mentions with no thread_seq: seq 10 resolves from thread=0 pointer,
        # seq 11 resolves from cached thread=2 reply (apply_thread), seq 12 is a total cache miss.
        _chat_item("chat:c_general:10", "mention", seq=10, root=2, thread_seq=None),
        _chat_item("chat:c_general:11", "mention", seq=11, root=2, thread_seq=None, at=60, excerpt="@david thread reply"),
        _chat_item("chat:c_general:12", "mention", seq=12, root=2, thread_seq=None, at=70, excerpt="@david uncached"),
    ]
    inbox_team.poll(db)
    chat_cache.set_person(db, "o_acme", "me", {"sub": "u_other"})
    with db.tx() as c:
        c.execute("INSERT INTO chat_convs (org, conv, head, read_seq) VALUES "
                  "('o_acme', 'c_general', 12, 12), ('o_acme', 'c_dm', 3, 3), ('o_acme', 'c_dm_noseq', 4, 3)")
        c.execute("INSERT INTO chat_messages (org, conv, thread, seq, root, thread_seq, kind) "
                  "VALUES ('o_acme', 'c_general', 0, 10, 2, 3, 'thread')")
    chat_cache.apply_thread(db, "o_acme", "c_general", 2, {"replies": [
        {"seq": 1, "at": 40, "by": {"kind": "person", "sub": "u_jon"}, "text": "earlier"},
        {"seq": 3, "at": 60, "by": {"kind": "person", "sub": "u_jon"}, "text": "@david thread reply"},
    ]})
    assert all(not i["read"] for i in _inbox(daemon) if i.get("chat"))

    chat_cache.set_person(db, "o_acme", "me", {"sub": ME})

    def by_key():
        return {i["item_key"]: i["read"] for i in _inbox(daemon) if i.get("chat")}

    assert by_key() == {
        "chat:c_general:8": True, "chat-dm:c_dm": True, "chat-dm:c_dm_noseq": False,
        "chat:c_general:9": False, "chat:c_general:10": False, "chat:c_general:11": False, "chat:c_general:12": False,
    }
    # Reading the old cached head (4) when a newer sequence-less DM (message 5) arrived before head refreshed
    # must NOT clear the sequence-less DM: only authoritative server read state at message 5 clears it.
    with db.tx() as c:
        c.execute("UPDATE chat_convs SET read_seq=4 WHERE org='o_acme' AND conv='c_dm_noseq'")
    inbox_team.note_conv_read(db, ME, "o_acme", "c_dm_noseq", 4)
    assert by_key()["chat-dm:c_dm_noseq"] is False
    # A partial thread read (reply 1) clears none of the reply-3 or uncached thread mentions.
    inbox_team.note_thread_read(db, ME, "o_acme", "c_general", 2, 1)
    assert [by_key()[f"chat:c_general:{n}"] for n in (9, 10, 11, 12)] == [False, False, False, False]
    # Reading reply 3 clears explicit (9), pointer-resolved (10), and thread-cache-resolved (11) mentions.
    before = bus.tail(db, kinds=(inbox_team.CHANGED,))[-1]["id"]
    inbox_team.note_thread_read(db, ME, "o_acme", "c_general", 2, 3)
    assert bus.tail(db, before, kinds=(inbox_team.CHANGED,))
    assert [by_key()[f"chat:c_general:{n}"] for n in (9, 10, 11, 12)] == [True, True, True, False]
    # For both a sequence-less DM and an uncached legacy thread mention, delivering /read refreshes the
    # authoritative Inbox feed: reading old head 4 keeps the DM unread, reading message 5 / reply 3 clears them.
    api = FakeApi(org="o_acme", convs={"c_general": [], "c_dm_noseq": []})
    api.sub = ME

    def server_outbox_send(conv, tail, body):
        if tail == "/read":
            if conv == "c_general" and body.get("root") == 2 and body.get("read_seq", 0) >= 3:
                library.read.add("chat:c_general:12")
            if conv == "c_dm_noseq" and not body.get("root") and body.get("read_seq", 0) >= 5:
                library.read.add("chat-dm:c_dm_noseq")
        return {"read_seq": body.get("read_seq", 0), "mentions": 0}

    api.outbox_send = server_outbox_send
    link = ChatLink(api, FakeTransport())
    link.expected_sub = ME

    async def deliver(conv):
        await link.deliver(conv)
        await asyncio.gather(*link._inbox_reads.values())   # in the background: it would end with this loop

    plan_outbox.queue_chat(db, ME, "o_acme/c_dm_noseq", ("read-dm-4", "/read", {"read_seq": 4}))
    asyncio.run(deliver("c_dm_noseq"))
    assert by_key()["chat-dm:c_dm_noseq"] is False
    plan_outbox.queue_chat(db, ME, "o_acme/c_dm_noseq", ("read-dm-5", "/read", {"read_seq": 5}))
    before = bus.tail(db, kinds=(inbox_team.CHANGED,))[-1]["id"]
    asyncio.run(deliver("c_dm_noseq"))
    assert bus.tail(db, before, kinds=(inbox_team.CHANGED,))
    assert by_key()["chat-dm:c_dm_noseq"] is True
    plan_outbox.queue_chat(db, ME, "o_acme/c_general", ("read-thread-2", "/read", {"read_seq": 3, "root": 2}))
    before = bus.tail(db, kinds=(inbox_team.CHANGED,))[-1]["id"]
    asyncio.run(deliver("c_general"))
    assert bus.tail(db, before, kinds=(inbox_team.CHANGED,))
    assert by_key()["chat:c_general:12"] is True
