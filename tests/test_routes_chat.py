"""The daemon's Team chat routes for the app (card c1; docs/design/team-chat/spec.md, section 5.6)."""

from __future__ import annotations

import asyncio
import errno
import json
import os
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx2 as httpx
import pytest
from starlette.applications import Starlette
from starlette.testclient import TestClient
from test_chat_link import ORG, FakeApi, FakeTransport

from brindle import chat_cache, plan_outbox
from brindle.daemon.routes_chat import CHAT_ROUTES
from brindle.db import DB
from brindle.pro import chat_link
from brindle.pro.auth import TransportError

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


@pytest.mark.variant("saved messages and search answer while a slow server request fills its pool")
def test_saved_messages_do_not_wait_on_the_server(db, monkeypatch):
    from brindle import spawn
    from brindle.daemon import routes_chat

    conv = "c_general"
    first = {"t": "message", "seq": 1, "id": "c_general:1", "at": 1, "by": ME, "text": "saved"}
    api = ThreadApi(convs={conv: [first]})
    signed_in(monkeypatch, api)
    synced(db, conv, [first])

    async def read():
        loop = asyncio.get_running_loop()
        loop.set_default_executor(ThreadPoolExecutor(max_workers=1))
        entered, release = asyncio.Event(), threading.Event()

        def members(conv, plan=None):
            loop.call_soon_threadsafe(entered.set)
            release.wait()
            assert spawn.current() is deadline
            return {"members": []}

        monkeypatch.setattr(api, "members", members)
        app = Starlette(routes=CHAT_ROUTES)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://daemon") as client:
            base = f"/v1/chat/conversations/{conv}"
            with spawn.deadline(5) as deadline:
                server = asyncio.create_task(client.get(f"{base}/members", params={"plan": "doc"}))
            try:
                await asyncio.wait_for(entered.wait(), 2)
                saved = await asyncio.wait_for(client.get(f"{base}/messages"), 2)
                assert [m["text"] for m in saved.json()["messages"]] == ["saved"]
                found = await asyncio.wait_for(client.get("/v1/chat/search", params={"q": "saved"}), 2)
                assert [hit["seq"] for hit in found.json()["hits"]] == [1]
                assert not server.done()
            finally:
                release.set()
                await server
            assert server.result().status_code == 200

    with ThreadPoolExecutor(max_workers=1) as pool:      # the members read above takes all of it
        monkeypatch.setattr(routes_chat, "_server_pool", pool)
        asyncio.run(read())


@pytest.mark.parametrize("during_refresh", [
    pytest.param("nothing", marks=pytest.mark.variant("Two opens of a saved thread must share one server check")),
    pytest.param("offline", marks=pytest.mark.variant("A failed refresh keeps the saved replies, says so once, and recovers")),
    pytest.param("partial", marks=pytest.mark.variant("A first open cut off between pages must keep what arrived as stale")),
    pytest.param("removed", marks=pytest.mark.variant(
    "A refresh refusal must withdraw access to the saved thread for subsequent opens")),
    pytest.param("new_reply", marks=pytest.mark.variant(
        "A conversation update during a refresh must fetch a reply the first server answer missed"))])
def test_cached_thread_opens_while_one_refresh_checks_the_server(db, monkeypatch, during_refresh):
    from brindle import bus
    from brindle.daemon import routes_chat

    conv = "c_general"
    first = {"t": "message", "seq": 1, "id": "c_general:1", "at": 1, "by": ME, "text": "root"}
    saved = {**first, "id": "c_general:1:1", "root": 1, "text": "saved reply"}
    fresh = {**saved, "id": "c_general:1:2", "seq": 2, "text": "new reply"}
    api = ThreadApi(convs={conv: [first]})
    link = signed_in(monkeypatch, api)
    synced(db, conv, [first])
    cold = during_refresh == "partial"
    if not cold:
        chat_cache.apply_thread(db, ORG, conv, 1, {"replies": [saved]})
    api.threads[conv, 1] = [saved] if during_refresh in ("new_reply", "offline") else [saved, fresh]

    async def read():
        loop = asyncio.get_running_loop()
        link._loop = loop
        entered, changed, release = asyncio.Event(), asyncio.Event(), threading.Event()
        thread, publish = api.thread, bus.publish
        offline = cold or during_refresh == "offline"
        changes = []

        def held(ident, root, after, limit):
            response = thread(ident, root, after, 1 if cold else limit)
            if cold and not after:
                return response  # The first reply is cached before the second page blocks.
            loop.call_soon_threadsafe(entered.set)
            release.wait()
            if during_refresh == "removed":
                raise chat_link.ChatError(403, "not_a_member")
            if offline:
                raise OSError("offline")
            return response

        def announced(db, kind, **payload):
            published = publish(db, kind, **payload)
            if kind == "chat.changed" and (payload.get("root") == 1 or payload.get("removed")):
                changes.append(payload)
                loop.call_soon_threadsafe(changed.set)
            return published

        monkeypatch.setattr(api, "thread", held)
        monkeypatch.setattr(bus, "publish", announced)
        app = Starlette(routes=CHAT_ROUTES)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://daemon") as client:
            path = f"/v1/chat/conversations/{conv}/threads/1"
            opened = asyncio.create_task(client.get(path))
            try:
                await asyncio.wait_for(entered.wait(), 2)
                first_page = await asyncio.wait_for(client.get(path) if cold else asyncio.shield(opened), 2)
                if during_refresh == "new_reply":
                    api.threads[conv, 1].append(fresh)
                    synced(db, conv, [{"t": "thread", "seq": 2, "at": 2, "by": ME, "root": 1, "thread_seq": 2}])
                second_page = await asyncio.wait_for(client.get(path), 2)
                if cold:
                    assert not opened.done()
                for page in (first_page, second_page):
                    assert [m["text"] for m in page.json()["messages"]] == ["saved reply"]
                if during_refresh == "removed":
                    # A page fetched before the refusal is applied right after it. Neither wait yields, so
                    # nothing the refusal leaves for the link's loop has run by then.
                    asked = link._epoch_of(conv)
                    late = {"events": [first], "head": 1}
                    release.set()
                    pool.submit(lambda: None).result()
                    link._pool.submit(lambda: link._apply(DB(), conv, asked, late)).result()
                    assert chat_cache.messages(db, ORG, conv) == []
                    for saved_read in (path, f"/v1/chat/conversations/{conv}/messages"):
                        assert (await client.get(saved_read)).status_code == 403
                    assert (await client.get("/v1/chat")).json()["conversations"] == []
                    assert (await client.get("/v1/chat/search", params={"q": "root"})).json()["hits"] == []
                    assert chat_cache.messages(db, ORG, conv, thread=1) == []
            finally:
                release.set()
                await opened
            if cold:
                assert opened.result().json()["stale"]
                assert len(changes) == 1
                offline = False
                assert (await client.get(path)).json()["stale"]
                await asyncio.wrap_future(pool.submit(lambda: None))
                assert len(changes) == 2
                return
            if offline:
                # Drain the single worker after each open, including when no event is expected.
                for fail_next, stale, count in [(True, True, 1), (False, True, 1), (False, False, 2)]:
                    await asyncio.wrap_future(pool.submit(lambda: None))
                    assert len(changes) == count
                    offline = fail_next
                    assert (await client.get(path)).json()["stale"] is stale
                await asyncio.wrap_future(pool.submit(lambda: None))
                assert len(changes) == 2
                return
            await asyncio.wait_for(changed.wait(), 2)
            if during_refresh == "removed":
                assert (await client.get(path)).status_code == 403

    with ThreadPoolExecutor(max_workers=1 if cold or during_refresh in ("offline", "removed") else 2) as pool:
        monkeypatch.setattr(routes_chat, "_server_pool", pool, raising=False)
        asyncio.run(read())
    if during_refresh == "offline":
        return
    expected = [] if during_refresh == "removed" else ["saved reply", "new reply"]
    assert [m["message"]["text"] for m in chat_cache.messages(db, ORG, conv, thread=1)] == expected
    if cold:
        return
    assert [c for c in api.calls if c[0] == "thread"] == [("thread", conv, 1, 1)] * (
        2 if during_refresh == "new_reply" else 1)


@pytest.mark.parametrize("membership", [
    pytest.param("created", marks=pytest.mark.variant("A channel just made here opens without asking the server again")),
    pytest.param("starting", marks=pytest.mark.variant(
    "A restarted link must confirm membership before reading a previous link's cached replies")),
    pytest.param("offline", marks=pytest.mark.variant(
        "A failed bootstrap must leave earlier cached replies private and report a connecting state"))])
def test_cached_thread_checks_membership_before_the_first_bootstrap(db, monkeypatch, membership):
    from brindle.daemon import routes_chat

    conv = "c_general"
    first = {"t": "message", "seq": 1, "id": "c_general:1", "at": 1, "by": ME, "text": "root"}
    api = ThreadApi(convs={conv: [first]})
    signed_in(monkeypatch, api)
    synced(db, conv, [first])
    reply = {**first, "id": "c_general:1:1", "root": 1, "text": "saved reply"}
    chat_cache.apply_thread(db, ORG, conv, 1, {"replies": [reply]})
    link = chat_link.ChatLink(api, FakeTransport())
    monkeypatch.setattr(chat_link, "_active", link)
    api.calls.clear()
    if membership == "created":
        link.created.add(conv)
    if membership == "offline":
        def unavailable():
            raise OSError("offline")

        monkeypatch.setattr(api, "bootstrap", unavailable)

    client = TestClient(Starlette(routes=CHAT_ROUTES))
    with ThreadPoolExecutor(max_workers=1) as pool:
        monkeypatch.setattr(routes_chat, "_server_pool", pool)
        page = client.get(f"/v1/chat/conversations/{conv}/threads/1")
    if membership == "offline":
        assert page.status_code == 503 and page.json()["error"]["code"] == "chat_connecting"
    else:
        assert page.status_code == 200 and [m["text"] for m in page.json()["messages"]] == ["saved reply"]
        assert (("bootstrap",) in api.calls) == (membership == "starting")


def test_threads_opened_together_after_a_restart_share_one_bootstrap(db, monkeypatch):
    conv = "c_general"
    first = {"t": "message", "seq": 1, "id": "c_general:1", "at": 1, "by": ME, "text": "root"}
    api = ThreadApi(convs={conv: [first]})
    signed_in(monkeypatch, api)
    synced(db, conv, [first])
    reply = {**first, "id": "c_general:1:1", "root": 1, "text": "saved reply"}
    chat_cache.apply_thread(db, ORG, conv, 1, {"replies": [reply]})
    monkeypatch.setattr(chat_link, "_active", chat_link.ChatLink(api, FakeTransport()))
    api.calls.clear()
    bootstrap, release = api.bootstrap, threading.Event()

    async def read():
        loop = asyncio.get_running_loop()
        loop.set_default_executor(ThreadPoolExecutor(max_workers=2))
        entered = asyncio.Event()

        def held():
            loop.call_soon_threadsafe(entered.set)
            release.wait()
            return bootstrap()

        monkeypatch.setattr(api, "bootstrap", held)
        app = Starlette(routes=CHAT_ROUTES)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://daemon") as client:
            base = f"/v1/chat/conversations/{conv}"
            opens = [asyncio.create_task(client.get(f"{base}/threads/1")) for _ in range(3)]
            try:
                await asyncio.wait_for(entered.wait(), 2)
                for _ in range(3):      # past the opens' own first reads
                    saved = await asyncio.wait_for(client.get(f"{base}/messages"), 2)
                assert [m["text"] for m in saved.json()["messages"]] == ["root"]
            finally:
                release.set()
                pages = await asyncio.gather(*opens)
        assert [page.json()["messages"][0]["text"] for page in pages] == ["saved reply"] * 3

    asyncio.run(read())
    assert api.calls.count(("bootstrap",)) == 1


@pytest.mark.variant("a removed member must not read saved replies in the moment before they are deleted")
def test_cached_thread_refuses_a_removed_member_before_the_cache_is_purged(db, monkeypatch):
    conv = "c_general"
    api = ThreadApi(convs={conv: []})
    link = signed_in(monkeypatch, api)
    reply = {"seq": 1, "id": "c_general:1:1", "root": 1, "at": 1, "by": ME, "text": "private reply"}
    chat_cache.apply_thread(db, ORG, conv, 1, {"replies": [reply]})
    link._moved_on(conv)

    client = TestClient(Starlette(routes=CHAT_ROUTES))
    page = client.get(f"/v1/chat/conversations/{conv}/threads/1")
    assert page.status_code == 403
    assert page.json()["error"]["code"] == "not_a_member"


def test_cached_thread_hides_expired_replies(db, monkeypatch):
    conv = "c_general"
    first = {"t": "message", "seq": 1, "id": "c_general:1", "at": 1, "by": ME, "text": "root"}
    api = ThreadApi(convs={conv: [first]})
    signed_in(monkeypatch, api)
    synced(db, conv, [first])
    reply = {**first, "id": "c_general:1:1", "root": 1, "text": "expired reply"}
    chat_cache.apply_thread(db, ORG, conv, 1, {"replies": [reply]})
    chat_cache.set_person(db, ORG, "retention_days", 1)

    client = TestClient(Starlette(routes=CHAT_ROUTES))
    page = client.get(f"/v1/chat/conversations/{conv}/threads/1")
    assert page.status_code == 200 and page.json()["messages"] == []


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
        chat_verbs._queue(ctx, row, K1, "/requests", {"title": "t", "text": "hello"}, "request")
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
        ("DELETE", "/sessions/boss/log", None),
        ("POST", "/requests/r1/act", {"action": "reject"}),
        ("POST", f"/outbox/{K1}/send", {}),
        ("DELETE", f"/outbox/{K1}", None),
    ):
        reply = client.request(method, f"/v1/chat{path}", params=stale, json=body)
        assert reply.status_code == 409 and reply.json()["error"]["code"] == "account_changed", path
    assert chat_cache.conv_row(db, ORG, "c_general") == before
    assert chat_cache.person(db, ORG, "me") == profile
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
    signed_in(monkeypatch, api)
    db = DB()
    stale = {"expected_org": api.org, "expected_sub": "usr_previous"}
    channel = {**stale, "conv": "c_general"}
    for route, params, body in (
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
    pytest.param("sign_out_during_read", "chat_off", marks=pytest.mark.variant(
        "Signing out while the file is read must leave no copy, though the channel is still cached")),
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


def test_ask_else_copies_the_sender_request_once_without_a_local_session(monkeypatch):
    first = {"t": "message", "seq": 1, "id": "c_general:1", "at": 1, "by": ME, "text": "original"}
    api = ThreadApi(convs={"c_general": [first]})
    signed_in(monkeypatch, api)
    api.members = lambda conv: {"members": [{"sub": "usr_jon"}]}
    original = {"request": "original", "state": "submitted", "from": {"sub": api.sub}, "to": {"sub": "usr_sam"},
                "title": "Export docs", "text": "Cover CSV.", "about": {"repo": "github.com/team/project", "session": "local"}}
    api.request = lambda request: {"request": original}
    delivered = []
    db = DB()

    def send(conv, tail, body):
        delivered.append(body)
        plan_outbox.refuse_chat(db.conn, f"{ORG}/{conv}")
        return {"request": {"request": "replacement"}}

    api.outbox_send = send
    synced(db, "c_general", [first])
    client = TestClient(Starlette(routes=CHAT_ROUTES))
    path = "/v1/chat/conversations/c_general/ask-teammate"
    body = {"request": "original", "to": "usr_jon", "client_id": K1}
    assert client.post(path, json=body).json()["state"] == "sent"
    assert client.post(path, json=body).json()["state"] == "sent"
    assert delivered == [{"idempotency_key": K1, "to": {"sub": "usr_jon"}, "title": original["title"],
                          "text": original["text"], "about": {"repo": "github.com/team/project"}}]
    original["from"] = {"sub": "someone-else"}
    assert client.post(path, json={**body, "client_id": K2}).status_code == 403
    assert len(delivered) == 1


def test_ask_else_distinguishes_queued_refusal_and_checks_plan_eligibility(monkeypatch):
    first = {"t": "message", "seq": 1, "id": "c_general:1", "at": 1, "by": ME, "text": "original"}
    api = ThreadApi(convs={"c_general": [first]})
    signed_in(monkeypatch, api)
    eligible = False

    def members(conv, plan=None):
        return {"members": [{"sub": "usr_jon", "can_take_plan": eligible}]}

    api.members = members
    api.request = lambda _id: {"request": {
        "request": "original", "state": "submitted", "from": {"sub": api.sub}, "to": {"sub": "usr_sam"},
        "title": "Export docs", "about": {"plan": "doc_plan"}, "offer": "plan",
    }}
    db = DB()
    synced(db, "c_general", [first])
    client = TestClient(Starlette(routes=CHAT_ROUTES))
    path = "/v1/chat/conversations/c_general/ask-teammate"
    body = {"request": "original", "to": "usr_jon", "client_id": K1}
    doc = f"{ORG}/c_general"
    assert client.post(path, json=body).json()["error"]["code"] == "replacement_refused"
    assert plan_outbox.chat_row_in_doc(db, api.sub, doc, K1) is None

    eligible = True

    def offline(*args):
        raise chat_link.ChatError(503, "unavailable")

    api.outbox_send = offline
    assert client.post(path, json=body).status_code == 202
    plan_outbox.refuse_chat(db.conn, doc)
    assert client.post(path, json=body).status_code == 202
    assert plan_outbox.chat_row_in_doc(db, api.sub, doc, K1)["state"] == "waiting"

    def refuse(_tail, _payload):
        raise chat_link.ChatError(403, "no_plan_access")

    plan_outbox.deliver_chat(db, api.sub, doc, refuse)
    response = client.post(path, json=body)
    assert response.json()["error"]["code"] == "replacement_refused"
    assert plan_outbox.chat_row_in_doc(db, api.sub, doc, K1) is None


def test_ask_resend_keeps_refused_request_until_recipient_returns_or_request_is_discarded(monkeypatch):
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

    def offline_delivery(*args):
        raise chat_link.ChatError(503, "unavailable")

    api.outbox_send = offline_delivery
    db = DB()
    synced(db, "c_general", [first])
    client = TestClient(Starlette(routes=CHAT_ROUTES))
    channel = "/v1/chat/conversations/c_general"
    ask = {"client_id": K1, "to": "usr_jon", "doc": "doc_plan", "title": "Billing plan", "text": "Details"}
    queued = client.post(f"{channel}/ask-teammate", json=ask)
    assert queued.status_code == 202
    assert queued.json() == {"client_id": K1, "conv": "c_general", "state": "waiting"}
    doc = f"{ORG}/c_general"
    assert plan_outbox.chat_row_in_doc(db, api.sub, doc, K1)["body"] == {
        "to": {"sub": "usr_jon"}, "title": "Billing plan", "text": "Details",
        "about": {"plan": "doc_plan"}, "offer": "plan",
    }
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

    def offline_delivery(*args):
        raise chat_link.ChatError(503, "unavailable")

    api.outbox_send = offline_delivery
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


def test_plan_member_eligibility_is_scoped_to_the_requested_plan(monkeypatch):
    api = FakeApi(convs={"c_general": []})
    signed_in(monkeypatch, api)
    api.members = chat_link.ChatApi.members.__get__(api)

    def read(method, path):
        if path.endswith("?plan=doc_plan"):
            return {"members": [
                {"sub": "usr_jon", "can_open_plan": True, "can_take_plan": False, "can_take_part": True},
                {"sub": "usr_kai", "can_open_plan": True, "can_take_plan": True, "can_take_part": False},
                {"sub": "usr_ana"},
            ]}
        if path.endswith("?plan=doc_private"):
            raise chat_link.ChatError(404, "not_found")
        return {"members": [{"sub": "usr_jon", "added_by": "usr_kai"}]}

    api._call = read
    client = TestClient(Starlette(routes=CHAT_ROUTES))
    path = "/v1/chat/conversations/c_general/members"
    members = {m["sub"]: m for m in client.get(path, params={"plan": "doc_plan"}).json()["members"]}
    assert members["usr_jon"]["can_open_plan"] is True and members["usr_jon"]["can_take_plan"] is False
    assert members["usr_kai"]["can_take_plan"] is True
    assert members["usr_jon"]["can_take_part"] is True and members["usr_kai"]["can_take_part"] is False
    assert "can_open_plan" not in members["usr_ana"] and "can_take_plan" not in members["usr_ana"]
    assert "can_take_part" not in members["usr_ana"]
    private = client.get(path, params={"plan": "doc_private"})
    assert (private.status_code, private.json()["error"]["code"]) == (404, "not_found")
    ordinary, = client.get(path).json()["members"]
    assert ordinary["sub"] == "usr_jon" and "can_take_plan" not in ordinary
    assert "can_take_part" not in ordinary
    assert ordinary["added_by"] == "usr_kai"


@pytest.mark.parametrize("status,code", [
    (403, "no_plan_access"),
    pytest.param(422, "invalid_request", marks=pytest.mark.variant("A synchronous non-access refusal keeps its own status and does not appear queued")),
    pytest.param(202, None, marks=pytest.mark.variant("An older row or a held delivery lock leaves the offer for the link")),
])
def test_ask_passes_on_plan_offer_refusal(db, monkeypatch, status, code):
    api = FakeApi(convs={"c_general": []})
    signed_in(monkeypatch, api)
    api.members = lambda conv: {"members": [{"sub": "usr_jon"}]}
    allowed = False

    def send(conv, tail, body):
        assert tail == "/requests" and body["about"] == {"plan": "doc_plan"}
        assert body["offer"] == "plan"
        if not allowed:
            raise chat_link.ChatError(status, code)
        return {"request": {"request": "r_1"}}

    api.outbox_send = send
    client = TestClient(Starlette(routes=CHAT_ROUTES))
    path = "/v1/chat/conversations/c_general/ask-teammate"
    body = {
        "client_id": K1, "to": "usr_jon", "doc": "doc_plan", "title": "Billing plan",
    }
    if status == 202:
        doc = f"{api.org}/c_general"
        delivered = []

        def deliver(conv, tail, item):
            delivered.append(item["idempotency_key"])
            return {}

        api.outbox_send = deliver
        plan_outbox.queue_chat(db, api.sub, doc, (K2, "/messages", {"text": "already waiting"}))
        reply = client.post(path, json=body)
        assert (reply.status_code, reply.json()["state"], delivered) == (202, "waiting", [])
        asyncio.run(chat_link.active().drain_outbox())
        assert delivered == [K2, K1]
        # A delivery can still own the lock after its last pending row was settled.
        with plan_outbox.chat_delivery_lock(db, api.sub, doc):
            reply = client.post(path, json={**body, "client_id": "another-offer"})
            assert (reply.status_code, reply.json()["state"], delivered) == (202, "waiting", [K2, K1])
        asyncio.run(chat_link.active().drain_outbox())
        assert delivered == [K2, K1, "another-offer"]
        return
    reply = client.post(path, json=body)
    assert (reply.status_code, reply.json()["error"]["code"]) == (status, code)
    allowed = True
    sent = client.post(path, json=body)
    assert (sent.status_code, sent.json()["state"]) == (200, "sent")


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
    changes = ((channel, edit, "edit", 1), (thread, delete, "delete", 2))
    # Waiting, then refused: either way the page says the old text is not the last word.
    for page, response, operation, seq in changes:
        assert client.get(page).json()["pending"] == [{**response.json(), "operation": operation, "seq": seq}]

    plan_outbox.refuse_chat(db.conn, f"{ORG}/c_general")
    for page, response, operation, seq in changes:
        assert client.get(page).json()["pending"] == [
            {**response.json(), "state": "refused", "code": "forbidden", "operation": operation, "seq": seq}
        ]

    resent = client.post(f"/v1/chat/outbox/{edit.json()['client_id']}/send", json={})
    assert resent.status_code == 202 and resent.json() == edit.json()
    assert client.delete(f"/v1/chat/outbox/{delete.json()['client_id']}").is_success
    assert client.get(channel).json()["pending"] == [{**edit.json(), "operation": "edit", "seq": 1}]
    assert client.get(thread).json()["pending"] == []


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


def test_what_was_unsent_before_removal_stays_in_its_accounts_inbox_until_discarded(monkeypatch):
    from brindle.service import inbox

    link = signed_in(monkeypatch, FakeApi(convs={"c_general": [], "c_other": []}))
    db = DB()
    client = TestClient(Starlette(routes=CHAT_ROUTES))
    assert client.post("/v1/chat/conversations/c_other/messages", json={"client_id": K2, "text": "other words"}).is_success
    sent = client.post("/v1/chat/conversations/c_general/messages", json={"client_id": K1, "text": "kept words"})
    assert sent.status_code == 202
    account = [ME["sub"]]
    monkeypatch.setattr(inbox, "_my_identity", lambda *_: (account[0], None))

    def unsent() -> list:
        return [(i.request_id, i.excerpt, i.chat.conv) for i in inbox.items(db, None) if i.kind == "chat_unsent"]

    assert unsent() == []       # still in the conversation, which shows it
    chat_cache.forget_conv(db, ORG, "c_general")
    assert unsent() == [(K1, "kept words", "c_general")]
    account[0] = "another-account"
    assert unsent() == []
    account[0] = ME["sub"]
    assert client.delete(f"/v1/chat/outbox/{K1}", params={"conv": "c_general"}).is_success
    assert unsent() == []
    # Team chat switched off lists the rest, and they can still be discarded.
    asyncio.run(link.switched_off("chat_off"))
    assert unsent() == [(K2, "other words", "c_other")]
    assert client.delete(f"/v1/chat/outbox/{K2}", params={"conv": "c_other"}).is_success
    assert unsent() == []


def test_a_search_that_fails_is_not_an_empty_answer():
    from types import SimpleNamespace

    conn = DB().conn

    def execute(sql, args=()):
        if "MATCH" in sql:
            raise sqlite3.OperationalError("database is locked")
        return conn.execute(sql, args)

    with pytest.raises(sqlite3.OperationalError):
        chat_cache.search(SimpleNamespace(conn=SimpleNamespace(execute=execute)), ORG, "word")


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
    assert [row["client_id"] for row in client.get(path).json()["pending"]] == [K1]
    assert [p["client_id"] for p in client.get(other).json()["pending"]] == [K1]
    asyncio.run(link.drain_outbox())
    assert len(api.log["c_general"]) == len(api.log["c_general2"]) == 1
    assert [row["client_id"] for row in client.get(path).json()["pending"]] == [K1]
    assert [row["client_id"] for row in client.get(other).json()["pending"]] == [K1]


def test_c1_a_posted_message_shows_once_a_reply_is_in_its_thread_and_search_finds_only_synced(monkeypatch):
    class SendingThreadApi(ThreadApi):
        def outbox_send(self, conv, tail, body):
            return {}

    first = {"t": "message", "seq": 1, "id": "c_general:1", "at": 1, "by": ME, "text": "the cache is warm",
             "client_id": K1}      # the server echoes the key to the message's sender
    api = SendingThreadApi(convs={"c_general": [first]})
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

    asyncio.run(chat_link.active().drain_outbox())
    page = client.get("/v1/chat/conversations/c_general/messages").json()
    assert [(p["client_id"], p["text"]) for p in page["pending"]] == [(K1, "the cache is warm")]
    assert page["messages"] == []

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

    db.conn.execute("DELETE FROM chat_messages WHERE org=? AND conv=? AND thread=0 AND seq=1", (ORG, "c_general"))
    page = client.get("/v1/chat/conversations/c_general/messages").json()
    assert page["messages"] == [] and [row["client_id"] for row in page["pending"]] == [K2]

    # Sent, then deleted from another device before this one read the page again: it does not come back as waiting.
    asyncio.run(chat_link.active().drain_outbox())
    synced(db, "c_general", [{**first, "seq": 3, "id": "c_general:3", "text": "warm but unsent", "client_id": K2},
                             {"t": "delete", "seq": 4, "at": 4, "by": ME, "target": 3}])
    assert client.get("/v1/chat/conversations/c_general/messages").json()["pending"] == []


@pytest.mark.variant("a race: a message between the outbox and the cache was in neither, and vanished for a moment")
def test_chat_reliability_cache_handoff_uses_one_page_snapshot(monkeypatch):
    class SendingThreadApi(ThreadApi):
        def outbox_send(self, conv, tail, body):
            return {}

    event = {"t": "message", "seq": 1, "id": "c_general:1", "at": 1, "by": ME,
             "text": "handoff", "client_id": K1}
    api = SendingThreadApi(convs={"c_general": [event]})
    signed_in(monkeypatch, api)
    db = DB()
    client = TestClient(Starlette(routes=CHAT_ROUTES))
    path = "/v1/chat/conversations/c_general/messages"
    assert client.post(path, json={"text": "handoff", "client_id": K1}).status_code == 202

    original = plan_outbox.chat_rows
    handed_off = False

    def cache_between_outbox_reads(read_db, owner, doc):
        nonlocal handed_off
        rows = original(read_db, owner, doc)
        if not handed_off:
            handed_off = True
            writer = DB(read_db.path)
            writer.conn.execute("UPDATE plan_outbox SET state='sent', sent_at=?, payload=? "
                                "WHERE owner=? AND doc=? AND client_id=?",
                                (plan_outbox.time.time(), json.dumps({"text": "handoff"}), owner, doc, K1))
            synced(writer, "c_general", [event])
            writer.conn.close()
        return rows

    monkeypatch.setattr(plan_outbox, "chat_rows", cache_between_outbox_reads)
    page = client.get(path).json()
    assert page["messages"] == []
    assert [(row["client_id"], row["text"]) for row in page["pending"]] == [(K1, "handoff")]

    page = client.get(path).json()
    assert [message["text"] for message in page["messages"]] == ["handoff"]
    assert page["pending"] == []
    assert plan_outbox.chat_row_in_doc(db, api.sub, f"{api.org}/c_general", K1)["body"] == {}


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


class SearchApi(ThreadApi):
    """Member search walks newest roots first and resolves sender handles at lookup time."""

    hits: list[str] | None = None
    error: Exception | None = None
    cursor_error: Exception | None = None
    roster: tuple[dict, ...] = ()

    def member_roster(self, conv: str) -> dict:
        return {"members": list(self.roster)}

    def search(self, args: dict) -> dict:
        from datetime import date

        self.calls.append(("search", args))
        if self.error:
            raise self.error
        if args.get("cursor") and self.cursor_error:
            raise self.cursor_error
        day = 86400
        epoch = date(1970, 1, 1)
        low = (date.fromisoformat(args["after"]) - epoch).days * day
        high = ((date.fromisoformat(args["before"]) - epoch).days + 1) * day if "before" in args else float("inf")
        if "before" in args and not 0 < high - low <= 91 * day:
            raise chat_link.ChatError(422, "invalid_request")
        if self.hits is not None:
            hits = [{"id": ident, "at": 250} for ident in self.hits]
        else:
            hits = []
            sender = next((p["sub"] for p in self.roster if p["handle"] == args.get("sender")), None)
            for conv in [args["channel"]] if "channel" in args else self.log:
                for root in reversed(self.log[conv]):
                    if root["at"] < low:
                        break
                    if root["at"] > high:
                        continue
                    for row in [root, *self.threads.get((conv, root["seq"]), [])]:
                        if (low <= row["at"] <= high and args["query"] in row["text"]
                                and ("sender" not in args or row["by"]["sub"] == sender)):
                            hits.append({"id": f"chat:{row['id']}", "at": row["at"]})
        start = int(args.get("cursor", 0))
        end = start + args["limit"]
        return {"hits": hits[start:end], "more": end < len(hits),
                "cursor": str(end) if end < len(hits) else None}


@pytest.mark.variant("over HTTP: without server=1 the reply stays unfound, and a post ranked first must not use up a limit of one")
def test_search_finds_unopened_thread(monkeypatch):
    conv = "c" * 32
    api = SearchApi(convs={conv: [{"t": "message", "seq": 1, "id": f"{conv}:1", "at": 100, "by": ME, "text": "root"}]})
    api.threads[(conv, 1)] = [{"t": "message", "seq": 1, "id": f"{conv}:1:1", "at": 250, "by": BEA,
                               "text": "warm reply"}]
    api.hits = [f"chat:{conv}:1", f"chat:{conv}:1:1"]        # a post ranked ahead of the reply
    signed_in(monkeypatch, api)
    synced(DB(), conv, api.log[conv])
    client = TestClient(Starlette(routes=CHAT_ROUTES))
    asked = {"q": "warm", "thread": "only", "limit": 1}

    assert client.get("/v1/chat/search", params=asked).json() == {"hits": [], "source": "device"}
    got = client.get("/v1/chat/search", params={**asked, "server": "1"}).json()
    assert got["source"] == "server"
    assert [(h["root"], h["seq"], h["by"]["sub"]) for h in got["hits"]] == [(1, 1, "usr_bea")]


@pytest.mark.variant("Root dates, handle ownership, paging bounds and incomplete loads independently hide replies")
@pytest.mark.parametrize("case", ["older-root", "renamed-sender", "all-channels-sender", "uncached-sender", "left-channel-sender",
                                  "unverified-sender",
                                  "next-page", "thread-cap", "capped-next-page", "before-thread-cap", "after-thread-cap",
                                  "page-cap", "refused-cursor", "partial-thread"])
def test_search_discovery_covers_unopened_replies(monkeypatch, case):
    from brindle.daemon.routes_chat import chat_search

    conv, day = "c" * 32, 86400
    root_at, reply_at = 100 * day, 107 * day
    roots = list(range(1, 7)) if case.endswith("thread-cap") else list(range(1, 6)) if case == "capped-next-page" else [21] if case == "refused-cursor" else [1]
    api = SearchApi(convs={conv: [
        {"t": "message", "seq": seq, "id": f"{conv}:{seq}", "at": root_at, "by": BEA,
         "text": "root"} for seq in roots
    ]})
    for root in roots:
        api.threads[conv, root] = [
            {"t": "message", "seq": 1, "id": f"{conv}:{root}:1", "at": reply_at, "by": BEA, "text": "warm"},
            {"t": "message", "seq": 2, "id": f"{conv}:{root}:2", "at": reply_at + 1, "by": ME, "text": "warm"},
        ]
    params = {"q": "warm", "server": "1", "conv": conv, "before": str(reply_at + 1), "thread": "only"}
    expected, source = roots, "server"
    if case == "older-root":
        params["after"] = str(reply_at)
    if case in ("renamed-sender", "all-channels-sender", "unverified-sender"):
        api.roster = ({"sub": ME["sub"], "handle": "bea"},)
        if case != "unverified-sender":
            api.roster += ({"sub": BEA["sub"], "handle": "beatrice"},)
        params["sender"] = BEA["sub"]
        params["before"] = str(reply_at + 2)
    if case == "unverified-sender":     # the old handle's new owner wrote nothing that matches
        api.threads[conv, 1][1]["text"] = "other"
    people = [] if case == "all-channels-sender" else [{"sub": BEA["sub"], "handle": "beatrice"}]
    if case in ("uncached-sender", "left-channel-sender"):      # newer threads would fill the budget
        api.roster = ({"sub": BEA["sub"], "handle": "beatrice", "former": True},)
        params.update(sender=BEA["sub"], before=str(reply_at + 2))
        api.log[conv] = [{"t": "message", "seq": seq, "id": f"{conv}:{seq}", "at": root_at, "text": "root",
                          "by": BEA if case == "left-channel-sender" and seq == 1 else ME} for seq in range(1, 8)]
        for root in range(2, 8):
            api.threads[conv, root] = [{"t": "message", "seq": 1, "id": f"{conv}:{root}:1", "at": reply_at, "by": ME,
                                        "text": "warm"}]
    if case in ("all-channels-sender", "uncached-sender", "left-channel-sender"):
        del params["conv"]
    if case in ("next-page", "page-cap", "refused-cursor", "renamed-sender", "all-channels-sender"):
        count = 21 if case in ("next-page", "refused-cursor") else 100
        api.log[conv].extend({"t": "message", "seq": seq, "id": f"{conv}:{seq}", "at": root_at,
                              "by": ME, "text": "warm"} for seq in range(1, count + 1) if seq not in roots)
        api.log[conv].sort(key=lambda row: row["seq"])
    if case == "refused-cursor":
        api.cursor_error = chat_link.ChatError(422, "invalid_cursor")
        source = "device"
    if case == "page-cap":
        expected, source = [], "device"
    if case == "thread-cap":
        expected, source = roots[1:], "device"
    if case == "capped-next-page":      # the first page ends inside the oldest thread; its last match is on the next
        api.threads[conv, 1] = [
            {"t": "message", "seq": seq, "id": f"{conv}:1:{seq}", "at": reply_at, "by": BEA,
             "text": "warm" if seq <= 20 or seq == 250 else "other"} for seq in range(1, 251)]
        params["limit"] = "100"
    if case in ("before-thread-cap", "after-thread-cap"):
        params["after"] = str(reply_at)
        outside = reply_at + 1 if case == "before-thread-cap" else reply_at - 1
        for root in roots[1:]:
            for reply in api.threads[conv, root]:
                reply["at"] = outside
        expected = [1]
    if case == "partial-thread":
        fetch = api.thread

        def incomplete(conv, root, after, limit):
            page = fetch(conv, root, after, limit)
            return {**page, "replies": page["replies"][1:]}

        monkeypatch.setattr(api, "thread", incomplete)
        expected, source = [], "device"

    signed_in(monkeypatch, api)
    monkeypatch.setattr(api, "members", api.member_roster)
    monkeypatch.setattr(api, "people", lambda q: {"people": people}, raising=False)
    db = DB()
    synced(db, conv, api.log[conv])
    got = chat_search(db, params, {})
    assert got["source"] == source
    if case == "capped-next-page":
        assert (1, 250) in [(h["root"], h["seq"]) for h in got["hits"]]
        return
    assert sorted((h["root"], h["seq"]) for h in got["hits"]) == [(root, 1) for root in expected]


@pytest.mark.variant("a sweep that runs while a thread is being read must win over the page")
def test_search_does_not_bring_back_a_reply_swept_while_its_thread_was_read(monkeypatch):
    import time

    conv, now = "c" * 32, int(time.time())
    api = SearchApi(convs={conv: [{"t": "message", "seq": 1, "id": f"{conv}:1", "at": now, "by": ME, "text": "root"}]})
    api.threads[conv, 1] = [{"t": "message", "seq": seq, "id": f"{conv}:1:{seq}", "at": at, "by": BEA,
                             "text": "warm" if seq in (1, 121) else "other"}
                            for seq, at in [*((n, now - 40 * 86400) for n in range(1, 121)), (121, now)]]
    signed_in(monkeypatch, api)
    db = DB()
    synced(db, conv, api.log[conv])
    fetch, begin, due = api.thread, DB.tx, []

    def read_first(ident, root, after, limit):
        if not after:
            due.append(True)
        return fetch(ident, root, after, limit)

    def swept_before(self):     # the daily sweep and its new policy, once, just before the first page is written
        if due:
            due.clear()
            chat_cache.set_person(db, ORG, "retention_days", 30)
            chat_cache.apply_retention(db, ORG, 30, now)
        return begin(self)

    monkeypatch.setattr(DB, "tx", swept_before)
    monkeypatch.setattr(api, "thread", read_first)
    got = TestClient(Starlette(routes=CHAT_ROUTES)).get("/v1/chat/search", params={"q": "warm", "server": "1"}).json()
    assert [(h["root"], h["seq"]) for h in got["hits"]] == [(1, 121)]      # a first page all expired is read past


@pytest.mark.parametrize("status, roots", [
    pytest.param(403, [None, 2], id="thread-refused", marks=pytest.mark.variant(
        "a refusal of one thread still lets search load the next thread")),
    pytest.param(429, [None], id="rate-limited", marks=pytest.mark.variant(
        "a rate limit stops the remaining reads after server search succeeded")),
    pytest.param(None, [None], id="loader-raised", marks=pytest.mark.variant(
        "an exception escaping the loader still allows a response from the cache")),
])
def test_search_answers_device_hits_after_thread_read_failure(monkeypatch, status, roots):
    conv = "c" * 32
    api = SearchApi(convs={conv: [
        {"t": "message", "seq": seq, "id": f"{conv}:{seq}", "at": 100, "by": ME,
         "text": "warm post" if seq == 1 else "root"} for seq in (1, 2)
    ]})
    api.threads[(conv, 2)] = [
        {"t": "message", "seq": 1, "id": f"{conv}:2:1", "at": 250, "by": BEA, "text": "warm reply"}
    ]
    api.hits = [f"chat:{conv}:1:1", f"chat:{conv}:2:1"]
    link = signed_in(monkeypatch, api)
    synced(DB(), conv, api.log[conv])
    thread = api.thread

    def read_thread(ident, root, after, limit):
        if root == 1:
            raise chat_link.ChatError(status, "thread_unavailable")
        return thread(ident, root, after, limit)

    def unavailable(ident):
        raise OSError("could not check membership")

    if status is None:
        monkeypatch.setattr(link, "still_member", unavailable)
    else:
        monkeypatch.setattr(api, "thread", read_thread)
    client = TestClient(Starlette(routes=CHAT_ROUTES))

    got = client.get("/v1/chat/search", params={"q": "warm", "server": "1"})
    assert got.status_code == 200
    assert got.json()["source"] == "device"
    assert {hit["root"] for hit in got.json()["hits"]} == set(roots)


@pytest.mark.variant("the first lookup fails, and a bound past the calendar must not fail before it is asked")
def test_search_answers_the_device_hits_when_the_server_cannot_be_reached(monkeypatch):
    api = SearchApi(convs={"c_general": []})
    api.error = OSError("offline")
    signed_in(monkeypatch, api)
    synced(DB(), "c_general", [{"t": "message", "seq": 1, "id": "c_general:1", "at": 100, "by": ME, "text": "warm"}])
    client = TestClient(Starlette(routes=CHAT_ROUTES))

    # A bound past any calendar date is one the cache search takes.
    got = client.get("/v1/chat/search", params={"q": "warm", "server": "1", "before": 10**12})
    assert got.status_code == 200
    assert any(call[0] == "search" for call in api.calls)
    assert (got.json()["source"], [h["seq"] for h in got.json()["hits"]]) == ("device", [1])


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


@pytest.mark.variant("a read begun before a rename and a link must not undo either when it arrives after them")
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


class ThreadsApi(FakeApi):
    """A followed thread with no new reply."""

    def threads(self) -> dict:
        return {"threads": [{"conv": "c_general", "conv_name": "general", "root": 4, "excerpt": "quiet", "replies": 0,
                             "last_reply_at": None}]}


def test_followed_threads_are_listed_with_the_quiet_ones(monkeypatch):
    signed_in(monkeypatch, ThreadsApi(convs={"c_general": []}))
    client = TestClient(Starlette(routes=CHAT_ROUTES))

    assert [t["root"] for t in client.get("/v1/chat/threads").json()["threads"]] == [4]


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


def test_c1_each_checkout_is_listed_with_its_chat_address_and_an_unread_one_is_left_out(db, tmp_path, monkeypatch):
    """UC-70's suggestion is per root Git address: two checkouts of one repository, cloned by https and by
    ssh, answer the same address; a checkout with no remote has none, and says so; one git can't read (not a
    repository, or gone) is not known to have none and is not listed."""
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
    (tmp_path / "broken").mkdir()
    (tmp_path / "broken" / ".git").write_text("not a repository")
    for name in ("broken", "gone"):
        root = str(tmp_path / name)
        db.add_workspace(Workspace(name, root, name, "main", "main", None, root, None, "", 0))
    signed_in(monkeypatch, FakeApi(convs={"c_general": []}))
    client = TestClient(Starlette(routes=CHAT_ROUTES))

    got = client.get("/v1/chat/repos").json()["repos"]
    assert sorted((Path(r["repo_root"]).name, r["address"]) for r in got) == [
        ("https", "github.com/acme/search"), ("local", None), ("ssh", "github.com/acme/search")]

    # The same checkouts are read to say which one a channel's link is: none of them may fail that.
    assert chat_cache.keep_conv(db, ORG, "c_general", {"links": ["github.com/acme/search"]})
    [conv] = client.get("/v1/chat").json()["conversations"]
    assert Path(conv["links"][0]["repo_root"]).name in ("https", "ssh")


@pytest.mark.variant("No link yet and signed out take the same lines: only why_off tells them apart")
def test_chat_state_does_not_say_signed_out_before_the_monitor_has_looked(db, monkeypatch):
    from brindle.daemon import routes_chat

    monitor = chat_link.AccountLink(account=lambda: None)
    monkeypatch.setattr(chat_link, "_monitor", monitor)
    monkeypatch.setattr(chat_link, "_active", None)

    def state():
        got = routes_chat.chat_state(db, {}, {})
        return got["on"], got.get("why_off")

    assert state() == (False, None)
    asyncio.run(monitor._switch(None))
    assert state() == (False, "signed_out")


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


@pytest.mark.variant("your own messages and edits from another computer marked a read conversation unread")
def test_c2_unread_messages_counts_what_someone_else_said_and_did_not_take_back(db, monkeypatch):
    api = MarksApi(convs={"d_jon": []})
    signed_in(monkeypatch, api)
    jon = {"kind": "person", "sub": "usr_jon"}
    client = TestClient(Starlette(routes=CHAT_ROUTES))

    def row() -> dict:
        return client.get("/v1/chat").json()["conversations"][0]

    # Jon's message, my answer from another computer, and Jon's edit of his: one message is for me.
    synced(db, "d_jon", [{"t": "message", "seq": 1, "id": "d_jon:1", "at": 1, "by": jon, "text": "hi"},
                         {"t": "message", "seq": 2, "id": "d_jon:2", "at": 2, "by": ME, "text": "yes"},
                         {"t": "edit", "seq": 3, "at": 3, "by": jon, "target": 1}])
    assert row()["unread_messages"] == 1
    assert row()["unread"] is True
    synced(db, "d_jon", [{"t": "delete", "seq": 4, "at": 4, "by": jon, "target": 1}])
    assert row()["unread_messages"] == 0

    client.put("/v1/chat/conversations/d_jon/read", json={"seq": 4}).raise_for_status()
    # The same account's message from another device must leave the read conversation clear.
    synced(db, "d_jon", [{"t": "message", "seq": 5, "id": "d_jon:5", "at": 5, "by": ME, "text": "mine"}])
    assert row()["unread"] is False
    synced(db, "d_jon", [{"t": "thread", "seq": 6, "at": 6, "by": ME, "root": 5, "thread_seq": 1}])
    assert row()["unread"] is False
    for seq, kind in [(7, "edit"), (8, "delete")]:
        synced(db, "d_jon", [{"t": kind, "seq": seq, "at": seq, "by": ME, "target": 2}])
        assert row()["unread"] is False
    synced(db, "d_jon", [{"t": "thread", "seq": 9, "at": 9, "by": jon, "root": 5, "thread_seq": 2}])
    assert row()["unread"] is True

    client.put("/v1/chat/conversations/d_jon/read", json={"seq": 9}).raise_for_status()
    chat_cache.set_person(db, api.org, "features", ["reactions"])
    incoming = {"t": "message", "seq": 10, "at": 10, "by": jon, "text": "new while the link is down"}
    api.log["d_jon"].append(incoming)
    chat_cache.note_head(db, api.org, "d_jon", incoming["seq"])
    pending = row()
    assert (pending["behind"], pending["unread"], pending["unread_messages"]) == (True, True, 0)


@pytest.mark.parametrize(("rule", "unread"), [
    pytest.param({"suggestion": "sg_1", "repo": "github.com/acme/search"}, False,
                 marks=pytest.mark.variant("a card the page no longer shows left its channel unread for good")),
    pytest.param({"proposal": "wr_2", "area": "learnings"}, True,
                 marks=pytest.mark.variant("an outside agent's proposal, still shown, must not go quiet with those cards")),
])
def test_c2_a_suggestion_card_leaves_a_channel_unread_and_a_proposal_does(db, monkeypatch, rule, unread):
    signed_in(monkeypatch, MarksApi(convs={"c_general": []}))
    client = TestClient(Starlette(routes=CHAT_ROUTES))
    synced(db, "c_general", [{"t": "message", "seq": 1, "id": "c_general:1", "at": 1, "kind": "suggestion",
                              "by": {"kind": "brindle"}, "text": "Pin the parser.", "rule": rule}])
    row = client.get("/v1/chat").json()["conversations"][0]
    assert (row["unread"], row["unread_messages"]) == (unread, 1 if unread else 0)


@pytest.mark.variant("hidden cards used up the search limit, and the match behind them was not found")
def test_search_skips_team_suggestions_before_limiting_proposals(db):
    rules = [{"proposal": "wr_1"}, {"suggestion": "sg_1"}]
    synced(db, "c_general", [{"t": "message", "seq": seq, "id": f"c_general:{seq}", "at": seq,
                              "kind": "suggestion", "by": {"kind": "brindle"}, "text": "Parser", "rule": rule}
                             for seq, rule in enumerate(rules, 1)])
    assert [hit["seq"] for hit in chat_cache.search(db, ORG, "parser", limit=1)] == [1]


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

    def disconnected(*_args):
        raise TransportError("offline", network="offline")

    with monkeypatch.context() as offline:
        offline.setattr(api, "set_read", disconnected)
        asyncio.run(link.deliver("c_general"))
        assert client.get("/v1/chat").json()["conversations"][0]["unread"] is False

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
    chat_off (the state route says it is off), and an offered session's verbs are gone."""
    import re

    from brindle import chat_storage, chat_verbs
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
    asyncio.run(link.switched_off("chat_off"))     # said again, with nothing left to wipe
    client = TestClient(Starlette(routes=CHAT_ROUTES))
    state = client.get("/v1/chat").json()
    assert (state["on"], state["was_on"]) == (False, True)     # this Mac held chat here: the app says it's off
    assert not chat_storage.in_use()                           # and that flag alone keeps nothing from agents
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
    pytest.param("team_send_work_request", {"to": "maya", "channel": "shared", "title": "t", "text": "x"}, "convs",
                 marks=pytest.mark.variant("switching accounts during channel lookup must prevent the outbound write")),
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


@pytest.mark.parametrize("verb, withdraw", [
    pytest.param("team_send_work_request", "private", marks=pytest.mark.variant(
        "made private while the people search is out")),
    pytest.param("team_send_work_request", "unlinked", marks=pytest.mark.variant(
        "its repository unlinked while the people search is out")),
    pytest.param("team_request_status", "private", marks=pytest.mark.variant(
        "an act on a request: made private while the request is read")),
    pytest.param("team_request_status", "request", marks=pytest.mark.variant(
        "a session kept to its work request loses that request, though it is still offered")),
])
def test_verb_ownership_authority_withdrawn_while_the_verb_waits_queues_nothing(
        db, tmp_path, monkeypatch, verb, withdraw):
    """The authority a write started with is checked again in the transaction that queues it: whatever the verb
    waited on in between, nothing goes out without it."""
    from brindle import chat_verbs, permissions
    from brindle.pro import session_log

    conv = _verb_session(db, tmp_path, monkeypatch, [{"t": "message", "seq": 1, "id": "c:1", "at": 1, "by": ME,
                                                      "text": "a work request"}])
    if withdraw == "request":
        session_log.record_request(db, "boss", "req1", conv, ORG, "restricted", seq=1, sub="usr_me")
        permissions.set_session_preset("boss", "restricted")
    waited = []

    def withdrawn() -> None:
        waited.append(1)
        if withdraw == "private":
            session_log.set_private(db, "boss", True)
        elif withdraw == "unlinked":
            chat_cache.keep_conv(db, ORG, conv, {"links": []})
        else:
            db.set_mark("boss", session_log.REQUEST_MARK, None)

    def people(name, where):
        withdrawn()
        return {"people": [{"handle": "bea", "sub": "usr_bea"}]}

    def request(ident):
        withdrawn()
        return {"request": {"request": ident, "kind": "task", "state": "working", "conv": conv, "session": "boss",
                            "to": {"sub": "usr_me"}}}

    api = chat_link.active().api
    monkeypatch.setattr(api, "people", people, raising=False)
    monkeypatch.setattr(api, "request", request, raising=False)
    args = ({"channel": conv, "to": "bea", "title": "t", "text": "x"} if verb == "team_send_work_request"
            else {"id": "request:req1", "action": "complete", "summary": "done"})

    with pytest.raises(chat_verbs.VerbError):
        chat_verbs.run(db, "boss", verb, args)
    assert waited == [1]
    assert plan_outbox.chat_rows(db, "usr_me", f"{ORG}/{conv}") == []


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


def test_a_plan_marked_shipped_reads_shipped_in_chat_whatever_its_build():
    from brindle.daemon import routes_chat

    moved = {"stage": "shipped", "by": {"id": "u_1", "name": "Ann"}, "at": 1}
    for build in ({"state": "building"}, None):
        assert routes_chat._stage({"ready": True, "ownership": {"build": build, "moved": moved}}) == "shipped"
        assert routes_chat._stage({"ownership": {"build": build, "moved": None}}) != "shipped"
