"""Team chat presence, the daemon's half: a heartbeat goes to the server only while the person used
brindle lately (the app's ``POST /v1/chat/presence``, or keys in a session), on a fake clock."""

from __future__ import annotations

import asyncio
import json
import threading
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

from test_chat_link import FakeApi, FakeClock, FakeConnection, FakeTransport

from brindle import tmux
from brindle.daemon import routes_chat
from brindle.pro import auth, chat_link
from brindle.pro.chat_link import ChatError, ChatLink

EVERY = json.loads((Path(__file__).parent / "fixtures" / "team_brindle" / "presence_heartbeat.json")
                   .read_text(encoding="utf-8"))["every_seconds"]


class PresenceApi(FakeApi):
    features = ["presence"]
    down = False

    def bootstrap(self) -> dict:
        return {**super().bootstrap(), "features": self.features}

    def presence(self, wanted) -> None:
        if not wanted():
            return
        self.calls.append(("presence",))
        if self.down:
            raise ChatError(503, "unavailable")

    def beats(self) -> int:
        return self.calls.count(("presence",))


class Held(FakeConnection):
    """A socket that stays open until it is closed."""

    def __init__(self) -> None:
        super().__init__([])
        self.shut, self.reading = asyncio.Event(), asyncio.Event()

    async def recv(self) -> str | None:
        self.reading.set()      # the connection is set up
        await self.shut.wait()
        return None

    async def close(self, code: int = 1000) -> None:
        self.shut.set()


class Minutes:
    """The link's wait: it runs out only when the test says."""

    def __init__(self, clock: FakeClock) -> None:
        self.clock, self.asked, self.pending = clock, asyncio.Event(), None

    async def wait(self, seconds: float) -> None:
        mine = self.pending = (seconds, asyncio.Event())
        self.asked.set()
        try:
            await mine[1].wait()
        finally:
            if self.pending is mine:        # cancelled: nothing waits any more
                self.release()

    def release(self) -> None:
        _, gate = self.pending
        self.pending = None
        self.asked.clear()
        gate.set()

    async def idle(self) -> float:
        """Once the heartbeat loop is waiting: how long it asked for."""
        await self.asked.wait()
        return self.pending[0]

    async def elapse(self) -> float:
        self.clock.now += self.pending[0]
        self.release()
        return await self.idle()


def scheduled(link: ChatLink) -> list[asyncio.Task]:
    """The link's tasks still to run: one told to stop is not."""
    return [t for t in link._tasks if not t.done() and not t.cancelling()]


@asynccontextmanager
async def connected(monkeypatch, api: PresenceApi):
    """A connected link, which ``reconnect`` drops and connects again."""

    async def no_uploads() -> None:
        return

    clock = FakeClock()
    typed_ago(monkeypatch, clock, None)
    minutes, sockets = Minutes(clock), [Held(), Held()]
    link = ChatLink(api, FakeTransport(*sockets), clock=clock, wait=minutes.wait, upload=True)
    monkeypatch.setattr(link, "upload_sessions", no_uploads)
    monkeypatch.setattr(chat_link, "_active", link)
    monkeypatch.setattr(chat_link, "signed_in_account", lambda: (api.org, api.sub))
    at = SimpleNamespace(link=link, clock=clock, minutes=minutes)

    async def connect(socket: Held) -> None:
        at.running = asyncio.create_task(link.resume())
        await socket.reading.wait()

    async def reconnect() -> None:
        await sockets[0].close()
        await at.running
        await connect(sockets[1])

    at.reconnect = reconnect
    await connect(sockets[0])
    try:
        yield at
    finally:
        if not at.running.done():       # a link is stopped once
            await link.stop()
        await at.running


def typed_ago(monkeypatch, clock: FakeClock, seconds) -> None:
    """``tmux.last_input``: keys ``seconds`` before now, none at all, or the error given."""
    def last_input(*, typed: bool = False):
        assert typed, "a view the app attached by itself would count as the person"
        if isinstance(seconds, Exception):
            raise seconds
        return None if seconds is None else clock.now - seconds

    monkeypatch.setattr(tmux, "last_input", last_input)


@pytest.mark.parametrize("typed,used_app,beats", [
    pytest.param(None, 30, 1, id="used-the-app-lately",
                 marks=pytest.mark.variant("the app's report counts with no session typed in")),
    pytest.param(130, None, 0, id="typed-too-long-ago",
                 marks=pytest.mark.variant("input older than the limit is not the person being here")),
    pytest.param(500, 10, 1, id="app-later-than-typing",
                 marks=pytest.mark.variant("the later of the two, not the first one there is")),
    pytest.param(tmux.TmuxError("no server"), 10, 1, id="tmux-fails-app-used",
                 marks=pytest.mark.variant("a failed tmux read still leaves the app's report")),
    pytest.param(tmux.TmuxError("no server"), None, 0, id="tmux-fails-app-unused",
                 marks=pytest.mark.variant("a failed tmux read is not input")),
])
def test_a_beat_goes_out_only_for_recent_use(db, monkeypatch, typed, used_app, beats):
    api = PresenceApi()

    async def scenario():
        async with connected(monkeypatch, api) as at:
            await at.minutes.idle()     # connected, with nobody there yet
            assert api.beats() == 0
            typed_ago(monkeypatch, at.clock, typed)
            if used_app is not None:
                ago = EVERY - used_app                  # before the next beat, a minute from now
                at.clock.now += ago
                routes_chat.chat_presence(db, {}, {})
                at.clock.now -= ago
            await at.minutes.elapse()
            assert api.beats() == beats

    asyncio.run(scenario())


def test_a_failed_beat_is_not_sent_again_by_a_new_connection(monkeypatch):
    api = PresenceApi()
    api.down = True

    async def scenario():
        async with connected(monkeypatch, api) as at:
            typed_ago(monkeypatch, at.clock, 1)
            await at.minutes.idle()
            await at.minutes.elapse()
            assert (api.beats(), at.link.live) == (1, True)
            api.down = False
            at.clock.now += 5
            await at.reconnect()
            assert await at.minutes.idle() == EVERY - 5
            assert api.beats() == 1
            await at.minutes.elapse()
            assert api.beats() == 2

    asyncio.run(scenario())


def test_the_heartbeat_runs_only_while_offered_and_on(monkeypatch):
    api = PresenceApi()
    api.features = ["l1"]

    async def scenario():
        async with connected(monkeypatch, api) as at:
            typed_ago(monkeypatch, at.clock, 1)
            assert not scheduled(at.link)       # not offered: no loop at all
            api.features = ["presence"]
            await at.link.refresh()             # a later bootstrap offers it
            assert await at.minutes.idle() == EVERY
            assert api.beats() == 1

            await at.link.switched_off("chat_off")
            assert not scheduled(at.link)
            await at.link.refresh()             # switched on again on this connection
            assert await at.minutes.idle() == EVERY
            await at.link.refresh()             # still offered: no second loop
            assert len(scheduled(at.link)) == 1
            await at.minutes.elapse()
            assert api.beats() == 2

            api.features = ["l1"]
            saved, go = threading.Event(), threading.Event()
            save = at.link._save

            def held(*args):
                got = save(*args)
                saved.set()
                go.wait()
                return got

            monkeypatch.setattr(at.link, "_save", held)
            refreshing = asyncio.create_task(at.link.refresh())     # no longer offered
            try:
                await asyncio.to_thread(saved.wait)
                assert not scheduled(at.link)   # already: a minute due while it saves sends nothing
            finally:
                go.set()
            await refreshing
            monkeypatch.setattr(at.link, "_save", save)
            assert not scheduled(at.link)
            api.features = ["presence"]
            await at.link.refresh()
            await at.minutes.idle()

            # Switched off while tmux is being read: that beat is not sent.
            loop = asyncio.get_running_loop()

            def switched_meanwhile(*, typed: bool = False):
                asyncio.run_coroutine_threadsafe(at.link.switched_off("chat_off"), loop).result()
                return at.clock.now

            monkeypatch.setattr(tmux, "last_input", switched_meanwhile)
            [beating] = scheduled(at.link)
            at.clock.now += EVERY
            at.minutes.release()
            await asyncio.gather(beating, return_exceptions=True)
            assert api.beats() == 2

            # An account change retires the link by stopping it (AccountLink): its loop ends with it.
            typed_ago(monkeypatch, at.clock, 1)
            await at.link.refresh()
            await at.minutes.idle()
            await at.link.stop()
            await at.running
            assert not scheduled(at.link)

    asyncio.run(scenario())


def test_turning_presence_off_stops_a_beat_waiting_for_a_token(monkeypatch):
    api, sent = PresenceApi(), []
    client = SimpleNamespace(base="https://pro.test", call=lambda *a, **kw: sent.append(a) or (200, {}))
    real = chat_link.ChatApi(api.org, session=lambda: (client, object()), device=lambda: "device")
    monkeypatch.setattr(api, "presence", real.presence, raising=False)

    async def scenario():
        async with connected(monkeypatch, api) as at:
            await at.minutes.idle()
            loop = asyncio.get_running_loop()
            turn_off = [True]

            class Renewing:
                def grant(self, *_):
                    if turn_off.pop():
                        asyncio.run_coroutine_threadsafe(at.link.switched_off("chat_off"), loop).result()
                        renewed.set()
                    return "token", 1

            renewed = threading.Event()
            monkeypatch.setattr(auth, "_warm_for", lambda store: Renewing())
            typed_ago(monkeypatch, at.clock, 1)
            [beating] = scheduled(at.link)
            at.clock.now += EVERY
            at.minutes.release()
            await asyncio.gather(beating, return_exceptions=True)
            assert await asyncio.to_thread(renewed.wait, 10)
            await loop.shutdown_default_executor()      # the send's own thread has ended
            assert sent == []

    asyncio.run(scenario())


@pytest.mark.parametrize("dialect,rows,written,latest,person", [
    (tmux.Dialect(), f"200\t0\t{tmux.VIEW_PREFIX}1-1\n102\t0\tproj\n90\t0\tother\n", "", 200, 102),
    pytest.param(tmux.Psmux(), "200\t1\tproj\n102\t0\tproj\n", "", 200, 102,
                 marks=pytest.mark.variant("on Windows a view is a control client on the pane's own session")),
    # xterm.js answers a program's cursor position request by itself, and the view records it as typed.
    pytest.param(tmux.Psmux(), "200\t1\tproj\n", "300\n", 300, None,
                 marks=pytest.mark.variant("on Windows an agent's request to the terminal is no sign of the person")),
])
def test_a_terminal_just_attached_is_the_person_and_the_apps_own_view_is_not(monkeypatch, dialect, rows, written,
                                                                             latest, person):
    monkeypatch.setattr(tmux, "_tmux", lambda *args, **kw: SimpleNamespace(
        returncode=0, stdout=rows if args[0] == "list-clients" else written))
    monkeypatch.setattr(tmux, "DIALECT", dialect)
    assert (tmux.last_input(), tmux.last_input(typed=True)) == (latest, person)
