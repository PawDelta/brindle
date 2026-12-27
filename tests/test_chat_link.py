"""Team chat's link to the server and the device cache (card f3; docs/design/team-chat/spec.md,
sections 5.3 and 5.4). The fake transport and fake ``ChatApi`` here are what later cards' tests import.
"""

from __future__ import annotations

import asyncio
import base64
import json
import threading
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest
from wsproto import ConnectionType, WSConnection
from wsproto.events import AcceptConnection, CloseConnection, Ping, Request, TextMessage

from brindle import chat_cache
from brindle.db import DB
from brindle.pro import chat_link, live_docs
from brindle.pro.chat_link import RECHECK, AccountLink, ChatError, ChatLink, channel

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
        self.sub = "usr_me"
        self.log = convs or {}
        self.calls: list[tuple] = []
        self.members: dict[str, bool] = {conv: True for conv in self.log}
        self.types: dict[str, str] = {}             # a conversation's type, "channel" if not named
        self.person: list[dict] = []                # the person log
        self.refused: dict[str, str] = {}           # conversation -> the code its fetch is refused with
        self.current: dict[tuple[str, int], dict] = {}   # a message as it stands now, after an edit
        self.convs: dict[str, dict] = {}            # a conversation's own fields now (its Conv), beyond its type
        self.joined: dict[str, int] = {}            # when the person joined, where the bootstrap says

    def device_id(self) -> str:
        return "d" * 32

    def library_pin(self) -> dict:
        return {}

    def bootstrap(self) -> dict:
        self.calls.append(("bootstrap",))
        rows = [{"conv": conv, "type": self.types.get(conv, "channel"), "head": len(events), "floor": 0,
                 **({"joined_at": self.joined[conv]} if conv in self.joined else {})}
                for conv, events in self.log.items() if self.members.get(conv)]
        return {"settings": {"team_chat": True}, "me": {"sub": self.sub, "head": 0}, "conversations": rows,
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

    async def connect(self, url: str, *, delivery: dict | None = None) -> FakeConnection:
        self.urls.append(url)
        if not self.connections:
            raise OSError("offline")
        return self.connections.pop(0)


def cached(db: DB, conv: str) -> list[int]:
    return [row["seq"] for row in chat_cache.messages(db, ORG, conv)]


def test_offline_mute_survives_reconnect_and_delivery(monkeypatch):
    from brindle import plan_outbox
    from brindle.daemon import routes_chat

    class Server(FakeApi):
        muted = False

        def bootstrap(self):
            boot = super().bootstrap()
            boot["conversations"][0]["muted"] = self.muted
            return boot

        def outbox_send(self, conv, tail, body):
            if "muted" in body:
                self.muted = body["muted"]
            return {"prefs": {"muted": self.muted}}

    db = DB()
    api = Server(convs={"c_general": []})
    link = ChatLink(api, FakeTransport(FakeConnection([])), clock=FakeClock())
    monkeypatch.setattr(chat_link, "active", lambda: link)
    monkeypatch.setattr(chat_link, "signed_in_account", lambda: (ORG, api.sub))
    asyncio.run(link.refresh())
    for muted in (False, True):
        routes_chat.chat_prefs(db, {"conv": "c_general"}, {"muted": muted})
    doc = f"{ORG}/c_general"
    plan_outbox.queue_chat(db, api.sub, doc, ("follow", "/prefs", {"follow": {"root": 1, "on": True}}))
    plan_outbox.queue_chat(db, "usr_other", doc, ("other", "/prefs", {"muted": False}))
    assert chat_cache.conv_row(db, ORG, "c_general")["muted"]

    asyncio.run(link.resume())
    assert api.muted and not plan_outbox.chat_rows(db, api.sub, doc)
    assert chat_cache.conv_row(db, ORG, "c_general")["muted"]

    api.muted = False  # Another device changes it after delivery.
    asyncio.run(link.refresh())
    assert not chat_cache.conv_row(db, ORG, "c_general")["muted"]


@pytest.mark.variant("A device with older messages cached must read only past them, once, and refetch nothing it has")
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


@pytest.mark.parametrize("failures, wake", [
    pytest.param(1, "silent", id="silent", marks=pytest.mark.variant(
        "A single wake must catch up even when the live socket sends nothing after the failed GET"
    )),
    pytest.param(1, "joined", id="joined", marks=pytest.mark.variant(
        "A failed confirmation read can miss a post before the client learns its head"
    )),
    pytest.param(1, "coalesced", marks=pytest.mark.variant(
        "Coalesced kicks recover a failed fetch without reconnecting"
    )),
    pytest.param(2, "coalesced", id="persistent", marks=pytest.mark.variant(
        "Repeated notifications during an outage must lead to backoff after one coalesced read"
    )),
    pytest.param(1, "rejoin", id="rejoin"),
])
def test_transient_catchup_coalesces_kicks_during_a_failed_fetch(failures, wake):
    conv = "c_general"
    log = [message(conv, n, str(n)) for n in range(1, 5)]
    api = FakeApi(convs={conv: log})
    db = DB()
    chat_cache.apply_events(db, ORG, conv, log[:1], head=1)

    async def notify(seq):
        await link.on_thin_event({"org": ORG, "conv": conv, "seq": seq, "t": "message"})

    class InterruptedLink(ChatLink):
        reads = 0

        async def _server(self, fn, *args):
            if fn == api.events:
                self.reads += 1
                if self.reads <= failures:
                    if wake == "rejoin":
                        await self.drop(conv)
                        self.members.add(conv)
                        chat_cache.apply_events(db, ORG, conv, log[:2], head=2)
                    if wake in ("coalesced", "rejoin"):
                        await notify(3)
                        await notify(4)
                    if failures == 2:
                        raise ChatError(503, "unavailable")
                    raise OSError("offline")
            return await super()._server(fn, *args)

    link = InterruptedLink(api, FakeTransport(FakeConnection([])), clock=FakeClock())
    link.members.add(conv)

    async def scenario():
        original = link._conn = FakeConnection([])
        if wake == "joined":
            await link._since_joined(conv)
        else:
            await notify(2)
            catching = link._catching[conv]
            await catching
            assert link._catching[conv] is catching
        if wake in ("silent", "joined") or failures == 2:
            assert original.closed and link._dropped
            assert link.reads == failures and cached(db, conv) == [1]
            await link.resume()
        else:
            assert not original.closed and not link._dropped
        await link.stop()

    asyncio.run(scenario())
    assert cached(db, conv) == [1, 2, 3, 4]
    assert link.reads == failures + 1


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
    """Posts a message into each of ``convs`` as its subscription is sent, then confirms the subscription."""

    def __init__(self, api: FakeApi, *convs: str) -> None:
        super().__init__([])
        self.api, self.convs = api, convs

    async def send(self, text: str) -> None:
        await super().send(text)
        frame = json.loads(text)
        for conv in self.convs:
            if frame.get("type") == "subscribe" and frame["channel"] == channel(ORG, conv):
                log = self.api.log[conv]
                log.append(message(conv, len(log) + 1, "posted in the gap"))
                self.frames.append(json.dumps({"type": "subscribe_success", "id": frame["id"]}))


@pytest.mark.variant("Confirmation reads can exceed the shared limit while regular catch-up is in flight")
def test_since_joined_shares_the_catchup_read_limit():
    db = DB()
    convs = [f"c_{i}" for i in range(chat_link.AT_ONCE + 2)]
    api = FakeApi(convs={c: [message(c, 1, c)] for c in convs})
    release = asyncio.Event()
    active = peak = 0

    class HeldReads(ChatLink):
        async def _db(self, fn, *args, **kwargs):
            # Keep cache access synchronous so every reader reaches the gate or events before release.
            return fn(db, *args, **kwargs)

        async def _server(self, fn, *args):
            nonlocal active, peak
            if fn == api.events:
                active += 1
                peak = max(peak, active)
                await release.wait()
                active -= 1
            return fn(*args)

    async def scenario():
        link = HeldReads(api, FakeTransport(), clock=FakeClock())
        await link.refresh()
        tasks = [asyncio.create_task(link._catch_up_in_turn(convs[0]))]
        tasks.extend(asyncio.create_task(link._since_joined(c)) for c in convs[1:])
        asyncio.get_running_loop().call_soon(release.set)
        await asyncio.gather(*tasks)
        await link.stop()

    asyncio.run(scenario())
    assert peak == chat_link.AT_ONCE
    assert all(cached(db, c) == [1] for c in convs)


@pytest.mark.variant("subscription confirmation must fetch missed posts even for a new channel or one at bootstrap head")
def test_f3_initial_subscription_fetches_a_message_posted_before_it_is_confirmed():
    """A new conversation, and one already joined and cached up to the bootstrap's head (so no catch-up
    starts for it): a message posted before the subscription is confirmed sends no thin event here."""
    before = [message("c_general", 1, "before")]
    api = JoiningApi(convs={"c_general": list(before)})
    db = DB()
    chat_cache.apply_events(db, ORG, "c_general", before, head=1)
    link = ChatLink(api, FakeTransport(GapConnection(api, "c_new", "c_general")), clock=FakeClock())
    asyncio.run(link.resume())

    assert cached(db, "c_new") == [1]
    assert cached(db, "c_general") == [1, 2]


class EditGapConnection(GapConnection):
    """As ``GapConnection``, but what is posted in the gap is an edit of the conversation's first message."""

    async def send(self, text: str) -> None:
        await FakeConnection.send(self, text)
        frame = json.loads(text)
        for conv in self.convs:
            if frame.get("type") == "subscribe" and frame["channel"] == channel(ORG, conv):
                log = self.api.log[conv]
                log.append({"t": "edit", "id": f"e{len(log) + 1}", "seq": len(log) + 1, "target": 1, "root": None,
                            "at": 1765238500, "by": {"kind": "person", "sub": "usr_maya", "device": "d1"}})
                self.api.current[(conv, 1)] = message(conv, 1, "edited in the gap")
                self.frames.append(json.dumps({"type": "subscribe_success", "id": frame["id"]}))


@pytest.mark.variant("the read after a subscription is confirmed once applied events without the rereads catch-up does")
def test_f3_joined_edits_in_the_subscription_gap_reread_the_cached_message():
    """An edit posted before the subscription is confirmed reaches the cache through the joined read, which
    must read the message again as a catch-up does: nothing later starts past the edit."""
    before = [message("c_general", 1, "before")]
    api = JoiningApi(convs={"c_general": list(before)})
    db = DB()
    chat_cache.apply_events(db, ORG, "c_general", before, head=1)
    link = ChatLink(api, FakeTransport(EditGapConnection(api, "c_general")), clock=FakeClock())
    asyncio.run(link.resume())

    assert chat_cache.conv_row(db, ORG, "c_general")["have"] == 2
    shown, _ = chat_cache.window(db, ORG, "c_general")
    assert [m["message"]["text"] for m in shown] == ["edited in the gap"]


class HeldRereadApi(FakeApi):
    """The first re-read of a message answers as the server stood when asked, but only once the test lets
    it, and then refuses with ``refuse`` if one is set."""

    def __init__(self, **kw) -> None:
        super().__init__(**kw)
        self.asked, self.answer, self.refuse, self._held = threading.Event(), threading.Event(), None, False

    def around(self, conv: str, seq: int, n: int = 10) -> dict:
        page = super().around(conv, seq, n)
        if not self._held:
            self._held = True
            self.asked.set()
            self.answer.wait()
            if self.refuse:
                raise ChatError(403, self.refuse)
        return page


class WatchedLock(asyncio.Lock):
    """Says when something has to wait for it."""

    def __init__(self, waiting: asyncio.Event) -> None:
        super().__init__()
        self.waiting = waiting

    async def acquire(self) -> bool:
        if self.locked():
            self.waiting.set()
        return await super().acquire()


@pytest.mark.variant("a slow reread of an older edit, read after the subscription was confirmed, overwrote the newer text a catch-up saved")
def test_f3_joined_edits_a_slow_reread_does_not_replace_the_text_a_newer_edit_saved():
    log = [message("c_general", 1, "v1"), {"t": "edit", "seq": 2, "target": 1, "at": 1765238500,
                                            "by": {"kind": "person", "sub": "usr_maya"}}]
    api = HeldRereadApi(convs={"c_general": log})
    api.current[("c_general", 1)] = message("c_general", 1, "v2")
    db = DB()
    chat_cache.apply_events(db, ORG, "c_general", log[:1], head=1)
    link = ChatLink(api, FakeTransport(), clock=FakeClock())
    link.members.add("c_general")

    async def scenario() -> None:
        waiting = asyncio.Event()
        lock = WatchedLock(waiting)
        link._serial = lambda conv: lock     # one lock for the one conversation, watched
        joined = asyncio.create_task(link._since_joined("c_general"))
        await asyncio.to_thread(api.asked.wait)          # the joined read holds the answer for edit 2
        log.append({"t": "edit", "seq": 3, "target": 1, "at": 1765238600, "by": {"kind": "person", "sub": "usr_maya"}})
        api.current[("c_general", 1)] = message("c_general", 1, "v3")
        await link.on_thin_event({"v": 1, "org": ORG, "conv": "c_general", "seq": 3, "t": "edit"})
        catching = link._catching["c_general"]
        # Without the lock the catch-up finishes first; with it, it waits for the joined read.
        waits = asyncio.create_task(waiting.wait())
        await asyncio.wait({catching, waits}, return_when=asyncio.FIRST_COMPLETED)
        api.answer.set()
        await asyncio.gather(joined, catching)
        waits.cancel()
        await link.stop()

    asyncio.run(scenario())
    shown, _ = chat_cache.window(db, ORG, "c_general")
    assert [m["message"]["text"] for m in shown] == ["v3"]


@pytest.mark.parametrize("read", ["_since_joined", "_catch_up_in_turn"])
def test_f3_edit_recovery_a_late_refusal_after_a_remove_and_rejoin_keeps_the_new_membership(read):
    log = [message("c_general", 1, "v1"), {"t": "edit", "seq": 2, "target": 1, "at": 1765238500,
                                            "by": {"kind": "person", "sub": "usr_maya"}}]
    api = HeldRereadApi(convs={"c_general": log})
    api.refuse = "not_a_member"
    db = DB()
    chat_cache.apply_events(db, ORG, "c_general", log[:1], head=2)
    link = ChatLink(api, FakeTransport(), clock=FakeClock())
    link.members.add("c_general")

    async def scenario() -> None:
        joined = asyncio.create_task(getattr(link, read)("c_general"))
        await asyncio.to_thread(api.asked.wait)
        await link.on_person_event({"seq": 1, "t": "member", "conv": "c_general", "change": "removed"})
        link.members.add("c_general")                    # added back, with a cache of its own
        chat_cache.apply_events(db, ORG, "c_general", [message("c_general", 1, "again")], head=1)
        api.answer.set()
        await joined
        await link.stop()

    asyncio.run(scenario())
    assert "c_general" in link.members
    assert cached(db, "c_general") == [1]


class FlakyRereadApi(FakeApi):
    """The first re-read of a message fails for a moment (the server is unreachable), the next answers
    without the message, the later ones answer in full."""

    def __init__(self, **kw) -> None:
        super().__init__(**kw)
        self.failures, self.incomplete = 1, 1

    def around(self, conv: str, seq: int, n: int = 10) -> dict:
        if self.failures:
            self.failures -= 1
            raise OSError("unreachable")
        if self.incomplete:
            self.incomplete -= 1
            return {"messages": []}
        return super().around(conv, seq, n)


class ConfirmingConnection(FakeConnection):
    """Confirms every subscription as it is sent."""

    async def send(self, text: str) -> None:
        await super().send(text)
        frame = json.loads(text)
        if frame.get("type") == "subscribe":
            self.frames.append(json.dumps({"type": "subscribe_success", "id": frame["id"]}))


@pytest.mark.parametrize("in_flight", [
    pytest.param(False, marks=pytest.mark.variant("without a thin event, confirmation alone must start the reader")),
    pytest.param(True, marks=pytest.mark.variant("confirmation during an active read must preserve the next wake")),
])
def test_person_confirmation_catches_a_read_marker_missed_before_subscription(in_flight):
    api = FakeApi(convs={"c_general": []})
    db = DB()
    applying, release = asyncio.Event(), asyncio.Event()

    class Link(ChatLink):
        async def on_person_event(self, event: dict) -> None:
            if event["seq"] == 1:
                applying.set()
                await release.wait()
            await super().on_person_event(event)

    class Connection(FakeConnection):
        reader: asyncio.Task | None = None

        async def recv(self) -> str | None:
            # resume has finished its initial read. A thin event can start another read before
            # confirmation, but the later marker has no notification of its own.
            if in_flight and not api.person:
                api.person.append({"seq": 1, "t": "read", "conv": "c_general", "read_seq": 1})
                return json.dumps({"type": "data", "event": {"org": ORG, "person": api.sub, "seq": 1}})
            if not api.person or api.person[-1]["seq"] == 1:
                if in_flight:
                    await applying.wait()
                    self.reader = link._person
                api.person.append({"seq": 2, "t": "read", "conv": "c_general", "read_seq": 2})
                sub = next(f["id"] for f in self.sent if "/p/" in f["channel"])
                return json.dumps({"type": "subscribe_success", "id": sub})
            release.set()
            if in_flight:
                assert link._person is self.reader
            return None

    link = Link(api, FakeTransport(Connection([])), clock=FakeClock())
    asyncio.run(link.resume())
    assert chat_cache.conv_row(db, ORG, "c_general")["read_seq"] == 2
    assert chat_cache.person(db, ORG, "cursor") == 2


@pytest.mark.parametrize("failures, replace", [
    pytest.param(1, False, marks=pytest.mark.variant(
        "Only a successful second fetch proves the pending wake advances the read marker without reconnecting"
    )),
    pytest.param(2, False, marks=pytest.mark.variant(
        "Two failed reads on the same socket must force reconnection so the wake is not lost")),
    pytest.param(2, True, marks=pytest.mark.variant("a late failure must spare a replacement socket")),
])
def test_person_wake_during_failed_fetch(failures, replace):
    api = FakeApi(convs={"c_general": []})
    db = DB()
    original, replacement = FakeConnection([]), FakeConnection([])
    fetching, release = asyncio.Event(), asyncio.Event()

    async def notify(seq):
        api.person.append({"seq": seq, "t": "read", "conv": "c_general", "read_seq": seq})
        await link.handle(json.dumps({"type": "data", "event": {"org": ORG, "person": api.sub, "seq": seq}}))

    class Link(ChatLink):
        reads = 0

        async def _server(self, fn, *args):
            if fn == api.person_events:
                self.reads += 1
                if self.reads == 1:
                    fetching.set()
                    await release.wait()
                    raise OSError("offline")
                if self.reads == failures:
                    await notify(3)
                    if replace:
                        self._conn = replacement
                    raise ChatError(503, "unavailable")
            return await super()._server(fn, *args)

    link = Link(api, FakeTransport(), clock=FakeClock())

    async def scenario():
        await link.refresh()
        link._conn = original
        await notify(1)
        reader = link._person
        await fetching.wait()
        await notify(2)
        release.set()
        await reader
        assert link._person is reader

    asyncio.run(scenario())
    assert link.reads == 2
    assert chat_cache.person(db, ORG, "cursor") == (2 if failures == 1 else 0)
    if failures == 1:
        assert chat_cache.conv_row(db, ORG, "c_general")["read_seq"] == 2
        assert not original.closed
    elif not replace:
        assert original.closed and link._dropped
    else:
        assert not replacement.closed and not link._dropped


@pytest.mark.parametrize("read, args", [
    pytest.param("reread", (1,), marks=pytest.mark.variant("an edited message: its own except path")),
    ("reread_reply", (1, 2)),
    pytest.param("reread_conv", (), marks=pytest.mark.variant("the conversation's row: its own except path")),
])
def test_a_read_owed_again_that_fails_for_the_moment_reconnects_a_live_link(read, args):
    """Nothing else retries it while the socket stays up: the old text stayed until some later event."""
    class DownApi(FakeApi):
        def around(self, *a, **kw):
            raise OSError("unreachable")

        thread = conversation = around

    db = DB()
    reply = {**message("c_general", 2, "reply"), "id": "c_general:1:2", "root": 1}
    chat_cache.apply_events(db, ORG, "c_general", [message("c_general", 1, "root")], head=1)
    chat_cache.apply_thread(db, ORG, "c_general", 1, {"replies": [reply]})
    link = ChatLink(DownApi(convs={"c_general": []}), FakeTransport(), clock=FakeClock())
    link.members.add("c_general")
    link._conn = conn = FakeConnection([])
    assert asyncio.run(getattr(link, read)("c_general", *args)) is False
    assert conn.closed and link._dropped        # the run loop connects again, its backoff still growing


def test_f3_edit_recovery_a_failed_reread_is_made_up_after_a_restart_and_reconnect():
    """The page that holds an edit moves ``have`` past it before the message is read again: a read that
    failed was never made up, and the old text stayed in the cache (and its search) for good."""
    log = [message("c_general", 1, "v1"), {"t": "edit", "seq": 2, "target": 1, "at": 1765238500,
                                            "by": {"kind": "person", "sub": "usr_maya"}}]
    api = FlakyRereadApi(convs={"c_general": log})
    api.current[("c_general", 1)] = message("c_general", 1, "v2")
    db = DB()
    chat_cache.apply_events(db, ORG, "c_general", log[:1], head=2)
    first = ChatLink(api, FakeTransport(), clock=FakeClock())
    first.members.add("c_general")
    asyncio.run(first.catch_up("c_general"))
    shown, _ = chat_cache.window(db, ORG, "c_general")
    assert chat_cache.conv_row(db, ORG, "c_general")["have"] == 2
    assert [m["message"]["text"] for m in shown] == ["v1"]          # the read failed

    again = ChatLink(api, FakeTransport(ConfirmingConnection([])), clock=FakeClock())    # a restart
    asyncio.run(again.resume())
    shown, _ = chat_cache.window(db, ORG, "c_general")
    assert [m["message"]["text"] for m in shown] == ["v1"]          # an answer without the message settles nothing
    assert chat_cache.pending_rereads(db, ORG, "c_general") == [(0, 1)]

    last = ChatLink(api, FakeTransport(ConfirmingConnection([])), clock=FakeClock())
    asyncio.run(last.resume())
    shown, _ = chat_cache.window(db, ORG, "c_general")
    assert [m["message"]["text"] for m in shown] == ["v2"]
    assert chat_cache.pending_rereads(db, ORG, "c_general") == []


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


@pytest.mark.parametrize("joined", [
    pytest.param(False, id="catchup", marks=pytest.mark.variant(
        "A failed removal lookahead left catch-up waiting on a silent socket"
    )),
    pytest.param(True, id="joined", marks=pytest.mark.variant(
        "A subscription confirmation can be the only read that sees the removal"
    )),
])
def test_paged_rejoin_recovers_when_the_second_page_fails(monkeypatch, joined):
    monkeypatch.setattr(chat_link, "PAGE", 2)
    conv = "c_back"
    removed = {"seq": 2, "t": "member", "sub": "usr_me", "change": "removed"}

    class InterruptedApi(FakeApi):
        failed = False

        def events(self, conv, after, limit):
            if after == 2 and not self.failed:
                self.failed = True
                raise ChatError(503, "unavailable")
            return super().events(conv, after, limit)

    api = InterruptedApi(convs={conv: [message(conv, 1, "before"), removed,
                                      {**removed, "seq": 3, "change": "added"}, message(conv, 4, "after")]})
    link = ChatLink(api, FakeTransport(FakeConnection([])), clock=FakeClock())
    db = DB()

    async def scenario():
        await link.refresh()
        original = link._conn = FakeConnection([])
        if joined:
            await link._since_joined(conv)
        else:
            await link._catch_up_in_turn(conv)
        assert original.closed and link._dropped
        assert conv in link.members and chat_cache.conv_row(db, ORG, conv)["have"] == 0
        await link.resume()
        await link.stop()

    asyncio.run(scenario())
    assert cached(db, conv) == [1, 2, 3, 4]


def test_paged_rejoin_keeps_only_the_channel_with_a_later_add(monkeypatch):
    monkeypatch.setattr(chat_link, "PAGE", 2)
    removed = {"seq": 2, "t": "member", "sub": "usr_me", "change": "removed"}
    api = FakeApi(convs={
        "c_back": [message("c_back", 1, "before"), removed,
                   {**removed, "seq": 3, "change": "added"}, message("c_back", 4, "after")],
        "c_gone": [message("c_gone", 1, "before"), removed, message("c_gone", 3, "later")],
    })
    link = ChatLink(api, FakeTransport(FakeConnection([])), clock=FakeClock())
    db = DB()
    asyncio.run(link.resume())

    assert link.members == {"c_back"}
    assert cached(db, "c_back") == [1, 2, 3, 4]
    assert chat_cache.conv_row(db, ORG, "c_gone") is None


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


def test_f3_join_refusal_drops_only_conversations_that_are_no_longer_accessible():
    failures = {"c_left": ChatError(403, "not_a_member"), "c_gone": ChatError(404, "http_404"),
                "c_busy": ChatError(503, "unavailable")}

    def refused(conv, after, limit):
        raise failures[conv]

    api = FakeApi()
    api.events = refused
    link = ChatLink(api, FakeTransport(), clock=FakeClock())
    db = DB()

    async def scenario():
        for conv in failures:
            link.members.add(conv)
            chat_cache.apply_events(db, ORG, conv, [message(conv, 1, "before")], head=1)
            await link._since_joined(conv)
        await link.stop()

    asyncio.run(scenario())
    assert link.members == {"c_busy"}
    for conv in ("c_left", "c_gone"):
        assert chat_cache.conv_row(db, ORG, conv) is None
        assert cached(db, conv) == []
    assert cached(db, "c_busy") == [1]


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


def test_offline_mute_delivered_while_a_stale_bootstrap_is_in_flight():
    from brindle import plan_outbox

    class Server(HeldBootstrapApi):
        def outbox_send(self, conv, tail, body):
            return {"prefs": {"muted": body["muted"]}}

    api = Server(convs={"c_general": []})
    db = DB()
    link = ChatLink(api, FakeTransport(), clock=FakeClock())
    doc = f"{ORG}/c_general"

    async def scenario():
        api.answer.set()
        await link.refresh()
        chat_cache.set_muted(db, ORG, "c_general", True)
        plan_outbox.queue_chat(db, api.sub, doc, ("mute", "/prefs", {"muted": True}))
        api.answer.clear()
        api.asked.clear()
        refresh = asyncio.create_task(link.refresh())
        try:
            await asyncio.to_thread(api.asked.wait)
            await link.drain_outbox()
            assert plan_outbox.chat_row(db, api.sub, f"{ORG}/", "mute")["state"] == "sent"
        finally:
            api.answer.set()
            await refresh
        assert chat_cache.conv_row(db, ORG, "c_general")["muted"]
        # The same unmuted snapshot from a fresh read is authoritative.
        await link.refresh()
        assert not chat_cache.conv_row(db, ORG, "c_general")["muted"]
        await link.stop()

    asyncio.run(scenario())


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


@pytest.mark.variant("an empty cache must pick up the edit when the original and its edit arrive in the same page")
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


@pytest.mark.variant("A pass-on must refresh a reply already in the cache even without a first-page fetch in flight")
def test_uc23_an_edit_event_on_a_reply_reads_that_reply_again():
    # A pass-on of a thread reply is signalled as an edit of it (target, under its root).
    edit = {"t": "edit", "seq": 2, "at": 1765238402, "by": {"kind": "person", "sub": "usr_me"}, "target": 1, "root": 1}
    api = FakeApi(convs={"c_general": [message("c_general", 1, "the reader")]})
    db = DB()
    link = ChatLink(api, FakeTransport(FakeConnection([]), FakeConnection([])), clock=FakeClock())

    async def scenario():
        await link.resume()
        reply = {**message("c_general", 1, "expects v2"), "root": 1}
        chat_cache.apply_thread(db, ORG, "c_general", 1, {"replies": [reply]})
        passed = [{"handle": "david", "session": "s1", "as": "information"}]
        api.thread = lambda conv, root, after=0, limit=50: {"replies": [{**reply, "passed": passed}]}
        api.log["c_general"].append(edit)
        await link.resume()
        await link.stop()

    asyncio.run(scenario())

    [cached] = chat_cache.messages(db, ORG, "c_general", thread=1)
    assert cached["message"]["passed"][0]["as"] == "information"


def _uncached_thread(conv: str) -> tuple[FakeApi, DB, ChatLink, dict, dict]:
    """A conversation whose root has one reply the cache never read, the stale and the edited copy of
    that reply, and the server answering any read of the thread with the edited one."""
    pointer = {"t": "thread", "seq": 2, "at": 1765238402, "by": message(conv, 0, "")["by"], "root": 1, "thread_seq": 1}
    api = FakeApi(convs={conv: [message(conv, 1, "the reader"), pointer]})
    db = DB()
    link = ChatLink(api, FakeTransport(), clock=FakeClock())
    asyncio.run(link.refresh())
    asyncio.run(link.catch_up(conv))
    stale = {**message(conv, 1, "teh reply"), "root": 1}
    api.thread = lambda conv_, root, after=0, limit=50: {"replies": [{**stale, "text": "the reply", "edited_at": 3}]}
    return api, db, link, stale, {"t": "edit", "seq": 3, "at": 3, "by": stale["by"], "target": 1, "root": 1}


@pytest.mark.variant("A higher floor must trigger publication even when the page applies zero events")
def test_floor_only_page_announces_expired_channel_and_thread_once():
    from brindle import bus

    conv = "c_general"
    api, db, link, reply, _ = _uncached_thread(conv)
    chat_cache.apply_thread(db, ORG, conv, 1, {"replies": [reply]})
    assert 1 in cached(db, conv) and chat_cache.messages(db, ORG, conv, thread=1)
    before = bus.tail(db)[-1]["id"]
    api.events = lambda conv, after, limit: {"events": [], "head": 2, "floor": 3, "more": False}
    asyncio.run(link._since_joined(conv))
    assert not cached(db, conv) and not chat_cache.messages(db, ORG, conv, thread=1)
    [change] = bus.tail(db, before, kinds=("chat.changed",))
    assert change["payload"] == {"org": ORG, "what": "message", "conv": conv, "seq": 2}
    asyncio.run(link._since_joined(conv))  # The same floor is a no-op.
    assert not bus.tail(db, change["id"], kinds=("chat.changed",))


def _long_thread(monkeypatch, conv: str) -> tuple[FakeApi, DB, ChatLink, list[dict]]:
    """A conversation the route's link is in, and 500 replies to its root the cache never read."""
    api = FakeApi(convs={conv: [message(conv, 1, "the reader")]})
    db = DB()
    link = ChatLink(api, FakeTransport(), clock=FakeClock())
    asyncio.run(link.refresh())
    asyncio.run(link.catch_up(conv))
    monkeypatch.setattr(chat_link, "_active", link)
    monkeypatch.setattr(chat_link, "signed_in_account", lambda: (api.org, api.sub))
    return api, db, link, [{**message(conv, s, f"reply {s}"), "root": 1} for s in range(1, 501)]


def test_a_new_at_here_is_announced_once_and_a_reply_keeps_it_only_where_its_pointer_says_so(monkeypatch):
    from brindle import bus
    from brindle.daemon import routes_chat

    conv, here = "c_general", [{"here": True}]
    by = message(conv, 0, "")["by"]
    api = FakeApi(convs={conv: [message(conv, 1, "history", to=here)], "c_new": []})
    api.joined["c_new"] = 1765238400
    db = DB()
    link = ChatLink(api, FakeTransport(), clock=FakeClock())
    asyncio.run(link.refresh())
    asyncio.run(link.catch_up(conv))
    asyncio.run(link._since_joined("c_new"))                # a new channel: its log is still empty

    def announced():
        return [{k: v for k, v in e["payload"].items() if k not in ("org", "what", "conv", "at")}
                for e in bus.tail(db, kinds=("chat.changed",)) if e["payload"]["what"] == "here"]

    def pointer(seq, reply, **extra):
        return {"t": "thread", "seq": seq, "at": 1765238400 + seq, "by": by, "root": 1, "thread_seq": reply, **extra}

    assert announced() == []                                # what was there at the first read is history
    api.log["c_new"] += [message("c_new", 1, "welcome", to=here)]
    asyncio.run(link._since_joined("c_new"))
    api.log[conv] += [message(conv, 2, "ship it", to=here),
                      message(conv, 3, "my own", to=here, by={"kind": "person", "sub": "usr_me"}),
                      message(conv, 4, "the word @here alone"),
                      pointer(5, 1, here=True),
                      pointer(6, 2)]                        # a server that doesn't say
    asyncio.run(link._since_joined(conv))
    asyncio.run(link._since_joined(conv))                   # read again: nothing new to say
    assert announced() == [{"seq": 1}, {"seq": 2}, {"seq": 5, "root": 1, "reply": 1}]

    api.thread = lambda conv_, root, after=0, limit=50: {
        "replies": [{**message(conv, s, f"reply {s}", to=here), "root": 1} for s in (1, 2)], "more": False}
    monkeypatch.setattr(chat_link, "_active", link)
    monkeypatch.setattr(chat_link, "signed_in_account", lambda: (api.org, api.sub))
    page = asyncio.run(routes_chat.chat_thread({"conv": conv, "root": "1"}, {}))
    assert [m["to"] for m in page["messages"]] == [here, []]


@pytest.mark.variant("The same lines on state a new link inherits: a restart, a channel made meanwhile, a wiped cache")
def test_an_at_here_missed_while_the_link_was_down_is_announced_but_not_one_from_before_joining():
    from brindle import bus

    conv, here = "c_general", [{"here": True}]
    api = FakeApi(convs={conv: [message(conv, 1, "history", to=here)]})
    api.joined[conv] = 1765238402
    db = DB()

    def run_link(*convs, clock=None):
        link = ChatLink(api, FakeTransport(), clock=clock or FakeClock())
        asyncio.run(link.refresh())
        for each in convs:
            asyncio.run(link.catch_up(each))

    run_link(conv)
    # While it was down: a message here, and a channel made with one from before this person joined it.
    api.log[conv] += [message(conv, 2, "while it was down", to=here)]
    api.log["c_made"] = [message("c_made", 1, "before I joined", to=here), message("c_made", 2, "welcome", to=here)]
    api.members["c_made"] = True
    api.joined["c_made"] = 1765238402
    run_link(conv, "c_made")

    def announced():
        return [(e["payload"]["conv"], e["payload"]["seq"]) for e in bus.tail(db, kinds=("chat.changed",))
                if e["payload"]["what"] == "here"]

    assert announced() == [(conv, 2), ("c_made", 2)]
    # The cache is wiped (chat off and on, another sign-in) and everything is read again: all of it is history.
    chat_cache.forget_org(db, api.org)
    run_link(conv, "c_made", clock=FakeClock(1765238500.0))
    assert announced() == [(conv, 2), ("c_made", 2)]


@pytest.mark.parametrize("leave", [
    "removed",
    pytest.param("dropping", marks=pytest.mark.variant(
        "drop() moves the epoch before it deletes the row: the row alone does not show the person left")),
    pytest.param("rejoined", marks=pytest.mark.variant(
        "left and joined again while the page was read: being a member now is not the membership it was read for")),
])
def test_opening_a_long_thread_reads_no_more_pages_once_the_person_left_the_conversation(monkeypatch, leave):
    from brindle.daemon import routes_chat
    from brindle.service.errors import ServiceError

    conv = "c_general"
    api, db, link, replies = _long_thread(monkeypatch, conv)
    reads = []

    def thread(conv_: str, root: int, after: int = 0, limit: int = 50) -> dict:
        reads.append(after)
        if leave == "removed":
            chat_cache.forget_conv(db, ORG, conv)   # removed while the first page was read (section 5.15)
        else:
            link._moved_on(conv)                    # drop() has begun; the database thread hasn't deleted its row yet
            if leave == "rejoined":
                link.members.add(conv)
        later = [r for r in replies if r["seq"] > after]
        return {"replies": later[:limit], "more": len(later) > limit}

    api.thread = thread
    with pytest.raises(ServiceError) as refused:
        asyncio.run(routes_chat.chat_thread({"conv": conv, "root": "1"}, {}))

    assert refused.value.code == "not_a_member"
    assert reads == [0]
    assert chat_cache.thread_head(db, ORG, conv, 1) == 0


def test_opening_a_long_thread_announces_the_pages_it_cached_before_a_later_one_failed(monkeypatch):
    from brindle import bus
    from brindle.daemon import routes_chat

    conv = "c_general"
    api, db, link, replies = _long_thread(monkeypatch, conv)

    def thread(conv_: str, root: int, after: int = 0, limit: int = 50) -> dict:
        if after:
            raise ChatError(503, "unavailable")
        return {"replies": replies[:limit], "more": True}

    api.thread = thread
    page = asyncio.run(routes_chat.chat_thread({"conv": conv, "root": "1"}, {}))

    assert page["stale"] and chat_cache.thread_head(db, ORG, conv, 1) == 100
    changed = [e["payload"] for e in bus.tail(db, kinds=("chat.changed",))]
    assert {"what": "message", "conv": conv, "root": 1}.items() <= changed[-1].items()


def test_an_edit_applied_while_the_first_thread_page_is_read_is_not_lost_to_that_page(monkeypatch):
    from brindle.daemon import routes_chat

    conv = "c_general"
    api, db, link, stale, edit = _uncached_thread(conv)
    monkeypatch.setattr(chat_link, "_active", link)
    monkeypatch.setattr(chat_link, "signed_in_account", lambda: (api.org, api.sub))
    fresh = api.thread

    def thread(conv_: str, root: int, after: int = 0, limit: int = 50) -> dict:
        api.thread = fresh
        api.log[conv].append(edit)          # applied while the first page is read: that page predates it
        chat_cache.note_head(db, ORG, conv, 3)
        asyncio.run(link.catch_up(conv))    # the reply is not cached yet: its read waits for the thread
        return {"replies": [stale]}

    api.thread = thread
    loop = asyncio.new_event_loop()
    link._loop = loop                       # the link's own loop, which the route asks to read the edit again
    try:
        asyncio.run(routes_chat.chat_thread({"conv": conv, "root": "1"}, {}))

        async def scheduled() -> None:      # a request of the route's ran first on the loop: a catch-up started
            if conv in link._catching:
                await link._catching[conv]

        loop.run_until_complete(scheduled())
    finally:
        loop.close()

    [cached] = chat_cache.messages(db, ORG, conv, thread=1)
    assert cached["message"]["text"] == "the reply"
    assert chat_cache.pending_rereads(db, ORG, conv) == []


def test_a_first_thread_page_applied_between_the_absence_check_and_settling_keeps_the_read(monkeypatch):
    conv = "c_general"
    api, db, link, stale, edit = _uncached_thread(conv)
    api.log[conv].append(edit)
    chat_cache.note_head(db, ORG, conv, 3)
    messages = chat_cache.messages

    def held_then_page(db_, org, conv_, after=0, limit=100, thread=0):
        found = messages(db_, org, conv_, after, limit, thread)
        if thread == 1 and not found:       # the route's page, read before the edit, lands right after the check
            chat_cache.apply_thread(db_, org, conv_, 1, {"replies": [stale]}, asked=2)
        return found

    monkeypatch.setattr(chat_cache, "messages", held_then_page)
    asyncio.run(link.catch_up(conv))
    monkeypatch.setattr(chat_cache, "messages", messages)
    asyncio.run(link.catch_up(conv))

    [cached] = chat_cache.messages(db, ORG, conv, thread=1)
    assert cached["message"]["text"] == "the reply"
    assert chat_cache.pending_rereads(db, ORG, conv) == []


@pytest.mark.variant("a generic 404 on either edit endpoint used to revoke the entire conversation")
@pytest.mark.parametrize("root", [0, 1])
def test_missing_thread_or_message_keeps_membership_and_queued_send_until_revoked(root):
    from brindle import plan_outbox

    conv = "c_general"
    edit = {"t": "edit", "seq": 2, "target": 1, "root": root}
    api = FakeApi(convs={conv: [message(conv, 1, "original"), edit]})
    db = DB()
    chat_cache.apply_events(db, ORG, conv, api.log[conv][:1], head=2)
    if root:
        chat_cache.apply_thread(db, ORG, conv, root, {"replies": [{**message(conv, 1, "reply"), "root": root}]})
    plan_outbox.queue_chat(db, api.sub, f"{ORG}/{conv}", ("draft", "/messages", {"text": "queued"}))
    link = ChatLink(api, FakeTransport(), clock=FakeClock())
    link.members.add(conv)
    refusal = ChatError(404, "http_404")

    def refused(*args):
        raise refusal

    api.around = api.thread = refused
    asyncio.run(link.catch_up(conv))
    assert conv in link.members
    assert cached(db, conv) == [1, 2]
    assert plan_outbox.chat_row(db, api.sub, f"{ORG}/", "draft")["state"] == "waiting"
    assert chat_cache.pending_rereads(db, ORG, conv) == [(root, 1)]

    refusal = ChatError(403, "not_a_member")
    asyncio.run(link.catch_up(conv))
    assert conv not in link.members
    assert cached(db, conv) == []
    assert chat_cache.pending_rereads(db, ORG, conv) == []
    assert plan_outbox.chat_row(db, api.sub, f"{ORG}/", "draft")["state"] == "refused"


@pytest.mark.variant("A Slack link change must refresh both the linked flag and channel details without a repo change")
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


class LinksApi(FakeApi):
    """A server whose bootstrap rows carry each channel's links, and whose conversation read can be down."""

    def __init__(self, **kw) -> None:
        super().__init__(**kw)
        self.down = False
        self.answers: list[dict] = []           # answers given before the conversation as it stands

    def bootstrap(self) -> dict:
        boot = super().bootstrap()
        boot["conversations"] = [{**row, **self.convs.get(row["conv"], {})} for row in boot["conversations"]]
        return boot

    def conversation(self, conv: str) -> dict:
        if self.down:
            raise OSError("unreachable")
        if self.answers:
            return {"conversation": {"conv": conv, "type": "channel", **self.answers.pop(0)}}
        return super().conversation(conv)


def test_failed_link_refresh_after_an_unlink_stops_sharing_across_a_restart_until_the_conversation_is_read():
    """A conv event moves ``have`` past it before the conversation is read again: a read that failed left
    the unlinked repository's link in the cache, and the repository went on sharing with the org."""
    repo = "github.com/acme/app"
    api = LinksApi(convs={"c_general": [message("c_general", 1, "hello")]})
    api.convs["c_general"] = {"name": "general", "links": [repo], "version": 1}
    db = DB()
    asyncio.run(ChatLink(api, FakeTransport(FakeConnection([])), clock=FakeClock()).resume())
    assert chat_cache.repo_linked(db, ORG, repo)

    # The repository is unlinked on the server; the conv event arrives while the conversation can't be read.
    api.convs["c_general"] = {"name": "general", "links": [], "version": 2}
    api.log["c_general"].append({"t": "conv", "seq": 2, "at": 1765238402,
                                 "by": {"kind": "person", "sub": "usr_admin"}, "changed": ["links"]})
    api.down = True
    chat_cache.apply_events(db, ORG, "c_general", [], head=2)
    first = ChatLink(api, FakeTransport(), clock=FakeClock())
    first.members.add("c_general")
    asyncio.run(first.catch_up("c_general"))
    assert chat_cache.conv_row(db, ORG, "c_general")["have"] == 2
    assert not chat_cache.repo_linked(db, ORG, repo)            # the cached link is unknown now

    again = ChatLink(api, FakeTransport(), clock=FakeClock())    # a restart, the server still unreachable
    again.members.add("c_general")
    asyncio.run(again.catch_up("c_general"))
    assert not chat_cache.repo_linked(DB(), ORG, repo)

    # Answers that leave the cached links as they were reconcile nothing: one without links, one older.
    api.down = False
    for answer in ({"name": "general", "version": 2}, {"name": "general", "links": [repo], "version": 0}):
        api.answers = [answer]
        partial = ChatLink(api, FakeTransport(), clock=FakeClock())
        partial.members.add("c_general")
        asyncio.run(partial.catch_up("c_general"))
        assert not chat_cache.repo_linked(db, ORG, repo)

    last = ChatLink(api, FakeTransport(), clock=FakeClock())
    last.members.add("c_general")
    asyncio.run(last.catch_up("c_general"))
    assert json.loads(chat_cache.conv_row(db, ORG, "c_general")["row"])["links"] == []
    assert chat_cache.pending_rereads(db, ORG, "c_general") == []


def test_uc41_a_request_event_in_the_conversation_tells_an_open_card_of_a_request_this_person_is_no_party_to():
    # The owner completes planner-bot's request to them: the member, in the channel but neither its sender nor
    # its assignee, has no person event for it, only the conversation's `request` event.
    from brindle import bus

    done = {"t": "request", "seq": 2, "at": 1765238402, "by": {"kind": "person", "sub": "usr_owner"},
            "request": "wr_1", "state": "completed", "action": "complete", "req": "wr_1"}
    api = FakeApi(convs={"c_general": [message("c_general", 1, "the changelog entry"), done]})
    db = DB()
    link = ChatLink(api, FakeTransport(FakeConnection([])), clock=FakeClock())

    def told() -> list[tuple]:
        return [(e["payload"].get("request"), e["payload"].get("conv")) for e in bus.tail(db, kinds=("chat.changed",))
                if e["payload"].get("what") == "request"]

    async def scenario() -> None:
        await link.resume()
        assert told() == [("wr_1", "c_general")]
        # A party's person log names it too: for a conversation the link holds, that is the same news, and an
        # open card told twice reads the request twice from the server.
        await link.on_person_event({"seq": 1, "t": "request", "request": "wr_1", "state": "completed",
                                    "conv": "c_general", "action": "complete"})
        await link.on_person_event({"seq": 2, "t": "request", "request": "wr_2", "state": "submitted",
                                    "conv": "c_elsewhere", "action": "create"})
        await link.stop()

    asyncio.run(scenario())
    assert told() == [("wr_1", "c_general"), ("wr_2", "c_elsewhere")]


def test_c2_mention_event_reads_inbox_and_stale_mention_bootstrap_respects_reads(monkeypatch):
    # The server's word on a mention (spec.md 5.7, 5.9): a `read` event with the new count at the same
    # marker, and an `inbox` event, which has the Inbox feed read at once rather than at the next poll.
    from brindle import inbox_team

    polls: list[bool] = []
    monkeypatch.setattr(inbox_team, "poll", lambda db, **_: polls.append(True) or True)
    db = DB()
    events = [message("c_general", n, f"m{n}") for n in (1, 2, 3)]
    chat_cache.apply_events(db, ORG, "c_general", events, head=3)
    chat_cache.set_read(db, ORG, "c_general", 2, 0)

    class Server(GatedBootstrapApi):
        def bootstrap(self):
            boot = super().bootstrap()
            boot["conversations"][0].update(read_seq=2, mentions=1)
            return boot

    api = Server(convs={"c_general": events})
    link = ChatLink(api, FakeTransport(), clock=FakeClock())

    def marker():
        row = chat_cache.conv_row(db, ORG, "c_general")
        return row["read_seq"], row["mentions"]

    async def scenario() -> None:
        await link.on_person_event({"seq": 1, "t": "read", "conv": "c_general", "read_seq": 2, "mentions": 1})
        await link.on_person_event({"seq": 2, "t": "inbox", "conv": "c_general"})
        await link.on_person_event({"seq": 3, "t": "read", "conv": "c_general", "read_seq": 1, "mentions": 0})
        assert marker() == (2, 1)  # an older marker moves nothing back
        for seq, read_seq, counts in ((4, 2, [0]), (5, 2, [1, 0]), (7, 3, [0])):
            asked, answer = api.gate()
            refresh = asyncio.create_task(link.refresh())
            try:
                await asyncio.to_thread(asked.wait)
                # The second request starts and ends at zero despite an intervening mention.
                for event_seq, count in enumerate(counts, seq):
                    await link.on_person_event({"seq": event_seq, "t": "read", "conv": "c_general",
                                                "read_seq": read_seq, "mentions": count})
                    assert marker() == (read_seq, count)
            finally:
                answer.set()
                await refresh
            assert marker() == (read_seq, 0)
            if len(counts) == 2:
                # A fresh count at the same marker is authoritative.
                await link.refresh()
                assert marker() == (2, 1)
        await link.refresh()
        assert marker() == (3, 0)  # an older marker never is
        await link.stop()

    asyncio.run(scenario())
    assert polls == [True]


def test_a_held_inbox_read_delays_no_later_event_and_queues_one_more_pass(monkeypatch):
    from brindle import bus, inbox_team

    polls: list[bool] = []
    started, release, finished = threading.Event(), threading.Event(), threading.Event()

    def poll(db, **_):
        polls.append(True)
        if len(polls) == 1:
            started.set()
            released = release.wait(5)  # bounded: a link that waits on the read fails rather than hangs
            finished.set()
            if released:
                raise OSError("a failed read loses neither the queued pass nor the link")
        return True

    monkeypatch.setattr(inbox_team, "poll", poll)
    db = DB()
    chat_cache.apply_events(db, ORG, "c_general", [message("c_general", 1, "hi")], head=1)
    link = ChatLink(FakeApi(convs={"c_general": []}), FakeTransport(), clock=FakeClock())

    async def scenario() -> None:
        await link.on_person_event({"seq": 1, "t": "inbox", "conv": "c_general"})
        await asyncio.to_thread(started.wait)
        for seq in (2, 3):
            await link.on_person_event({"seq": seq, "t": "inbox", "conv": "c_general"})
        await link.on_person_event({"seq": 4, "t": "read", "conv": "c_general", "read_seq": 1, "mentions": 2})
        assert not finished.is_set()
        assert chat_cache.conv_row(db, ORG, "c_general")["mentions"] == 2
        assert "read" in [e["payload"]["what"] for e in bus.tail(db, kinds=("chat.changed",))]
        release.set()
        await asyncio.wait(link._inbox_reads.values())
        await link.stop()

    asyncio.run(scenario())
    assert len(polls) == 2


@pytest.mark.parametrize("retire", [
    # The daemon stops while an account switch is still waiting the read out.
    pytest.param("shutdown", marks=pytest.mark.variant("a cancelled switch must not abandon the old link")),
    pytest.param("off", marks=pytest.mark.variant("chat switched off leaves the link running")),
    pytest.param("unstarted", marks=pytest.mark.variant("switched off before the read's task first runs")),
])
def test_a_held_inbox_read_publishes_nothing_once_its_account_or_chat_is_gone(monkeypatch, retire):
    from brindle import bus, inbox_team
    from brindle.pro import review_queue

    started, release = threading.Event(), threading.Event()
    calls: list[bool] = []

    class Library:
        def call(self, *_, **__):
            calls.append(True)
            started.set()
            release.wait(5)
            return 200, {"items": [{"kind": "mention", "id": "n1"}]}

    monkeypatch.setattr(review_queue, "account", lambda *_: (Library(), "usr_old", "token"))
    monkeypatch.setattr(inbox_team, "_rows", lambda body: body["items"])
    monkeypatch.setattr(inbox_team, "_seen", {})
    db = DB()
    link = ChatLink(FakeApi(), FakeTransport(), clock=FakeClock())

    def unpublished() -> None:
        assert calls == ([] if retire == "unstarted" else [True])
        assert not bus.tail(db, kinds=("inbox.changed",))
        assert "usr_old" not in inbox_team._seen

    async def scenario() -> None:
        await link.on_person_event({"seq": 1, "t": "inbox"})    # its task has not had a turn yet
        if retire != "unstarted":
            await asyncio.to_thread(started.wait)
        if retire != "shutdown":
            await link.on_person_event({"seq": 2, "t": "inbox"})    # queued: retired with the switch-off
            await link.switched_off("chat_off")
            await link.on_person_event({"seq": 3, "t": "inbox"})    # asked while off: not taken
            release.set()
            await asyncio.gather(*link._inbox_reads.values())
            unpublished()   # while the link still runs: stopping it would hide a read left active
            await link.stop()
            return
        retiring, joined = asyncio.Event(), asyncio.Event()
        stop_link = link.stop

        async def retire_link() -> None:
            retiring.set()
            await stop_link()

        link.stop = retire_link
        monitor = AccountLink()
        monitor.link, monitor._identity = link, (ORG, "usr_old")
        monitor._task = asyncio.create_task(monitor._switch(None))
        await retiring.wait()
        old = monitor._retiring

        async def join() -> None:       # runs only once ``monitor.stop`` waits for the retirement
            joined.set()
            await old

        monitor._retiring = join()
        stop = asyncio.create_task(monitor.stop())  # cancels the switch
        await asyncio.wait([stop, asyncio.create_task(joined.wait())], return_when=asyncio.FIRST_COMPLETED)
        assert joined.is_set() and not stop.done()  # the read is waited out, not left running unowned
        release.set()
        await stop

    asyncio.run(scenario())
    unpublished()


class SettingsApi(FakeApi):
    """The organization's chat settings as an admin leaves them. With Team chat off the server's gate
    answers ``chat_off`` to the bootstrap and to the person log alike."""

    def __init__(self, **kw) -> None:
        super().__init__(**kw)
        self.settings = {"team_chat": True, "private_channels": True}

    def bootstrap(self) -> dict:
        boot = super().bootstrap()
        if not self.settings["team_chat"]:
            raise ChatError(403, "chat_off")
        return {**boot, "settings": dict(self.settings)}

    def person_events(self, after: int) -> dict:
        if not self.settings["team_chat"]:
            raise ChatError(403, "chat_off")
        return super().person_events(after)

    def change(self, seq: int, **settings) -> dict:
        """An admin's change: the settings, the person log's `settings` event, and its thin event."""
        self.settings.update(settings)
        self.person.append({"seq": seq, "t": "settings", "changed": list(settings)})
        return {"v": 1, "org": ORG, "person": "usr_me", "seq": seq, "t": "settings"}


@pytest.mark.parametrize("failure", [
    pytest.param("person_events", marks=pytest.mark.variant(
        "a failed fetch must reconnect even when no second wake arrives to start another read"
    )),
    pytest.param("bootstrap", marks=pytest.mark.variant("a fetched settings event can fail during application")),
])
def test_person_single_wake_recovers_lost_access_after_transient_failure(failure):
    api = SettingsApi(convs={"c_general": []})
    db = DB()
    original = FakeConnection([])

    class Link(ChatLink):
        failed = False

        async def _server(self, fn, *args):
            if api.person and not self.failed and fn == getattr(api, failure):
                self.failed = True
                raise ChatError(503, "unavailable")
            return await super()._server(fn, *args)

    link = Link(api, FakeTransport(FakeConnection([])), clock=FakeClock())

    async def scenario():
        await link.refresh()
        link._conn = original
        assert "c_general" in link.members
        api.members["c_general"] = False
        event = api.change(1, private_channels=False)
        await link.handle(json.dumps({"type": "data", "event": event}))
        await link._person
        assert link.failed and chat_cache.person(db, ORG, "cursor") == 0
        assert original.closed and link._dropped
        await link.resume()

    asyncio.run(scenario())
    assert "c_general" not in link.members
    assert chat_cache.conv_row(db, ORG, "c_general") is None
    assert chat_cache.person(db, ORG, "cursor") == 1


@pytest.mark.variant("An admin switching chat off and back on must restore membership on the same link")
def test_settings_off_1_2_a_settings_event_reads_the_bootstrap_again_and_follows_the_switch():
    # An admin's change reaches a member as a `settings` person event (server.md, PersonEvent): the
    # member's create form and sidebar follow it. Switched off, the person log itself is refused, and that
    # refusal switches the link off; switched on again, the next person event brings it back.
    api = SettingsApi(convs={"c_general": [message("c_general", 1, "hi")]})
    db = DB()
    link = ChatLink(api, FakeTransport(), clock=FakeClock())

    async def heard(thin: dict) -> None:
        await link.on_thin_event(thin)
        await link._person

    async def scenario() -> None:
        await link.refresh()
        await heard(api.change(1, private_channels=False))
        assert chat_cache.person(db, ORG, "settings")["private_channels"] is False

        await heard(api.change(2, team_chat=False))
        assert link.off == "chat_off"
        assert chat_cache.conv_row(db, ORG, "c_general") is None

        await heard(api.change(3, team_chat=True))
        assert link.off is None and link.members == {"c_general"}
        await link.stop()

    asyncio.run(scenario())


class GatedBootstrapApi(SettingsApi):
    """Each bootstrap reads the settings as they stand; one the test gated (``gate``, in call order)
    then waits inside the server call until the test lets it answer."""

    def __init__(self, **kw) -> None:
        super().__init__(**kw)
        self.gates: list[tuple[threading.Event, threading.Event]] = []
        self.made: list[threading.Event] = []
        self.head = 0                               # the person log's head, as the bootstrap's `me` gives it

    def gate(self) -> tuple[threading.Event, threading.Event]:
        """The next bootstrap's gate: (it has read the settings, let it answer)."""
        gate = (threading.Event(), threading.Event())
        self.gates.append(gate)
        self.made.append(gate[1])
        return gate

    def open_all(self) -> None:
        """Every gate let go, so a failed assertion leaves no server thread for the loop to wait on."""
        for answer in self.made:
            answer.set()

    def bootstrap(self) -> dict:
        gate = self.gates.pop(0) if self.gates else None
        try:
            boot = super().bootstrap()
            return {**boot, "me": {**boot["me"], "head": self.head}}
        finally:
            if gate:
                gate[0].set()
                gate[1].wait()


@pytest.mark.variant("a newer bootstrap retires removal markers without changing the chat generation")
def test_overlapping_removal_late_bootstrap_preserves_newer_memberships():
    api = GatedBootstrapApi(convs={"c_gone": [], "c_back": []})
    db = DB()
    link = ChatLink(api, FakeTransport(), clock=FakeClock())

    async def scenario():
        await link.refresh()
        asked, answer = api.gate()
        first = asyncio.create_task(link.refresh())
        try:
            await asyncio.to_thread(asked.wait)
            for seq, conv in enumerate(("c_gone", "c_back"), 1):
                api.members[conv] = False
                await link.on_person_event({"seq": seq, "t": "member", "conv": conv, "change": "removed"})
            # B sees a real rejoin and retires both removal markers before A answers.
            api.members["c_back"] = True
            await link.refresh()
            assert link.members == {"c_back"}
        finally:
            answer.set()
            await first
            await link.stop()
        assert {row["conv"] for row in chat_cache.convs(db, ORG)} == {"c_back"}
        assert link.members == {"c_back"}

    asyncio.run(scenario())


@pytest.mark.parametrize("initially_on", [
    pytest.param(True, marks=pytest.mark.variant("a late successful bootstrap must not restore the deleted cache")),
    False,
])
def test_stale_bootstrap_read_before_chat_off_answers_while_a_newer_one_brings_chat_back(initially_on):
    api = GatedBootstrapApi(convs={"c_general": [message("c_general", 1, "hi")]})
    db = DB()
    link = ChatLink(api, FakeTransport(), clock=FakeClock())

    async def run() -> None:
        try:
            await scenario()
        finally:
            api.open_all()

    async def scenario() -> None:
        # A reads either a successful bootstrap or a refusal before B completes shutdown.
        api.settings["team_chat"] = initially_on
        read_a, answer_a = api.gate()
        stale = asyncio.create_task(link.settings_changed())
        await asyncio.to_thread(read_a.wait)
        # B: an admin switches Team chat off; that settings event's bootstrap is refused.
        api.settings["team_chat"] = False
        await link.settings_changed()
        # C: switched on again; its bootstrap has read chat on and waits to answer.
        api.settings["team_chat"] = True
        read_c, answer_c = api.gate()
        fresh = asyncio.create_task(link.settings_changed())
        await asyncio.to_thread(read_c.wait)

        # A answers now: older than B's switch, it brings nothing back, and it switches nothing off again.
        answer_a.set()
        await stale
        assert link.off == "chat_off" and link.members == set()
        assert chat_cache.conv_row(db, ORG, "c_general") is None

        # C, read after the switch, is the newer word: chat comes back.
        answer_c.set()
        await fresh
        assert link.off is None and link.members == {"c_general"}
        assert chat_cache.conv_row(db, ORG, "c_general") is not None
        await link.stop()

    asyncio.run(run())


@pytest.mark.variant("a stale person log page must leave the cursor cleared so later reactivation starts at the new head")
def test_stale_bootstrap_under_a_person_log_page_moves_no_cursor_and_reactivation_reads_from_the_new_head():
    api = GatedBootstrapApi(convs={"c_general": [message("c_general", 1, "hi")]})
    db = DB()
    link = ChatLink(api, FakeTransport(), clock=FakeClock())

    async def run() -> None:
        try:
            await scenario()
        finally:
            api.open_all()

    async def scenario() -> None:
        await link.refresh()
        assert chat_cache.person(db, ORG, "cursor") == 0
        # The person log's page: added to c_new (its refresh's bootstrap answers late), then a read marker.
        api.log["c_new"], api.members["c_new"] = [message("c_new", 1, "new")], True
        api.person = [{"seq": 1, "t": "member", "conv": "c_new", "change": "added"},
                      {"seq": 2, "t": "read", "conv": "c_general", "read_seq": 1}]
        read_a, answer_a = api.gate()
        log_page = asyncio.create_task(link.read_person_log())
        await asyncio.to_thread(read_a.wait)
        # Team chat is switched off meanwhile; the switch deletes the cache, cursor included.
        api.settings["team_chat"] = False
        await link.settings_changed()

        answer_a.set()
        await log_page
        assert chat_cache.person(db, ORG, "cursor") is None

        # Switched on again later: the person log is read from the head the new bootstrap gives.
        api.settings["team_chat"], api.head = True, 7
        await link.settings_changed()
        assert link.off is None and chat_cache.person(db, ORG, "cursor") == 7
        await link.stop()

    asyncio.run(run())


@pytest.mark.variant("a busy person log reader must preserve the reactivation wake received while its bootstrap was pending")
def test_stale_bootstrap_under_a_person_log_page_keeps_the_chat_on_event_heard_meanwhile():
    api = GatedBootstrapApi(convs={"c_general": [message("c_general", 1, "hi")]})
    db = DB()
    link = ChatLink(api, FakeTransport(), clock=FakeClock())

    async def run() -> None:
        try:
            await scenario()
        finally:
            api.open_all()

    async def scenario() -> None:
        await link.refresh()
        # A person event wakes the person log: added to c_new, whose refresh's bootstrap answers late.
        api.log["c_new"], api.members["c_new"] = [message("c_new", 1, "new")], True
        api.person = [{"seq": 1, "t": "member", "conv": "c_new", "change": "added"}]
        read_a, answer_a = api.gate()
        await link.on_thin_event({"v": 1, "org": ORG, "person": "usr_me", "seq": 1, "t": "member"})
        reader = link._person
        await asyncio.to_thread(read_a.wait)
        # Team chat is switched off meanwhile, then on again: that `settings` event reaches the reader
        # still busy with the stale page.
        api.settings["team_chat"] = False
        await link.settings_changed()
        api.head = 5
        await link.on_thin_event(api.change(2, team_chat=True))

        answer_a.set()
        await reader
        assert link.off is None and link.members == {"c_general", "c_new"}
        assert chat_cache.person(db, ORG, "cursor") == 5
        await link.stop()

    asyncio.run(run())


class HeldUnsubscribeConnection(FakeConnection):
    """Live; an unsubscribe frame waits inside its send until the test lets it go."""

    def __init__(self) -> None:
        super().__init__([])
        self.holding, self.release = asyncio.Event(), asyncio.Event()

    async def send(self, text: str) -> None:
        if json.loads(text).get("type") == "unsubscribe":
            self.holding.set()
            await self.release.wait()
        await super().send(text)


@pytest.mark.variant("A late unsubscribe must neither delay eviction nor remove the replacement subscription")
def test_drop_purges_and_publishes_before_blocked_unsubscribe_and_preserves_rejoin():
    from brindle import bus

    conv, db = "c_general", DB()
    api = FakeApi(convs={conv: [message(conv, 1, "old")]})
    conn = HeldUnsubscribeConnection()
    link = ChatLink(api, FakeTransport(), clock=FakeClock())

    async def scenario() -> None:
        link._conn = conn
        await link.refresh()
        await link._catching[conv]
        assert cached(db, conv) == [1]
        [old] = link._subs
        dropping = asyncio.create_task(link.drop(conv))
        try:
            await conn.holding.wait()
            assert chat_cache.conv_row(db, ORG, conv) is None and not cached(db, conv)
            changed = [e["payload"] for e in bus.tail(db, kinds=("chat.changed",))]
            assert {"what": "conv", "conv": conv}.items() <= changed[-1].items()
            api.log[conv] = []
            await link.refresh()
            [new] = link._subs
            assert new != old
        finally:
            conn.release.set()
            await dropping
            link._conn = None
            await link.stop()
        assert chat_cache.conv_row(db, ORG, conv) is not None
        assert link._subs == {new: conv}
        assert conn.sent[-1] == {"type": "unsubscribe", "id": old}

    asyncio.run(scenario())


@pytest.mark.parametrize("already_off", [False, True])
def test_person_reader_reactivates_after_a_wake_during_shutdown(already_off):
    api = GatedBootstrapApi(convs={"c_general": [message("c_general", 1, "hi")]})
    conn = HeldUnsubscribeConnection()
    link = ChatLink(api, FakeTransport(), clock=FakeClock())

    async def scenario() -> None:
        if not already_off:
            link._conn = conn
        await link.refresh()
        if already_off:
            await link.switched_off("chat_off")
            read, _ = api.gate()
        try:
            await link.on_thin_event(api.change(1, team_chat=False))
            reader = link._person
            if already_off:
                await asyncio.to_thread(read.wait)
            else:
                await conn.holding.wait()
            api.head = 2
            await link.on_thin_event(api.change(2, team_chat=True))
        finally:
            conn.release.set()
            api.open_all()
        await reader
        assert link.off is None and link.members == {"c_general"}
        link._conn = None
        await link.stop()

    asyncio.run(scenario())


@pytest.mark.variant("a late bootstrap must not subscribe a new conversation while shutdown is sending unsubscribe")
def test_stale_bootstrap_answering_while_chat_off_lets_go_of_subscriptions_joins_no_conversation():
    api = GatedBootstrapApi(convs={"c_general": [message("c_general", 1, "hi")]})
    conn = HeldUnsubscribeConnection()
    link = ChatLink(api, FakeTransport(), clock=FakeClock())

    async def scenario() -> None:
        link._conn = conn
        await link.refresh()
        assert set(link._subs.values()) == {"c_general"}

        # A: the person is added to c_new; that refresh's bootstrap lists it, and answers late.
        api.log["c_new"], api.members["c_new"] = [message("c_new", 1, "new")], True
        read_a, answer_a = api.gate()
        stale = asyncio.create_task(link.refresh())
        await asyncio.to_thread(read_a.wait)
        # Team chat is switched off; the switch's unsubscribe is held on the socket.
        api.settings["team_chat"] = False
        off = asyncio.create_task(link.settings_changed())
        await conn.holding.wait()

        answer_a.set()
        await stale
        conn.release.set()
        await off
        assert link.off == "chat_off"
        assert [c for c in link._subs.values() if c] == []
        assert not any(f.get("type") == "subscribe" and f["channel"] == channel(ORG, "c_new") for f in conn.sent)
        link._conn = None
        await link.stop()

    asyncio.run(scenario())


class EndedConnection(FakeConnection):
    """Live until the test's last frame: the server, rechecking, ends the person's own subscription
    because Team chat was switched off meanwhile."""

    def __init__(self, api: SettingsApi) -> None:
        super().__init__([])
        self.api = api

    async def send(self, text: str) -> None:
        await super().send(text)
        frame = json.loads(text)
        if frame.get("type") == "subscribe" and "/p/" in frame["channel"]:
            self.frames.append(json.dumps({"type": "subscribe_error", "id": frame["id"]}))

    async def recv(self) -> str | None:
        if self.frames:
            self.api.settings["team_chat"] = False
        return await super().recv()


@pytest.mark.variant("A server-ended subscription must disable the link even when settings were already off")
def test_settings_off_2_ended_subscription_switches_off_then_catchup_recovers_after_reactivation():
    api = SettingsApi(convs={"c_general": [message("c_general", 1, "hi")]})
    db = DB()
    conn = EndedConnection(api)
    waits: list[float] = []

    class Replacement(FakeConnection):
        closed_by_fetch = False

        async def recv(self):
            await link._catching["c_general"]
            # Observe the socket before resume's unconditional close, even on a broken link.
            self.closed_by_fetch = self.closed
            return None

    class Link(ChatLink):
        async def _server(self, fn, *args):
            if self._conn is replacement and fn == api.events:
                raise OSError("offline")
            return await super()._server(fn, *args)

    async def wait(seconds: float) -> None:
        waits.append(seconds)
        if len(waits) == 1:
            assert link.off == "chat_off" and chat_cache.conv_row(db, ORG, "c_general") is None
            api.settings["team_chat"] = True
        elif len(waits) == 2:
            assert replacement.closed_by_fetch
        else:
            link._stopping = True

    replacement = Replacement([])
    link = Link(api, FakeTransport(conn, replacement, FakeConnection([])), clock=FakeClock(), wait=wait)

    async def scenario() -> None:
        await link.run()
        await link.stop()

    asyncio.run(scenario())
    assert waits == [RECHECK, *live_docs.BACKOFF[:2]]
    assert cached(db, "c_general") == [1]


class RefusingConnection(FakeConnection):
    """A server that ends the person's own subscription each time it is made, while chat stays on (its
    recheck fails closed), at most ``times`` times; otherwise live until the link closes it."""

    def __init__(self, times: int = 4) -> None:
        super().__init__([])
        self.times = times
        self.poked = asyncio.Event()

    async def send(self, text: str) -> None:
        await super().send(text)
        frame = json.loads(text)
        if frame.get("type") == "subscribe" and "/p/" in frame["channel"] and self.times:
            self.times -= 1
            self.frames.append(json.dumps({"type": "subscribe_error", "id": frame["id"]}))
            self.poked.set()

    async def recv(self) -> str | None:
        while not self.frames and self.times and not self.closed:
            self.poked.clear()
            await self.poked.wait()
        return self.frames.pop(0) if self.frames else None

    async def close(self, code: int = 1000) -> None:
        await super().close(code)
        self.poked.set()


class RefusedThenClosedConnection(FakeConnection):
    """Confirms the conversation's subscription, refuses the person's, and closes at once: the socket's
    end is read before the refused subscription's own refresh has finished."""

    def __init__(self) -> None:
        super().__init__([])

    async def send(self, text: str) -> None:
        await super().send(text)
        frame = json.loads(text)
        if frame.get("type") == "subscribe":
            kind = "subscribe_error" if "/p/" in frame["channel"] else "subscribe_success"
            self.frames.append(json.dumps({"type": kind, "id": frame["id"]}))


@pytest.mark.parametrize("server", [
    pytest.param(RefusingConnection, marks=pytest.mark.variant(
        "A server that keeps the socket open after refusal must not trigger repeated subscriptions on it")),
    RefusedThenClosedConnection,
])
def test_hold_a_person_subscription_the_server_keeps_ending_is_not_made_again_in_a_spin(server):
    api = SettingsApi(convs={"c_general": []})
    conns = [server() for _ in range(3)]
    waits: list[float] = []

    async def wait(seconds: float) -> None:
        waits.append(seconds)
        if len(waits) == 3:
            link._stopping = True

    link = ChatLink(api, FakeTransport(*conns), clock=FakeClock(), wait=wait)

    async def scenario() -> None:
        await link.run()
        await link.stop()

    asyncio.run(scenario())
    assert [sum(f["type"] == "subscribe" and "/p/" in f["channel"] for f in c.sent) for c in conns] == [1, 1, 1]
    assert waits == list(chat_link.live_docs.BACKOFF[:3])      # the backoff grows: no reconnect every second


@pytest.mark.variant("a drop that publishes nothing leaves the app showing the link as live")
def test_a_live_link_that_drops_tells_the_app_it_is_not_live():
    """The app reads the link's state again only on this event: without it, old messages look current."""
    from brindle import bus

    db, seen = DB(), []

    async def wait(seconds: float) -> None:
        seen.append((bus.tail(db, limit=10_000)[-1]["payload"].get("what"), link.live))
        link._stopping = True

    link = ChatLink(FakeApi(convs={"c_general": []}), FakeTransport(FakeConnection([])), clock=FakeClock(), wait=wait)

    async def scenario() -> None:
        await link.run()
        await link.stop()

    asyncio.run(scenario())
    states = [e for e in bus.tail(db, limit=10_000) if e["payload"].get("what") == "state"]
    assert seen == [("state", False)] and len(states) == 3      # the bootstrap, live, dropped


def test_person_refresh_failure_closes_only_the_refused_socket():
    link = ChatLink(DownApi(), FakeTransport(), clock=FakeClock())

    async def scenario() -> None:
        for replacement in (None, FakeConnection([])):
            conn = link._conn = RefusedThenClosedConnection()
            link.live = True
            link._dropped = False
            await link._subscribe("", chat_link.person_channel(ORG, "usr_me"))
            await link.handle(await conn.recv())
            assert link._dropped
            if replacement is not None:
                # A new connection takes over before the background refresh starts.
                link._conn = replacement
                link._dropped = False
            await asyncio.gather(*link._tasks)
            assert conn.closed
            if replacement is not None:
                assert not replacement.closed and not link._dropped

    asyncio.run(scenario())


class ConversationRefusingConnection(FakeConnection):
    """Confirms the person's subscription and refuses a conversation's, at most ``times`` times. Once the
    link has nothing in flight it runs the ``idle`` steps in turn, then closes."""

    def __init__(self, link: ChatLink | None = None, times: int = 5) -> None:
        super().__init__([])
        self.link, self.times = link, times
        self.idle: list[Callable[[], Awaitable[None]]] = []

    async def send(self, text: str) -> None:
        await super().send(text)
        frame = json.loads(text)
        if frame.get("type") != "subscribe":
            return
        if "/p/" in frame["channel"] or not self.times:
            self.frames.append(json.dumps({"type": "subscribe_success", "id": frame["id"]}))
        else:
            self.times -= 1
            self.frames.append(json.dumps({"type": "subscribe_error", "id": frame["id"]}))

    async def recv(self) -> str | None:
        while not self.frames:
            pending = [t for t in self.link._tasks if not t.done()]
            if pending:
                await asyncio.wait(pending)
            elif self.idle:
                await self.idle.pop(0)()
            else:
                return None
        return self.frames.pop(0)


def test_an_event_the_server_failed_to_broadcast_is_read_at_once():
    """AppSync's ``broadcast_error`` leaves the subscription up, so only keepalives may follow it. A burst
    reads once and once more, not once each: the reads share a limit with every other conversation. One
    that comes while the first read is in flight is what the second read is for."""
    conv = "c_general"

    class LosingApi(FakeApi):
        lost = reads = 0

        def events(self, asked, after, limit=100):
            page = super().events(asked, after, limit)
            if self.lost:
                self.reads += 1
            if self.lost == 1:      # this page is already read: the next event is not in it
                self.lose()
                asyncio.run_coroutine_threadsafe(link.handle(self.error()), loop).result()
            return page

        def lose(self):
            self.lost += 1
            self.log[conv].append(message(conv, self.lost, "lost"))

        def error(self):
            sub = next(f["id"] for f in conn.sent if f.get("channel") == channel(ORG, conv))
            return json.dumps({"type": "broadcast_error", "id": sub, "errors": []})

    api = LosingApi(convs={conv: []})
    conn = ConversationRefusingConnection(times=0)
    link = conn.link = ChatLink(api, FakeTransport(conn), clock=FakeClock())
    seen = []

    async def lose_an_event():
        api.lose()
        conn.frames += [api.error()] * 5 + ['{"type": "ka"}']

    async def look():
        seen.extend(await link._db(cached, conv))

    conn.idle = [lose_an_event, look]

    async def scenario():
        nonlocal loop
        loop = asyncio.get_running_loop()
        try:
            await link.resume()
        finally:
            await link.stop()

    loop = None
    asyncio.run(scenario())
    assert seen == [1, 2] and api.reads == 2


@pytest.mark.parametrize("fail_refresh", [
    pytest.param(False, marks=pytest.mark.variant(
        "A single refusal must not silence a channel for the lifetime of a healthy socket")),
    pytest.param(True, marks=pytest.mark.variant(
        "A failed membership refresh after refusal must not skip the delayed subscription")),
])
def test_transient_conversation_subscription_refusal_recovers_on_the_live_socket(fail_refresh):
    class RefusedRefreshApi(FakeApi):
        failed = False

        def bootstrap(self):
            if fail_refresh and "c_general" in link._refused and not self.failed:
                self.failed = True
                raise ChatError(503, "unavailable")
            return super().bootstrap()

    api = RefusedRefreshApi(convs={"c_general": []})
    db = DB()
    conn = ConversationRefusingConnection(times=1)

    async def wait(seconds):
        if seconds > 0:
            api.log["c_general"].append(message("c_general", 1, "during the gap"))

    link = conn.link = ChatLink(api, FakeTransport(conn), clock=FakeClock(), wait=wait)

    async def check_live():
        assert api.failed == fail_refresh
        assert "c_general" in link.subscribed
        assert cached(db, "c_general") == [1]

    conn.idle.append(check_live)

    async def scenario():
        await link.resume()
        await link.stop()
        assert not conn.idle

    asyncio.run(scenario())


@pytest.mark.parametrize("then, delays", [
    pytest.param("leave_and_join_again", [1, 2, 5, 1, 2], marks=pytest.mark.variant(
        "Rejoining a channel must lift its subscription refusal while Team chat stays enabled")),
    pytest.param("off_and_on", [1, 2, 5, 1, 2], marks=pytest.mark.variant(
        "Turning chat back on must lift a refusal on the same socket without a membership change")),
    pytest.param("behind", [1, 2, 5, 15, 30], marks=pytest.mark.variant(
        "A refused subscription must still catch up from a higher bootstrap head without resubscribing")),
])
def test_hold_a_conversation_subscription_the_server_keeps_refusing_is_not_made_again_in_a_spin(
        then, delays, monkeypatch):
    """Each refusal waits longer than the last, spread out. Only leaving or switching off starts them again."""
    monkeypatch.setattr(chat_link.random, "uniform", lambda low, high: high)
    api = SettingsApi(convs={"c_general": []})
    db = DB()
    conn = ConversationRefusingConnection(times=5)
    clock = FakeClock()
    waits: list[float] = []

    async def wait(seconds):
        clock.now += seconds
        if seconds > 0:
            waits.append(seconds)
            if len(waits) == 3:
                await {"leave_and_join_again": leave_and_join_again, "off_and_on": off_and_on, "behind": behind}[then]()

    link = conn.link = ChatLink(api, FakeTransport(conn), clock=clock, wait=wait)

    async def leave_and_join_again() -> None:
        api.members["c_general"] = False
        await link.refresh()
        api.members["c_general"] = True
        await link.refresh()

    async def off_and_on() -> None:
        api.settings["team_chat"] = False
        await link.settings_changed()
        api.settings["team_chat"] = True
        await link.settings_changed()

    async def behind() -> None:
        api.log["c_general"].append(message("c_general", 1, "posted after the refusal"))
        await link.refresh()
        await link._catching["c_general"]
        assert "c_general" not in link._subs.values() and cached(db, "c_general") == [1]

    async def back() -> None:
        assert link.subscribed == {"c_general"}

    conn.idle.append(back)

    async def scenario() -> None:
        await link.resume()
        await link.stop()
        assert not conn.idle

    asyncio.run(scenario())
    assert waits == [d * 1.5 for d in delays]
    assert sum(f["type"] == "subscribe" and "/p/" not in f["channel"] for f in conn.sent) == 6


@pytest.mark.parametrize("silent", [
    pytest.param(False, marks=pytest.mark.variant("one settings read per refusal floods a server that is already busy")),
    pytest.param(True, marks=pytest.mark.variant("subscriptions the server never answers must not hold up the rest")),
])
def test_many_channels_all_come_back_after_a_busy_server_refuses_most_of_them(silent):
    """A server that checks 36 subscriptions at once runs out of time and refuses members (seen on AWS)."""
    convs = [f"c_{n}" for n in range(36)]
    api = FakeApi(convs={c: [] for c in convs})

    class BusyConnection(FakeConnection):
        """Answers what it was asked only once the link has asked for all it will: at most ``AT_ONCE``."""
        most = 0

        def __init__(self) -> None:
            super().__init__([])
            self.asked: list[tuple[str, str]] = []
            self.seen: set[str] = set()

        async def send(self, text: str) -> None:
            await super().send(text)
            frame = json.loads(text)
            if frame["type"] == "subscribe":
                self.asked.append((frame["id"], frame["channel"]))

        async def recv(self) -> str | None:
            while not self.frames and not self.asked:
                pending = [t for t in link._tasks if not t.done()]
                if not pending:
                    return None
                await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
            if not self.frames:
                asked, self.asked = self.asked, []
                self.most = max(self.most, sum("/p/" not in path for _, path in asked))
                for sub, path in asked:
                    refused = "/p/" not in path and path not in self.seen
                    self.seen.add(path)
                    if not (silent and refused):        # silent: never answered at all
                        kind = "subscribe_error" if refused else "subscribe_success"
                        self.frames.append(json.dumps({"type": kind, "id": sub}))
                if silent:
                    self.frames += [json.dumps({"type": "ka"})] * 2
            elif silent and len(self.frames) == 1:
                assert not self.asked, "one keepalive must not add to what the server has yet to answer"
            return self.frames.pop(0)

    async def wait(seconds: float) -> None:
        pass

    conn = BusyConnection()
    link = ChatLink(api, FakeTransport(conn), clock=FakeClock(), wait=wait)
    at_end: list[set[str]] = []

    async def scenario() -> None:
        receive = conn.recv

        async def recv() -> str | None:
            text = await receive()
            if text is None:
                at_end.append(set(link.subscribed))
            return text

        conn.recv = recv
        await link.resume()
        await link.stop()

    asyncio.run(scenario())
    asked = {f["channel"] for f in conn.sent if f["type"] == "subscribe" and "/p/" not in f["channel"]}
    assert len(asked) == 36 and conn.most <= chat_link.AT_ONCE
    if not silent:
        assert at_end == [set(convs)]
        assert sum(c[0] == "bootstrap" for c in api.calls) <= 1 + 2 * 36 // chat_link.AT_ONCE


class SilentConnection(FakeConnection):
    """Sends its frames, then nothing at all: no data, no ``ka``, and it never closes by itself."""

    def __init__(self, frames: list[dict], limit: float) -> None:
        super().__init__(frames)
        self.clock = FakeClock()
        self.limit = limit

    async def recv(self) -> str | None:
        if self.frames:
            return self.frames.pop(0)
        # Give the real asyncio deadline a turn on either side of the limit.
        # The event also wakes us if the deadline is missing or too late.
        deadline = self.clock.now + self.limit
        for instant in (deadline - 0.1, deadline + 0.1):
            wake = asyncio.Event()
            asyncio.get_running_loop().call_soon(wake.set)
            self.clock.now = instant
            try:
                await wake.wait()
            except asyncio.CancelledError:
                assert instant >= deadline, "silent receive cancelled too early"
                raise
        pytest.fail("silent receive outlived its deadline")


class FakeWriter:
    def __init__(self) -> None:
        self.closed = False

    def close(self) -> None:
        self.closed = True


def test_appsync_link_authenticates_refreshes_and_delivers_events(monkeypatch):
    host = "example.appsync-realtime-api.us-east-1.amazonaws.com"
    auth_host = "example.appsync-api.us-east-1.amazonaws.com"
    conv = "c_general"
    api = FakeApi(convs={conv: []})
    bootstrap = api.bootstrap
    monkeypatch.setattr(api, "bootstrap", lambda: {
        **bootstrap(), "delivery": {"mode": "appsync", "url": f"wss://{host}/event/realtime",
                                    "auth": "authorization"},
    })
    token = "upgrade-token"
    subscriptions = []

    async def scenario():
        reader = asyncio.StreamReader()
        peer = WSConnection(ConnectionType.SERVER)
        loop_thread = threading.get_ident()

        def bearer():
            assert threading.get_ident() != loop_thread
            return "https://pro.example", token

        class AppSyncPeer(FakeWriter):
            def write(self, data):
                nonlocal token
                peer.receive_data(data)
                for event in peer.events():
                    if isinstance(event, Request):
                        assert (event.host, event.target) == (host, "/event/realtime")
                        protocol, encoded = event.subprotocols
                        assert protocol == "aws-appsync-event-ws"
                        assert encoded.startswith("header-") and "=" not in encoded
                        payload = encoded.removeprefix("header-")
                        auth = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
                        assert auth == {"host": auth_host, "Authorization": "Bearer upgrade-token"}
                        assert dict(event.extra_headers)[b"x-brindle-device-id"].decode() == api.device_id()
                        reader.feed_data(peer.send(AcceptConnection(subprotocol=protocol)))
                    elif isinstance(event, TextMessage):
                        frame = json.loads(event.data)
                        if frame["type"] == "connection_init":
                            assert frame == {"type": "connection_init"}
                            self.frame({"type": "connection_ack", "connectionTimeoutMs": 300_000})
                            self.frame({"type": "ka"})
                            continue
                        assert frame["type"] == "subscribe"
                        subscriptions.append((frame["channel"], frame["id"]))
                        assert frame["authorization"] == {"host": auth_host, "Authorization": f"Bearer {token}"}
                        if frame["channel"] == chat_link.person_channel(ORG, api.sub):
                            token = "renewed-token"
                            continue
                        self.frame({"type": "subscribe_success", "id": frame["id"]})
                        api.log[conv] = [message(conv, seq, str(seq)) for seq in (1, 2, 3)]
                        events = [json.dumps({"org": ORG, "conv": conv, "seq": seq}) for seq in (1, 2, 3)]
                        self.frame({"type": "data", "id": frame["id"], "event": events[0]})
                        self.frame({"type": "subscribe_success", "id": subscriptions[0][1]})
                        self.frame({"type": "data", "id": frame["id"], "event": events[1:]})
                        reader.feed_eof()
                    elif isinstance(event, CloseConnection):
                        reader.feed_eof()

            def frame(self, frame):
                reader.feed_data(peer.send(TextMessage(data=json.dumps(frame))))

            async def drain(self):
                pass

        writer = AppSyncPeer()

        async def open_connection(hostname, port, *, ssl):
            assert (hostname, port) == (host, 443) and ssl
            return reader, writer

        monkeypatch.setattr(asyncio, "open_connection", open_connection)
        link = ChatLink(api, chat_link.ChatTransport(bearer, api.device_id), clock=FakeClock())
        try:
            await link.resume()
            assert link.stats["thin"] == 3
            assert await link._db(cached, conv) == [1, 2, 3]
            assert [path for path, _ in subscriptions] == [
                chat_link.person_channel(ORG, api.sub), channel(ORG, conv),
            ]
            assert writer.closed
        finally:
            await link.stop()

    asyncio.run(scenario())


def test_appsync_socket_closes_when_a_subscription_cannot_read_a_token():
    """Else the link stays up with that conversation silently missing its live events."""
    closed, sent = [], []

    class Conn:
        closed_code = None

        async def send(self, text):
            sent.append(text)

        async def close(self, code):
            closed.append(code)

    def bearer():
        raise ChatError(401, "signed_out", "sign in again")

    async def scenario():
        host = "example.appsync-realtime-api.us-east-1.amazonaws.com"
        with pytest.raises(ChatError):
            await chat_link.AppSyncSocket(Conn(), 300.0, host, bearer).send('{"type": "subscribe", "id": "s1"}')

    asyncio.run(scenario())
    assert closed and not sent


def test_appsync_link_refuses_a_foreign_host_before_connecting(monkeypatch):
    api = FakeApi()
    bootstrap = api.bootstrap
    monkeypatch.setattr(api, "bootstrap", lambda: {
        **bootstrap(), "delivery": {"mode": "appsync", "auth": "authorization",
                                    "url": "wss://id.appsync-realtime-api.us-east-1.amazonaws.com.foreign.example"},
    })

    async def open_connection(*args, **kwargs):
        pytest.fail("opened a delivery connection to a foreign host")

    monkeypatch.setattr(asyncio, "open_connection", open_connection)

    async def scenario():
        link = ChatLink(api, chat_link.ChatTransport(lambda: ("https://pro.example", "token")), clock=FakeClock())
        try:
            with pytest.raises(ChatError) as error:
                await link.resume()
            assert error.value.code == "untrusted_delivery_host"
        finally:
            await link.stop()

    asyncio.run(scenario())


def silent_server(
    monkeypatch, frames: list[dict], limit: float,
) -> tuple[chat_link.ChatTransport, SilentConnection, FakeWriter]:
    """The real ``ChatTransport`` over a fake TCP stream and upgrade: the server says ``frames``."""
    writer, conn = FakeWriter(), SilentConnection(frames, limit)

    async def open_connection(*args, **kwargs):
        return object(), writer

    async def upgrade(reader, stream, host, target, token):
        return conn

    monkeypatch.setattr(asyncio, "open_connection", open_connection)
    monkeypatch.setattr(live_docs.WsConnection, "open", upgrade)
    return chat_link.ChatTransport(lambda: ("https://pro.example", "tok")), conn, writer


def test_socket_lifetime_a_socket_that_never_acknowledges_is_given_up_and_closed(monkeypatch):
    transport, conn, writer = silent_server(monkeypatch, [], chat_link.ACK_WAIT)

    async def scenario() -> None:
        monkeypatch.setattr(asyncio.get_running_loop(), "time", conn.clock)
        await transport.connect("wss://127.0.0.1:9/chat/live")

    with pytest.raises(ChatError) as error:
        asyncio.run(scenario())
    assert error.value.code == "connection_ack_timeout"
    assert conn.sent == [{"type": "auth", "token": "tok"}] and writer.closed


def test_socket_lifetime_a_socket_closed_before_ack_is_a_drop(monkeypatch):
    transport, conn, writer = silent_server(monkeypatch, [], chat_link.ACK_WAIT)
    monkeypatch.setattr(conn, "recv", FakeConnection([]).recv)
    with pytest.raises(ConnectionError):
        asyncio.run(transport.connect("wss://127.0.0.1:9/chat/live"))
    assert writer.closed


def test_socket_lifetime_a_socket_quiet_past_the_acks_limit_is_closed_and_left(monkeypatch):
    ack = {"type": "connection_ack", "connectionTimeoutMs": 4000}
    transport, conn, _writer = silent_server(monkeypatch, [ack], 4)
    link = ChatLink(FakeApi(convs={"c_general": []}), transport, clock=FakeClock())
    link._address = lambda delivery: "wss://127.0.0.1:9/chat/live"

    async def scenario() -> int | None:
        try:
            monkeypatch.setattr(asyncio.get_running_loop(), "time", conn.clock)
            return await link.resume()
        finally:
            await link.stop()

    assert asyncio.run(scenario()) is None
    assert conn.closed and not link.live


class BrokenConnection(FakeConnection):
    """Acknowledged, then the socket breaks under the set-up's first subscription."""

    async def send(self, text: str) -> None:
        raise OSError("broken pipe")


def test_socket_lifetime_a_failed_set_up_closes_its_socket_and_the_backoff_grows():
    conns = [BrokenConnection([]) for _ in range(3)]
    waits: list[float] = []

    async def wait(seconds: float) -> None:
        waits.append(seconds)
        if len(waits) == 3:
            link._stopping = True

    link = ChatLink(FakeApi(convs={"c_general": []}), FakeTransport(*conns), clock=FakeClock(), wait=wait)

    async def scenario() -> None:
        await link.run()
        await link.stop()

    asyncio.run(scenario())
    assert waits == list(live_docs.BACKOFF[:3]) and all(c.closed for c in conns)


class OffLogApi(SettingsApi):
    """A person log that answers ``chat_off`` ``times`` times while the bootstrap answers."""

    def __init__(self, times: int, **kw) -> None:
        super().__init__(**kw)
        self.times = times

    def person_events(self, after: int) -> dict:
        self.calls.append(("person_events", after))
        if self.times:
            self.times -= 1
            raise ChatError(403, "chat_off")
        return super().person_events(after)


@pytest.mark.variant("a person log refusing chat_off while the bootstrap still answers")
def test_hold_a_person_log_refusal_the_bootstrap_contradicts_is_read_once():
    api = OffLogApi(times=3, convs={"c_general": []})
    link = ChatLink(api, FakeTransport(), clock=FakeClock())

    async def scenario() -> None:
        await link.refresh()
        await link.read_person_log()
        await link.stop()

    asyncio.run(scenario())
    assert sum(c[0] == "person_events" for c in api.calls) == 1 and link.off is None


class NoChatApi(FakeApi):
    """A server that answers ``GET /orgs/<org>/chat`` with its own 404: no Team chat here for this person."""

    def bootstrap(self) -> dict:
        self.calls.append(("bootstrap",))
        raise ChatError(404, "not_found")


def test_hold659_a_server_without_team_chat_is_checked_again_after_recheck_and_the_cache_is_kept(monkeypatch):
    from brindle.daemon import routes_chat

    api = NoChatApi(convs={"c_general": []})
    monkeypatch.setattr(chat_link, "signed_in_account", lambda: (api.org, api.sub))
    seen: list = []
    db = DB()
    chat_cache.apply_events(db, ORG, "c_general", [message("c_general", 1, "kept")], head=1)
    waits: list[float] = []

    async def wait(seconds: float) -> None:
        waits.append(seconds)
        if len(waits) == 2:
            link._stopping = True

    link = ChatLink(api, FakeTransport(), clock=FakeClock(), wait=wait)
    monkeypatch.setattr(chat_link, "_active", link)

    async def scenario() -> None:
        await link.run()
        seen.append(routes_chat.chat_state(db, {}, {}))
        api.__class__ = FakeApi         # the server starts serving Team chat
        await link.refresh()
        seen.append(routes_chat.chat_state(db, {}, {}))
        await link.stop()

    asyncio.run(scenario())
    assert waits == [RECHECK, RECHECK]
    assert api.calls[:2] == [("bootstrap",), ("bootstrap",)]
    assert cached(db, "c_general") == [1] and link.off is None
    # Said as its own state rather than "connecting", and gone once the server answers.
    assert (seen[0]["on"], seen[0]["link"]) == (True, "unavailable")
    assert seen[1]["link"] != "unavailable"


class Rechecks:
    """``AccountLink``'s injected wait: each recheck waits until the test lets it check again."""

    def __init__(self) -> None:
        self.count = 0
        self._go: asyncio.Future | None = None
        self._parked: asyncio.Future | None = None

    async def wait(self, seconds: float) -> None:
        if seconds != RECHECK:      # a look at the sign-in marker while signed out: these tests move no marker
            await asyncio.get_running_loop().create_future()
        self.count += 1
        self._go = asyncio.get_running_loop().create_future()
        if self._parked is not None and not self._parked.done():
            self._parked.set_result(None)
        await self._go

    async def next(self) -> None:
        """One more check of who is signed in, and back to waiting."""
        self._parked = asyncio.get_running_loop().create_future()
        self._go.set_result(None)
        await self._parked


def offline_links(*orgs: str) -> tuple[dict[str, asyncio.Future], Callable[[str], ChatLink]]:
    """``make`` for an ``AccountLink``: a link per org that reads its bootstrap, finds the socket
    offline and waits until it is stopped; ``idle[org]`` is done once it got that far."""
    idle = {org: asyncio.get_running_loop().create_future() for org in orgs}

    def make(org: str) -> ChatLink:
        async def wait(seconds: float) -> None:
            if not idle[org].done():
                idle[org].set_result(None)
            await asyncio.get_running_loop().create_future()

        return ChatLink(FakeApi(org=org, convs={"c_general": [message("c_general", 1, "hi")]}), FakeTransport(),
                        clock=FakeClock(), wait=wait)

    return idle, make


@asynccontextmanager
async def switching_accounts(monkeypatch):
    from brindle.pro import analysis_docs

    ent = SimpleNamespace(org_id=ORG, sub="usr_me")
    monkeypatch.setattr(analysis_docs, "require_entitlement", lambda: ent)
    rechecks = Rechecks()
    idle, make = offline_links(ORG)

    def create(org: str) -> ChatLink:
        link = make(org)
        link.api.sub = ent.sub
        return link

    async def recheck():
        nonlocal idle, make
        idle, make = offline_links(ORG)
        await rechecks.next()
        assert old._stopping and acct.link is not old
        if acct.link is not None:
            await idle[ORG]

    acct = AccountLink(make=create, wait=rechecks.wait)
    acct.start()
    try:
        await idle[ORG]
        old = acct.link
        yield ent, old, recheck
    finally:
        await acct.stop()


def test_same_org_identity_switch_hides_the_old_cache_before_recheck_and_starts_clean(monkeypatch):
    from brindle.daemon import routes_chat
    from brindle.service.errors import ServiceError

    db = DB()
    params = {"conv": "c_general"}

    async def scenario() -> None:
        async with switching_accounts(monkeypatch) as (ent, old, recheck):
            await old.catch_up("c_general")
            assert routes_chat.chat_messages(db, params, {})["messages"]

            ent.sub = "usr_next"
            assert not routes_chat.chat_state(db, {}, {}).get("conversations")
            with pytest.raises(ServiceError):
                routes_chat.chat_messages(db, params, {})

            # A reconnect with the new credentials must not relabel the old cache.
            old.api.sub = ent.sub
            with pytest.raises(ChatError):
                await old.refresh()
            assert chat_cache.person(db, ORG, "me")["sub"] == "usr_me"

            await recheck()
            assert routes_chat.chat_state(db, {}, {})["me"]["sub"] == ent.sub
            assert routes_chat.chat_messages(db, params, {})["messages"] == []

    asyncio.run(scenario())


@pytest.mark.variant("A private channel created before a same-org account switch must not enter the next member's cache")
def test_same_org_identity_late_channel_creation_does_not_enter_the_new_cache(monkeypatch):
    from brindle.daemon import routes_chat
    from brindle.service.errors import ServiceError

    async def scenario():
        async with switching_accounts(monkeypatch) as (ent, old, recheck):
            loop = asyncio.get_running_loop()

            def create(body):
                ent.sub = "usr_next"
                asyncio.run_coroutine_threadsafe(recheck(), loop).result()
                return {"conversation": {**body, "conv": "c_secret", "version": 1}}

            old.api.create_conv = create

            def request():
                body = {"type": "channel", "name": "secret", "visibility": "private", "members": []}
                return routes_chat.chat_create_conv(DB(), {}, body)

            result = await asyncio.gather(asyncio.to_thread(request), return_exceptions=True)
            state = routes_chat.chat_state(DB(), {}, {})
            assert state["me"]["sub"] == "usr_next"
            assert [row["conv"] for row in state["conversations"]] == ["c_general"]
            assert isinstance(result[0], ServiceError)

    asyncio.run(scenario())


def test_same_org_identity_switch_during_privacy_change_refuses_cached_session(monkeypatch, tmp_path):
    from brindle.daemon import routes_chat
    from brindle.db import Agent, Workspace
    from brindle.pro import session_log
    from brindle.service.errors import ServiceError

    db = DB()
    db.add_workspace(Workspace("ws", str(tmp_path), "work", "main", "main", None, str(tmp_path), None, "", 0))
    db.add_agent(Agent("boss", "ws", "supervisor", "native", None, "interactive", "idle", "", None, 0))
    set_private = session_log.set_private

    async def scenario():
        async with switching_accounts(monkeypatch) as (ent, _, recheck):
            params = {"root": "boss"}
            with db.tx() as c:      # a tag an earlier offer left on the session's row
                session_log._save(c, "boss", tag="secret")

            def switch(db, root_id, private):
                done = set_private(db, root_id, private)
                ent.sub = "usr_next"
                return done

            monkeypatch.setattr(session_log, "set_private", switch)
            with pytest.raises(ServiceError):
                routes_chat.chat_session_private(db, params, {"private": True})
            # Fail the tag cleanup after the cache owner deletion. The next check
            # must still discover the old account and finish clearing its data.
            db.conn.execute("CREATE TRIGGER fail_clear BEFORE UPDATE OF tag ON chat_sessions "
                            "BEGIN SELECT RAISE(ABORT, 'blocked tag cleanup'); END")
            await recheck()
            assert chat_link.active() is None
            db.conn.execute("DROP TRIGGER fail_clear")
            await recheck()
            assert routes_chat.chat_state(db, {}, {})["me"]["sub"] == ent.sub
            assert not session_log.row(db, "boss")["tag"]
            assert session_log.row(db, "boss")["private"]

    asyncio.run(scenario())


@pytest.mark.parametrize("path, reader, answer", [
    ("/v1/chat", "convs", lambda r: r.json()["link"] == "connecting" and not r.json().get("conversations")),
    pytest.param("/v1/chat/conversations/c_old/messages", "window", lambda r: r.status_code == 503,
                 marks=pytest.mark.variant("a message page is a second reader: it marks rows mine by the old sub")),
])
def test_account_switch_io_cache_read_never_mixes_two_owners(monkeypatch, path, reader, answer):
    """A same-org sign-in change while a route reads the cache: the answer is the old owner's whole
    or nothing, never the old owner's identity over the new owner's rows."""
    from starlette.applications import Starlette
    from starlette.testclient import TestClient
    from test_routes_chat import signed_in

    from brindle.daemon.routes_chat import CHAT_ROUTES

    old = FakeApi(convs={"c_old": []})
    signed_in(monkeypatch, old)
    new = FakeApi(convs={"c_new": []})
    new.sub = "usr_new"
    read = getattr(chat_cache, reader)

    def switched(db, org, *args, **kwargs):
        with monkeypatch.context() as patch:
            patch.setattr(chat_cache, reader, read)
            chat_cache.forget_org(DB(), org)  # a sign-in is another connection's write, as the page reads in a snapshot
            signed_in(patch, new)
            return read(db, org, *args, **kwargs)

    monkeypatch.setattr(chat_cache, reader, switched)
    assert answer(TestClient(Starlette(routes=CHAT_ROUTES)).get(path))


@pytest.mark.variant("a switch before draining must leave the old account's draft waiting without sending or refusing it")
def test_account_switch_io_old_link_outbox_is_not_sent_with_the_new_credentials(monkeypatch):
    from test_routes_chat import signed_in

    from brindle import plan_outbox
    from brindle.pro import auth

    old = FakeApi(convs={"c_general": []})
    signed_in(monkeypatch, old)
    api = chat_link.ChatApi(old.org, session=lambda: (object(), "new-sign-in"), device=lambda: "d1")
    link = ChatLink(api, FakeTransport())
    link.me = {"sub": old.sub}
    link.expected_sub = old.sub
    monkeypatch.setattr(chat_link, "signed_in_account", lambda: (old.org, "usr_new"))
    sent: list = []
    monkeypatch.setattr(auth, "authed", lambda client, store, *args, **kwargs: sent.append(store) or (200, {}))
    db = DB()
    plan_outbox.queue_chat(db, old.sub, f"{old.org}/c_general", ("old-draft", "/messages", {"text": "old account"}))
    asyncio.run(link.drain_outbox())
    assert sent == []
    # Kept for the old account's next sign-in, not refused.
    assert plan_outbox.chat_row(db, old.sub, f"{old.org}/", "old-draft")["state"] == "waiting"


def test_account_switch_io_cold_store_changed_after_the_account_check_sends_nothing(monkeypatch):
    """The store is read by ``auth.authed`` itself: a cold store that changed to another account after
    the signed-in check but before its record was read must send nothing."""
    from test_routes_chat import signed_in

    from brindle import plan_outbox
    from brindle.pro import license

    old = FakeApi(convs={"c_general": []})
    signed_in(monkeypatch, old)                     # the account check still says the old account
    owner = {"entitlement": "new-account"}
    store = SimpleNamespace(load=lambda: {"refresh_token": "r", "access_token": "t",
                                          "access_expires_at": 2e12, **owner})
    calls: list = []
    client = SimpleNamespace(base="https://pro.example", call=lambda *args, **kwargs: calls.append(args) or (200, {}))
    monkeypatch.setattr(license, "verify", lambda token, **kwargs: SimpleNamespace(
        org_id=old.org, sub="usr_new" if token == "new-account" else old.sub))
    api = chat_link.ChatApi(old.org, session=lambda: (client, store), device=lambda: "d1")
    link = ChatLink(api, FakeTransport())
    link.me = {"sub": old.sub}
    link.expected_sub = old.sub
    db = DB()
    plan_outbox.queue_chat(db, old.sub, f"{old.org}/c_general", ("cold-draft", "/messages", {"text": "old account"}))
    asyncio.run(link.drain_outbox())
    assert calls == []
    owner["entitlement"] = "old-account"            # the old account signs back in: the same row now goes
    asyncio.run(link.drain_outbox())
    assert len(calls) == 1


def test_account_switch_io_socket_token_is_never_the_new_accounts(monkeypatch):
    """The old link's socket takes its token after the bootstrap: a sign-in change in between must not
    put the new account's token in an auth frame for the old account's channels."""
    from test_routes_chat import signed_in

    from brindle.pro import analysis_docs, license

    old = FakeApi(convs={"c_general": []})
    signed_in(monkeypatch, old)
    monkeypatch.setattr(analysis_docs, "require_entitlement", lambda store=None: None)
    owner = {"entitlement": "new-account"}
    store = SimpleNamespace(load=lambda: {"refresh_token": "r", "access_token": "t",
                                          "access_expires_at": 2e12, **owner})
    client = SimpleNamespace(base="https://pro.example")
    monkeypatch.setattr(license, "verify", lambda token, **kwargs: SimpleNamespace(
        org_id=old.org, sub="usr_new" if token == "new-account" else old.sub))
    monkeypatch.setattr(analysis_docs, "_session", lambda *args, **kwargs: (client, store))
    link = chat_link.AccountLink._chat_link(old.org)        # the daemon's own link, as it builds one
    link.expected_sub = old.sub
    opened: list = []

    async def open_connection(*args, **kwargs):
        opened.append(args)
        raise ConnectionRefusedError

    monkeypatch.setattr(asyncio, "open_connection", open_connection)
    transport = link.transport
    with pytest.raises(chat_link.ChatError):
        asyncio.run(transport.connect("wss://127.0.0.1:9/chat"))
    assert opened == []
    owner["entitlement"] = "old-account"            # the old account's own record: the socket is opened
    with pytest.raises(ConnectionRefusedError):
        asyncio.run(transport.connect("wss://127.0.0.1:9/chat"))
    assert len(opened) == 1


def test_account_switch_io_conflict_answer_never_carries_the_new_owners_conversation(monkeypatch):
    """A 409 shows the conversation as it is now: read where the cache could already be the new
    owner's, it is refused instead of raised with the new owner's read position."""
    from test_routes_chat import signed_in

    from brindle.daemon import routes_chat
    from brindle.service.errors import ServiceError

    old = FakeApi(convs={"c_old": []})
    signed_in(monkeypatch, old)
    new = FakeApi(convs={"c_old": []})
    new.sub = "usr_new"
    row = chat_cache.conv_row

    def switched(db, org, conv):
        with monkeypatch.context() as patch:
            patch.setattr(chat_cache, "conv_row", row)
            chat_cache.forget_org(db, org)
            signed_in(patch, new)
            return row(db, org, conv)

    def lost(version):
        raise chat_link.ChatError(409, "conflict", "another member changed it first")

    monkeypatch.setattr(chat_cache, "conv_row", switched)
    link = chat_link.active()
    with pytest.raises(ServiceError) as raised:
        routes_chat._change(DB(), old.sub, link, "c_old", 1, lost)
    assert raised.value.http_status == 503


def test_account_switch_io_library_links_answer_is_one_accounts(monkeypatch):
    """The back-links, the message the snapshot is read from and the Library's access answer are one
    account's: a sign-in change after the back-links return answers nothing from the new one."""
    from test_routes_chat import signed_in

    from brindle.daemon import routes_chat
    from brindle.service.errors import ServiceError

    old = FakeApi(convs={"c_old": []})
    link = signed_in(monkeypatch, old)
    new = FakeApi(convs={"c_new": []})
    new.sub = "usr_new"
    asked: list = []

    def links(doc):
        chat_cache.forget_org(DB(), old.org)
        signed_in(monkeypatch, new)
        return {"links": [{"conv": "c_new", "seq": 1}]}

    monkeypatch.setattr(link.api, "library_links", links, raising=False)
    monkeypatch.setattr(routes_chat, "_library_access",
                        lambda doc, link: asked.append(doc) or {"title": "new account's"})
    with pytest.raises(ServiceError) as raised:
        routes_chat.chat_library_links(DB(), {"doc": "d1"}, {})
    assert raised.value.http_status == 503 and asked == []


def test_account_switch_io_library_request_is_never_sent_with_the_new_accounts_credentials(monkeypatch):
    """The Library is asked with the credentials its own call picks: with every account check still
    answering the old account, a store that already holds the new account's record sends nothing."""
    from test_routes_chat import signed_in

    from brindle.daemon import routes_chat
    from brindle.pro import analysis_docs, license
    from brindle.service.errors import ServiceError

    old = FakeApi(convs={"c_old": []})
    link = signed_in(monkeypatch, old)               # every account check says the old account
    monkeypatch.setattr(analysis_docs, "require_entitlement", lambda store=None: None)
    store = SimpleNamespace(load=lambda: {"refresh_token": "r", "access_token": "t", "access_expires_at": 2e12,
                                          "entitlement": "new-account"})
    sent: list = []
    client = SimpleNamespace(base="https://pro.example", call=lambda *args, **kwargs: sent.append(args) or (200, {}))
    monkeypatch.setattr(license, "verify", lambda token, **kwargs: SimpleNamespace(
        org_id=old.org, sub="usr_new" if token == "new-account" else old.sub))
    real = chat_link.ChatApi(old.org, session=lambda: (client, store), device=lambda: "d1")
    real.pinned_sub = old.sub
    monkeypatch.setattr(link.api, "library_pin", real.library_pin)
    monkeypatch.setattr(link.api, "library_links",
                        lambda doc: {"links": [{"conv": "c_old", "seq": 1, "root": 1}]}, raising=False)
    with pytest.raises(ServiceError) as raised:
        routes_chat.chat_library_links(DB(), {"doc": "d1"}, {})
    assert raised.value.http_status == 503 and sent == []


@pytest.mark.variant("A busy keychain must preserve the running link until the next check confirms sign-out")
def test_hold659_a_sign_out_stops_the_link_and_deletes_the_chat_cache():
    db = DB()
    rechecks = Rechecks()
    answers: list = [(ORG, "usr_me"), RuntimeError("the keychain is busy"), None]

    def account() -> tuple[str, str] | None:
        answer = answers[rechecks.count]
        if isinstance(answer, Exception):
            raise answer
        return answer

    async def scenario() -> None:
        idle, make = offline_links(ORG)
        acct = AccountLink(account=account, make=make, wait=rechecks.wait)
        task = asyncio.create_task(acct.run())
        await idle[ORG]
        assert rechecks.count == 1          # the signed-in org is checked again while the link runs
        link = acct.link
        assert chat_link.active() is link and chat_cache.orgs(db) == [ORG]

        await rechecks.next()               # the sign-in can't be read: unknown, nothing changes
        assert acct.link is link and not link._stopping and chat_cache.orgs(db) == [ORG]

        await rechecks.next()               # signed out
        assert link._stopping and acct.link is None and chat_link.active() is None
        assert chat_cache.orgs(db) == []
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await acct.stop()

    asyncio.run(scenario())


def test_login_after_signed_out_startup_wakes_chat_before_the_periodic_check(monkeypatch):
    from brindle.daemon import lifecycle, routes_actions

    identity = None
    rechecks = Rechecks()

    def login(*args, **kwargs):
        nonlocal identity
        identity = (ORG, "usr_me")

    monkeypatch.setattr(routes_actions, "_pro_account", lambda out: SimpleNamespace(cmd_login=login))
    monkeypatch.setattr(routes_actions, "_spawn", lambda run: run())
    monkeypatch.setattr(lifecycle, "_poll_review_queue", lambda: None)
    monkeypatch.setattr(lifecycle, "_poll_team_waits", lambda: None)

    async def scenario():
        loop = asyncio.get_running_loop()
        idle, make = offline_links(ORG)
        acct = AccountLink(account=lambda: identity, make=make, wait=rechecks.wait)
        parked = rechecks._parked = loop.create_future()
        acct.start()
        try:
            await parked
            assert acct.link is None
            routes_actions.account_login(DB(), {}, {})
            # Drain callbacks queued by the job without advancing the periodic timer.
            barrier = loop.create_future()
            loop.call_soon(barrier.set_result, None)
            await barrier
            assert acct._kicked.is_set()
            await idle[ORG]
            assert chat_link.active() is acct.link and acct.link.expected_sub == "usr_me"
        finally:
            await acct.stop()

    asyncio.run(scenario())


@pytest.mark.parametrize("save_before_wait", [
    pytest.param(False, id="waiting", marks=pytest.mark.variant(
        "the save arrives while the link is already waiting out the refusal")),
    pytest.param(True, id="bootstrap-in-flight", marks=pytest.mark.variant(
        "the save arrives before the refused wait starts")),
])
def test_team_chat_on_save_wakes_the_refused_link(monkeypatch, save_before_wait):
    from brindle.daemon import org_settings

    async def scenario():
        loop = asyncio.get_running_loop()
        refused = asyncio.Event()
        release = threading.Event()
        waits = DailyWaits()

        class ChatSettingsApi(FakeApi):
            enabled = False

            def bootstrap(self):
                if not self.enabled:
                    self.calls.append(("bootstrap",))
                    loop.call_soon_threadsafe(refused.set)
                    if save_before_wait:
                        assert release.wait(5)
                    raise ChatError(403, "chat_off")
                return super().bootstrap()

            def settings(self):
                return {"settings": {"team_chat": self.enabled}}

            def put_settings(self, body):
                self.enabled = body["team_chat"]
                return self.settings()

        api = ChatSettingsApi()
        ent = SimpleNamespace(org_id=api.org, sub=api.sub, role="owner")
        monkeypatch.setattr(org_settings, "_docs_entitlement", lambda repo: ent)
        monkeypatch.setattr(org_settings, "read", lambda repo, *, expected: api.settings())
        link = ChatLink(api, FakeTransport(), wait=waits.wait)
        link.expected_sub = api.sub
        monkeypatch.setattr(chat_link, "_active", link)
        link.start()
        try:
            if save_before_wait:
                await asyncio.wait_for(refused.wait(), 5)
            else:
                await waits.parked(RECHECK)
            saved = await asyncio.to_thread(org_settings.save, {
                "org_id": api.org, "actor_sub": api.sub, "name": "team_chat", "value": "on", "previous": 1,
            })
            assert saved["settings"]["team_chat"] is True
            release.set()
            await waits.parked(live_docs.BACKOFF[0])
            assert link.off is None and api.calls.count(("bootstrap",)) == 2
        finally:
            release.set()
            await link.stop()

    asyncio.run(scenario())


def test_account_grace_keeps_the_chat_cache_and_queue_refuses_access_and_a_sign_out_still_deletes(monkeypatch):
    """The real sign-in read (stored credentials, a signed entitlement): an entitlement in its offline grace,
    or past it with no renewal yet, is unknown, not a sign-out. The cache and the queued send stay, nothing is
    served from them meanwhile, and only removing the sign-in deletes them."""
    import time

    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from pro_fixtures import BASE, TEST_KID, claims, sign

    from brindle import plan_outbox
    from brindle.daemon import routes_chat
    from brindle.pro import credentials, license
    from brindle.service.errors import ServiceError

    db = DB()
    key = Ed25519PrivateKey.generate()
    monkeypatch.setenv("BRINDLE_PRO_BASE_URL", BASE)
    store = credentials.default_store()
    rechecks = Rechecks()

    def sign_in(**times) -> None:
        now = int(time.time())
        token = sign(key, claims(sub="usr_me", org_id=ORG, features=["analysis_docs"], **times))
        store.save({"access_token": "at", "refresh_token": "rt", "access_expires_at": now + 900,
                    "entitlement": token, "base_url": BASE})
        license.clear_cache()

    def queued() -> str | None:
        row = plan_outbox.chat_row(db, "usr_me", f"{ORG}/", "draft")
        return row and row["state"]

    async def scenario() -> None:
        now = int(time.time())
        sign_in()
        idle, make = offline_links(ORG)
        acct = AccountLink(make=make, wait=rechecks.wait)
        task = asyncio.create_task(acct.run())
        await idle[ORG]
        link = acct.link
        assert routes_chat._link(db)[0] is link
        plan_outbox.queue_chat(db, "usr_me", f"{ORG}/c_general", ("draft", "/messages", {"text": "queued"}))

        def corrupt() -> None:                                       # the store can't be read
            store.path.write_text("not credentials", encoding="ascii")
            license.clear_cache()

        for unconfirmed in (lambda: sign_in(iat=now - 7200, exp=now - 60),     # in its offline grace
                            lambda: sign_in(iat=now - 9000, exp=now - 7200),   # past it, not yet renewed
                            corrupt):
            unconfirmed()
            await rechecks.next()
            assert acct.link is link and not link._stopping
            assert chat_cache.orgs(db) == [ORG] and queued() == "waiting"
            with pytest.raises(ServiceError) as refused:             # nothing is served meanwhile
                routes_chat._link(db)
            assert refused.value.http_status == 503

        sign_in()                                                    # renewed: the same link serves again
        await rechecks.next()
        assert acct.link is link and routes_chat._link(db)[0] is link

        store.delete()                                               # signed out
        license.clear_cache()
        await rechecks.next()
        assert link._stopping and acct.link is None and chat_cache.orgs(db) == []
        assert queued() == "refused"
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await acct.stop()

    with license._test_signing_key(TEST_KID, key.public_key()):
        asyncio.run(scenario())
    license.clear_cache()


def test_quick_return_after_a_logout_sends_nothing_queued_while_signed_out(monkeypatch, tmp_path):
    """An authoritative logout, then the same owner signs back in before the 300s check. The old link's
    uploader kept queuing the session's status while signed out; its next delivery sends none of it, the
    logout retires its queue and the session's offer, and the fresh link offers the session again."""
    import time

    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from pro_fixtures import BASE, TEST_KID, claims, sign

    from brindle import plan_outbox
    from brindle.db import Agent, Workspace
    from brindle.pro import auth, credentials, license, session_log

    db = DB()
    key = Ed25519PrivateKey.generate()
    monkeypatch.setenv("BRINDLE_PRO_BASE_URL", BASE)
    store = credentials.default_store()
    rechecks = Rechecks()
    db.add_workspace(Workspace("ws", str(tmp_path), "search", "main", "main", None, str(tmp_path), None, "", 0))
    db.add_agent(Agent("root_1", "ws", "supervisor", "claude", None, "interactive", "idle", "", None, 200))
    monkeypatch.setattr(chat_cache, "repo_address", lambda repo_root: "github.com/acme/search")
    boot = {"settings": {"team_chat": True}, "me": {"sub": "usr_me", "head": 0}, "conversations": [
        {"conv": "c_general", "type": "channel", "links": ["github.com/acme/search"]}]}
    sent: list[tuple[str, str]] = []

    def authed(client, store, method, path, form=None, **kwargs):
        if path.endswith("/sessions/root_1"):           # the session's status, as the server takes it
            sent.append((form["event"], form["goal"]))
            return 200, {"tag": form["tag"]}
        return 200, {}

    monkeypatch.setattr(auth, "authed", authed)

    def sign_in() -> None:
        token = sign(key, claims(sub="usr_me", org_id=ORG, features=["analysis_docs"]))
        store.save({"access_token": "at", "refresh_token": "rt", "access_expires_at": int(time.time()) + 900,
                    "entitlement": token, "base_url": BASE})
        license.clear_cache()

    class IdleLink(ChatLink):
        def start(self) -> None:
            """What the link's own run does first: read the bootstrap. Its socket and loop aren't needed."""
            self.me = boot["me"]
            self.uploader = session_log.Uploader(DB, live=lambda db: {"root_1": db.get_agent("root_1")})
            self.uploader.org = self.org
            cache = DB()
            self._save(cache, boot, *chat_cache.bootstrap_base(cache, self.org), self._gen)

    def make(org: str) -> ChatLink:
        return IdleLink(chat_link.ChatApi(org, device=lambda: "d1"), FakeTransport(), clock=lambda: 100.0)

    def next_check() -> asyncio.Future:
        rechecks._parked = asyncio.get_running_loop().create_future()
        return rechecks._parked

    async def scenario() -> None:
        sign_in()
        acct = AccountLink(make=make, wait=rechecks.wait)
        first = next_check()
        task = asyncio.create_task(acct.run())
        await first
        old = acct.link
        db.add_autopilot("root_1")
        db.update_autopilot("root_1", goal="before")
        old.uploader.tick(1)                # offered in #general
        await old.deliver_session("root_1")
        assert sent == [("start", "before")]
        plan_outbox.queue_chat(db, "usr_me", f"{ORG}/c_general", ("draft", "/messages", {"text": "not sent yet"}))

        auth.logout(None, store)            # authoritative: the sign-in marker moves and the credentials go
        db.update_autopilot("root_1", goal="signed out")
        old.uploader.tick(100)             # the old link's uploader still runs: it queues a renewal
        assert db.conn.execute("SELECT COUNT(*) FROM plan_outbox WHERE tail='/status' AND state='waiting'"
                               ).fetchone()[0] == 1
        sign_in()                           # the same owner is back before the next 300s check
        auth._note_signin()

        rechecked = next_check()
        # The old link's next delivery (it may end with the link, which the switch stops meanwhile).
        await asyncio.gather(old.deliver_session("root_1"), return_exceptions=True)
        assert sent == [("start", "before")]
        await rechecked                     # the refusal had the account link check at once
        new = acct.link
        assert old._stopping and new is not old and new is not None
        assert plan_outbox.chat_row(db, "usr_me", f"{ORG}/", "draft")["state"] == "refused"

        db.update_autopilot("root_1", goal="fresh")
        new.uploader.tick(101)              # offered again: a new start
        await new.deliver_session("root_1")
        assert sent == [("start", "before"), ("start", "fresh")]
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await acct.stop()

    with license._test_signing_key(TEST_KID, key.public_key()):
        asyncio.run(scenario())
    license.clear_cache()


def test_quick_return_seen_after_a_failed_cleanup_still_retires_the_old_cache(monkeypatch):
    """A logout and the same owner's return, seen by a check whose cleanup then fails: the next check of
    the same owner (or a restart) must not reuse the cache read under the old sign-in."""
    import sqlite3

    from brindle import plan_outbox
    from brindle.pro import session_log

    db = DB()
    rechecks = Rechecks()
    signin = ["g1"]
    forget = chat_cache.forget_org

    def broken(db, org):
        raise sqlite3.OperationalError("disk I/O error")

    async def scenario() -> None:
        idle, make = offline_links(ORG)
        acct = AccountLink(account=lambda: (ORG, "usr_me"), signin=lambda: signin[0], make=make,
                           wait=rechecks.wait)
        task = asyncio.create_task(acct.run())
        await idle[ORG]
        assert chat_cache.person(db, ORG, "me")["sub"] == "usr_me"      # the cache the old link read
        with db.tx() as c:          # a session offered in the channel, and a send not yet delivered
            c.execute("INSERT INTO chat_sessions (root_id, org, conv, log_seq) VALUES ('boss', ?, 'c_general', 5)",
                      (ORG,))
        plan_outbox.queue_chat(db, "usr_me", f"{ORG}/c_general", ("draft", "/messages", {"text": "not sent yet"}))

        monkeypatch.setattr(chat_cache, "forget_org", broken)
        signin[0] = "g2"            # logged out and back in as the same owner
        await rechecks.next()       # the old link stops, but its cleanup fails
        assert acct.link is None
        monkeypatch.setattr(chat_cache, "forget_org", forget)
        await rechecks.next()       # the same owner, checked again
        assert acct.link is not None
        assert plan_outbox.chat_row(db, "usr_me", f"{ORG}/", "draft")["state"] == "refused"
        assert session_log.row(db, "boss") is None
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await acct.stop()

    asyncio.run(scenario())


@pytest.mark.parametrize("mode", [
    pytest.param("retention", marks=pytest.mark.variant(
        "A failed unlink must still return the committed retention count and leave work for a sweep without a policy")),
    pytest.param("windows", marks=pytest.mark.variant(
        "Windows cache keys can change case across the entire path, including the state folder")),
    "case_insensitive_volume",
])
def test_attachment_cleanup_revisits_failed_downloads_but_keeps_reacquired_bytes(db, monkeypatch, mode):
    from brindle import paths
    from brindle.daemon.routes_chat import _store_download

    removal = mode != "retention"
    conv = "c_general"
    files = ["1" * 32, "2" * 32, "3" * 32]
    event = message(conv, 1, "old", files=[{"id": file} for file in files])
    chat_cache.apply_events(db, ORG, conv, [event], head=1)
    for file in files:
        _store_download(db, ORG, conv, file, chat_cache.file_message(db, ORG, file), b"old")
    stale, reused, sibling = [Path(chat_cache.cached_file(db, ORG, file)["path"]) for file in files]
    unlink = Path.unlink

    def locked(path, **kw):
        if path in (stale, reused):
            raise PermissionError
        return unlink(path, **kw)

    now = event["at"] + 2 * chat_cache.DAY
    with monkeypatch.context() as patch:
        patch.setattr(Path, "unlink", locked)
        if removal:
            patch.setattr(chat_cache.shutil, "rmtree", lambda *a, **kw: None)
            chat_cache.forget_conv(db, ORG, conv)
            assert chat_cache.conv_row(db, ORG, conv) is None
        else:
            assert chat_cache.apply_retention(db, ORG, 1, now) == 1
    assert stale.exists() and reused.exists() and not sibling.exists()
    assert all(chat_cache.cached_file(db, ORG, file) is None for file in files)
    if removal:
        conv = "c_General"
    fresh = message(conv, 1 if removal else 2, "new", at=now, files=[{"id": reused.name}])
    chat_cache.apply_events(db, ORG, conv, [fresh], head=fresh["seq"])
    if mode == "case_insensitive_volume":
        monkeypatch.setattr(paths, "windows", lambda: False)
        alias = chat_cache.files_dir(ORG, conv)
        if not alias.exists():  # Give case-sensitive test volumes the same physical directory under both names.
            alias.symlink_to(reused.parent, target_is_directory=True)
    with monkeypatch.context() as patch:
        if mode == "windows":
            patch.setattr(chat_cache, "files_dir", lambda org, conv: reused.parent)
        _store_download(db, ORG, conv, reused.name, chat_cache.file_message(db, ORG, reused.name), b"new")
    if mode == "windows":
        # A rejoined member's cache can spell the same Windows path differently.
        monkeypatch.setattr(paths, "windows", lambda: True)
        chat_cache.keep_file(db, ORG, conv, reused.name, str(reused).swapcase())
    elif mode == "case_insensitive_volume":
        assert chat_cache.cached_file(db, ORG, reused.name)["path"] == str(alias / reused.name)
    chat_cache.apply_retention(db, ORG, 0, now)
    assert not stale.exists()
    assert reused.read_bytes() == b"new"


def test_late_upload_cannot_reclaim_a_removed_conversations_file(db, monkeypatch):
    import hashlib

    from brindle import plan_outbox

    conv = "c_general"
    server = FakeApi(convs={conv: []})
    api = chat_link.ChatApi(ORG)
    link = ChatLink(api, FakeTransport())
    link.expected_sub = server.sub
    monkeypatch.setattr(chat_link, "_active", link)
    monkeypatch.setattr(chat_link, "signed_in_account", lambda: (ORG, server.sub))

    def join():
        chat_cache.save_bootstrap(db, ORG, server.bootstrap())
        link.members.add(conv)

    join()
    original_membership = link.still_member(conv)
    path = chat_cache.files_dir(ORG, conv) / "staged.txt"
    path.parent.mkdir(parents=True)
    data = b"staged"
    path.write_bytes(data)
    doc = f"{ORG}/{conv}"
    body = {"path": str(path), "size": len(data), "sha256": hashlib.sha256(data).hexdigest()}
    plan_outbox.queue_chat(db, server.sub, doc, ("draft", "/files", body), kind="file")
    plan_outbox.queue_chat(db, server.sub, doc, ("post", "/messages", {"files": ["draft"]}))

    def locked(path, **kw):
        raise PermissionError

    def upload(*args):
        with monkeypatch.context() as patch:
            patch.setattr(chat_cache.shutil, "rmtree", lambda *a, **kw: None)
            patch.setattr(Path, "unlink", locked)
            asyncio.run(link.drop(conv))
        assert path.exists() and chat_cache.pending_files(db)
        join()
        return {"file": {"id": "a" * 32}}

    monkeypatch.setattr(api, "upload_file", upload)
    plan_outbox.deliver_chat(db, server.sub, doc, lambda tail, body: api.outbox_send(conv, tail, body))
    assert not original_membership() and conv in link.members
    assert plan_outbox.chat_row_in_doc(db, server.sub, doc, "draft")["state"] == "refused"
    chat_cache.sweep_files(db)
    assert not path.exists()
    assert chat_cache.cached_file(db, ORG, "a" * 32) is None


@pytest.mark.variant("Rejoining before cleanup leaves only the outbox to distinguish reclaimed uploads from stale ones")
def test_attachment_cleanup_rejoined_org_reaps_only_unclaimed_staged_files(db, monkeypatch):
    from brindle import plan_outbox

    conv = "c_general"
    doc = f"{ORG}/{conv}"
    folder = chat_cache.files_dir(ORG, conv)
    folder.mkdir(parents=True)
    chat_cache.note_head(db, ORG, conv, 1)
    stale, reclaimed = folder / "old.txt", folder / "reclaimed.txt"
    for path in (stale, reclaimed):
        path.write_bytes(b"staged")
        plan_outbox.queue_chat(db, "me", doc, (path.name, "/files", {"path": str(path)}), kind="file")

    def locked(path, **kw):
        raise PermissionError

    with monkeypatch.context() as patch:
        patch.setattr(chat_cache.shutil, "rmtree", lambda *a, **kw: None)
        patch.setattr(Path, "unlink", locked)
        chat_cache.forget_org(db, ORG)
    assert stale.exists() and reclaimed.exists()
    chat_cache.note_head(db, ORG, conv, 2)
    assert plan_outbox.resend_chat(db, "me", doc, reclaimed.name) == "moved"
    chat_cache.apply_retention(db, ORG, 0, 0)
    assert not stale.exists()
    assert reclaimed.read_bytes() == b"staged"


@pytest.mark.variant("A first check that answers signed out must clean up too: only a live sign-out transition did")
def test_offline_cleanup_a_signed_out_cold_start_deletes_the_cache_an_earlier_run_left(monkeypatch):
    db = DB()
    chat_cache.apply_events(db, ORG, "c_general", [message("c_general", 1, "hi")], head=1)
    assert chat_cache.orgs(db) == [ORG]
    folder = chat_cache.files_dir(ORG, "c_general")
    folder.mkdir(parents=True)
    (folder / "staged").write_bytes(b"old")
    rechecks = Rechecks()

    async def scenario() -> None:
        parked = rechecks._parked = asyncio.get_running_loop().create_future()
        acct = AccountLink(account=lambda: None, wait=rechecks.wait)     # the daemon was stopped before the sign-out
        with monkeypatch.context() as patch:
            patch.setattr(chat_cache.shutil, "rmtree", lambda *a, **kw: None)
            task = asyncio.create_task(acct.run())
            await parked                    # the first check answered: definitively signed out
        assert acct.link is None and chat_cache.orgs(db) == []
        assert folder.exists()
        await rechecks.next()
        assert not folder.exists()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    asyncio.run(scenario())


class DailyWaits:
    """A link's injected wait: each wait parks until released, and ``parked`` says which one is waiting."""

    def __init__(self) -> None:
        self.gates: dict[float, asyncio.Future] = {}
        self.arrived: dict[float, asyncio.Future] = {}

    def future(self, table: dict[float, asyncio.Future], seconds: float) -> asyncio.Future:
        """One future per wait until it is released: an arrival that came before ``parked`` is kept."""
        return table.setdefault(seconds, asyncio.get_running_loop().create_future())

    async def wait(self, seconds: float) -> None:
        gate = self.future(self.gates, seconds)
        if not (arrived := self.future(self.arrived, seconds)).done():
            arrived.set_result(None)
        await gate

    async def parked(self, seconds: float) -> None:
        """Until a wait of ``seconds`` is parked; a link that never makes one fails the test, not hangs it."""
        await asyncio.wait_for(asyncio.shield(self.future(self.arrived, seconds)), 5)

    def release(self, seconds: float) -> None:
        self.arrived.pop(seconds, None)
        self.gates.pop(seconds).set_result(None)


class DownApi(FakeApi):
    def bootstrap(self) -> dict:
        self.calls.append(("bootstrap",))
        raise OSError("offline")


@pytest.mark.variant("Retention must run from run() while the bootstrap keeps failing, not only after a bootstrap succeeds")
def test_offline_cleanup_retention_sweeps_at_start_and_daily_while_the_bootstrap_fails(monkeypatch, request):
    from test_inbox_team import ME, Library, _chat_item

    from brindle import bus, inbox_team
    from brindle.pro import review_queue

    db = DB()
    clock = FakeClock()
    chat_cache.set_person(db, ORG, "retention_days", 1)
    chat_cache.apply_events(db, ORG, "c_general", [message("c_general", 1, "old")], head=1)
    clock.now += 2 * chat_link.DAY                  # the device was off for two days; its cache is past retention
    backoff, daily = DailyWaits(), DailyWaits()
    library = Library()
    library.items = [
        _chat_item("old", "mention", org=ORG),
        _chat_item("uncached", "direct", org=ORG, seq=9, created_at=int(clock.now), at=int(clock.now)),
        _chat_item("work", "work_request", org=ORG, request="r_9", waiting=True),
        _chat_item("perm", "permission", org=ORG, session="s", id="p", waiting=True),
        _chat_item("other", "mention", org="org_b"),
    ]
    inbox_team.clear()
    request.addfinalizer(inbox_team.clear)
    monkeypatch.setattr(review_queue, "account", lambda *args: (library, ME, "tok"))
    assert inbox_team.poll(db)

    def keys():
        return {item.item_key for item in inbox_team.items(ME, db)}

    preserved = {"work", "perm", "other"}
    assert keys() == preserved | {"old", "uncached"}

    async def scenario() -> None:
        link = ChatLink(DownApi(), FakeTransport(), clock=clock, wait=backoff.wait)
        link.expected_sub = ME
        link._retain_wait = daily.wait              # (a link without a retention timer ignores this)
        link.start()
        await backoff.parked(live_docs.BACKOFF[0])  # the bootstrap failed and the link is waiting to reconnect
        assert ("bootstrap",) in link.api.calls and not link.live
        try:
            await daily.parked(chat_link.DAY)       # the start sweep is done
        except TimeoutError:                        # no sweep is scheduled: the checks below show what stays
            pass
        assert cached(db, "c_general") == []        # nothing readable or searchable stays past retention
        assert keys() == preserved | {"uncached"}
        before = bus.tail(db, kinds=(inbox_team.CHANGED,))[-1]["id"]
        clock.now += 2 * chat_link.DAY
        daily.release(chat_link.DAY)
        await daily.parked(chat_link.DAY)           # only the Inbox has content to expire
        assert keys() == preserved
        assert bus.tail(db, before, kinds=(inbox_team.CHANGED,))

        chat_cache.apply_events(db, ORG, "c_general", [{**message("c_general", 2, "new"), "at": int(clock.now)}], head=2)
        clock.now += 2 * chat_link.DAY
        daily.release(chat_link.DAY)
        await daily.parked(chat_link.DAY)           # the daily sweep ran with the bootstrap still failing
        assert cached(db, "c_general") == []
        await link.stop()

    parse = inbox_team._rows

    def held_feed(body):
        rows = parse(body)
        asyncio.run(scenario())
        return rows

    with monkeypatch.context() as held:
        held.setattr(inbox_team, "_rows", held_feed)
        inbox_team.poll(db)
    assert keys() == preserved
    inbox_team.poll(db)                             # even a later feed can still carry expired excerpts
    assert keys() == preserved


class StricterApi(FakeApi):
    def bootstrap(self) -> dict:
        boot = super().bootstrap()
        boot["settings"]["retention_days"] = 1
        return boot


@pytest.mark.variant("A bootstrap that tightens retention after the start sweep stamped the day must sweep again")
def test_offline_cleanup_a_stricter_bootstrap_policy_sweeps_again_after_the_start_sweep():
    db = DB()
    clock = FakeClock()
    day = chat_link.DAY
    chat_cache.set_person(db, ORG, "retention_days", 30)
    old, newer = {**message("c_general", 1, "two days old"), "at": int(clock.now - 2 * day)}, \
        {**message("c_general", 2, "half a day old"), "at": int(clock.now - day / 2)}
    chat_cache.apply_events(db, ORG, "c_general", [old, newer], head=2)
    daily = DailyWaits()

    async def scenario() -> None:
        link = ChatLink(StricterApi(convs={"c_general": [old, newer]}), FakeTransport(), clock=clock)
        link._retain_wait = daily.wait
        retaining = asyncio.create_task(link._retain_daily())
        await daily.parked(day)                     # the start sweep, from the cached 30 days
        assert cached(db, "c_general") == [1, 2]
        clock.now += 10
        await link.refresh()                        # the server says one day: the same day's sweep runs again
        assert cached(db, "c_general") == [2]
        clock.now += day - 10                       # the daily tick is a day after the start, not after the refresh
        daily.release(day)
        await daily.parked(day)
        assert cached(db, "c_general") == []
        retaining.cancel()
        await asyncio.gather(retaining, return_exceptions=True)
        await link.stop()

    asyncio.run(scenario())


@pytest.mark.variant("A sweep that failed must not count as done: the next refresh with the same policy repeats it")
def test_offline_cleanup_a_failed_sweep_is_repeated_by_the_next_refresh(monkeypatch):
    db = DB()
    clock = FakeClock()
    chat_cache.set_person(db, ORG, "retention_days", 30)
    old = {**message("c_general", 1, "two days old"), "at": int(clock.now - 2 * chat_link.DAY)}
    chat_cache.apply_events(db, ORG, "c_general", [old], head=1)
    real, failures = chat_cache.apply_retention, [OSError("the cache is locked")]

    def flaky(db: DB, org: str, days: int, now: float) -> int:
        if days == 1 and failures:
            raise failures.pop()
        return real(db, org, days, now)

    monkeypatch.setattr(chat_cache, "apply_retention", flaky)

    async def scenario() -> None:
        link = ChatLink(StricterApi(convs={"c_general": [old]}), FakeTransport(), clock=clock)
        await link._retain()                        # the cached 30 days keep it
        with pytest.raises(OSError):
            await link.refresh()                    # the stricter policy is saved, its sweep fails
        assert cached(db, "c_general") == [1]
        await link.refresh()                        # the same policy again, the same day
        assert cached(db, "c_general") == []
        await link.stop()

    asyncio.run(scenario())


def test_offline_cleanup_a_link_made_by_a_factory_that_fails_once_is_made_by_the_next_check():
    rechecks = Rechecks()

    async def scenario() -> None:
        idle, make = offline_links(ORG)
        failures = [OSError("the link couldn't be built")]

        def flaky(org: str) -> ChatLink:
            if failures:
                raise failures.pop()
            return make(org)

        parked = rechecks._parked = asyncio.get_running_loop().create_future()
        acct = AccountLink(account=lambda: (ORG, "usr_me"), make=flaky, wait=rechecks.wait)
        task = asyncio.create_task(acct.run())
        await parked
        assert acct.link is None                    # the first setup failed
        await rechecks.next()                       # the same account is checked again
        assert acct.link is not None and chat_link.active() is acct.link
        await idle[ORG]
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await acct.stop()

    asyncio.run(scenario())


@pytest.mark.variant("Switching organizations must evict the old cache even when the subject stays the same")
def test_hold659_an_org_switch_stops_the_old_link_deletes_its_cache_and_starts_the_new_orgs():
    db = DB()
    rechecks = Rechecks()
    answers = [(ORG, "usr_me"), ("org_b", "usr_me")]

    async def scenario() -> None:
        idle, make = offline_links(ORG, "org_b")
        acct = AccountLink(account=lambda: answers[rechecks.count], make=make, wait=rechecks.wait)
        task = asyncio.create_task(acct.run())
        await idle[ORG]
        assert rechecks.count == 1
        old = acct.link
        assert chat_cache.orgs(db) == [ORG]

        await rechecks.next()               # the person switched to org_b
        assert old._stopping and acct.link is not old and acct.link.org == "org_b"
        assert chat_link.active() is acct.link
        await idle["org_b"]
        assert chat_cache.orgs(db) == ["org_b"]
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await acct.stop()

    asyncio.run(scenario())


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


class ProfileApi(FakeApi):
    """A server whose person profile another device changes: the bootstrap's `me` is what it holds now."""

    def __init__(self, **kw) -> None:
        super().__init__(**kw)
        self.profile: dict = {"handle": "maya", "notify": {"paused": False}}

    def bootstrap(self) -> dict:
        boot = super().bootstrap()
        boot["me"] = {**boot["me"], **self.profile}
        return boot


def test_profile_refresh_another_devices_profile_change_reaches_the_cached_me():
    # Device A holds the profile it read at bootstrap. Device B pauses notifications and changes the
    # handle; the server's `profile` person event reaches A, whose `GET /chat` serves the cached `me`.
    api = ProfileApi(convs={"c_general": [message("c_general", 1, "hi")]})
    db = DB()
    link = ChatLink(api, FakeTransport(), clock=FakeClock())
    states: list[str] = []
    link._publish = lambda db, what, **fields: states.append(what)

    async def scenario() -> None:
        link._conn = FakeConnection([])
        await link.refresh()
        await link._catching["c_general"]
        [subscription] = link._subs
        link.subscribed.add("c_general")
        # No thin event arrives for this message. Only the profile refresh learns its head.
        api.log["c_general"].append(message("c_general", 2, "missed"))
        assert chat_cache.person(db, ORG, "me")["handle"] == "maya"
        api.profile = {"handle": "maya2", "notify": {"paused": True}}      # device B's change
        states.clear()
        await link.on_person_event({"seq": 1, "t": "profile"})
        await asyncio.gather(*link._catching.values())
        assert cached(db, "c_general") == [1, 2]
        assert link._subs == {subscription: "c_general"}
        await link.stop()

    asyncio.run(scenario())

    me = chat_cache.person(db, ORG, "me")
    assert (me["handle"], me["notify"]) == ("maya2", {"paused": True})
    assert (link.me["handle"], link.me["notify"]) == ("maya2", {"paused": True})
    assert "state" in states


class BusyOutboxApi(FakeApi):
    """``c_busy`` answers every outbox send with ``chat_busy``; ``c_other`` takes its rows."""

    def __init__(self, **kw) -> None:
        super().__init__(**kw)
        self.sent: list[str] = []
        self.loop: asyncio.AbstractEventLoop | None = None
        self.other_sent = asyncio.Event()

    def outbox_send(self, conv: str, tail: str, body: dict) -> dict:
        self.sent.append(conv)
        if conv == "c_busy":
            raise ChatError(429, "chat_busy")
        self.loop.call_soon_threadsafe(self.other_sent.set)
        return {}


class BusyOutboxConnection(FakeConnection):
    """Says one thin event for ``c_other``; once the busy conversation is waiting, wakes it again (a route
    queueing a row) and closes when ``c_other``'s row has left."""

    def __init__(self, api: BusyOutboxApi) -> None:
        super().__init__([{"type": "data", "id": "s2",
                           "event": {"v": 1, "org": ORG, "conv": "c_other", "seq": 1, "t": "message"}}])
        self.api, self.link = api, None
        self.read = False
        self.woke_running = False
        self.waiting = asyncio.Event()

    async def recv(self) -> str | None:
        if self.frames:
            self.read = True
            self.api.log["c_other"].append(message("c_other", 1, "said while c_busy waits"))
            return self.frames.pop(0)
        await self.waiting.wait()
        self.link.wake("c_busy")
        loop = asyncio.get_running_loop()
        woken = loop.create_future()
        loop.call_soon(woken.set_result, None)      # after the wake's own callback, which was queued first
        await woken
        self.woke_running = "c_busy" in getattr(self.link, "_outbound_again", ())
        await self.api.other_sent.wait()
        return None


def test_busy_conversation_on_startup_holds_up_neither_the_socket_nor_other_conversations_and_ends_on_disconnect():
    from brindle import plan_outbox

    api = BusyOutboxApi(convs={"c_busy": [], "c_other": []})
    conn = BusyOutboxConnection(api)
    db = DB()
    plan_outbox.queue_chat(db, "usr_me", f"{ORG}/c_busy", ("k_busy", "/messages", {"text": "held"}))
    plan_outbox.queue_chat(db, "usr_me", f"{ORG}/c_other", ("k_other", "/messages", {"text": "free"}))
    read_at_wait: list[bool] = []

    async def wait(seconds: float) -> None:
        read_at_wait.append(conn.read)
        conn.waiting.set()
        if not conn.read:       # the socket is held up behind the busy row: let the run end and fail
            link._stopping = True
            return
        await asyncio.Event().wait()    # the server stays busy: only the disconnect ends this wait

    link = ChatLink(api, FakeTransport(conn), clock=FakeClock(), wait=wait)
    conn.link = link

    async def scenario() -> None:
        api.loop = link._loop = asyncio.get_running_loop()     # as run() sets it, so wake() reaches the loop
        try:
            await link.resume()
        finally:
            await link.stop()

    asyncio.run(scenario())

    assert read_at_wait == [True]                       # the socket was read while c_busy waited
    assert cached(db, "c_other") == [1]                 # and its inbound event applied
    assert conn.woke_running                            # the wake reached the delivery already in flight
    assert api.sent.count("c_busy") == 1                # and started no second send
    assert "c_other" in api.sent                        # the other conversation's row left all the same
    assert [r["state"] for r in plan_outbox.chat_rows(db, "usr_me", f"{ORG}/c_busy")] == ["waiting"]


class BusySessionApi(FakeApi):
    """``root_busy``'s status answers every send with ``chat_busy``; ``root_free``'s is taken."""

    def __init__(self, **kw) -> None:
        super().__init__(**kw)
        self.sent: list[str] = []
        self.loop: asyncio.AbstractEventLoop | None = None
        self.free_sent = asyncio.Event()

    def session_status(self, session: str, body: dict) -> dict:
        self.sent.append(session)
        if session == "root_busy":
            raise ChatError(429, "chat_busy")
        self.loop.call_soon_threadsafe(self.free_sent.set)
        return {}


class CountedUploader:
    """The uploader's pass (status, renewal, log), counted."""

    org: str | None = None

    def __init__(self) -> None:
        self.ticks = 0

    def tick(self, now: float) -> None:
        self.ticks += 1


def test_busy_session_waits_alone_while_upload_ticks_and_other_roots_go_on_and_settles_on_disconnect(monkeypatch):
    from brindle import plan_outbox
    from brindle.pro import session_log

    monkeypatch.setattr(session_log, "on_queued", None)    # the pass sets it: put back after the test
    api = BusySessionApi()
    db = DB()
    for root in ("root_busy", "root_free"):     # the busy root's row is the older: it is sent first
        session_log.note_offered(db, root, ORG, "c_general")
        plan_outbox.queue_chat(db, "usr_me", session_log.doc(ORG, root),
                               (f"k_{root}", "/status", {"tag": "index"}), kind="session")
    uploader = CountedUploader()
    busy_waiting = asyncio.Event()
    uploading: list[asyncio.Task] = []

    def disconnect() -> None:
        link.live = False
        link._ended.set()

    def awaiting(task: asyncio.Task) -> list[str]:
        """The coroutines ``task`` is suspended in, outermost first."""
        names, coro = [], task.get_coro()
        while coro is not None and hasattr(coro, "cr_code"):
            names.append(coro.cr_code.co_name)
            coro = coro.cr_await
        return names

    async def turn() -> None:
        loop = asyncio.get_running_loop()
        turned = loop.create_future()
        loop.call_soon(turned.set_result, None)     # after any callback already queued (a wake's)
        await turned

    async def wait(seconds: float) -> None:
        if seconds != chat_link.UPLOAD_EVERY:       # waiting out chat_busy
            busy_waiting.set()
            if "_busy_wait" in awaiting(uploading[0]):
                # The upload pass itself waits it out: no tick and no other root until it ends.
                disconnect()
                return
            await asyncio.Event().wait()    # the server stays busy: only the disconnect ends this wait
        if uploader.ticks >= 2:
            await busy_waiting.wait()
            await api.free_sent.wait()
            link.wake_session("root_busy")  # a row queued meanwhile wakes the root already in flight
            await turn()
            disconnect()

    link = ChatLink(api, FakeTransport(), clock=FakeClock(), wait=wait)
    link.uploader = uploader
    link.me = {"sub": "usr_me"}

    async def scenario() -> None:
        api.loop = link._loop = asyncio.get_running_loop()
        link._ended, link.live = asyncio.Event(), True
        uploading.append(asyncio.ensure_future(link.upload_sessions()))
        try:
            await uploading[0]
            await asyncio.gather(*link._tasks)      # the busy root's delivery settles on the disconnect
        finally:
            await link.stop()

    asyncio.run(scenario())

    assert uploader.ticks == 2                          # the renewal pass came round again while root_busy waited
    assert "root_free" in api.sent                      # the other root's row left all the same
    assert api.sent.count("root_busy") == 1             # the second pass and the wake joined its one delivery
    states = [r["state"] for r in plan_outbox.chat_rows(db, "usr_me", session_log.doc(ORG, "root_busy"))]
    assert states == ["waiting"]                        # left for the next connect


# -- a connection that proves it is alive, and recovers in seconds ------------------------------------


async def turns(n: int) -> None:
    """``n`` turns of the event loop: whatever is ready runs, and no clock is involved."""
    loop = asyncio.get_running_loop()
    for _ in range(n):
        turn = asyncio.Event()
        loop.call_soon(turn.set)
        await turn.wait()


class TimedConnection(FakeConnection):
    """A delivery socket on a fake clock. It says each scripted frame at its time (seconds after it was
    set up; a callable is called instead, None closes it) and is otherwise silent, moving the loop's
    clock and the wall clock on a second at a time until the link leaves it."""

    END = 2000.0

    def __init__(self, script: list[tuple] = (), *, clock: FakeClock | None = None, wall: FakeClock | None = None,
                 answers_until: float | None = None, answer_takes: float = 0.0) -> None:
        super().__init__([])
        self.script = list(script)
        self.clock, self.wall = clock or FakeClock(), wall or FakeClock()
        self.quiet = 300.0                      # what AppSync's ack allows
        self.answers_until = answers_until      # a ping sent before this is answered; None: it never answers one
        self.answer_takes = answer_takes        # seconds before the answer to a ping is read
        self.answers_due: list[float] = []
        self.pings = self.pongs = 0
        self.start: float | None = None

    @property
    def age(self) -> float:
        return 0.0 if self.start is None else self.clock.now - self.start

    async def ping(self) -> None:
        self.pings += 1
        if self.answers_until is not None and self.age < self.answers_until:
            self.answers_due.append(self.age + self.answer_takes)
            self._answer()

    def _answer(self) -> None:
        while self.answers_due and self.answers_due[0] <= self.age:
            self.answers_due.pop(0)
            self.pongs += 1

    async def recv(self) -> str | None:
        if self.start is None:
            self.start = self.clock.now
        while True:
            self._answer()
            while self.script and self.script[0][0] <= self.age:
                said = self.script.pop(0)[1]
                if said is None or isinstance(said, dict):
                    return said and json.dumps(said)
                said()
            assert self.age < self.END, "the link never left the silent socket"
            self.clock.now += 1.0
            self.wall.now += 1.0
            await turns(1)


def lived(monkeypatch, link: ChatLink, *conns: TimedConnection) -> list[float]:
    """How long each of ``conns`` lasted, one after the other, as ``link``'s delivery socket."""
    async def scenario() -> list[float]:
        loop = link._loop = asyncio.get_running_loop()
        monkeypatch.setattr(loop, "time", conns[0].clock)
        # Windows' real clock ticks every 16 ms, so its loop runs a timer that much early: a whole turn here.
        monkeypatch.setattr(loop, "_clock_resolution", 1e-9)
        ages = []
        try:
            for conn in conns:
                await link.resume()
                ages.append(conn.age)
            return ages
        finally:
            await link.stop()

    return asyncio.run(scenario())


def test_chat_reliability_a_real_socket_hears_the_answer_to_its_ping():
    async def scenario() -> int | None:
        reader = asyncio.StreamReader()
        peer = WSConnection(ConnectionType.SERVER)

        class Peer(FakeWriter):
            def write(self, data):
                peer.receive_data(data)
                for event in peer.events():
                    if isinstance(event, Request):
                        reader.feed_data(peer.send(AcceptConnection()))
                    elif isinstance(event, Ping):
                        reader.feed_data(peer.send(event.response()))
                        reader.feed_data(peer.send(TextMessage(data="said after the answer")))

            async def drain(self):
                pass

        conn = await live_docs.WsConnection.open(reader, Peer(), "chat.example", "/chat/live", "tok")
        socket = chat_link.DeliverySocket(conn, 300.0)
        await socket.ping()
        assert await socket.recv() == "said after the answer"
        return socket.pongs

    assert asyncio.run(scenario()) == 1


@pytest.mark.variant("a closed lid: the dead socket was kept, and called live, for the five minutes the ack allows")
def test_chat_reliability_a_socket_that_dies_without_a_word_is_left_within_half_a_minute(monkeypatch):
    """The ack allows five minutes of silence, and a socket cut off by a closed lid or a change of
    network says nothing ever again. One that has answered pings is left when it stops, and until it is
    left the link's state says it is in doubt."""
    said: dict[str, bool] = {}
    died = 40
    conn = TimedConnection([(20, lambda: said.update(answering=link.live)),
                            (56, lambda: said.update(silent=link.live))], answers_until=died)
    link = ChatLink(FakeApi(convs={"c_general": []}), FakeTransport(conn), clock=conn.wall)
    [age] = lived(monkeypatch, link, conn)
    assert age - died <= 30
    assert said == {"answering": True, "silent": False}


@pytest.mark.variant("an answer found late was taken for life at that moment: the rig's dead socket lasted 37 s")
def test_chat_reliability_an_answer_read_behind_other_frames_is_not_a_fresh_sign_of_life(monkeypatch):
    """The answer to the ping at set-up is read behind the frames that follow it, while nobody looks.
    It says the socket was alive when it was asked, not when the answer is found."""
    died = 5
    conn = TimedConnection([(1, {"type": "ka"})], answers_until=died, answer_takes=3)
    link = ChatLink(FakeApi(convs={"c_general": []}), FakeTransport(conn), clock=conn.wall)
    [age] = lived(monkeypatch, link, conn)
    assert age - died <= 30


@pytest.mark.variant("a server that answers no ping had its healthy socket dropped every half minute")
def test_chat_reliability_a_socket_that_never_answers_a_ping_is_judged_by_its_keep_alives(monkeypatch):
    """Nothing says AppSync answers a ping: a missing answer proves nothing on a socket that never gave
    one. It stays while its keep-alives come, and is left once two of them are missed."""
    ka = {"type": "ka"}
    said: dict[str, bool] = {}
    conn = TimedConnection([*((60.0 * n, ka) for n in range(1, 11)),
                            (630, lambda: said.update(in_rhythm=link.live)),
                            (700, lambda: said.update(overdue=link.live))])
    link = ChatLink(FakeApi(convs={"c_general": []}), FakeTransport(conn), clock=conn.wall)
    [age] = lived(monkeypatch, link, conn)
    assert 600 + 2 * 60 <= age <= 600 + 3 * 60
    assert said == {"in_rhythm": True, "overdue": False}


@pytest.mark.variant("the rhythm that drops a dead socket early must not drop the next, slower one on every connection")
def test_chat_reliability_a_socket_left_for_late_keep_alives_does_not_cost_the_next_quiet_one(monkeypatch):
    ka = {"type": "ka"}
    clock, wall = FakeClock(), FakeClock()
    dead = TimedConnection([(60, ka), (120, ka)], clock=clock, wall=wall)
    slower = TimedConnection([(200, ka), (400, ka), (450, None)], clock=clock, wall=wall)
    link = ChatLink(FakeApi(convs={"c_general": []}), FakeTransport(dead, slower), clock=wall)
    ages = lived(monkeypatch, link, dead, slower)
    assert ages[0] <= 120 + 3 * 60  # left on its own rhythm, long before the ack's five minutes
    assert not slower.script        # and the next read to its own end, though that rhythm was three times as fast


@pytest.mark.variant("a busy daemon: each late look asked again, which moved the limit on")
def test_chat_reliability_a_look_that_comes_late_judges_the_ping_that_is_out(monkeypatch):
    """A busy daemon may get back to the socket long after its ping went unanswered. The ping that is
    out decides: asking again first would move the limit on with every late look."""
    clock, wall = FakeClock(), FakeClock()

    def stalled() -> None:
        clock.now += 20
        wall.now += 20

    conn = TimedConnection([(18, stalled)], clock=clock, wall=wall, answers_until=10)
    link = ChatLink(FakeApi(convs={"c_general": []}), FakeTransport(conn), clock=wall)
    [age] = lived(monkeypatch, link, conn)
    assert age <= 18 + 20 + 4


def test_chat_reliability_a_server_that_hangs_up_on_a_ping_is_not_pinged_for_ever(monkeypatch):
    """Nothing says how AppSync takes a ping. Were a server to close every socket that sent one, the
    link would connect and be hung up on without end: after two in a row it stops asking."""
    clock, wall = FakeClock(), FakeClock()
    hung_up = [TimedConnection([(1, None)], clock=clock, wall=wall) for _ in range(2)]
    spared = TimedConnection([(60, {"type": "ka"}), (100, None)], clock=clock, wall=wall)
    link = ChatLink(FakeApi(convs={"c_general": []}), FakeTransport(*hung_up, spared), clock=wall)
    lived(monkeypatch, link, *hung_up, spared)
    assert [conn.pings for conn in (*hung_up, spared)] == [1, 1, 0]


@pytest.mark.parametrize("person, within", [
    pytest.param(True, 2, id="the-person-is-back"),
    pytest.param(False, 6, id="nobody-there", marks=pytest.mark.variant(
        "with no ping and no keep-alive rhythm the only look was at the ack's limit, five minutes after waking")),
])
def test_chat_reliability_a_socket_that_sat_through_a_suspended_machine_is_left(monkeypatch, person, within):
    """The loop's clock stands still while the machine is suspended, so no deadline of the socket's
    comes due on waking: the wall clock running ahead of it says what happened. At once when the person
    is at the app, and within seconds when nobody is, whatever else the socket can be judged by."""
    wall = FakeClock()

    def lid_opened() -> None:
        wall.now += 3600
        if person:
            link.saw_person()

    conn = TimedConnection([(20, lid_opened)], wall=wall, answers_until=TimedConnection.END)
    if not person:
        conn.pongs = None       # a socket that cannot be pinged
    link = ChatLink(FakeApi(convs={"c_general": []}), FakeTransport(conn), clock=wall)
    [age] = lived(monkeypatch, link, conn)
    assert age <= 20 + within


@pytest.mark.parametrize("tail, body, page", [
    pytest.param("/messages", {"text": "hi"}, False, id="empty-object",
                 marks=pytest.mark.variant("a 200 with an empty object marked the message sent, and it was lost")),
    pytest.param("/read", {"read_seq": 1}, True, id="web-page"),
])
def test_chat_reliability_only_the_servers_own_answer_counts_as_sent(monkeypatch, tail, body, page):
    """A gateway, a sign-in wall or a proxy can answer 200 with something that is not the chat server's
    answer. The row it was sent for keeps waiting: marked sent, the message would be lost for good."""
    from brindle import plan_outbox
    from brindle.pro import auth

    html = b"<html>Sign in to continue</html>"
    answer = {auth.TEXT_KEY: html.decode(), auth.BINARY_KEY: html, auth.CONTENT_TYPE_KEY: "text/html"} if page else {}
    monkeypatch.setattr(auth, "authed", lambda *args, **kwargs: (200, answer))
    api = chat_link.ChatApi(ORG, session=lambda: (object(), object()), device=lambda: "d1")
    link = ChatLink(api, FakeTransport())
    link.me = {"sub": "usr_me"}
    db = DB()
    plan_outbox.queue_chat(db, "usr_me", f"{ORG}/c_general", ("k1", tail, body))

    async def scenario() -> None:
        try:
            await link.drain_outbox()
        finally:
            await link.stop()

    asyncio.run(scenario())
    assert plan_outbox.chat_row(db, "usr_me", f"{ORG}/", "k1")["state"] == "waiting"


@pytest.mark.variant("a dead socket: the answer to a send is the only word of the messages missed")
def test_chat_reliability_a_send_fetches_what_is_new_without_the_socket():
    """The server's answer to a send names the conversation's new head. With the socket dead and nobody
    the wiser, that answer is the only word of it: the person's own message and what they missed are
    fetched on its strength."""
    from brindle import plan_outbox

    conv = "c_general"

    class Server(FakeApi):
        def outbox_send(self, conv: str, tail: str, body: dict) -> dict:
            seq = len(self.log[conv]) + 1
            self.log[conv].append(message(conv, seq, body["text"]))
            return {"id": f"{conv}:{seq}", "seq": seq, "duplicate": False}

    log = [message(conv, 1, "seen")]
    api = Server(convs={conv: log})
    db = DB()
    chat_cache.apply_events(db, ORG, conv, log, head=1)
    plan_outbox.queue_chat(db, "usr_me", f"{ORG}/{conv}", ("k1", "/messages", {"text": "mine"}))
    link = ChatLink(api, FakeTransport(), clock=FakeClock())

    async def scenario() -> None:
        try:
            await link.refresh()
            api.log[conv].append(message(conv, 2, "said while the socket was dead"))
            await link.drain_outbox()
            await asyncio.gather(*link._catching.values())
        finally:
            await link.stop()

    asyncio.run(scenario())
    assert cached(db, conv) == [1, 2, 3]


@pytest.mark.parametrize("said_at, tries, proof, proved_at, back_at, went_by, others", [
    pytest.param(27, 1, None, 36, 29, 41, {}, id="its-ping-is-answered",
                 marks=pytest.mark.variant("a send that failed on a live socket waited for the next connect")),
    pytest.param(27, 1, {"type": "ka"}, 60, 29, 62, {}, id="a-socket-that-answers-no-ping-says-a-frame",
                 marks=pytest.mark.variant("with only a ping's answer to go by, the row waited for the next connect")),
    pytest.param(27, 1, "saw_person", 45, 29, 47, {}, id="or-the-person-is-seen",
                 marks=pytest.mark.variant("only a write in the same conversation started the rows that waited")),
    pytest.param(27, 1, None, 36, 100, 122, {}, id="the-server-stays-away",
                 marks=pytest.mark.variant("a ping asked for at every failure sent the row again each round trip")),
    pytest.param(27, 1, None, 36, 100, 122, {41: "c_two", 53: "c_three", 65: "c_four"},
                 id="more-conversations-fail-as-it-stays-away",
                 marks=pytest.mark.variant("each conversation's first failure pinged, and every answer sent all again")),
    pytest.param(24, 2, None, 36, 30, 41, {}, id="a-ping-was-out-as-it-failed",
                 marks=pytest.mark.variant("the answer to a ping from before the failure passed for the one it asks for")),
])
def test_chat_reliability_a_send_that_failed_on_the_network_goes_again_in_seconds(
        monkeypatch, said_at, tries, proof, proved_at, back_at, went_by, others):
    """The person sends on a socket that is up, and the server can't be reached until ``back_at``. No
    wait of the link's own sends the row again: it stays queued, tried ``tries`` times, until the
    socket shows at ``proved_at`` that the path works. That is the answer, read seven seconds on
    (longer than the wait there used to be), to the one ping the failures ask for, then each regular
    ping's while the server stays away, however many conversations fail meanwhile. A ping from before
    the failure (the send at 24 has one out, answered at 23 and seen at 26) starts the row once more
    and is not that ping. A socket that answers no ping says it by its next frame, and the person seen
    at the app starts the rows too."""
    from brindle import plan_outbox
    from brindle.pro import auth

    conv = "c_general"
    tried: dict[str, list[float]] = {}
    before: list[tuple] = []

    class Flaky(FakeApi):
        def outbox_send(self, conv: str, tail: str, body: dict) -> dict:
            tried.setdefault(conv, []).append(conn.age)
            if conn.age < back_at:
                raise auth.TransportError("no route to the server", network=auth.NETWORK_OFFLINE)
            return {"seq": 1}

    def waiting(conv: str) -> bool:
        return bool(plan_outbox.chat_rows(db, "usr_me", f"{ORG}/{conv}"))

    def say(conv: str) -> None:
        plan_outbox.queue_chat(db, "usr_me", f"{ORG}/{conv}", ("k1", "/messages", {"text": "hi"}))
        link._kick_outbox(conv)

    async def on_loop(fn, *args, **kwargs):     # every step is a turn of the loop, none a thread's: the
        return fn(*args, **kwargs)              # socket's clock, a second a turn, stands still meanwhile

    conn = TimedConnection(answers_until=None if proof else TimedConnection.END, answer_takes=7.0)
    link = ChatLink(Flaky(convs={c: [] for c in (conv, *others.values())}), FakeTransport(conn), clock=conn.wall)
    conn.script = sorted([
        (said_at, lambda: say(conv)), *((at, lambda other=other: say(other)) for at, other in others.items()),
        (proved_at - 1, lambda: before.append((len(tried[conv]), waiting(conv)))),
        *([(proved_at, proof if isinstance(proof, dict) else getattr(link, proof))] if proof else []),
        (back_at + 60, None)], key=lambda entry: entry[0])
    db = DB()
    monkeypatch.setattr(asyncio, "to_thread", on_loop)
    monkeypatch.setattr(link, "_db", lambda fn, *args, **kwargs: on_loop(fn, db, *args, **kwargs))
    lived(monkeypatch, link, conn)
    assert before == [(tries, True)]        # not sent again, and waiting, right up to the proof
    assert not any(waiting(c) for c in tried) and tried[conv][-1] <= went_by
    # Those, the one the proof starts, and about one for every ping while the server stays away.
    assert len(tried[conv]) <= tries + 1 + (back_at - said_at) / chat_link.PING_EVERY


def test_chat_reliability_the_person_acting_ends_a_long_wait_to_connect_but_not_every_time():
    """Offline, the link waits up to half a minute between attempts. Someone who sends a message is
    waiting on the next one: it comes now. A second message a moment later starts no third attempt, so a
    whole team typing at a server that is down does not hammer it."""
    long_waits = 0

    async def wait(seconds: float) -> None:
        nonlocal long_waits
        if seconds < live_docs.BACKOFF[-1]:
            return                      # the short steps, and the spread after a wait that was cut short
        long_waits += 1
        if long_waits < 3:
            link.wake("c_general")
            await turns(20)             # cut short, the wait is cancelled in here
        link._stopping = True

    transport = FakeTransport()
    link = ChatLink(FakeApi(convs={"c_general": []}), transport, clock=FakeClock(), wait=wait)

    async def scenario() -> None:
        try:
            await link.run()
        finally:
            await link.stop()

    asyncio.run(scenario())
    assert len(transport.urls) == len(live_docs.BACKOFF) + 1


def test_chat_reliability_a_404_that_is_not_the_servers_own_passes_like_any_fault():
    """A gateway answers 404 while the server behind it is updated or away, with no error name or one
    of its own, for longer than the whole backoff and with other faults in between. That is never a
    server without Team chat (``NoChatApi``): the link says nothing of the kind and keeps to its short
    backoff, so it is back as soon as the server is."""
    outage = [ChatError(404, "http_404")] * (len(live_docs.BACKOFF) + 2)
    outage += [ChatError(502, "http_502"), ChatError(404, "gateway_down")]

    class BehindGateway(FakeApi):
        def bootstrap(self) -> dict:
            if outage:
                raise outage.pop()
            return super().bootstrap()

    waits: list[float] = []
    said: list[bool] = []
    faults = len(outage)

    async def wait(seconds: float) -> None:
        waits.append(seconds)
        said.append(link.unavailable)
        if len(waits) == faults + 1:
            link._stopping = True

    transport = FakeTransport(FakeConnection([]))
    link = ChatLink(BehindGateway(convs={"c_general": []}), transport, clock=FakeClock(), wait=wait)

    async def scenario() -> None:
        try:
            await link.run()
        finally:
            await link.stop()

    asyncio.run(scenario())
    assert max(waits) < RECHECK and not any(said)
    assert len(transport.urls) == 1     # and the first try the server answered connected


@pytest.mark.parametrize("deliver_notice", [
    pytest.param(True, id="notice-delivered", marks=pytest.mark.variant("a login in a terminal left chat signed out for five minutes")),
    pytest.param(False, id="notice-missed", marks=pytest.mark.variant(
        "an account read wakes the signed-out link after a missed terminal notice")),
])
def test_chat_reliability_a_sign_in_from_another_process_brings_the_link_up_in_seconds(monkeypatch, deliver_notice):
    """``brindle login`` in a terminal is another process than the daemon, which rests ``RECHECK``
    seconds after finding nobody signed in. Either the notice over the daemon's socket or the app's
    account read ends that rest."""
    from test_daemon_actions import TOKEN, _send

    from brindle.daemon import holds, lifecycle
    from brindle.pro import account, auth, license

    identity = None
    reads = []

    def read_account():
        reads.append(identity)
        return identity

    def no_entitlement(**kwargs):
        raise license.LicenseError("signed out")

    async def inline(fn, *args):        # the reads run on the loop: every step is a turn of it, none a thread's
        return fn(*args)

    def login(self, base, device=False) -> int:
        nonlocal identity
        with auth.refresh_lock():
            auth._note_signin()
        identity = (ORG, "usr_me")
        return 0

    class Socket:
        """The daemon's, as the terminal's process finds it: what is sent goes through the daemon's app."""

        def request(self, method: str, path: str, body: str, headers: dict) -> None:
            if not deliver_notice:
                return
            token = headers["Authorization"].removeprefix("Bearer ")
            asked = threading.Thread(target=_send, args=(method, path, json.loads(body)), kwargs={"token": token})
            asked.start()       # the app runs on a loop of its own, as the daemon's does
            asked.join()

        def getresponse(self):
            return SimpleNamespace(read=lambda: b"{}")

        def close(self) -> None:
            pass

    async def scenario() -> None:
        loop = asyncio.get_running_loop()
        rechecks = Rechecks()
        rechecks._parked = loop.create_future()
        monkeypatch.setattr(asyncio, "to_thread", inline)
        monkeypatch.setattr(account.ProAccount, "cmd_login", login)
        monkeypatch.setattr(lifecycle, "read_info", lambda: {"pid": 1, "token": TOKEN})
        monkeypatch.setattr(holds, "daemon_connection", lambda seconds: Socket())
        monkeypatch.setattr(license, "current", no_entitlement)
        idle, make = offline_links(ORG)
        acct = AccountLink(account=read_account, make=make, wait=rechecks.wait)
        acct.start()
        try:
            await rechecks._parked
            if not deliver_notice:
                status, _ = await loop.run_in_executor(None, _send, "GET", "/v1/account")
                assert status == 200
                await turns(10)
                assert reads == [None]
            account.ProAccount().run(["login"])
            if not deliver_notice:
                status, _ = await loop.run_in_executor(None, _send, "GET", "/v1/account")
                assert status == 200
            await turns(30)
            assert acct.link is not None and acct.link.expected_sub == "usr_me"
            await idle[ORG]
        finally:
            await acct.stop()

    asyncio.run(scenario())
