"""The daemon's Team chat routes for the app (card c1; docs/design/team-chat/spec.md, section 5.6)."""

from __future__ import annotations

import asyncio
import errno
import json
import os
import sqlite3
from pathlib import Path

import pytest
from starlette.applications import Starlette
from starlette.testclient import TestClient
from test_chat_link import ORG, FakeApi, FakeTransport

from brindle import chat_cache, plan_outbox
from brindle.daemon.routes_chat import CHAT_ROUTES
from brindle.db import DB
from brindle.pro import chat_link

K1, K2 = "1" * 32, "2" * 32       # idempotency keys, as the app makes them
ME = {"kind": "person", "sub": "usr_me", "device": "d1"}
SERVER_PAGE_MAX = 100             # the server's largest page (pawdelta-web pro_api/chat.py PAGE_MAX): more is a 422


class ThreadApi(FakeApi):
    """The server's side, with threads: a reply lives in its thread's own log (server.md), and the
    conversation's log holds only a ``thread`` pointer to it."""

    def __init__(self, **kw) -> None:
        super().__init__(**kw)
        self.threads: dict[tuple[str, int], list[dict]] = {}

    def thread(self, conv: str, root: int, after: int = 0, limit: int = 50) -> dict:
        self.calls.append(("thread", conv, root, after))
        if not 1 <= limit <= SERVER_PAGE_MAX:
            raise chat_link.ChatError(422, "invalid_request", "invalid_request (HTTP 422)")
        replies = [r for r in self.threads.get((conv, root), []) if r["seq"] > after]
        head = next(e for e in self.log[conv] if e["seq"] == root)
        return {"root": {**head, "replies": len(self.threads.get((conv, root), []))}, "replies": replies[:limit],
                "more": len(replies) > limit, "head": len(self.threads.get((conv, root), []))}


def signed_in(monkeypatch, api: FakeApi) -> chat_link.ChatLink:
    """The daemon's link for ``api``'s account, having read the bootstrap (who is signed in, and the
    conversations), as the local routes find it."""
    link = chat_link.ChatLink(api, FakeTransport())
    asyncio.run(link.refresh())
    monkeypatch.setattr(chat_link, "_active", link)
    monkeypatch.setattr(chat_link, "signed_in_account", lambda: (api.org, api.sub))
    return link


def link_repo(db: DB, monkeypatch, conv: str) -> None:
    """Give the test checkout an origin and link it to the offered channel."""
    address = "github.com/acme/search"
    monkeypatch.setattr(chat_cache, "repo_address", lambda root: address)
    assert chat_cache.keep_conv(db, ORG, conv, {"links": [address]})


def synced(db: DB, conv: str, events: list[dict]) -> None:
    """What the chat link writes when the server's events arrive (card f3)."""
    chat_cache.apply_events(db, ORG, conv, events)


def test_expected_account_refuses_a_write_begun_as_another_account(monkeypatch):
    from brindle.daemon.routes_chat import _expected_account
    from brindle.service.errors import ServiceError

    api = ThreadApi(convs={"c_general": []})
    link = signed_in(monkeypatch, api)
    db = DB()
    mine = {"expected_org": api.org, "expected_sub": api.sub}
    assert _expected_account(db, mine) == (api.org, api.sub, link)
    assert _expected_account(db, {}) == (api.org, api.sub, link)
    for params, code in (({**mine, "expected_sub": "usr_other"}, "account_changed"),
                         ({**mine, "expected_org": "org_other"}, "account_changed"),
                         ({"expected_org": api.org}, "invalid")):
        with pytest.raises(ServiceError) as got:
            _expected_account(db, params)
        assert got.value.code == code


@pytest.mark.variant("Sign-out, a replacement link, a missing row and a rejoined membership invalidate different checks")
@pytest.mark.parametrize("withdraw", ["signout", "replace", "remove", "rejoin", "purge_pending"])
def test_withdrawn_write(db, monkeypatch, withdraw):
    from brindle.daemon import routes_chat
    from brindle.service.errors import ServiceError

    conv = "c_general"
    api = ThreadApi(convs={conv: []})
    link = signed_in(monkeypatch, api)
    staged = routes_chat.stage_file(db, ORG, api.sub, link, conv, "note.txt", b"hello")
    note = routes_chat.masked_note
    if withdraw == "purge_pending":
        link._moved_on(conv)  # the send starts between drop's epoch change and database purge

    def withdraw_before_queue(text, names):
        if withdraw == "signout":
            monkeypatch.setattr(chat_link, "_active", None)
            chat_cache.forget_org(db, ORG)
        elif withdraw == "replace":
            signed_in(monkeypatch, api)
        elif withdraw == "remove":
            chat_cache.forget_conv(db, ORG, conv)
        else:
            if withdraw == "purge_pending":
                chat_cache.forget_conv(db, ORG, conv)
            else:
                asyncio.run(link.drop(conv))
            asyncio.run(link.refresh())
            assert chat_cache.conv_row(db, ORG, conv)
        return note(text, names)

    monkeypatch.setattr(routes_chat, "masked_note", withdraw_before_queue)
    try:
        with pytest.raises(ServiceError) as error:
            routes_chat.chat_send(db, {"conv": conv}, {"text": "hello", "client_id": K1, "files": [staged["file"]]})
        assert error.value.code in {"chat_off", "chat_connecting", "not_a_member"}
    finally:
        assert plan_outbox.chat_row(db, api.sub, f"{ORG}/", K1) is None


@pytest.mark.variant("A pending purge still has a cache row, while a rejoin also restores the live member")
@pytest.mark.parametrize("rejoin", [True, False])
def test_withdrawn_write_during_channel_selection(db, monkeypatch, rejoin):
    from brindle import chat_verbs
    from brindle.service.errors import ServiceError

    conv = "c_general"
    link = signed_in(monkeypatch, ThreadApi(convs={conv: []}))
    ctx = chat_verbs._Ctx(db, ORG, ME["sub"], link, "boss", conv)
    convs = chat_cache.convs

    def old_rows(db, org):
        rows = convs(db, org)
        if rejoin:
            monkeypatch.setattr(chat_cache, "convs", convs)
            asyncio.run(link.drop(conv))
            asyncio.run(link.refresh())
        return rows

    if not rejoin:
        link._moved_on(conv)  # drop has begun, its database purge is still pending
    monkeypatch.setattr(chat_cache, "convs", old_rows)
    with pytest.raises(ServiceError):
        row = chat_verbs._channel(ctx, conv)
        chat_verbs._attach(ctx, row, K1, {"text": "hello"}, [(Path("note.txt"), b"hello")])
    assert not plan_outbox.chat_rows(db, ctx.sub, f"{ORG}/{conv}")


@pytest.mark.variant("A stale member can change the current profile, read marker or refused outbox row")
def test_member_account_rejects_stale_actions_and_reads(db, monkeypatch, tmp_path):
    from brindle.db import Agent, Workspace
    from brindle.pro import session_log

    message = {"t": "message", "seq": 1, "id": "c_general:1", "at": 1, "by": ME, "text": "original"}
    api = MarksApi(convs={"c_general": [message]})
    signed_in(monkeypatch, api)
    ws = Workspace("ws", str(tmp_path), "work", "main", "main", None, str(tmp_path), None, "", 0)
    db.add_workspace(ws)
    db.add_agent(Agent("boss", ws.id, "supervisor", "native", None, "interactive", "idle", "", None, 0))
    session_log.set_tag(db, "boss", "original")
    doc = f"{ORG}/c_general"
    plan_outbox.queue_chat(db, api.sub, doc, (K1, "/messages", {"text": "pending"}))
    plan_outbox.refuse_chat(db.conn, doc)
    pending = plan_outbox.chat_rows(db, api.sub, doc)
    before = chat_cache.conv_row(db, ORG, "c_general")
    profile = chat_cache.person(db, ORG, "me")
    client = TestClient(Starlette(routes=CHAT_ROUTES))
    stale = {"expected_org": ORG, "expected_sub": "usr_previous"}
    channel = "/conversations/c_general"
    for method, path, body in (
        ("PUT", f"{channel}/read", {"seq": 1}),
        ("PUT", f"{channel}/prefs", {"muted": True}),
        ("PUT", "/me", {"handle": "dave"}),
        ("PATCH", channel, {"name": "renamed"}),
        ("POST", f"{channel}/members", {"add": [{"kind": "person", "id": "usr_jon"}]}),
        ("DELETE", f"{channel}/members/usr_jon", None),
        ("PATCH", f"{channel}/messages/1", {"text": "changed"}),
        ("DELETE", f"{channel}/messages/1", None),
        ("PATCH", "/sessions/boss/tag", {"tag": "changed"}),
        ("DELETE", "/sessions/boss/log", None),
        ("POST", "/requests/r1/act", {"action": "reject"}),
        ("POST", f"/outbox/{K1}/send", {}),
        ("DELETE", f"/outbox/{K1}", None),
    ):
        reply = client.request(method, f"/v1/chat{path}", params=stale, json=body)
        assert reply.status_code == 409 and reply.json()["error"]["code"] == "account_changed", path
    assert chat_cache.conv_row(db, ORG, "c_general") == before
    assert chat_cache.person(db, ORG, "me") == profile
    assert session_log.row(db, "boss")["tag"] == "original"
    assert plan_outbox.chat_rows(db, api.sub, doc) == pending

    for path in (f"{channel}/members", f"{channel}/messages", f"{channel}/threads/1", "/people",
                 "/repos", "/search", "/sessions/boss", "/sessions/usr_jon/d1/s1/log", "/files/f1",
                 "/library/doc1/links", "/requests", "/requests/r1"):
        reply = client.get(f"/v1/chat{path}", params=stale)
        assert reply.status_code == 409 and reply.json()["error"]["code"] == "account_changed", path


@pytest.mark.variant("A Team Rules route can bypass the expected-account check even when the helper passes")
def test_rule_account_rejects_stale_reads_and_writes(monkeypatch):
    from brindle.daemon import routes_chat
    from brindle.pro import org_profiles
    from brindle.service.errors import ServiceError

    api = ThreadApi(convs={"c_general": []})
    signed_in(monkeypatch, api)
    monkeypatch.setattr(org_profiles, "fetch_library", lambda *args, **kwargs: None)
    monkeypatch.setattr(routes_chat, "_push_rules", lambda *args: {})
    params = {"expected_org": api.org, "expected_sub": "usr_previous", "name": "tests"}
    for route in (routes_chat.chat_rules, routes_chat.chat_put_rule, routes_chat.chat_delete_rule):
        with pytest.raises(ServiceError) as raised:
            route(DB(), params, {"text": "run them", "scope": {"kind": "org"}})
        assert raised.value.code == "account_changed"


@pytest.mark.variant("Outside agent administration can reach another org after an account switch")
def test_agent_account_blocks_foreign_reads_and_actions(monkeypatch):
    from brindle.daemon import routes_chat
    from brindle.service.errors import ServiceError

    api = FakeApi(org="org_other")
    signed_in(monkeypatch, api)
    db = DB()
    params = {"expected_org": ORG, "expected_sub": api.sub, "agent": "agt_planner"}

    def foreign_action(*args):
        pytest.fail(f"Agent administration reached {api.org}")

    for method in ("agents", "create_agent", "patch_agent", "rotate_agent", "revoke_agent"):
        monkeypatch.setattr(api, method, foreign_action, raising=False)
    for route, body in (
        (routes_chat.chat_create_agent, {"name": "planner"}),
        (routes_chat.chat_agents, {}),
        (routes_chat.chat_patch_agent, {"if_version": 1, "grants": {}}),
        (routes_chat.chat_rotate_agent, {}),
        (routes_chat.chat_revoke_agent, {}),
    ):
        with pytest.raises(ServiceError) as raised:
            route(db, params, body)
        assert raised.value.code == "account_changed"


@pytest.mark.variant("Board routes can bypass the expected-account check even when the helper passes")
def test_board_account_rejects_stale_reads_and_writes(monkeypatch):
    from brindle.daemon import routes_chat
    from brindle.service.errors import ServiceError

    api = ThreadApi(convs={"c_general": []})
    monkeypatch.setattr(api, "work", lambda conv: {"people": [], "finished": []}, raising=False)
    signed_in(monkeypatch, api)
    db = DB()
    stale = {"expected_org": api.org, "expected_sub": "usr_previous"}
    channel = {**stale, "conv": "c_general"}
    for route, params, body in (
        (routes_chat.chat_work, channel, {}),
        (routes_chat.chat_proposals, channel, {}),
        (routes_chat.chat_order, channel, {}),
        (routes_chat.chat_put_order, channel, {"columns": {}, "version": 1}),
        (routes_chat.chat_decide, {**stale, "suggestion": "req_fuzz"}, {"conv": "c_general", "action": "not_now"}),
    ):
        with pytest.raises(ServiceError) as raised:
            route(db, params, body)
        assert raised.value.code == "account_changed"


@pytest.mark.variant("Sender routes can bypass the expected-account check even when the helper passes")
def test_stale_sender_cannot_queue_messages_stage_files_or_grant_consent(monkeypatch, tmp_path):
    from brindle.db import Agent, Workspace
    from brindle.pro import session_log

    api = ThreadApi(convs={"c_general": []})
    signed_in(monkeypatch, api)
    db = DB()
    ws = Workspace("ws", str(tmp_path), "work", "main", "main", None, str(tmp_path), None, "", 0)
    db.add_workspace(ws)
    db.add_agent(Agent("boss", ws.id, "supervisor", "native", None, "interactive", "idle", "", None, 0))
    session_log.set_private(db, "boss", True)
    before = session_log.row(db, "boss")
    client = TestClient(Starlette(routes=CHAT_ROUTES))
    channel = "/v1/chat/conversations/c_general"
    for org, sub in ((api.org, "usr_previous"), ("org_previous", api.sub)):
        params = {"expected_org": org, "expected_sub": sub}
        replies = [
            client.post(f"{channel}/messages", params=params, json={"client_id": K1, "text": "hello"}),
            client.post(f"{channel}/files", params=params, json={"name": "note.txt", "data_base64": "aGk="}),
            client.put("/v1/chat/sessions/boss/private", params=params, json={"private": False}),
        ]
        assert [r.status_code for r in replies] == [409, 409, 409]
        assert not plan_outbox.chat_rows(db, api.sub, f"{api.org}/c_general")
        assert not list(chat_cache.files_dir(api.org, "c_general").glob("*"))
        assert session_log.row(db, "boss") == before


@pytest.mark.parametrize("race, raised", [
    ("sign_out_during_read", "chat_off"),
    pytest.param("conv_dropped_during_read", "not_a_member", marks=pytest.mark.variant(
        "Losing channel membership during staging must remove the copy even when the account stays signed in")),
    pytest.param("queue_fails", sqlite3.OperationalError, marks=pytest.mark.variant(
        "the insert raises rather than answering False: catches a cleanup that no longer deletes the copy")),
    ("row_exists", "conflict"),
    ("file_exists", FileExistsError),
    pytest.param("open_fails", OSError, marks=pytest.mark.variant(   # the copy there is not this call's
        "an open failing before the path is checked: catches a copy owned before create returns it")),
    ("chmod_fails", OSError),       # after the open: the file this call made is removed
])
def test_staging_cleanup_leaves_no_private_copy_or_row(db, monkeypatch, race, raised):
    """An upload whose account or conversation is cleaned up while the file is read, or whose outbox row
    is not written, refuses and leaves neither a private copy, a recreated folder nor a new queued row;
    a copy already at its path is someone else's and is kept."""
    from types import SimpleNamespace

    from brindle.daemon import routes_chat
    from brindle.service.errors import ServiceError

    api = ThreadApi(convs={"c_general": []})
    signed_in(monkeypatch, api)
    read = routes_chat._attachment
    doc, folder = f"{api.org}/c_general", chat_cache.files_dir(api.org, "c_general")
    monkeypatch.setattr(routes_chat, "uuid", SimpleNamespace(uuid4=lambda: SimpleNamespace(hex=K1)))
    taken = folder / f"{K1}-note.txt"

    def cleaned_up_while_read(body):
        got = read(body)
        if race == "sign_out_during_read":      # credentials changed; the monitor has not yet cleaned up
            monkeypatch.setattr(chat_link, "signed_in_account", lambda: None)
        elif race == "conv_dropped_during_read":
            chat_cache.forget_conv(db, api.org, "c_general")
        return got

    def queue_fails(*args, **kwargs):
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(routes_chat, "_attachment", cleaned_up_while_read)
    if race == "queue_fails":
        monkeypatch.setattr(plan_outbox, "queue_chat", queue_fails)
    elif race == "row_exists":
        plan_outbox.queue_chat(db, api.sub, doc, (K1, "/files", {"name": "earlier.txt"}), kind="file")
    elif race in ("file_exists", "open_fails"):
        folder.mkdir(parents=True)
        taken.write_bytes(b"kept")
    if race == "open_fails":
        def too_many_open(path):
            raise OSError(errno.EMFILE, "Too many open files")
        monkeypatch.setattr(routes_chat.private_file, "create", too_many_open)
    elif race == "chmod_fails":     # the step after the open that makes it private: fchmod, or Windows' handle
        def refused(*args):
            raise PermissionError(errno.EPERM, "Operation not permitted")
        if routes_chat.private_file.WINDOWS:
            import msvcrt
            monkeypatch.setattr(msvcrt, "open_osfhandle", refused)
        else:
            monkeypatch.setattr(os, "fchmod", refused)
    before = plan_outbox.chat_rows(db, api.sub, doc)
    with pytest.raises((ServiceError, sqlite3.OperationalError, OSError)) as got:
        routes_chat.chat_upload(db, {"conv": "c_general"}, {"name": "note.txt", "data_base64": "aGk="})
    if isinstance(raised, str):
        assert got.value.code == raised
    else:
        assert isinstance(got.value, raised)
    if race in ("file_exists", "open_fails"):
        assert taken.read_bytes() == b"kept"
    else:
        assert not folder.exists() or not list(folder.iterdir())
    if race in ("sign_out_during_read", "conv_dropped_during_read"):
        assert not folder.exists()      # no folder a cleanup removed (or never made) is made again
    assert plan_outbox.chat_rows(db, api.sub, doc) == before


def test_nonpositive_edit_and_delete_sequences_never_enter_the_outbox(monkeypatch):
    api = ThreadApi(convs={"c_general": []})
    signed_in(monkeypatch, api)
    client = TestClient(Starlette(routes=CHAT_ROUTES))
    for seq in (-1, 0):
        path = f"/v1/chat/conversations/c_general/messages/{seq}"
        assert client.patch(path, json={"text": "edited"}).status_code == 400
        assert client.delete(path).status_code == 400
    assert not plan_outbox.chat_rows(DB(), api.sub, f"{api.org}/c_general")


def test_ask_resend_requires_current_recipient_and_keeps_refusal_until_resent_or_discarded(monkeypatch):
    first = {"t": "message", "seq": 1, "id": "c_general:1", "at": 1, "by": ME, "text": "original"}
    api = ThreadApi(convs={"c_general": [first]})
    signed_in(monkeypatch, api)
    jon = {"sub": "usr_jon", "former": False}
    offline = False

    def members(conv):
        if offline:
            raise chat_link.ChatError(503, "unavailable", "offline")
        return {"members": [jon]}

    api.members = members
    db = DB()
    synced(db, "c_general", [first])
    client = TestClient(Starlette(routes=CHAT_ROUTES))
    channel = "/v1/chat/conversations/c_general"
    ask = {"client_id": K1, "to": "usr_jon", "doc": "doc_plan", "title": "Billing plan", "text": "Details"}
    queued = client.post(f"{channel}/ask-teammate", json=ask)
    assert queued.status_code == 202
    assert queued.json() == {"client_id": K1, "conv": "c_general", "state": "waiting"}
    doc = f"{ORG}/c_general"
    plan_outbox.queue_chat(db, api.sub, doc, (K2, "/requests/r1/act", {"action": "reject"}), kind="request")

    def pending():
        return client.get(f"{channel}/messages").json()["pending"]

    row, = pending()
    assert (row["client_id"], row["operation"], row["text"], row["state"]) == (K1, "request", ask["title"], "waiting")
    plan_outbox.refuse_chat(db.conn, doc)
    assert pending() == [{**row, "state": "refused", "code": "forbidden"}]
    assert client.get(f"{channel}/threads/1").json()["pending"] == []
    outbox = f"/v1/chat/outbox/{K1}"
    assert client.post(f"/v1/chat/outbox/{K2}/send", params={"conv": "c_general"}, json={}).status_code == 409
    assert client.delete(f"/v1/chat/outbox/{K2}", params={"conv": "c_general"}).status_code == 409
    jon["former"] = True
    refused = pending()
    reply = client.post(f"{outbox}/send", json={})
    assert reply.status_code == 403 and reply.json()["error"]["code"] == "recipient_not_a_member"
    assert pending() == refused
    jon["former"] = False
    offline = True
    assert client.post(f"{outbox}/send", json={}).status_code == 503
    assert pending() == refused
    offline = False
    assert client.post(f"{outbox}/send", json={}).status_code == 202
    assert pending() == [row]
    plan_outbox.refuse_chat(db.conn, doc)
    assert client.delete(outbox).is_success
    assert pending() == []
    stale = {"expected_org": ORG, "expected_sub": "usr_other"}
    assert client.post(f"{channel}/ask-teammate", params=stale, json=ask).status_code == 409
    assert pending() == []


def test_ask_recipient_removed_since_the_form_loaded_queues_nothing_new(monkeypatch):
    api = FakeApi(convs={"c_general": []})
    signed_in(monkeypatch, api)
    client = TestClient(Starlette(routes=CHAT_ROUTES))
    channel = "/v1/chat/conversations/c_general"
    jon = {"sub": "usr_jon", "name": "Jon"}
    api.members = lambda conv: {"members": [dict(jon)]}

    def ask(key):
        return client.post(f"{channel}/ask-teammate", json={
            "client_id": key, "to": "usr_jon", "doc": "doc_plan", "title": "Billing plan"})

    def listed():
        return [m["member"] for m in client.get(f"{channel}/members").json()["members"]]

    def queued():
        return [r["client_id"] for r in plan_outbox.chat_rows(DB(), api.sub, f"{ORG}/c_general")]

    accepted = ask(K1)
    assert accepted.status_code == 202 and listed() == [True]      # the list the open form still holds

    jon["former"] = True
    refused = ask(K2)
    assert (refused.status_code, queued()) == (403, [K1])
    assert listed() == [False]      # the reopened form reads the list again, not the kept one
    replay = ask(K1)
    assert (replay.status_code, replay.json()) == (202, accepted.json())

    def unreachable(conv):
        raise chat_link.ChatError(503, "unavailable")

    api.members = unreachable       # who is there is unknown: nothing new is queued, a taken key still answers
    assert (ask(K2).status_code, ask(K1).status_code, queued()) == (503, 202, [K1])

    def removed_while_the_same_key_lands(conv):
        api.members = lambda conv: {"members": [{"sub": "usr_jon"}]}
        assert ask(K2).status_code == 202
        return {"members": [jon]}

    api.members = removed_while_the_same_key_lands
    assert (ask(K2).status_code, queued()) == (202, [K1, K2])


def test_refused_mutation_returns_on_its_own_page_until_resent_or_discarded(monkeypatch):
    first = {"t": "message", "seq": 1, "id": "c_general:1", "at": 1, "by": ME, "text": "original"}
    api = ThreadApi(convs={"c_general": [first]})
    api.threads[("c_general", 1)] = [
        {**first, "id": "c_general:1:1", "root": 1, "text": "reply"},
        {**first, "id": "c_general:1:2", "root": 1, "seq": 2, "text": "second reply"},
    ]
    signed_in(monkeypatch, api)
    db = DB()
    synced(db, "c_general", [first])
    client = TestClient(Starlette(routes=CHAT_ROUTES))
    channel = "/v1/chat/conversations/c_general/messages"
    thread = "/v1/chat/conversations/c_general/threads/1"
    edit = client.patch(f"{channel}/1", json={"text": "revision"})
    delete = client.delete(f"{channel}/2", params={"root": 1})
    assert edit.status_code == delete.status_code == 202
    assert client.get(channel).json()["pending"] == client.get(thread).json()["pending"] == []

    plan_outbox.refuse_chat(db.conn, f"{ORG}/c_general")
    for page, response, operation, seq in ((channel, edit, "edit", 1), (thread, delete, "delete", 2)):
        assert client.get(page).json()["pending"] == [
            {**response.json(), "state": "refused", "code": "forbidden", "operation": operation, "seq": seq}
        ]

    resent = client.post(f"/v1/chat/outbox/{edit.json()['client_id']}/send", json={})
    assert resent.status_code == 202 and resent.json() == edit.json()
    assert client.delete(f"/v1/chat/outbox/{delete.json()['client_id']}").is_success
    assert client.get(channel).json()["pending"] == client.get(thread).json()["pending"] == []


def test_refused_same_key_actions_target_only_the_named_conversation(monkeypatch):
    api = FakeApi(convs={"c_general": [], "c_general2": []})
    link = signed_in(monkeypatch, api)
    db = DB()
    client = TestClient(Starlette(routes=CHAT_ROUTES))
    outbox = f"/v1/chat/outbox/{K1}"
    target = {"conv": "c_general"}
    for conv in api.log:
        path = f"/v1/chat/conversations/{conv}/messages"
        assert client.post(path, json={"client_id": K1, "text": conv}).status_code == 202
        plan_outbox.refuse_chat(db.conn, f"{ORG}/{conv}")

    resent = client.post(f"{outbox}/send", params=target, json={})
    assert resent.status_code == 202 and resent.json()["conv"] == "c_general"
    assert client.post(f"{outbox}/send", params=target, json={}).status_code == 409
    plan_outbox.refuse_chat(db.conn, f"{ORG}/c_general")
    assert client.post(f"{outbox}/send", json={}).status_code == 409
    assert client.delete(outbox).status_code == 409
    link._moved_on("c_general")  # Membership ended before the cache purge.
    assert client.post(f"{outbox}/send", params=target, json={}).status_code == 403
    assert client.delete(outbox, params=target).is_success
    assert client.delete(outbox, params=target).status_code == 404
    assert client.get("/v1/chat/conversations/c_general/messages").json()["pending"] == []
    other, = client.get("/v1/chat/conversations/c_general2/messages").json()["pending"]
    assert (other["text"], other["state"]) == ("c_general2", "refused")


def test_delivered_replay_acknowledges_only_the_original_conversation(monkeypatch):
    class SendingApi(FakeApi):
        def outbox_send(self, conv, tail, body):
            self.log[conv].append(body)
            return {}

    api = SendingApi(convs={"c_general": [], "c_general2": []})
    link = signed_in(monkeypatch, api)
    client = TestClient(Starlette(routes=CHAT_ROUTES))
    path = "/v1/chat/conversations/c_general/messages"
    other = "/v1/chat/conversations/c_general2/messages"
    body = {"text": "hello", "client_id": K1}
    assert client.post(path, json=body).status_code == 202
    asyncio.run(link.drain_outbox())
    assert len(api.log["c_general"]) == 1
    replay = client.post(path, json=body)
    assert replay.status_code == 200
    assert replay.json() == {"client_id": K1, "conv": "c_general", "state": "sent"}

    assert client.post(other, json=body).status_code == 202
    assert client.post(path, json=body).json() == replay.json()
    assert client.get(path).json()["pending"] == []
    assert [p["client_id"] for p in client.get(other).json()["pending"]] == [K1]
    asyncio.run(link.drain_outbox())
    assert len(api.log["c_general"]) == len(api.log["c_general2"]) == 1


def test_c1_a_posted_message_shows_once_a_reply_is_in_its_thread_and_search_finds_only_synced(monkeypatch):
    first = {"t": "message", "seq": 1, "id": "c_general:1", "at": 1, "by": ME, "text": "the cache is warm",
             "client_id": K1}      # the server echoes the key to the message's sender
    api = ThreadApi(convs={"c_general": [first]})
    api.threads[("c_general", 1)] = [{"t": "message", "seq": 1, "id": "c_general:1:1", "root": 1, "at": 2, "by": ME,
                                      "text": "it is"}]
    signed_in(monkeypatch, api)
    db = DB()
    client = TestClient(Starlette(routes=CHAT_ROUTES))

    sent = client.post("/v1/chat/conversations/c_general/messages", json={"text": "the cache is warm", "client_id": K1})
    assert sent.status_code == 202
    assert sent.json()["state"] == "waiting"
    page = client.get("/v1/chat/conversations/c_general/messages").json()
    assert [p["client_id"] for p in page["pending"]] == [K1] and page["messages"] == []

    pointer = {"t": "thread", "seq": 2, "at": 2, "by": ME, "root": 1, "thread_seq": 1}
    synced(db, "c_general", [first, pointer])
    page = client.get("/v1/chat/conversations/c_general/messages").json()
    assert [m["text"] for m in page["messages"]] == ["the cache is warm"]      # once, and the pending row gone
    assert page["pending"] == []
    assert page["messages"][0]["replies"] == 1                                 # from the pointer, before opening
    assert not [c for c in api.calls if c[0] == "thread"]                      # opening a channel reads no replies
    thread = client.get("/v1/chat/conversations/c_general/threads/1").json()
    assert [m["text"] for m in thread["messages"]] == ["it is"]
    assert not thread["stale"]

    client.post("/v1/chat/conversations/c_general/messages", json={"text": "warm but unsent", "client_id": K2})
    hits = client.get("/v1/chat/search", params={"q": "warm"}).json()
    assert hits["source"] == "device"
    assert [h["seq"] for h in hits["hits"]] == [1]                              # the unsent message is not found


@pytest.mark.parametrize(("filters", "found"), [
    pytest.param({"after": 200}, [(None, 3), (1, 1), (None, 2)], marks=pytest.mark.variant(
        "the lower bound includes the message at exactly 200 seconds")),
    pytest.param({"before": 200}, [(None, 1)], marks=pytest.mark.variant(
        "the upper bound excludes the message at exactly 200 seconds")),
    pytest.param({"thread": "only"}, [(1, 1)], marks=pytest.mark.variant(
        "replies-only search excludes even the matching thread root")),
    pytest.param({"thread": "none"}, [(None, 3), (None, 2), (None, 1)], marks=pytest.mark.variant(
        "excluding replies keeps the matching thread root")),
])
def test_c1_search_takes_the_search_bars_date_and_thread_filters(monkeypatch, filters, found):
    signed_in(monkeypatch, ThreadApi(convs={"c_general": []}))
    db = DB()
    synced(db, "c_general", [{"t": "message", "seq": s, "id": f"c_general:{s}", "at": s * 100, "by": ME,
                              "text": f"warm {s}"} for s in (1, 2, 3)])
    chat_cache.apply_thread(db, ORG, "c_general", 1, {"replies": [
        {"t": "message", "seq": 1, "id": "c_general:1:1", "at": 250, "by": ME, "text": "warm reply"}]})
    client = TestClient(Starlette(routes=CHAT_ROUTES))

    got = client.get("/v1/chat/search", params={"q": "warm", **filters})
    assert got.status_code == 200
    assert [(h["root"], h["seq"]) for h in got.json()["hits"]] == found


class VersionedApi(FakeApi):
    """A conversation changed by versioned puts (server.md: ``if_version``, else 409 ``conflict``)."""

    def __init__(self, **kw) -> None:
        super().__init__(**kw)
        self.conv = {"conv": "c_general", "type": "channel", "name": "general", "topic": "", "version": 3}

    def conversation(self, conv: str) -> dict:
        self.calls.append(("conversation", conv))
        return {"conversation": dict(self.conv), "members": 2}

    def set_links(self, conv, addresses, version):
        return self.patch_conv(conv, {"links": addresses, "if_version": version})

    def patch_conv(self, conv: str, body: dict) -> dict:
        self.calls.append(("patch", conv, body["if_version"]))
        if body["if_version"] != self.conv["version"]:
            raise chat_link.ChatError(409, "conflict", "the conversation changed; read it again")
        self.conv.update({k: v for k, v in body.items() if k != "if_version"}, version=self.conv["version"] + 1)
        return {"conversation": dict(self.conv)}


def test_c1_checkout_mapping_survives_version_conflict_and_channel_edit(monkeypatch):
    api = VersionedApi(convs={"c_general": []})
    signed_in(monkeypatch, api)
    client = TestClient(Starlette(routes=CHAT_ROUTES))
    local = {"/search": "github.com/acme/search"}
    monkeypatch.setattr(DB, "repo_activity", lambda self: list(local))
    monkeypatch.setattr(chat_cache, "repo_address", local.get)
    api.conv["links"] = [local["/search"]]

    stale = client.patch("/v1/chat/conversations/c_general", json={"topic": "mine", "if_version": 2})
    assert stale.status_code == 409
    assert stale.json()["error"]["conversation"]["version"] == 3                # what changed, to show
    assert [c for c in api.calls if c[0] == "patch"] == [("patch", "c_general", 2)]   # and never retried
    assert api.conv["topic"] == ""

    current = stale.json()["error"]["conversation"]
    del api.conv["links"]  # A partial edit response leaves the cached links in place.
    shown = client.get("/v1/chat").json()["conversations"][0]["version"]       # the version the app now shows
    done = client.patch("/v1/chat/conversations/c_general", json={"topic": "mine", "if_version": shown})
    assert done.status_code == 200 and done.json()["topic"] == "mine"
    assert current["links"] == done.json()["links"] == [{"address": local["/search"], "repo_root": "/search"}]


class CreateApi(FakeApi):
    """The server's create: it answers the new ``Conv``; the member event and bootstrap come later."""

    def create_conv(self, body: dict) -> dict:
        self.calls.append(("create", body))
        return {"conversation": {"conv": "c_new", "type": body["type"], "name": body.get("name"), "version": 1}}

    def set_links(self, conv: str, addresses: list[str], version: int) -> dict:
        self.calls.append(("set_links", conv))
        return {"conversation": {"conv": conv, "links": addresses, "version": version + 1}}


@pytest.mark.variant("Creation and repository linking can each bypass the account check after a daemon switch")
def test_create_account_switch_blocks_creation_and_linking(monkeypatch):
    previous = CreateApi(convs={"c_general": []})
    signed_in(monkeypatch, previous)
    params = {"expected_org": previous.org, "expected_sub": previous.sub}
    current = CreateApi(convs={"c_general": []})
    current.sub = "usr_other"
    signed_in(monkeypatch, current)
    current.calls.clear()
    client = TestClient(Starlette(routes=CHAT_ROUTES))
    path = "/v1/chat/conversations"
    made = client.post(path, params=params, json={"type": "channel", "name": "new", "members": []})
    linked = client.put(f"{path}/c_general/links", params=params, json={"repos": [], "if_version": 1})
    assert current.calls == []
    assert made.status_code == linked.status_code == 409


def test_bootstrap_concurrent_create(monkeypatch):
    api = CreateApi(convs={"c_general": []})
    link = signed_in(monkeypatch, api)
    client = TestClient(Starlette(routes=CHAT_ROUTES))
    boot = api.bootstrap()

    def bootstrap():
        result = client.post("/v1/chat/conversations", json={"type": "channel", "name": "new", "members": []})
        assert result.json()["conv"] == "c_new"
        return boot

    with monkeypatch.context() as patch:
        patch.setattr(api, "bootstrap", bootstrap)
        asyncio.run(link.refresh())
    assert {row["conv"] for row in client.get("/v1/chat").json()["conversations"]} == link.members == {"c_general", "c_new"}
    # A later omission is authoritative.
    asyncio.run(link.refresh())
    assert "c_new" not in link.members
    assert not chat_cache.conv_row(DB(), api.org, "c_new")


def test_remote_links_survive_local_replacement_and_unlink(monkeypatch):
    api = VersionedApi(convs={"c_general": []})
    signed_in(monkeypatch, api)
    client = TestClient(Starlette(routes=CHAT_ROUTES))
    path = "/v1/chat/conversations/c_general/links"
    remote = "github.com/acme/remote"
    local = {"/old": "github.com/acme/old", "/new": "github.com/acme/new"}
    monkeypatch.setattr(DB, "repo_activity", lambda self: list(local))
    monkeypatch.setattr(chat_cache, "repo_address", local.get)
    api.conv["links"] = [remote, local["/old"]]

    changed = client.put(path, json={"repos": ["/new"], "if_version": 3})
    assert changed.status_code == 200
    assert sorted(api.conv["links"]) == sorted([remote, local["/new"]])
    assert client.put(path, json={"repos": [], "if_version": 3}).status_code == 409
    assert local["/new"] in api.conv["links"]
    assert client.put(path, json={"repos": []}).status_code == 200
    assert api.conv["links"] == [remote]


def test_bootstrap_channel_edit_keeps_rename_and_repo_link_while_refreshing_counts(monkeypatch):
    api = VersionedApi(convs={"c_general": []})
    link = signed_in(monkeypatch, api)
    client = TestClient(Starlette(routes=CHAT_ROUTES))
    address = "github.com/acme/search"
    monkeypatch.setattr(chat_cache, "repo_address", lambda root: address)
    path = "/v1/chat/conversations/c_general"
    boot = api.bootstrap()
    snapshot = boot["conversations"][0]
    snapshot.update(name="general", links=[], head=8)

    def bootstrap():
        # The server has taken its snapshot, but the two writes finish before it answers.
        renamed = client.patch(path, json={"name": "search", "if_version": 3})
        assert renamed.status_code == 200
        linked = client.put(f"{path}/links", json={"repos": ["/search"], "if_version": renamed.json()["version"]})
        assert linked.status_code == 200
        return boot

    monkeypatch.setattr(api, "bootstrap", bootstrap)
    asyncio.run(link.refresh())
    row = client.get("/v1/chat").json()["conversations"][0]
    assert (row["name"], [item["address"] for item in row["links"]], row["version"], row["head"]) == (
        "search", [address], 5, 8)

    # An explicitly older version is stale even on a subsequent refresh.
    monkeypatch.setattr(api, "bootstrap", lambda: boot)
    snapshot.update(version=3)
    asyncio.run(link.refresh())
    row = client.get("/v1/chat").json()["conversations"][0]
    assert (row["name"], row["version"]) == ("search", 5)

    del snapshot["version"]
    snapshot.update(name="remote")
    asyncio.run(link.refresh())
    row = client.get("/v1/chat").json()["conversations"][0]
    assert (row["name"], row["version"]) == ("remote", 5)


@pytest.mark.variant("A channel created locally must render its new repository link before membership events arrive")
def test_c1_the_creator_sees_the_new_channels_repo_link_before_the_member_event(monkeypatch):
    signed_in(monkeypatch, CreateApi(convs={"c_general": []}))
    address = "github.com/acme/search"
    monkeypatch.setattr(chat_cache, "repo_address", lambda root: address)
    client = TestClient(Starlette(routes=CHAT_ROUTES))

    made = client.post("/v1/chat/conversations", json={"type": "channel", "name": "search", "members": []})
    conv = made.json()["conv"]
    linked = client.put(f"/v1/chat/conversations/{conv}/links",
                        json={"repos": ["/search"], "if_version": made.json()["version"]})
    assert linked.status_code == 200
    row = next(row for row in client.get("/v1/chat").json()["conversations"] if row["conv"] == conv)
    assert [link["address"] for link in row["links"]] == [address]


@pytest.mark.variant("Bootstrap commits removal before advancing the link epoch, while drop advances it first")
@pytest.mark.parametrize("removal", ["drop", "bootstrap"])
def test_withdrawn_write_delayed_creation(db, monkeypatch, removal):
    from brindle.daemon import routes_chat
    from brindle.service.errors import ServiceError

    api = CreateApi(convs={"c_general": []})
    link = signed_in(monkeypatch, api)
    create = api.create_conv

    def delayed(body):
        reply = create(body)
        api.log["c_new"] = []
        api.members["c_new"] = True
        asyncio.run(link.refresh())
        assert chat_cache.conv_row(db, ORG, "c_new")
        api.members["c_new"] = False
        if removal == "drop":
            asyncio.run(link.drop("c_new"))
        else:
            # Stop at refresh's database return, before it processes gone on the event loop.
            base = chat_cache.bootstrap_base(db, ORG)
            gone, _ = link._save(db, api.bootstrap(), *base, link._gen)
            assert "c_new" in gone and "c_new" in link.members
        assert chat_cache.conv_row(db, ORG, "c_new") is None
        return reply

    monkeypatch.setattr(api, "create_conv", delayed)
    refused = []
    for route, params, body in [
        (routes_chat.chat_create_conv, {}, {"type": "dm", "members": [{"kind": "person", "id": "usr_maya"}]}),
        (routes_chat.chat_send, {"conv": "c_new"}, {"text": "hello", "client_id": K1}),
    ]:
        try:
            route(db, params, body)
        except ServiceError as error:
            refused.append(error.code)
    assert plan_outbox.chat_row(db, api.sub, f"{ORG}/", K1) is None
    assert chat_cache.conv_row(db, ORG, "c_new") is None
    assert "c_new" not in link.created
    assert refused == ["not_a_member", "not_a_member"]


@pytest.mark.variant("The first DM send must work before the creator receives the membership event")
def test_c1_a_conversation_just_created_takes_its_creators_first_message_before_the_member_event(monkeypatch):
    signed_in(monkeypatch, CreateApi(convs={"c_general": []}))
    client = TestClient(Starlette(routes=CHAT_ROUTES))

    made = client.post("/v1/chat/conversations", json={"type": "dm", "members": [{"kind": "person", "id": "usr_maya"}]})
    assert made.status_code == 200 and made.json()["conv"] == "c_new"
    sent = client.post("/v1/chat/conversations/c_new/messages", json={"text": "hello", "client_id": K1})
    assert sent.status_code == 202


class PeopleApi(FakeApi):
    """The server's picker answer: people, the organization's teams, and a channel's sessions."""

    def people(self, q: str, conv: str | None = None) -> dict:
        return {"people": [{"sub": "usr_maya", "handle": "maya", "name": "Maya", "member": False}],
                "teams": [{"id": "t_search", "name": "Search", "members": 3}], "sessions": []}


def test_c1_the_picker_offers_the_organizations_teams_beside_its_people(monkeypatch):
    signed_in(monkeypatch, PeopleApi(convs={"c_general": []}))
    client = TestClient(Starlette(routes=CHAT_ROUTES))

    rows = client.get("/v1/chat/people", params={"q": "", "conv": "c_general"}).json()["people"]
    assert [(r["kind"], r["sub"], r.get("size")) for r in rows] == [("person", "usr_maya", None), ("team", "t_search", 3)]


def test_c1_each_checkout_is_listed_with_its_chat_address_and_one_without_a_remote_is_left_out(db, tmp_path, monkeypatch):
    """UC-70's suggestion is per root Git address: two checkouts of one repository, cloned by https and by
    ssh, answer the same address; a checkout with no remote has none and is not listed."""
    import subprocess

    from brindle.db import Workspace

    remotes = {"https": "https://github.com/Acme/Search.git", "ssh": "git@github.com:acme/search.git", "local": None}
    for name, remote in remotes.items():
        root = tmp_path / name
        root.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=root, check=True)
        if remote:
            subprocess.run(["git", "remote", "add", "origin", remote], cwd=root, check=True)
        db.add_workspace(Workspace(name, str(root), name, "main", "main", None, str(root), None, "", 0))
    signed_in(monkeypatch, FakeApi(convs={"c_general": []}))
    client = TestClient(Starlette(routes=CHAT_ROUTES))

    got = client.get("/v1/chat/repos").json()["repos"]
    assert sorted((Path(r["repo_root"]).name, r["address"]) for r in got) == [
        ("https", "github.com/acme/search"), ("ssh", "github.com/acme/search")]


class MarksApi(FakeApi):
    """The server's read marker, preferences and profile (card c2), sent through the real outbox dispatch."""

    outbox_send = chat_link.ChatApi.outbox_send

    def __init__(self, **kw) -> None:
        super().__init__(**kw)
        self.taken = {"jon"}
        self.handle = "me"

    def people(self, q, conv):
        return {"people": [{"sub": "usr_me", "handle": self.handle}]}

    def set_read(self, conv: str, read_seq: int, root: int | None = None) -> dict:
        self.calls.append(("read", conv, read_seq, root))
        return {"read_seq": read_seq, "mentions": 0}

    def set_prefs(self, conv: str, body: dict) -> dict:
        self.calls.append(("prefs", conv, body))
        return {"prefs": {"muted": bool(body.get("muted"))}}

    def set_me(self, body: dict) -> dict:
        if body.get("handle") in self.taken:
            raise chat_link.ChatError(409, "handle_taken", "taken", {"suggest": "jon-2"})
        self.calls.append(("me", body))
        self.handle = body.get("handle", self.handle)
        return {"me": {"sub": "usr_me", "handle": body.get("handle", "me"), "notify": body.get("notify", "all"),
                       "pause_until": body.get("pause_until")}}


@pytest.mark.variant("A partial read used to clear later mentions even while the conversation stayed unread")
def test_c2_partial_read_keeps_mentions_until_the_head(db, monkeypatch):
    signed_in(monkeypatch, MarksApi(convs={"c_general": []}))
    with db.tx() as c:
        c.execute("UPDATE chat_convs SET head=100, mentions=2 WHERE org=? AND conv=?", (ORG, "c_general"))
    client = TestClient(Starlette(routes=CHAT_ROUTES))
    path = "/v1/chat/conversations/c_general/read"

    partial = client.put(path, json={"seq": 90}).json()
    assert (partial["read_seq"], partial["mentions"], partial["unread"]) == (90, 2, True)
    # The server can refine the count at the same marker. Re-reading it must keep that count.
    assert chat_cache.set_read(db, ORG, "c_general", 90, 1)
    assert client.put(path, json={"seq": 90}).json()["mentions"] == 1
    full = client.put(path, json={"seq": 100}).json()
    assert (full["read_seq"], full["mentions"], full["unread"]) == (100, 0, False)


def test_c2_a_read_marker_and_mute_show_at_once_and_leave_through_the_outbox_while_a_taken_handle_waits(monkeypatch):
    message = {"t": "message", "seq": 3, "id": "c_general:3", "at": 1, "by": {"kind": "person", "sub": "usr_jon"},
               "text": "hi"}
    api = MarksApi(convs={"c_general": [{"t": "message", "seq": s, "id": f"c_general:{s}", "at": 1,
                                         "by": message["by"], "text": "hi"} for s in (1, 2)] + [message]})
    link = signed_in(monkeypatch, api)
    client = TestClient(Starlette(routes=CHAT_ROUTES))
    assert client.get("/v1/chat").json()["conversations"][0]["unread"] is True

    read = client.put("/v1/chat/conversations/c_general/read", json={"seq": 9})    # never past the head
    assert (read.status_code, read.json()["read_seq"], read.json()["unread"]) == (200, 3, False)
    assert client.put("/v1/chat/conversations/c_general/read", json={"seq": 2}).json()["read_seq"] == 3   # nor back
    muted = client.put("/v1/chat/conversations/c_general/prefs", json={"muted": True})
    assert muted.json()["muted"] is True
    assert not [c for c in api.calls if c[0] in ("read", "prefs")]       # nothing has reached the server yet

    asyncio.run(link.deliver("c_general"))
    # One read row (the one that moved the marker back was never queued), then the mute, without the key.
    assert [c for c in api.calls if c[0] in ("read", "prefs")] == [("read", "c_general", 3, None),
                                                                  ("prefs", "c_general", {"muted": True})]

    taken = client.put("/v1/chat/me", json={"handle": "jon"})
    assert (taken.status_code, taken.json()["error"]["code"], taken.json()["error"]["suggest"]) == (409, "handle_taken", "jon-2")
    assert client.get("/v1/chat/people").json()["people"][0]["handle"] == "me"
    me = client.put("/v1/chat/me", json={"handle": "dave", "pause_until": 2000})
    assert client.get("/v1/chat/people").json()["people"][0]["handle"] == "dave"
    assert (me.json()["handle"], me.json()["pause_until"]) == ("dave", 2000)
    assert client.get("/v1/chat").json()["me"]["handle"] == "dave"


def test_bootstrap_me_preserves_a_preference_confirmed_during_the_read(monkeypatch):
    api = MarksApi(convs={"c_general": []})
    link = signed_in(monkeypatch, api)
    client = TestClient(Starlette(routes=CHAT_ROUTES))
    boot = api.bootstrap()
    boot["me"].update(notify="all", pause_until=None)

    def bootstrap():
        changed = client.put("/v1/chat/me", json={"notify": "nothing", "pause_until": 2000})
        assert changed.status_code == 200
        return boot

    monkeypatch.setattr(api, "bootstrap", bootstrap)
    asyncio.run(link.refresh())
    me = client.get("/v1/chat").json()["me"]
    assert (me["notify"], me["pause_until"]) == ("nothing", 2000)
    monkeypatch.setattr(api, "bootstrap", lambda: boot)
    asyncio.run(link.refresh())
    assert client.get("/v1/chat").json()["me"]["notify"] == "all"


class PassApi(FakeApi):
    """The server's pass-on route, reached through the real outbox dispatch and path."""

    outbox_send = chat_link.ChatApi.outbox_send
    passed = chat_link.ChatApi.passed

    def _call(self, method: str, path: str, body: dict | None = None) -> dict:
        self.calls.append(("call", method, path, body))
        return {}


def test_uc23_a_message_passed_to_a_session_is_recorded_for_the_channel(db, tmp_path, monkeypatch):
    """F-inbox-supervisors-2: passing a note on only queued it locally, so nobody else could see where it went."""
    from brindle import plan_outbox
    from brindle.db import Agent, Workspace
    from brindle.pro import session_log

    ws = Workspace("ws", str(tmp_path), "work", "main", "main", None, str(tmp_path), None, "", 0)
    db.add_workspace(ws)
    db.add_agent(Agent("boss", ws.id, "supervisor", "native", None, "interactive", "idle", "", None, 0))
    passed = [{"handle": "me", "tag": "cache2", "session": "boss", "as": "information", "at": 5}]
    api = PassApi(convs={"c_general": []})
    link = signed_in(monkeypatch, api)
    session_log.set_tag(db, "boss", "cache2")
    synced(db, "c_general", [{"t": "message", "seq": 1, "id": "c_general:1", "at": 1,
                              "by": {"kind": "person", "sub": "usr_jon"}, "text": "keep the ids", "passed": passed}])
    client = TestClient(Starlette(routes=CHAT_ROUTES), raise_server_exceptions=False)

    def tell():
        return client.post("/v1/chat/sessions/boss/tell", json={"conv": "c_general", "seq": 1, "as": "information"})

    # Session delivery succeeded but its channel record could not be written.
    with monkeypatch.context() as patch:
        patch.setattr(plan_outbox, "queue_chat", lambda *a, **kw: (_ for _ in ()).throw(OSError("disk full")))
        assert tell().status_code == 500
    assert tell().status_code == 200
    assert tell().status_code == 200
    assert db.conn.execute("SELECT COUNT(*) FROM inbox WHERE agent_id='boss'").fetchone()[0] == 1
    asyncio.run(link.deliver("c_general"))

    assert [c[1:] for c in api.calls if c[0] == "call"] == [
        ("POST", "/conversations/c_general/messages/1/passed",
         {"session": "boss", "tag": "cache2", "as": "information"})]
    # What the server records comes back to the app with the message.
    assert client.get("/v1/chat/conversations/c_general/messages").json()["messages"][0]["passed"] == passed


@pytest.mark.parametrize("native", [True, False], ids=["native", "pane"])
def test_uc23_instruction_replay_reaches_each_session_once_after_lost_replies_and_failed_writes(
        db, tmp_path, monkeypatch, native):
    """Passing a message on as an instruction is the person's own word: sending it again after a lost reply,
    or after the channel's record of it failed to write, must not deliver it to the session a second time,
    while a dispatch that failed is delivered by the next attempt. Each message and session is its own."""
    from brindle import plan_outbox, tmux
    from brindle.db import Agent, Workspace

    ws = Workspace("ws", str(tmp_path), "work", "main", "main", None, str(tmp_path), None, "", 0)
    db.add_workspace(ws)
    for root in ("boss", "lead"):
        db.add_agent(Agent(root, ws.id, "supervisor", "native" if native else "claude", None, "interactive", "idle",
                           "w", None, 0, headless=1))
    monkeypatch.setattr(tmux, "window_alive", lambda *a, **kw: True)
    api = PassApi(convs={"c_general": []})
    link = signed_in(monkeypatch, api)
    synced(db, "c_general", [{"t": "message", "seq": s, "id": f"c_general:{s}", "at": s,
                              "by": {"kind": "person", "sub": "usr_jon"}, "text": f"ship it {s}"} for s in (1, 2)])
    client = TestClient(Starlette(routes=CHAT_ROUTES), raise_server_exceptions=False)
    tell = lambda root, seq: client.post(f"/v1/chat/sessions/{root}/tell",  # noqa: E731
                                         json={"conv": "c_general", "seq": seq, "as": "instruction",
                                               "expected_text": f"ship it {seq}"})
    inbox = lambda root: [r[0] for r in db.conn.execute(  # noqa: E731
        "SELECT body FROM inbox WHERE agent_id=? ORDER BY id", (root,))]

    # The channel's record fails to write after the session has the message: sent again, it is recorded only.
    queue_chat = plan_outbox.queue_chat
    monkeypatch.setattr(plan_outbox, "queue_chat", lambda *a, **kw: (_ for _ in ()).throw(OSError("disk full")))
    assert tell("boss", 1).status_code == 500
    monkeypatch.setattr(plan_outbox, "queue_chat", queue_chat)
    assert tell("boss", 1).status_code == 200
    assert tell("boss", 1).status_code == 200            # the reply was lost: the app sends it again
    assert len(inbox("boss")) == 1 and "ship it 1" in inbox("boss")[0]

    # The dispatch itself fails: nothing reached the session, so the next attempt delivers it.
    enqueue = DB.enqueue
    monkeypatch.setattr(DB, "enqueue", lambda self, *a, **kw: (_ for _ in ()).throw(OSError("disk full")))
    assert tell("boss", 2).status_code == 500
    monkeypatch.setattr(DB, "enqueue", enqueue)
    # Settling the delivery fails: the message is taken back with it, so the next attempt delivers it.
    set_mark = DB.set_mark
    monkeypatch.setattr(DB, "set_mark", lambda self, agent, kind, value: (_ for _ in ()).throw(OSError("disk full"))
                        if kind.startswith("pass-on:") else set_mark(self, agent, kind, value))
    assert tell("boss", 2).status_code == 500
    monkeypatch.setattr(DB, "set_mark", set_mark)
    assert tell("boss", 2).status_code == 200
    assert tell("lead", 1).status_code == 200            # another session is another delivery
    assert [("ship it 1" in b, "ship it 2" in b) for b in inbox("boss")] == [(True, False), (False, True)]
    assert len(inbox("lead")) == 1

    asyncio.run(link.deliver("c_general"))
    assert sorted((c[2], c[3]["session"]) for c in api.calls if c[0] == "call") == [
        ("/conversations/c_general/messages/1/passed", "boss"), ("/conversations/c_general/messages/1/passed", "lead"),
        ("/conversations/c_general/messages/2/passed", "boss")]

    # Another account signed in on this machine, same message and session ids: its own pass.
    other = PassApi(convs={"c_general": []})
    other.sub = "usr_other"
    signed_in(monkeypatch, other)
    assert tell("boss", 1).status_code == 200
    assert len(inbox("boss")) == 3


def pane_session(db: DB, tmp_path: Path, monkeypatch, provider: str, failing: list[str]):
    """A session ``boss`` in a pane, reached through the real paste path down to tmux, whose commands are
    faked: each one is authorized as tmux's own runner does, and the first named in ``failing`` then fails
    once. Returns the Pass On request for a message's seq, the commands run, the link and the server."""
    import subprocess

    from brindle import tmux
    from brindle.db import Agent, Workspace

    ws = Workspace("ws", str(tmp_path), "work", "main", "main", None, str(tmp_path), None, "", 0)
    db.add_workspace(ws)
    db.add_agent(Agent("boss", ws.id, "supervisor", provider, None, "interactive", "idle", "w", None, 0))
    monkeypatch.setattr(tmux, "window_alive", lambda *a, **kw: True)
    ran: list[str] = []

    def run(*args, input=None, check=True, server=None, authorize=None):
        if authorize is not None:
            authorize()
        if args[0] in failing:
            failing.remove(args[0])
            raise tmux.TmuxError(f"tmux {args[0]}: no space left on device")
        ran.append(args[0])
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(tmux, "_tmux", run)
    api = PassApi(convs={"c_general": []})
    link = signed_in(monkeypatch, api)
    synced(db, "c_general", [{"t": "message", "seq": s, "id": f"c_general:{s}", "at": s,
                              "by": {"kind": "person", "sub": "usr_jon"}, "text": f"ship it {s}"} for s in (1, 2)])
    client = TestClient(Starlette(routes=CHAT_ROUTES), raise_server_exceptions=False)
    tell = lambda seq: client.post("/v1/chat/sessions/boss/tell",  # noqa: E731
                                   json={"conv": "c_general", "seq": seq, "as": "instruction",
                                         "expected_text": f"ship it {seq}"})
    return tell, ran, link, api


def test_uc23_instruction_text_must_match_the_cached_message(db, tmp_path, monkeypatch):
    _, ran, link, api = pane_session(db, tmp_path, monkeypatch, "shell", failing=[])
    client = TestClient(Starlette(routes=CHAT_ROUTES))
    body = {"conv": "c_general", "seq": 1, "as": "instruction"}
    for request in ({**body, "expected_text": "ship it 1 "}, body):
        response = client.post("/v1/chat/sessions/boss/tell", json=request)
        assert response.status_code == 409
    assert "paste-buffer" not in ran
    assert not db.conn.execute("SELECT 1 FROM inbox WHERE agent_id='boss'").fetchone()
    asyncio.run(link.deliver("c_general"))
    assert not [c for c in api.calls if c[0] == "call"]


def test_pass_account_checks_the_sender_and_destination_through_dispatch(db, tmp_path, monkeypatch):
    from brindle import visual_offers
    from brindle.daemon.routes_chat import chat_session_tell
    from brindle.pro import session_log
    from brindle.service.errors import ServiceError

    tell, _, link, api = pane_session(db, tmp_path, monkeypatch, "claude", failing=[])
    mine = {"root": "boss", "expected_org": api.org, "expected_sub": api.sub}
    body = {"conv": "c_general", "seq": 1, "as": "instruction", "expected_text": "ship it 1"}
    with pytest.raises(ServiceError) as stale:
        chat_session_tell(db, {**mine, "expected_sub": "usr_other"}, body)
    assert stale.value.code == "account_changed"

    assert session_log.note_offered(db, "boss", "org_other", "c_general")
    with pytest.raises(ServiceError):
        chat_session_tell(db, mine, {**body, "as": "information"})

    session_log.note_offered(db, "boss", api.org, "c_general")
    window = chat_cache.window

    def reassign(*args, **kwargs):
        page = window(*args, **kwargs)
        session_log.record_request(db, "boss", "req", "c_general", api.org, None, sub="usr_other")
        return page

    with monkeypatch.context() as patch:
        patch.setattr(chat_cache, "window", reassign)
        with pytest.raises(ServiceError):
            chat_session_tell(db, mine, body)
    assert not db.conn.execute("SELECT 1 FROM inbox WHERE agent_id='boss'").fetchone()
    session_log.record_request(db, "boss", "req", "c_general", api.org, None, sub=api.sub)
    assert chat_session_tell(db, mine, body)["queued"]

    def edit_during_dispatch(*args, **kwargs):
        db.conn.execute("UPDATE chat_messages SET message=json_set(message, '$.text', 'edited') "
                        "WHERE conv='c_general' AND seq=2")

    with monkeypatch.context() as patch:
        patch.setattr(visual_offers, "person_spoke", edit_during_dispatch)
        assert tell(2).status_code == 409
    assert db.conn.execute("SELECT COUNT(*) FROM inbox WHERE agent_id='boss'").fetchone()[0] == 1
    link._moved_on("c_general")  # removal is live while the old message is still cached
    with pytest.raises(ServiceError) as removed:
        chat_session_tell(db, mine, {**body, "seq": 2, "expected_text": "edited"})
    assert removed.value.code == "not_a_member"
    assert db.conn.execute("SELECT COUNT(*) FROM inbox WHERE agent_id='boss'").fetchone()[0] == 1


@pytest.mark.parametrize("cut", [
    pytest.param("buffer", marks=pytest.mark.variant(
        "A failed buffer load must release the delivery claim before any pane write is attempted")),
    "pane moved",
    pytest.param("removed", marks=pytest.mark.variant(
        "Membership can end after the paste claim while the pane itself remains valid")),
])
def test_uc23_instruction_replay_after_a_paste_that_wrote_nothing_delivers_it_once(db, tmp_path, monkeypatch, cut):
    """Preparation failed, membership ended or the pane moved while final authorization waited for
    the chat transaction. The message reached nobody, so passing it again types it once, and every later pass
    of it is answered as delivered."""
    from brindle.daemon import routes_chat

    tell, ran, link, api = pane_session(db, tmp_path, monkeypatch, "shell",
                                        failing=["load-buffer"] if cut == "buffer" else [])
    if cut in ("pane moved", "removed"):
        set_mark = DB.set_mark
        write = routes_chat.conversation_write

        def move_before_lock(*args, **kwargs):
            db.conn.execute("UPDATE agents SET tmux_window='w2' WHERE id='boss'")
            return write(*args, **kwargs)

        def moving(self, agent, kind, value):
            if value.startswith("pasting:"):
                if cut == "removed":
                    link._moved_on("c_general")
                else:
                    monkeypatch.setattr(routes_chat, "conversation_write", move_before_lock)
            elif value.startswith("sending:"):     # recording that the refused paste wrote nothing fails too
                raise sqlite3.OperationalError("disk I/O error")
            set_mark(self, agent, kind, value)

        monkeypatch.setattr(DB, "set_mark", moving)

    status = tell(1).status_code
    assert status == 403 if cut == "removed" else status >= 500
    assert "paste-buffer" not in ran
    if cut in ("pane moved", "removed"):
        monkeypatch.setattr(DB, "set_mark", set_mark)
        monkeypatch.setattr(routes_chat, "conversation_write", write)
    if cut == "removed":
        asyncio.run(link.refresh())
    assert [tell(1).status_code, tell(1).status_code] == [200, 200]
    assert ran.count("paste-buffer") == 1
    asyncio.run(link.deliver("c_general"))
    assert [c[2] for c in api.calls if c[0] == "call"] == ["/conversations/c_general/messages/1/passed"]


@pytest.mark.parametrize("provider", ["claude", "shell"])
def test_uc23_instruction_replay_after_a_pane_dispatch_failed_part_way_never_delivers_twice(
        db, tmp_path, monkeypatch, provider):
    """A session in a pane: a failure after the message was queued (a hook provider) or typed (``shell``)
    reached it all the same, so passing it again delivers nothing more. A pass still being delivered by an
    overlapping attempt is answered unsettled, and one whose dispatch reached nobody is delivered next time."""

    from brindle import agents, visual_offers
    from brindle.daemon import routes_chat
    from brindle.service.errors import ServiceError

    tell, ran, link, api = pane_session(db, tmp_path, monkeypatch, provider, failing=[])
    pasted = lambda: ran.count("paste-buffer")  # noqa: E731
    monkeypatch.setattr(agents, "_hand_over", lambda *a: (_ for _ in ()).throw(sqlite3.OperationalError("disk I/O")))
    monkeypatch.setattr(DB, "enqueue_held", lambda *a, **kw: (_ for _ in ()).throw(sqlite3.OperationalError("disk I/O")))
    body = {"conv": "c_general", "seq": 2, "as": "instruction", "expected_text": "ship it 2"}
    queued = lambda: db.conn.execute("SELECT COUNT(*) FROM inbox WHERE agent_id='boss'").fetchone()[0]  # noqa: E731

    # Before anything is dispatched, an overlapping attempt finds this one still delivering, and this one fails.
    overlapping: list[str] = []

    def spoke(*a, **kw):
        try:
            routes_chat.chat_session_tell(DB(), {"root": "boss"}, body)
        except ServiceError as e:
            overlapping.append(e.code)
        raise OSError("disk full")

    monkeypatch.setattr(visual_offers, "person_spoke", spoke)
    assert tell(2).status_code == 500
    assert overlapping == ["pass_unsettled"] and (pasted(), queued()) == (0, 0)
    monkeypatch.setattr(visual_offers, "person_spoke", lambda *a, **kw: None)

    assert tell(1).status_code == 500                    # queued or typed, then a write failed
    again = tell(1)
    if provider == "shell":
        # Typed, and its record lost: brindle can't confirm it, so it says so and never types it again.
        assert (again.status_code, again.json()["error"]["code"]) == (409, "pass_unsettled")
        assert pasted() == 1
    else:
        assert again.status_code == 200 and queued() == 1
    tell(2)                                              # the overlapped pass reached nobody: dispatched now
    assert (pasted() if provider == "shell" else queued()) == 2
    asyncio.run(link.deliver("c_general"))
    assert [c[2] for c in api.calls if c[0] == "call"] == ([] if provider == "shell" else
                                                           ["/conversations/c_general/messages/1/passed"])


class SlackApi(FakeApi):
    """The server's Slack routes (server.md, "Settle 8"): a link answers the channel's ``Conv``."""

    def __init__(self, **kw) -> None:
        super().__init__(**kw)
        self.linked: dict[str, str] = {}

    def _conv(self, conv: str) -> dict:
        channel = self.linked.get(conv)
        return {"conversation": {"conv": conv, "type": "channel", "name": conv, "version": 4, "slack": bool(channel),
                                 "slack_channel": {"id": channel, "name": "eng"} if channel else None}}

    def slack_link_channel(self, conv: str, slack_channel: str) -> dict:
        self.calls.append(("slack_link", conv, slack_channel))
        self.linked[conv] = slack_channel
        return self._conv(conv)

    def slack_disconnect(self) -> dict:
        self.calls.append(("slack_disconnect",))
        self.linked.clear()
        return {"disconnected": True, "links_removed": 2}


def test_slack_account_keeps_channel_links_until_a_matching_disconnect(monkeypatch):
    api = SlackApi(convs={"c_general": [], "c_search": []})
    signed_in(monkeypatch, api)
    client = TestClient(Starlette(routes=CHAT_ROUTES))

    linked = client.put("/v1/chat/conversations/c_general/slack", json={"slack_channel": " C0123ABCD "})
    assert linked.status_code == 200
    assert (linked.json()["slack"], linked.json()["slack_channel"]["id"]) == (True, "C0123ABCD")
    client.put("/v1/chat/conversations/c_search/slack", json={"slack_channel": "C0456EFGH"})
    marks = lambda: {c["conv"]: c["slack"] for c in client.get("/v1/chat").json()["conversations"]}  # noqa: E731
    assert marks() == {"c_general": True, "c_search": True}         # kept on the cached rows, not only answered

    mine = {"expected_org": api.org, "expected_sub": api.sub}
    stale = {**mine, "expected_sub": "usr_previous"}
    for method, path in (("DELETE", "slack"), ("GET", "slack"), ("POST", "slack/connect"),
                         ("PUT", "conversations/c_general/slack"), ("DELETE", "conversations/c_general/slack"),
                         ("POST", "slack/users/link"), ("DELETE", "slack/users/me")):
        response = client.request(method, f"/v1/chat/{path}", params=stale,
                                  json={"slack_channel": "C0987ZYXW"} if method == "PUT" else None)
        assert response.status_code == 409
    assert api.linked == {"c_general": "C0123ABCD", "c_search": "C0456EFGH"}
    assert marks() == {"c_general": True, "c_search": True}

    assert client.delete("/v1/chat/slack", params=mine).json() == {"disconnected": True}
    assert marks() == {"c_general": False, "c_search": False}       # disconnecting removed every link


class ProposalApi(FakeApi):
    """The server's request rows: every outside agent's proposal still waits on a person."""

    def request(self, request: str) -> dict:
        self.calls.append(("request", request))
        return {"request": {"id": request, "state": "submitted"}}


def test_uc84_a_channel_with_a_deleted_message_still_lists_its_library_proposals(monkeypatch):
    """F-fake-daemon-1: a deleted message's cached row keeps an empty ``message``, which is not JSON, and
    the proposals' read ran json_extract over it, so the whole read failed (500)."""
    agent = {"kind": "agent", "sub": "agt_planner"}
    card = {"t": "message", "seq": 1, "id": "c_search:1", "at": 1, "by": agent, "text": "Proposed: nightly fuzzing",
            "rule": {"proposal": "req_fuzz", "area": "library", "title": "Nightly fuzzing", "text": "Fuzz it.",
                     "proposed_by": "planner-bot"}}
    said = {"t": "message", "seq": 2, "id": "c_search:2", "at": 2, "by": ME, "text": "oops"}
    gone = {"t": "delete", "seq": 3, "at": 3, "by": ME, "target": 2}
    api = ProposalApi(convs={"c_search": []})
    signed_in(monkeypatch, api)
    synced(DB(), "c_search", [card, said, gone])
    client = TestClient(Starlette(routes=CHAT_ROUTES))

    for params in ({"conv": "c_search"}, {}):       # one channel, and every channel
        got = client.get("/v1/chat/proposals", params=params)
        assert got.status_code == 200, got.text
        assert [p["proposal"] for p in got.json()["proposals"]] == ["req_fuzz"]


def _title_reader(monkeypatch, sub):
    api = FakeApi(convs={"c_general": []})
    api.sub = sub
    monkeypatch.setattr(api, "library_pin", lambda: {"store": sub})
    monkeypatch.setattr(api, "work", lambda conv: {"finished": [{"session": "s", "plan": "doc_secret"}]},
                        raising=False)
    signed_in(monkeypatch, api)
    return api


def test_title_identity_foreign_local_share_needs_library_access(db, tmp_path, monkeypatch):
    from brindle.daemon import routes_chat
    from brindle.db import Agent, Workspace
    from brindle.pro import analysis_docs

    monkeypatch.setattr(routes_chat, "_plan_titles", {})

    def library(method, path, *, store=None):
        if store in (None, "usr_a"):
            return {"title": "Acquire Initech"}
        raise analysis_docs.Refused("not found", 404)

    monkeypatch.setattr(analysis_docs, "api", library)
    _title_reader(monkeypatch, "usr_a")
    params = {"conv": "c_general"}
    assert routes_chat.chat_work(db, params, {})["finished"][0]["plan_title"] == "Acquire Initech"
    ws = Workspace("ws", str(tmp_path), "work", "main", "main", None, str(tmp_path), None, "", 0)
    db.add_workspace(ws)
    db.add_agent(Agent("boss", ws.id, "supervisor", "native", None, "interactive", "idle", "", None, 0))
    db.conn.execute("INSERT INTO plans (id, root_id, rev, markdown, decisions, split, state, created_at, updated_at)"
                    " VALUES ('p', 'boss', 1, '# Private draft', '[]', '[]', 'open', 1, 1)")
    db.conn.execute("INSERT INTO plan_shares (plan_id, doc_id, owner, org_id) VALUES ('p', 'doc_secret', 'usr_a', ?)",
                    (ORG,))
    _title_reader(monkeypatch, "usr_b")
    assert routes_chat.chat_work(db, params, {})["finished"][0].get("plan_title") is None


def test_title_identity_switch_during_library_read_discards_result(db, monkeypatch):
    from brindle.daemon import routes_chat
    from brindle.pro import analysis_docs
    from brindle.service.errors import ServiceError

    monkeypatch.setattr(routes_chat, "_plan_titles", {})
    _title_reader(monkeypatch, "usr_a")

    def library(method, path, **kw):
        _title_reader(monkeypatch, "usr_b")
        return {"title": "Private draft"}

    monkeypatch.setattr(analysis_docs, "api", library)
    with pytest.raises(ServiceError):
        routes_chat.chat_work(db, {"conv": "c_general"}, {})
    assert not routes_chat._plan_titles


@pytest.mark.variant("A cached title skips the Library read and its cache-write ownership check")
def test_title_identity_switch_before_cache_hit_discards_work(db, monkeypatch):
    import time

    from brindle.daemon import routes_chat
    from brindle.service.errors import ServiceError

    api = _title_reader(monkeypatch, "usr_a")
    monkeypatch.setattr(routes_chat, "_plan_titles", {(ORG, api.sub, "doc_secret"): ("Private draft", time.monotonic())})
    work = api.work

    def switch(conv):
        _title_reader(monkeypatch, "usr_b")
        return work(conv)

    monkeypatch.setattr(api, "work", switch)
    with pytest.raises(ServiceError):
        routes_chat.chat_work(db, {"conv": "c_general"}, {})


def test_safe_proposals_preserve_branch_edits_on_slug_collision_and_replay(db, tmp_path, monkeypatch):
    import hashlib
    import json

    from brindle import chat_verbs, private_file
    from brindle.db import Agent, Workspace
    from brindle.pro import analysis_brief, session_log

    ws = Workspace("ws", str(tmp_path), "work", "main", "main", None, str(tmp_path), None, "", 0)
    db.add_workspace(ws)
    db.add_agent(Agent("boss", ws.id, "supervisor", "native", None, "interactive", "idle", "", None, 0))
    api = FakeApi(convs={"c_general": []})
    signed_in(monkeypatch, api)
    link_repo(db, monkeypatch, "c_general")
    session_log.note_offered(db, "boss", ORG, "c_general")
    folder = analysis_brief.docs_dir(ws.repo_root, ws.branch)

    def propose(title, key):
        body = {"what": "document", "title": title, "text": "Draft"}
        return chat_verbs.run(db, "boss", "team_propose", {"area": "library", "body": body, "idempotency_key": key})

    prefix = "a" * 60
    propose(prefix + " first", None)
    first, = folder.glob("*.md")
    first.write_text("Manual edit")
    propose(prefix + " second", None)
    assert first.read_text() == "Manual edit"
    second, = set(folder.glob("*.md")) - {first}
    assert "second" in second.read_text()

    # An ordinary title can occupy the filename formerly used as proof of a keyed replay.
    identity = json.dumps([api.org, api.sub, "document", K1]).encode()
    propose("plan-" + hashlib.sha256(identity).hexdigest()[:32], None)
    occupied, = set(folder.glob("*.md")) - {first, second}
    occupied.write_text("Existing plan")
    result = propose("Plan", K1)
    allocated, = set(folder.glob("*.md")) - {first, second, occupied}
    assert "Draft" in allocated.read_text()
    allocated.write_text("Reviewed")
    assert propose("Plan", K1) == result
    assert propose("Updated title", K1) == result
    assert set(folder.glob("*.md")) == {first, second, occupied, allocated}
    assert allocated.read_text() == "Reviewed"
    assert occupied.read_text() == "Existing plan"

    before = set(folder.glob("*.md"))
    replace = private_file.replace

    def fail_after_publication(src, dst):
        if set(folder.glob("*.md")) != before:
            raise OSError("disk full")
        replace(src, dst)

    with monkeypatch.context() as patch:
        patch.setattr(private_file, "replace", fail_after_publication)
        with pytest.raises(OSError):
            propose("Recovery", K2)
    published, = set(folder.glob("*.md")) - before
    private_file.write_text(published, "Edited before recovery")
    recovered = propose("Recovery", K2)
    assert published.name in recovered
    assert set(folder.glob("*.md")) == before | {published}
    assert published.read_text() == "Edited before recovery"


def test_z1_with_team_chat_off_no_chat_route_or_verb_is_reachable(db, tmp_path, monkeypatch):
    """Spec 5.15 and UC-92: once the server says Team chat is off, every chat route refuses with
    chat_off (the state route says it is off), and an offered session's seven verbs are gone."""
    import re

    from brindle import chat_verbs
    from brindle.db import Agent, Workspace
    from brindle.native.tools import Toolbox, chat_tools
    from brindle.pro import session_log

    conv = "c_general"
    ws = Workspace("ws", str(tmp_path), "work", "main", "main", None, str(tmp_path), None, "", 0)
    db.add_workspace(ws)
    db.add_agent(Agent("boss", ws.id, "supervisor", "native", None, "interactive", "idle", "", None, 0))
    link = signed_in(monkeypatch, FakeApi(convs={conv: []}))
    link_repo(db, monkeypatch, conv)
    session_log.note_offered(db, "boss", ORG, conv)
    assert chat_verbs.allowed(db, "boss") == "boss"             # on: the lead's verbs are offered

    asyncio.run(link.switched_off("chat_off"))
    client = TestClient(Starlette(routes=CHAT_ROUTES))
    assert client.get("/v1/chat").json()["on"] is False
    reached = []
    for route in CHAT_ROUTES:
        names = {"conv": conv, "root": "boss"}          # the cached channel and the offered session
        path = re.sub(r"\{(\w+)(:path)?\}", lambda m: names.get(m.group(1), "x1"), route.path)
        for method in sorted(route.methods - {"HEAD"}):
            if path == "/v1/chat" and method == "GET":
                continue
            got = client.request(method, path, json={})
            code = got.json().get("error", {}).get("code") if got.headers.get("content-type", "").startswith(
                "application/json") else None
            if (got.status_code, code) != (403, "chat_off"):
                reached.append((method, path, got.status_code, code))
    assert reached == [], reached
    assert Toolbox().add(*chat_tools("boss")).specs() == []
    for verb in chat_verbs.VERBS:
        with pytest.raises(chat_verbs.VerbError):
            chat_verbs.run(db, "boss", verb, {"area": "library", "query": "x", "id": "x"})


@pytest.mark.parametrize("verb, args, hook", [
    pytest.param("team_read", {"id": "chat:{conv}:1:1"}, "thread", marks=pytest.mark.variant(
        "a pending server reply must never be applied to the new account's cache")),
    pytest.param("team_read", {"id": "chat:{conv}:1"}, "window", marks=pytest.mark.variant(
        "a direct message lookup must discard the cached root if the account changes during the read")),
    pytest.param("team_list", {"area": "chat", "channel": "shared"}, "window", marks=pytest.mark.variant(
        "a switch while listing a named channel must discard its message page even if membership is unchanged")),
    pytest.param("team_list", {"area": "chat"}, "convs", marks=pytest.mark.variant(
        "An account switch during channel enumeration must discard the list even without a channel argument")),
    pytest.param("team_search", {"area": "chat", "query": "secret"}, "search", marks=pytest.mark.variant(
        "search must discard matches from the previous account even when both accounts share the channel")),
    pytest.param("team_post_message", {"channel": "shared", "kind": "update", "text": "hi"}, "convs",
                 marks=pytest.mark.variant("switching accounts during channel lookup must prevent the outbound post")),
    pytest.param("team_list", {"area": "chat"}, "allowed", marks=pytest.mark.variant(
        "a switch immediately after checking the offer must invalidate permission to enumerate channels")),
])
def test_verb_ownership_a_verb_never_answers_or_writes_for_another_account_that_took_the_cache(
        db, tmp_path, monkeypatch, verb, args, hook):
    """While account A's verb waits on the server or reads the cache, the account monitor clears A and
    bootstraps B in the same organization with the same channel. The verb is refused, A's page is not
    applied to B's cache, and nothing of either account's rows is returned."""
    from brindle import chat_verbs, plan_outbox
    from brindle.db import Agent, Workspace
    from brindle.pro import session_log

    conv = "c" * 32
    root = {"t": "message", "seq": 1, "id": f"{conv}:1", "at": 1, "by": ME, "text": "secret root"}
    reply = {"t": "message", "seq": 1, "id": f"{conv}:1:1", "root": 1, "at": 2, "by": ME, "text": "A secret reply"}
    api_a = ThreadApi(convs={conv: [root]})
    api_a.threads[(conv, 1)] = [reply]
    api_b = ThreadApi(convs={conv: [{**root, "by": {**ME, "sub": "usr_b"}, "text": "B root"}]})
    api_b.sub = "usr_b"
    ws = Workspace("ws", str(tmp_path), "work", "main", "main", None, str(tmp_path), None, "", 0)
    db.add_workspace(ws)
    db.add_agent(Agent("boss", ws.id, "supervisor", "native", None, "interactive", "idle", "", None, 0))
    signed_in(monkeypatch, api_a)
    synced(db, conv, [root])
    chat_cache.keep_conv(db, ORG, conv, {"conv": conv, "type": "channel", "name": "shared"})
    link_repo(db, monkeypatch, conv)
    session_log.note_offered(db, "boss", ORG, conv)

    def switch() -> None:
        chat_cache.forget_org(db, ORG)
        signed_in(monkeypatch, api_b)
        synced(db, conv, api_b.log[conv])
        chat_cache.keep_conv(db, ORG, conv, {"conv": conv, "type": "channel", "name": "shared"})
        if hook != "allowed":       # B never offered this session
            link_repo(db, monkeypatch, conv)
            session_log.note_offered(db, "boss", ORG, conv)

    def then_switch(read):
        def wrapped(*a, **kw):
            got = read(*a, **kw)
            switch()
            return got
        return wrapped

    if hook == "thread":
        monkeypatch.setattr(api_a, "thread", then_switch(api_a.thread))
    elif hook == "allowed":
        monkeypatch.setattr(chat_verbs, "allowed", then_switch(chat_verbs.allowed))
    else:
        monkeypatch.setattr(chat_cache, hook, then_switch(getattr(chat_cache, hook)))
    args = {k: v.format(conv=conv) if isinstance(v, str) else v for k, v in args.items()}

    with pytest.raises(chat_verbs.VerbError) as refused:
        chat_verbs.run(db, "boss", verb, args)
    assert "A secret reply" not in str(refused.value)
    assert chat_cache.messages(db, ORG, conv, thread=1) == []                           # not applied to B's cache
    for sub in (api_a.sub, api_b.sub):                                                  # nor queued for either
        assert plan_outbox.chat_rows(db, sub, f"{ORG}/{conv}") == []


@pytest.mark.parametrize("during, withdraw", [
    pytest.param("people", "private", marks=pytest.mark.variant("made private while the people search is out")),
    pytest.param("work", "unlinked", marks=pytest.mark.variant("its repository unlinked while Active work is read")),
    pytest.param("file", "private", marks=pytest.mark.variant(
        "made private after the approval was checked again, before the message naming the file is queued")),
    pytest.param("recheck", "private", marks=pytest.mark.variant(
        "made private after the approval was checked again, before the file itself is staged")),
    pytest.param("approval", "request", marks=pytest.mark.variant(
        "its work request goes while the owner decides on a file: the offer still stands, so only the mark tells")),
    pytest.param("people", "request", marks=pytest.mark.variant(
        "a session kept to its work request loses that request, though it is still offered")),
])
def test_verb_ownership_post_authority_withdrawn_while_the_verb_waits_queues_no_message(
        db, tmp_path, monkeypatch, during, withdraw):
    """The authority a post started with is checked again in the transaction that queues it: whatever the verb
    waited on in between (a server call, the owner's approval of a file), nothing goes out without it."""
    from brindle import agents, chat_verbs, permissions
    from brindle.daemon import routes_chat
    from brindle.pro import session_log

    conv = _verb_session(db, tmp_path, monkeypatch, [{"t": "message", "seq": 1, "id": "c:1", "at": 1, "by": ME,
                                                      "text": "a work request"}])
    (tmp_path / "plan.md").write_text("the plan\n")
    args = {"channel": conv, "kind": "update", "text": "hi", "thread": f"chat:{conv}:1"}
    if withdraw == "request":
        session_log.record_request(db, "boss", "req1", conv, ORG, "restricted", seq=1, sub="usr_me")
        permissions.set_session_preset("boss", "restricted")

    def withdrawn() -> None:
        if withdraw == "private":
            session_log.set_private(db, "boss", True)
        elif withdraw == "unlinked":
            chat_cache.keep_conv(db, ORG, conv, {"links": []})
        else:
            db.set_mark("boss", session_log.REQUEST_MARK, None)

    api = chat_link.active().api

    def people(name, where):
        if during == "people":
            withdrawn()
        return {"people": [{"handle": "bea", "sub": "usr_bea"}]}

    def work(where):
        withdrawn()
        return {"people": [{"sub": "usr_bea", "sessions": [{"session": "s1", "tag": "cache"}]}]}

    monkeypatch.setattr(api, "people", people, raising=False)
    monkeypatch.setattr(api, "work", work, raising=False)
    started = []
    monkeypatch.setattr(chat_verbs, "_background", started.append)
    monkeypatch.setattr(agents, "_hold_for_app",
                        lambda *a, **kw: (withdrawn() if during == "approval" else None) or "allow_once")
    note, recheck = routes_chat.masked_note, chat_verbs._still_allowed

    def staged_then_withdrawn(text, names):
        withdrawn()
        return note(text, names)

    def rechecked_then_withdrawn(*a):
        fresh = recheck(*a)
        withdrawn()
        return fresh

    if during in ("file", "recheck", "approval"):
        if during == "file":
            monkeypatch.setattr(routes_chat, "masked_note", staged_then_withdrawn)
        elif during == "recheck":
            monkeypatch.setattr(chat_verbs, "_still_allowed", rechecked_then_withdrawn)
        chat_verbs.run(db, "boss", "team_post_message", {**args, "files": ["plan.md"]})
        if during == "approval":        # the recheck itself refuses: the lead is told, nothing raises
            started[0]()
        else:
            with pytest.raises(chat_verbs.VerbError):
                started[0]()
    else:
        with pytest.raises(chat_verbs.VerbError):
            chat_verbs.run(db, "boss", "team_post_message", {**args, "to": ["bea.cache" if during == "work" else "bea"]})
    # A file staged before the withdrawal stays here, unsent: no message names it.
    tails = [r["tail"] for r in plan_outbox.chat_rows(db, "usr_me", f"{ORG}/{conv}")]
    assert tails == (["/files"] if during == "file" else [])


@pytest.mark.variant("The session GET must return its persisted chat tag before any rename")
def test_session_get_returns_the_tag_the_server_kept(db, tmp_path, monkeypatch):
    """F-settings-off-7: the session's chat tag is read back, so the sidebar shows it before a rename."""
    from brindle.db import Agent, Workspace
    from brindle.pro import session_log

    ws = Workspace("ws", str(tmp_path), "work", "main", "main", None, str(tmp_path), None, "", 0)
    db.add_workspace(ws)
    db.add_agent(Agent("boss", ws.id, "supervisor", "native", None, "interactive", "idle", "", None, 0))
    signed_in(monkeypatch, FakeApi(convs={}))
    session_log.set_tag(db, "boss", "cache2")

    client = TestClient(Starlette(routes=CHAT_ROUTES))
    assert client.get("/v1/chat/sessions/boss").json()["tag"] == "cache2"


@pytest.mark.parametrize("during_hold", [
    pytest.param("file_symlinked", marks=pytest.mark.variant("the file itself is replaced by a symlink")),
    pytest.param("parent_symlinked", marks=pytest.mark.variant("a parent folder is replaced by a symlink")),
    "session_private",
    pytest.param("org_denies", marks=pytest.mark.variant(
        "the session stays offered but a new organization deny overrides the owner's approval"))])
def test_attachment_approval_binds_to_the_validated_file_and_is_rechecked_before_dispatch(
        db, tmp_path, monkeypatch, during_hold):
    """Spec 5.16: the owner allows the file that was validated, not whatever the path names after the
    asynchronous wait; and the session and policy are checked again before anything is queued."""
    from test_chat_library import CONV, LibraryApi

    from brindle import agents, chat_verbs, permission_grants, plan_outbox
    from brindle.db import Agent, Workspace
    from brindle.pro import session_log
    from brindle.pro.team_policy import OrgControl

    signed_in(monkeypatch, LibraryApi(convs={CONV: []}))
    synced(db, CONV, [])
    worktree, outside = tmp_path / "wt", tmp_path / "outside"
    for folder in (worktree / "docs", outside):
        folder.mkdir(parents=True)
    (worktree / "docs" / "plan.md").write_bytes(b"the plan\n")
    (outside / "plan.md").write_bytes(b"not the plan\n")
    ws = Workspace("ws", str(worktree), "work", "main", "main", None, str(worktree), None, "", 0)
    db.add_workspace(ws)
    db.add_agent(Agent("boss", ws.id, "supervisor", "native", None, "interactive", "idle", "", None, 0))
    link_repo(db, monkeypatch, CONV)
    session_log.note_offered(db, "boss", ORG, CONV)
    started = []
    monkeypatch.setattr(chat_verbs, "_background", started.append)

    def owner_allows(*_a, **_kw):
        if during_hold == "file_symlinked":
            (worktree / "docs" / "plan.md").unlink()
            (worktree / "docs" / "plan.md").symlink_to(outside / "plan.md")
        elif during_hold == "parent_symlinked":
            (worktree / "docs").rename(worktree / "docs-old")
            (worktree / "docs").symlink_to(outside, target_is_directory=True)
        elif during_hold == "session_private":
            session_log.set_private(db, "boss", True)
        else:
            monkeypatch.setattr(permission_grants, "org_limits", lambda root: permission_grants.OrgLimits(
                False, controls=(OrgControl("deny", "no files from sessions", group="chat/attach-file"),)))
        return "allow_once"

    monkeypatch.setattr(agents, "_hold_for_app", owner_allows)
    chat_verbs.run(db, "boss", "team_post_message",
                   {"channel": CONV, "kind": "update", "text": "the plan", "files": ["docs/plan.md"]})
    started[0]()
    rows = plan_outbox.chat_rows(db, "usr_me", f"{ORG}/{CONV}")
    staged = [Path(r["body"]["path"]).read_bytes() for r in rows if r["kind"] == "file"]
    if during_hold in ("session_private", "org_denies"):
        assert rows == []
        assert db.pending_count("boss") == 1  # keep the failure for the lead even without a live pane
    else:
        assert staged == [b"the plan\n"]            # what was validated, never the file the symlink names


@pytest.mark.parametrize("case", [
    pytest.param("restricted", marks=pytest.mark.variant("a restricted session asks once per use")),
    pytest.param("preset_gone", marks=pytest.mark.variant("the mandatory preset entry is gone from the store")),
    pytest.param("preset_removed_during_ask",
                 marks=pytest.mark.variant("the mandatory preset is removed while the owner decides"))])
def test_attachment_preset_session_policy_rules_a_saved_allow(db, tmp_path, monkeypatch, case):
    """A saved exact Allow for this channel and file, written from an ordinary session, never uploads for a
    session under the restricted preset unasked: it is held, the owner's answer posts that once (an Allow
    always learns no rule) and the next use asks again. A mandatory preset gone, at the call or during the
    ask, posts nothing."""
    from test_chat_library import CONV, LibraryApi

    from brindle import agents, chat_verbs, permissions, plan_outbox
    from brindle.db import Agent, Workspace
    from brindle.pro import session_log

    request = {"t": "message", "seq": 1, "id": f"{CONV}:1", "at": 1, "by": ME, "text": "a work request"}
    signed_in(monkeypatch, LibraryApi(convs={CONV: [request]}))
    synced(db, CONV, [request])
    worktree = tmp_path / "wt"
    (worktree / "docs").mkdir(parents=True)
    (worktree / "docs" / "plan.md").write_text("the plan\n")
    ws = Workspace("ws", str(worktree), "work", "main", "main", None, str(worktree), None, "", 0)
    db.add_workspace(ws)
    db.add_agent(Agent("boss", ws.id, "supervisor", "native", None, "interactive", "idle", "", None, 0))
    link_repo(db, monkeypatch, CONV)
    session_log.note_offered(db, "boss", ORG, CONV)
    session_log.record_request(db, "boss", "req1", CONV, ORG, "restricted", seq=1, sub="usr_me")
    if case != "preset_gone":
        permissions.set_session_preset("boss", "restricted")
    where = json.dumps({"path": "docs/plan.md", "repo": os.path.realpath(worktree)}, sort_keys=True)
    permissions.add_rule("other", f"{permissions.ATTACH_FILE}:{CONV}:plan.md:{where}", "allow")   # "Allow always" before
    rules = len(permissions.load_store().rules)
    started, held = [], []
    monkeypatch.setattr(chat_verbs, "_background", started.append)

    def owner_answers(*_a, **_kw):
        held.append(1)
        if case == "preset_removed_during_ask":
            with permissions.editing() as store:
                store.session_presets.pop("boss")
        return "allow_always"

    def staged() -> int:
        return len([r for r in plan_outbox.chat_rows(db, "usr_me", f"{ORG}/{CONV}") if r["kind"] == "file"])

    monkeypatch.setattr(agents, "_hold_for_app", owner_answers)
    args = {"channel": CONV, "kind": "update", "text": "the plan", "files": ["docs/plan.md"],
            "thread": f"chat:{CONV}:1"}              # the one thread a restricted lead may post in
    if case == "preset_gone":
        with pytest.raises(chat_verbs.VerbError):
            chat_verbs.run(db, "boss", "team_post_message", args)
        assert started == [] and staged() == 0
        return
    chat_verbs.run(db, "boss", "team_post_message", args)
    assert len(started) == 1 and staged() == 0       # asked, nothing uploaded yet
    started.pop()()
    assert held == [1] and staged() == (0 if case == "preset_removed_during_ask" else 1)
    assert db.pending_count("boss") == int(case == "preset_removed_during_ask")
    assert len(permissions.load_store().rules) == rules        # the once-only approval learned nothing
    if case == "restricted":
        chat_verbs.run(db, "boss", "team_post_message", args)  # the saved Allow still doesn't settle the next use
        assert len(started) == 1 and staged() == 1


@pytest.mark.parametrize("case", [
    pytest.param("other_path", marks=pytest.mark.variant("a file of that name at another path in the repository")),
    pytest.param("other_repo", marks=pytest.mark.variant("the same path in another repository")),
    pytest.param("name_rule", marks=pytest.mark.variant("an earlier Allow always spelled by channel and name")),
    pytest.param("name_deny", marks=pytest.mark.variant("a deny spelled by channel and name still refuses")),
    "saved_glob"])
def test_attachment_allow_always_binds_to_the_repository_and_path(db, tmp_path, monkeypatch, case):
    """P2-16: an "Allow always" for a file covers that channel, repository and path only. A file of the
    same name at another path or in another repository is asked again, an earlier rule that named only
    the channel and file name, or a saved action covering every file of the channel, settles nothing
    unasked, and a deny spelled by name still refuses."""
    from test_chat_library import CONV, LibraryApi

    from brindle import agents, chat_verbs, permissions, plan_outbox
    from brindle.db import Agent, Workspace
    from brindle.pro import session_log

    signed_in(monkeypatch, LibraryApi(convs={CONV: []}))
    synced(db, CONV, [])
    link_repo(db, monkeypatch, CONV)
    for lead, repo in (("boss", "repo"), ("boss2", "other-repo")):
        worktree = tmp_path / f"wt-{lead}"
        for folder in ("docs", "notes"):
            (worktree / folder).mkdir(parents=True)
            (worktree / folder / "plan.md").write_text(f"{folder} plan\n")
        (tmp_path / repo).mkdir()
        db.add_workspace(Workspace(f"ws-{lead}", str(tmp_path / repo), "work", "main", "main", None, str(worktree),
                                   None, "", 0))
        db.add_agent(Agent(lead, f"ws-{lead}", "supervisor", "native", None, "interactive", "idle", "", None, 0))
        session_log.note_offered(db, lead, ORG, CONV)
    started, asked = [], []
    monkeypatch.setattr(chat_verbs, "_background", started.append)
    monkeypatch.setattr(agents, "_hold_for_app", lambda *a, **kw: asked.append(a[2]) or "allow_always")

    def post(lead: str, path: str) -> None:
        chat_verbs.run(db, lead, "team_post_message",
                       {"channel": CONV, "kind": "update", "text": path, "files": [path]})

    def staged() -> int:
        return len([r for r in plan_outbox.chat_rows(db, "usr_me", f"{ORG}/{CONV}") if r["kind"] == "file"])

    name_pattern = f"{permissions.ATTACH_FILE}:{CONV}:plan.md"
    if case == "name_deny":
        permissions.add_rule("other", name_pattern, "deny")
        with pytest.raises(chat_verbs.VerbError):
            post("boss", "docs/plan.md")
        assert started == [] and staged() == 0
        return
    seeded = case in ("name_rule", "saved_glob")
    if case == "name_rule":
        permissions.add_rule("other", name_pattern, "allow")
    elif case == "saved_glob":
        with permissions.editing() as store:
            store.saved.append(permissions.SavedAction("sa-glob", "other", f"{permissions.ATTACH_FILE}:{CONV}:*",
                                                       "allow", scope="general"))
    else:
        post("boss", "docs/plan.md")
        started.pop()()                         # the owner allows docs/plan.md always
        assert staged() == 1
        post("boss", "docs/plan.md")            # that same file now goes unasked
        assert started == [] and staged() == 2
    post(*{"other_path": ("boss", "notes/plan.md"), "other_repo": ("boss2", "docs/plan.md")}.get(
        case, ("boss", "docs/plan.md")))
    assert len(started) == 1                    # asked again: nothing uploaded unasked
    assert staged() == (0 if seeded else 2)


@pytest.mark.parametrize("target", [
    pytest.param(".git", marks=pytest.mark.variant("a target inside the worktree that validation refuses")),
    pytest.param("../outside", marks=pytest.mark.variant("a folder outside the worktree"))])
def test_attachment_approval_refuses_a_parent_swapped_for_a_symlink_just_before_the_file_is_opened(
        db, tmp_path, monkeypatch, target):
    """The reviewer's case: validation passed, then a parent becomes a link to a protected or outside
    folder. The open walks folder by folder and refuses; nothing is asked, uploaded or queued."""
    from test_chat_library import CONV, LibraryApi

    from brindle import agents, attachments, chat_verbs, plan_outbox
    from brindle.db import Agent, Workspace
    from brindle.pro import session_log

    signed_in(monkeypatch, LibraryApi(convs={CONV: []}))
    synced(db, CONV, [])
    worktree = tmp_path / "wt"
    for folder in (worktree / "docs", worktree / ".git", tmp_path / "outside"):
        folder.mkdir(parents=True)
    for folder in (worktree / "docs", worktree / ".git", tmp_path / "outside"):
        (folder / "config").write_text(f"{folder.name} config\n")
    ws = Workspace("ws", str(worktree), "work", "main", "main", None, str(worktree), None, "", 0)
    db.add_workspace(ws)
    db.add_agent(Agent("boss", ws.id, "supervisor", "native", None, "interactive", "idle", "", None, 0))
    link_repo(db, monkeypatch, CONV)
    session_log.note_offered(db, "boss", ORG, CONV)
    started, asked = [], []
    monkeypatch.setattr(chat_verbs, "_background", started.append)
    monkeypatch.setattr(agents, "_hold_for_app", lambda *a, **kw: asked.append(a) or "allow_once")
    opener = attachments._open_file

    def swapped_then_open(path):
        (worktree / "docs").rename(worktree / "docs-old")
        (worktree / "docs").symlink_to((worktree / target).resolve(), target_is_directory=True)
        return opener(path)

    monkeypatch.setattr(attachments, "_open_file", swapped_then_open)
    with pytest.raises(chat_verbs.VerbError):
        chat_verbs.run(db, "boss", "team_post_message",
                       {"channel": CONV, "kind": "update", "text": "cfg", "files": ["docs/config"]})
    assert started == [] and asked == []
    assert plan_outbox.chat_rows(db, "usr_me", f"{ORG}/{CONV}") == []


def _verb_session(db, tmp_path, monkeypatch, events, thread=(), cached=None):
    """An offered lead 'boss' in channel ``#shared``: the server holds ``events`` (and, for root 1, ``thread``),
    this machine's cache ``cached`` (default: all of them)."""
    from brindle.db import Agent, Workspace
    from brindle.pro import session_log

    conv = "c" * 32
    ws = Workspace("ws", str(tmp_path), "work", "main", "main", None, str(tmp_path), None, "", 0)
    db.add_workspace(ws)
    db.add_agent(Agent("boss", ws.id, "supervisor", "native", None, "interactive", "idle", "", None, 0))
    api = ThreadApi(convs={conv: list(events)})
    api.threads[(conv, 1)] = list(thread)
    signed_in(monkeypatch, api)
    synced(db, conv, events if cached is None else cached)
    chat_cache.keep_conv(db, ORG, conv, {"conv": conv, "type": "channel", "name": "shared"})
    link_repo(db, monkeypatch, conv)
    session_log.note_offered(db, "boss", ORG, conv)
    return conv


BEA = {"kind": "person", "sub": "usr_bea", "handle": "bea"}


@pytest.mark.parametrize(("filters", "found"), [
    ({"sender": "usr_bea"}, [(None, 3)]),           # another sender's message only, by sub
    ({"sender": "@bea"}, [(None, 3)]),              # or by the handle a result line shows
    ({"after": 300}, [(None, 3)]),
    ({"after": "1970-01-01T00:06:40+00:00"}, []),   # an ISO time is read as that instant (400 s)
    ({"after": "1970-01-01T00:05:00.500Z"}, []),    # half a second past 300: not the message at 300
    ({"before": "1970-01-01T00:05:00.500Z", "thread": "none"}, [(None, 3), (None, 2), (None, 1)]),   # but it is
    ({"before": 200}, [(None, 1)]),
    ({"thread": "only", "sender": "usr_bea"}, []),  # a reply of a thread, but not by that sender: out of range
    ({"thread": "only"}, [(1, 1)]),
    ({"thread": "none", "before": 300}, [(None, 2), (None, 1)]),
])
@pytest.mark.variant("each exposed filter must reach the cache search: a dropped one returns another sender's hit")
def test_verb_selection_chat_search_honors_the_filters_it_exposes(db, tmp_path, monkeypatch, filters, found):
    from brindle import chat_verbs

    events = [{"t": "message", "seq": s, "id": f"c:{s}", "at": s * 100, "by": BEA if s == 3 else ME,
               "text": f"warm {s}"} for s in (1, 2, 3)]
    events.append({"t": "message", "seq": 4, "id": "c:4", "at": 400, "by": {**BEA, "sub": "usr_gone", "handle": "gone"},
                   "text": "warm"})
    conv = _verb_session(db, tmp_path, monkeypatch, events)
    db.conn.execute("UPDATE chat_messages SET message='', deleted=1 WHERE org=? AND conv=? AND seq=4", (ORG, conv))
    chat_cache.apply_thread(db, ORG, conv, 1, {"replies": [
        {"t": "message", "seq": 1, "id": "c:1:1", "at": 250, "by": ME, "text": "warm reply"}]})

    text = chat_verbs.run(db, "boss", "team_search", {"area": "chat", "query": "warm", **filters})

    got = [line.split()[0] for line in text.splitlines() if line.startswith("chat:")]
    assert got == [f"chat:{conv}:{r}:{s}" if r else f"chat:{conv}:{s}" for r, s in found]


@pytest.mark.parametrize("filters", [{"thread": "sideways"}, {"after": "last tuesday"}, {"before": "-5"},
                                     {"cursor": "next"}])
@pytest.mark.variant("each unusable filter is refused, not silently dropped")
def test_verb_selection_chat_search_refuses_a_filter_it_cannot_apply(db, tmp_path, monkeypatch, filters):
    from brindle import chat_verbs

    conv = _verb_session(db, tmp_path, monkeypatch, [])
    assert conv
    with pytest.raises(chat_verbs.VerbError):
        chat_verbs.run(db, "boss", "team_search", {"area": "chat", "query": "warm", **filters})


@pytest.mark.parametrize(("ident", "around", "gone", "lines"), [
    ("chat:{c}:2", 0, (2,), []),            # expired: the next message (3) is not it
    ("chat:{c}:4", 0, (), []),              # a thread pointer, not a message: not the message after it
    ("chat:{c}:2", 1, (2,), []),            # a missing target is not shown as the context around it
    ("chat:{c}:2", 1, (), [1, 2, 3]),       # a target that is there comes with its context
    ("chat:{c}:3", 1, (2,), [3]),           # and context is only what lies within the range
    ("chat:{c}:1:2", 0, (), []),            # a reply that is on neither side: not the reply after it
    ("chat:{c}:1:3", 0, (), ["1", "1:3"]),  # a reply, with its root
    ("chat:{c}:1:3", 0, (1,), ["1:3"]),     # its root never reached this copy: the next message is not its head
])
@pytest.mark.variant("an expired, non-message or missing target is reported, never replaced by a neighbouring row")
def test_verb_selection_read_returns_only_the_requested_item(db, tmp_path, monkeypatch, ident, around, gone, lines):
    from brindle import chat_verbs

    events = [{"t": "message", "seq": s, "id": f"c:{s}", "at": s, "by": ME, "text": f"m{s}"} for s in (1, 2, 3, 5)]
    events.insert(3, {"t": "thread", "seq": 4, "at": 4, "by": ME, "root": 1, "thread_seq": 3})
    replies = [{"t": "message", "seq": s, "id": f"c:1:{s}", "root": 1, "at": 9, "by": ME, "text": f"r{s}"}
               for s in (1, 3)]
    conv = _verb_session(db, tmp_path, monkeypatch, events, thread=replies)
    for seq in gone:                    # what the cache no longer holds
        db.conn.execute("DELETE FROM chat_messages WHERE org=? AND conv=? AND thread=0 AND seq=?", (ORG, conv, seq))

    text = chat_verbs.run(db, "boss", "team_read", {"id": ident.format(c=conv), "around": around})

    assert [t.split()[0] for t in text.splitlines() if t.startswith("chat:")] == [f"chat:{conv}:{x}" for x in lines]


@pytest.mark.variant("a thread longer than one server page: team_read of a reply past it answered not found")
def test_verb_read_finds_a_reply_past_the_first_page_of_a_long_thread(db, tmp_path, monkeypatch):
    from brindle import chat_verbs

    events = [{"t": "message", "seq": 1, "id": "c:1", "at": 1, "by": ME, "text": "m1"}]
    replies = [{"t": "message", "seq": s, "id": f"c:1:{s}", "root": 1, "at": s, "by": ME, "text": f"r{s}"}
               for s in range(1, 1151)]
    conv = _verb_session(db, tmp_path, monkeypatch, events, thread=replies)

    text = chat_verbs.run(db, "boss", "team_read", {"id": f"chat:{conv}:1:1050"})

    assert [t.split()[0] for t in text.splitlines() if t.startswith("chat:")] == [f"chat:{conv}:1",
                                                                                  f"chat:{conv}:1:1050"]
    assert chat_cache.thread_head(db, ORG, conv, 1) == 1100     # stop on the page containing the reply


@pytest.mark.parametrize(("switched", "sent", "base"), [
    (None, 1, 2),
    pytest.param("account", 1, 1, marks=pytest.mark.variant(
        "another account signs in while the GET is out: its answer is refused after the Library gave it")),
    pytest.param("relogin", 1, 1, marks=pytest.mark.variant(
        "the same person signs in again while the GET is out: only the sign-in generation tells")),
    pytest.param("before", 0, 1, marks=pytest.mark.variant(
        "the store already holds another account's sign-in: nothing may be sent with it")),
])
def test_library_receipt_moves_only_with_an_answer_the_agent_was_given(
        db, tmp_path, monkeypatch, switched, sent, base):
    """team_read of a Library doc is sent for the link's own sign-in, and what it pins for the session's next
    draft (save_draft's base version) is a version the agent received: a refused read leaves the last one."""
    from types import SimpleNamespace

    from brindle import chat_verbs, knowledge
    from brindle.pro import analysis_docs, auth, license
    from brindle.pro.analysis_brief import DOC_ITEM

    _verb_session(db, tmp_path, monkeypatch, [])
    link = chat_link.active()
    old, new = link.api, ThreadApi(convs={})
    new.sub = "usr_new"
    generation = ["first"]
    calls: list[tuple] = []
    store = SimpleNamespace(load=lambda: {"refresh_token": "r", "access_token": "t", "access_expires_at": 2e12,
                                          "entitlement": "new" if switched == "before" else "old"})

    def call(method, path, form=None, **kw):
        calls.append((method, form))
        if method == "GET" and switched == "account":
            chat_cache.forget_org(db, ORG)
            signed_in(monkeypatch, new)
        elif method == "GET" and switched == "relogin":
            generation[0] = "second"
        return 200, {"version": 2, "files": [{"name": "d1.md", "md": "version two"}]}

    client = SimpleNamespace(base="https://pro.example", call=call)
    monkeypatch.setattr(analysis_docs, "_session", lambda *a, **kw: (client, store))
    monkeypatch.setattr(analysis_docs, "require_entitlement", lambda store=None: None)
    monkeypatch.setattr(auth, "signin_generation", lambda marker=None: generation[0])
    monkeypatch.setattr(license, "verify", lambda token, **kw: SimpleNamespace(
        org_id=ORG, sub=new.sub if token == "new" else old.sub))
    real = chat_link.ChatApi(ORG, device=lambda: "d1")
    real.pinned_sub, real.pinned_signin = old.sub, "first"
    monkeypatch.setattr(old, "library_pin", real.library_pin)
    knowledge.record_receipt(db, "boss", [(DOC_ITEM, "d1", "1")])

    if switched is None:
        assert "version two" in chat_verbs.run(db, "boss", "team_read", {"id": "library:d1"})
    else:
        with pytest.raises(chat_verbs.VerbError):
            chat_verbs.run(db, "boss", "team_read", {"id": "library:d1"})
    assert [method for method, _ in calls] == ["GET"] * sent

    analysis_docs.save_draft(db, db.get_agent("boss"), "work", "d1", [{"name": "d1.md", "md": "edited"}])
    assert calls[-1][0] == "PUT" and calls[-1][1]["base_version"] == base
