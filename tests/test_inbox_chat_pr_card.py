import re

import pytest

from brindle import agents, autopilot, mcp_server
from brindle.daemon import routes_actions, session_review
from brindle.db import Agent, DB, Workspace
from brindle.service import inbox


ASK = "Should I merge the PR?"
PR = "https://github.com/o/r/pull/7"


@pytest.fixture
def db(tmp_path, monkeypatch):
    db = DB(":memory:")
    repo = str(tmp_path)
    db.add_workspace(Workspace("ws", repo, "Project", "worktree", "topic", "main", repo, None, "root", 1))
    db.add_agent(Agent("root", "ws", "supervisor", "claude", None, "interactive", "idle", "", None, 1))
    db.add_autopilot("root")
    db.update_autopilot("root", goal="Ship it")
    monkeypatch.setattr(mcp_server, "DB", lambda: db)
    monkeypatch.setenv("BRINDLE_AGENT_ID", "root")
    monkeypatch.setattr(inbox, "_opened_pr", lambda *args, **kwargs: ("head1", None))
    return db


@pytest.fixture
def shown(db, tmp_path):
    rows = [{"id": "ws", "branch": "topic", "agents": [{"id": "root", "status": "idle"}]}]
    return lambda: [i for i in inbox.items(db, str(tmp_path), snapshot_rows=rows) if i.kind in ("question", "pr_ready")]


@pytest.fixture
def told(db, monkeypatch):
    """Who was told a PR is open, with the words."""
    monkeypatch.setattr(agents, "is_alive", lambda *args: True)
    monkeypatch.setattr(agents, "hand_over_system_message", lambda *args: None)
    return lambda: [tuple(r) for r in db.conn.execute(
        "SELECT agent_id, body FROM inbox WHERE body LIKE '[brindle] The PR you named%'"
        " AND body NOT LIKE '%(full text: read_messages%' ORDER BY id")]


def prepared(db):
    db.conn.execute("INSERT INTO session_pr_prep (root_id, branch, sha, state, prepared_at)"
                    " VALUES ('root', 'topic', 'head1', 'passed', 1)")


@pytest.mark.parametrize("repeat", [
    "add_before_open",
    pytest.param("add_after_open", marks=pytest.mark.variant(
        "A card already on screen must take over an earlier question, and refresh the Inbox.")),
    pytest.param("omit_ref", marks=pytest.mark.variant(
        "Re-asking without a ref must preserve an existing PR binding.")),
])
def test_open_card_replaces_chat_pr_question_when_preparation_finishes(db, shown, repeat):
    ask = ASK
    ref = "pr_ready:topic"
    mcp_server.need_user(ask, ref=ref if repeat == "omit_ref" else "")
    question, = shown()
    assert question.kind == "question"
    if repeat != "add_after_open":
        mcp_server.need_user(ask, ref="" if repeat == "omit_ref" else ref)

    prepared(db)
    if repeat == "add_after_open":
        count = "SELECT COUNT(*) FROM events WHERE kind = 'inbox.changed'"
        before = db.conn.execute(count).fetchone()[0]
        mcp_server.need_user(ask, ref=ref)
        assert db.conn.execute(count).fetchone()[0] == before + 1
    approval, = shown()
    assert approval.kind == "pr_ready"

    # The card owns the decision: the supervisor isn't reminded to ask again.
    db.update_autopilot("root", nudged_time=1)
    assert autopilot.on_stop(db, db.get_agent("root"), {}) is None

    inbox.dismiss_item(db, approval.to_json())
    assert shown() == [question]
    assert autopilot.on_stop(db, db.get_agent("root"), {})["decision"] == "block"


@pytest.mark.parametrize("path", [
    pytest.param("opened_in_brindle", marks=pytest.mark.variant(
        "Opening the PR in the app must ask the asker to confirm, before the app refreshes.")),
    pytest.param("opened_with_gh", marks=pytest.mark.variant(
        "A PR adopted from gh must do the same.")),
])
def test_opened_pr_leaves_its_question_to_the_asker(db, shown, told, monkeypatch, path):
    """Opening the PR can't answer "should I merge it?": the asker confirms, or the question comes back."""
    def events():
        return [r[0] for r in db.conn.execute("SELECT kind FROM events ORDER BY id")]

    mcp_server.need_user(ASK, ref="pr_ready:topic")
    prepared(db)
    assert [i.kind for i in shown()] == ["pr_ready"]

    before = events().count("inbox.changed")
    if path == "opened_in_brindle":
        routes_actions._record_pr(db, ("root", "topic"), PR, "head1")
    else:
        monkeypatch.setattr(session_review, "head_has_session_work", lambda *args: True)
        monkeypatch.setattr(session_review.status_cache, "read_head", lambda path: "head1")
        monkeypatch.setattr(session_review, "open_pr_for_head", lambda *args: {"url": PR, "headRefName": "topic"})
        monkeypatch.setattr(session_review._pr_pool, "submit", lambda *args: None)
        session_review.adopt_head_pr(db, "root")
    db.conn.execute("DELETE FROM session_pr_prep")
    assert ([to for to, _ in told()], shown(), db.get_autopilot("root").state) == (["root"], [], "blocked")
    if path == "opened_in_brindle":     # the app reads its Inbox again on this: the question is out of it by then
        assert events().index("inbox.changed") < events().index("session.pr_opened")

    with monkeypatch.context() as later:
        later.setattr(autopilot, "CARD_CONFIRM_SECONDS", 0)
        assert [i.detail for i in shown()] == [ASK]     # never confirmed
        autopilot.return_unconfirmed_questions(db)      # the app re-reads its Inbox only on an event
        autopilot.return_unconfirmed_questions(db)
        assert events().count("inbox.changed") == before + 2     # the PR opened, the question came back
    mcp_server.need_user(ASK)
    assert [i.detail for i in shown()] == [ASK]         # the asker says it isn't answered
    mcp_server.need_user(answered=True)
    assert (shown(), db.get_autopilot("root").state) == ([], "running")


def test_late_pr_confirmation_leaves_a_newer_question_open(db, shown, told):
    mcp_server.need_user("Should I open the PR?", ref="pr_ready:topic")
    routes_actions._record_pr(db, ("root", "topic"), PR, "head1")
    ref = re.search(r"ref='([^']+)'", told()[0][1]).group(1)
    mcp_server.need_user("Should I delete the old table?")
    mcp_server.need_user(answered=True, ref=ref)
    mcp_server.need_user(answered=True, ref=ref.replace("root:", "another-session:"))
    assert [i.detail for i in shown()] == ["Should I delete the old table?"]


def test_question_asked_beside_an_open_pr_isnt_tied_to_the_next_one(db, shown, told, monkeypatch):
    routes_actions._record_pr(db, ("root", "topic"), PR, "head0")
    mcp_server.need_user(ASK, ref="pr_ready:topic")
    db.conn.execute("UPDATE session_prs SET merged_at = 2")
    monkeypatch.setattr(session_review, "new_since_merge", lambda *args: True)
    prepared(db)
    assert {i.kind for i in shown()} == {"question", "pr_ready"}
    routes_actions._record_pr(db, ("root", "topic"), PR.replace("7", "8"), "head1")
    assert told() == [] and "question" in [i.kind for i in shown()]


def test_everyone_sent_to_a_pr_card_hears_once_that_it_opened(db, told, monkeypatch):
    """Even when the daemon stopped right after recording the PR, and one of them was paused."""
    db.add_agent(Agent("worker", "ws", "developer", "claude", "root", "assign", "idle", "", None, 1))
    prepared(db)
    for asker in ("root", "worker"):
        monkeypatch.setenv("BRINDLE_AGENT_ID", asker)
        mcp_server.need_user(ASK, ref="pr_ready:topic")
    with monkeypatch.context() as stopped:
        stopped.setattr(autopilot, "tell_pr_askers", lambda *args: None)
        routes_actions._record_pr(db, ("root", "topic"), PR, "head1")
    autopilot.on_stop(db, db.get_agent("root"), {})     # its card is gone: the wait ends, not the news
    with monkeypatch.context() as paused:
        paused.setattr(agents, "is_alive", lambda agent, *a: agent.id != "worker")
        autopilot.tell_pr_askers(db)
    assert [to for to, _ in told()] == ["root"]
    other = PR.replace("7", "8")
    db.conn.execute("UPDATE session_prs SET url = ?", (other,))     # replaced before the other is back
    for _ in range(2):
        autopilot.tell_pr_askers(db)
    assert [to for to, _ in told()] == ["root", "worker"]
    assert PR in told()[1][1] and other not in told()[1][1]


def test_pr_that_opens_while_its_question_is_posted_hides_nothing(db, shown, told, monkeypatch):
    def opens(*args):
        routes_actions._record_pr(db, ("root", "topic"), PR, "head1")

    monkeypatch.setattr(autopilot, "repeated_inbox_question", opens)
    ask = "Which title should the PR have?"
    mcp_server.need_user(ask, ref="pr_ready:topic", choice=True)
    assert told() == [] and [i.detail for i in shown()] == [ask]
    assert autopilot.question_card_ref(db, "root", autopilot.inbox_question(db, "root")[0]) is None


def test_typed_reply_ends_the_wait_for_a_card(db):
    """An open card holds only the work that depends on it, and only until the person answers in chat."""
    prepared(db)
    db.set_milestones("root", [("Other work", None, None, None)])
    mcp_server.need_user(ASK, ref="pr_ready:topic")
    root = db.get_agent("root")
    assert autopilot.on_stop(db, root, {})["decision"] == "block"
    assert db.mark("root", autopilot.QUESTION_NUDGED)
    assert autopilot.on_stop(db, root, {}) is None
    autopilot.user_spoke(db, root, "yes, go ahead")
    assert autopilot.on_stop(db, root, {})["decision"] == "block"
