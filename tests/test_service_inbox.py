"""service.inbox.items: one row per kind of thing that waits on a person."""

import json
import re
import time
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from brindle import (bus, company_identity, company_login, identity_lock, inbox_related, inbox_team, kb,
                     provider_homes, providers, signin_pause, visuals, workspaces)
from brindle.db import DB, Agent, Workspace
from brindle.pro import auth, review_queue, status as org_status
from brindle.service import inbox
from brindle.service.dto import InboxItemDTO, PersonDTO, WaitingApprovalDTO
from test_plans import asked
from plan_drafts import waiting_draft
from test_plan_versions import REPO, ROOT, building, clock, plan  # noqa: F401 - fixtures

_REAL_SIGNIN_CHECK = signin_pause.check


@pytest.mark.parametrize("kind", [
    pytest.param("question", marks=pytest.mark.variant("a stopped supervisor's question finds its project through its workspace")),
    inbox_team.COMMENT,
])
def test_items_enriches_visible_questions(db, tmp_path, monkeypatch, kind):
    repo = str(tmp_path)
    owner = "reader"
    question = "Does runbook.md cover certificate rotation?"
    monkeypatch.setattr(inbox, "_my_identity", lambda *_: (owner, None))
    # These check what is found, not how fast: a busy machine must not cut a lookup short.
    monkeypatch.setattr(inbox_related, "_BUDGET", 60)
    monkeypatch.setattr(inbox_related, "_SEARCH_BUDGET", 60)
    dotgit = tmp_path / ".git"
    gitdir = dotgit
    if kind == "question":
        dotgit.mkdir()
        worktree_gitdir = dotgit
    else:
        gitdir = tmp_path / "common.git"
        worktree_gitdir = gitdir / "worktrees" / "linked"
        worktree_gitdir.mkdir(parents=True)
        (worktree_gitdir / "commondir").write_text("../..\n")
        dotgit.write_text(f"gitdir: {worktree_gitdir}\n")
    (worktree_gitdir / "HEAD").write_text("ref: refs/heads/main\n")
    git_config = gitdir / "config"
    config_text = '[remote "origin"]\n\turl = https://example.com/team/project.git\n'
    git_config.write_text(config_text)
    source = kb.add_source(db, "example.com/team/project", "folder", repo)
    kb.sync(db, source)
    if kind == "question":
        db.add_workspace(Workspace("ws", repo, "Project", "main", "main", None, repo, None, "root", 1))
        db.add_agent(Agent("root", "ws", "supervisor", "claude", None, "interactive", "idle", "", None, 1))
        db.add_autopilot("root")
        db.update_autopilot("root", state="blocked", question=question)
        rows = [{"id": "ws", "branch": "main", "agents": [{"id": "root", "status": "idle"}]}]
    else:
        rows = []
        with db.tx() as c:
            c.execute("INSERT INTO visuals (id, root_id, repo_root, by_agent, kind, title, rev, created_at, updated_at)"
                      " VALUES ('plan','root',?,'root','plan','Certificate rotation',1,1,1)", (repo,))
            c.execute("INSERT INTO plans (id, root_id, rev, markdown, decisions, split, state, created_at, updated_at,"
                      " owner, library_doc_id) VALUES ('plan','root',1,'Certificate rotation','[]','[]','open',1,1,?,"
                      " 'ad_plan')", (owner,))
        monkeypatch.setitem(inbox_team._seen, owner, inbox_team._rows({"items": [
            {"kind": kind, "doc_id": "ad_plan", "item_key": "comment", "title": "Certificate rotation",
             "thread_id": 5, "excerpt": question},
        ]}))

    def read():
        return [i for i in inbox.items(db, None, snapshot_rows=rows) if i.kind == kind]

    empty, = read()
    assert empty.to_json()["related"] == []
    (tmp_path / "runbook.md").write_text("# Runbook\n\n## Certificates\n\nCertificate rotation uses the issuer.\n")
    kb.sync(db, source)
    item, = read()
    result, = item.to_json()["related"]
    assert result["target"]["repo"] == repo
    assert result["target"]["section"] == "Runbook > Certificates"
    assert result["snippet"] == "Certificate rotation uses the issuer."
    git_config.write_text(config_text + '[include]\n\tpath = elsewhere.config\n')
    unknown, = read()       # its project can't be told: links shown before may be another project's
    assert unknown.to_json()["related"] == []
    git_config.write_text(config_text)

    document = kb.document

    def switch_while_opening_document(*args, **kwargs):
        auth._write_marker()
        return document(*args, **kwargs)

    with patch.object(kb, "document", side_effect=switch_while_opening_document):
        assert read() == [item.model_copy(update={"related": None})]
    (tmp_path / "runbook.md").unlink()
    empty, = read()
    assert empty.to_json()["related"] == []
    inbox.dismiss_item(db, item.to_json())
    assert read() == []


@pytest.mark.parametrize("access", ["session", "shared_plan", "queue", "listing"])
def test_items_uses_verified_related_access(db, tmp_path, monkeypatch, access):
    repo = str(tmp_path)
    owner = "reader"
    name, org = "Current", "same"
    monkeypatch.setattr(inbox, "_my_identity", lambda *_: (owner, None))
    # These check what is found, not how fast: a busy machine must not cut a lookup short.
    monkeypatch.setattr(inbox_related, "_BUDGET", 60)
    monkeypatch.setattr(inbox_related, "_SEARCH_BUDGET", 60)
    monkeypatch.setattr(visuals, "enabled", lambda: True)
    monkeypatch.setattr(company_identity, "_setup", lambda: None)
    db.add_workspace(Workspace("ws", repo, "Project", "main", "main", None, repo, None, "root", 1))
    db.add_agent(Agent("root", "ws", "supervisor", "claude", None, "interactive", "idle", "", None, 1))
    db.add_autopilot("root")
    db.update_autopilot("root", state="blocked", question="Where is Certificate Rotation?")
    rows = [{"id": "ws", "branch": "main", "agents": [{"id": "root", "status": "idle"}]}]
    if access == "session":
        claude_home = provider_homes.source("claude")
        claude_home.mkdir(exist_ok=True)
        global_config = claude_home / ".claude.json"
        account = {"accountUuid": "original-user", "organizationUuid": org}
        global_config.write_text(json.dumps({"oauthAccount": account}))
        isolated_home = tmp_path / "brindle-claude"
        isolated_home.mkdir()
        (isolated_home / provider_homes.LOGIN_STARTED).touch()
        monkeypatch.setenv("BRINDLE_CLAUDE_CONFIG_HOME", str(isolated_home))
        monkeypatch.setattr(provider_homes, "_confirm", lambda *a, **kw: False)
        monkeypatch.setattr(company_identity, "_cache", {})
        monkeypatch.setattr(company_login, "which", lambda exe: exe)
        monkeypatch.setattr(company_login, "run_cmd", lambda *a, **kw: (
            0, json.dumps({"loggedIn": True, "orgName": name, "orgId": org}),
        ))
        db.add_agent(Agent("past", "ws", "supervisor", "claude", None, "interactive", "done", "", None, 1))
        db.update_agent("past", name="Certificate Rotation")
        monkeypatch.setattr(signin_pause, "_read_state", lambda: {"identity": {"past": "claude org Old name (same)"}})
        target = ("session", "past")
    else:
        with db.tx() as c:
            c.execute("INSERT INTO visuals (id, root_id, repo_root, by_agent, kind, title, rev, created_at, updated_at)"
                      " VALUES ('plan','past',?,'past','plan','Certificate Rotation',1,1,1)", (repo,))
            c.execute("INSERT INTO plans (id, root_id, rev, markdown, decisions, split, state, created_at, updated_at,"
                      " owner) VALUES ('plan','past',1,'Certificate Rotation','[]','[]','open',1,1,?)", (owner,))
            if access == "shared_plan":
                c.execute("INSERT INTO plan_shares (plan_id, doc_id, owner, remote_rev)"
                          " VALUES ('plan','doc_rotation',?,4)", (owner,))
            else:
                c.execute("UPDATE plans SET library_doc_id='doc_rotation' WHERE id='plan'")
        target = ("shared_plan", "doc_rotation")
        if access == "queue":
            monkeypatch.setattr(review_queue, "_seen", {})
            monkeypatch.setattr(review_queue, "_verified", {})
            reply = {"requests": [{"doc_id": target[1], "title": "Certificate Rotation"}]}
            client = SimpleNamespace(call=lambda *a, **kw: (200, reply))
            review_queue.poll(signed=(client, owner, None), signin=auth.signin_generation())
        elif access == "listing":
            from brindle.daemon import library_listings

            monkeypatch.setitem(library_listings._listings, ("backend", owner, "org", "", ()),
                                (time.monotonic(), [{"doc_id": target[1], "can_comment": True}],
                                 auth.signin_generation(), frozenset()))

    def read():
        item, = [i for i in inbox.items(db, None, snapshot_rows=rows) if i.kind == "question"]
        return [(r.target.kind, r.target.id) for r in item.related]

    def read_losing_access_after_the_match(lose):
        search = inbox_related.related

        def related(*args, **kwargs):
            results = search(*args, **kwargs)
            assert [(r.target.kind, r.target.id) for r in results] == [target]
            lose()
            return results

        with patch.object(inbox_related, "related", side_effect=related):
            return read()

    if access == "session":
        _REAL_SIGNIN_CHECK("claude", cache=True)
        with provider_homes.using("claude", str(tmp_path / "other-home")):
            name, org = "Another home", "other"
            _REAL_SIGNIN_CHECK("claude")
        with monkeypatch.context() as m:
            m.setattr(company_identity, "claude_identity", lambda *a: pytest.fail("Inbox must not probe Claude"))
            assert read() == [target]
            later = time.monotonic() + company_identity.CACHE_SECONDS + 1
            m.setattr(signin_pause, "time", SimpleNamespace(monotonic=lambda: later))
            global_config.write_text(json.dumps({"oauthAccount": account, "numStartups": 21}))
            assert read() == [target]
            # An empty list, not an omitted field: the app keeps the last results when the field is missing.
            assert read_losing_access_after_the_match(lambda: global_config.write_text(
                json.dumps({"oauthAccount": {**account, "accountUuid": "new-user"}}))) == []
            global_config.write_text(json.dumps({"oauthAccount": account}))
            assert read() == [target]
            source = kb.add_source(db, repo, "folder", repo)
            (tmp_path / "runbook.md").write_text("# Runbook\n\nCertificate rotation uses the issuer.\n")
            kb.sync(db, source)
            doc_id = db.conn.execute("SELECT id FROM kb_docs WHERE external_id='runbook.md'").fetchone()[0]
            document = kb.document

            def switch_while_opening(*args, **kwargs):
                global_config.write_text(json.dumps({"oauthAccount": {**account, "accountUuid": "new-user"}}))
                return document(*args, **kwargs)

            with patch.object(kb, "document", side_effect=switch_while_opening):
                assert read() == [("document", doc_id)]
            assert read() == [("document", doc_id)]
            (tmp_path / "runbook.md").unlink()
            global_config.write_text(json.dumps({"oauthAccount": account}))
            providers.invalidate_signed_in("claude")
            assert read() == []
    else:
        assert read() == [target]
        if access == "shared_plan":
            def unshare():
                with db.tx() as c:
                    c.execute("INSERT INTO plan_unshares (doc_id, owner, created_at) VALUES (?, ?, 2)",
                              (target[1], owner))

            assert read_losing_access_after_the_match(unshare) == []
            assert read() == [("local_plan", "plan")]
        if access == "queue":
            refused = (SimpleNamespace(call=lambda *a, **kw: (403, {})), owner, None)
            polls = [review_queue.poll(signed=refused, signin=auth.signin_generation()) for _ in range(2)]
            assert polls == [True, False]       # told once, so the app drops the links it shows
            assert read() == [("local_plan", "plan")]
            review_queue.poll(signed=(client, owner, None), signin=auth.signin_generation())
            assert read() == [target]
            # Unconfirmed for too long, the link goes; confirmed again, the app is told once.
            lapsed = review_queue.monotonic() + review_queue._READABLE_FOR
            monkeypatch.setattr(review_queue, "monotonic", lambda: lapsed)
            assert read() == [("local_plan", "plan")]
            polls = [review_queue.poll(signed=(client, owner, None), signin=auth.signin_generation()) for _ in range(2)]
            assert polls == [True, False]
            assert read() == [target]
            # Keep the same account, but replace its sign-in and the associated access proof.
            auth._write_marker()
            assert read() == [("local_plan", "plan")]
    owner, name, org = "another-reader", "Another", "other"
    if access == "session":
        _REAL_SIGNIN_CHECK("claude")
    assert read() == []


def test_inbox_actor_keeps_local_rows_after_same_org_sign_in_change(db, monkeypatch):
    from types import SimpleNamespace

    from starlette.requests import Request

    from brindle import codex_hook
    from brindle.daemon import routes_read
    from brindle.pro import license, review_queue

    monkeypatch.setattr(routes_read, "_shared_snapshot", lambda db, request: [])
    monkeypatch.setattr(codex_hook, "status", lambda: codex_hook.REMOVED)
    monkeypatch.setattr(license, "current", lambda **kwargs: SimpleNamespace(org_id="org", sub="b"))
    monkeypatch.setattr(review_queue, "waiting", lambda sub: [{"doc_id": "doc", "title": "Plan"}] if sub == "b" else [])
    monkeypatch.setitem(inbox_team._seen, "b", inbox_team._rows({"items": [
        {"kind": "direct", "item_key": "dm", "org": "org", "conv": "private"},
    ]}))

    def read(query):
        request = Request({"type": "http", "query_string": query})
        return {row["kind"] for row in routes_read.inbox_.__wrapped__(db, request)}

    current = read(b"expected_org=org&expected_sub=b")
    assert {"setup", "chat_direct", "review_requested"} <= current
    assert read(b"") == current
    local = current - {"chat_direct", "review_requested"}
    assert read(b"expected_org=org&expected_sub=a") == local
    assert read(b"expected_org=other&expected_sub=b") == local


def _worker(**fields):
    return lambda db, root, worker, mp: db.update_agent(worker, **fields)


def _proposal(db, root):
    db.add_autopilot(root)
    db.update_autopilot(root, proposal=json.dumps({"checks": ["pytest -q"], "rules": [], "at": time.time()}))


def _checks(db, root, worker, mp):
    _proposal(db, root)


def _locked_checks(db, root, worker, mp):
    _proposal(db, root)
    mp.setattr(identity_lock, "locked_by", lambda agent_id: "another@example.com")


def _two_asking(db, root, worker, mp):
    db.add_agent(Agent("r2", db.get_agent(root).workspace_id, "supervisor", "claude", None,
                       "interactive", "idle", "@3", None, time.time()))
    for r in (root, "r2"):
        db.add_autopilot(r)
        db.update_autopilot(r, state="blocked", question="Which target?", note="Which target?")


def _login(db, root, worker, mp):
    db.set_login_state(root, state="auth_paused", refresh_cmd="aws sso login")


def _notice(db, root, worker, mp):
    org_status.save(org_status.Saved(org_id="org1", status=org_status.Status(
        notices=[{"id": "n1", "text": "maintenance tonight", "from_role": "admin",
                  "at": None, "scope": "org"}])))


@pytest.mark.parametrize("kind, setup, expected", [
    # Live: a Codex worker whose brief wasn't delivered read "Codex needs a sign-in", signed in or not.
    ("failed", _worker(provider="codex", status="failed", failed_why="delivery"), [("w1", None)]),
    ("question", _two_asking, [("r1", "Which target?"), ("r2", "Which target?")]),
    pytest.param("proposed_checks", _locked_checks, [],
                 marks=pytest.mark.variant("Check proposals locked to another identity must not appear as answerable inbox items")),
    ("login", _login, [("r1", "aws sso login")]),
])
def test_items_has_a_row_for_each_kind(db, repo, monkeypatch, tmp_path, kind, setup, expected):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(org_status, "_org_id", lambda: "org1")
    ws = workspaces.create(db, str(repo), "feat/inbox").workspace
    now = time.time()
    db.add_agent(Agent("r1", ws.id, "supervisor", "claude", None, "interactive", "idle", "@1", None, now))
    db.add_agent(Agent("w1", ws.id, "developer", "claude", "r1", "assign", "idle", "@2", None, now))
    setup(db, "r1", "w1", monkeypatch)
    got = [i for i in inbox.items(db, str(repo), panes={"@1": True, "@2": True, "@3": True})
           if i.kind == kind]
    assert sorted((i.agent_id, i.detail) for i in got) == expected
    # Each agent's item links into its session; a sign-in carries the login the app can start.
    assert all(i.root_id == {"r2": "r2"}.get(i.agent_id, "r1") for i in got if i.agent_id)
    assert all(i.action.path == "/v1/providers/claude/login" for i in got if kind == "credentials")
    assert all(i.action is None for i in got if kind == "failed")
    assert all((i.fix, i.action.path) == ("codex_hook_trust", "/v1/setup/codex-hook") for i in got if kind == "setup")


def _session(db, repo, *workers):
    """r1 on autopilot, with ``workers`` as (id, provider)."""
    ws = workspaces.create(db, str(repo), "feat/paused").workspace
    db.add_agent(Agent("r1", ws.id, "supervisor", "claude", None, "interactive", "idle", "@1", None, 1))
    for name, provider in workers:
        db.add_agent(Agent(name, ws.id, "developer", provider, "r1", "assign", "idle", "@2", None, 1))
    db.add_autopilot("r1")

    def cards(*kinds):
        return [i for i in inbox.items(db, str(repo), panes={"@1": True, "@2": True}) if i.kind in kinds]
    return cards


@pytest.mark.parametrize("question, prompt", [
    pytest.param("Which database should we use for the cache?", "Which database?",
                 marks=pytest.mark.variant("an abbreviated menu cannot hide or settle a differently worded question")),
    pytest.param("We need to choose a cache store.\nWhich database?", "We need to choose a cache store.\nWhich database?",
                 marks=pytest.mark.variant("a menu flattens the line breaks of the question it settles")),
])
def test_question_context_supervisor_menu(db, repo, monkeypatch, question, prompt):
    from brindle import autopilot, tmux

    cards = _session(db, repo)
    monkeypatch.setattr(tmux, "capture", lambda *args, **kwargs:
                        f"{prompt}\n\n❯ 1. Redis\n  2. SQLite\n\nEnter to select · ↑/↓ to navigate · Esc to cancel")
    monkeypatch.setattr(tmux, "send_keys", lambda *args, **kwargs: None)
    autopilot.need_user(db, "r1", question, ask=True)
    db.set_status("r1", "waiting")
    shown = cards("question")
    [menu] = [card for card in shown if card.choices]
    assert [card.detail for card in shown if not card.choices] == ([] if prompt == question else [question])
    if prompt == question:
        # Reopening the same question leaves the pane unchanged but invalidates the old card.
        autopilot.answered(db, "r1")
        autopilot.need_user(db, "r1", question, ask=True)
        with pytest.raises(inbox.ServiceError) as stale:
            inbox.choose_answer(db, "r1", menu.request_id, choice="1")
        assert stale.value.code == "conflict"
        assert db.get_autopilot("r1").question == question
        [menu] = cards("question")
    inbox.choose_answer(db, "r1", menu.request_id, choice="1")
    # Different words alone don't authorize clearing a potentially unrelated question.
    assert db.get_autopilot("r1").question == (None if prompt == question else question)


def test_question_context_follows_the_asking_worker(db, repo, monkeypatch):
    from brindle import agents, autopilot, tmux, worker_prompts

    _session(db, repo, ("w1", "claude"), ("w2", "claude"))
    ws = db.get_workspace(db.get_agent("r1").workspace_id)

    def cards(kind):
        rows = [{"id": ws.id, "branch": ws.branch, "agents": [
            {"id": a.id, "status": a.status} for a in db.list_agents(ws.id)]}]
        return [i for i in inbox.items(db, str(repo), snapshot_rows=rows) if i.kind == kind]

    db.update_agent("r1", name="Release")
    db.update_autopilot("r1", goal="Ship the cache\nDetails of the release")
    db.update_agent("w1", task="Choose storage\nLong implementation brief")
    prompt = "Which database?"
    monkeypatch.setattr(agents, "send_message", lambda *args, **kwargs: None)
    monkeypatch.setattr(worker_prompts, "_supervisor", lambda *args: None)
    monkeypatch.setattr(tmux, "capture", lambda *args, **kwargs:
                        f"{prompt}\n\n❯ 1. Redis\n  2. SQLite\n  3. Type something.\n\nEnter to select · ↑/↓ to navigate · Esc to cancel")
    autopilot.need_user(db, "r1", prompt, ask=True, asked_by="w1")
    db.set_status("w1", "waiting")
    [menu] = cards("question")
    assert menu.choices and menu.agent_id == "w1"
    assert (menu.worker_name, menu.worker_task) == ("developer", "Choose storage")
    # Another worker raising the same decision doesn't take it over.
    autopilot.need_user(db, "r1", prompt, ask=True, asked_by="w2")
    assert cards("question") == [menu]
    question = "Release constraints. " * 26 + "Which region?"
    autopilot.need_user(db, "r1", question, ask=True, asked_by="w1")
    [other] = [i for i in cards("question") if not i.choices]
    assert other.detail == question
    assert (other.session_title, other.session_repo, other.session_goal) == ("Release", str(repo), "Ship the cache")
    assert (other.agent_id, other.worker_name, other.worker_task) == ("r1", "developer", "Choose storage")

    # A provider without a selectable Claude menu leaves its question on a waiting card.
    db.update_agent("w1", provider="codex")
    prompt = question.replace("region", "cluster")
    [waiting] = cards("waiting")
    assert prompt in waiting.detail
    assert waiting.worker_task == "Choose storage"
    prompt = question
    assert not cards("waiting")
    [active] = cards("question")
    assert active.request_id == other.request_id
    # A supervisor's own terminal doesn't go through worker prompt routing.
    db.set_status("w1", "idle")
    db.update_agent("r1", provider="codex")
    db.set_status("r1", "waiting")
    prompt = "Before we deploy in both\nregions, which database?"
    [waiting] = cards("waiting")
    assert " ".join(prompt.split()) in waiting.detail
    autopilot.need_user(db, "r1", prompt, ask=True)
    assert not cards("waiting")


def test_brindle_pause_says_why_and_stays_until_released(db, repo):
    from brindle import autopilot
    from brindle.service.errors import ServiceError

    cards = _session(db, repo)
    autopilot.need_user(db, "r1", "Which target?", ask=True)
    assert [(i.kind, i.detail) for i in cards("paused", "question")] == [("question", "Which target?")]
    # brindle stops the session while the question is still open: both wait.
    db.update_autopilot("r1", note="The completion audit ran 3 times")
    assert {(i.kind, i.detail) for i in cards("paused", "question")} == {
        ("question", "Which target?"), ("paused", "The completion audit ran 3 times")}
    autopilot.need_user(db, "r1", "Over budget: $5 of $5 spent")
    [card] = cards("paused", "question")
    assert (card.kind, card.detail, card.inbox_group) == ("paused", "Over budget: $5 of $5 spent", inbox_team.NEEDS_YOU)
    with pytest.raises(ServiceError):
        inbox.dismiss_item(db, card.to_json())
    assert cards("paused") == [card]
    autopilot.user_spoke(db, db.get_agent("r1"))
    assert cards("paused", "question") == []
    # Its own agent failing: the generic failure card doesn't stand in for the reason.
    db.update_agent("r1", failed_why="model")
    db.set_status("r1", "failed")
    autopilot.need_user(db, "r1", "The model needs attention for agent r1")
    assert {(i.kind, i.detail) for i in cards("paused", "failed")} >= {("paused", "The model needs attention for agent r1")}
    assert len(cards("paused", "failed")) == 2


def test_one_credentials_card_per_provider(db, repo, monkeypatch):
    from brindle import autopilot

    clock = [100.0]
    monkeypatch.setattr("brindle.db.time", SimpleNamespace(time=lambda: clock[0]))
    cards = _session(db, repo, ("w1", "claude"), ("w2", "claude"), ("w3", "codex"))

    def fail(name):
        clock[0] += 1
        db.update_agent(name, failed_why="auth")
        db.set_status(name, "failed")

    def shown():
        return sorted((i.kind, i.agent_id) for i in cards("credentials", "paused"))

    for name in ("w1", "w2", "w3"):
        fail(name)
    assert shown() == [("credentials", "w2"), ("credentials", "w3")]
    # The session's own failure also pauses it, and the pause has its own card.
    fail("r1")
    autopilot.need_user(db, "r1", "Credentials need attention for agent r1: 401")
    assert shown() == [("credentials", "r1"), ("credentials", "w3"), ("paused", "r1")]
    # Done settles every agent the card stood for, but not the session's pause.
    inbox.dismiss_item(db, next(i for i in cards("credentials") if i.agent_id == "r1").to_json())
    assert shown() == [("credentials", "w3"), ("paused", "r1")]
    db.set_status("w1", "processing")
    fail("w1")
    assert shown() == [("credentials", "w1"), ("credentials", "w3"), ("paused", "r1")]


def test_credentials_cards_are_kept_apart_by_route(db, repo, tmp_path, monkeypatch):
    """One provider, but no one sign-in recovers them all: each profile's own key, and one name's key per repo.
    Each card carries its own route's repair, never a sign-in for a key and never the key."""
    from brindle import agents

    for name in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN", "CLAUDE_CODE_USE_BEDROCK"):
        monkeypatch.delenv(name, raising=False)
    other = tmp_path / "other"

    def profile(root, name, *lines, provider="claude"):
        path = root / ".brindle" / "agents" / f"{name}.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("\n".join(["---", f"name: {name}", f"provider: {provider}", *lines, "---", "Work."]))

    profile(repo, "keyed", "auth: api_key", "env.ANTHROPIC_API_KEY: key-one")
    profile(repo, "keyed-too", "auth: api_key", "env.ANTHROPIC_API_KEY: key-two")
    profile(other, "keyed", "auth: api_key", "env.ANTHROPIC_API_KEY: key-three")
    profile(repo, "saved", "auth: api_key")     # `brindle keys`' own
    for ws, root in (("here", repo), ("there", other)):
        db.add_workspace(Workspace(ws, str(root), ws, "root", ws, "main", str(root), None, "s", 1))
    for at, (name, ws, of) in enumerate([("login", "here", "developer"), ("a", "here", "keyed"), ("a2", "here", "keyed"),
                                         ("b", "here", "keyed-too"), ("c", "there", "keyed"), ("d", "here", "saved"),
                                         # Their profiles can't be read: nothing says one sign-in answers both.
                                         ("lost", "here", "gone"), ("lost2", "here", "gone")], start=100):
        db.add_agent(Agent(name, ws, of, "claude", None, "assign", "failed", "@2", None, 1))
        db.update_agent(name, failed_why="auth", status_since=at)
    # On brindle's own Claude login: the person's own, which "login" uses, is another.
    db.add_agent(Agent("isolated", "here", "developer", "claude", None, "assign", "failed", "@2", None, 1,
                       config_home=str(tmp_path / "claude-home")))
    db.update_agent("isolated", failed_why="auth", status_since=99)

    def cards():
        rows = [{"id": ws.id, "branch": ws.branch, "agents": [{"id": a.id, "status": a.status, "failed_why": a.failed_why}
                 for a in db.list_agents(ws.id)]} for ws in db.find_workspaces()]
        return {i.agent_id: i for i in inbox.items(db, None, snapshot_rows=rows) if i.kind == "credentials"}

    left = {"isolated", "login", "a2", "b", "c", "d", "lost", "lost2"}
    shown = cards()
    assert set(shown) == left
    for name, of in (("a2", "keyed"), ("b", "keyed-too"), ("c", "keyed"), ("d", "saved")):
        repair = shown[name].preflight
        assert shown[name].action is None and (repair.kind, repair.id) == ("key", "key.ANTHROPIC_API_KEY")
        assert of in repair.title and "key-" not in json.dumps(shown[name].to_json())
        # brindle can replace only the key it stores: the profile's own wins over that one.
        assert (repair.action and repair.action.path) == ("/v1/keys/ANTHROPIC_API_KEY" if name == "d" else None)
    for name in ("login", "isolated"):
        assert shown[name].preflight.action.path == shown[name].action.path == "/v1/providers/claude/login"
        assert shown[name].preflight.action.body == {"repo": str(repo), "profile": "developer", "agent": name}
    # Claude's cloud setting in brindle's environment: Claude runs on that login, Codex still on its own key.
    profile(repo, "codex-keyed", "env.OPENAI_API_KEY: key-four", provider="codex")
    db.add_agent(Agent("codex", "here", "codex-keyed", "codex", None, "assign", "failed", "@2", None, 1))
    db.update_agent("codex", failed_why="auth", status_since=1)
    # Signed in with ChatGPT, an interactive pane runs on that, not on the key beside it: sign in again.
    (tmp_path / "codex-own").mkdir()
    (tmp_path / "codex-own" / "auth.json").write_text(json.dumps({"auth_mode": "chatgpt"}))
    with monkeypatch.context() as chatgpt:
        chatgpt.setenv("CODEX_HOME", str(tmp_path / "codex-own"))
        assert cards()["codex"].preflight.kind == "signin"
    with monkeypatch.context() as cloud:
        cloud.setenv("CLAUDE_CODE_USE_BEDROCK", "1")
        shown = cards()
        assert (shown["codex"].preflight.kind, shown["codex"].preflight.id) == ("key", "key.OPENAI_API_KEY")
        assert shown["a2"].preflight.kind == "signin"
    # Claude Code's own managed settings strip the profile's key at launch: replacing it would repair nothing.
    # They say nothing of an agent still on Codex, whose profile was moved to Claude after it failed.
    settings = tmp_path / "managed-settings.json"
    settings.write_text(json.dumps({"apiKeyHelper": "/bin/true"}))
    profile(repo, "codex-keyed", "env.OPENAI_API_KEY: key-four")
    with monkeypatch.context() as org:
        org.setenv("BRINDLE_CLAUDE_MANAGED_SETTINGS", str(settings))
        assert agents.launch_identity(db.get_agent("a2"), db.get_workspace("here"))[0]["ANTHROPIC_API_KEY"] == ""
        shown = cards()
        assert shown["a2"].preflight.kind == "signin"
        assert (shown["codex"].preflight.kind, shown["codex"].preflight.id) == ("key", "key.OPENAI_API_KEY")
    left.add("codex")
    # Each settles its own route only ("a2" with the older failure on its key), whatever failed before it.
    for name in ("lost2", "c", "a2"):
        inbox.dismiss_item(db, cards()[name].to_json())
        left.remove(name)
        assert set(cards()) == left


@pytest.mark.variant("catches a dismiss that approves or answers the permission ask or plan it hides")
def test_dismiss_persists_without_answering_permission_or_plan(db, repo, monkeypatch):
    from brindle import permissions, tmux
    from brindle.daemon import holds
    from brindle.daemon.routes_actions import inbox_action
    from brindle.service import permissions as svc_permissions

    ws = workspaces.create(db, str(repo), "feat/dismiss").workspace
    db.add_agent(Agent("r1", ws.id, "supervisor", "claude", None, "interactive", "idle", "@1", None, time.time()))
    db.add_agent(Agent("w1", ws.id, "developer", "claude", "r1", "assign", "waiting", "@2", None, time.time()))
    db.update_agent("r1", name="Storage rollout")
    db.update_agent("w1", plan_first=1, plan_state="proposed", plan_text="Keep the database")
    live = holds.Holds(clock=lambda: 100.0)
    monkeypatch.setattr(holds, "HOLDS", live)
    monkeypatch.setattr(inbox, "HOLDS", live)
    panes = tmux.PaneSnapshot()
    panes.update({"@1": True, "@2": True})
    monkeypatch.setattr(tmux, "list_panes", lambda: panes)
    req = permissions.Request("claude", "bash", "Bash", command="npm test")
    db.add_permission_request("w1", "ask-1", json.dumps(req.to_dict()), "", None, "hook")
    digest = permissions.request_digest(json.dumps(req.to_dict()), None)
    live.register("w1", "ask-1", digest, "nonce", 200.0)
    cards = [i for i in inbox.items(db, str(repo)) if i.kind in ("permission", "plan")]
    assert {i.kind for i in cards} == {"permission"}
    assert [(i.root_id, i.session_title, i.session_repo) for i in cards] == [("r1", "Storage rollout", str(repo))]
    assert svc_permissions.asks(db, str(repo))
    before = dict(db.permission_requests_of("w1")[0])
    for item in cards:
        inbox_action(db, {"id": "w1", "action": "dismiss"}, {"item": item.to_json()})
    restarted = DB(db.path)
    try:
        assert not [i for i in inbox.items(restarted, str(repo)) if i.kind in ("permission", "plan")]
        assert svc_permissions.asks(restarted, str(repo)) == []
        assert dict(restarted.permission_requests_of("w1")[0]) == before
        assert live.held("w1", "ask-1").answer is None
        assert restarted.get_agent("w1").plan_state == "proposed"
        # A different request still needs its own attention.
        restarted.add_permission_request("w1", "ask-2", json.dumps(req.to_dict()), "", None, "hook")
        live.register("w1", "ask-2", digest, "nonce", 200.0)
        assert {i.kind for i in inbox.items(restarted, str(repo)) if i.kind in ("permission", "plan")} == {"permission"}
        assert [a.request_id for g in svc_permissions.asks(restarted, str(repo)) for a in g.items] == ["ask-2"]
    finally:
        restarted.conn.close()


@pytest.mark.parametrize("kind", ["login"])
def test_dismissal_only_hides_the_current_occurrence(db, repo, kind, monkeypatch):
    from types import SimpleNamespace

    from brindle import agents, autopilot
    from brindle.daemon.routes_actions import inbox_action

    ws = workspaces.create(db, str(repo), "feat/recurring-inbox").workspace
    clock = [100.0]
    monkeypatch.setattr("brindle.db.time", SimpleNamespace(time=lambda: clock[0]))
    db.add_agent(Agent("r1", ws.id, "supervisor", "claude", None, "interactive", "idle", "@1", None, time.time()))
    db.add_autopilot("r1")

    def start(database, question):
        if kind == "question":
            autopilot.need_user(database, "r1", question, ask=True)
        elif kind == "waiting":
            database.set_status("r1", "waiting")
        else:
            database.set_login_state("r1", state="auth_paused", refresh_cmd="aws sso login")

    def cards(database):
        return [i for i in inbox.items(database, str(repo), panes={"@1": True}) if i.kind == kind]

    start(db, "May I commit the change?")
    first = cards(db)[0]
    inbox_action(db, {"id": "r1", "action": "dismiss"}, {"item": first.to_json()})
    restarted = DB(db.path)
    try:
        assert cards(restarted) == []
        start(restarted, "May I commit the change?")
        assert cards(restarted) == []
        for question in ("Which deployment target should I use?", "May I commit the change?"):
            clock[0] += 1
            if kind == "question":
                agents.handle_hook(restarted, "r1", "prompt-submit", {"prompt": "yes"})
            elif kind == "waiting":
                restarted.set_status("r1", "processing")
            else:
                restarted.set_login_state("r1", state="ok")
            clock[0] += 1
            start(restarted, question)
            assert len(cards(restarted)) == 1
            # Replaying the old dismissal cannot hide a distinct request, even with identical text.
            inbox_action(restarted, {"id": "r1", "action": "dismiss"}, {"item": first.to_json()})
            current = cards(restarted)
            assert len(current) == 1
            inbox_action(restarted, {"id": "r1", "action": "dismiss"}, {"item": current[0].to_json()})
    finally:
        restarted.conn.close()


@pytest.mark.variant("presentation fields added later must not revive a dismissed card")
def test_dismissal_key_ignores_presentation_fields(db):
    before = InboxItemDTO(kind="visual", reason="visual is ready", visual_id="v_1", root_id="r1")
    after = before.model_copy(update={"visual_has_choice": False, "held_tasks": 2})
    assert inbox._dismiss_key(after) == inbox._dismiss_key(before)


@pytest.mark.variant("progress on a dismissed version stays hidden, a new version doesn't")
def test_dismissing_waiting_approval_hides_only_the_version_shown(db, monkeypatch):
    waiting = WaitingApprovalDTO(plan="v_audit", version=1, waiting_on=[PersonDTO(sub="ana")], approved_by=[])
    row = InboxItemDTO(kind="waiting_approval", reason="Approval requested", detail="Audit log", root_id="sup1",
                       waiting_approval=waiting)
    monkeypatch.setattr(inbox, "_team_items", lambda *_: [row])

    def cards():
        return [item.waiting_approval.version for item in inbox.items(db, None, snapshot_rows=[])
                if item.waiting_approval is not None]

    assert cards() == [1]
    inbox.dismiss_item(db, row.to_json())
    row = row.model_copy(update={"waiting_approval": waiting.model_copy(update={"holding_up": "The build"})})
    assert cards() == []

    row = row.model_copy(update={"waiting_approval": waiting.model_copy(update={"version": 2})})
    assert cards() == [2]


def test_a_user_prompt_clears_the_question_card_but_a_brindle_message_does_not(db, repo, monkeypatch):
    from brindle import agents, autopilot, supervisor_state

    monkeypatch.setattr(agents, "flush", lambda *args: False)
    ws = workspaces.create(db, str(repo), "feat/ask").workspace
    db.add_agent(Agent("r1", ws.id, "supervisor", "claude", None, "interactive", "idle", "@1", None, time.time()))
    db.add_agent(Agent("w1", ws.id, "developer", "claude", "r1", "assign", "idle", "@2", None, time.time()))
    db.add_autopilot("r1")
    autopilot.need_user(db, "r1", "Commit .brindle/.gitignore?", ask=True)

    def cards():
        return [i for i in inbox.items(db, str(repo), panes={"@1": True}) if i.kind == "question"]

    db.enqueue("r1", "Assigned task finished.", "w1")
    db.pop_pending("r1")
    agents.handle_hook(db, "r1", "prompt-submit", {"prompt": "Assigned task finished.\n"})
    assert [i.agent_id for i in cards()] == ["r1"]
    [original] = cards()
    assert autopilot.need_user(db, "r1", "Commit .brindle/.gitignore?", ask=True, asked_by="w1") is None
    assert autopilot.repeated_inbox_question(db, "r1", "Commit .brindle/.gitignore?") == (f"r1:{original.request_id}", "r1")
    assert not autopilot.answered(db, "r1", asked_by="w1")
    assert cards() == [original]
    agents.handle_hook(db, "r1", "prompt-submit", {"prompt": "Which change do you mean?"})
    assert cards() == []
    assert db.get_autopilot("r1").question is None
    assert autopilot.need_user(db, "r1", "Commit .brindle/.gitignore?", ask=True)
    assert cards()
    agents.handle_hook(db, "r1", "prompt-submit", {"prompt": "yes, commit it"})
    autopilot.answered(db, "r1")
    assert autopilot.need_user(db, "r1", "Commit .brindle/.gitignore?", ask=True)
    assert cards()
    assert autopilot.need_user(db, "r1", "Which branch should I use?", ask=True, asked_by="w1")
    [card] = cards()
    db.conn.execute("INSERT INTO inbox_dismissed (key) VALUES (?)", (inbox._dismiss_key(card),))
    assert cards() == []
    assert autopilot.need_user(db, "r1", "Which branch should I use?", ask=True, asked_by="w1")
    [reasked] = cards()
    assert reasked.request_id != card.request_id
    card = reasked
    inbox.dismiss_item(db, card.to_json())
    inbox.dismiss_item(db, card.to_json())
    notices = db.conn.execute("SELECT agent_id, body FROM inbox WHERE agent_id='w1'").fetchall()
    assert len(notices) == 1
    assert "without answering" in notices[0]["body"]
    history = supervisor_state.refresh(db, "r1")
    assert history["questions"] == []
    assert "Which branch should I use?" not in {question["text"] for question in history["answered"]}
    assert autopilot.need_user(db, "r1", "Which branch should I use?", ask=True, asked_by="w1")
    assert cards()[0].request_id != card.request_id

    def deliver_and_start_next_question(*args, **kwargs):
        # A native runner can take the queued input before the delivery call returns.
        autopilot.user_spoke(db, db.get_agent("r1"))
        autopilot.need_user(db, "r1", "Which tag should I use?", ask=True)
        return "queued"

    monkeypatch.setattr(agents, "send_answer", deliver_and_start_next_question)
    assert autopilot.need_user(db, "r1", "Which release should I use?", ask=True)
    [release] = cards()
    inbox.answer_question(db, "r1", "The next stable release", release.request_id)
    assert [item.detail for item in cards()] == ["Which tag should I use?"]
    assert autopilot.need_user(db, "r1", "Which release should I use?", ask=True)
    assert cards()[0].request_id != release.request_id


def test_choice_visual_is_the_sessions_only_prompt(db, repo, monkeypatch):
    from brindle import agents, autopilot, visual_offers, visuals

    monkeypatch.setenv("BRINDLE_VISUALS", "1")
    monkeypatch.setattr(visual_offers, "consume", lambda c, root, kind: None)
    monkeypatch.setattr(agents, "send_message", lambda *args, **kwargs: None)
    ws = workspaces.create(db, str(repo), "feat/choice").workspace
    now = time.time()
    root = Agent("r1", ws.id, "supervisor", "claude", None, "interactive", "processing", "@1", None, now)
    db.add_agent(root)
    db.add_agent(Agent("r2", ws.id, "supervisor", "codex", None, "interactive", "waiting", "@2", None, now))
    db.add_autopilot(root.id)
    ref = autopilot.need_user(db, root.id, "Which release flow?", ask=True)
    _login(db, root.id, None, monkeypatch)

    def cards():
        return inbox.items(db, str(repo), panes={"@1": True, "@2": True})

    visual = visuals.publish(db, root, "Release flow", "<p>Release flow</p>", "Which release flow?",
                             [{"id": "tag", "label": "Tag first"}, {"id": "gate", "label": "Gate on CI"}],
                             question_ref=ref)
    db.update_agent(root.id, status="waiting")
    visuals.mark_read(db, visual["id"], visual["rev"])

    with monkeypatch.context() as pane:
        pane.setattr(inbox, "_pane_question", lambda a, screen=None: inbox.prompt_answer.QuestionMenu(
            "Which release flow?", [("1", "Tag first"), ("2", "Gate on CI")], None) if a.id == root.id else None)
        assert sorted(i.kind for i in cards() if i.root_id == root.id) == ["login", "visual"]

    pending = cards()
    # The visual replaces the bound question. The pane started waiting separately.
    assert sorted(i.kind for i in pending if i.root_id == root.id) == ["login", "visual", "waiting"]
    assert any(i.kind == "waiting" and i.root_id == "r2" for i in pending)

    [visual_card] = [i for i in pending if i.visual_id == visual["id"]]
    marker = inbox._dismiss_key(visual_card, legacy=True)
    db.conn.execute("INSERT INTO inbox_dismissed (key) VALUES (?)", (marker,))
    assert sorted(i.kind for i in cards() if i.root_id == root.id) == ["login", "question", "waiting"]
    db.conn.execute("DELETE FROM inbox_dismissed WHERE key=?", (marker,))

    # A dismissal persisted before the session's question was released.
    db.conn.execute("UPDATE visuals SET dismissed_rev=rev WHERE id=?", (visual["id"],))
    assert sorted(i.kind for i in cards() if i.root_id == root.id) == ["login", "question", "waiting"]
    db.conn.execute("UPDATE visuals SET dismissed_rev=0 WHERE id=?", (visual["id"],))

    during_delivery = []

    def deliver_dismissal(*args, **kwargs):
        during_delivery.append(sorted(i.kind for i in cards() if i.root_id == root.id))

    monkeypatch.setattr(agents, "flush", deliver_dismissal)
    visuals.dismiss(db, visual["id"], visual["rev"])
    assert during_delivery == [["login", "waiting"]]
    assert sorted(i.kind for i in cards() if i.root_id == root.id) == ["login", "waiting"]


@pytest.mark.variant("the reported bug: other tests reach this card but assert nothing of what it tells the person")
@pytest.mark.parametrize("count, repos, workers, detail, reasons", [
    (2, 2, 0, "Keep existing behavior", 1),
])
def test_plan_offer_explains_current_paused_session(db, tmp_path, monkeypatch,
                                                   count, repos, workers, detail, reasons):
    from brindle import autopilot

    monkeypatch.setattr("brindle.daemon.holds.app_connected", lambda: True)
    repo = str(tmp_path)
    db.add_workspace(Workspace("ws", repo, "project", "root", "main", None, repo, None, "", 0))
    db.add_agent(Agent("r1", "ws", "supervisor", "claude", None, "interactive", "paused", "", None,
                       0))
    db.update_agent("r1", name="Storage rollout")
    db.add_autopilot("r1")
    db.update_autopilot("r1", goal="Ship storage", detail=detail, offer_goal_at=10)
    db.set_milestones("r1", [(f"Step {i}", None, None, None, "web" if repos == 2 and i == 0 else None)
                              for i in range(count)])
    # Workers from an older goal and non-worker agents do not count toward this offer.
    for i in range(workers + 2):
        db.add_agent(Agent(f"w{i}", "ws", "developer", "claude", "r1",
                           "interactive" if i == workers + 1 else "assign", "exited", "", None,
                           0 if i == workers else 11))
    autopilot.consider_plan_offer(db, "r1")
    monkeypatch.setattr(inbox.view, "snapshot", lambda *a, **k: [])

    def card():
        return next(i for i in inbox.items(db, repo) if i.kind == "plan_offer")

    first = card()
    context = first.model_dump().get("plan_offer")
    assert context is not None
    assert (context["session_name"], context["goal"], context["detail"]) == (
        "Storage rollout", "Ship storage", detail)
    assert (context["repos"], context["workers"], len(context["reasons"])) == (repos, workers, reasons)
    assert context["milestones"] == [{"title": f"Step {i}", "verified": False} for i in range(count)]
    db.record_check(db.milestones("r1")[0].id, True, "done")
    db.update_agent("r1", name="Storage launch")
    current = card()
    assert current.plan_offer.session_name == "Storage launch"
    assert [m.verified for m in current.plan_offer.milestones] == [True] + [False] * (count - 1)
    assert (current.root_id, current.request_id) == ("r1", first.request_id)


@pytest.fixture
def inbox_plan(db, tmp_path, monkeypatch):
    from brindle import agents, plans, visual_offers
    from brindle.pro import shared_docs

    monkeypatch.setenv("BRINDLE_VISUALS", "1")
    monkeypatch.setattr("brindle.daemon.holds.app_connected", lambda: True)
    monkeypatch.setattr(agents, "flush", lambda *args: None)
    monkeypatch.setattr(shared_docs, "sync", lambda *args, **kwargs: {})
    monkeypatch.setattr(inbox, "_my_identity", lambda *_: ("owner", None))
    repo = str(tmp_path)
    db.add_workspace(Workspace("ws", repo, "project", "root", "main", None, repo, None, "", 0))
    root = Agent("r1", "ws", "supervisor", "claude", None, "interactive", "idle", "", None, 0)
    db.add_agent(root)
    visual_offers.person_spoke(db, root, "Make a planning doc.")
    markdown = "# Rollout\n\n## Schedule\n\nStart with one team."
    plan_id = plans.propose(db, root, markdown, plan_id=waiting_draft(db))["id"]
    return root, markdown, plan_id


@pytest.mark.parametrize("action", [
    pytest.param("held_approval", marks=pytest.mark.variant("the owner's approval is saved while reviewers sign off")),
    pytest.param("revised", marks=pytest.mark.variant("old objections still gate the build without re-announcing them")),
])
def test_plan_notification_clears(db, tmp_path, monkeypatch, inbox_plan, action):
    from brindle import inbox_team, plan_docs, plans, visuals
    from brindle.approval_sources import PERSON_IN_APP

    root, markdown, plan_id = inbox_plan
    review = {"rev": 1, "reviewers": [{"sub": "reviewer", "required": True}],
              "policy_reviewers": [], "sign_offs": []}

    def sync_review(rev, *, freeze=True):
        with db.tx() as c:
            c.execute("INSERT INTO plan_shares (plan_id, doc_id, owner, local_rev, remote_rev, review)"
                      " VALUES (?, 'doc', 'owner', ?, ?, ?) ON CONFLICT(plan_id) DO UPDATE"
                      " SET local_rev=excluded.local_rev, remote_rev=excluded.remote_rev, review=excluded.review",
                      (plan_id, rev, rev, json.dumps(review)))
        if freeze:
            asked(db, plan_id)

    def cards():
        return {i.kind for i in inbox.items(db, str(tmp_path), snapshot_rows=[])
                if i.visual_id == plan_id or i.doc == "doc"}

    sync_review(1, freeze=action != "held_approval")
    if action == "held_approval":
        assert cards() == {"visual"}
        asked(db, plan_id)
        # The team feed can arrive separately from the plan sync. Its aggregate progress
        # would repeat the shelf row while this version still needs an approver.
        monkeypatch.setitem(inbox_team._seen, "owner", inbox_team._rows({"items": [{
            "kind": "signed_off", "item_key": "signoff:doc:1:maya", "created_at": 1,
            "doc_id": "doc", "title": "Rollout", "rev": 1, "signer": {"sub": "maya", "name": "Maya"},
            "signed": 1, "required": 2, "waiting": [{"sub": "reviewer"}],
        }]}))
        assert cards() == {"waiting_approval"}
        plans.decide(db, plan_id, 1, True, approval=PERSON_IN_APP, then_build=True)
        assert plans.gate(db, plans.get(db, plan_id))["approval_held"]
        assert cards() == {"waiting_approval"}
        waiting = next(i for i in inbox.items(db, str(tmp_path), snapshot_rows=[])
                       if i.kind == "waiting_approval")
        assert (waiting.doc, waiting.root_id, waiting.waiting_approval.plan) == ("doc", root.id, plan_id)
        assert [p.sub for p in waiting.waiting_approval.waiting_on] == ["reviewer"]
        # A narrowed Inbox must scope the plan before reading its review state.
        db.conn.execute("UPDATE plan_shares SET review='invalid' WHERE plan_id=?", (plan_id,))
        assert not any(i.kind == "waiting_approval" for i in inbox.items(db, "/other", snapshot_rows=[]))
        monkeypatch.setitem(inbox_team._seen, "owner", [])
        review["sign_offs"] = [{"sub": "reviewer", "rev": 1, "at": 1}]
        sync_review(1)
        assert cards() == set()
        plans.settle_held_approval(db, plan_id, signoffs_only=True)
        assert plans.get(db, plan_id)["state"] == "approved"
        assert cards() == set()
    else:
        plan_docs.comment(db, plan_id, 1, {"kind": "section", "section": "s1"}, "Add rollback steps.",
                          author=plan_docs.TEAMMATE + "reviewer")
        assert cards() == {"visual", "changes_requested"}
        plans.decide(db, plan_id, 1, False, note="Add rollback steps.", approval=PERSON_IN_APP)
        assert cards() == set()
        plans.propose(db, root, markdown + "\n\nRevert the deployment to roll back.", plan_id=plan_id)
        review["rev"] = 2
        sync_review(2)
        assert plans.gate(db, plans.get(db, plan_id))["state"] == plans.CHANGES
        assert cards() == {"visual"}
        visuals.mark_read(db, plan_id, visuals.get(db, plan_id)["rev"])
        assert cards() == set()
        plan_docs.comment(db, plan_id, 2, {"kind": "section", "section": "s1"}, "Name the rollback owner.",
                          author=plan_docs.TEAMMATE + "reviewer")
        assert cards() == {"changes_requested"}
        plans.cancel(db, plan_id, 2, person=False, caller=root)
        assert cards() == set()


def test_team_plan_notification_clears_for_the_handled_objection(db, monkeypatch, inbox_plan):
    from types import SimpleNamespace

    from brindle import inbox_team, plan_docs, plans
    from brindle.approval_sources import PERSON_IN_APP
    from brindle.pro import review_queue, shared_docs

    root, markdown, plan_id = inbox_plan
    second = int(time.time()) + 1
    clock = second + 0.1
    monkeypatch.setattr(time, "time", lambda: clock)
    monkeypatch.setitem(inbox_team._seen, "owner", [])
    library = {}
    client = SimpleNamespace(call=lambda *args, **kwargs: (200, library))
    monkeypatch.setattr(review_queue, "account", lambda *args: (client, "owner", None))
    with db.tx() as c:
        c.execute("INSERT INTO plan_shares (plan_id, owner) VALUES (?, 'owner')", (plan_id,))

    def objection(remote_id, rev, created_at=None):
        local_id = plan_docs.comment(db, plan_id, rev, {"kind": "section", "section": "s1"},
                                     "Add a rollback step.", author=plan_docs.TEAMMATE + "reviewer")
        with db.tx() as c:
            c.execute("INSERT INTO plan_share_threads (plan_id, remote_id, local_id, status) VALUES (?,?,?,'open')",
                      (plan_id, remote_id, local_id))
            if created_at is not None:
                c.execute("UPDATE plan_threads SET created_at=? WHERE id=?", (created_at, local_id))

    def feed(*rows, skewed=()):
        library["items"] = [
            {"kind": inbox_team.CHANGES, "doc_id": doc, "item_key": f"{doc}:{thread_id}", "thread_id": thread_id,
             "created_at": second - 30 if (doc, thread_id) in skewed else second}
            for doc, thread_id in rows
        ]
        inbox_team.poll(db)

    def cards():
        return {(i.doc, i.thread_id) for i in inbox.items(db, None, snapshot_rows=[]) if i.kind == inbox_team.CHANGES}

    unrelated = ("other-doc", 10)
    old = ("doc", 10)
    unlinked = ("doc", 12)
    during_revision = ("doc", 13)
    unlinked_during_revision = ("doc", 14)
    fresh = ("doc", 11)
    feed(old, unlinked, unrelated)
    assert cards() == {old, unlinked, unrelated}
    claim = shared_docs.link(db, plan_id)
    shared_docs._linked(db, claim, "doc", remote_rev=1, local_rev=1)
    feed(old, unlinked, unrelated)
    assert cards() == {old, unlinked, unrelated}
    objection(10, 1)
    feed(old, unrelated)
    assert cards() == {old, unrelated}
    clock += 0.1
    plans.decide(db, plan_id, 1, False, note="Add a rollback step.", approval=PERSON_IN_APP)
    assert cards() == {unrelated}
    feed(unrelated)  # A refresh can omit a previously seen objection before it reappears.
    clock += 0.1
    feed(old, unlinked, during_revision, unlinked_during_revision, unrelated, skewed=(during_revision,))
    assert cards() == {during_revision, unlinked_during_revision, unrelated}
    objection(13, 1, created_at=second - 30)
    assert cards() == {during_revision, unlinked_during_revision, unrelated}
    feed(unrelated)
    assert cards() == {unrelated}
    clock += 0.1
    with monkeypatch.context() as supervisor:
        # The supervisor's MCP process does not have the daemon's cached feed.
        supervisor.setattr(inbox_team, "_seen", {})
        writer = DB(db.path)
        try:
            plans.propose(writer, root, markdown + "\n\nRestore the previous release.", plan_id=plan_id)
        finally:
            writer.conn.close()
    clock += 0.1
    objection(12, 2)  # The old Library thread is first pulled against the new local revision.
    with db.tx() as c:
        review = {"rev": 2, "reviewers": [{"sub": "reviewer", "required": True}],
                  "policy_reviewers": [], "sign_offs": []}
        c.execute("UPDATE plan_shares SET local_rev=2, remote_rev=2, review=? WHERE plan_id=?",
                  (json.dumps(review), plan_id))
    assert cards() == {unrelated}
    feed(unrelated)
    clock += 0.1
    feed(old, unlinked, during_revision, unlinked_during_revision, fresh, unrelated, skewed=(during_revision, fresh))
    assert cards() == {fresh, unrelated}
    objection(11, 2, created_at=second - 30)
    assert cards() == {fresh, unrelated}
    feed(unrelated)
    asked(db, plan_id)                      # r2 out for approval: a draft's review has no card
    assert cards() == {("doc", None), unrelated}
    plans.cancel(db, plan_id, 2, person=False, caller=root)
    assert cards() == {unrelated}


@pytest.mark.parametrize("account, visible", [
    pytest.param("owner", False, id="withdrawal-survives-unshare", marks=pytest.mark.variant(
        "the withdrawn card must stay retired after the Library acknowledges the unshare and its outbox row is deleted")),
    pytest.param("other-account", True, id="same-doc-different-account", marks=pytest.mark.variant(
        "a withdrawal must not suppress another account's card for the same document")),
])
def test_withdrawn_plan_notification_clears_after_unshare(db, monkeypatch, inbox_plan, account, visible):
    from brindle import inbox_team, plans
    from brindle.pro import shared_docs

    root, _, plan_id = inbox_plan
    with db.tx() as c:
        c.execute("INSERT INTO plan_shares (plan_id, doc_id, owner) VALUES (?, 'doc', 'owner')", (plan_id,))
    monkeypatch.setattr(inbox, "_my_identity", lambda *_: (account, None))
    monkeypatch.setitem(inbox_team._seen, account, inbox_team._rows({"items": [{
        "kind": inbox_team.CHANGES, "doc_id": "doc", "item_key": "doc:10", "thread_id": 10,
    }]}))

    def change_docs():
        return {i.doc for i in inbox.items(db, None, snapshot_rows=[]) if i.kind == inbox_team.CHANGES}

    assert change_docs() == {"doc"}
    plans.cancel(db, plan_id, 1, person=False, caller=root)
    monkeypatch.setattr(shared_docs, "_unshare", lambda *args: None)
    shared_docs._send_unshares(db, "owner", None, None)
    assert not db.conn.execute("SELECT 1 FROM plan_unshares WHERE doc_id='doc'").fetchone()
    assert change_docs() == ({"doc"} if visible else set())


@pytest.mark.variant("a card dismissed under the old key (no request id) must clear once, not return twice, after a same-title revision")
def test_plan_notification_clears_legacy_dismissal_on_same_title_revision(db, inbox_plan):
    from brindle import plans
    from brindle.approval_sources import PERSON_IN_APP

    root, markdown, plan_id = inbox_plan

    def cards():
        return [i for i in inbox.items(db, None, snapshot_rows=[]) if i.visual_id == plan_id]

    [original] = cards()
    inbox.dismiss_item(db, original.model_copy(update={"request_id": None}).to_json())
    plans.decide(db, plan_id, 1, False, note="Add rollback steps.", approval=PERSON_IN_APP)
    plans.propose(db, root, markdown + "\n\nRestore the previous release.", plan_id=plan_id)
    revised_cards = cards()
    assert len(revised_cards) == 1
    [revised] = revised_cards
    assert revised.detail == original.detail
    inbox.dismiss_item(db, revised.to_json())
    assert cards() == []


def test_stale_pr_prep_is_hidden_after_merge(db, repo, monkeypatch):
    from brindle import git
    from brindle.daemon import session_review

    ws = workspaces.create(db, str(repo), "feat/next-pr").workspace
    monkeypatch.setattr(session_review, "open_pr_for_head", lambda *args: None)
    merged = git.head(ws.path)
    db.conn.execute("INSERT INTO session_prs (root_id, branch, url, pushed_sha, opened_at, merged_at)"
                    " VALUES ('r1', ?, 'https://github.com/o/r/pull/1', ?, 1, 2)", (ws.branch, merged))
    db.conn.execute("INSERT INTO session_pr_prep (root_id, branch, sha, state, prepared_at)"
                    " VALUES ('r1', ?, ?, 'passed', 1)", (ws.branch, merged))
    git.run(["commit", "--allow-empty", "-m", "next change"], ws.path)

    def cards():
        return inbox._pr_items(db, "r1", ws.branch, ws, {})

    assert cards() == []
    db.conn.execute("UPDATE session_pr_prep SET state = 'failed'")
    assert cards() == []
    db.conn.execute("UPDATE session_pr_prep SET sha = ?", (git.head(ws.path),))
    assert [card.kind for card in cards()] == ["pr_failed"]


def test_pr_churn_keeps_dismissals_until_a_new_action(db, tmp_path, monkeypatch):
    from brindle import git
    from brindle.daemon import session_review
    from brindle.daemon.routes_actions import inbox_action

    monkeypatch.setattr(session_review, "open_pr_for_head", lambda *args: None)
    monkeypatch.setattr(session_review, "head_pr_known_none", lambda *args: False)
    ws = Workspace("pr-card", str(tmp_path), "pr-card", "session", "feat/pr-card", "main",
                   str(tmp_path / "checkout"), None, "pr-card", time.time())
    db.add_workspace(ws)
    db.add_agent(Agent("r1", ws.id, "supervisor", "claude", None, "interactive", "idle", "@1", None, time.time()))
    # A failed decision must stay answerable, just as a newer PR stays visible below.
    _proposal(db, "r1")
    proposal = db.get_autopilot("r1").proposal
    with patch("brindle.autopilot.add_checks", side_effect=OSError("disk full")), pytest.raises(OSError):
        inbox_action(db, {"id": "r1", "action": "accept"}, {})
    assert db.get_autopilot("r1").proposal == proposal
    replacement = proposal.replace("pytest -q", "pytest -x")
    with patch("brindle.autopilot.add_checks", side_effect=lambda *args: db.update_autopilot("r1", proposal=replacement)):
        inbox_action(db, {"id": "r1", "action": "accept"}, {})
    assert db.get_autopilot("r1").proposal == replacement
    [_, replaced] = bus.tail(db, kinds=("checks.changed",))
    inbox_action(db, {"id": "r1", "action": "decline"}, {})
    assert db.get_autopilot("r1").proposal is None
    [cleared] = bus.tail(db, since_id=replaced["id"], kinds=("checks.changed",))
    assert (cleared["repo_root"], cleared["agent_id"], cleared["root_id"]) == (ws.repo_root, "r1", "r1")
    db.conn.execute("INSERT INTO session_pr_prep (root_id, branch, sha, state, prepared_at) VALUES (?, ?, ?, ?, ?)",
                    ("r1", ws.branch, "head1", "passed", time.time()))
    head = "head1"
    monkeypatch.setattr(git, "out", lambda args, path: "0" if args[0] == "rev-list" else head)
    monkeypatch.setattr(inbox.view, "snapshot", lambda *args, **kwargs: [
        {"id": ws.id, "branch": ws.branch, "agents": [{"id": "r1", "status": "idle"}]}])

    def cards(database):
        return [i.kind for i in inbox.items(database, ws.repo_root, panes={"@1": True}) if i.kind.startswith("pr_")]

    assert cards(db) == ["pr_ready"]
    db.conn.execute("INSERT INTO session_pr_declined (root_id, branch, sha) VALUES (?, ?, ?)",
                    ("r1", ws.branch, head))
    head = "head1-push"
    db.conn.execute("UPDATE session_pr_prep SET sha = ?", (head,))
    restarted = DB(db.path)
    try:
        assert cards(restarted) == []
        restarted.conn.execute("UPDATE session_pr_prep SET state = 'failed'")
        assert cards(restarted) == ["pr_failed"]
        inbox_action(restarted, {"id": "r1", "action": "pr-not-now"}, {})
        assert cards(restarted) == []
        restarted.conn.execute("UPDATE session_pr_prep SET output = 'new failure'")
        assert cards(restarted) == []
        restarted.conn.execute("UPDATE session_pr_prep SET state = 'checking', sha = 'head2'")
        head = "head2"
        assert cards(restarted) == []
        restarted.conn.execute("UPDATE session_pr_prep SET state = 'passed'")
        assert cards(restarted) == ["pr_ready"]
        inbox_action(restarted, {"id": "r1", "action": "pr-not-now"}, {})
        head = "head3"
        restarted.conn.execute("UPDATE session_pr_prep SET sha = 'head3'")
        assert cards(restarted) == []
        url = "https://github.com/o/r/pull/7"
        live = {"state": "ready", "head_sha": head}
        monkeypatch.setattr(session_review, "_pr_cache", {url: (time.monotonic(), live)})
        restarted.conn.execute("INSERT INTO session_prs (root_id, branch, url, opened_at, pushed_sha) VALUES (?, ?, ?, 1, ?)",
                               ("r1", ws.branch, url, head))
        assert cards(restarted) == ["pr_opened"]
        inbox_action(restarted, {"id": "r1", "action": "pr-not-now"}, {})
        live["state"] = "failed"
        assert cards(restarted) == ["pr_failed"]
        inbox_action(restarted, {"id": "r1", "action": "pr-not-now"}, {})
        assert cards(restarted) == []
        live.update(state="ci", head_sha="head4")
        head = "head4"
        assert cards(restarted) == []
        live["state"] = "failed"
        assert cards(restarted) == []
        restarted.conn.execute("INSERT INTO session_pr_merges (url, state, error) VALUES (?, 'failed', 'new failure log')",
                               (url,))
        assert cards(restarted) == []
        # CI passes while the existing merge error and conflict still need attention.
        passed = session_review.pr_state_of(url, {
            "mergeable": "CONFLICTING", "statusCheckRollup": [{"conclusion": "SUCCESS"}],
        })
        assert passed is not None
        live.update(passed)
        assert cards(restarted) == []
        live["state"] = "failed"
        assert cards(restarted) == ["pr_failed"]
    finally:
        restarted.conn.close()


def test_readonly_inbox_reopens_a_dismissed_pr_failure_after_checks_pass(db, tmp_path, monkeypatch):
    from brindle import git
    from brindle.daemon import session_review

    ws = Workspace("pr-card", str(tmp_path), "pr-card", "session", "feat/pr-card", "main",
                   str(tmp_path / "checkout"), None, "pr-card", time.time())
    db.add_workspace(ws)
    db.add_agent(Agent("r1", ws.id, "supervisor", "claude", None, "interactive", "idle", "@1", None, time.time()))
    url = "https://github.com/o/r/pull/7"
    opened = {"url": url, "number": 7, "title": "PR"}
    live = {"state": "failed", "head_sha": "head"}
    monkeypatch.setattr(git, "head", lambda path: "head")
    monkeypatch.setattr(session_review, "open_pr_for_head", lambda *args: opened)
    monkeypatch.setattr(session_review, "_pr_cache", {url: (time.monotonic(), live)})
    snapshot = [{"id": ws.id, "branch": ws.branch, "agents": [{"id": "r1", "status": "idle"}]}]

    def cards(database):
        return [i for i in inbox.items(database, ws.repo_root, snapshot_rows=snapshot) if i.kind.startswith("pr_")]

    [failure] = cards(db)
    inbox.dismiss_item(db, failure.to_json())
    reader = DB.reader(db.path)
    try:
        assert cards(reader) == []
        live["state"] = "ready"
        assert [i.kind for i in cards(reader)] == ["pr_opened"]
        live["state"] = "failed"
        [new_failure] = cards(reader)
        assert new_failure.kind == "pr_failed"
        assert new_failure.request_id != failure.request_id
    finally:
        reader.done()


def test_pr_opened_by_supervisor_replaces_the_ready_card(db, tmp_path, monkeypatch):
    from brindle import git, workspaces
    from brindle.daemon import session_review

    ws = Workspace("pr-open", str(tmp_path), "pr-open", "session", "feat/pr-open", "main",
                   str(tmp_path / "checkout"), None, "pr-open", time.time())
    db.add_workspace(ws)
    db.add_agent(Agent("r1", ws.id, "supervisor", "claude", None, "interactive", "idle", "@1", None, time.time()))
    db.conn.execute("INSERT INTO session_pr_prep (root_id, branch, sha, state, prepared_at) VALUES (?, ?, ?, ?, ?)",
                    ("r1", ws.branch, "head1", "passed", time.time()))
    monkeypatch.setattr(git, "out", lambda args, path: "head1")
    monkeypatch.setattr(inbox.view, "snapshot", lambda *args, **kwargs: [
        {"id": ws.id, "branch": ws.branch, "agents": [{"id": "r1", "status": "idle"}]}])
    pr = {"number": 408, "title": "Fix things", "url": "https://github.com/o/r/pull/408"}
    prs = [pr]
    asked = []
    session_review._head_cache.clear()
    monkeypatch.setattr(session_review._pr_pool, "submit", lambda fn, *a: asked.append(a) or fn(*a) or _Done())
    monkeypatch.setattr(workspaces, "open_pull_requests_at_head", lambda sha, cwd: prs)
    monkeypatch.setattr(session_review, "session_pr_state", lambda *args: None)

    def cards():
        return [i for i in inbox.items(db, ws.repo_root, panes={"@1": True}) if i.kind.startswith("pr_")]

    # The first read starts in the background: this inbox read doesn't wait for gh.
    assert [i.kind for i in cards()] == ["pr_ready"]
    [card] = cards()
    assert (card.kind, card.reason, card.detail, card.url) == ("pr_opened", "PR opened", "#408 Fix things", pr["url"])
    assert len(asked) == 1   # cached: the second read didn't ask gh again
    from brindle.daemon.routes_actions import inbox_action

    from brindle import identity_lock

    # A session locked to another sign-in can still have its card dismissed: that acts as no one.
    monkeypatch.setattr(identity_lock, "locked_by", lambda agent_id: "another@example.com")
    inbox_action(db, {"id": "r1", "action": "pr-not-now"}, {})   # Dismiss on the opened card
    assert cards() == []
    # A push to the same PR moves HEAD: the dismissed card stays gone.
    monkeypatch.setattr(git, "out", lambda args, path: "head2")
    session_review._head_cache.clear()
    cards()   # the first read for a new HEAD only starts the background look
    assert cards() == []
    monkeypatch.setattr(git, "out", lambda args, path: "head1")
    prs = None
    session_review._head_cache.clear()
    assert [i.kind for i in cards()] == ["pr_ready"]
    # A PR brindle recorded stands while GitHub's answer is missing: Open PR never makes the card vanish.
    db.conn.execute("INSERT INTO session_prs (root_id, branch, url, opened_at) VALUES ('r1', ?, ?, 1)",
                    (ws.branch, "https://github.com/o/r/pull/7"))
    assert [(i.kind, i.detail) for i in cards()] == [("pr_opened", "#7")]
    title = "Recorded pull request"
    db.conn.execute("UPDATE session_pr_prep SET title = ? WHERE root_id = 'r1'", (title,))
    monkeypatch.setattr(git, "out", lambda args, path: "head2")
    assert [(i.kind, i.detail) for i in cards()] == [("pr_opened", f"#7 {title}")]
    monkeypatch.setattr(git, "out", lambda args, path: "head1")

    recorded = {"number": 7, "url": "https://github.com/o/r/pull/7"}
    foreign = {"number": 8, "url": "https://github.com/o/r/pull/8"}
    unclaimed = {"number": 9, "url": "https://github.com/o/r/pull/9"}
    db.conn.execute("INSERT INTO session_prs (root_id, branch, url, opened_at) VALUES ('r2', 'other', ?, 1)",
                    (foreign["url"],))
    prs = [foreign, unclaimed, recorded]
    session_review._head_cache.clear()
    cards()  # Starts discovery for the current HEAD.
    assert [(i.kind, i.url) for i in cards()] == [("pr_opened", recorded["url"])]

    # GitHub answering "none open" (closed unmerged) is not "no answer": the recorded PR stops standing.
    prs = []
    session_review._head_cache.clear()
    assert [i.kind for i in cards()] == ["pr_ready"]     # the passed preparation can be opened again


def test_two_sessions_discovering_one_pr_show_one_card(db, tmp_path, monkeypatch):
    from brindle import git
    from brindle.daemon import session_review
    from brindle.daemon.routes_actions import inbox_action

    pr = {"number": 7, "url": "https://github.com/o/r/pull/7", "title": "Ship the cache"}
    monkeypatch.setattr(git, "head", lambda path: "head1")
    monkeypatch.setattr(session_review, "_head_cache", {})
    monkeypatch.setattr(session_review, "_pr_cache", {})
    monkeypatch.setattr(session_review, "_ask_pr_state", lambda *args: None)
    snapshot = []
    for root in ("first", "second"):
        repo = str(tmp_path / root)
        db.add_workspace(Workspace(root, repo, root, "session", "feature", None, repo, None, root, 1))
        db.add_agent(Agent(root, root, "supervisor", "claude", None, "interactive", "idle", "", None, 1))
        session_review.note_head_pr("head1", repo, pr)
        snapshot.append({"id": root, "branch": "feature", "agents": [{"id": root, "status": "idle"}]})

    def cards(database, rows):
        return [i for i in inbox.items(database, None, snapshot_rows=rows) if i.url == pr["url"]]

    [card] = cards(db, snapshot)
    assert card.kind == "pr_opened"
    assert [i.root_id for i in cards(db, snapshot[::-1])] == [card.root_id]
    inbox.dismiss_item(db, card.to_json())
    restarted = DB(db.path)
    try:
        assert cards(restarted, snapshot) == []
        remaining = [ws for ws in snapshot if ws["id"] != card.workspace_id]
        assert cards(restarted, remaining) == []
        live = {"state": "failed", "head_sha": "head1"}
        session_review._pr_cache[pr["url"]] = (time.monotonic(), live)
        [failure] = cards(restarted, snapshot[::-1])
        assert (failure.kind, failure.root_id) == ("pr_failed", card.root_id)
        inbox_action(restarted, {"id": failure.root_id, "action": "pr-not-now"}, {"request_id": failure.request_id})
        assert cards(restarted, remaining) == []
        live["state"] = "ready"
        assert cards(restarted, remaining) == []
        live["state"] = "failed"
        [new_failure] = cards(restarted, remaining)
        assert new_failure.kind == "pr_failed" and new_failure.request_id != failure.request_id
        owner = remaining[0]["id"]
        restarted.conn.execute("INSERT INTO session_prs (root_id, branch, url, pushed_sha, opened_at)"
                               " VALUES (?, 'feature', ?, 'head1', 1)", (owner, pr["url"]))
        [tracked] = cards(restarted, snapshot)
        assert (tracked.root_id, tracked.request_id) == (owner, new_failure.request_id)
    finally:
        restarted.conn.close()


def test_reviewer_failure_does_not_also_ask_to_review_the_worker(db, tmp_path):
    from brindle import pipeline

    repo = str(tmp_path)
    ws = Workspace("work", repo, "work", "session", "feature", None, repo, None, "work", 1)
    db.add_workspace(ws)
    for agent, mode, parent, status in (("root", "interactive", None, "idle"),
                                        ("worker", "assign", "root", "idle"),
                                        ("reviewer", "review", "worker", "failed")):
        db.add_agent(Agent(agent, ws.id, "developer", "claude", parent, mode, status, "", None, 1))
    db.update_agent("worker", result="Implemented")
    db.update_agent("reviewer", review_sha="head1", failed_why="review: No reviewer could start.")
    state = pipeline.review_state(db, ws, head_reader=lambda: "head1")
    snapshot = [{"id": ws.id, "branch": ws.branch, "review_state": state, "autopilot": True, "agents": [
        {"id": "worker", "mode": "assign", "status": "idle", "reported": True},
        {"id": "reviewer", "mode": "review", "status": "failed", "failed_why": "review: No reviewer could start."},
    ]}]
    def cards():
        return [i for i in inbox.items(db, repo, snapshot_rows=snapshot) if i.workspace_id == ws.id]

    [first] = cards()
    assert (first.kind, first.agent_id) == ("review", "worker")
    inbox.dismiss_item(db, first.to_json())
    assert cards() == []
    # Existing installations already stored this Done without an occurrence.
    db.conn.execute("DELETE FROM inbox_dismissed WHERE key=?", (inbox._dismiss_key(first),))
    inbox.dismiss_item(db, first.model_copy(update={"request_id": None}).to_json())
    db.update_agent("reviewer", status="done", dismissed_at=3)
    reviewer = snapshot[0]["agents"].pop()
    snapshot[0]["review_state"] = pipeline.review_state(db, ws, head_reader=lambda: "head1")
    assert cards() == []
    db.add_agent(Agent("new-reviewer", ws.id, "developer", "claude", "worker", "review", "failed", "", None, 4))
    db.update_agent("new-reviewer", review_sha="head1", failed_why="review: No reviewer could start.")
    snapshot[0]["agents"].append({**reviewer, "id": "new-reviewer"})
    [latest] = cards()
    assert (latest.kind, latest.agent_id) == ("review", "worker")
    assert latest.request_id != first.request_id
    inbox.dismiss_item(db, latest.to_json())
    db.update_agent("new-reviewer", status="done", dismissed_at=5)
    snapshot[0]["agents"].pop()
    snapshot[0]["review_state"] = pipeline.review_state(db, ws, head_reader=lambda: "head1")
    assert cards() == []


def test_merge_failure_waits_for_supervisor_and_survives_a_hidden_session(db, tmp_path, monkeypatch):
    from brindle import agents, permission_routing, pipeline, status_cache, view
    from brindle.db import RESTART_HOLD

    repo = str(tmp_path)
    work = Workspace("work", repo, "work", "worktree", "feature", "main", repo, None, "work", 1)
    db.add_workspace(Workspace("home", repo, "home", "session", "main", None, repo, None, "home", 1))
    db.add_workspace(work)
    db.add_agent(Agent("boss", "home", "supervisor", "claude", None, "interactive", "idle", "@1", None, 1))
    db.add_agent(Agent("worker", work.id, "developer", "claude", "boss", "assign", "idle", "", "Implemented", 1))
    monkeypatch.setattr(agents, "is_alive", lambda *args, **kwargs: True)
    monkeypatch.setattr(agents, "owns_pane", lambda *args, **kwargs: True)
    monkeypatch.setattr(status_cache, "read_head", lambda path: "head1")
    snapshot = [{"id": work.id, "branch": work.branch, "review": None, "review_state": "merge failed: conflict",
                 "agents": [{"id": "worker", "mode": "assign", "reported": True, "status": "idle"}]}]

    def cards(rows):
        return [i.kind for i in inbox.items(db, repo, snapshot_rows=rows) if i.agent_id == "worker"]

    def tell(*args, **kwargs):
        assert cards(snapshot) == []
        return True

    monkeypatch.setattr(pipeline, "_tell", tell)
    pipeline._conflict_needs_you(db, db.get_agent("worker"), work, ["file.py"], "Implemented", "worker stopped")
    assert cards(snapshot) == []
    assert cards([{**snapshot[0], "review_state": None}]) == []
    db.set_status("boss", "waiting")
    monkeypatch.setattr(permission_routing, "being_decided", lambda *args: True)
    assert cards(snapshot) == []
    monkeypatch.setattr(permission_routing, "being_decided", lambda *args: False)
    assert cards(snapshot) == ["merge_failed"]
    db.set_status("boss", "idle")
    db.set_mark("boss", RESTART_HOLD, json.dumps({"until": time.time() + 60}))
    assert cards(snapshot) == ["merge_failed"]
    db.set_mark("boss", RESTART_HOLD, None)
    db.set_status("boss", "failed")
    assert cards(snapshot) == ["merge_failed"]
    db.set_status("boss", "paused")
    assert cards(snapshot) == ["merge_failed"]
    assert cards([]) == ["merge_failed"]
    db.update_agent("worker", pipeline="ready", merge_failed=None)
    assert cards(snapshot) == []
    db.set_status("boss", "idle")
    monkeypatch.setattr(pipeline, "_tell", lambda *args, **kwargs: False)
    pipeline._conflict_needs_you(db, db.get_agent("worker"), work, ["file.py"], "Implemented", "worker stopped")
    assert cards(snapshot) == ["merge_failed"]
    # A hand merge retires this worktree even if brindle never cleared its failure record.
    monkeypatch.setattr(view, "KnownGit", lambda *args, **kwargs: lambda ws: view.GitCounts(ahead=0))
    monkeypatch.setattr(agents, "is_alive", lambda *args, **kwargs: False)
    assert cards([]) == []


def test_failed_review_start_waits_for_the_supervisor(db, repo, monkeypatch):
    """The supervisor is told to review the branch itself; the person hears once it can't or doesn't."""
    from brindle import agents, gates, pipeline

    home = workspaces.adopt_root(db, str(repo))
    work = workspaces.create(db, str(repo), "feat/review").workspace
    db.add_agent(Agent("boss", home.id, "supervisor", "claude", None, "interactive", "processing", "@1", None, 1))
    db.add_agent(Agent("worker", work.id, "developer", "claude", "boss", "assign", "idle", "", "Implemented", 1))
    db.update_agent("worker", pipeline="reviewing", reviewing_since=5.0)
    monkeypatch.setattr(agents, "is_alive", lambda a, *args, **kwargs: a.id == "boss")
    monkeypatch.setattr(agents, "owns_pane", lambda *args, **kwargs: True)
    monkeypatch.setattr(agents, "_notify_supervisor", lambda *args: None)
    now = [time.time()]
    monkeypatch.setattr(pipeline.time, "time", lambda: now[0])
    pipeline.review_start_failed(db, work, 5.0, "every reviewer is signed out")
    assert db.pending_count("boss") == 1

    def state(**kw):
        return pipeline.review_state(db, work, head_reader=lambda: gates.head(work), **kw)

    waiting = state()       # what the supervisor and the merge gates read
    assert waiting.startswith("needs you:")
    assert state(for_person=True) == pipeline.MERGE_WITH_SUPERVISOR
    db.set_status("boss", "paused")
    assert state(for_person=True) == waiting
    db.set_status("boss", "processing")
    now[0] += pipeline.MERGE_NOTICE_GRACE
    assert state(for_person=True) == waiting


@pytest.mark.parametrize("mode, owns", [
    pytest.param("interactive", True, marks=pytest.mark.variant(
        "a session that opened its own PR must keep the card, the CI message and the record a reviewer is refused")),
    ("review", False)])
def test_pr_reviewer_does_not_own_the_pr_it_reviews(db, tmp_path, monkeypatch, mode, owns):
    """`brindle review pr` checks out someone's PR for a reviewer with no parent: at the same HEAD as
    a session that opened the PR itself, but the PR isn't the person's to act on."""
    from brindle import db as db_module, git, status_cache, workspaces
    from brindle.daemon import session_review

    ws = Workspace("w", str(tmp_path), "w", "session", "HEAD", "main", str(tmp_path / "checkout"), None, "w", time.time())
    db.add_workspace(ws)
    db.add_agent(Agent("r1", ws.id, "p", "claude", None, mode, "idle", "@1", None, time.time()))
    pr = {"number": 408, "title": "Theirs", "url": "https://github.com/o/r/pull/408"}
    failed = {"state": "failed", "head_sha": "head1", "failed_checks": ["test"], "failed_runs": [["test", "1"]]}
    told = []
    monkeypatch.setattr(git, "head", lambda path: "head1")
    monkeypatch.setattr(status_cache, "read_head", lambda path: "head1")
    monkeypatch.setattr(session_review, "head_has_session_work", lambda *args, **k: True)
    monkeypatch.setattr(workspaces, "refresh_branch", lambda db, ws: ws)
    monkeypatch.setattr(workspaces, "open_pull_requests_at_head", lambda sha, cwd: [pr])
    monkeypatch.setattr(session_review, "_head_cache", {})
    monkeypatch.setattr(session_review, "_pr_cache", {pr["url"]: (time.monotonic(), failed)})
    monkeypatch.setattr(session_review, "_ask_pr_state", lambda *args: None)
    monkeypatch.setattr(session_review, "_add_adopted_pr_footer", lambda *args: None)
    monkeypatch.setattr(session_review, "_notify_pr_ci_failure", lambda db, root_id, *args: told.append(root_id))
    monkeypatch.setattr(session_review._pr_pool, "submit", lambda fn, *a: fn(*a) or _Done())
    snapshot = [{"id": ws.id, "branch": ws.branch, "agents": [{"id": "r1", "status": "idle"}]}]

    for _ in range(2):      # the first read only starts the background look
        cards = [i for i in inbox.items(db, ws.repo_root, snapshot_rows=snapshot) if i.kind.startswith("pr_")]
    session_review._head_cache["head1", ws.path] = (time.monotonic(), [pr])    # whoever looked it up
    session_review._notify_head_pr_ci_failures(db)
    session_review.adopt_head_pr(db, "r1")
    adopted = db.conn.execute("SELECT 1 FROM session_prs WHERE root_id = 'r1'").fetchall()
    assert (bool(cards), bool(told), bool(adopted)) == (owns, owns, owns)

    # One an older brindle recorded for a reviewer is gone once this one opens the database; a session's stays.
    db.conn.execute("DELETE FROM session_prs")
    db.conn.execute("INSERT INTO session_prs (root_id, branch, url, pushed_sha, opened_at) VALUES ('r1', 'HEAD', ?, 'head1', 1)",
                    (pr["url"],))
    db_module._set_up.pop(db.path)      # as in a new process
    DB(db.path).conn.close()
    assert session_review._pr_tracked_elsewhere(db, "other", pr["url"]) == owns


class _Done:
    def done(self):
        return True


MENU = ("Which cache store should I use?\n\n❯ 1. Redis\n  2. SQLite\n  3. Type something.\n\n"
        "Enter to select · ↑/↓ to navigate · Esc to cancel")
OTHER_MENU = MENU.replace("cache store", "queue")
PERMISSION_PANE = (" Bash command\n\n   git push origin main\n\n Do you want to proceed?\n ❯ 1. Yes\n   2. No, and "
                   "tell Claude what to do differently (esc)\n")
PICKER =" Select a model\n\n ❯ 1. Sonnet\n   2. Opus\n\n Enter to confirm · Esc to exit\n"   # no question menu


def _daemon_post(monkeypatch, holds, live, path, body, *, agent=None):
    """holds.post as the daemon owning ``live`` answers it, through its guard and routes,
    from a process of ``agent``'s (None: not an agent's, as a sidebar)."""
    import asyncio

    from starlette.applications import Starlette

    from brindle.daemon import auth, peer

    raw, out = json.dumps(body).encode(), []

    async def receive():
        return {"type": "http.request", "body": raw, "more_body": False}

    async def send(message):
        out.append(message)
    scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "POST", "scheme": "http",
             "path": path, "raw_path": path.encode(), "query_string": b"", "root_path": "",
             "server": ("127.0.0.1", 8123), "client": ("127.0.0.1", 50000),
             "headers": [(b"content-type", b"application/json")], peer.PEER_PID: 4242}
    with monkeypatch.context() as daemon:
        daemon.setattr(holds, "HOLDS", live)
        daemon.setattr(peer, "agent_caller", lambda pid: f"it belongs to agent {agent}" if agent else None)
        daemon.setattr(peer, "caller_agents", lambda pid: {agent} if agent else set())
        asyncio.run(auth.Guard(Starlette(routes=holds.ROUTES), "daemon-token")(scope, receive, send))
    return out[0]["status"], json.loads(b"".join(m.get("body", b"") for m in out[1:]))


def test_open_card_permission_note_keeps_known_local_hold(db, repo, monkeypatch):
    from brindle import agents, permission_routing, permissions
    from brindle.daemon import holds

    ws = workspaces.create(db, str(repo), "feat/local-hold").workspace
    now = time.time()
    db.add_agent(Agent("r1", ws.id, "supervisor", "claude", None, "interactive", "idle", "@1", None, now))
    db.add_agent(Agent("w1", ws.id, "developer", "claude", "r1", "assign", "waiting", "@2", None, now))
    request = permissions.Request("claude", "bash", "Bash", command="npm test")
    encoded = json.dumps(request.to_dict())
    for name in ("live", "stale", "replaced", "supervised"):
        db.add_permission_request("w1", name, encoded, "", None, "supervisor" if name == "supervised" else "hook")
    local = holds.Holds(clock=lambda: 100.0)
    local.register("w1", "replaced", "another request's digest", "nonce", 200.0)    # the Inbox shows no card for it
    local.register("w1", "live", permissions.request_digest(encoded, None), "nonce", 200.0)
    # Its supervisor's until the hold's own deadline, whatever window the config sets since.
    local.register("w1", "supervised", permissions.request_digest(encoded, None), "nonce", 200.0, 150.0)
    monkeypatch.setattr(permission_routing, "_in_supervisors_window", lambda *a: False)
    monkeypatch.setattr(holds, "HOLDS", local)
    monkeypatch.setattr(holds, "post", lambda *args: None)
    assert inbox.card_open(db, "r1", "permission:w1:supervised") is not inbox.CardState.OPEN
    monkeypatch.setattr(agents, "is_alive", lambda *a, **k: True)
    told = []
    monkeypatch.setattr(agents, "send_message", lambda db, to, body, **k: told.append(body))
    request_id, summary = permission_routing.person_hold(db, db.get_agent("w1"))
    assert permission_routing.tell_waiting_on_person(db, "w1", summary, request_id=request_id)
    assert re.findall(r'ref="([^"]+)"', told[0]) == ["permission:w1:live"]


@pytest.mark.parametrize("stage", ["head", "since_merge"])
def test_open_card_pr_git_failure_is_unknown(db, repo, monkeypatch, stage):
    from brindle import git
    from brindle.daemon import session_review

    ws = workspaces.create(db, str(repo), "feat/pr-lookup").workspace
    now = time.time()
    db.add_agent(Agent("r1", ws.id, "supervisor", "claude", None, "interactive", "idle", "@1", None, now))
    db.conn.execute("INSERT INTO session_pr_prep (root_id, branch, sha, state, prepared_at) VALUES (?, ?, ?, ?, ?)",
                    ("r1", ws.branch, "head1", "passed", now))
    monkeypatch.setattr(git, "head", lambda *args: "head1")
    monkeypatch.setattr(git, "is_ancestor", lambda *args: True)
    if stage == "since_merge":
        db.conn.execute("INSERT INTO session_prs (root_id, branch, url, opened_at, merged_at) VALUES (?, ?, ?, ?, ?)",
                        ("r1", ws.branch, "https://github.com/o/r/pull/1", now, now))
        monkeypatch.setattr(session_review, "new_since_merge", lambda *args: True)
    rows = [{"id": ws.id, "branch": ws.branch, "agents": [{"id": "r1", "status": "idle"}]}]
    assert [i for i in inbox.items(db, str(repo), snapshot_rows=rows) if i.kind == "pr_ready"]
    ref = f"pr_ready:{ws.branch}"
    assert inbox.card_open(db, "r1", ref) is inbox.CardState.OPEN
    module, name = (git, "head") if stage == "head" else (session_review, "new_since_merge")
    monkeypatch.setattr(module, name, Mock(side_effect=git.GitError("checkout unavailable")))
    assert inbox.card_open(db, "r1", ref) is inbox.CardState.UNKNOWN
    assert not [i for i in inbox.items(db, str(repo), snapshot_rows=rows) if i.kind == "pr_ready"]


@pytest.mark.parametrize("failure", [
    pytest.param("digest", marks=pytest.mark.variant(
        "A request changed under its hold is matched by the daemon, not this process.")),
    "daemon", "capture", "database"])
def test_open_card_lookup_failure(db, repo, monkeypatch, failure):
    from brindle import permissions, tmux
    from brindle.daemon import holds

    ws = workspaces.create(db, str(repo), "feat/lookup").workspace
    db.add_agent(Agent("r1", ws.id, "supervisor", "claude", None, "interactive", "waiting", "@1", None, time.time()))
    local = holds.Holds(clock=lambda: 100.0)
    live = holds.Holds(clock=lambda: 100.0)
    monkeypatch.setattr(holds, "HOLDS", local)
    monkeypatch.setattr(inbox, "HOLDS", local)
    monkeypatch.setattr(tmux, "capture", lambda *a, **k: "")
    request = json.dumps(permissions.Request("claude", "bash", "Bash", command="npm test").to_dict())
    db.add_permission_request("r1", "req", request, "", None, "hook")
    ref = "permission:r1:req"
    if failure == "digest":
        monkeypatch.setattr(holds, "post", lambda path, body, timeout: _daemon_post(
            monkeypatch, holds, live, path, body, agent="r1"))
        live.register("r1", "req", permissions.request_digest(request, None), "nonce", 200.0)
        assert inbox.card_open(db, "r1", ref)
        db.conn.execute("UPDATE permission_requests SET request = ? WHERE tool_use_id = ?",
                        (request.replace("npm test", "npm run build"), "req"))
        assert inbox.card_open(db, "r1", ref) is inbox.CardState.CLOSED
        return

    if failure == "daemon":
        monkeypatch.setattr(holds, "post", lambda *args: None)
    elif failure == "capture":
        ref = "prompt:r1:menu"
        monkeypatch.setattr(holds, "post", lambda *args: (200, {"requests": []}))
        monkeypatch.setattr(tmux, "capture", Mock(side_effect=tmux.TmuxError("capture failed")))
    else:
        monkeypatch.setattr(db, "permission_requests_of", Mock(side_effect=OSError("read failed")))
    result = inbox.card_open(db, "r1", ref)
    assert not result and result is inbox.CardState.UNKNOWN


@pytest.mark.parametrize(("card", "case"), [
    pytest.param("permission", None, marks=pytest.mark.variant(
        "One of several live requests, with one whose hold is gone, is the card its ref names.")),
    ("worker_menu", None), ("worker_prompt", None), ("plan_offer", None),
    ("visual", None), ("pr_ready", None),
    pytest.param("plan_offer", "dismissed", marks=pytest.mark.variant(
        "A dismissed offer still exists in storage and must allow a new question.")),
    ("pane_permission", None),
    pytest.param("plan_offer", "quiet", marks=pytest.mark.variant(
        "A second card handed over and closed must leave the first card's wait in place.")),
    ("plan_offer", "lookup_failure"),
    ("permission", "other_local_hold"),
    pytest.param("permission", "sidebar_sweep", marks=pytest.mark.variant(
        "A sweep the daemon refuses to answer must still name the card.")),
])
def test_need_user_naming_an_open_card_question_repeats_nothing(db, repo, monkeypatch, card, case):
    """A supervisor told the person already has a card passes its ref to need_user: one card, not two,
    and the person's answer on that card settles the question."""
    from brindle import (agents, autopilot, cull, mcp_server, permission_routing, permissions, plans,
                         tmux, worker_prompts)
    from brindle.daemon import holds, routes_actions

    ws = workspaces.create(db, str(repo), "feat/repeat").workspace
    now = time.time()
    db.add_agent(Agent("r1", ws.id, "supervisor", "claude", None, "interactive", "idle", "@1", None, now))
    db.add_agent(Agent("w1", ws.id, "developer", "claude", "r1", "assign", "idle", "@2", None, now))
    db.add_autopilot("r1")
    monkeypatch.setenv("BRINDLE_AGENT_ID", "r1")
    panes = tmux.PaneSnapshot()
    panes.update({"@1": True, "@2": True})
    monkeypatch.setattr(tmux, "list_panes", lambda: panes)
    monkeypatch.setattr(tmux, "window_alive", lambda *a, **k: True)
    screen = [{"worker_menu": MENU, "worker_prompt": PICKER, "pane_permission": PERMISSION_PANE}.get(card, "")]
    monkeypatch.setattr(tmux, "capture", lambda *a, **k: screen[0])
    pane_request = None
    if card == "visual":
        from brindle import visual_offers

        monkeypatch.setenv("BRINDLE_VISUALS", "1")
        monkeypatch.setattr(visual_offers, "consume", lambda *args: None)
        published = mcp_server.publish_visual("Release flow", "<p>Release flow</p>", "Which release flow?",
                                              [mcp_server.VisualOption(id="tag", label="Tag first"),
                                               mcp_server.VisualOption(id="gate", label="Gate on CI")])
        [ref] = re.findall(r'ref="([^"]+)"', published)
    elif card == "pr_ready":
        monkeypatch.setattr(inbox, "_opened_pr", lambda *args, **kwargs: ("head1", None))
        db.conn.execute("INSERT INTO session_pr_prep (root_id, branch, sha, state, prepared_at) VALUES (?, ?, ?, ?, ?)",
                        ("r1", ws.branch, "head1", "passed", now))
        ref = f"pr_ready:{ws.branch}"
    elif card == "plan_offer":
        monkeypatch.setenv("BRINDLE_VISUALS", "1")
        monkeypatch.setattr(holds, "app_connected", lambda: True)
        db.update_autopilot("r1", goal="Ship storage", offer_goal_at=now + 1)   # w1 is an older goal's
        db.set_milestones("r1", [(f"Step {i}", None, None, None, "web" if i == 0 else None) for i in range(2)])
        autopilot.consider_plan_offer(db, "r1")
        offer = plans.open_offer_id(db.get_autopilot("r1").plan_offer)
        assert offer
        ref = inbox.offer_ref("r1", offer)
    else:
        db.set_status("w1", "waiting")
        if card == "permission":
            live = holds.Holds(clock=lambda: 100.0)
            monkeypatch.setattr(holds, "HOLDS", live)
            monkeypatch.setattr(inbox, "HOLDS", live)
            digests = {}
            for age, rid, command in ((3, "ask-0", "rm -rf build"), (2, "ask-1", "git push origin main"),
                                      (1, "ask-2", "npm test")):
                req = json.dumps(permissions.Request("claude", "bash", "Bash", command=command).to_dict())
                db.add_permission_request("w1", rid, req, "", None, "hook")
                # Windows' clock can give them one time, and the newest is then picked by id.
                db.conn.execute("UPDATE permission_requests SET created_at = ? WHERE tool_use_id = ?", (now - age, rid))
                digests[rid] = permissions.request_digest(req, None)
                if rid != "ask-0":    # ask-0's hold is gone (a daemon restart): no card can answer it
                    live.register("w1", rid, digests[rid], "nonce", 200.0)
                if rid == "ask-1":
                    # The supervisor note names the live hold's card (ask-2 comes later).
                    told = []
                    monkeypatch.setattr(agents, "send_message", lambda db, to, body, **k: told.append(body))
                    monkeypatch.setattr(agents, "is_alive", lambda *a, **k: True)
                    screen[0] = PERMISSION_PANE
                    # Run outside the daemon: lookup goes through the route with r1's session credentials.
                    local = holds.Holds(clock=lambda: 100.0)
                    caller = ["elsewhere" if case == "sidebar_sweep" else "r1"]
                    if case == "other_local_hold":
                        local.register("w1", "unrelated", "digest", "nonce", 200.0)
                        # A newer request nobody can answer: only the daemon's word picks ask-1.
                        db.add_permission_request("w1", "ask-gone", req, "", None, "hook")
                    monkeypatch.setattr(holds, "HOLDS", local)
                    monkeypatch.setattr(holds, "post", lambda path, body, timeout: _daemon_post(
                        monkeypatch, holds, live, path, body, agent=caller[0]))
                    if case in ("other_local_hold", "sidebar_sweep"):   # a sidebar sweeps every session, as none's agent
                        cull.note_stuck(db, time.time(), {})
                    else:
                        permission_routing.tell_waiting_on_person(
                            db, "w1", permissions.Request.from_dict(json.loads(req)).summary(), request_id=rid)
                    [ref] = re.findall(r'ref="([^"]+)"', told[0])
                    assert ref == "permission:w1:ask-1"
                    caller[0] = "r1"
                    # The daemon answers only about the ids a caller names: it lists no others.
                    assert holds.live_requests("w1", ["made-up"]) == []
                    # And only to an agent of w1's own session: another session's learns nothing.
                    assert _daemon_post(monkeypatch, holds, live, holds.LIVE_PATH,
                                        {"agent_id": "w1", "request_ids": ["ask-1"]}, agent="elsewhere")[0] == 403
                    monkeypatch.setattr(holds, "HOLDS", live)
                    screen[0] = ""
        elif card == "pane_permission":
            told = []
            monkeypatch.setattr(agents, "send_message", lambda db, to, body, **k: told.append(body))
            monkeypatch.setattr(permission_routing, "supervisor_for", lambda *a: None)
            assert worker_prompts.route(db, db.get_agent("w1")) == "person"
            [ref] = re.findall(r'ref="([^"]+)"', told[0])
            prompt = worker_prompts.current(db, db.get_agent("w1"), screen[0])
            assert prompt and prompt.kind == "permission"
            pane_request = prompt.request_id
        else:
            # The worker's menu is its supervisor's first: brindle tells the supervisor, the person sees nothing yet.
            told = []
            monkeypatch.setattr(agents, "send_message", lambda db, to, body, **k: told.append(body))
            monkeypatch.setattr(worker_prompts, "_supervisor", lambda *a: db.get_agent("r1"))
            monkeypatch.setattr(tmux, "send_keys", lambda *a, **k: None)
            assert worker_prompts.route(db, db.get_agent("w1")) == "supervisor"
            [ref] = re.findall(r'ref="([^"]+)"', told[0])   # the ref brindle's note gives the supervisor
    rows = [{"id": ws.id, "branch": ws.branch, "agents": [{"id": a.id, "status": a.status}
                                                          for a in db.list_agents(ws.id)]}]

    def shown():
        return [i for i in inbox.items(db, str(repo), snapshot_rows=rows)
                if i.kind in ("permission", "question", "waiting", "plan_offer", "visual", "pr_ready")]

    def cards():
        return sorted((i.kind, i.agent_id, i.permission.request_id if i.permission else None) for i in shown())

    own = {"permission": [("permission", "w1", "ask-1"), ("permission", "w1", "ask-2")],
           "pane_permission": [("permission", "w1", pane_request)],
           "worker_menu": [("question", "w1", None)], "worker_prompt": [("waiting", "w1", None)],
           "plan_offer": [("plan_offer", "r1", None)], "visual": [("visual", "r1", None)],
           "pr_ready": [("pr_ready", "r1", None)]}[card]
    question = ("question", "r1", None)
    asked = "Should I go ahead with this?"

    def ask(with_ref):
        mcp_server.need_user(asked, ref=with_ref)
        held = autopilot.held(db.get_autopilot("r1"))
        if held:
            autopilot.answered(db, "r1", asked_by="r1")   # each ask below starts from no open question
        return held

    if case == "dismissed":
        [item] = shown()
        db.conn.execute("INSERT INTO inbox_dismissed (key) VALUES (?)", (inbox._dismiss_key(item),))
        assert not cards()
        assert ask(ref)
        return
    if case in ("quiet", "lookup_failure"):
        db.set_status("w1", "done")
        db.update_autopilot("r1", state="running")
        monkeypatch.setattr(agents, "flush", lambda *a, **k: None)
        if case == "lookup_failure":
            with monkeypatch.context() as lookup:
                lookup.setattr(inbox, "dismissed_keys", Mock(side_effect=OSError("lookup failed")))
                assert ask(ref)
        assert not ask(ref)
        if case == "lookup_failure":
            with monkeypatch.context() as lookup:
                lookup.setattr(inbox, "dismissed_keys", Mock(side_effect=OSError("lookup failed")))
                assert autopilot.on_stop(db, db.get_agent("r1"), {}) is None
        assert not ask(ref)
        assert autopilot.on_stop(db, db.get_agent("r1"), {}) is None
        assert cards() == own
        if case == "quiet":
            # A second card handed over and then closed leaves the first one's wait in place.
            card_open = inbox.card_open
            with monkeypatch.context() as second:
                second.setattr(inbox, "card_open", lambda db, root, name, **k: (
                    inbox.CardState.OPEN if name == "visual:r1:other" else card_open(db, root, name, **k)))
                assert not ask("visual:r1:other")
            assert autopilot.on_stop(db, db.get_agent("r1"), {}) is None
        db.add_agent(Agent("w2", ws.id, "developer", "claude", "r1", "assign", "idle", "@3", None, now))
        db.add_open_item("w2", "r1", "question", "Which files should I update?", now, now)
        assert autopilot.on_stop(db, db.get_agent("r1"), {})["decision"] == "block"
        db.set_status("w2", "done")
        db.update_autopilot("r1", nudged_time=None)
        routes_actions.goal_plan_offer(db, {}, {"root": "r1", "accept": False, "offer": offer})
        assert autopilot.on_stop(db, db.get_agent("r1"), {}) is not None
        if case == "lookup_failure":
            db.update_autopilot("r1", nudged_time=None)
            with monkeypatch.context() as lookup:
                lookup.setattr(inbox, "dismissed_keys", Mock(side_effect=OSError("lookup failed")))
                decision = autopilot.on_stop(db, db.get_agent("r1"), {})
                assert decision is not None and decision["decision"] == "block"
        return
    if card == "worker_menu":
        # Handoff rechecks the pane before changing who can answer the prompt.
        with monkeypatch.context() as pane:
            pane.setattr(tmux, "capture", Mock(side_effect=[MENU, tmux.TmuxError("capture failed")]))
            assert inbox.card_open(db, "r1", ref, handed_by="r1") is inbox.CardState.UNKNOWN
        # Only its supervisor can: the worker naming its own prompt leaves it where it is.
        assert inbox.card_open(db, "r1", ref, handed_by="w1") is inbox.CardState.CLOSED
        assert worker_prompts.with_supervisor(db, db.get_agent("w1"))
    # The card the person has is the question: nothing is asked, and the card shows (a prompt handed to them).
    assert not ask(ref)
    assert cards() == own
    # A ref naming no card the person has (made up, or a request whose hold is gone) asks as usual.
    stale = ref.rsplit(":", 1)[0] + (":ask-0" if card == "permission" else ":made-up")
    assert ask(stale)
    if card == "visual":
        # Revised to ask something else: the first decision's ref doesn't name it.
        mcp_server.publish_visual("Release day", "<p>Release day</p>", "Which day?",
                                  [mcp_server.VisualOption(id="mon", label="Monday"),
                                   mcp_server.VisualOption(id="tue", label="Tuesday")], visual_id=ref.split(":")[2])
        assert ask(ref)
    if card in ("visual", "pr_ready"):
        [item] = shown()
        db.conn.execute("INSERT INTO inbox_dismissed (key) VALUES (?)", (inbox._dismiss_key(item),))
        assert not cards()
        assert ask(ref)
        return
    if card == "worker_menu":
        # Another menu replaces it in the same spell of waiting: that ref no longer names the person's card.
        screen[0] = OTHER_MENU
        assert ask(ref)
        screen[0] = MENU
    if card == "pane_permission":
        screen[0] = ""
        assert ask(ref)
        return
    if card == "worker_prompt":
        # The same prompt in a newer spell of waiting is another card: the old ref asks as usual.
        db.set_status("w1", "processing")
        db.set_status("w1", "waiting")
        db.conn.execute("UPDATE agents SET status_since = status_since + 1 WHERE id = 'w1'")    # Windows' clock may not have moved
        assert ask(ref)
        return
    # Once the person answers the card, its ref names nothing open: a later ask is asked.
    if card == "permission":
        with monkeypatch.context() as hook:
            hook.setattr(live, "outcome", lambda request_id: "consumed")   # the hook took the answer
            inbox.answer_permission(db, "w1", "ask-1", digests["ask-1"], "allow_once")
    elif card == "worker_menu":
        [menu] = [i for i in shown() if i.choices]
        inbox.choose_answer(db, "w1", menu.request_id, choice="1")
        db.set_status("w1", "processing")
    else:
        routes_actions.goal_plan_offer(db, {}, {"root": "r1", "accept": False, "offer": offer})
    assert ask(ref)


def test_plan_revision_request_is_the_plans_one_card_until_answered(db, plan, clock, monkeypatch):  # noqa: F811
    from brindle import plan_ownership, plan_revision_requests
    from brindle.approval_sources import PERSON_IN_APP

    building(db, clock)
    ready = InboxItemDTO(kind=plan_ownership.SHIP_READY, reason="ready to ship?", plan_id=plan, agent_id=ROOT,
                         root_id=ROOT, workspace_id="ws1", request_id="")
    monkeypatch.setattr(plan_ownership, "ship_inbox_items",
                        lambda _db, repo, _me: [ready] if repo in (None, REPO) else [])

    def cards(repo=None):
        return [(i.kind, i.request_id) for i in inbox.items(db, repo) if i.root_id == ROOT]

    before = cards()
    asked_for = plan_revision_requests.request(db, db.get_agent(ROOT), plan, 1, 1, "The API can't filter by org.")
    assert cards() == cards(REPO) == [(inbox.PLAN_REVISION, asked_for["id"])]
    assert cards("/another/repo") == []
    with patch.object(identity_lock, "locked_by", lambda root_id: root_id == ROOT):
        assert cards() == []
    plan_revision_requests.resolve(db, ROOT, asked_for["id"], 1, 1, False, approval=PERSON_IN_APP)
    assert cards() == before == [(ready.kind, "")]
