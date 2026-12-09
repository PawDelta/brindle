"""Team chat's link to the server and the device cache (card f3; docs/design/team-chat/spec.md,
sections 5.3 and 5.4). The fake transport and fake ``ChatApi`` here are what later cards' tests import.
"""

from __future__ import annotations

import asyncio
import json

import pytest

from brindle import chat_cache
from brindle.db import DB
from brindle.pro.chat_link import ChatLink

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

    def bootstrap(self) -> dict:
        self.calls.append(("bootstrap",))
        rows = [{"conv": conv, "type": "channel", "head": len(events), "floor": 0}
                for conv, events in self.log.items() if self.members.get(conv)]
        return {"settings": {"team_chat": True}, "me": {"sub": "usr_me", "head": 0}, "conversations": rows,
                "delivery": {"mode": "local", "url": "ws://fake/chat/live", "auth": "frame"}}

    def register_device(self) -> None:
        self.calls.append(("register_device",))

    def person_events(self, after: int) -> dict:
        self.calls.append(("person_events", after))
        return {"events": [], "head": after, "more": False}

    def events(self, conv: str, after: int, limit: int = 100) -> dict:
        self.calls.append(("events", conv, after))
        events = [e for e in self.log.get(conv, []) if e["seq"] > after]
        return {"events": events[:limit], "head": len(self.log.get(conv, [])), "floor": 0,
                "more": len(events) > limit}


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


@pytest.mark.team_chat("f3")
def test_f3_offline_device_resumes_from_its_last_sequence_once_in_order():
    log = [message("c_general", n, f"line {n}") for n in range(1, 6)]
    api = FakeApi(convs={"c_general": log})
    db = DB()
    chat_cache.ensure(db)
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
