"""Supervisor sessions in Team chat: their status, and the delete of a log an earlier version uploaded
(docs/design/team-chat/spec.md, sections 5.11 and 5.13)."""

from __future__ import annotations

import asyncio
import json

import pytest

from brindle import bus, chat_cache, plan_outbox, wake
from brindle.db import DB, Agent, Workspace
from brindle.pro import session_log


CONV = "c" * 32


# The fields the server's status route takes; it refuses any other (StatusIn, extra="forbid").
STATUS_FIELDS = {"repo", "branch", "tag", "goal", "state", "milestone", "blocked_on", "plan", "conv", "request",
                 "preset", "event"}


class Server:
    """The session status route as the server takes it: each body recorded as it arrives."""

    def __init__(self) -> None:
        self.got: list[tuple[str, dict]] = []

    def device_id(self) -> str:
        return "d" * 32

    def session_status(self, session: str, body: dict) -> dict:
        self.got.append(("status", body))
        return {"tag": body["tag"], "session_conv": "e" * 32}


def deliver(db: DB, server: Server, owner: str = "usr_me") -> None:
    """What the chat link does with the session's waiting rows (ChatLink.deliver_session)."""
    plan_outbox.deliver_chat(db, owner, session_log.doc("org_1", "root_1"),
                             lambda tail, body: session_log.send_row(db, server, "root_1", tail, body), kind="session")


def test_s2_a_status_stays_within_the_servers_bounds_and_the_app_is_told(tmp_path, monkeypatch):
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

    server = Server()
    deliver(db, server)
    # The server's tag is now held, so the app is told to read the session again (F-settings-off-10).
    changed = bus.tail(db, kinds=("chat.changed",))
    assert [(e["payload"]["what"], e["payload"]["session"]) for e in changed] == [("session", "root_1")]
    [(_, body)] = server.got
    assert set(body) <= STATUS_FIELDS                       # the outbox's key stays off the status
    assert body["branch"] == branch[:255]
    assert body["milestone"] == milestone[:200]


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
    # A log batch an earlier version queued.
    plan_outbox.queue_chat(db, "usr_me", where, ("batch", "/log", {"events": [{"text": "draft"}]}), kind="session")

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
    assert session_log.note_offered(db, "root_1", "org_1", other)
    assert chat_verbs._linked(db, "org_1", "root_1") == other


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
    assert session_log.queue_status(db, "root_1", "renew")      # built before the server answered the start
    held: list[bool] = []

    class TagTaken(Server):
        def session_status(self, session, body):
            held.append(session_log._lock(session).locked())    # the switch cannot land inside a dispatch
            if len(held) == 1:
                raise ChatError(409, "tag_taken", "", {"suggest": "search-2"})
            return super().session_status(session, body)

    server = TagTaken()
    deliver(db, server)
    assert held == [True, True, True]
    assert [b["tag"] for _, b in server.got] == ["search-2", "search-2"]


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
        self.got.append(("delete", {}))
        return {"deleted": True}


def uploaded(db: DB, sub: str = "usr_me") -> None:
    """A session of the person ``sub`` that sent its status to #search and, with an earlier version, its log."""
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
    db.add_autopilot("root_1")
    db.update_autopilot("root_1", goal="ship the search index")
    assert session_log.queue_status(db, "root_1", "start")
    server = Deleting()
    server.up = True
    deliver(db, server)
    db.update_autopilot("root_1", goal="rename the billing tables")     # never reaches the server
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


@pytest.mark.variant("A reopened session's rows stay behind the delete its owner is still owed")
def test_private_delete_delivery_goes_before_the_reopened_sessions_next_status():
    db = DB()
    uploaded(db)
    session_log.set_private(db, "root_1", True)
    session_log.set_private(db, "root_1", False)
    session_log.note_offered(db, "root_1", "org_1", CONV)
    plan_outbox.queue_chat(db, "usr_me", session_log.doc("org_1", "root_1"),
                           ("again", "/status", {"tag": "index"}), kind="session")
    server = Deleting()
    deliver_as(server)
    assert server.got == []                     # the new start waits behind the delete that is still cut off
    server.up = True
    deliver_as(server)
    assert [kind for kind, _ in server.got] == ["delete", "status"]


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
    if offline:
        assert session_log.log_delete_state(db, "root_1") == "waiting"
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


def test_a_direct_log_delete_also_settles_a_refused_private_switch(tmp_path, monkeypatch):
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
    with pytest.raises(ServiceError) as error:
        chat_session_log_delete(db, {"root": "root_1"}, {})
    assert error.value.http_status == 503
    assert session_log.row(db, "root_1")["uploaded_seq"] == 3
    server.up = True
    chat_session_log_delete(db, {"root": "root_1"}, {})
    assert session_log.row(db, "root_1")["uploaded_seq"] == 0

    uploaded(db)
    session_log.set_private(db, "root_1", True)
    server.refuse = True
    deliver_as(server)
    session_log.set_private(db, "root_1", False)
    assert session_log.log_delete_state(db, "root_1") == "unconfirmed"
    server.refuse = False
    chat_session_log_delete(db, {"root": "root_1"}, {})
    assert session_log.log_delete_state(db, "root_1") is None
    assert session_log.note_offered(db, "root_1", api.org, CONV)


def root_session(db: DB, tmp_path, monkeypatch, created_at: float = 0) -> None:
    """A root session in a repo linked to #search; the person is signed in."""
    chat_cache.save_bootstrap(db, "org_1", {"me": {"sub": "usr_me"}, "conversations": [
        {"conv": CONV, "type": "channel", "links": ["github.com/acme/search"]}]})
    ws = Workspace("ws", str(tmp_path), "search", "main", "main", None, str(tmp_path), None, "", 0)
    db.add_workspace(ws)
    db.add_agent(Agent("root_1", ws.id, "supervisor", "native", None, "interactive", "idle", "", None, created_at))
    monkeypatch.setattr(chat_cache, "repo_address", lambda repo_root: "github.com/acme/search")


@pytest.mark.parametrize("paused,lost", [
    pytest.param(True, False, marks=pytest.mark.variant("A paused session has no offer row after sign-out")),
    pytest.param(False, False, marks=pytest.mark.variant("A live session can already be private on the next tick")),
    pytest.param(False, True, id="first_append", marks=pytest.mark.variant(
        "An earlier version sent its first batch but sign-out preceded any acknowledgement")),
])
def test_private_signin_deletes_returning_owners_public_log(tmp_path, monkeypatch, paused, lost):
    db = DB()
    root_session(db, tmp_path, monkeypatch)
    server = Deleting()
    monkeypatch.setattr(chat_cache, "device_id", lambda **kw: server.device_id())
    running = {"root_1": db.get_agent("root_1")}
    uploader = session_log.Uploader(lambda: db, live=lambda db: running)
    uploader.org = "org_1"
    uploader.tick(1)
    if paused:
        running.clear()
    uploader.tick(2)
    deliver(db, server)
    # What an earlier version recorded of its upload: the server's acknowledged head, or only the attempt.
    with db.tx() as c:
        if lost:
            c.execute("INSERT INTO chat_log_attempts (root_id, org, owner, device) VALUES (?,?,?,?)",
                      ("root_1", "org_1", "usr_me", server.device_id()))
        else:
            c.execute("INSERT INTO chat_log_heads (root_id, org, owner, device, head) VALUES (?,?,?,?,1)",
                      ("root_1", "org_1", "usr_me", server.device_id()))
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
    assert server.deleted == ["root_1"] and session_log.log_delete_state(db, "root_1") is None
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
    with db.tx() as c:
        session_log._save(c, "root_1", tag="cache")
    session_log.set_private(db, "root_1", True)
    session_log.set_private(db, "root_1", False)            # back: not offered until the uploader's next check
    assert not session_log.offered(db, "root_1")
    monkeypatch.setattr(session_log, "_context", lambda *a: CONV)
    monkeypatch.setattr(session_log, "queue_status", lambda *a, **k: True)
    uploader = session_log.Uploader(lambda: db, live=lambda db: {})
    uploader._step(db, "org_1", "root_1", 0, {})
    assert session_log.offered(db, "root_1") and session_log.row(db, "root_1")["tag"] == "cache"
    assert [(e["payload"]["what"], e["payload"]["session"]) for e in bus.tail(db, kinds=("chat.changed",))] == [("session", "root_1")]


@pytest.mark.parametrize(("created_at", "offered"), [
    pytest.param(1, False, marks=pytest.mark.variant("A session older than Team chat stays private with only a row")),
    pytest.param(200, True, marks=pytest.mark.variant("A session newer than Team chat is offered whatever its row")),
])
def test_private_boundary_a_row_alone_is_not_consent_to_share_an_older_session(tmp_path, monkeypatch, created_at,
                                                                               offered):
    db = DB()
    root_session(db, tmp_path, monkeypatch, created_at)
    with db.tx() as c:                      # a row never offered: from before chat came on (or off and on again)
        session_log._save(c, "root_1", tag="mine")
    chat_cache.set_person(db, "org_1", "on_since", 100)
    assert (session_log._context(db, "org_1", "root_1", {}) == CONV) is offered
    if not offered:
        assert session_log._context(db, "org_1", "root_1", {}) is None
        changed = bus.tail(db, kinds=("chat.changed",))
        assert [(e["payload"]["what"], e["payload"]["session"]) for e in changed] == [("session", "root_1")]
    session_log.set_private(db, "root_1", False, org="org_1")     # the person's own choice shares it
    assert session_log._context(db, "org_1", "root_1", {}) == CONV


@pytest.mark.variant("A reopen's consent made in one organization must not offer the session in another after "
                     "chat was switched off and on")
def test_private_boundary_consent_does_not_outlive_its_organization_or_activation(tmp_path, monkeypatch):
    db = DB()
    root_session(db, tmp_path, monkeypatch, created_at=1)
    chat_cache.set_person(db, "org_1", "on_since", 100)
    session_log.set_private(db, "root_1", True)
    session_log.set_private(db, "root_1", False, org="org_1")      # reopened while paused, never offered yet
    chat_cache.forget_org(db, "org_1")                             # chat switched off first
    chat_cache.save_bootstrap(db, "org_2", {"me": {"sub": "usr_me"}, "conversations": [
        {"conv": CONV, "type": "channel", "links": ["github.com/acme/search"]}]})
    chat_cache.set_person(db, "org_2", "on_since", 150)            # then on in another organization
    assert session_log._context(db, "org_2", "root_1", {}) is None
    assert session_log.row(db, "root_1")["private"]


@pytest.mark.variant("A company channel linking the repository, and listed first, never gets the session")
def test_progress_never_goes_to_a_linked_company_channel(tmp_path, monkeypatch):
    from brindle.pro.chat_link import ChatLink

    from test_chat_link import FakeClock, FakeTransport, LinksApi

    db = DB()
    root_session(db, tmp_path, monkeypatch)
    uploader = session_log.Uploader(lambda: db, live=lambda db: {"root_1": db.get_agent("root_1")})
    uploader.org = "org_1"
    # Cached with no flag, then read again after a conv event: only that answer says what it is.
    company = {"conv": "a" * 32, "type": "channel"}
    unflagged = {"me": {"sub": "usr_me"}, "conversations": [company]}
    chat_cache.save_bootstrap(db, "org_1", unflagged)
    api = LinksApi(org="org_1")
    api.convs[company["conv"]] = {"company": True, "links": ["github.com/acme/search"], "version": 2}
    link = ChatLink(api, FakeTransport(), clock=FakeClock())
    link.members.add(company["conv"])
    assert asyncio.run(link.reread_conv(company["conv"]))
    # A bootstrap asked for before that read lands after it, and does not take the flag off again.
    chat_cache.save_bootstrap(db, "org_1", unflagged, versions={company["conv"]: None})
    uploader.tick(1)
    assert _waiting_status_events(db) == [] and not session_log.offered(db, "root_1")
    company = {**company, "company": True, "links": ["github.com/acme/search"]}
    chat_cache.save_bootstrap(db, "org_1", {"me": {"sub": "usr_me"}, "conversations": [
        company, {"conv": CONV, "type": "channel", "links": ["github.com/acme/search"]}]})
    uploader.tick(2)
    assert session_log.offered_channel(db, "root_1") == ("org_1", CONV)


def _link(db: DB, org: str, conv: str | None) -> None:
    """The channels of ``org`` the person is in: ``conv`` links the session's repository, or none does."""
    chat_cache.save_bootstrap(db, org, {"me": {"sub": "usr_me"}, "conversations": [
        {"conv": conv, "type": "channel", "links": ["github.com/acme/search"]}] if conv else []})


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
    root_session(db, tmp_path, monkeypatch, created_at=50)
    chat_cache.set_person(db, "org_1", "on_since", before)

    def uploader() -> session_log.Uploader:
        made = session_log.Uploader(lambda: db, live=lambda db: {"root_1": db.get_agent("root_1")})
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
    root_session(db, tmp_path, monkeypatch)
    _link(db, "org_1", None)
    live = lambda db: {"root_1": db.get_agent("root_1")}  # noqa: E731
    old, new = (session_log.Uploader(lambda: db, live=live) for _ in range(2))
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


@pytest.mark.parametrize("loss", [
    pytest.param("uploader", marks=pytest.mark.variant("The uploader finds the new origin unlinked")),
    pytest.param("cache", marks=pytest.mark.variant("The channel disappears before the next upload")),
])
def test_origin_switch_finishes_only_the_status_the_channel_received(tmp_path, monkeypatch, loss):
    db = DB()
    root_session(db, tmp_path, monkeypatch)
    db.update_agent("root_1", task="ship search")
    uploader = session_log.Uploader(lambda: db, live=lambda db: {"root_1": db.get_agent("root_1")})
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
def test_channel_gap_access_lost_and_restored_between_ticks_ends_the_offer_at_once(tmp_path, monkeypatch, loss):
    db = DB()
    root_session(db, tmp_path, monkeypatch)
    uploader = session_log.Uploader(lambda: db, live=lambda db: {"root_1": db.get_agent("root_1")})
    uploader.org = "org_1"
    uploader.tick(1)                                # offered in #search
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
    if loss == "unlinked":
        chat_cache.keep_conv(db, "org_1", CONV, {"links": ["github.com/acme/search"]})
    else:
        _link(db, "org_1", CONV)                    # back before the uploader looked again
    assert not session_log.offered(db, "root_1")
    uploader.tick(3)                                # offered again: a new start
    assert ended == ["start", "finish"]             # the offer ended with the access, at once
    assert _waiting_status_events(db)[-1] == "start"


def test_channel_gap_access_lost_after_the_tick_chose_the_channel_is_not_recorded_over_the_gap(
        tmp_path, monkeypatch):
    db = DB()
    root_session(db, tmp_path, monkeypatch)
    uploader = session_log.Uploader(lambda: db, live=lambda db: {"root_1": db.get_agent("root_1")})
    uploader.org = "org_1"
    uploader.tick(1)                                # offered in #search
    context = session_log._context

    def chosen_then_removed(*args):
        conv = context(*args)
        monkeypatch.setattr(session_log, "_context", context)     # only this one choice is overtaken
        chat_cache.forget_conv(db, "org_1", CONV)                   # removed before the offer is recorded
        return conv

    monkeypatch.setattr(session_log, "_context", chosen_then_removed)
    uploader.tick(3)
    _link(db, "org_1", CONV)                        # back before the uploader looked again
    assert not session_log.offered(db, "root_1")
    uploader.tick(4)                                # a new start
    assert _waiting_status_events(db) == ["start", "finish", "start"]


def test_s2_a_remote_message_reaches_a_cli_lead_through_wake_frame():
    db = DB()
    framed = wake.frame(db, "Is the index rebuilt?", "remote:person:jon", "n0nce")
    first = framed.split("\n", 1)[0]
    assert "jon (remote" in first                       # named as a remote teammate, by its recorded sender
    assert "agent" not in first                         # never as one of this session's agents
