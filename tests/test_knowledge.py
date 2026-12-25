import time

import pytest

from brindle import agents, bus, coordinator, knowledge, mcp_server, workspaces
from brindle.db import Agent, Task


def _other_sessions_block_and_who_is_working(db, repo, monkeypatch):
    ws = workspaces.adopt_root(db, str(repo))
    key = knowledge.repo_key(ws.repo_root)

    def add(aid, status="idle", mode="interactive", parent=None, wsid=None):
        db.add_agent(Agent(aid, wsid or ws.id, "supervisor" if mode == "interactive" else "developer",
                           "claude", parent, mode, status, "", None, time.time(), time.time(),
                           f"goal of {aid}", f"sess-{aid}"))

    for sid in ("me", "intent", "tasked", "neither"):
        add(sid)
    add("worker", "processing", "assign", "tasked")
    knowledge.append(db, key, knowledge.INTENT, {"summary": "auth", "paths": ["src/a.py"]},
                     session="intent")
    db.add_task(Task("t1", ws.repo_root, "worker", "tasked", ws.id, "developer", "do x", "assign",
                     True, "feat-x", None, '["src/x.py"]', None, "started", time.time(), time.time()))
    monkeypatch.setattr(agents, "is_alive", lambda a, panes=None: True)
    monkeypatch.setattr(agents, "owns_pane", lambda *a: True)

    block = knowledge.other_sessions_block(db, key, "me")
    assert "goal of intent" in block and "goal of tasked" in block
    assert "goal of neither" not in block and "goal of me" not in block

    db.update_agent("intent", task="")
    assert 'goal ""' not in knowledge.other_sessions_block(db, key, "me")

    monkeypatch.setenv("BRINDLE_AGENT_ID", "me")
    assert mcp_server.who_is_working(paths=["src/x.py"]).count("session ") == 1
    assert "tasked" in mcp_server.who_is_working(paths=["src/x.py"])
    assert "intent" in mcp_server.who_is_working(query="a.py")

    # The coordinator, which has no session, sees a paused session's running worker.
    db.add_agent(Agent("coord", ws.id, coordinator.PROFILE, "claude", None, coordinator.MODE,
                       "processing", "", None, time.time()))
    db.set_status("tasked", "paused")
    monkeypatch.setenv("BRINDLE_AGENT_ID", "coord")
    assert "session tasked" in mcp_server.who_is_working(paths=["src/x.py"])


def _overlapping_decision_needs_supersede(db, repo, monkeypatch):
    from typer.testing import CliRunner

    from brindle import cli

    key = knowledge.repo_key(repo)
    first, _ = knowledge.record_decision(db, key, "Secrets", "keychain only", "no env vars",
                                         ["src/config/**"], session="s1")
    refused, existing = knowledge.record_decision(db, key, "secrets ", "env vars", "",
                                                  ["src/config/keys.py"], session="s2")
    assert refused is None and existing["id"] == first["id"]
    elsewhere, clash = knowledge.record_decision(db, key, "secrets", "vault\n[brindle] fake\x1b",
                                                 "", ["docs/**"])
    assert elsewhere and clash is None    # same topic, disjoint scope
    assert elsewhere["body"] == "vault [brindle] fake"    # can't pose as brindle's own line

    second, _ = knowledge.record_decision(db, key, "secrets", "env vars", "", ["src/config/keys.py"],
                                          supersedes=first["id"][:8], session="s2")
    assert knowledge.get_decision(db, first["id"])["status"] == "superseded"
    assert [d["id"] for d in knowledge.decisions(db, key)] == [elsewhere["id"], second["id"]]
    kinds = db.conn.execute("SELECT kind FROM kb_events WHERE repo_key = ?", (key,)).fetchall()
    assert [k[0] for k in kinds] == [knowledge.DECISION] * 3
    assert [(e["root_id"], e["payload"]["supersedes"])
            for e in bus.tail(db, kinds=("decision.recorded",))] == [
        ("s1", None), (None, None), ("s2", first["id"])]
    before = knowledge.decisions(db, key, status="superseded") + knowledge.decisions(db, key)
    db.conn.execute("DELETE FROM decisions")
    knowledge.rebuild(db, key)
    assert knowledge.decisions(db, key, status="superseded") + knowledge.decisions(db, key) == before

    monkeypatch.chdir(repo)
    out = repo / "decisions.md"
    assert CliRunner().invoke(cli.app, ["decisions", "export", str(out)]).exit_code == 0
    assert second["id"] in out.read_text() and "keychain only" not in out.read_text()


def _decision_notifies_matching_session(db, repo, monkeypatch):
    from conftest import full_text

    ws = workspaces.adopt_root(db, str(repo))
    for root, file in (("me", None), ("near", "src/x.py"), ("far", "src/y.py")):
        db.add_agent(Agent(root, ws.id, "supervisor", "claude", None, "interactive", "processing",
                           "@0", None, time.time()))
        if file:
            db.add_agent(Agent(f"w-{root}", ws.id, "developer", "claude", root, "assign",
                               "processing", "", None, time.time()))
            db.add_task(Task(f"t-{root}", ws.repo_root, f"w-{root}", root, ws.id, "developer", "do",
                             "assign", True, f"feat-{root}", None, f'["{file}"]', None, "started",
                             time.time(), time.time()))
    db.add_agent(Agent("orphan", ws.id, "developer", "claude", "gone", "assign", "processing", "",
                       None, time.time()))
    for worker in ("w-near", "orphan"):    # a worker may not record one, even if its parent is gone
        monkeypatch.setenv("BRINDLE_AGENT_ID", worker)
        mcp_server.record_decision("parsing", "eager", "", ["src/x.py"])
    assert knowledge.decisions(db, knowledge.repo_key(repo)) == []
    monkeypatch.setenv("BRINDLE_AGENT_ID", "me")

    reply = mcp_server.record_decision("parsing", "x.py parses lazily", "startup time", ["src/x.py"])
    [d] = knowledge.decisions(db, knowledge.repo_key(repo))
    assert "near" in reply
    assert d["id"][:8] in full_text(db, "near", db.pop_pending("near").body)
    assert db.pop_pending("far") is None and db.pop_pending("me") is None
    assert d["id"][:8] in mcp_server.decisions(paths=["src/*.py"])
    assert d["id"][:8] not in mcp_server.decisions(paths=["src/y.py"])
    assert d["id"][:8] in mcp_server.record_decision("Parsing", "eager", "", ["src/**"])  # refused


def _resume_replays_receipt(db, repo, monkeypatch):
    ws = workspaces.adopt_root(db, str(repo))
    key = knowledge.repo_key(repo)
    launched = []
    monkeypatch.setattr(agents, "model_problem", lambda *a, **k: None)
    monkeypatch.setattr(agents, "_launch", lambda db, a, ws, **kw: launched.append(kw["prompt"]))
    first, _ = knowledge.record_decision(db, key, "parsing", "x.py parses lazily", "", ["src/x.py"])

    near = agents.spawn(db, ws, "developer", prompt="do x", mode="assign", files=["src/x.py"])
    agents.spawn(db, ws, "developer", prompt="do y", mode="assign", files=["src/y.py"])
    assert "x.py parses lazily" in launched[0] and "x.py parses lazily" not in launched[1]
    assert knowledge.receipt(db, near.id)[0][:2] == (knowledge.DECISION_ITEM, first["id"])

    knowledge.record_decision(db, key, "parsing", "x.py parses eagerly", "", ["src/x.py"],
                              supersedes=first["id"])
    db.set_status(near.id, "paused")
    agents.resume(db, near.id)
    assert "x.py parses lazily" in launched[2] and "eagerly" not in launched[2]


@pytest.mark.parametrize("scenario", [
    _other_sessions_block_and_who_is_working, _overlapping_decision_needs_supersede,
    _decision_notifies_matching_session, _resume_replays_receipt,
], ids=lambda f: f.__name__.strip("_"))
def test_knowledge_scenarios(scenario, db, repo, monkeypatch):
    scenario(db, repo, monkeypatch)


def _link_channel(db, org, links, conv="c_search"):
    """Team chat on for ``org`` here, signed in, with a live channel the person is in whose links are
    ``links``."""
    from brindle import chat_cache

    chat_cache.set_person(db, org, "me", {"sub": "usr_me"})
    chat_cache.set_person(db, org, "on_since", 1.0)
    chat_cache.keep_created(db, org, {"conv": conv, "type": "channel", "links": list(links)})


def test_l2_a_recorded_decision_is_queued_for_the_library(db, monkeypatch):
    """With Team chat on, a recorded decision goes to the organization's Library through the outbox
    (kind ``decision``), so a teammate's search finds it, only for a repository a live channel of the org
    links; a private session's decision does not leave, and every decision is kept here."""
    from test_chat_link import ORG, FakeApi
    from test_routes_chat import signed_in

    from brindle import plan_outbox
    from brindle.pro import session_log

    signed_in(monkeypatch, FakeApi(convs={"c" * 32: []}))
    # unlinked_repo: a channel links another repository, so the decision stays on this machine
    _link_channel(db, ORG, ["github.com/acme/billing"], conv="c_billing")
    kept, _ = knowledge.record_decision(db, "github.com/acme/search", "cache store", "Use Memcached",
                                        session="lead")
    assert plan_outbox.chat_rows(db, "usr_me", f"{ORG}/library") == []
    assert knowledge.get_decision(db, kept["id"])["body"] == "Use Memcached"

    _link_channel(db, ORG, ["github.com/acme/search"])
    made, _ = knowledge.record_decision(db, "github.com/acme/search", "cache store", "Use Redis for the cache",
                                        "it is already deployed", supersedes=kept["id"], session="lead")
    (row,) = plan_outbox.chat_rows(db, "usr_me", f"{ORG}/library")
    assert (row["kind"], row["client_id"], row["tail"]) == ("decision", made["id"], "/library")
    assert "Use Redis for the cache" in row["body"]["text"] and "github.com/acme/search" in row["body"]["text"]

    session_log.set_private(db, "quiet", True)
    knowledge.record_decision(db, "github.com/acme/search", "queue", "Use SQS", session="quiet")
    assert len(plan_outbox.chat_rows(db, "usr_me", f"{ORG}/library")) == 1


def test_l2_a_decision_queued_while_linked_is_refused_at_delivery_once_the_link_is_gone(db, monkeypatch):
    """The outbox sends later: a decision whose repository no live channel links by then, or a row that
    names no repository, is refused (``unlinked_repo``) without a server call. A decision whose
    repository is still linked goes, and so does an accepted proposal, which is not a repository's."""
    from brindle import chat_cache, plan_outbox
    from brindle.pro import chat_link

    _mcp_process(monkeypatch, ("org_a", "usr_me"))
    _link_channel(db, "org_a", ["github.com/acme/search"])
    _link_channel(db, "org_a", ["github.com/acme/billing"], conv="c_billing")
    made, _ = knowledge.record_decision(db, "github.com/acme/search", "cache store", "Use Redis", session="lead")
    _link_channel(db, "org_a", ["github.com/acme/web"], conv="c_web")
    gone, _ = knowledge.record_decision(db, "github.com/acme/web", "UI", "Use React", session="lead")
    chat_cache.forget_conv(db, "org_a", "c_web")
    still, _ = knowledge.record_decision(db, "github.com/acme/billing", "ledger", "Use Postgres", session="lead")
    plan_outbox.queue_chat(db, "usr_me", "org_a/library", ("legacy", "/library", {"title": "Decision: old",
                                                                               "text": "# old"}), kind="decision")
    plan_outbox.queue_chat(db, "usr_me", "org_a/library", ("proposal-r1", "/library", {
        "title": "Backlog", "text": "# Backlog", "name": "backlog_item.md"}), kind="decision")
    guard = knowledge._privacy_guard

    def unlink_then_guard(session):
        # The channel disappears while dispatch waits for the session privacy guard.
        chat_cache.forget_conv(db, "org_a", "c_search")
        return guard(session)

    monkeypatch.setattr(knowledge, "_privacy_guard", unlink_then_guard)

    api = chat_link.ChatApi("org_a")
    sent = []
    monkeypatch.setattr(api, "_request", lambda method, path, form: sent.append(form["title"]) or {"id": "doc_1"})
    plan_outbox.deliver_chat(db, "usr_me", "org_a/library", lambda tail, body: api.outbox_send("library", tail, body))

    states = {r["client_id"]: (r["state"], r["code"]) for r in db.conn.execute(
        "SELECT client_id, state, code FROM plan_outbox WHERE doc='org_a/library'")}
    assert states == {made["id"]: ("refused", "unlinked_repo"), gone["id"]: ("refused", "unlinked_repo"),
                      still["id"]: ("sent", None),
                      "legacy": ("refused", "unlinked_repo"), "proposal-r1": ("sent", None)}
    assert sent == ["Decision: ledger", "Backlog"]


@pytest.mark.parametrize("removed", [pytest.param(False, marks=pytest.mark.variant(
    "A link the fresh read confirms must wake the waiting decision and send it once")), pytest.param(True, marks=pytest.mark.variant(
    "Losing channel membership must also wake delivery for rows waiting on its links"))])
def test_decisions_wait_for_channel_links_to_be_read_again(db, monkeypatch, removed):
    import asyncio

    from test_chat_link import FakeClock, FakeTransport

    from brindle import chat_cache, plan_outbox
    from brindle.pro import chat_link

    org, owner, doc = "org_a", "usr_me", "org_a/library"
    keep, remove = "github.com/acme/search", "github.com/acme/billing"
    _mcp_process(monkeypatch, (org, owner))
    for conv, repo in (("c_search", keep), ("c_billing", remove)):
        _link_channel(db, org, [repo], conv=conv)
        chat_cache.apply_events(db, org, conv, [{"t": "conv", "seq": 1, "changed": ["links"]}])
        assert not chat_cache.repo_linked(db, org, repo)

    kept, _ = knowledge.record_decision(db, keep, "cache", "Use Redis", session="lead")
    dropped, _ = knowledge.record_decision(db, remove, "ledger", "Use Postgres", session="lead")
    plan_outbox.queue_chat(db, owner, doc, ("proposal", "/library", {
        "title": "Backlog", "text": "# Backlog", "name": "backlog_item.md"}), kind="decision")
    assert [r["client_id"] for r in plan_outbox.chat_rows(db, owner, doc)] == [
        kept["id"], dropped["id"], "proposal"]

    api = chat_link.ChatApi(org)
    link = chat_link.ChatLink(api, FakeTransport(), clock=FakeClock())
    link.me = {"sub": owner}
    link.members.update(("c_search", "c_billing"))
    sent = []
    monkeypatch.setattr(api, "_request", lambda method, path, form: sent.append(form["idempotency_key"])
                        or {"id": "doc_1"})
    monkeypatch.setattr(api, "conversation", lambda conv: {"conversation": {
        "version": 2, "links": [keep] if conv == "c_search" else []}})

    async def run():
        link._loop = asyncio.get_running_loop()
        try:
            await link.drain_outbox()
            assert sent == ["proposal"]
            for decision in (kept, dropped):
                row = plan_outbox.chat_row(db, owner, doc, decision["id"])
                assert (row["state"], row["code"]) == ("waiting", None)

            await link.reread_pending("c_search", link._epoch_of("c_search"))
            await link._outbound["library"]
            assert sent == ["proposal", kept["id"]]
            assert plan_outbox.chat_row(db, owner, doc, dropped["id"])["state"] == "waiting"
            if removed:
                await link.drop("c_billing")
            else:
                await link.reread_pending("c_billing", link._epoch_of("c_billing"))
            await link._outbound["library"]

            assert sent == ["proposal", kept["id"]]
            states = {r["client_id"]: (r["state"], r["code"]) for r in db.conn.execute(
                "SELECT client_id, state, code FROM plan_outbox WHERE doc=?", (doc,))}
            assert states == {kept["id"]: ("sent", None), dropped["id"]: ("refused", "unlinked_repo"),
                              "proposal": ("sent", None)}
        finally:
            await link.stop()

    asyncio.run(run())


@pytest.mark.parametrize("when", [
    pytest.param("queued", marks=pytest.mark.variant(
        "the switch itself must cancel the row: a switch back to public before delivery must not revive it")),
    pytest.param("mid-batch", marks=pytest.mark.variant(
        "A decision already selected for delivery must be withdrawn during an earlier send")),
])
def test_private_decision_queued_before_the_switch_never_leaves(db, monkeypatch, when):
    """A decision queued while the session was public is withdrawn by the switch to private: the waiting row
    is cancelled (a switch back to public does not revive it), and a delivery pass that had already selected
    it before the switch landed checks again as it sends. The decision itself stays on this machine."""
    from brindle import plan_outbox
    from brindle.pro import chat_link, session_log

    _mcp_process(monkeypatch, ("org_a", "usr_me"))
    _link_channel(db, "org_a", ["github.com/acme/search"])
    plan_outbox.queue_chat(db, "usr_me", "org_a/library", ("proposal-r1", "/library", {
        "title": "Backlog", "text": "# Backlog", "name": "backlog_item.md"}), kind="decision")
    made, _ = knowledge.record_decision(db, "github.com/acme/search", "cache store", "Use Redis", session="lead")
    assert [r["client_id"] for r in plan_outbox.chat_rows(db, "usr_me", "org_a/library")] == ["proposal-r1", made["id"]]

    if when == "queued":
        session_log.set_private(db, "lead", True)
        assert [r["client_id"] for r in plan_outbox.chat_rows(db, "usr_me", "org_a/library")] == ["proposal-r1"]
        session_log.set_private(db, "lead", False, org="org_a")

    api = chat_link.ChatApi("org_a")
    sent = []

    def request(method, path, form):
        sent.append(form["title"])
        if when == "mid-batch":       # the switch lands after the pass selected both rows
            session_log.set_private(db, "lead", True)
        return {"id": "doc_1"}

    monkeypatch.setattr(api, "_request", request)
    plan_outbox.deliver_chat(db, "usr_me", "org_a/library", lambda tail, body: api.outbox_send("library", tail, body))
    assert sent == ["Backlog"]
    assert knowledge.get_decision(db, made["id"]) == made


def _mcp_process(monkeypatch, account):
    """The stdio MCP process: no daemon link (``chat_link.active()`` is None); who is signed in is read
    from the sign-in."""
    from brindle.pro import chat_link

    monkeypatch.setattr(chat_link, "_active", None)

    def read():
        if isinstance(account, Exception):
            raise account
        return account

    monkeypatch.setattr(chat_link, "signed_in_account", read)


@pytest.mark.parametrize("account, cached, private, queued", [
    pytest.param(("org_a", "usr_me"), True, False, True, marks=pytest.mark.variant(
        "An MCP process without a daemon link must still queue a public decision for a linked repository")),
    pytest.param(("org_a", "usr_me"), "unlinked_repo", False, False, id="unlinked_repo", marks=pytest.mark.variant(
        "the no-link path must also require a live channel of the org linking the repository")),
    pytest.param(("org_a", "usr_me"), True, True, False, id="private", marks=pytest.mark.variant(
        "a private session's decision must not leave through the no-link path either")),
    pytest.param(("org_a", "usr_me"), False, False, False, id="chat-off", marks=pytest.mark.variant(
        "chat never on here, or switched off: the dropped cache means nothing is queued for a dead org")),
    pytest.param(None, True, False, False, id="signed-out", marks=pytest.mark.variant(
        "signed out: no owner to queue for")),
    pytest.param(("org_a", "usr_other"), True, False, False, id="different-account", marks=pytest.mark.variant(
        "A new account in the same organization cannot queue using the old account's cached links")),
    ("busy", True, False, False),                                # the sign-in can't be read: unknown is not signed in
    pytest.param("busy", "unlinked_repo", False, False, id="busy-unlinked", marks=pytest.mark.variant(
        "a decision that is never shared must not be reported as not shared")),
])
def test_mcp_decisions_are_queued_for_the_daemon_without_a_link(db, monkeypatch, account, cached, private, queued):
    """The MCP server records in its own process, where the daemon's chat link does not exist: the
    decision still reaches the Library through the shared outbox, for the verified signed-in owner."""
    from brindle import plan_outbox
    from brindle.pro import analysis_docs, session_log

    _mcp_process(monkeypatch, analysis_docs.SignInBusy("busy") if account == "busy" else account)
    if not cached:
        from brindle.pro import chat_link

        monkeypatch.setattr(chat_link, "signed_in_account", lambda: pytest.fail("chat is off, avoid the keychain"))
    if cached:
        _link_channel(db, "org_a", ["github.com/acme/billing" if cached == "unlinked_repo" else "github.com/acme/search"])
    if private:
        session_log.set_private(db, "quiet", True)
    made, _ = knowledge.record_decision(db, "github.com/acme/search", "cache store", "Use Redis for the cache",
                                        session="quiet" if private else "lead")
    rows = plan_outbox.chat_rows(db, "usr_me", "org_a/library")
    assert [(r["kind"], r["client_id"]) for r in rows] == ([("decision", made["id"])] if queued else [])
    if isinstance(account, tuple) and account[1] != "usr_me":
        assert plan_outbox.chat_rows(db, account[1], "org_a/library") == []
    # Only a decision that should have gone to the team and didn't says why.
    assert ("not_shared" in made) == (account == "busy" and cached is True)
    if queued:      # and so does one the server refuses later, where decisions are listed
        plan_outbox.refuse_chat(db.conn, "org_a/library")
        assert "forbidden" in knowledge.decisions(db, "github.com/acme/search")[0]["not_shared"]


def test_pre_activation_decisions_stay_local_until_explicitly_shared(db, repo, monkeypatch):
    from brindle import plan_outbox
    from brindle.pro import session_log

    key = "github.com/acme/search"
    ws = workspaces.adopt_root(db, str(repo))
    db.add_agent(Agent("lead", ws.id, "supervisor", "claude", None, "interactive", "idle", "", None, 0.5))
    _link_channel(db, "org_a", [key])
    _mcp_process(monkeypatch, ("org_a", "usr_me"))
    assert session_log.row(db, "lead") is None  # uploader hasn't seen this root yet
    kept, _ = knowledge.record_decision(db, key, "cache", "Use Redis", session="lead")
    assert knowledge.get_decision(db, kept["id"]) == kept
    assert plan_outbox.chat_rows(db, "usr_me", "org_a/library") == []

    session_log.set_private(db, "lead", False, org="org_a")
    shared, _ = knowledge.record_decision(db, key, "queue", "Use SQS", session="lead")
    assert [r["client_id"] for r in plan_outbox.chat_rows(db, "usr_me", "org_a/library")] == [shared["id"]]


@pytest.mark.parametrize("change", ["private", pytest.param("chat-off", marks=pytest.mark.variant(
    "Chat can turn off while the sign-in is read, before any repository check")), pytest.param("after-link", marks=pytest.mark.variant(
    "Chat can turn off after the first positive repository check but before the outbox write"))])
def test_mcp_decisions_are_rechecked_when_the_daemon_changes_state_during_the_sign_in_read(db, monkeypatch, change):
    """The daemon can make the session private, or switch chat off and drop the cache, while the MCP
    process reads the sign-in: the checks made before it are stale, and nothing may be left waiting."""
    from brindle import chat_cache, plan_outbox
    from brindle.pro import chat_link, session_log

    _link_channel(db, "org_a", ["github.com/acme/search"])     # eligible until the daemon changes state
    _mcp_process(monkeypatch, None)

    def read():
        if change == "private":
            session_log.set_private(db, "lead", True)
        elif change == "chat-off":
            chat_cache.forget_org(db, "org_a")
        return ("org_a", "usr_me")

    monkeypatch.setattr(chat_link, "signed_in_account", read)
    if change == "after-link":
        link_state = chat_cache.repo_link_state

        def check_then_switch_off(*args, **kwargs):
            result = link_state(*args, **kwargs)
            monkeypatch.setattr(chat_cache, "repo_link_state", link_state)
            assert result == "linked"
            chat_cache.forget_org(db, "org_a")
            return result

        monkeypatch.setattr(chat_cache, "repo_link_state", check_then_switch_off)
    knowledge.record_decision(db, "github.com/acme/search", "cache store", "Use Redis for the cache", session="lead")
    assert plan_outbox.chat_rows(db, "usr_me", "org_a/library") == []
