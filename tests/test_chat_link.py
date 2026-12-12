"""Team chat's link to the server and the device cache (card f3; docs/design/team-chat/spec.md,
sections 5.3 and 5.4). The fake transport and fake ``ChatApi`` here are what later cards' tests import.
"""

from __future__ import annotations

import asyncio
import json
import threading

import pytest

from brindle import chat_cache
from brindle.db import DB
from brindle.pro.chat_link import ChatError, ChatLink, channel

ORG = "org_a"


def message(conv: str, seq: int, text: str, **extra) -> dict:
    return {"t": "message", "id": f"m{seq}", "seq": seq, "root": None, "at": 1765238400 + seq,
            "by": {"kind": "person", "sub": "usr_maya", "device": "d1"}, "text": text, **extra}


class FakeClock:
    def __init__(self, now: float = 1765238400.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


class FakeApi:
    """The server's side of ``ChatApi``: a log per conversation, a bootstrap, and every call recorded."""

    def __init__(self, org: str = ORG, convs: dict[str, list[dict]] | None = None) -> None:
        self.org = org
        self.log = convs or {}
        self.calls: list[tuple] = []
        self.members: dict[str, bool] = {conv: True for conv in self.log}
        self.types: dict[str, str] = {}             # a conversation's type, "channel" if not named
        self.person: list[dict] = []                # the person log
        self.refused: dict[str, str] = {}           # conversation -> the code its fetch is refused with
        self.current: dict[tuple[str, int], dict] = {}   # a message as it stands now, after an edit
        self.convs: dict[str, dict] = {}            # a conversation's own fields now (its Conv), beyond its type

    def device_id(self) -> str:
        return "d" * 32

    def bootstrap(self) -> dict:
        self.calls.append(("bootstrap",))
        rows = [{"conv": conv, "type": self.types.get(conv, "channel"), "head": len(events), "floor": 0}
                for conv, events in self.log.items() if self.members.get(conv)]
        return {"settings": {"team_chat": True}, "me": {"sub": "usr_me", "head": 0}, "conversations": rows,
                "delivery": {"mode": "local", "url": "ws://fake/chat/live", "auth": "frame"}}

    def register_device(self) -> None:
        self.calls.append(("register_device",))

    def person_events(self, after: int) -> dict:
        self.calls.append(("person_events", after))
        events = [e for e in self.person if e["seq"] > after]
        return {"events": events, "head": max([after, *(e["seq"] for e in events)]), "more": False}

    def events(self, conv: str, after: int, limit: int = 100) -> dict:
        self.calls.append(("events", conv, after))
        if conv in self.refused:
            raise ChatError(403, self.refused[conv])
        events = [e for e in self.log.get(conv, []) if e["seq"] > after]
        return {"events": events[:limit], "head": len(self.log.get(conv, [])), "floor": 0,
                "more": len(events) > limit}

    def around(self, conv: str, seq: int, n: int = 10) -> dict:
        self.calls.append(("around", conv, seq))
        found = self.current.get((conv, seq)) or next((e for e in self.log.get(conv, []) if e["seq"] == seq), None)
        return {"messages": [found] if found else []}

    def conversation(self, conv: str) -> dict:
        self.calls.append(("conversation", conv))
        return {"conversation": {"conv": conv, "type": self.types.get(conv, "channel"), **self.convs.get(conv, {})}}


class FakeConnection:
    def __init__(self, frames: list[dict]) -> None:
        self.frames = [json.dumps(f) for f in frames]
        self.sent: list[dict] = []
        self.closed = False

    async def send(self, text: str) -> None:
        self.sent.append(json.loads(text))

    async def recv(self) -> str | None:
        return self.frames.pop(0) if self.frames else None

    async def close(self, code: int = 1000) -> None:
        self.closed = True


class FakeTransport:
    def __init__(self, *connections: FakeConnection) -> None:
        self.connections = list(connections)
        self.urls: list[str] = []

    async def connect(self, url: str) -> FakeConnection:
        self.urls.append(url)
        if not self.connections:
            raise OSError("offline")
        return self.connections.pop(0)


def cached(db: DB, conv: str) -> list[int]:
    return [row["seq"] for row in chat_cache.messages(db, ORG, conv)]


def test_f3_offline_device_resumes_from_its_last_sequence_once_in_order():
    log = [message("c_general", n, f"line {n}") for n in range(1, 6)]
    api = FakeApi(convs={"c_general": log})
    db = DB()
    chat_cache.apply_events(db, ORG, "c_general", log[:2], head=2)       # what it had before it went offline

    thin = {"type": "data", "id": "c1", "event": {"v": 1, "org": ORG, "conv": "c_general", "seq": 4, "t": "message"}}
    link = ChatLink(api, FakeTransport(FakeConnection([thin])), clock=FakeClock())
    asyncio.run(link.resume())

    assert cached(db, "c_general") == [1, 2, 3, 4, 5]
    assert [c for c in api.calls if c[0] == "events"] == [("events", "c_general", 2)]
    assert chat_cache.conv_row(db, ORG, "c_general")["have"] == 5
    # The thin event for a sequence it already has changes nothing and fetches nothing.
    asyncio.run(link.on_thin_event(thin["event"]))
    assert cached(db, "c_general") == [1, 2, 3, 4, 5]
    assert [c for c in api.calls if c[0] == "events"] == [("events", "c_general", 2)]


class JoiningApi(FakeApi):
    """The person is added to ``c_new`` once the link reads the person log (its bootstrap before that
    does not list it). A message is posted there after the bootstrap that lists it and before its
    subscription is confirmed, so the socket reports it to nobody here."""

    def __init__(self, **kw) -> None:
        super().__init__(**kw)
        self.person = [{"seq": 1, "t": "member", "conv": "c_new", "change": "added"}]

    def person_events(self, after: int) -> dict:
        self.log.setdefault("c_new", [])
        self.members["c_new"] = True
        return super().person_events(after)


class GapConnection(FakeConnection):
    """Posts the message into ``c_new`` as its subscription is sent, then confirms the subscription."""

    def __init__(self, api: FakeApi) -> None:
        super().__init__([])
        self.api = api

    async def send(self, text: str) -> None:
        await super().send(text)
        frame = json.loads(text)
        if frame.get("type") == "subscribe" and frame["channel"] == channel(ORG, "c_new"):
            self.api.log["c_new"].append(message("c_new", 1, "posted in the gap"))
            self.frames.append(json.dumps({"type": "subscribe_success", "id": frame["id"]}))


def test_f3_a_message_posted_before_a_new_conversations_subscription_is_confirmed_is_fetched():
    api = JoiningApi(convs={"c_general": []})
    db = DB()
    link = ChatLink(api, FakeTransport(GapConnection(api)), clock=FakeClock())
    asyncio.run(link.resume())

    assert cached(db, "c_new") == [1]


class BlockingApi(FakeApi):
    """A fetch for ``hold`` waits inside the server call until the test lets it answer."""

    def __init__(self, hold: str, **kw) -> None:
        super().__init__(**kw)
        self.hold, self.asked, self.answer = hold, threading.Event(), threading.Event()

    def events(self, conv: str, after: int, limit: int = 100) -> dict:
        page = super().events(conv, after, limit)
        if conv == self.hold:
            self.asked.set()
            self.answer.wait()
        return page


def test_f3_a_removed_member_fetches_nothing_and_the_cache_is_deleted():
    convs = {c: [message(c, n, f"{c} {n}") for n in range(1, 4)] for c in ("c_gone", "c_late", "c_refused")}
    api = BlockingApi("c_late", convs=convs)
    db = DB()
    for conv in convs:
        chat_cache.apply_events(db, ORG, conv, convs[conv][:1], head=1)
    link = ChatLink(api, FakeTransport(), clock=FakeClock())

    async def scenario() -> None:
        # The bootstrap no longer lists c_gone: its cache goes before anything is fetched for it.
        api.members["c_gone"] = False
        await link.refresh()
        assert chat_cache.conv_row(db, ORG, "c_gone") is None
        assert not [c for c in api.calls if c[0] == "events" and c[1] == "c_gone"]
        await link.on_thin_event({"v": 1, "org": ORG, "conv": "c_gone", "seq": 9, "t": "message"})
        assert chat_cache.conv_row(db, ORG, "c_gone") is None

        # Removed while a fetch for c_late is in flight: the late page is discarded, not applied.
        fetch = asyncio.create_task(link.catch_up("c_late"))
        await asyncio.to_thread(api.asked.wait)
        await link.on_person_event({"seq": 1, "t": "member", "conv": "c_late", "change": "removed"})
        api.answer.set()
        await fetch

        # A fetch the server refuses as not_a_member deletes that conversation's cache too.
        api.refused["c_refused"] = "not_a_member"
        await link._catch_up_in_turn("c_refused")
        await link.stop()

    asyncio.run(scenario())
    assert chat_cache.conv_row(db, ORG, "c_late") is None
    assert cached(db, "c_late") == []
    assert chat_cache.conv_row(db, ORG, "c_refused") is None
    assert cached(db, "c_refused") == []


class HeldBootstrapApi(FakeApi):
    """The bootstrap is read, then held inside the server call until the test lets it answer."""

    def __init__(self, **kw) -> None:
        super().__init__(**kw)
        self.asked, self.answer = threading.Event(), threading.Event()

    def bootstrap(self) -> dict:
        boot = super().bootstrap()
        self.asked.set()
        self.answer.wait()
        return boot


def test_hold659_a_bootstrap_read_before_a_removal_does_not_bring_the_conversation_back():
    convs = {c: [message(c, 1, c)] for c in ("c_general", "c_gone")}
    api = HeldBootstrapApi(convs=convs)
    db = DB()
    for conv in convs:
        chat_cache.apply_events(db, ORG, conv, convs[conv], head=1)
    link = ChatLink(api, FakeTransport(), clock=FakeClock())

    async def scenario() -> None:
        # The bootstrap still lists c_gone; the removal is applied before its answer is saved.
        refresh = asyncio.create_task(link.refresh())
        await asyncio.to_thread(api.asked.wait)
        await link.on_person_event({"seq": 1, "t": "member", "conv": "c_gone", "change": "removed"})
        api.answer.set()
        await refresh
        assert chat_cache.conv_row(db, ORG, "c_gone") is None
        assert link.members == {"c_general"}

        # A bootstrap read after the removal is the newer word: the person was added back.
        await link.refresh()
        assert chat_cache.conv_row(db, ORG, "c_gone") is not None
        await link.stop()

    asyncio.run(scenario())


def test_c1_an_edit_event_reads_its_message_again_and_the_cache_takes_the_new_text():
    # The server's edit event names the message and carries no text; the row changed in place there.
    edit = {"t": "edit", "seq": 2, "at": 1765238402, "by": {"kind": "person", "sub": "usr_maya"}, "target": 1}
    api = FakeApi(convs={"c_general": [message("c_general", 1, "teh cache is warm"), edit]})
    api.current[("c_general", 1)] = message("c_general", 1, "the cache is warm", edited_at=1765238402)
    db = DB()
    link = ChatLink(api, FakeTransport(FakeConnection([])), clock=FakeClock())
    asyncio.run(link.resume())

    assert chat_cache.messages(db, ORG, "c_general")[0]["message"]["text"] == "the cache is warm"
    assert [c for c in api.calls if c[0] == "around"] == [("around", "c_general", 1)]


def test_b2_a_conv_event_reads_the_conversation_again_and_the_cache_takes_its_slack_link():
    # Linking a channel to Slack appends a conv event that names what changed, never the new value.
    linked = {"t": "conv", "seq": 2, "at": 1765238402, "by": {"kind": "person", "sub": "usr_admin"}, "changed": ["slack"]}
    api = FakeApi(convs={"c_general": [message("c_general", 1, "hello"), linked]})
    api.convs["c_general"] = {"name": "general", "slack": True, "slack_channel": {"id": "C0123ABCD", "name": "eng"},
                              "version": 3}
    db = DB()
    link = ChatLink(api, FakeTransport(FakeConnection([])), clock=FakeClock())
    asyncio.run(link.resume())

    row = json.loads(chat_cache.conv_row(db, ORG, "c_general")["row"])
    assert row["slack"] is True and row["slack_channel"] == {"id": "C0123ABCD", "name": "eng"}
    assert [c for c in api.calls if c[0] == "conversation"] == [("conversation", "c_general")]


def test_c2_a_mention_person_event_raises_the_cached_count_and_reads_the_inbox_feed(monkeypatch):
    # The server's word on a mention (spec.md 5.7, 5.9): a `read` event with the new count at the same
    # marker, and an `inbox` event, which has the Inbox feed read at once rather than at the next poll.
    from brindle import inbox_team

    polls: list[bool] = []
    monkeypatch.setattr(inbox_team, "poll", lambda db, **_: polls.append(True) or True)
    db = DB()
    chat_cache.apply_events(db, ORG, "c_general", [message("c_general", n, f"m{n}") for n in (1, 2, 3)], head=3)
    chat_cache.set_read(db, ORG, "c_general", 2, 0)
    link = ChatLink(FakeApi(), FakeTransport(), clock=FakeClock())

    async def scenario() -> None:
        await link.on_person_event({"seq": 1, "t": "read", "conv": "c_general", "read_seq": 2, "mentions": 1})
        await link.on_person_event({"seq": 2, "t": "inbox", "conv": "c_general"})
        await link.on_person_event({"seq": 3, "t": "read", "conv": "c_general", "read_seq": 1, "mentions": 0})
        await link.stop()

    asyncio.run(scenario())
    row = chat_cache.conv_row(db, ORG, "c_general")
    assert (row["read_seq"], row["mentions"]) == (2, 1)        # an older marker moves nothing back
    assert polls == [True]


@pytest.mark.variant("a session conversation must be cached in the same tables: a schema change for it is the bug")
def test_f3_a_session_type_conversation_is_cached_with_no_schema_change():
    log = [message("s_root1", n, f"step {n}") for n in range(1, 4)]
    api = FakeApi(convs={"s_root1": log})
    api.types["s_root1"] = "session"
    db = DB()
    schema = db.conn.execute("SELECT name, sql FROM sqlite_master ORDER BY name").fetchall()
    link = ChatLink(api, FakeTransport(FakeConnection([])), clock=FakeClock())
    asyncio.run(link.resume())

    assert cached(db, "s_root1") == [1, 2, 3]
    assert chat_cache.conv_row(db, ORG, "s_root1")["type"] == "session"
    assert db.conn.execute("SELECT name, sql FROM sqlite_master ORDER BY name").fetchall() == schema
