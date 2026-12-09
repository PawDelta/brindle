"""Team chat's link to the server (docs/design/team-chat/spec.md, sections 5.2 and 5.3).

``ChatApi`` is the one place a chat route's path is written: one method per server contract
the daemon calls. ``ChatLink`` is the daemon's one link per account: thin events in over the
delivery socket, content by a fetch by sequence into the device cache (``brindle.chat_cache``).
``ChatTransport`` opens the delivery socket with ``live_docs.WsConnection`` and the token of
``live_docs._bearer``. Card f3 builds the link; each later card fills its own ``ChatApi``
methods (section 3.1).

Built for Phase 0's thin slice (scripts/team_chat_e2e.py), and listed in decisions.md:
``channel``, ``ChatApi.events``, ``ChatApi.send``, ``ChatTransport``, ``ChatLink.follow``,
``ChatLink.handle``, ``ChatLink.on_thin_event``, ``ChatLink.catch_up`` and ``ChatLink.stop``.
The reconnecting loop, the bootstrap, resume after a drop and the person log are f3's.
"""

from __future__ import annotations

import asyncio
import json
import time
import urllib.parse
from collections.abc import Callable
from typing import Any

from brindle import chat_cache
from brindle.chat_stub import NotBuilt
from brindle.db import DB
from brindle.pro import live_docs

PAGE = 100          # events per catch-up page (section 5.3)


class ChatError(RuntimeError):
    """A server refusal: the server's code (``not_a_member``, ``chat_off``, ...) and status."""

    def __init__(self, status: int, code: str, message: str = "") -> None:
        super().__init__(f"{code} (HTTP {status}){': ' + message if message else ''}")
        self.status, self.code = status, code


def channel(org: str, conv: str) -> str:
    """A conversation's delivery channel: each segment the id with ``_`` written as ``-``."""
    return f"/chat/{org.replace('_', '-')}/c/{conv.replace('_', '-')}"


def person_channel(org: str, sub: str) -> str:
    return f"/chat/{org.replace('_', '-')}/p/{sub.replace('_', '-')}"


# -- the server's routes ---------------------------------------------------------------------------


class ChatApi:
    """One method per server contract (section 5.2). Each call is blocking: callers on the daemon's
    event loop run it in a worker thread (section 5.1)."""

    def __init__(self, org: str, *, session: Callable[[], tuple[Any, Any]] | None = None,
                 device: Callable[[], str] = chat_cache.device_id) -> None:
        self.org = org
        self._session = session
        self._device = device

    def _call(self, method: str, tail: str, body: dict | None = None) -> dict:
        """``/orgs/<org>/chat<tail>`` as the signed-in account, with the device id."""
        from brindle.pro import analysis_docs, auth

        client, store = (self._session or analysis_docs._session)()
        form = auth.JSONBody(body) if body is not None else None
        status, reply = auth.authed(client, store, method, f"/orgs/{self.org}/chat{tail}", form,
                                    headers={"X-Brindle-Device-Id": self._device()})
        if status >= 400:
            code = reply.get("error") if isinstance(reply.get("error"), str) else f"http_{status}"
            raise ChatError(status, code, str(reply.get("error_description") or ""))
        return reply

    # f3
    def bootstrap(self) -> dict:
        raise NotBuilt("f3", "chat_link.ChatApi.bootstrap")

    def register_device(self) -> None:
        raise NotBuilt("f3", "chat_link.ChatApi.register_device")

    def person_events(self, after: int) -> dict:
        raise NotBuilt("f3", "chat_link.ChatApi.person_events")

    def events(self, conv: str, after: int, limit: int = PAGE) -> dict:
        query = urllib.parse.urlencode({"after": int(after), "limit": int(limit)})
        return self._call("GET", f"/conversations/{conv}/events?{query}")

    def send(self, conv: str, send: dict) -> dict:
        """Called only by the outbox (section 5.5); ``send`` carries its ``idempotency_key``."""
        return self._call("POST", f"/conversations/{conv}/messages", send)

    # c1
    def page(self, conv: str, before: int | None = None, limit: int = 50) -> dict:
        raise NotBuilt("c1", "chat_link.ChatApi.page")

    def around(self, conv: str, seq: int, n: int = 10) -> dict:
        raise NotBuilt("c1", "chat_link.ChatApi.around")

    def thread(self, conv: str, root: int, after: int = 0, limit: int = 50) -> dict:
        raise NotBuilt("c1", "chat_link.ChatApi.thread")

    def edit(self, conv: str, seq: int, text: str, root: int | None = None) -> dict:
        raise NotBuilt("c1", "chat_link.ChatApi.edit")

    def delete_message(self, conv: str, seq: int, root: int | None = None) -> dict:
        raise NotBuilt("c1", "chat_link.ChatApi.delete_message")

    def create_conv(self, body: dict) -> dict:
        raise NotBuilt("c1", "chat_link.ChatApi.create_conv")

    def patch_conv(self, conv: str, body: dict) -> dict:
        raise NotBuilt("c1", "chat_link.ChatApi.patch_conv")

    def members(self, conv: str) -> dict:
        raise NotBuilt("c1", "chat_link.ChatApi.members")

    def add_member(self, conv: str, add: list[dict], notify_seq: int | None = None) -> dict:
        raise NotBuilt("c1", "chat_link.ChatApi.add_member")

    def remove_member(self, conv: str, sub: str) -> dict:
        raise NotBuilt("c1", "chat_link.ChatApi.remove_member")

    def set_links(self, conv: str, repos: list[str], if_version: int) -> dict:
        raise NotBuilt("c1", "chat_link.ChatApi.set_links")

    def people(self, q: str, conv: str | None = None) -> dict:
        raise NotBuilt("c1", "chat_link.ChatApi.people")

    def search(self, args: dict) -> dict:
        raise NotBuilt("c1", "chat_link.ChatApi.search")

    # c2
    def set_read(self, conv: str, read_seq: int, root: int | None = None) -> dict:
        raise NotBuilt("c2", "chat_link.ChatApi.set_read")

    def set_prefs(self, conv: str, body: dict) -> dict:
        raise NotBuilt("c2", "chat_link.ChatApi.set_prefs")

    def set_me(self, body: dict) -> dict:
        raise NotBuilt("c2", "chat_link.ChatApi.set_me")

    # s2
    def session_status(self, session: str, body: dict) -> dict:
        raise NotBuilt("s2", "chat_link.ChatApi.session_status")

    def rename_tag(self, session: str, tag: str) -> dict:
        raise NotBuilt("s2", "chat_link.ChatApi.rename_tag")

    def work(self, conv: str) -> dict:
        raise NotBuilt("s2", "chat_link.ChatApi.work")

    def log_append(self, session: str, body: dict) -> dict:
        raise NotBuilt("s2", "chat_link.ChatApi.log_append")

    def log_read(self, owner: str, device: str, session: str, via: str, after: int = 0) -> dict:
        raise NotBuilt("s2", "chat_link.ChatApi.log_read")

    def log_delete(self, session: str) -> dict:
        raise NotBuilt("s2", "chat_link.ChatApi.log_delete")

    def send_request(self, conv: str, body: dict) -> dict:
        raise NotBuilt("s2", "chat_link.ChatApi.send_request")

    # l2
    def upload_file(self, conv: str, name: str, data: bytes, type: str) -> dict:
        raise NotBuilt("l2", "chat_link.ChatApi.upload_file")

    def file(self, file: str) -> bytes:
        raise NotBuilt("l2", "chat_link.ChatApi.file")

    def library_links(self, doc: str) -> dict:
        raise NotBuilt("l2", "chat_link.ChatApi.library_links")

    # r2
    def settings(self) -> dict:
        raise NotBuilt("r2", "chat_link.ChatApi.settings")

    def put_settings(self, body: dict) -> dict:
        raise NotBuilt("r2", "chat_link.ChatApi.put_settings")

    def order(self, conv: str) -> dict:
        raise NotBuilt("r2", "chat_link.ChatApi.order")

    def put_order(self, conv: str, body: dict) -> dict:
        raise NotBuilt("r2", "chat_link.ChatApi.put_order")

    def push_index(self, body: dict) -> dict:
        raise NotBuilt("r2", "chat_link.ChatApi.push_index")

    def findings(self, repo: str) -> dict:
        raise NotBuilt("r2", "chat_link.ChatApi.findings")

    def decide(self, suggestion: str, body: dict) -> dict:
        raise NotBuilt("r2", "chat_link.ChatApi.decide")

    # a3
    def requests(self, role: str | None = None, open_only: bool = False) -> dict:
        raise NotBuilt("a3", "chat_link.ChatApi.requests")

    def request(self, request: str) -> dict:
        raise NotBuilt("a3", "chat_link.ChatApi.request")

    def act(self, request: str, body: dict) -> dict:
        raise NotBuilt("a3", "chat_link.ChatApi.act")

    def agents(self) -> dict:
        raise NotBuilt("a3", "chat_link.ChatApi.agents")

    def create_agent(self, body: dict) -> dict:
        raise NotBuilt("a3", "chat_link.ChatApi.create_agent")

    def patch_agent(self, agent: str, body: dict) -> dict:
        raise NotBuilt("a3", "chat_link.ChatApi.patch_agent")

    def rotate_agent(self, agent: str) -> dict:
        raise NotBuilt("a3", "chat_link.ChatApi.rotate_agent")

    def revoke_agent(self, agent: str) -> dict:
        raise NotBuilt("a3", "chat_link.ChatApi.revoke_agent")

    # b2
    def slack_connect(self) -> dict:
        raise NotBuilt("b2", "chat_link.ChatApi.slack_connect")

    def slack_disconnect(self) -> dict:
        raise NotBuilt("b2", "chat_link.ChatApi.slack_disconnect")

    def slack_link_channel(self, conv: str, slack_channel: str) -> dict:
        raise NotBuilt("b2", "chat_link.ChatApi.slack_link_channel")

    def slack_unlink_channel(self, conv: str) -> dict:
        raise NotBuilt("b2", "chat_link.ChatApi.slack_unlink_channel")

    def slack_link_user(self) -> dict:
        raise NotBuilt("b2", "chat_link.ChatApi.slack_link_user")

    def slack_unlink_user(self) -> dict:
        raise NotBuilt("b2", "chat_link.ChatApi.slack_unlink_user")


# -- the delivery socket -----------------------------------------------------------------------------


class ChatTransport:
    """Opens the address the bootstrap's ``delivery`` gives, presents the token in the first frame and
    waits for ``connection_ack``. One code path for both delivery modes (section 5.3)."""

    def __init__(self, bearer: Callable[[], tuple[str, str]] = live_docs._bearer) -> None:
        self._bearer = bearer

    async def connect(self, url: str) -> live_docs.Connection:
        from brindle import airgap
        from brindle.pro import auth

        _base, token = await asyncio.to_thread(self._bearer)
        auth.check_url(url.replace("ws://", "http://", 1).replace("wss://", "https://", 1))
        airgap.guard(url, "Team chat")
        parts = urllib.parse.urlsplit(url)
        secure = parts.scheme in ("https", "wss")
        context = None
        if secure:
            import ssl

            context = ssl.create_default_context()
            context.minimum_version = ssl.TLSVersion.TLSv1_2
        reader, writer = await asyncio.open_connection(parts.hostname, parts.port or (443 if secure else 80),
                                                       ssl=context)
        conn = await live_docs.WsConnection.open(reader, writer, parts.netloc, parts.path, "")
        await conn.send(json.dumps({"type": "auth", "token": token}))
        said = json.loads(await conn.recv() or "{}")
        if said.get("type") != "connection_ack":
            await conn.close(live_docs.CLOSE_CLEAN)
            raise ChatError(401, str(said.get("type") or "refused"), "the delivery socket refused the token")
        return conn


# -- the link ---------------------------------------------------------------------------------------


class ChatLink:
    """One per daemon (section 5.3): ``start`` is called by ``start_chat_link`` in
    ``daemon/lifecycle.py`` beside the live docs manager (card f3)."""

    def __init__(self, api: ChatApi, transport: Any, *, db_factory: Callable[[], DB] = DB,
                 clock: Callable[[], float] = time.time) -> None:
        self.api, self.transport = api, transport
        self.org = api.org
        self._db_factory, self._clock = db_factory, clock
        self._conn: live_docs.Connection | None = None
        self._subs: dict[str, str] = {}             # subscription id -> conversation
        self.subscribed: set[str] = set()           # conversations the socket confirmed
        self._catching: dict[str, asyncio.Task] = {}
        self._again: set[str] = set()                # conversations whose head rose during a catch-up
        self.stats = {"thin": 0, "fetches": 0, "applied": 0}

    async def _db(self, fn: Callable[..., Any], *args: Any) -> Any:
        def call() -> Any:
            db = self._db_factory()
            try:
                chat_cache.ensure(db)
                return fn(db, *args)
            finally:
                db.conn.close()
        return await asyncio.to_thread(call)

    # f3: the reconnecting loop and what it reads after each connect
    def start(self) -> None:
        raise NotBuilt("f3", "chat_link.ChatLink.start")

    async def run(self) -> None:
        raise NotBuilt("f3", "chat_link.ChatLink.run")

    async def resume(self) -> None:
        raise NotBuilt("f3", "chat_link.ChatLink.resume")

    async def on_person_event(self, event: dict) -> None:
        raise NotBuilt("f3", "chat_link.ChatLink.on_person_event")

    # built for the slice
    async def follow(self, url: str, convs: list[str]) -> None:
        """Connect to ``url``, subscribe to each conversation and apply what arrives until the socket
        closes or ``stop`` is called."""
        conn = await self.transport.connect(url)
        self._conn = conn
        try:
            for n, conv in enumerate(convs, 1):
                sub = f"c{n}"
                self._subs[sub] = conv
                await conn.send(json.dumps({"type": "subscribe", "id": sub, "channel": channel(self.org, conv)}))
            while (text := await conn.recv()) is not None:
                await self.handle(text)
        finally:
            self._conn = None
            self._subs.clear()
            self.subscribed.clear()

    async def handle(self, text: str) -> None:
        try:
            frame = json.loads(text)
        except ValueError:
            return
        kind = frame.get("type")
        if kind == "data" and isinstance(frame.get("event"), dict):
            await self.on_thin_event(frame["event"])
        elif kind == "subscribe_success" and frame.get("id") in self._subs:
            self.subscribed.add(self._subs[frame["id"]])

    async def on_thin_event(self, event: dict) -> None:
        """A thin event has no content and is never shown: it raises ``head`` and starts a catch-up,
        at most one in flight per conversation."""
        if event.get("org") != self.org or not event.get("conv") or not isinstance(event.get("seq"), int):
            return
        conv = str(event["conv"])
        self.stats["thin"] += 1
        await self._db(chat_cache.note_head, self.org, conv, event["seq"])
        running = self._catching.get(conv)
        if running is None or running.done():
            self._catching[conv] = asyncio.get_running_loop().create_task(self.catch_up(conv))
        else:
            self._again.add(conv)       # the running catch-up may have read the head before this one

    async def catch_up(self, conv: str) -> int:
        """``events(after=have)`` while ``more`` or ``have < head``; each page applied in one transaction
        that moves ``have``. Returns how many events were applied."""
        applied = 0
        while True:
            row = await self._db(chat_cache.conv_row, self.org, conv) or {}
            have, head = int(row.get("have") or 0), int(row.get("head") or 0)
            if have >= head:
                if conv in self._again:
                    self._again.discard(conv)
                    continue
                return applied
            page = await asyncio.to_thread(self.api.events, conv, have, PAGE)
            self.stats["fetches"] += 1
            got = await self._db(lambda db: chat_cache.apply_events(db, self.org, conv, page.get("events") or [],
                                                                    head=int(page.get("head") or 0)))
            applied += got
            self.stats["applied"] += got
            if not got and not page.get("more"):
                return applied

    async def stop(self) -> None:
        conn, self._conn = self._conn, None
        if conn is not None:
            try:
                await conn.close(live_docs.CLOSE_CLEAN)
            except OSError:
                pass
        for task in self._catching.values():
            task.cancel()
