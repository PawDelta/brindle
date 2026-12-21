"""Supervisor sessions in Team chat: status, log and the permission events (card s2;
docs/design/team-chat/spec.md, sections 5.11 and 5.13)."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import threading
from pathlib import Path

import pytest

from brindle import bus, chat_cache, plan_outbox, wake
from brindle.db import DB, Agent, Workspace
from brindle.pro import session_log
from brindle.pro.chat_link import ChatApi


CONV = "c" * 32


# The fields the server's status route takes; it refuses any other (StatusIn, extra="forbid").
STATUS_FIELDS = {"repo", "branch", "tag", "goal", "state", "milestone", "blocked_on", "plan", "conv", "request",
                 "preset", "event"}


class Server:
    """The two session routes as the server takes them: each body recorded as it arrives."""

    def __init__(self) -> None:
        self.got: list[tuple[str, dict]] = []
        self.head = 0
        self.events: list[dict] = []

    def device_id(self) -> str:
        return "d" * 32

    def session_status(self, session: str, body: dict) -> dict:
        self.got.append(("status", body))
        return {"tag": body["tag"], "session_conv": "e" * 32}

    def log_append(self, session: str, body: dict) -> dict:
        self.got.append(("log", body))
        if body["first"] == self.head + 1:
            self.events.extend(body["events"])
            self.head += len(body["events"])
        return {"head": self.head}


def deliver(db: DB, server: Server, owner: str = "usr_me") -> None:
    """What the chat link does with the session's waiting rows (ChatLink.deliver_session)."""
    plan_outbox.deliver_chat(db, owner, session_log.doc("org_1", "root_1"),
                             lambda tail, body: session_log.send_row(db, server, "root_1", tail, body), kind="session")


def test_s2_permission_request_is_published_and_the_answer_path_is_reserved(tmp_path, monkeypatch):
    db = DB()
    chat_cache.save_bootstrap(db, "org_1", {"me": {"sub": "usr_me"}, "conversations": [
        {"conv": CONV, "type": "channel", "links": ["github.com/acme/search"]}]})
    branch = "feature/" + "nested/" * 40 + "search"
    ws = Workspace("ws", str(tmp_path), "search", "main", branch, None, str(tmp_path), None, "", 0)
    db.add_workspace(ws)
    db.add_agent(Agent("root_1", ws.id, "supervisor", "claude", None, "interactive", "idle", "", None, 0))
    milestone = "Index search results " * 15
    db.add_autopilot("root_1")
    db.set_milestones("root_1", [(milestone, "true", "")])
    db.record_check(db.milestones("root_1")[0].id, True, "")
    monkeypatch.setattr(chat_cache, "repo_address", lambda repo_root: "github.com/acme/search")
    session_log.note_offered(db, "root_1", "org_1", CONV)     # the uploader found it offered in #search
    assert session_log.queue_status(db, "root_1", "start")
    hold = {"id": "req_1", "kind": "bash", "detail": "git push origin main", "waits_on": "usr_me"}
    session_log.publish_permission(db, "root_1", hold, session_log.permission_offer(db, "root_1"))
    session_log.publish_permission_state(db, "root_1", "req_1", "answered")
    queued = db.conn.execute("SELECT payload FROM plan_outbox WHERE kind = 'session' ORDER BY seq").fetchall()
    assert [row[0].count('"permission_') for row in queued] == [0, 1, 1]
    [request] = json.loads(queued[1][0])["events"]
    assert (request["id"], request["state"], request["waits_on"], request["masked"]) == ("req_1", "pending", "usr_me", 1)
    assert not any("allow" in row[0] for row in queued)                 # nothing about the answer itself
    assert not hasattr(ChatApi, "permission_answer")

    server = Server()
    deliver(db, server)
    # The server's tag is now held, so the app is told to read the session again (F-settings-off-10).
    changed = bus.tail(db, kinds=("chat.changed",))
    assert [(e["payload"]["what"], e["payload"]["session"]) for e in changed] == [("session", "root_1")]
    assert [kind for kind, _ in server.got] == ["status", "log", "log"]
    assert set(server.got[0][1]) <= STATUS_FIELDS                       # the outbox's key stays off the status
    assert server.got[0][1]["branch"] == branch[:255]
    assert server.got[0][1]["milestone"] == milestone[:200]
    assert [body["first"] for _, body in server.got[1:]] == [1, 2]      # each batch after the server's head

    session_log.publish_permission(db, "root_1", {**hold, "id": "req_2"},   # still waiting when made private
                                   session_log.permission_offer(db, "root_1"))
    session_log.set_private(db, "root_1", True)                         # a private session publishes none of this
    session_log.publish_permission(db, "root_1", {**hold, "id": "req_3"}, session_log.permission_offer(db, "root_1"))
    waiting = db.conn.execute("SELECT payload FROM plan_outbox WHERE kind = 'session' AND state = 'waiting'"
                              " AND tail != '/log/delete'").fetchall()
    assert [json.loads(row[0]).get("event") for row in waiting] == ["finish"]   # what still waited is dropped


@pytest.mark.parametrize("change", [
    pytest.param("none", marks=pytest.mark.variant(
        "catches suppression of a valid public hold through the real deferred callback")),
    pytest.param("shared", marks=pytest.mark.variant("made while private, offered before the publish runs")),
    pytest.param("moved", marks=pytest.mark.variant("the offer moved to another channel before the publish runs")),
    pytest.param("reoffered", marks=pytest.mark.variant("private and offered in the same channel again since")),
    pytest.param("owner_back", marks=pytest.mark.variant("another account signed in and the first back since")),
    pytest.param("owner_at_enqueue", marks=pytest.mark.variant("another process signs another account in at enqueue")),
    pytest.param("unreadable", marks=pytest.mark.variant("the offer lookup can't open the database")),
])
def test_private_hold_is_published_only_to_the_offer_it_was_made_under(tmp_path, monkeypatch, change):
    """The hold route publishes off the loop, later: a switch or a new audience in between drops the request."""
    from starlette.requests import Request

    from brindle.daemon import events, holds, peer

    other = "d" * 32
    db = DB()
    chat_cache.save_bootstrap(db, "org_1", {"me": {"sub": "usr_me"}, "conversations": [
        {"conv": CONV, "type": "channel", "links": ["github.com/acme/search"]},
        {"conv": other, "type": "channel", "links": ["github.com/acme/search"]}]})
    ws = Workspace("ws", str(tmp_path), "search", "main", "main", None, str(tmp_path), None, "", 0)
    db.add_workspace(ws)
    db.add_agent(Agent("root_1", ws.id, "supervisor", "claude", None, "interactive", "idle", "", None, 0))
    monkeypatch.setattr(chat_cache, "repo_address", lambda repo_root: "github.com/acme/search")
    session_log.note_offered(db, "root_1", "org_1", CONV)
    if change == "shared":
        session_log.set_private(db, "root_1", True)         # private when the hold is made
    monkeypatch.setattr(events, "connected", 1)
    monkeypatch.setattr(peer, "caller_agents", lambda pid: {"root_1"})
    monkeypatch.setattr(holds.HOLDS, "_holds", {})
    monkeypatch.setattr(holds.HOLDS, "_outcomes", {})
    deferred: list[tuple] = []

    async def register():
        loop = asyncio.get_running_loop()
        real = loop.run_in_executor

        def defer(executor, fn, *args):
            if fn is holds._publish_hold:       # the publish runs only when the test says
                deferred.append(args)
                done = loop.create_future()
                done.set_result(None)
                return done
            return real(executor, fn, *args)
        monkeypatch.setattr(loop, "run_in_executor", defer)
        raw = json.dumps({"agent_id": "root_1", "request_id": "req_1", "digest": "dg", "nonce": "n" * 16,
                          "hold_until": 4e9, "about": {"tool": "Bash", "question": "git push"}}).encode()

        async def receive():
            return {"type": "http.request", "body": raw, "more_body": False}
        return await holds.register(Request({"type": "http", "method": "POST", "path": holds.PREFIX,
                                             "headers": [], peer.PEER_PID: 101}, receive))

    with monkeypatch.context() as m:
        if change == "unreadable":      # the chat lookup can't open the database: the hold is made all the same
            m.setattr("brindle.db.DB", lambda *a, **k: (_ for _ in ()).throw(sqlite3.OperationalError("locked")))
        assert asyncio.run(register()).status_code == 200
    assert holds.HOLDS.held("root_1", "req_1") is not None
    boot = {"conversations": [{"conv": c, "type": "channel", "links": ["github.com/acme/search"]}
                              for c in (CONV, other)]}
    if change == "owner_back":          # another process signs another account in, then the first again
        with monkeypatch.context() as m:
            m.setattr(session_log, "_switches", dict(session_log._switches))     # that process's own memory
            chat_cache.save_bootstrap(db, "org_1", {**boot, "me": {"sub": "usr_other"}})
            chat_cache.save_bootstrap(db, "org_1", {**boot, "me": {"sub": "usr_me"}})
    elif change == "owner_at_enqueue":  # another process signs another account in as the publish begins to queue
        real_tx, armed = DB.tx, [True]

        def tx(self):
            if self is not db and armed:
                armed.clear()
                db.conn.execute("UPDATE chat_person SET value=? WHERE org='org_1' AND name='me'",
                                (json.dumps({"sub": "usr_other"}),))
            return real_tx(self)
        monkeypatch.setattr(DB, "tx", tx)
    elif change == "shared":
        session_log.set_private(db, "root_1", False, org="org_1")
        session_log.note_offered(db, "root_1", "org_1", CONV)
    elif change == "moved":
        session_log.note_offered(db, "root_1", "org_1", other)
    elif change == "reoffered":
        session_log.set_private(db, "root_1", True)
        session_log.set_private(db, "root_1", False, org="org_1")
        session_log.note_offered(db, "root_1", "org_1", CONV)
    assert session_log.offered(db, "root_1")
    for args in deferred:
        holds._publish_hold(*args)
    published = [e for (payload,) in db.conn.execute(
        "SELECT payload FROM plan_outbox WHERE kind='session' AND tail='/log'").fetchall()
        for e in json.loads(payload)["events"] if e["kind"] == "permission_request"]
    assert [e["id"] for e in published] == (["req_1"] if change == "none" else [])


def _offered_session(tmp_path, monkeypatch) -> DB:
    db = DB()
    chat_cache.save_bootstrap(db, "org_1", {"me": {"sub": "usr_me"}, "conversations": [
        {"conv": CONV, "type": "channel", "links": ["github.com/acme/search"]}]})
    ws = Workspace("ws", str(tmp_path), "search", "main", "main", None, str(tmp_path), None, "", 0)
    db.add_workspace(ws)
    db.add_agent(Agent("root_1", ws.id, "supervisor", "claude", None, "interactive", "idle", "", None, 0))
    monkeypatch.setattr(chat_cache, "repo_address", lambda repo_root: "github.com/acme/search")
    session_log.note_offered(db, "root_1", "org_1", CONV)
    return db


@pytest.mark.parametrize("boundary", [
    pytest.param("server", marks=pytest.mark.variant("A permanent delivery refusal retains the transcript")),
    pytest.param("forget_org", marks=pytest.mark.variant("Sign-out and chat off must scrub even earlier refusals")),
    pytest.param("private", marks=pytest.mark.variant("Going private must remove already refused log batches")),
    pytest.param("upgrade", marks=pytest.mark.variant("Existing refusals outlive sign-out on older clients")),
])
def test_refused_payload_is_scrubbed_for_automatic_session_updates(tmp_path, monkeypatch, boundary):
    from brindle.pro.chat_link import ChatError

    db = _offered_session(tmp_path, monkeypatch)
    where = session_log.doc("org_1", "root_1")
    plan_outbox.queue_chat(db, "usr_me", "org_1/" + CONV, ("draft", "/messages", {"text": "my draft"}))
    assert session_log.queue_status(db, "root_1", "start")
    session_log.publish_permission(db, "root_1", {"id": "req_1", "kind": "bash", "detail": "git status"},
                                   session_log.permission_offer(db, "root_1"))

    def payloads():
        return [json.loads(r[0]) for r in db.conn.execute(
            "SELECT payload FROM plan_outbox WHERE doc=? AND kind='session' AND tail IN ('/status','/log') "
            "ORDER BY seq", (where,))]

    status, log = payloads()
    assert status["repo"] and log["events"]
    if boundary == "server":
        def refuse(tail, body):
            raise ChatError(403, "forbidden", "denied")

        plan_outbox.deliver_chat(db, "usr_me", where, refuse, kind="session")
        assert payloads() == [{}, {}]
    else:
        # An older client already retained a refused log alongside a waiting status.
        db.conn.execute("UPDATE plan_outbox SET state='refused' WHERE doc=? AND tail='/log'", (where,))
        if boundary == "forget_org":
            chat_cache.forget_org(db, "org_1")
            assert payloads() == [{}, {}]
        elif boundary == "private":
            session_log.set_private(db, "root_1", True)
            assert waiting_deletes(db) == 1
            assert payloads() == []     # the start never reached the server: nothing to finish
        else:
            db._migrate()
            assert payloads() == [status, {}]
            # A later open with nothing left to scrub must not contend with an unrelated writer.
            writer = DB()
            db.conn.execute("PRAGMA busy_timeout(0)")
            with writer.tx():
                db._migrate()
                assert payloads() == [status, {}]
    assert plan_outbox.chat_row(db, "usr_me", "org_1/", "draft")["body"] == {"text": "my draft"}


@pytest.mark.variant("Unlike an archived channel, the old channel is active and the repo still links elsewhere")
def test_removed_link_revokes_the_offer_before_the_next_tick(tmp_path, monkeypatch):
    from brindle import chat_verbs

    db = _offered_session(tmp_path, monkeypatch)
    assert session_log.offered(db, "root_1")
    assert chat_verbs._linked(db, "org_1", "root_1") == CONV
    # The old channel stays active and the repository is still linked elsewhere.
    other = "d" * 32
    chat_cache.save_bootstrap(db, "org_1", {"me": {"sub": "usr_me"}, "conversations": [
        {"conv": CONV, "type": "channel", "links": ["github.com/acme/other"]},
        {"conv": other, "type": "channel", "links": ["github.com/acme/search"]}]})
    assert not session_log.offered(db, "root_1")
    assert not chat_verbs.verbs(db, "root_1")
    with pytest.raises(chat_verbs.VerbError):
        chat_verbs._linked(db, "org_1", "root_1")
    assert not session_log.queue_status(db, "root_1", "renew")
    session_log.record_request(db, "root_1", "wr_1", CONV, "org_1", "limited", seq=1, sub="usr_me")
    assert chat_verbs.verbs(db, "root_1") == chat_verbs.REQUEST_SCOPE_VERBS

    # Once re-offered, only the new channel can deliver mentions or answers to earlier questions.
    assert session_log.note_offered(db, "root_1", "org_1", other)
    me = {"kind": "person", "sub": "usr_me", "session": "root_1"}
    jon = {"kind": "person", "sub": "usr_jon", "handle": "jon"}
    for conv, expected in ((CONV, 0), (other, 2)):
        events = [
            {"t": "message", "seq": 1, "id": f"{conv}:1", "by": me, "kind": "question", "text": "Ready?"},
            {"t": "thread", "seq": 2, "root": 1, "thread_seq": 1, "by": jon},
            {"t": "message", "seq": 3, "id": f"{conv}:3", "by": jon, "mentions": [me], "text": "Ready."},
        ]
        chat_cache.apply_events(db, "org_1", conv, events, head=3)
        chat_cache.apply_thread(db, "org_1", conv, 1, {"replies": [
            {"seq": 1, "root": 1, "id": f"{conv}:r1", "by": jon, "text": "Yes."}]})
        assert session_log.deliver_mail(db, "org_1", conv, events, "usr_me") == expected
        assert db.conn.execute("SELECT COUNT(*) FROM inbox WHERE agent_id='root_1'").fetchone()[0] == expected


def test_shell_provider_cannot_keep_or_reopen_a_team_chat_offer(tmp_path, monkeypatch):
    db = _offered_session(tmp_path, monkeypatch)
    with db.tx() as c:
        c.execute("UPDATE agents SET provider='shell' WHERE id='root_1'")
    assert not session_log.offered(db, "root_1")  # stale offer before the uploader runs
    assert not session_log.queue_status(db, "root_1", "renew")
    uploader = session_log.Uploader(lambda: db, live=lambda db: {"root_1": db.get_agent("root_1")})
    uploader.org = "org_1"
    uploader.tick(1)
    assert not session_log.row(db, "root_1")["conv"]
    assert session_log._context(db, "org_1", "root_1", {}) is None
    assert not session_log.note_offered(db, "root_1", "org_1", CONV)
    uploader.tick(2)
    assert not session_log.row(db, "root_1")["conv"]
    assert not _waiting_status_events(db)


def test_queued_tag_follows_rename_but_private_finish_keeps_published_tag(tmp_path, monkeypatch):
    db = _offered_session(tmp_path, monkeypatch)

    class Quiet(Server):
        def session_status(self, session, body):
            reply = super().session_status(session, body)
            if body["event"] == "state":
                session_log.set_tag(db, session, "later")  # local edit before the answer comes back
            return reply

        def log_delete(self, session):
            return {}

    server = Quiet()
    session_log.set_tag(db, "root_1", "old")
    assert session_log.queue_status(db, "root_1", "start")
    deliver(db, server)
    assert session_log.queue_status(db, "root_1", "renew")
    session_log.set_tag(db, "root_1", "new")
    deliver(db, server)
    assert [body["tag"] for _, body in server.got] == ["old", "new"]
    assert session_log.row(db, "root_1")["tag"] == "new"

    assert session_log.queue_status(db, "root_1", "state")
    deliver(db, server)
    assert session_log.row(db, "root_1")["tag"] == "later"

    session_log.set_private(db, "root_1", True)
    session_log.set_tag(db, "root_1", "personal")
    deliver(db, server)
    assert [(body["event"], body["tag"]) for _, body in server.got[-1:]] == [("finish", "new")]
    assert session_log.row(db, "root_1")["tag"] == "personal"


@pytest.mark.parametrize("closure", [
    pytest.param("private", marks=pytest.mark.variant("Withdrawal repeats the confirmed rename before another status")),
    pytest.param("finish", marks=pytest.mark.variant("Closing clears the offer before a queued renewal is sent")),
    pytest.param("pending", marks=pytest.mark.variant("A close races the server's rename response")),
])
def test_queued_tag_confirmed_rename_survives_closing_the_offer(tmp_path, monkeypatch, closure):
    from concurrent.futures import ThreadPoolExecutor
    from types import SimpleNamespace

    from brindle.daemon import routes_chat

    closing = threading.Event()
    lock = session_log._lock

    def close():
        other = DB()
        try:
            assert session_log.queue_status(other, "root_1", "finish")
        finally:
            other.conn.close()
            closing.set()

    def observe_lock(root_id):
        guard = lock(root_id)
        if guard.locked():  # The close must wait for confirmation. Otherwise let it finish first.
            closing.set()
        return guard

    class Renaming(Server):
        def rename_tag(self, session, tag):
            if closure == "pending":
                monkeypatch.setattr(session_log, "_lock", observe_lock)
                jobs.append(pool.submit(close))
                closing.wait()
            return {"tag": tag}

        def log_delete(self, session):
            return {}

    db = _offered_session(tmp_path, monkeypatch)
    server = Renaming()
    link = SimpleNamespace(org="org_1", api=server)
    monkeypatch.setattr(routes_chat, "_account", lambda db: (link.org, "usr_me", link))
    session_log.set_tag(db, "root_1", "old")
    assert session_log.queue_status(db, "root_1", "start")
    deliver(db, server)
    assert session_log.queue_status(db, "root_1", "renew")
    jobs = []
    with ThreadPoolExecutor(max_workers=1) as pool:
        result = routes_chat.chat_session_tag(db, {"root": "root_1"}, {"tag": "new"})
        for job in jobs:
            job.result()
    if closure == "private":
        session_log.set_private(db, "root_1", True)
        session_log.set_tag(db, "root_1", "personal")
    elif closure == "finish":
        assert session_log.queue_status(db, "root_1", "finish")
    deliver(db, server)
    expected = [] if closure == "private" else [("renew", "new")]
    assert [(body["event"], body["tag"]) for _, body in server.got[1:]] == [*expected, ("finish", "new")]
    assert result["tag"] == "new"


def _waiting_status_events(db: DB) -> list[str]:
    rows = db.conn.execute("SELECT payload FROM plan_outbox WHERE kind='session' AND state='waiting' "
                           "AND tail='/status' ORDER BY seq").fetchall()
    return [json.loads(r[0])["event"] for r in rows]


@pytest.mark.variant("a renewal built while shared must be dropped if the session goes private before enqueue")
def test_status_privacy_a_body_built_before_the_switch_is_not_queued_after_it(tmp_path, monkeypatch):
    db = _offered_session(tmp_path, monkeypatch)
    assert session_log.queue_status(db, "root_1", "start")
    deliver(db, Server())       # the server holds the start, so the switch owes it a finish
    build = session_log.status_body

    def build_then_switch(db, root_id, event):
        body = build(db, root_id, event)
        if event == "renew":            # the person goes private while the renewal's body is being built
            session_log.set_private(db, root_id, True)
        return body

    monkeypatch.setattr(session_log, "status_body", build_then_switch)
    assert not session_log.queue_status(db, "root_1", "renew")
    assert _waiting_status_events(db) == ["finish"]         # the finish stays; the old body is not queued after it


@pytest.mark.variant("Privacy cancels selected status updates while preserving the finish for an existing offer")
def test_status_privacy_a_row_purged_by_the_switch_is_not_sent_but_the_finish_is(tmp_path, monkeypatch):
    db = _offered_session(tmp_path, monkeypatch)
    assert session_log.queue_status(db, "root_1", "start")
    assert session_log.queue_status(db, "root_1", "state")

    class Quiet(Server):
        def log_delete(self, session):
            return {}

    send = session_log.send_row

    def switch_after_first(db, api, root_id, tail, body, **kw):
        reply = send(db, api, root_id, tail, body, **kw)
        if len(api.got) == 1 and not session_log.row(db, root_id)["private"]:
            # Between the dispatches: deliver_chat has already selected the second row.
            other = DB()
            try:
                session_log.set_private(other, root_id, True)
            finally:
                other.conn.close()
        return reply

    monkeypatch.setattr(session_log, "send_row", switch_after_first)
    server = Quiet()
    deliver(db, server)
    assert [b["event"] for _, b in server.got] == ["start"]     # the purged "state" body never leaves
    deliver(db, server)
    assert [b["event"] for _, b in server.got] == ["start", "finish"]   # the intentional finish is still sent


def test_status_privacy_each_dispatch_is_held_under_the_switch_lock_the_suggested_tag_one_too(tmp_path, monkeypatch):
    from brindle.pro.chat_link import ChatError

    db = _offered_session(tmp_path, monkeypatch)
    assert session_log.queue_status(db, "root_1", "start")
    held: list[bool] = []

    class TagTaken(Server):
        def session_status(self, session, body):
            held.append(session_log._lock(session).locked())    # the switch cannot land inside a dispatch
            if len(held) == 1:
                raise ChatError(409, "tag_taken", "", {"suggest": "search-2"})
            return super().session_status(session, body)

    server = TagTaken()
    deliver(db, server)
    assert held == [True, True]
    assert [b["tag"] for _, b in server.got] == ["search-2"]


@pytest.mark.parametrize("org, conv", [
    pytest.param("org_2", "d" * 32, marks=pytest.mark.variant(
        "A re-offer in another organization is a live offer the private check alone lets through")),
    pytest.param("org_1", CONV, marks=pytest.mark.variant(
        "A re-offer to the same place still must not revive a body built before the switch")),
])
def test_status_privacy_a_body_built_for_one_offer_is_not_queued_for_another(tmp_path, monkeypatch, org, conv):
    other_conv = "d" * 32
    db = _offered_session(tmp_path, monkeypatch)
    chat_cache.save_bootstrap(db, "org_2", {"me": {"sub": "usr_other"}, "conversations": [
        {"conv": other_conv, "type": "channel", "links": ["github.com/acme/search"]}]})
    assert session_log.queue_status(db, "root_1", "start")
    deliver(db, Server())       # the server holds the start, so the switch owes it a finish
    build = session_log.status_body

    def build_then_reoffer(db, root_id, event):
        body = build(db, root_id, event)
        if event == "renew":    # private, shared again, and offered again (maybe elsewhere) before the enqueue
            session_log.set_private(db, root_id, True)
            session_log.set_private(db, root_id, False)
            session_log.note_offered(db, root_id, org, conv)
        return body

    monkeypatch.setattr(session_log, "status_body", build_then_reoffer)
    assert not session_log.queue_status(db, "root_1", "renew")
    queued = db.conn.execute("SELECT owner, doc FROM plan_outbox WHERE kind='session' AND state='waiting' "
                             "AND tail='/status'").fetchall()
    assert [tuple(r) for r in queued] == [("usr_me", session_log.doc("org_1", "root_1"))]   # only the old finish


@pytest.mark.parametrize("reopen", [
    pytest.param(False, marks=pytest.mark.variant(
        "The sender must discard a selected log batch when the session stays private")),
    pytest.param(True, marks=pytest.mark.variant(
        "Reopening before delivery must not revive a transcript batch withdrawn while private")),
])
def test_selected_log_is_discarded_when_session_goes_private(reopen, monkeypatch):
    from test_chat_link import FakeTransport

    from brindle.pro.chat_link import ChatLink

    class SwitchDuringStatus(Server):
        org = "org_1"

    send = session_log.send_row

    def switch_after_status(db, api, root_id, tail, body, **kw):
        reply = send(db, api, root_id, tail, body, **kw)
        if tail == "/status":       # between the dispatches: deliver_chat has already selected both rows
            other = DB()
            try:
                session_log.set_private(other, root_id, True)
                if reopen:  # Public again, but the old batch was withdrawn.
                    session_log.set_private(other, root_id, False)
                    session_log.note_offered(other, root_id, api.org, CONV)
            finally:
                other.conn.close()
        return reply

    monkeypatch.setattr(session_log, "send_row", switch_after_status)
    db = DB()
    server = SwitchDuringStatus()
    session_log.note_offered(db, "root_1", server.org, CONV)
    doc = session_log.doc(server.org, "root_1")
    plan_outbox.queue_chat(db, "usr_me", doc, ("start", "/status", {"tag": "index"}), kind="session")
    plan_outbox.queue_chat(db, "usr_me", doc, ("batch", "/log", {"events": [{"text": "draft"}]}), kind="session")
    link = ChatLink(server, FakeTransport())
    link.me = {"sub": "usr_me"}
    asyncio.run(link.deliver_session("root_1"))

    assert bool(session_log.row(db, "root_1")["private"]) is not reopen
    assert [kind for kind, _ in server.got] == ["status"]
    assert session_log.row(db, "root_1")["uploaded_seq"] == 0


@pytest.fixture(autouse=True)
def signed_in_as_usr_me(monkeypatch):
    """Who is signed in, as the delete's send reads it (a test changes it to sign someone else in)."""
    from brindle.pro import chat_link

    monkeypatch.setattr(chat_link, "signed_in_account", lambda: ("org_1", "usr_me"))


class Deleting(Server):
    """A server whose transcript delete is cut off (network loss) until ``up``, or refused with ``refuse``."""

    org = "org_1"

    def __init__(self) -> None:
        super().__init__()
        self.up = False
        self.refuse = False
        self.deleted: list[str] = []

    def log_delete(self, session: str) -> dict:
        from brindle.pro.chat_link import ChatError

        if self.refuse:
            raise ChatError(403, "denied", "not yours")
        if not self.up:
            raise ChatError(503, "offline", "offline")
        self.deleted.append(session)
        self.head = 0
        self.events.clear()
        self.got.append(("delete", {}))
        return {"deleted": True}


def uploaded(db: DB, sub: str = "usr_me") -> None:
    """A session that sent its status to #search and shows its log there, for the person ``sub``."""
    chat_cache.save_bootstrap(db, "org_1", {"me": {"sub": sub}, "conversations": [
        {"conv": CONV, "type": "channel", "links": ["github.com/acme/search"]}]})
    session_log.set_private(db, "root_1", False)
    session_log.note_offered(db, "root_1", "org_1", CONV)
    with db.tx() as c:
        session_log._save(c, "root_1", status_at=1, uploaded_seq=3)


def deliver_as(server: Server, sub: str = "usr_me") -> None:
    """The chat link's own pass over the session's waiting rows, for the person ``sub``."""
    from test_chat_link import FakeTransport

    from brindle.pro.chat_link import ChatLink

    link = ChatLink(server, FakeTransport())
    link.me = {"sub": sub}
    asyncio.run(link.deliver_session("root_1"))


def sign_in(monkeypatch, account: tuple[str, str] | None) -> None:
    from brindle.pro import chat_link

    monkeypatch.setattr(chat_link, "signed_in_account", lambda: account)


def waiting_deletes(db: DB, owner: str | None = None) -> int:
    return db.conn.execute("SELECT COUNT(*) FROM plan_outbox WHERE kind='session' AND tail='/log/delete' "
                           "AND state='waiting' AND (? IS NULL OR owner=?)", (owner, owner)).fetchone()[0]


class Unanswered(Deleting):
    """A server that takes a status but whose answer is lost on the way back: it may hold it, or not."""

    def session_status(self, session: str, body: dict) -> dict:
        from brindle.pro.chat_link import ChatError

        self.got.append(("status", body))
        raise ChatError(503, "offline", "offline")


@pytest.mark.parametrize("delivery", [
    pytest.param("never", marks=pytest.mark.variant(
        "A start dropped before it was ever sent must not be followed by a finish publishing the goal")),
    pytest.param("uncertain", marks=pytest.mark.variant(
        "An unanswered start may have reached the server and needs a minimal close without disclosing the goal")),
    pytest.param("reopened", marks=pytest.mark.variant(
        "Receipts of an earlier offer, finished and reopened since, are no evidence the new start went out")),
])
def test_private_finish_before_first_delivery_publishes_nothing_the_server_never_had(tmp_path, monkeypatch,
                                                                                     delivery):
    db = _offered_session(tmp_path, monkeypatch)
    db.update_agent("root_1", task="rename the billing tables")
    if delivery == "reopened":
        earlier = Deleting()
        earlier.up = True
        assert session_log.queue_status(db, "root_1", "start")
        deliver(db, earlier)
        session_log.set_private(db, "root_1", True)
        deliver(db, earlier)                                # the earlier offer's finish and delete went out
        session_log.set_tag(db, "root_1", "billing")       # changed while private: never sent
        session_log.set_private(db, "root_1", False)
        session_log.note_offered(db, "root_1", "org_1", CONV)
    assert session_log.queue_status(db, "root_1", "start")
    if delivery == "uncertain":
        lost = Unanswered()
        deliver(db, lost)
        assert [b["event"] for _, b in lost.got] == ["start"]
    assert session_log.set_private(db, "root_1", True)["delete_log"]
    server = Deleting()
    server.up = True
    deliver(db, server)
    finishes = [{k: b[k] for k in ("event", "goal", "repo", "tag", "conv")} for kind, b in server.got
                if kind == "status"]
    # Never sent: the server holds nothing to close. Sent without an answer: a minimal close, without the goal.
    assert finishes == ([] if delivery != "uncertain" else
                        [{"event": "finish", "goal": "", "repo": "github.com/acme/search", "tag": "main", "conv": CONV}])
    assert server.deleted == ["root_1"]     # the log delete is kept either way


@pytest.mark.variant("A private finish must not disclose a goal edited after the last delivered status")
@pytest.mark.parametrize("closure", ["active", "finished", "reopened"])
def test_private_finish_after_a_goal_change_repeats_only_the_delivered_goal(tmp_path, monkeypatch, closure):
    db = _offered_session(tmp_path, monkeypatch)
    db.update_agent("root_1", task="ship the search index")
    assert session_log.queue_status(db, "root_1", "start")
    server = Deleting()
    server.up = True
    deliver(db, server)
    db.update_agent("root_1", task="rename the billing tables")     # never reaches the server
    assert session_log.queue_status(db, "root_1", "state")           # still waiting at the switch: dropped
    if closure != "active":
        assert session_log.queue_status(db, "root_1", "finish")
    session_log.set_private(db, "root_1", True)
    if closure == "reopened":
        session_log.set_private(db, "root_1", False)
        session_log.note_offered(db, "root_1", "org_1", CONV)
        assert session_log.queue_status(db, "root_1", "start")
    session_log.set_private(db, "root_1", True)     # still offline, the safe close is already queued
    deliver(db, server)
    assert [(kind, b.get("event"), b.get("goal")) for kind, b in server.got] == [
        ("status", "start", "ship the search index"), ("status", "finish", "ship the search index"),
        ("delete", None, None)]


@pytest.mark.variant("A second private switch must neither queue a second delete nor drop the waiting one")
def test_private_delete_delivery_survives_going_public_and_private_again():
    db = DB()
    uploaded(db)
    session_log.set_private(db, "root_1", True)
    session_log.set_private(db, "root_1", False)    # public again before the delete got through
    session_log.note_offered(db, "root_1", "org_1", CONV)
    session_log.set_private(db, "root_1", True)     # nothing uploaded since: no second delete, and none lost
    assert waiting_deletes(db) == 1


@pytest.mark.variant("A reopened session's first upload must not reach the server before the pending delete, "
                     "or the delete would erase the new log")
def test_private_delete_delivery_goes_before_a_new_upload_of_the_reopened_session():
    db = DB()
    uploaded(db)
    session_log.set_private(db, "root_1", True)
    session_log.set_private(db, "root_1", False)
    session_log.note_offered(db, "root_1", "org_1", CONV)
    plan_outbox.queue_chat(db, "usr_me", session_log.doc("org_1", "root_1"),
                           ("again", "/status", {"tag": "index"}), kind="session")
    session_log._queue(db, "org_1", "usr_me", "root_1", "/log", {"events": [{"text": "after"}]})
    server = Deleting()
    deliver_as(server)
    assert server.got == []                     # the new start waits behind the delete that is still cut off
    server.up = True
    deliver_as(server)
    assert [kind for kind, _ in server.got] == ["delete", "status", "log"]
    assert server.got[-1][1]["first"] == 1


@pytest.mark.parametrize("offline", [
    False,
    pytest.param(True, marks=pytest.mark.variant("A refusal can land in the same pass as a queued new start")),
])
def test_private_delete_refused_reopen(tmp_path, monkeypatch, offline):
    db = _offered_session(tmp_path, monkeypatch)
    uploaded(db)
    session_log.set_private(db, "root_1", True)
    server = Deleting()
    server.refuse = not offline
    deliver_as(server)
    session_log.set_private(db, "root_1", False)
    session_log.note_offered(db, "root_1", "org_1", CONV)
    session_log.queue_status(db, "root_1", "start")
    with db.tx():
        session_log._queue_events(db, "root_1", [{"text": "new"}])
    if offline:
        assert session_log.log_delete_state(db, "root_1") == "waiting"
        assert logged_texts(db) == ["new"]
    server.refuse = True
    deliver_as(server)
    deliver_as(server)
    assert server.got == []
    assert not session_log.offered(db, "root_1")
    assert session_log.log_delete_state(db, "root_1") == "unconfirmed"
    assert session_log.row(db, "root_1")["uploaded_seq"] == 3
    session_log.set_private(db, "root_1", True)
    server.refuse, server.up = False, True
    deliver_as(server)
    assert server.deleted == ["root_1"]
    assert session_log.log_delete_state(db, "root_1") is None
    assert session_log.row(db, "root_1")["uploaded_seq"] == 0


def test_ordered_delete_withdraws_selected_log_only_after_success(tmp_path, monkeypatch):
    from test_chat_link import FakeApi
    from test_routes_chat import signed_in

    from brindle.daemon.routes_chat import chat_session_log_delete
    from brindle.service.errors import ServiceError

    server = Deleting()
    api = FakeApi(org=server.org, convs={CONV: []})
    monkeypatch.setattr(api, "log_delete", server.log_delete, raising=False)
    signed_in(monkeypatch, api)
    db = _offered_session(tmp_path, monkeypatch)
    uploaded(db)
    doc = session_log.doc(api.org, "root_1")
    plan_outbox.queue_chat(db, api.sub, doc, ("old", "/log", {"events": [{"text": "old"}]}), kind="session")
    with pytest.raises(ServiceError) as error:
        chat_session_log_delete(db, {"root": "root_1"}, {})
    assert error.value.http_status == 503
    assert session_log.row(db, "root_1")["uploaded_seq"] == 3

    def delete_before_send(tail, body):
        # The outbox has selected the batch but the sender has yet to take the session lock.
        server.up = True
        chat_session_log_delete(db, {"root": "root_1"}, {})
        return session_log.send_row(db, server, "root_1", tail, body, account=(api.org, api.sub))

    plan_outbox.deliver_chat(db, api.sub, doc, delete_before_send, kind="session")
    plan_outbox.queue_chat(db, api.sub, doc, ("new", "/log", {"events": [{"text": "new"}]}), kind="session")
    deliver_as(server)
    assert [kind for kind, _ in server.got] == ["delete", "log"]
    assert server.got[-1][1]["first"] == 1
    assert server.got[-1][1]["events"] == [{"text": "new"}]

    # A direct deletion can also satisfy a refused private switch after reopening.
    session_log.set_private(db, "root_1", True)
    server.refuse = True
    deliver_as(server)
    session_log.set_private(db, "root_1", False)
    assert session_log.log_delete_state(db, "root_1") == "unconfirmed"
    server.refuse = False
    chat_session_log_delete(db, {"root": "root_1"}, {})
    assert session_log.log_delete_state(db, "root_1") is None
    assert session_log.note_offered(db, "root_1", api.org, CONV)
    with db.tx():
        assert session_log._queue_events(db, "root_1", [{"text": "resumed"}]) == 1
    deliver_as(server)
    assert [kind for kind, _ in server.got[-2:]] == ["delete", "log"]
    assert server.got[-1][1]["first"] == 1


@pytest.mark.parametrize("paused,lost", [
    pytest.param(True, False, marks=pytest.mark.variant("A paused session has no offer row after sign-out")),
    pytest.param(False, False, marks=pytest.mark.variant("A live session can already be private on the next tick")),
    pytest.param(False, True, id="first_append", marks=pytest.mark.variant(
        "The server stored the first batch but sign-out precedes any acknowledgement")),
])
def test_private_signin_deletes_returning_owners_public_log(tmp_path, monkeypatch, paused, lost):
    from brindle.native.events import EventLog
    from brindle.pro.chat_link import ChatError

    db = DB()
    events = EventLog(native_session(db, tmp_path, monkeypatch))
    server = Deleting()
    monkeypatch.setattr(chat_cache, "device_id", lambda **kw: server.device_id())
    running = {"root_1": db.get_agent("root_1")}
    uploader = session_log.Uploader(lambda: db, live=lambda db: running, holds=object())
    uploader.org = "org_1"
    uploader.tick(1)
    events.record("assistant", text="public")
    if paused:
        running.clear()
    uploader.tick(2)
    if lost:
        def unanswered(session, body):
            Server.log_append(server, session, body)
            raise ChatError(503, "offline", "offline")

        monkeypatch.setattr(server, "log_append", unanswered)
    deliver(db, server)
    assert server.events
    if lost:
        assert session_log.row(db, "root_1")["uploaded_seq"] == 0
        assert not db.conn.execute("SELECT 1 FROM chat_log_heads WHERE root_id='root_1' AND head<>0").fetchone()
    chat_cache.forget_org(db, "org_1")
    chat_cache.save_bootstrap(db, "org_1", {"me": {"sub": "usr_me"}, "conversations": []})
    chat_cache.set_person(db, "org_1", "on_since", 1)
    uploader.tick(3)
    if not paused:
        assert session_log.row(db, "root_1")["private"]
        assert session_log.log_delete_state(db, "root_1") == "unconfirmed"

        def unavailable(**kw):
            raise OSError("device key unavailable")

        with monkeypatch.context() as patch:
            patch.setattr(chat_cache, "device_id", unavailable)
            assert session_log.set_private(db, "root_1", True)["private"]
            assert waiting_deletes(db) == 0
            assert session_log.log_delete_state(db, "root_1") == "unconfirmed"
    assert session_log.set_private(db, "root_1", True)["delete_id"]
    deliver_as(server)
    assert session_log.log_delete_state(db, "root_1") == "waiting"
    chat_cache.forget_org(db, "org_1")
    chat_cache.save_bootstrap(db, "org_1", {"me": {"sub": "usr_b"}, "conversations": []})
    assert session_log.log_delete_state(db, "root_1") is None
    assert not session_log.set_private(db, "root_1", True)["delete_log"]
    assert waiting_deletes(db, "usr_b") == 0
    chat_cache.save_bootstrap(db, "org_1", {"me": {"sub": "usr_me"}, "conversations": []})
    server.up = True
    deliver_as(server)
    assert not server.events and session_log.log_delete_state(db, "root_1") is None
    assert not session_log.set_private(db, "root_1", True)["delete_log"]


def test_private_delete_delivery_is_not_sent_unless_the_live_account_is_the_queuing_one(monkeypatch):
    db = DB()
    uploaded(db)
    session_log.set_private(db, "root_1", True)
    server = Deleting()
    server.up = True
    # Who is signed in now (not the cache): another person, another organization, nobody.
    for live in (("org_1", "usr_other"), ("org_2", "usr_me"), None):
        sign_in(monkeypatch, live)
        deliver_as(server)
        assert server.deleted == [] and waiting_deletes(db) == 1
    sign_in(monkeypatch, ("org_1", "usr_me"))
    deliver_as(server)
    assert server.deleted == ["root_1"]


@pytest.mark.variant("Sign-out (forget_org) must not refuse the waiting delete, and another person's delete of the "
                     "same session must not be taken for it")
def test_private_delete_delivery_survives_sign_out_and_waits_for_the_next_sign_in(monkeypatch):
    db = DB()
    uploaded(db)
    session_log.set_private(db, "root_1", True)
    plan_outbox.queue_chat(db, "usr_me", session_log.doc("org_1", "root_1"),
                           ("later", "/status", {"tag": "index"}), kind="session")
    chat_cache.forget_org(db, "org_1")                  # signed out: the cache and the old rows go
    assert waiting_deletes(db, "usr_me") == 1           # the delete is the one thing still owed to the server
    assert not chat_cache.person(db, "org_1", "me")     # nothing in the cache says who owned it now

    uploaded(db, "usr_b")                               # a colleague signs in and shares the reopened session
    session_log.set_private(db, "root_1", True)
    assert waiting_deletes(db, "usr_b") == 1 and waiting_deletes(db, "usr_me") == 1
    server = Deleting()
    server.up = True
    sign_in(monkeypatch, ("org_1", "usr_b"))
    deliver_as(server, "usr_b")
    assert server.deleted == ["root_1"] and waiting_deletes(db, "usr_me") == 1     # B's own, not A's
    sign_in(monkeypatch, ("org_1", "usr_me"))
    deliver_as(server)                                  # A signs in again
    assert server.deleted == ["root_1", "root_1"] and waiting_deletes(db) == 0


@pytest.mark.variant("The same owner can repeat a refused deletion after sign-out removed the session organization")
def test_private_delete_signout_same_owner_returns_after_refusal_and_can_switch_again(monkeypatch):
    db = DB()
    uploaded(db)
    session_log.set_private(db, "root_1", True)         # offline: the delete waits
    chat_cache.forget_org(db, "org_1")                  # signed out: the session's row forgets its organization

    def signed_in_cache(sub: str) -> None:
        chat_cache.save_bootstrap(db, "org_1", {"me": {"sub": sub}, "conversations": []})

    signed_in_cache("usr_me")                           # the same person signs in again
    server = Deleting()
    server.refuse = True
    deliver_as(server)                                  # and the server refuses the delete
    assert waiting_deletes(db) == 0
    assert session_log.log_delete_state(db, "root_1") == "unconfirmed"     # still owed, not gone

    signed_in_cache("usr_b")                            # a colleague on this machine sees none of it
    assert session_log.log_delete_state(db, "root_1") is None
    assert session_log.set_private(db, "root_1", True)["delete_log"] is False and waiting_deletes(db) == 0

    signed_in_cache("usr_me")
    done = session_log.set_private(db, "root_1", True)  # switching again queues it once more, for its owner
    assert done["delete_log"] and done["delete_id"] and waiting_deletes(db, "usr_me") == 1
    assert session_log.log_delete_state(db, "root_1") == "waiting"
    server.refuse, server.up = False, True
    deliver_as(server)
    assert server.deleted == ["root_1"] and session_log.log_delete_state(db, "root_1") is None


@pytest.mark.parametrize("finished", [
    pytest.param(None, id="legacy", marks=pytest.mark.variant(
        "An uploaded session without a saved channel still owes deletion on the first private switch")),
    pytest.param(False, id="active", marks=pytest.mark.variant("A public PUT must keep a live offer open")),
    pytest.param(True, id="finished", marks=pytest.mark.variant("A closed offer still owes a log delete")),
])
def test_redundant_public_private_delete_delivery_through_the_switch_route_when_offline(monkeypatch, finished):
    from starlette.applications import Starlette
    from starlette.testclient import TestClient
    from test_chat_link import FakeApi
    from test_routes_chat import link_repo, signed_in

    from brindle.daemon.routes_chat import CHAT_ROUTES
    from brindle.pro import chat_link

    api = FakeApi(convs={CONV: []})
    server = Deleting()
    monkeypatch.setattr(api, "log_delete", server.log_delete, raising=False)
    signed_in(monkeypatch, api)
    db = DB()
    ws = Workspace("ws", "/tmp/x", "search", "main", "main", None, "/tmp/x", None, "", 0)
    db.add_workspace(ws)
    db.add_agent(Agent("root_1", ws.id, "supervisor", "claude", None, "interactive", "idle", "", None, 0))
    if finished is None:
        with db.tx() as c:
            session_log._save(c, "root_1", org=api.org, status_at=1)
    else:
        link_repo(db, monkeypatch, CONV)
        assert session_log.note_offered(db, "root_1", api.org, CONV)
        assert session_log.queue_status(db, "root_1", "start")
        if finished:
            assert session_log.queue_status(db, "root_1", "finish")
    client = TestClient(Starlette(routes=CHAT_ROUTES))

    def seen() -> dict:
        return client.get("/v1/chat/sessions/root_1").json()

    assert (seen()["private"], seen()["offered"], seen()["log_delete"]) == (False, finished is False, None)
    if finished is not None:
        public = client.put("/v1/chat/sessions/root_1/private", json={"private": False})
        assert public.status_code == 200, public.text
        assert public.json()["offered"] is not finished
    reply = client.put("/v1/chat/sessions/root_1/private", json={"private": True})
    assert reply.status_code == 503, reply.text
    assert session_log.row(db, "root_1")["private"] and waiting_deletes(db) == 1
    assert (seen()["private"], seen()["log_delete"]) == (True, "waiting")      # queued: it goes by itself
    server.up = True
    asyncio.run(chat_link.active().deliver_session("root_1"))     # the link's next pass, through the real outbox
    assert server.deleted == ["root_1"] and waiting_deletes(db) == 0
    assert seen()["log_delete"] is None
    deliver_as(server)  # A fresh link draining the same database must not send the confirmed delete again.
    assert server.deleted == ["root_1"]

    server.refuse = True                                          # the server refuses a second delete for good
    refused = client.put("/v1/chat/sessions/root_1/private", json={"private": True})
    assert refused.status_code == 502 and waiting_deletes(db) == 0
    assert (seen()["private"], seen()["log_delete"]) == (True, "unconfirmed")  # not known to be gone: repeatable
    server.refuse = False                                         # then the person switches again and it goes
    again = client.put("/v1/chat/sessions/root_1/private", json={"private": True})
    assert again.status_code == 200, again.text                  # the old refusal is not this request's answer
    assert server.deleted == ["root_1", "root_1"]
    assert seen()["log_delete"] is None


def test_a_delete_owed_to_an_account_this_machine_cannot_name_is_unconfirmed_not_clear():
    db = DB()
    with db.tx() as c:                      # uploaded for org_x, whose signed-in owner is not cached here
        session_log._save(c, "root_1", org="org_x", conv=CONV, status_at=1)
    session_log.set_private(db, "root_1", True)
    assert waiting_deletes(db) == 0                                     # none could be queued
    assert session_log.log_delete_state(db, "root_1") == "unconfirmed"
    # Another account's waiting delete for the same session confirms nothing for this one.
    plan_outbox.queue_chat(db, "usr_other", session_log.doc("org_x", "root_1"),
                           ("d1", session_log.LOG_DELETE, {}), kind="session")
    assert session_log.log_delete_state(db, "root_1") == "unconfirmed"


@pytest.mark.variant("A background delivery that ends in a refusal must tell the mounted control, once, not stay silent")
def test_the_app_is_told_when_the_delete_a_private_session_owes_changes_hands():
    db = DB()
    uploaded(db)
    session_log.set_private(db, "root_1", True)
    assert session_log.log_delete_state(db, "root_1") == "waiting"
    told = lambda: [(e["payload"]["what"], e["payload"]["session"]) for e in bus.tail(db, kinds=("chat.changed",))]  # noqa: E731
    assert told() == []
    server = Deleting()
    server.refuse = True                                    # a later pass: the server refuses it for good
    deliver_as(server)
    assert session_log.log_delete_state(db, "root_1") == "unconfirmed"
    assert told() == [("session", "root_1")]                # the mounted control reads it again
    deliver_as(server)                                      # nothing changed: nothing said
    assert told() == [("session", "root_1")]


def test_the_app_is_told_when_a_session_is_offered_again_with_the_same_tag(tmp_path, monkeypatch):
    db = _offered_session(tmp_path, monkeypatch)
    uploaded(db)
    session_log.set_tag(db, "root_1", "cache")
    session_log.set_private(db, "root_1", True)
    session_log.set_private(db, "root_1", False)            # back: not offered until the uploader's next check
    assert not session_log.offered(db, "root_1")
    monkeypatch.setattr(session_log, "_context", lambda *a: CONV)
    monkeypatch.setattr(session_log, "queue_status", lambda *a, **k: True)
    uploader = session_log.Uploader(lambda: db, live=lambda db: {}, holds=object())
    uploader._step(db, "org_1", "root_1", 0, {}, object())
    assert session_log.offered(db, "root_1") and session_log.row(db, "root_1")["tag"] == "cache"
    assert [(e["payload"]["what"], e["payload"]["session"]) for e in bus.tail(db, kinds=("chat.changed",))] == [("session", "root_1")]


def native_session(db: DB, tmp_path, monkeypatch, created_at: float = 0) -> Path:
    """A native root session in a repo linked to #search, with its transcript; the person is signed in."""
    chat_cache.save_bootstrap(db, "org_1", {"me": {"sub": "usr_me"}, "conversations": [
        {"conv": CONV, "type": "channel", "links": ["github.com/acme/search"]}]})
    ws = Workspace("ws", str(tmp_path), "search", "main", "main", None, str(tmp_path), None, "", 0)
    db.add_workspace(ws)
    transcript = tmp_path / "events.jsonl"
    db.add_agent(Agent("root_1", ws.id, "supervisor", "native", None, "interactive", "idle", "", None, created_at,
                       transcript_path=str(transcript)))
    monkeypatch.setattr(chat_cache, "repo_address", lambda repo_root: "github.com/acme/search")
    return transcript


@pytest.mark.parametrize("legacy", [
    pytest.param(None, id="current", marks=pytest.mark.variant(
        "A returning owner must resume the acknowledged head across intervening owners and devices")),
    pytest.param("registered", id="upgrade", marks=pytest.mark.variant(
        "Sign-out before the first post-upgrade append removes the only legacy counter")),
    pytest.param("unmarked", id="no-marker", marks=pytest.mark.variant(
        "A failed registration cache write leaves the install key as the only device identity at sign-out")),
])
def test_return_cursor_same_owner_reshares_after_signout(tmp_path, monkeypatch, legacy):
    from brindle.native.events import EventLog

    db = DB()
    log_file = EventLog(native_session(db, tmp_path, monkeypatch))
    server = Deleting()
    uploader = session_log.Uploader()

    def share(target, text, owner="usr_me"):
        chat_cache.save_bootstrap(db, "org_1", {"me": {"sub": owner}, "conversations": [
            {"conv": CONV, "type": "channel", "links": ["github.com/acme/search"]}]})
        session_log.set_private(db, "root_1", False, org="org_1")
        session_log.note_offered(db, "root_1", "org_1", CONV)
        assert session_log.queue_status(db, "root_1", "start")
        log_file.record("assistant", text=text)
        assert uploader.upload_log(db, "root_1") == 1
        deliver(db, target, owner)

    if legacy:
        session_log.note_offered(db, "root_1", "org_1", CONV)
        with db.tx() as c:
            session_log._save(c, "root_1", uploaded_seq=1, status_at=1)
        server.head = 1
        server.events.append({"text": "before"})
        if legacy == "registered":
            chat_cache.set_person(db, "org_1", "device_registered", f"usr_me:{server.device_id()}")
        else:
            device = chat_cache.device_id()
            monkeypatch.setattr(server, "device_id", lambda: device)
    else:
        share(server, "before")
    log_file.record("assistant", text="waiting")
    uploader.upload_log(db, "root_1")
    chat_cache.forget_org(db, "org_1")
    log_file.record("assistant", text="signed out")
    colleague = Server()
    share(colleague, "theirs", "usr_b")
    assert [e["text"] for e in colleague.events] == ["theirs"]
    chat_cache.forget_org(db, "org_1")
    other_device = Server()
    monkeypatch.setattr(other_device, "device_id", lambda: "e" * 32)
    share(other_device, "elsewhere")
    assert [e["text"] for e in other_device.events] == ["elsewhere"]
    chat_cache.forget_org(db, "org_1")
    share(server, "after")
    assert [e["text"] for e in server.events] == ["before", "after"]

    server.up = True
    session_log.set_private(db, "root_1", True)
    log_file.record("assistant", text="private")
    share(server, "reopened")
    assert [e["text"] for e in server.events] == ["reopened"]


def logged_texts(db: DB) -> list[str]:
    """The text of every transcript event queued for upload, in order."""
    out: list[str] = []
    for (payload,) in db.conn.execute("SELECT payload FROM plan_outbox WHERE kind='session' AND tail='/log' "
                                      "ORDER BY seq"):
        out += [e["text"] for e in json.loads(payload)["events"]]
    return out


@pytest.mark.parametrize("paused", [
    pytest.param(False, marks=pytest.mark.variant("A live uploader must replay a batch after its outbox write "
                                                  "rolls back")),
    pytest.param(True, marks=pytest.mark.variant("A finishing session's failed last batch keeps the offer open "
                                                 "until it is queued")),
])
def test_failed_persistence_replays_batch_on_next_tick(tmp_path, monkeypatch, paused):
    from brindle.native.events import EventLog

    db = DB()
    log_file = EventLog(native_session(db, tmp_path, monkeypatch))
    running = {"root_1": db.get_agent("root_1")}
    uploader = session_log.Uploader(lambda: db, live=lambda db: running, holds=object())
    uploader.org = "org_1"
    uploader.tick(1)                    # offered: the log is shared from here on
    log_file.record("assistant", text="saved")
    uploader.tick(1)
    saved = session_log.row(db, "root_1")["log_seq"]

    db.conn.execute("CREATE TEMP TRIGGER fail_log BEFORE INSERT ON plan_outbox WHEN NEW.tail='/log' "
                    "BEGIN SELECT RAISE(ABORT, 'outbox unavailable'); END")
    log_file.record("assistant", text="interrupted")
    if paused:
        running.clear()                 # paused before the failing tick: its finish must wait for the batch
    uploader.tick(2)
    assert logged_texts(db) == ["saved"]
    assert session_log.row(db, "root_1")["log_seq"] == saved
    assert session_log.offered(db, "root_1")

    log_file.record("assistant", text="later")      # paused: written after the end its finish captured
    db.conn.execute("DROP TRIGGER fail_log")
    uploader.tick(3)
    uploader.tick(4)
    assert logged_texts(db) == ["saved", "interrupted", *([] if paused else ["later"])]
    if paused:
        assert session_log.row(db, "root_1")["log_seq"] == saved + 1
        statuses = [json.loads(p) for (p,) in db.conn.execute(
            "SELECT payload FROM plan_outbox WHERE kind='session' AND tail='/status' ORDER BY seq")]
        last_log = db.conn.execute("SELECT MAX(seq) FROM plan_outbox WHERE tail='/log'").fetchone()[0]
        finish = db.conn.execute("SELECT seq FROM plan_outbox WHERE tail='/status' ORDER BY seq DESC LIMIT 1"
                                 ).fetchone()[0]
        assert [s["state"] for s in statuses].count("finished") == 1 and finish > last_log


@pytest.mark.parametrize("unlinked", [
    pytest.param(False, marks=pytest.mark.variant("A paused session's backlog over one batch is drained before "
                                                  "its finish")),
    pytest.param(True, marks=pytest.mark.variant("A session whose channel stopped linking it shares nothing more "
                                                 "at its finish")),
])
def test_final_batch_of_a_paused_native_session_is_uploaded_before_its_finish(tmp_path, monkeypatch, unlinked):
    from brindle.native.events import EventLog

    db = DB()
    log_file = EventLog(native_session(db, tmp_path, monkeypatch))
    running = {"root_1": db.get_agent("root_1")}
    uploader = session_log.Uploader(lambda: db, live=lambda db: running, holds=object())
    uploader.org = "org_1"
    uploader.tick(1)                    # offered: the log is shared from here on
    texts = [f"e{i}" for i in range(2 * session_log.LOG_BATCH + 1)]
    for text in texts:                  # written between ticks, the last one just before the pause
        log_file.record("assistant", text=text)
    if unlinked:
        _link(db, "org_1", None)        # the owner left the channel (or it unlinked the repository)
    running.clear()                     # paused (or done): no longer among the live sessions
    uploader.tick(2)

    rows = [(tail, json.loads(payload)) for tail, payload in db.conn.execute(
        "SELECT tail, payload FROM plan_outbox WHERE kind='session' AND tail IN ('/log','/status') ORDER BY seq")]
    assert logged_texts(db) == ([] if unlinked else texts)
    assert rows[-1][0] == "/status" and rows[-1][1]["state"] == "finished"      # the finish goes last


@pytest.mark.variant("A seq gap must not let a count-limited read take an event appended after the captured end")
def test_final_batch_stops_at_the_captured_end_across_a_seq_gap(tmp_path, monkeypatch):
    transcript = native_session(db := DB(), tmp_path, monkeypatch)

    def write(seq: int, text: str) -> None:
        with transcript.open("a") as f:
            f.write(json.dumps({"v": 1, "type": "assistant", "seq": seq, "ts": 0, "text": text}) + "\n")

    running = {"root_1": db.get_agent("root_1")}
    uploader = session_log.Uploader(lambda: db, live=lambda db: running, holds=object())
    uploader.org = "org_1"
    write(1, "before")
    uploader.tick(1)                    # offered at seq 1
    write(3, "last")                    # seq 2 was never written
    real_end = session_log._transcript_end

    def end_then_append(db, root_id):
        end = real_end(db, root_id)
        monkeypatch.setattr(session_log, "_transcript_end", real_end)
        write(4, "after the end")       # appended once the finish captured the end
        return end

    monkeypatch.setattr(session_log, "_transcript_end", end_then_append)
    running.clear()
    uploader.tick(2)
    assert logged_texts(db) == ["last"]
    assert session_log.row(db, "root_1")["log_seq"] == 3


@pytest.mark.parametrize("restart", [
    pytest.param(False, marks=pytest.mark.variant("The running uploader's cached follower must not read past privacy")),
    pytest.param(True, marks=pytest.mark.variant("A restart reads from the saved log_seq, not the cached follower")),
])
def test_private_boundary_transcript_written_while_private_is_never_uploaded(tmp_path, monkeypatch, restart):
    from brindle.native.events import EventLog

    db = DB()
    log_file = EventLog(native_session(db, tmp_path, monkeypatch))
    uploader = session_log.Uploader(lambda: db, live=lambda db: {}, holds=object())
    session_log.note_offered(db, "root_1", "org_1", CONV)
    log_file.record("assistant", text="before")
    assert uploader.upload_log(db, "root_1") == 1

    session_log.set_private(db, "root_1", True)
    log_file.record("assistant", text="secret one")
    assert uploader.upload_log(db, "root_1") == 0              # private: the tick uploads nothing
    log_file.record("assistant", text="secret two")
    session_log.set_private(db, "root_1", False)
    session_log.note_offered(db, "root_1", "org_1", CONV)
    log_file.record("assistant", text="after")
    if restart:
        uploader = session_log.Uploader(lambda: db, live=lambda db: {}, holds=object())
    uploader.upload_log(db, "root_1")
    assert logged_texts(db) == ["after"]       # going private dropped the waiting "before"; nothing from privacy


@pytest.mark.parametrize(("created_at", "offered"), [
    pytest.param(1, False, marks=pytest.mark.variant("A session older than Team chat stays private when only tagged")),
    pytest.param(200, True, marks=pytest.mark.variant("A session newer than Team chat is still offered once tagged")),
])
def test_private_boundary_a_tag_is_not_consent_to_share_an_older_session(tmp_path, monkeypatch, created_at, offered):
    db = DB()
    native_session(db, tmp_path, monkeypatch, created_at)
    session_log.set_tag(db, "root_1", "mine")                     # a tag-only row, before chat came on (or was
    chat_cache.set_person(db, "org_1", "on_since", 100)           # switched off and on again, later)
    assert (session_log._context(db, "org_1", "root_1", {}) == CONV) is offered
    if not offered:
        assert session_log._context(db, "org_1", "root_1", {}) is None
        changed = bus.tail(db, kinds=("chat.changed",))
        assert [(e["payload"]["what"], e["payload"]["session"]) for e in changed] == [("session", "root_1")]
    assert session_log.row(db, "root_1")["tag"] == "mine"
    session_log.set_private(db, "root_1", False, org="org_1")     # the person's own choice shares it
    assert session_log._context(db, "org_1", "root_1", {}) == CONV


@pytest.mark.variant("A reopen's consent made in one organization must not offer the session in another after "
                     "chat was switched off and on")
def test_private_boundary_consent_does_not_outlive_its_organization_or_activation(tmp_path, monkeypatch):
    db = DB()
    native_session(db, tmp_path, monkeypatch, created_at=1)
    chat_cache.set_person(db, "org_1", "on_since", 100)
    session_log.set_private(db, "root_1", True)
    session_log.set_private(db, "root_1", False, org="org_1")      # reopened while paused, never offered yet
    chat_cache.forget_org(db, "org_1")                             # chat switched off first
    chat_cache.save_bootstrap(db, "org_2", {"me": {"sub": "usr_me"}, "conversations": [
        {"conv": CONV, "type": "channel", "links": ["github.com/acme/search"]}]})
    chat_cache.set_person(db, "org_2", "on_since", 150)            # then on in another organization
    assert session_log._context(db, "org_2", "root_1", {}) is None
    assert session_log.row(db, "root_1")["private"]


def test_private_boundary_a_batch_read_before_privacy_is_not_saved_over_the_reopened_position(
        tmp_path, monkeypatch):
    from brindle.native import events as native_events
    from brindle.native.events import EventLog

    db = DB()
    log_file = EventLog(native_session(db, tmp_path, monkeypatch))
    uploader = session_log.Uploader(lambda: db, live=lambda db: {}, holds=object())
    session_log.note_offered(db, "root_1", "org_1", CONV)
    log_file.record("assistant", text="public")
    read = native_events.Follower.events

    def read_then_switch(self, limit=None):
        events = read(self, limit)
        monkeypatch.setattr(native_events.Follower, "events", read)     # only this one read is overtaken
        session_log.set_private(db, "root_1", True)
        log_file.record("assistant", text="secret")
        session_log.set_private(db, "root_1", False)
        session_log.note_offered(db, "root_1", "org_1", CONV)
        return events

    monkeypatch.setattr(native_events.Follower, "events", read_then_switch)
    assert uploader.upload_log(db, "root_1") == 0       # the stale batch is discarded
    log_file.record("assistant", text="after")
    uploader.upload_log(db, "root_1")
    assert logged_texts(db) == ["after"]


def test_private_boundary_an_unreadable_transcript_keeps_the_session_private(tmp_path, monkeypatch):
    from brindle.native.events import EventLog

    db = DB()
    transcript = native_session(db, tmp_path, monkeypatch)
    log_file = EventLog(transcript)
    uploader = session_log.Uploader(lambda: db, live=lambda db: {}, holds=object())
    session_log.note_offered(db, "root_1", "org_1", CONV)
    session_log.set_private(db, "root_1", True)
    log_file.record("assistant", text="secret")
    real_stat = Path.stat

    def stat(self, *args, **kwargs):
        if self == transcript:
            raise PermissionError("transient")
        return real_stat(self, *args, **kwargs)

    with monkeypatch.context() as m:
        m.setattr(Path, "stat", stat)
        with pytest.raises(OSError):
            session_log.set_private(db, "root_1", False)
    assert session_log.row(db, "root_1")["private"]
    session_log.set_private(db, "root_1", False)                    # access is back: the boundary is the end
    session_log.note_offered(db, "root_1", "org_1", CONV)
    log_file.record("assistant", text="after")
    uploader.upload_log(db, "root_1")
    assert logged_texts(db) == ["after"]


def _link(db: DB, org: str, conv: str | None) -> None:
    """The channels of ``org`` the person is in: ``conv`` links the session's repository, or none does."""
    chat_cache.save_bootstrap(db, org, {"me": {"sub": "usr_me"}, "conversations": [
        {"conv": conv, "type": "channel", "links": ["github.com/acme/search"]}] if conv else []})


@pytest.mark.parametrize("switch", [
    pytest.param("first", marks=pytest.mark.variant("A session linked late shares nothing from before its first offer")),
    pytest.param("reoffer", marks=pytest.mark.variant("Offered again after it stopped: nothing from the gap")),
    pytest.param("org", marks=pytest.mark.variant("Offered in another organization: nothing from before that offer")),
    pytest.param("channel", marks=pytest.mark.variant("Moved to another channel: a new start, nothing from before")),
])
def test_late_link_shares_only_what_is_written_after_each_new_offer(tmp_path, monkeypatch, switch):
    from brindle.native.events import EventLog

    db = DB()
    log_file = EventLog(native_session(db, tmp_path, monkeypatch))
    uploader = session_log.Uploader(lambda: db, live=lambda db: {"root_1": db.get_agent("root_1")}, holds=object())
    uploader.org = "org_1"
    shared: list[str] = []
    if switch == "first":
        _link(db, "org_1", None)                   # running before any channel links its repository
    else:
        uploader.tick(1)                           # offered in #search
        log_file.record("assistant", text="shared")
        uploader.tick(2)
        shared = ["shared"]
        if switch == "reoffer":
            _link(db, "org_1", None)               # the channel stops linking it: finished
            uploader.tick(3)
    log_file.record("assistant", text="unshared")
    if switch == "org":
        _link(db, "org_2", CONV)
        uploader.org = "org_2"
    elif switch == "channel":
        _link(db, "org_1", "d" * 32)
    else:
        uploader.tick(4)                           # still not offered
        _link(db, "org_1", CONV)
    uploader.tick(5)                               # offered: a new start
    log_file.record("assistant", text="after")
    uploader.tick(6)
    assert logged_texts(db) == shared + ["after"]


def _signed_in_again(db: DB, sub: str, on_since: float) -> None:
    """Chat goes off for org_1 and comes on again at ``on_since`` for ``sub``, with the same channel."""
    chat_cache.forget_org(db, "org_1")
    chat_cache.save_bootstrap(db, "org_1", {"me": {"sub": sub}, "conversations": [
        {"conv": CONV, "type": "channel", "links": ["github.com/acme/search"]}]})
    chat_cache.set_person(db, "org_1", "on_since", on_since)


@pytest.mark.parametrize(("during", "before", "sub", "since"), [
    pytest.param("_channel", 10, "usr_b", 20, marks=pytest.mark.variant(
        "A channel chosen for one owner must not offer the session for the next, in that pass or a later one")),
    pytest.param("_channel", 10, "usr_me", 100, marks=pytest.mark.variant(
        "The same owner's new activation makes the session older than chat: the old choice is no consent")),
    pytest.param("started_before_chat", 100, "usr_b", 20, marks=pytest.mark.variant(
        "One owner's activation must not mark the session private for the next owner")),
])
def test_private_boundary_stale_offer_chosen_before_a_sign_in_change_is_discarded(
        tmp_path, monkeypatch, during, before, sub, since):
    db = DB()
    native_session(db, tmp_path, monkeypatch, created_at=50)
    chat_cache.set_person(db, "org_1", "on_since", before)

    def uploader() -> session_log.Uploader:
        made = session_log.Uploader(lambda: db, live=lambda db: {"root_1": db.get_agent("root_1")}, holds=object())
        made.org = "org_1"
        return made

    choose = getattr(session_log, during)

    def choose_then_switch(*args):
        chosen = choose(*args)
        monkeypatch.setattr(session_log, during, choose)        # only this one choice is overtaken
        _signed_in_again(db, sub, since)
        return chosen

    monkeypatch.setattr(session_log, during, choose_then_switch)
    old = uploader()
    for now in (1, 2):              # the pass under way, then the old link's next one
        old.tick(now)
        assert not session_log.offered(db, "root_1")
    assert _waiting_status_events(db) == []
    uploader().tick(3)              # the new sign-in's own pass decides
    assert session_log.offered(db, "root_1") is (sub == "usr_b")


@pytest.mark.variant("A pass that found no channel for one owner must not finish the offer the next owner just got")
def test_late_link_stale_offer_check_leaves_the_next_owners_offer_open(tmp_path, monkeypatch):
    db = DB()
    native_session(db, tmp_path, monkeypatch)
    _link(db, "org_1", None)
    live = lambda db: {"root_1": db.get_agent("root_1")}  # noqa: E731
    old, new = (session_log.Uploader(lambda: db, live=live, holds=object()) for _ in range(2))
    old.org = new.org = "org_1"
    choose = session_log._channel

    def choose_then_switch(*args):
        chosen = choose(*args)
        monkeypatch.setattr(session_log, "_channel", choose)
        _signed_in_again(db, "usr_b", 0)
        new.tick(1)
        return chosen

    monkeypatch.setattr(session_log, "_channel", choose_then_switch)
    old.tick(1)
    assert session_log.offered(db, "root_1")
    assert _waiting_status_events(db) == ["start"]


@pytest.mark.parametrize("during", [
    pytest.param("note_offered", marks=pytest.mark.variant(
        "A choice refused as stale must not go on as if the offer were merely unchanged")),
    pytest.param("settle_permissions", marks=pytest.mark.variant(
        "The permission and log writes each check the account themselves, past the offer's own check")),
    pytest.param("drain_log", marks=pytest.mark.variant(
        "The last drain of a session one owner saw end must not read into the next owner's log")),
])
def test_private_boundary_stale_offer_pass_touches_nothing_of_the_next_owners_log(tmp_path, monkeypatch, during):
    """The next owner's session is offered, asks a permission and writes an event while the old owner's pass is
    under way: only the next owner's own pass settles or uploads any of it."""
    from types import SimpleNamespace

    from brindle.native.events import EventLog

    db = DB()
    log_file = EventLog(native_session(db, tmp_path, monkeypatch))
    running = {"root_1": db.get_agent("root_1")}

    def uploader(live, held) -> session_log.Uploader:
        holds = SimpleNamespace(held=lambda agent, request: held, outcome=lambda request: None)
        made = session_log.Uploader(lambda: db, live=live, holds=holds)
        made.org = "org_1"
        return made

    old = uploader(lambda db: running, None)
    new = uploader(lambda db: {"root_1": db.get_agent("root_1")}, "waiting")
    old.tick(1)                                     # offered for the old owner
    where = session_log.Uploader if during == "drain_log" else session_log
    real = getattr(where, during)

    def switch_then_run(*args, **kwargs):
        monkeypatch.setattr(where, during, real)
        _signed_in_again(db, "usr_b", 0)
        new.tick(2)
        session_log.publish_permission(db, "root_1", {"id": "req_1", "agent": "root_1"},
                                       session_log.permission_offer(db, "root_1"))
        log_file.record("assistant", text="after")
        return real(*args, **kwargs)

    def logged() -> list[str]:
        rows = db.conn.execute("SELECT payload FROM plan_outbox WHERE tail='/log' ORDER BY seq").fetchall()
        return [e.get("text") or e["kind"] for r in rows for e in json.loads(r[0])["events"]]

    monkeypatch.setattr(where, during, switch_then_run)
    if during == "drain_log":
        running.clear()
    old.tick(3)
    assert logged() == ["permission_request"]
    new.tick(4)
    assert logged() == ["permission_request", "after"]


@pytest.mark.parametrize(("moved", "finish_fails"), [
    pytest.param(False, "", marks=pytest.mark.variant("The first offer waits until its boundary can be read")),
    pytest.param(True, "", marks=pytest.mark.variant("A failed move must not leave the old channel's offer "
                                                     "standing")),
    pytest.param(True, "ABORT", marks=pytest.mark.variant("The old offer is closed even when its finish can't "
                                                          "be queued")),
    pytest.param(True, "ROLLBACK", marks=pytest.mark.variant("The old offer stays closed when the finish's "
                                                             "failure rolls back its whole transaction")),
])
def test_late_link_private_boundary_an_unreadable_transcript_at_a_new_offer_leaves_it_unoffered(
        tmp_path, monkeypatch, moved, finish_fails):
    from brindle.native.events import EventLog

    db = DB()
    transcript = native_session(db, tmp_path, monkeypatch)
    log_file = EventLog(transcript)
    uploader = session_log.Uploader(lambda: db, live=lambda db: {"root_1": db.get_agent("root_1")}, holds=object())
    uploader.org = "org_1"
    shared: list[str] = []
    if moved:
        uploader.tick(1)                            # offered in #search
        log_file.record("assistant", text="shared")
        uploader.tick(2)
        shared = ["shared"]
        # The repository is linked in another channel too, and #search is owed a read (a ``conv`` event): until
        # then its links are unknown, so the uploader moves the session. Nothing is lost, so the cache retires
        # nothing itself: the move is the uploader's.
        chat_cache.save_bootstrap(db, "org_1", {"me": {"sub": "usr_me"}, "conversations": [
            {"conv": c, "type": "channel", "links": ["github.com/acme/search"]} for c in (CONV, "d" * 32)]})
        chat_cache.apply_events(db, "org_1", CONV, [{"t": "conv", "seq": 1, "at": 1}])
    log_file.record("assistant", text="gap")
    real_stat = Path.stat

    def stat(self, *args, **kwargs):
        if self == transcript:
            raise PermissionError("transient")
        return real_stat(self, *args, **kwargs)

    if finish_fails:
        db.conn.execute("CREATE TEMP TRIGGER fail_status BEFORE INSERT ON plan_outbox WHEN NEW.tail='/status' "
                        f"BEGIN SELECT RAISE({finish_fails}, 'outbox unavailable'); END")
    with monkeypatch.context() as m:
        m.setattr(Path, "stat", stat)
        uploader.tick(3)
    if finish_fails:
        db.conn.execute("DROP TRIGGER fail_status")
    assert not session_log.offered(db, "root_1")    # its boundary can't be read: not offered, no start
    assert _waiting_status_events(db)[-1:] == (["finish"] if moved and not finish_fails else
                                               ["start"] if moved else [])
    if moved:
        # #search read again, still linked, before a tick could read the boundary.
        chat_cache.settle_reread(db, "org_1", CONV, chat_cache.CONV_REREAD, 1)
    uploader.tick(4)                                # readable again: offered from the end it has now
    log_file.record("assistant", text="after")
    uploader.tick(5)
    assert session_log.offered(db, "root_1")
    assert logged_texts(db) == shared + ["after"]


@pytest.mark.parametrize("loss", [
    pytest.param("uploader", marks=pytest.mark.variant("The uploader finds the new origin unlinked")),
    pytest.param("cache", marks=pytest.mark.variant("The channel disappears before the next upload")),
])
def test_origin_switch_finishes_only_the_status_the_channel_received(tmp_path, monkeypatch, loss):
    db = DB()
    native_session(db, tmp_path, monkeypatch)
    db.update_agent("root_1", task="ship search")
    uploader = session_log.Uploader(lambda: db, live=lambda db: {"root_1": db.get_agent("root_1")}, holds=object())
    uploader.org = "org_1"
    uploader.tick(1)
    server = Server()
    deliver(db, server)
    [(_, start)] = server.got
    monkeypatch.setattr(chat_cache, "repo_address", lambda repo_root: "github.com/acme/billing")
    db.update_agent("root_1", task="change billing")
    db.conn.execute("UPDATE workspaces SET branch='billing' WHERE id='ws'")
    if loss == "cache":
        chat_cache.forget_conv(db, "org_1", CONV)
    else:
        uploader.tick(2)
    deliver(db, server)
    [_, (_, finish)] = server.got
    assert finish["event"] == "finish"
    for field in ("repo", "branch", "goal", "tag", "conv"):
        assert finish[field] == start[field]


@pytest.mark.parametrize("loss", [
    pytest.param("removed", marks=pytest.mark.variant("Removed from the channel, then added back")),
    pytest.param("unlinked", marks=pytest.mark.variant("The channel's links drop the repository, then name it")),
    pytest.param("bootstrap", marks=pytest.mark.variant("A reconnect's bootstrap unlinks it, the next links it")),
    pytest.param("private", marks=pytest.mark.variant("Made private while retired: the uploaded log's delete is "
                                                      "still owed")),
])
def test_channel_gap_access_lost_and_restored_between_ticks_shares_nothing_from_the_gap(
        tmp_path, monkeypatch, loss):
    from brindle.native.events import EventLog

    db = DB()
    log_file = EventLog(native_session(db, tmp_path, monkeypatch))
    uploader = session_log.Uploader(lambda: db, live=lambda db: {"root_1": db.get_agent("root_1")}, holds=object())
    uploader.org = "org_1"
    uploader.tick(1)                                # offered in #search
    log_file.record("assistant", text="shared")
    uploader.tick(2)
    if loss in ("removed", "private"):
        chat_cache.forget_conv(db, "org_1", CONV)
    elif loss == "unlinked":
        chat_cache.keep_conv(db, "org_1", CONV, {"links": []})
    else:
        chat_cache.save_bootstrap(db, "org_1", {"me": {"sub": "usr_me"}, "conversations": [
            {"conv": CONV, "type": "channel", "links": []}]})
    ended = _waiting_status_events(db)
    if loss == "private":
        assert session_log.set_private(db, "root_1", True)["delete_log"]
        assert waiting_deletes(db) == 1
        session_log.set_private(db, "root_1", False)
    log_file.record("assistant", text="gap")
    if loss == "unlinked":
        chat_cache.keep_conv(db, "org_1", CONV, {"links": ["github.com/acme/search"]})
    else:
        _link(db, "org_1", CONV)                    # back before the uploader looked again
    assert not session_log.offered(db, "root_1")
    uploader.tick(3)                                # offered again: a new start from the end it has now
    log_file.record("assistant", text="after")
    uploader.tick(4)
    # Going private drops the batch still waiting; nothing written in the gap is shared either way.
    assert logged_texts(db) == (["after"] if loss == "private" else ["shared", "after"])
    assert ended == ["start", "finish"]             # the offer ended with the access, at once
    assert _waiting_status_events(db)[-1] == "start"


def test_channel_gap_access_lost_after_the_tick_chose_the_channel_is_not_recorded_over_the_gap(
        tmp_path, monkeypatch):
    from brindle.native.events import EventLog

    db = DB()
    log_file = EventLog(native_session(db, tmp_path, monkeypatch))
    uploader = session_log.Uploader(lambda: db, live=lambda db: {"root_1": db.get_agent("root_1")}, holds=object())
    uploader.org = "org_1"
    uploader.tick(1)                                # offered in #search
    log_file.record("assistant", text="shared")
    uploader.tick(2)
    context = session_log._context

    def chosen_then_removed(*args):
        conv = context(*args)
        monkeypatch.setattr(session_log, "_context", context)     # only this one choice is overtaken
        chat_cache.forget_conv(db, "org_1", CONV)                   # removed before the offer is recorded
        return conv

    monkeypatch.setattr(session_log, "_context", chosen_then_removed)
    uploader.tick(3)
    log_file.record("assistant", text="gap")
    _link(db, "org_1", CONV)                        # back before the uploader looked again
    uploader.tick(4)                                # a new start from the end it has now
    log_file.record("assistant", text="after")
    uploader.tick(5)
    assert logged_texts(db) == ["shared", "after"]


def test_s2_a_remote_message_reaches_a_cli_lead_through_wake_frame():
    db = DB()
    framed = wake.frame(db, "Is the index rebuilt?", "remote:person:jon", "n0nce")
    first = framed.split("\n", 1)[0]
    assert "jon (remote" in first                       # named as a remote teammate, by its recorded sender
    assert "agent" not in first                         # never as one of this session's agents


def test_deleted_mention_is_not_delivered_from_deferred_events(tmp_path, monkeypatch):
    db = _offered_session(tmp_path, monkeypatch)
    me = {"kind": "person", "sub": "usr_me", "session": "root_1"}
    jon = {"kind": "person", "sub": "usr_jon", "handle": "jon"}
    events = [{"t": "message", "seq": seq, "id": f"{CONV}:{seq}", "by": jon,
               "mentions": [me], "text": f"Original {seq}"} for seq in range(1, 5)]
    chat_cache.apply_events(db, "org_1", CONV, events, head=4)
    # The cache advances while the mail worker still holds the original events.
    chat_cache.apply_events(db, "org_1", CONV, [
        {"t": "delete", "seq": 5, "target": 1},
        {"t": "edit", "seq": 6, "target": 2},
    ], head=6)
    chat_cache.replace_message(db, "org_1", CONV, {**events[2], "mentions": [], "edited_at": 7})
    chat_cache.replace_message(db, "org_1", CONV, {**events[3], "text": "Updated", "edited_at": 8})

    missing = {**events[0], "seq": 7, "id": f"{CONV}:7"}
    assert session_log.deliver_mail(db, "org_1", CONV, events, "usr_me", live=lambda: False) == 0
    session_log.deliver_mail(db, "org_1", CONV, [missing, *events], "usr_me")
    bodies = [r[0] for r in db.conn.execute("SELECT body FROM inbox WHERE agent_id='root_1'")]
    assert len(bodies) == 1 and "Updated" in bodies[0], bodies


@pytest.mark.parametrize("change", [
    pytest.param("delete", marks=pytest.mark.variant("Deletion during delivery must suppress the second copy")),
    pytest.param("edit", marks=pytest.mark.variant("A reread must resume delivery without repeating the first copy")),
])
def test_thread_mention_rechecks_second_recipient(tmp_path, monkeypatch, change):
    from brindle import gates

    db = _offered_session(tmp_path, monkeypatch)
    db.add_agent(Agent("root_2", "ws", "supervisor", "claude", None, "interactive", "idle", "", None, 0))
    assert session_log.note_offered(db, "root_2", "org_1", CONV)
    jon = {"kind": "person", "sub": "usr_jon", "handle": "jon"}
    pointer = {"t": "thread", "seq": 2, "root": 1, "thread_seq": 1, "by": jon}
    chat_cache.apply_events(db, "org_1", CONV, [
        {"t": "message", "seq": 1, "by": jon, "text": "Patch"}, pointer], head=2)
    mentions = [{"sub": "usr_me", "session": root} for root in ("root_1", "root_2")]
    chat_cache.apply_thread(db, "org_1", CONV, 1, {"replies": [
        {"seq": 1, "root": 1, "id": "reply", "by": jon, "mentions": mentions, "text": "Review this"}]})
    tell = gates.tell_remote

    def deliver_then_change(db, root_id, text, **kwargs):
        result = tell(db, root_id, text, **kwargs)
        if root_id == "root_1":
            if change == "delete":
                chat_cache.apply_delete(db, "org_1", CONV, 1, thread=1)
            else:
                chat_cache.apply_events(db, "org_1", CONV, [{"t": "edit", "seq": 3, "root": 1, "target": 1}], head=3)
        return result

    monkeypatch.setattr(gates, "tell_remote", deliver_then_change)
    session_log.deliver_mail(db, "org_1", CONV, [pointer], "usr_me")
    assert [r[0] for r in db.conn.execute("SELECT agent_id FROM inbox")] == ["root_1"]
    if change == "edit":
        chat_cache.apply_thread(db, "org_1", CONV, 1, {"replies": [
            {"seq": 1, "root": 1, "id": "reply", "by": jon, "mentions": mentions, "text": "Edited", "edited_at": 4}]})
        chat_cache.settle_reread(db, "org_1", CONV, 1, 1)
        for _ in range(2):
            owed = chat_cache.owed_mail(db, "org_1", CONV)
            session_log.deliver_mail(db, "org_1", CONV, owed, "usr_me", owed=True)
        rows = db.conn.execute("SELECT agent_id, body FROM inbox ORDER BY id").fetchall()
        assert [r[0] for r in rows] == ["root_1", "root_2"]
        assert "Edited" in rows[1][1]


def _join_mail() -> None:
    for running in [t for t in threading.enumerate() if t.name == "brindle-chat-mail"]:
        running.join()


@pytest.mark.parametrize("edited", [
    pytest.param(False, marks=pytest.mark.variant("A restart can lose a top-level mention even when threads recover")),
    pytest.param(True, marks=pytest.mark.variant("Recovery can settle a mention before its edit is reread")),
])
def test_top_level_recovery_after_page_commit_delivers_once(tmp_path, monkeypatch, edited):
    from test_chat_link import FakeApi, FakeTransport

    from brindle.pro.chat_link import ChatLink

    db = _offered_session(tmp_path, monkeypatch)
    event = {"t": "message", "seq": 1, "id": "m1", "by": {"sub": "usr_jon", "handle": "jon"},
             "mentions": [{"sub": "usr_me", "session": "root_1"}], "text": "Review this"}
    # The daemon stopped after advancing the cursor, before starting the mail worker.
    log = [event]
    if edited:
        log.append({"t": "edit", "seq": 2, "target": 1})
    chat_cache.apply_events(db, "org_1", CONV, log, head=len(log))
    api = FakeApi(org="org_1", convs={CONV: log})
    link = ChatLink(api, FakeTransport())
    link.me = {"sub": "usr_me"}
    link.members.add(CONV)
    expected = event["text"]
    if edited:
        link._mail_owed(db, CONV)
        _join_mail()
        assert not db.conn.execute("SELECT 1 FROM inbox").fetchone()
        expected = "Revised request"
        api.current[CONV, 1] = {**event, "text": expected, "edited_at": 3}
        assert asyncio.run(link.reread(CONV, 1))
        _join_mail()
        assert chat_cache.owed_state(db, "org_1", CONV, 1) == (True, {"root_1"})
    for _ in range(2):
        link._mail_owed(db, CONV)
        _join_mail()
    bodies = [r[0] for r in db.conn.execute("SELECT body FROM inbox WHERE agent_id='root_1'")]
    assert len(bodies) == 1 and expected in bodies[0]
    if edited:
        assert event["text"] not in bodies[0]


@pytest.mark.parametrize("failure", [
    "thread",
    pytest.param("discarded", marks=pytest.mark.variant("a read that ends normally without caching the reply")),
    pytest.param("recorded", marks=pytest.mark.variant("the second session's copy was queued, its record failed")),
])
def test_mention_recovery_a_failed_thread_fill_is_delivered_once_after_reconnect(tmp_path, monkeypatch, failure):
    # The channel cursor passes a reply's pointer before its thread is read: a read that fails then, or a
    # page the link discards as it stops, or a failure as the second session's copy is recorded, must leave
    # the mention owed, delivered by the next connection, to each session once, and by no later one.
    from test_chat_link import FakeApi, FakeConnection, FakeTransport

    from brindle.pro.chat_link import ChatError, ChatLink

    db = _offered_session(tmp_path, monkeypatch)
    db.add_agent(Agent("root_2", db.get_agent("root_1").workspace_id, "supervisor", "claude", None, "interactive",
                       "idle", "", None, 0))
    assert session_log.note_offered(db, "root_2", "org_1", CONV)
    mentions = [{"kind": "person", "sub": "usr_me", "session": root} for root in ("root_1", "root_2")]
    jon = {"kind": "person", "sub": "usr_jon", "handle": "jon"}
    # root_1 asked the root question: the reply that mentions it is its answer, given as the reply itself.
    log = [{"t": "message", "seq": 1, "id": "m1", "at": 1, "by": mentions[0], "kind": "question", "text": "Patch?"},
           {"t": "thread", "seq": 2, "at": 2, "by": jon, "root": 1, "thread_seq": 1}]
    reply = {"seq": 1, "root": 1, "id": "r1", "at": 2, "by": jon, "mentions": mentions, "text": "Review this"}
    record = chat_cache.owed_delivered
    refused = ["root_2"] if failure == "recorded" else []

    def record_unless_refused(db, org, conv, seq, root_id, **kwargs):
        if root_id in refused:
            refused.remove(root_id)
            raise sqlite3.OperationalError("database is locked")
        return record(db, org, conv, seq, root_id, **kwargs)

    monkeypatch.setattr(chat_cache, "owed_delivered", record_unless_refused)

    class Api(FakeApi):
        down = failure in ("thread", "discarded")

        def bootstrap(self) -> dict:
            boot = super().bootstrap()
            for row in boot["conversations"]:
                row["links"] = ["github.com/acme/search"]
            return boot

        def thread(self, conv: str, root: int, after: int = 0, limit: int = 50) -> dict:
            if self.down and failure == "thread":
                raise ChatError(503, "unavailable")
            if self.down:
                link._stopping = True       # the link stops while the page is read: it keeps nothing of it
            return {"replies": [reply] if after < 1 else [], "more": False}

    api = Api(org="org_1", convs={CONV: log})
    link = ChatLink(api, FakeTransport(FakeConnection([]), FakeConnection([])))
    link.me = {"sub": "usr_me"}
    link.members.add(CONV)
    link._apply(db, CONV, link._epoch_of(CONV), {"events": log, "head": 2})
    _join_mail()
    assert chat_cache.conv_row(db, "org_1", CONV)["have"] == 2
    assert db.conn.execute("SELECT COUNT(*) FROM inbox WHERE agent_id='root_2'").fetchone()[0] == 0

    api.down, link._stopping = False, False
    for _ in range(2):
        asyncio.run(link.resume())
        _join_mail()
    mail = db.conn.execute("SELECT agent_id, body FROM inbox ORDER BY agent_id").fetchall()
    assert [row["agent_id"] for row in mail] == ["root_1", "root_2"]
    assert all("Review this" in row["body"] for row in mail)


@pytest.mark.variant("A pointer hides a direct mention in an unrelated thread or one that also answers the session")
def test_s2_reply_mention_reaches_session_once_with_or_without_a_question(tmp_path, monkeypatch):
    from test_chat_link import FakeApi, FakeTransport

    from brindle.pro.chat_link import ChatLink

    db = _offered_session(tmp_path, monkeypatch)
    me = {"kind": "person", "sub": "usr_me", "session": "root_1"}
    jon = {"kind": "person", "sub": "usr_jon", "handle": "jon"}

    # The first mention is beyond the ordinary ten-page read budget in a cold thread.
    targets = {1: 1001, 3: 1}

    class Api(FakeApi):
        def thread(self, conv: str, root: int, after: int = 0, limit: int = 50) -> dict:
            target = targets[root]
            end = min(after + limit, target)
            replies = [{"seq": seq, "root": root, "id": f"r{root}:{seq}", "at": root + seq, "by": jon,
                        "text": f"Review patch {root}" if seq == target else "Earlier reply",
                        "mentions": [me] if seq == target else []} for seq in range(after + 1, end + 1)]
            return {"replies": replies, "more": end < target}

    link = ChatLink(Api(org="org_1"), FakeTransport())
    link.me = {"sub": "usr_me"}
    link.members.add(CONV)
    for root, author, kind in [(1, jon, "update"), (3, me, "question")]:
        events = [{"t": "message", "seq": root, "id": f"m{root}", "at": root, "by": author,
                   "kind": kind, "text": "Ready?"},
                  {"t": "thread", "seq": root + 1, "at": root + targets[root], "by": jon, "root": root,
                   "thread_seq": targets[root]}]
        link._apply(db, CONV, link._epoch_of(CONV), {"events": events, "head": root + 1})
        for running in [t for t in threading.enumerate() if t.name == "brindle-chat-mail"]:
            running.join()

    mail = db.conn.execute("SELECT sender_id, body FROM inbox WHERE agent_id='root_1' ORDER BY rowid").fetchall()
    assert [row["sender_id"] for row in mail] == ["remote:person:jon"] * 2
    assert "Review patch 1" in mail[0]["body"] and "Review patch 3" in mail[1]["body"]


@pytest.mark.variant("An untagged answer belongs to the session that asked inside the thread")
def test_s2_an_answer_to_a_question_asked_as_a_reply_reaches_the_session_that_asked(tmp_path, monkeypatch):
    # F-inbox-supervisors-9 (spec.md UC-40; mock.html's "Generation numbers" thread): the session's question
    # is a reply in the thread of its own update, and the member's answer in that thread is passed to it.
    from test_chat_link import FakeApi, FakeTransport

    from brindle.pro.chat_link import ChatLink

    me = {"kind": "person", "sub": "usr_me", "session": "root_1", "tag": "index"}
    jon = {"kind": "person", "sub": "usr_jon", "handle": "jon"}
    log = [{"t": "message", "id": "m1", "seq": 1, "root": None, "at": 1, "by": me, "kind": "update",
            "text": "Update: every segment swap now publishes a generation number."},
           {"t": "thread", "seq": 2, "at": 2, "by": me, "root": 1, "thread_seq": 1},
           {"t": "thread", "seq": 3, "at": 3, "by": jon, "root": 1, "thread_seq": 2}]
    replies = [{"seq": 1, "root": 1, "id": "r1", "at": 2, "by": me, "kind": "question", "expects_answer": True,
                "text": "@jon does the billing export read segment files directly?"},
               {"seq": 2, "root": 1, "id": "r2", "at": 3, "by": jon, "text": "Only through the reader."}]

    class Api(FakeApi):
        def thread(self, conv: str, root: int, after: int = 0, limit: int = 50) -> dict:
            self.calls.append(("thread", conv, root, after))
            return {"replies": [r for r in replies if r["seq"] > after], "more": False}

    db = _offered_session(tmp_path, monkeypatch)
    chat_cache.apply_events(db, "org_1", CONV, log, head=3)

    link = ChatLink(Api(org="org_1"), FakeTransport())
    link.me = {"sub": "usr_me"}
    link.members.add(CONV)          # as when the link applied these events
    link._mail(db, CONV, log[2:])
    for running in [t for t in threading.enumerate() if t.name == "brindle-chat-mail"]:
        running.join()

    mail = db.conn.execute("SELECT sender_id, body FROM inbox WHERE agent_id='root_1'").fetchall()
    assert [row["sender_id"] for row in mail] == ["remote:person:jon"]
    assert "answered your question" in mail[0]["body"]


@pytest.mark.variant("a thread longer than one server page: the answer went to an earlier question's session")
def test_s2_an_answer_deep_in_a_long_thread_reaches_the_session_whose_question_precedes_it(tmp_path, monkeypatch):
    # A reply past the server's first page of 100 answers the newest question before it (120, root_1's),
    # not the newest one that page happens to hold (10, root_2's).
    from test_chat_link import FakeApi, FakeTransport

    from brindle.pro.chat_link import ChatLink

    db = _offered_session(tmp_path, monkeypatch)
    ws = db.get_agent("root_1").workspace_id
    db.add_agent(Agent("root_2", ws, "supervisor", "claude", None, "interactive", "idle", "", None, 0))
    session_log.note_offered(db, "root_2", "org_1", CONV)
    one = {"kind": "person", "sub": "usr_me", "session": "root_1", "tag": "index"}
    two = {"kind": "person", "sub": "usr_me", "session": "root_2", "tag": "cache"}
    jon = {"kind": "person", "sub": "usr_jon", "handle": "jon"}
    asked = {10: two, 120: one}
    replies = [{"seq": s, "root": 1, "id": f"r{s}", "at": s, "by": asked.get(s, jon), "text": f"reply {s}",
                **({"kind": "question"} if s in asked else {})} for s in range(1, 151)]
    log = [{"t": "message", "id": "m1", "seq": 1, "at": 1, "by": jon, "kind": "update", "text": "Swapped."},
           {"t": "thread", "seq": 2, "at": 10, "by": two, "root": 1, "thread_seq": 10},
           {"t": "thread", "seq": 3, "at": 120, "by": one, "root": 1, "thread_seq": 120},
           {"t": "thread", "seq": 4, "at": 150, "by": jon, "root": 1, "thread_seq": 150}]

    class Api(FakeApi):
        def thread(self, conv: str, root: int, after: int = 0, limit: int = 50) -> dict:
            later = [r for r in replies if r["seq"] > after]
            return {"replies": later[:min(limit, 100)], "more": len(later) > min(limit, 100)}

    chat_cache.apply_events(db, "org_1", CONV, log, head=4)
    link = ChatLink(Api(org="org_1"), FakeTransport())
    link.me = {"sub": "usr_me"}
    link.members.add(CONV)          # as when the link applied these events
    link._mail(db, CONV, log[3:])
    for running in [t for t in threading.enumerate() if t.name == "brindle-chat-mail"]:
        running.join()

    mail = db.conn.execute("SELECT agent_id, sender_id FROM inbox WHERE agent_id IN ('root_1', 'root_2')").fetchall()
    assert [(row["agent_id"], row["sender_id"]) for row in mail] == [("root_1", "remote:person:jon")]


@pytest.mark.variant("Leaving during page two must suppress the answer even while page one still names the session")
def test_s2_no_answer_in_a_long_thread_is_delivered_once_the_person_left_while_it_was_read(tmp_path, monkeypatch):
    # Reply 101 answers root_1's question at 100, which the first page caches. drop() moves the epoch while
    # page two is read and deletes the row only after unsubscribing: the cache still names the channel.
    from test_chat_link import FakeApi, FakeTransport

    from brindle.pro.chat_link import ChatLink

    db = _offered_session(tmp_path, monkeypatch)
    one = {"kind": "person", "sub": "usr_me", "session": "root_1", "tag": "index"}
    jon = {"kind": "person", "sub": "usr_jon", "handle": "jon"}
    replies = [{"seq": s, "root": 1, "id": f"r{s}", "at": s, "by": one if s == 100 else jon, "text": f"reply {s}",
                **({"kind": "question"} if s == 100 else {})} for s in range(1, 102)]
    log = [{"t": "message", "id": "m1", "seq": 1, "at": 1, "by": jon, "kind": "update", "text": "Swapped."},
           {"t": "thread", "seq": 2, "at": 100, "by": one, "root": 1, "thread_seq": 100},
           {"t": "thread", "seq": 3, "at": 101, "by": jon, "root": 1, "thread_seq": 101}]
    link = ChatLink(FakeApi(org="org_1"), FakeTransport())

    class Api(FakeApi):
        def thread(self, conv: str, root: int, after: int = 0, limit: int = 50) -> dict:
            if after:
                link._moved_on(conv)
            later = [r for r in replies if r["seq"] > after]
            return {"replies": later[:min(limit, 100)], "more": len(later) > min(limit, 100)}

    chat_cache.apply_events(db, "org_1", CONV, log, head=3)
    link.api = Api(org="org_1")
    link.me = {"sub": "usr_me"}
    link.members.add(CONV)          # as when the link applied these events
    link._mail(db, CONV, log[2:])
    for running in [t for t in threading.enumerate() if t.name == "brindle-chat-mail"]:
        running.join()

    assert chat_cache.thread_head(db, "org_1", CONV, 1) == 100 and session_log.offered_channel(db, "root_1")
    assert db.conn.execute("SELECT COUNT(*) FROM inbox WHERE agent_id='root_1'").fetchone()[0] == 0
